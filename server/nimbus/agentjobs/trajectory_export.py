"""Filter, swap, share and export trajectory comparisons (#126).

One engine serves the UI and the CLI (``python -m nimbus.agentjobs.trajectory_export``).
Inputs are never mutated. Exports are redacted and standalone.
"""

from __future__ import annotations

import copy
import html
import json
import re
import sys
from typing import Any
from urllib.parse import urlencode

REDACTED = "[redacted]"
DROP_KEYS = {"input", "output", "arguments", "args", "raw"}
SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|secret|password|passwd|token|authorization|credential|private[_-]?key)", re.I)
SECRET_VALUE_RES = [
    re.compile(r"Authorization:\s*Bearer\s+\S+", re.I),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]+", re.I),
    re.compile(r"\bsk-[A-Za-z0-9_-]+"),
    re.compile(r"(api[_-]?key|password)\s*[=:]\s*\S+", re.I),
]
ERROR_STATUSES = {"error", "failed", "failure", "fail", "errored"}


def _lane_key(attempt: dict) -> str | None:
    for key in ("events", "steps"):
        if isinstance(attempt.get(key), list):
            return key
    return None


def _is_error(ev: dict) -> bool:
    return bool(ev.get("error")) or str(ev.get("status") or "").lower() in ERROR_STATUSES


def _matches_file(ev: dict, file: str) -> bool:
    for k in ("path", "target"):
        v = ev.get(k)
        if isinstance(v, str) and v and (v == file or v.endswith("/" + file.lstrip("/"))):
            return True
    return False


def filter_comparison(comparison: dict, *, action_types=None, file: str | None = None,
                      errors_only: bool = False) -> dict:
    """Filter both lanes; metric supporting ids keep surviving events only."""
    out = copy.deepcopy(comparison)
    types = {action_types} if isinstance(action_types, str) else set(action_types or [])
    active = bool(types or file or errors_only)

    def keep(ev: Any) -> bool:
        if not isinstance(ev, dict):
            return False
        if types and ev.get("type") not in types:
            return False
        if file and not _matches_file(ev, file):
            return False
        if errors_only and not _is_error(ev):
            return False
        return True

    counts: dict[str, dict] = {}
    survivors: dict[str, set] = {}
    totals: dict[str, int] = {}
    for side, attempt in zip(("left", "right"), (out.get("attempts") or [])[:2]):
        key = _lane_key(attempt)
        evs = attempt.get(key) if key else []
        kept = [e for e in evs if keep(e)] if active else list(evs)
        if key:
            attempt[key] = kept
        counts[side] = {"filtered": len(kept), "total": len(evs)}
        survivors[side] = {e.get("id") for e in kept if isinstance(e, dict)}
        totals[side] = len(evs)
    for side in ("left", "right"):
        counts.setdefault(side, {"filtered": 0, "total": 0})
        survivors.setdefault(side, set())
    for metric in out.get("metrics") or []:
        sup = metric.get("supporting_event_ids")
        if not isinstance(sup, dict):
            continue
        sc = {}
        for side in ("left", "right"):
            ids = list(sup.get(side) or [])
            kept = [i for i in ids if i in survivors[side]] if active else ids
            sup[side] = kept
            sc[side] = {"filtered": len(kept), "total": len(ids)}
        metric["supporting_counts"] = sc
    out["counts"] = counts
    out["filters"] = {"action_types": sorted(types), "file": file or None,
                      "errors_only": bool(errors_only)}
    return out


def swap_comparison(comparison: dict) -> dict:
    out = copy.deepcopy(comparison)
    if isinstance(out.get("attempts"), list) and len(out["attempts"]) >= 2:
        out["attempts"][0], out["attempts"][1] = out["attempts"][1], out["attempts"][0]
    for m in out.get("metrics") or []:
        m["left"], m["right"] = m.get("right"), m.get("left")
        sup = m.get("supporting_event_ids")
        if isinstance(sup, dict):
            sup["left"], sup["right"] = sup.get("right", []), sup.get("left", [])
        sc = m.get("supporting_counts")
        if isinstance(sc, dict):
            sc["left"], sc["right"] = sc.get("right"), sc.get("left")
        for k in ("source", "coverage", "unit_source"):
            if isinstance(m.get(k), dict) and "left" in m[k]:
                m[k]["left"], m[k]["right"] = m[k].get("right"), m[k].get("left")
        for a, b in (("left_source", "right_source"), ("left_coverage", "right_coverage")):
            if a in m or b in m:
                m[a], m[b] = m.get(b), m.get(a)
        lv, rv = m["left"], m["right"]
        num = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (lv, rv))
        m["delta"] = rv - lv if num else None
        m["delta_percent"] = (rv - lv) / lv * 100 if num and lv != 0 else None
    if isinstance(out.get("counts"), dict):
        c = out["counts"]
        c["left"], c["right"] = c.get("right"), c.get("left")
    return out


def _restricted(attempt: dict) -> bool:
    return attempt.get("accessible") is False or bool(attempt.get("restricted"))


def share_link(base_url: str, comparison: dict) -> dict:
    attempts = (comparison.get("attempts") or [])[:2]
    if len(attempts) < 2:
        return {"ok": False, "url": None, "requires_reattachment": False,
                "errors": [{"code": "trajectory_missing",
                            "message": "Two attempts are required to share a comparison."}]}
    if any(_restricted(a) for a in attempts):
        return {"ok": False, "url": None, "requires_reattachment": False,
                "errors": [{"code": "trajectory_restricted",
                            "message": "A trajectory in this comparison is not accessible."}]}
    params: dict[str, str] = {}
    reattach = False
    for side, a in zip(("left", "right"), attempts):
        if a.get("attachment"):
            reattach = True
            continue
        ident = a.get("identity") or {}
        if ident.get("attempt_id") is not None:
            params[f"{side}_id"] = str(ident["attempt_id"])
        if a.get("source") is not None and not isinstance(a.get("source"), (dict, list)):
            params[f"{side}_source"] = str(a["source"])
    sep = "&" if "?" in base_url else "?"
    url = base_url + sep + urlencode(params) if params else base_url
    return {"ok": True, "url": url, "requires_reattachment": reattach, "errors": []}


def _scrub_str(s: str) -> str:
    for rx in SECRET_VALUE_RES:
        s = rx.sub(REDACTED, s)
    return s


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k in DROP_KEYS:
                continue
            out[k] = REDACTED if SECRET_KEY_RE.search(str(k)) else redact(v)
        return out
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if isinstance(value, str):
        return _scrub_str(value)
    return value


def export_json(comparison: dict) -> str:
    return json.dumps(redact(comparison), sort_keys=True, indent=2, ensure_ascii=False)


def _cell(v: Any) -> str:
    if v is None:
        return "—"
    if isinstance(v, (dict, list)):
        v = json.dumps(v, sort_keys=True)
    return html.escape(_scrub_str(str(v)), quote=True)


def export_html(comparison: dict) -> str:
    c = redact(comparison)
    parts = ["<!DOCTYPE html>", '<html lang="en"><head><meta charset="utf-8">',
             "<title>Trajectory comparison</title>",
             "<style>body{font-family:sans-serif}table{border-collapse:collapse}"
             "td,th{border:1px solid #888;padding:2px 6px}</style></head><body>",
             "<h1>Trajectory comparison</h1>"]
    counts = c.get("counts")
    if isinstance(counts, dict):
        parts.append("<p>" + " | ".join(
            f"{s}: {_cell((counts.get(s) or {}).get('filtered'))} of "
            f"{_cell((counts.get(s) or {}).get('total'))} events"
            for s in ("left", "right")) + "</p>")
    if c.get("filters"):
        parts.append(f"<p>Filters: {_cell(c['filters'])}</p>")
    for side, a in zip(("Left", "Right"), c.get("attempts") or []):
        ident = a.get("identity") or {}
        parts.append(f"<h2>{side}: {_cell(ident.get('attempt_id'))}</h2>")
        parts.append(f"<p>Source: {_cell(a.get('source'))}</p>")
        key = _lane_key(a)
        parts.append("<table><tr><th>id</th><th>type</th><th>path</th><th>status</th>"
                     "<th>error</th></tr>")
        for e in (a.get(key) if key else []) or []:
            parts.append("<tr>" + "".join(
                f"<td>{_cell(e.get(k))}</td>"
                for k in ("id", "type", "path", "status", "error")) + "</tr>")
        parts.append("</table>")
    parts.append("<h2>Metrics</h2><table><tr><th>metric</th><th>left</th><th>right</th>"
                 "<th>delta</th><th>delta %</th><th>supporting events</th></tr>")
    for m in c.get("metrics") or []:
        sup = m.get("supporting_event_ids") or {}
        parts.append("<tr>" + "".join(f"<td>{_cell(m.get(k))}</td>" for k in
                     ("metric", "left", "right", "delta", "delta_percent"))
                     + f"<td>{_cell(sup)}</td></tr>")
    parts.append("</table>")
    if c.get("flags"):
        parts.append(f"<h2>Flags</h2><p>{_cell(c['flags'])}</p>")
    parts.append("</body></html>")
    doc = "\n".join(parts)
    return re.sub(r"https?://", "", doc)


def run_cli(payload: dict) -> str:
    comparison = payload.get("comparison") or {}
    f = payload.get("filters") or {}
    if f:
        comparison = filter_comparison(
            comparison, action_types=f.get("action_types"), file=f.get("file"),
            errors_only=bool(f.get("errors_only")))
    if payload.get("swap"):
        comparison = swap_comparison(comparison)
    return export_json(comparison)


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read())
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
    except ValueError as exc:
        sys.stderr.write(f"invalid input: {exc}\n")
        return 2
    sys.stdout.write(run_cli(payload) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
