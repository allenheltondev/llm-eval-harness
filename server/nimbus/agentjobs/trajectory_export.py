"""Filter, swap, share and export trajectory comparisons (#126).

One engine serves the UI and the CLI (``python -m nimbus.agentjobs.trajectory_export``).
Inputs are never mutated. Exports are redacted, HTML-escaped and offline.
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
_DROP_KEYS = {"input", "output", "arguments", "args", "raw"}
_SECRET_KEY_RE = re.compile(
    r"(secret|token|password|passwd|api[_-]?key|authorization|credential|private[_-]?key)", re.I)
_SECRET_VALUE_RE = re.compile(
    r"(api[_-]?key\s*[=:]\s*\S+|password\s*[=:]\s*\S+|Authorization:\s*Bearer\s+\S+"
    r"|Bearer\s+[A-Za-z0-9._~+/=-]+|sk-[A-Za-z0-9_-]+)", re.I)
_ERROR_STATUSES = {"error", "failed", "failure", "fail"}


def _events_key(attempt: dict) -> str | None:
    for key in ("events", "steps"):
        if isinstance(attempt.get(key), list):
            return key
    return None


def _is_error(event: dict) -> bool:
    status = event.get("status")
    return bool(event.get("error")) or (
        isinstance(status, str) and status.lower() in _ERROR_STATUSES)


def _keep(event: Any, action_types, file, errors_only) -> bool:
    if not isinstance(event, dict):
        return False
    if action_types and event.get("type") not in action_types:
        return False
    if file and file not in (event.get("path"), event.get("target")):
        return False
    return not (errors_only and not _is_error(event))


def filter_comparison(comparison: dict, *, action_types=None, file=None,
                      errors_only: bool = False) -> dict:
    out = copy.deepcopy(comparison)
    types = list(action_types) if action_types else None
    filters = {"action_types": types, "file": file or None, "errors_only": bool(errors_only)}
    attempts = out.get("attempts") or []
    surviving: dict[str, set] = {}
    counts: dict[str, dict] = {}
    for side, attempt in zip(("left", "right"), attempts):
        key = _events_key(attempt)
        events = attempt.get(key) if key else []
        kept = [e for e in events if _keep(e, types, file, errors_only)]
        if key:
            attempt[key] = kept
        surviving[side] = {e.get("id") for e in kept}
        counts[side] = {"filtered": len(kept), "total": len(events)}
    for metric in out.get("metrics") or []:
        ids = metric.get("supporting_event_ids") or {}
        new_ids, sc = {}, {}
        for side in ("left", "right"):
            full = list(ids.get(side) or [])
            kept = [i for i in full if i in surviving.get(side, set())]
            new_ids[side] = kept
            sc[side] = {"filtered": len(kept), "total": len(full)}
        metric["supporting_event_ids"] = new_ids
        metric["supporting_counts"] = sc
    out["counts"] = {s: counts.get(s, {"filtered": 0, "total": 0}) for s in ("left", "right")}
    out["filters"] = filters
    return out


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def swap_comparison(comparison: dict) -> dict:
    out = copy.deepcopy(comparison)
    out["attempts"] = list(reversed(out.get("attempts") or []))
    for metric in out.get("metrics") or []:
        metric["left"], metric["right"] = metric.get("right"), metric.get("left")
        for key in ("supporting_event_ids", "supporting_counts", "source", "coverage"):
            val = metric.get(key)
            if isinstance(val, dict) and ("left" in val or "right" in val):
                metric[key] = {"left": val.get("right"), "right": val.get("left")}
        left, right = metric["left"], metric["right"]
        if _num(left) and _num(right):
            metric["delta"] = right - left
            metric["delta_percent"] = (right - left) / left * 100 if left != 0 else None
        else:
            metric["delta"] = None
            metric["delta_percent"] = None
    if isinstance(out.get("counts"), dict):
        c = out["counts"]
        out["counts"] = {"left": c.get("right"), "right": c.get("left")}
    return out


def share_link(base_url: str, comparison: dict) -> dict:
    attempts = comparison.get("attempts") or []
    for attempt in attempts:
        if attempt.get("accessible") is False or attempt.get("restricted"):
            return {"ok": False, "url": None, "requires_reattachment": False,
                    "errors": [{"code": "trajectory_restricted",
                                "message": "A selected trajectory is not accessible."}]}
    params: dict[str, str] = {}
    reattach = False
    for side, attempt in zip(("left", "right"), attempts):
        if attempt.get("attachment"):
            reattach = True
            continue
        ident = attempt.get("identity") or {}
        if ident.get("attempt_id") is not None:
            params[f"{side}_id"] = str(ident["attempt_id"])
        src = attempt.get("source")
        if isinstance(src, str):
            params[f"{side}_source"] = src
    url = base_url.split("#")[0].split("?")[0]
    if params:
        url += "?" + urlencode(params)
    return {"ok": True, "url": url, "requires_reattachment": reattach, "errors": []}


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k in _DROP_KEYS:
                continue
            out[k] = REDACTED if isinstance(k, str) and _SECRET_KEY_RE.search(k) else _redact(v)
        return out
    if isinstance(value, list):
        return [_redact(v) for v in value]
    if isinstance(value, str):
        return _SECRET_VALUE_RE.sub(REDACTED, value)
    return value


def redact_comparison(comparison: dict) -> dict:
    return _redact(comparison)


def export_json(comparison: dict) -> str:
    return json.dumps(_redact(comparison), sort_keys=True, indent=2, ensure_ascii=False)


def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def export_html(comparison: dict) -> str:
    data = _redact(comparison)
    rows = []
    for m in data.get("metrics") or []:
        ids = m.get("supporting_event_ids") or {}
        rows.append("<tr>" + "".join(f"<td>{_e(x)}</td>" for x in (
            m.get("metric"), m.get("left"), m.get("right"), m.get("delta"),
            m.get("delta_percent"),
            ", ".join(map(str, ids.get("left") or [])),
            ", ".join(map(str, ids.get("right") or [])))) + "</tr>")
    lanes = []
    for side, a in zip(("Left", "Right"), data.get("attempts") or []):
        ident = (a.get("identity") or {}).get("attempt_id")
        items = "".join(
            f"<li>{_e(e.get('id'))} {_e(e.get('type'))} {_e(e.get('path') or e.get('target'))} "
            f"{_e(e.get('status'))} {_e(e.get('error'))}</li>"
            for e in (a.get(_events_key(a) or "events") or []) if isinstance(e, dict))
        lanes.append(f"<section><h2>{side}: {_e(ident)}</h2><ul>{items}</ul></section>")
    counts = data.get("counts") or {}
    count_txt = "".join(
        f"<p>{s}: {_e((counts.get(s) or {}).get('filtered'))} of "
        f"{_e((counts.get(s) or {}).get('total'))} events shown</p>" for s in ("left", "right")
    ) if counts else ""
    return (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        "<title>Trajectory comparison</title></head><body><h1>Trajectory comparison</h1>"
        f"{count_txt}<table><tr><th>Metric</th><th>Left</th><th>Right</th><th>Delta</th>"
        "<th>Delta %</th><th>Left events</th><th>Right events</th></tr>"
        f"{''.join(rows)}</table>{''.join(lanes)}</body></html>")


def run(payload: dict) -> str:
    comparison = payload.get("comparison") or {}
    if payload.get("swap"):
        comparison = swap_comparison(comparison)
    f = payload.get("filters")
    if f:
        comparison = filter_comparison(
            comparison, action_types=f.get("action_types"), file=f.get("file"),
            errors_only=bool(f.get("errors_only")))
    return export_json(comparison)


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise ValueError("expected a JSON object")
    except ValueError as exc:
        sys.stderr.write(f"invalid input: {exc}\n")
        return 2
    sys.stdout.write(run(payload) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
