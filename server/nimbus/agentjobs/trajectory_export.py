"""Filter, share and export comparisons (#126).

The same engine backs the UI, the downloadable JSON/HTML exports and the
CLI (``python -m nimbus.agentjobs.trajectory_export`` reads a JSON payload
on stdin), so UI and CLI cannot drift. Local attachments never enter a
share URL -- the link carries only authorized stored attempt ids and says
when reattachment is needed. Exports are redacted, untrusted text is
escaped in HTML, and the HTML is standalone with no remote resources.
"""

from __future__ import annotations

import copy
import html
import json
import re
import sys
from typing import Any
from urllib.parse import urlencode

_SECRET_RE = re.compile(
    r"(?i)authorization\s*[:=]\s*(?:bearer\s+)?\S+|bearer\s+\S+"
    r"|(api[_-]?key|password|secret|token)\s*[:=]\s*\S+"
    r"|sk-[A-Za-z0-9_-]{8,}")
_DROP_KEYS = {"input", "output", "arguments", "args", "raw"}
_SECRET_KEYS = {"api_key", "apikey", "authorization", "password", "secret", "token"}


def redact(value: Any) -> Any:
    """Recursively drop raw payloads and redact secret-looking values."""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            low = str(key).lower()
            if low in _DROP_KEYS:
                continue
            out[key] = "[redacted]" if low in _SECRET_KEYS else redact(item)
        return out
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, str):
        return _SECRET_RE.sub("[redacted]", value)
    return value


def _events(attempt: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    for key in ("steps", "events"):
        if isinstance(attempt.get(key), list):
            return key, attempt[key]
    return "steps", []


def _matches(event: dict[str, Any], action_types: Any, file: Any,
             errors_only: bool) -> bool:
    if action_types:
        kind = str(event.get("type") or event.get("action") or event.get("kind") or "")
        if kind not in action_types:
            return False
    if file:
        paths = {event.get("path"), event.get("file"), event.get("target")}
        if file not in paths:
            return False
    if errors_only:
        failed = bool(event.get("error")) or str(event.get("status") or "").lower() in (
            "failed", "error", "failure")
        if not failed:
            return False
    return True


def filter_comparison(comparison: dict[str, Any], *, action_types: Any = None,
                      file: str | None = None, errors_only: bool = False) -> dict[str, Any]:
    """Filter both lanes; filtered counts stay distinct from full totals,
    and metric rows keep only supporting events that survive the filter.
    Calling with no filters is the reset."""
    result = copy.deepcopy(comparison)
    counts: dict[str, dict[str, int]] = {}
    surviving: list[set[str]] = []
    for idx, attempt in enumerate(result.get("attempts") or []):
        key, events = _events(attempt)
        kept = [e for e in events if _matches(e, action_types, file, errors_only)]
        attempt[key] = kept
        counts["left" if idx == 0 else "right"] = {"filtered": len(kept),
                                                   "total": len(events)}
        surviving.append({str(e.get("id") or e.get("source_id")) for e in kept})
    for row in result.get("metrics") or []:
        support = row.get("supporting_event_ids") or {}
        new_support, support_counts = {}, {}
        for idx, side in enumerate(("left", "right")):
            ids = [str(i) for i in (support.get(side) or [])]
            kept_ids = [i for i in ids if idx < len(surviving) and i in surviving[idx]]
            new_support[side] = kept_ids
            support_counts[side] = {"filtered": len(kept_ids), "total": len(ids)}
        row["supporting_event_ids"] = new_support
        row["supporting_counts"] = support_counts
    result["counts"] = counts
    result["filters"] = {"action_types": list(action_types) if action_types else None,
                         "file": file, "errors_only": errors_only}
    return result


def swap_comparison(comparison: dict[str, Any]) -> dict[str, Any]:
    """Swap sides; metric deltas and supporting-event sides swap with them."""
    result = copy.deepcopy(comparison)
    attempts = result.get("attempts") or []
    if len(attempts) == 2:
        result["attempts"] = [attempts[1], attempts[0]]
    for row in result.get("metrics") or []:
        row["left"], row["right"] = row.get("right"), row.get("left")
        left, right = row["left"], row["right"]
        if isinstance(left, (int, float)) and isinstance(right, (int, float)):
            row["delta"] = right - left
            row["delta_percent"] = (row["delta"] / left * 100) if left != 0 else None
        else:
            row["delta"] = None
            row["delta_percent"] = None
        support = row.get("supporting_event_ids") or {}
        row["supporting_event_ids"] = {"left": support.get("right") or [],
                                       "right": support.get("left") or []}
        if isinstance(row.get("source"), dict):
            row["source"] = {"left": row["source"].get("right"),
                             "right": row["source"].get("left")}
        if isinstance(row.get("coverage"), dict):
            row["coverage"] = {"left": row["coverage"].get("right"),
                               "right": row["coverage"].get("left")}
    if isinstance(result.get("counts"), dict):
        result["counts"] = {"left": result["counts"].get("right"),
                            "right": result["counts"].get("left")}
    return result


def share_link(base_url: str, comparison: dict[str, Any]) -> dict[str, Any]:
    """A link to authorized stored attempts only. Local attachments stay
    out of the URL; ``requires_reattachment`` says one was present. A side
    the viewer may no longer access refuses without leaking its identity."""
    attempts = comparison.get("attempts") or []
    for attempt in attempts:
        if attempt.get("accessible") is False or attempt.get("restricted"):
            return {"ok": False, "url": None, "requires_reattachment": False,
                    "errors": [{"code": "trajectory_restricted",
                                "message": "An attempt in this comparison is not "
                                           "available to you."}]}
    params: dict[str, str] = {}
    for idx, attempt in enumerate(attempts[:2]):
        side = "left" if idx == 0 else "right"
        identity = attempt.get("identity") or {}
        attempt_id = identity.get("attempt_id") or attempt.get("id")
        if attempt_id:
            params[f"{side}_id"] = str(attempt_id)
        if attempt.get("source"):
            params[f"{side}_source"] = str(attempt["source"])
    separator = "&" if "?" in base_url else "?"
    return {"ok": True, "url": base_url + separator + urlencode(params),
            "requires_reattachment": any(a.get("attachment") for a in attempts),
            "errors": []}


def export_json(comparison: dict[str, Any]) -> str:
    """Downloadable JSON: redacted, deterministic key order."""
    return json.dumps(redact(copy.deepcopy(comparison)), indent=2, sort_keys=True)


def export_html(comparison: dict[str, Any]) -> str:
    """Standalone offline HTML: escaped, redacted, no remote resources."""
    safe = redact(copy.deepcopy(comparison))
    parts = ["<!DOCTYPE html>", '<html lang="en"><head><meta charset="utf-8">',
             "<title>Trajectory comparison</title>",
             "<style>body{font-family:system-ui,sans-serif}table{border-collapse:collapse}"
             "td,th{border:1px solid #999;padding:4px 8px}</style></head><body>",
             "<h1>Trajectory comparison</h1>"]
    for idx, attempt in enumerate(safe.get("attempts") or []):
        identity = attempt.get("identity") or {}
        parts.append(f"<h2>{'Left' if idx == 0 else 'Right'} attempt "
                     f"{html.escape(str(identity.get('attempt_id') or ''))}</h2>")
        _, events = _events(attempt)
        parts.append("<ul>")
        for event in events:
            label = " ".join(str(event.get(k) or "") for k in
                             ("id", "type", "kind", "target", "path", "status", "error"))
            parts.append(f"<li>{html.escape(label.strip())}</li>")
        parts.append("</ul>")
    if safe.get("metrics"):
        parts.append("<table><tr><th>Metric</th><th>Left</th><th>Right</th>"
                     "<th>Delta</th></tr>")
        for row in safe["metrics"]:
            cells = "".join(
                f"<td>{html.escape('unavailable' if row.get(k) is None else str(row[k]))}</td>"
                for k in ("metric", "left", "right", "delta"))
            parts.append(f"<tr>{cells}</tr>")
        parts.append("</table>")
    for flag in safe.get("flags") or []:
        parts.append(f"<p>{html.escape(str(flag.get('message') or flag.get('code') or ''))}</p>")
    parts.append("</body></html>")
    return "\n".join(parts)


def main(argv: list[str] | None = None) -> int:
    """CLI comparison using the same engine: JSON payload on stdin with
    ``comparison``, optional ``filters`` and ``swap``; JSON on stdout."""
    payload = json.load(sys.stdin)
    comparison = payload["comparison"]
    if payload.get("swap"):
        comparison = swap_comparison(comparison)
    filters = payload.get("filters") or {}
    result = filter_comparison(
        comparison, action_types=filters.get("action_types"),
        file=filters.get("file"), errors_only=bool(filters.get("errors_only")))
    json.dump(redact(result), sys.stdout, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
