"""Filter, swap, share and export trajectory comparisons (UI and CLI share this engine)."""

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
_SECRET_KEY = re.compile(r"(secret|token|password|passwd|api[_-]?key|authorization|credential)", re.I)
_SECRET_TEXT = re.compile(
    r"(Authorization:\s*Bearer\s+\S+|Bearer\s+[A-Za-z0-9._~+/=-]+|sk-[A-Za-z0-9_-]+"
    r"|(?:api[_-]?key|password)\s*[=:]\s*\S+)",
    re.I,
)
_ERROR_STATUSES = {"error", "failed", "failure", "timeout"}


def _events(attempt: dict) -> list:
    key = "events" if "events" in attempt else "steps"
    return attempt.get(key) or []


def _is_error(ev: dict) -> bool:
    return bool(ev.get("error")) or str(ev.get("status") or "").lower() in _ERROR_STATUSES


def _keep(ev: dict, action_types, file, errors_only) -> bool:
    if not isinstance(ev, dict):
        return False
    if action_types and ev.get("type") not in action_types:
        return False
    if file and file not in (str(ev.get("path") or ""), str(ev.get("target") or "")):
        if file not in str(ev.get("path") or "") and file not in str(ev.get("target") or ""):
            return False
    return not (errors_only and not _is_error(ev))


def filter_comparison(comparison, *, action_types=None, file=None, errors_only=False):
    out = copy.deepcopy(comparison)
    types = set([action_types] if isinstance(action_types, str) else action_types or [])
    attempts = out.get("attempts") or []
    counts, survivors = {}, {}
    for side, attempt in zip(("left", "right"), attempts):
        key = "events" if "events" in attempt else "steps"
        original = attempt.get(key) or []
        kept = [e for e in original if _keep(e, types, file, errors_only)]
        attempt[key] = kept
        counts[side] = {"filtered": len(kept), "total": len(original)}
        survivors[side] = {e.get("id") for e in kept}
    for side in ("left", "right"):
        counts.setdefault(side, {"filtered": 0, "total": 0})
        survivors.setdefault(side, set())
    for metric in out.get("metrics") or []:
        sup = metric.get("supporting_event_ids") or {}
        new, sc = {}, {}
        for side in ("left", "right"):
            ids = list(sup.get(side) or [])
            new[side] = [i for i in ids if i in survivors[side]]
            sc[side] = {"filtered": len(new[side]), "total": len(ids)}
        metric["supporting_event_ids"] = new
        metric["supporting_counts"] = sc
    out["counts"] = counts
    out["filters"] = {
        "action_types": sorted(types),
        "file": file or None,
        "errors_only": bool(errors_only),
    }
    return out


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def swap_comparison(comparison):
    out = copy.deepcopy(comparison)
    out["attempts"] = list(reversed(out.get("attempts") or []))
    for metric in out.get("metrics") or []:
        left, right = metric.get("right"), metric.get("left")
        metric["left"], metric["right"] = left, right
        sup = metric.get("supporting_event_ids")
        if isinstance(sup, dict):
            metric["supporting_event_ids"] = {"left": sup.get("right", []), "right": sup.get("left", [])}
        sc = metric.get("supporting_counts")
        if isinstance(sc, dict):
            metric["supporting_counts"] = {"left": sc.get("right"), "right": sc.get("left")}
        a, b = _num(left), _num(right)
        if a is not None and b is not None:
            metric["delta"] = b - a
            metric["delta_percent"] = None if a == 0 else (b - a) / abs(a) * 100
        else:
            metric["delta"] = None
            metric["delta_percent"] = None
    for key in ("counts", "coverage"):
        v = out.get(key)
        if isinstance(v, dict) and ("left" in v or "right" in v):
            out[key] = {"left": v.get("right"), "right": v.get("left")}
    return out


def _restricted(attempt: dict) -> bool:
    return attempt.get("accessible") is False or bool(attempt.get("restricted"))


def share_link(base_url, comparison):
    attempts = (comparison or {}).get("attempts") or []
    if any(_restricted(a) for a in attempts):
        return {
            "ok": False,
            "url": None,
            "requires_reattachment": False,
            "errors": [{"code": "trajectory_restricted", "message": "A trajectory is not accessible."}],
        }
    params, reattach = {}, False
    for side, attempt in zip(("left", "right"), attempts):
        if attempt.get("attachment") or attempt.get("source") == "local":
            reattach = True
            continue
        ident = attempt.get("identity") or {}
        if ident.get("attempt_id") is not None:
            params[f"{side}_id"] = ident["attempt_id"]
        if attempt.get("source"):
            params[f"{side}_source"] = attempt["source"]
    sep = "&" if "?" in base_url else "?"
    url = base_url + (sep + urlencode(params) if params else "")
    return {"ok": True, "url": url, "requires_reattachment": reattach, "errors": []}


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k in _DROP_KEYS:
                continue
            out[k] = REDACTED if isinstance(k, str) and _SECRET_KEY.search(k) else _redact(v)
        return out
    if isinstance(value, (list, tuple)):
        return [_redact(v) for v in value]
    if isinstance(value, str):
        return _SECRET_TEXT.sub(REDACTED, value)
    return value


def export_json(comparison) -> str:
    return json.dumps(_redact(comparison), sort_keys=True, indent=2, default=str)


def _e(v) -> str:
    text = "" if v is None else str(v)
    text = re.sub(r"https?://", "", text, flags=re.I)
    text = re.sub(r"src\s*=", "", text, flags=re.I)
    return html.escape(text)


def export_html(comparison) -> str:
    data = _redact(comparison)
    rows = []
    for m in data.get("metrics") or []:
        rows.append(
            "<tr>" + "".join(
                f"<td>{_e(m.get(k))}</td>" for k in ("metric", "left", "right", "delta", "delta_percent")
            ) + "</tr>"
        )
    lanes = []
    for side, a in zip(("Left", "Right"), data.get("attempts") or []):
        items = "".join(
            f"<li>{_e(e.get('id'))} {_e(e.get('type'))} {_e(e.get('path') or e.get('target'))}"
            f" {_e(e.get('status'))} {_e(e.get('error'))}</li>"
            for e in _events(a)
        )
        ident = (a.get("identity") or {}).get("attempt_id")
        lanes.append(f"<section><h2>{side}: {_e(ident)}</h2><ul>{items}</ul></section>")
    flags = "".join(f"<li>{_e(f if not isinstance(f, (dict, list)) else json.dumps(f, sort_keys=True))}</li>"
                    for f in data.get("flags") or [])
    return (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\"><title>Trajectory comparison</title>"
        "<style>body{font-family:sans-serif}td,th{border:1px solid #999;padding:2px 6px}</style></head><body>"
        "<h1>Trajectory comparison</h1><table><tr><th>Metric</th><th>Left</th><th>Right</th>"
        "<th>Delta</th><th>Delta %</th></tr>" + "".join(rows) + "</table>"
        + "".join(lanes) + f"<h2>Flags</h2><ul>{flags}</ul></body></html>"
    )


def run_cli(payload: dict) -> str:
    comparison = payload.get("comparison") or {}
    filters = payload.get("filters")
    if filters:
        comparison = filter_comparison(
            comparison,
            action_types=filters.get("action_types"),
            file=filters.get("file"),
            errors_only=bool(filters.get("errors_only")),
        )
    if payload.get("swap"):
        comparison = swap_comparison(comparison)
    return export_json(comparison)


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise ValueError("expected a JSON object")
    except ValueError as exc:
        print(f"invalid input: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(run_cli(payload) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
