"""Filter, share and export a trajectory comparison (#126).

A comparison document pairs two attempts (``attempts``), the metric rows that
compare them (``metrics``) and the flags raised while pairing (``flags``).
Every function here reads that document and returns a new one; the input is
never mutated.

* :func:`filter_comparison` narrows both lanes by action type, file and
  errors -- all given criteria must match -- and reports the filtered count
  beside the full total for each lane. A metric's supporting event ids are
  pruned to the events that survive, with ``supporting_counts`` keeping the
  filtered and full counts apart. No criteria means a reset: the full
  comparison comes back.
* :func:`swap_comparison` exchanges the two sides -- attempts, metric values,
  supporting ids, sources and coverage -- and recomputes each delta against
  the new baseline, so a swapped comparison reads exactly like one built the
  other way around.
* :func:`share_link` builds a link that carries only the stored attempt ids
  and sources. Local attachment content and names never enter the URL; their
  presence is reported as ``requires_reattachment`` so the recipient knows to
  attach the trace again. A side the viewer may not see refuses the link
  outright, naming the side and nothing else.
* :func:`export_json` and :func:`export_html` write the comparison out
  redacted: tool input/output, arguments and raw payloads are dropped, and
  secret keys and secret-looking strings become ``[redacted]``. The JSON is
  deterministic (sorted keys) and round-trips; the HTML is a standalone
  offline document -- no remote resources, no script, no ``src=`` -- with all
  untrusted text escaped.

Run as ``python -m nimbus.agentjobs.trajectory_export`` the module reads
``{comparison, filters?, swap?}`` as JSON on stdin and writes the same
engine's filtered/swapped comparison as redacted JSON on stdout, so the CLI
and the UI apply identical rules.
"""

from __future__ import annotations

import copy
import html
import json
import re
from collections.abc import Mapping
from typing import Any, TextIO
from urllib.parse import urlencode

from nimbus.agentjobs.trajectory_metrics import normalize_path

#: Event keys whose values never leave an export (#122 redaction ruling:
#: native tool input/output is recorded verbatim, so secrets a tool was
#: handed must not be echoed back). Matched exactly, case-insensitively.
_DROP_KEYS = frozenset({"input", "output", "arguments", "args", "raw"})

#: Keys whose whole value is replaced by ``[redacted]`` in an export.
_SECRET_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "api-key",
        "api_secret",
        "apisecret",
        "authorization",
        "auth",
        "password",
        "passwd",
        "secret",
        "client_secret",
        "secret_key",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "private_key",
        "access_key",
    }
)

#: Secret-looking substrings inside string values: ``Authorization: Bearer
#: …``, ``Bearer …``, ``api_key=…``/``password: …`` style assignments and
#: ``sk-…`` keys. The whole match becomes ``[redacted]``.
_SECRET_RE = re.compile(
    r"(?i)authorization\s*[:=]\s*(?:bearer\s+)?\S+|bearer\s+\S+"
    r"|(?:api[_-]?key|password|secret|token)\s*[:=]\s*\S+"
    r"|sk-[A-Za-z0-9_-]{4,}"
)

_TEST_RE = re.compile(r"\b(pytest|vitest|jest|npm test|go test|cargo test)\b")
_FAILED_STATUSES = ("failed", "error", "failure")
_REDACTED = "[redacted]"
_SIDES = ("left", "right")


# --------------------------------------------------------------------------- #
# Redaction (shared by both exports)
# --------------------------------------------------------------------------- #


def _redact(value: Any) -> Any:
    """A redacted deep copy: drop payload keys, mask secret keys and strings.

    Builds new containers throughout, so the input is never mutated.
    """
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if lowered in _DROP_KEYS:
                continue
            out[str(key)] = _REDACTED if lowered in _SECRET_KEYS else _redact(item)
        return out
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        return _SECRET_RE.sub(_REDACTED, value)
    return value


def export_json(comparison: Any) -> str:
    """The comparison as deterministic, redacted JSON (sorted keys).

    Round-trips through ``json.loads``; the input is not mutated.
    """
    return json.dumps(_redact(comparison), sort_keys=True, default=str)


# --------------------------------------------------------------------------- #
# Event helpers (shared by filter and swap)
# --------------------------------------------------------------------------- #


def _event_list(attempt: Any) -> tuple[list[Any], str | None]:
    """An attempt's event list and the key it lives under (``events``/``steps``)."""
    if not isinstance(attempt, Mapping):
        return [], None
    for key in ("events", "steps"):
        value = attempt.get(key)
        if isinstance(value, list):
            return value, key
    return [], None


def _event_id(event: Any) -> Any:
    """The identifier a supporting-event list would reference for this event."""
    if not isinstance(event, Mapping):
        return None
    for key in ("id", "source_id"):
        value = event.get(key)
        if value is not None:
            return value
    return None


def _raw_type(event: Any) -> str:
    """The event's own type name, lowercased (``type``/``action``/``kind``/``name``)."""
    if not isinstance(event, Mapping):
        return ""
    for key in ("type", "action", "kind", "name"):
        value = event.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return ""


def _category(event: Any) -> str | None:
    """The #124 action category of an event (read/edit/command/test), else its type."""
    low = _raw_type(event)
    target = str(event.get("target") or "").lower() if isinstance(event, Mapping) else ""
    if low == "test" or _TEST_RE.search(target):
        return "test"
    if any(k in low for k in ("edit", "write", "patch", "str_replace", "create_file")):
        return "edit"
    if any(k in low for k in ("read", "view", "cat", "open_file")):
        return "read"
    if any(k in low for k in ("command", "bash", "shell", "exec", "run")):
        return "command"
    return low or None


def _event_paths(event: Any) -> set[str]:
    """Every normalized path the event names (path/file/file_path/target, input too)."""
    paths: set[str] = set()
    if not isinstance(event, Mapping):
        return paths
    fields: list[Any] = [event]
    inner = event.get("input")
    if isinstance(inner, Mapping):
        fields.append(inner)
    for field in fields:
        for key in ("path", "file", "file_path", "target"):
            normalized = normalize_path(field.get(key))
            if normalized:
                paths.add(normalized)
    return paths


def _failed(event: Any) -> bool:
    """Whether the event records an error, by the same rule the metrics use."""
    if not isinstance(event, Mapping):
        return False
    return bool(event.get("error")) or str(event.get("status") or "").lower() in _FAILED_STATUSES


def _normalize_types(action_types: Any) -> frozenset[str]:
    """The requested action types as a lowercased set; a bare string is one type."""
    if action_types is None:
        return frozenset()
    if isinstance(action_types, str):
        action_types = [action_types]
    if not isinstance(action_types, (list, tuple, set, frozenset)):
        return frozenset()
    return frozenset(str(item).strip().lower() for item in action_types if str(item).strip())


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# --------------------------------------------------------------------------- #
# Filtering
# --------------------------------------------------------------------------- #


def _matches(event: Any, types: frozenset[str], wanted_file: str | None, errors_only: bool) -> bool:
    """Whether an event survives every given criterion (all of them, not any)."""
    if not types and wanted_file is None and not errors_only:
        return True
    if not isinstance(event, Mapping):
        return False
    if types and _raw_type(event) not in types and _category(event) not in types:
        return False
    if wanted_file is not None and wanted_file not in _event_paths(event):
        return False
    return not (errors_only and not _failed(event))


def filter_comparison(
    comparison: Any,
    *,
    action_types: Any = None,
    file: Any = None,
    errors_only: bool = False,
) -> dict[str, Any]:
    """Both lanes filtered by action type, file and errors, with counts.

    All given criteria must match for an event to survive. The result carries
    ``counts`` (``filtered`` beside ``total`` per side) and ``filters`` (what
    was applied); each metric's ``supporting_event_ids`` keeps only the ids of
    surviving events, with ``supporting_counts`` per side. With no criteria
    nothing is removed -- a reset returns the full comparison. The input is
    not mutated.
    """
    out = copy.deepcopy(comparison) if isinstance(comparison, Mapping) else {}
    types = _normalize_types(action_types)
    wanted_file = normalize_path(file) if isinstance(file, str) else None
    active = bool(types) or wanted_file is not None or bool(errors_only)

    attempts = out.get("attempts")
    attempts = attempts if isinstance(attempts, list) else []
    counts: dict[str, dict[str, int]] = {}
    kept_ids: dict[str, set[str] | None] = {}
    for index, side in enumerate(_SIDES):
        attempt = attempts[index] if index < len(attempts) else None
        events, key = _event_list(attempt)
        kept = [e for e in events if _matches(e, types, wanted_file, errors_only)]
        if isinstance(attempt, dict) and key is not None:
            attempt[key] = kept
        counts[side] = {"filtered": len(kept), "total": len(events)}
        kept_ids[side] = (
            {str(_event_id(e)) for e in kept if _event_id(e) is not None}
            if key is not None
            else None
        )
    out["counts"] = counts
    out["filters"] = {
        "action_types": sorted(types) if types else None,
        "file": wanted_file,
        "errors_only": bool(errors_only),
    }

    metrics_value = out.get("metrics")
    metrics = (
        metrics_value
        if isinstance(metrics_value, list)
        else metrics_value.get("rows")
        if isinstance(metrics_value, dict)
        else None
    )
    if isinstance(metrics, list):
        for row in metrics:
            if not isinstance(row, dict):
                continue
            support = row.get("supporting_event_ids")
            if not isinstance(support, Mapping):
                continue
            supporting_counts: dict[str, dict[str, int]] = {}
            for side in _SIDES:
                ids = support.get(side)
                if not isinstance(ids, list):
                    continue
                surviving = kept_ids.get(side)
                # A lane with no event list had nothing filtered out of it, and
                # a reset removes nothing, so those ids are kept whole.
                pruned = (
                    [i for i in ids if str(i) in surviving]
                    if active and surviving is not None
                    else list(ids)
                )
                row["supporting_event_ids"][side] = pruned
                supporting_counts[side] = {"filtered": len(pruned), "total": len(ids)}
            if supporting_counts:
                row["supporting_counts"] = supporting_counts
    return out


# --------------------------------------------------------------------------- #
# Swapping
# --------------------------------------------------------------------------- #


def _swap_sides(value: Any) -> Any:
    """Exchange the ``left``/``right`` entries of a side-keyed mapping."""
    if isinstance(value, Mapping) and ("left" in value or "right" in value):
        swapped = dict(value)
        swapped["left"], swapped["right"] = value.get("right"), value.get("left")
        return swapped
    return value


def swap_comparison(comparison: Any) -> dict[str, Any]:
    """The comparison with its two sides exchanged, deltas recomputed.

    Attempts swap places; each metric's ``left``/``right``, supporting ids,
    supporting counts, source and coverage swap with them. ``delta`` and
    ``delta_percent`` are recomputed against the new left (the baseline):
    the percent is ``None`` when the baseline is zero or either side is not a
    number. The input is not mutated.
    """
    out = copy.deepcopy(comparison) if isinstance(comparison, Mapping) else {}
    attempts = out.get("attempts")
    if isinstance(attempts, list):
        out["attempts"] = list(reversed(attempts))
    if "counts" in out:
        out["counts"] = _swap_sides(out["counts"])

    metrics_value = out.get("metrics")
    metrics = (
        metrics_value
        if isinstance(metrics_value, list)
        else metrics_value.get("rows")
        if isinstance(metrics_value, dict)
        else None
    )
    if isinstance(metrics, list):
        for row in metrics:
            if not isinstance(row, dict):
                continue
            row["left"], row["right"] = row.get("right"), row.get("left")
            for key in ("supporting_event_ids", "supporting_counts", "source", "coverage"):
                if key in row:
                    row[key] = _swap_sides(row[key])
            left, right = row.get("left"), row.get("right")
            numeric = _is_number(left) and _is_number(right)
            row["delta"] = (right - left) if numeric else None
            row["delta_percent"] = (right - left) / left * 100 if numeric and left != 0 else None
    return out


# --------------------------------------------------------------------------- #
# Share links
# --------------------------------------------------------------------------- #


def _side_ref(comparison: Mapping[str, Any], attempt: Any, side: str) -> tuple[Any, Any]:
    """The stored id and source for one side, from the attempt or the document."""
    attempt_id = source = None
    if isinstance(attempt, Mapping):
        identity = attempt.get("identity")
        if isinstance(identity, Mapping):
            attempt_id = identity.get("attempt_id")
        if attempt_id is None:
            attempt_id = attempt.get("attempt_id")
        if attempt_id is None:
            attempt_id = attempt.get("id")
        source = attempt.get("source")
    if attempt_id is None:
        attempt_id = comparison.get(f"{side}_id")
    if source is None:
        source = comparison.get(f"{side}_source")
    return attempt_id, source


def _restricted(attempt: Any) -> bool:
    """Whether the viewer may not see this side (``accessible: false``/restricted)."""
    if not isinstance(attempt, Mapping):
        return False
    accessible = attempt.get("accessible")
    if accessible is False:
        return True
    if isinstance(accessible, str) and accessible.strip().lower() == "restricted":
        return True
    return bool(attempt.get("restricted"))


def share_link(base_url: str, comparison: Any) -> dict[str, Any]:
    """A link to the stored attempts, or a refusal that leaks nothing.

    The URL carries only ``left_id``/``right_id``/``left_source``/
    ``right_source`` as recorded in the comparison. A local attachment never
    enters the URL; its presence sets ``requires_reattachment`` so the
    recipient knows to attach the trace again. A side marked
    ``accessible: false`` (or restricted) refuses the link with error code
    ``trajectory_restricted``, naming the side and no identity.
    """
    document = comparison if isinstance(comparison, Mapping) else {}
    attempts = document.get("attempts")
    attempts = attempts if isinstance(attempts, list) else []
    errors: list[dict[str, str]] = []
    requires_reattachment = False
    refs: dict[str, tuple[Any, Any]] = {}
    for index, side in enumerate(_SIDES):
        attempt = attempts[index] if index < len(attempts) else None
        if isinstance(attempt, Mapping) and attempt.get("attachment"):
            requires_reattachment = True
        if _restricted(attempt):
            errors.append(
                {
                    "code": "trajectory_restricted",
                    "message": f"The {side} attempt is not available to you",
                }
            )
            continue
        attempt_id, source = _side_ref(document, attempt, side)
        if attempt_id is None or str(attempt_id) == "":
            errors.append(
                {
                    "code": "trajectory_id_required",
                    "message": f"The {side} attempt needs a stored id to link to",
                }
            )
            continue
        if source is None or str(source) == "":
            errors.append(
                {
                    "code": "trajectory_source_required",
                    "message": f"The {side} attempt needs a stored source to link to",
                }
            )
            continue
        refs[side] = (attempt_id, source)

    if errors:
        return {
            "ok": False,
            "url": None,
            "requires_reattachment": requires_reattachment,
            "errors": errors,
        }
    query = urlencode(
        {
            "left_id": refs["left"][0],
            "right_id": refs["right"][0],
            "left_source": refs["left"][1],
            "right_source": refs["right"][1],
        }
    )
    separator = "&" if "?" in str(base_url) else "?"
    return {
        "ok": True,
        "url": f"{base_url}{separator}{query}",
        "requires_reattachment": requires_reattachment,
        "errors": [],
    }


# --------------------------------------------------------------------------- #
# Standalone HTML export
# --------------------------------------------------------------------------- #

_STYLE = """\
body { font-family: system-ui, sans-serif; margin: 2rem; color: #1f2933; }
h1 { font-size: 1.35rem; }
h2 { font-size: 1.05rem; margin: 1.25rem 0 0.5rem; }
h3 { font-size: 0.95rem; margin: 0.75rem 0 0.25rem; }
table { border-collapse: collapse; margin: 0.5rem 0 1rem; }
th, td { border: 1px solid #cbd2d9; padding: 0.25rem 0.5rem; text-align: left;
       vertical-align: top; font-size: 0.875rem; }
th { background: #f5f7fa; }
.lanes { display: flex; gap: 1.5rem; flex-wrap: wrap; }
.lane { flex: 1 1 22rem; }
.muted { color: #616e7c; }
"""


def _text(value: Any) -> str:
    """A value as display text; structures render as deterministic JSON."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (Mapping, list, tuple)):
        return json.dumps(value, sort_keys=True, default=str)
    return str(value)


def _esc(value: Any) -> str:
    """Untrusted text as HTML content, with resource-loading substrings defused.

    Everything is entity-escaped, and ``http(s)://``/``src=`` inside the text
    are written with numeric entities so the document source contains no
    remote URL and no ``src=`` -- it loads nothing and runs nothing offline.
    """
    escaped = html.escape(_text(value), quote=True)
    escaped = re.sub(r"(?i)(https?)://", lambda m: m.group(1) + "&#58;//", escaped)
    return re.sub(r"(?i)(src)=", lambda m: m.group(1) + "&#61;", escaped)


def _metric_cell(value: Any) -> str:
    """A metric value as a cell: unavailable is shown, never read as zero."""
    return "unavailable" if value is None else _text(value)


def _flags_html(flags: Any) -> list[str]:
    parts = ["<h2>Flags</h2>"]
    if not isinstance(flags, list) or not flags:
        parts.append('<p class="muted">No flags.</p>')
        return parts
    parts.append("<ul>")
    for flag in flags:
        if isinstance(flag, Mapping):
            code = flag.get("code")
            severity = flag.get("severity")
            message = flag.get("message")
            parts.append(
                f"<li><strong>{_esc(code)}</strong> ({_esc(severity)}): {_esc(message)}</li>"
            )
        else:
            parts.append(f"<li>{_esc(flag)}</li>")
    parts.append("</ul>")
    return parts


def _attempt_html(side: str, attempt: Any, counts: Any) -> list[str]:
    parts = ['<section class="lane">', f"<h2>{side.capitalize()} attempt</h2>"]
    if isinstance(counts, Mapping):
        parts.append(
            '<p class="muted">'
            f"Showing {_esc(counts.get('filtered'))} of {_esc(counts.get('total'))} "
            "events after filtering.</p>"
        )
    rows: list[str] = []
    identity = attempt.get("identity") if isinstance(attempt, Mapping) else None
    if isinstance(identity, Mapping):
        for key, value in identity.items():
            rows.append(f"<tr><td>{_esc(key)}</td><td>{_esc(value)}</td></tr>")
    if isinstance(attempt, Mapping):
        for key in ("source", "evidence_level", "starting_revision"):
            if key in attempt:
                rows.append(f"<tr><td>{_esc(key)}</td><td>{_esc(attempt.get(key))}</td></tr>")
        outcome = attempt.get("outcome")
        if isinstance(outcome, Mapping):
            for key, value in outcome.items():
                rows.append(
                    f"<tr><td>{_esc('outcome.' + str(key))}</td><td>{_esc(value)}</td></tr>"
                )
    if rows:
        parts.append("<table>" + "".join(rows) + "</table>")

    events, key = _event_list(attempt)
    parts.append(f"<h3>{'Steps' if key == 'steps' else 'Events'}</h3>")
    if not events:
        parts.append('<p class="muted">No events recorded.</p>')
    else:
        parts.append(
            "<table><tr><th>id</th><th>type</th><th>path</th><th>target</th>"
            "<th>status</th><th>error</th></tr>"
        )
        for event in events:
            if not isinstance(event, Mapping):
                parts.append(f'<tr><td colspan="6">{_esc(event)}</td></tr>')
                continue
            path = next(
                (event.get(k) for k in ("path", "file", "file_path") if event.get(k)),
                None,
            )
            cells = (
                _event_id(event),
                _raw_type(event),
                path,
                event.get("target"),
                event.get("status"),
                event.get("error"),
            )
            parts.append("<tr>" + "".join(f"<td>{_esc(cell)}</td>" for cell in cells) + "</tr>")
        parts.append("</table>")
    parts.append("</section>")
    return parts


def _metrics_html(metrics: Any) -> list[str]:
    parts = ["<h2>Metrics</h2>"]
    if isinstance(metrics, dict):
        metrics = metrics.get("rows")
    if not isinstance(metrics, list) or not metrics:
        parts.append('<p class="muted">No metrics.</p>')
        return parts
    parts.append(
        "<table><tr><th>Metric</th><th>Left</th><th>Right</th><th>Delta</th><th>Delta %</th></tr>"
    )
    for row in metrics:
        if not isinstance(row, Mapping):
            parts.append(f'<tr><td colspan="5">{_esc(row)}</td></tr>')
            continue
        name = _text(row.get("metric"))
        unit = row.get("unit")
        label = f"{name} ({_text(unit)})" if unit is not None else name
        parts.append(
            "<tr>"
            f"<td>{_esc(label)}</td>"
            f"<td>{_esc(_metric_cell(row.get('left')))}</td>"
            f"<td>{_esc(_metric_cell(row.get('right')))}</td>"
            f"<td>{_esc(_metric_cell(row.get('delta')))}</td>"
            f"<td>{_esc(_metric_cell(row.get('delta_percent')))}</td>"
            "</tr>"
        )
    parts.append("</table>")
    return parts


def export_html(comparison: Any) -> str:
    """The comparison as a standalone offline HTML document, redacted.

    No remote resources, no script and no ``src=`` appear in the document;
    all untrusted text is HTML-escaped. The input is not mutated.
    """
    red = _redact(comparison if isinstance(comparison, Mapping) else {})
    attempts = red.get("attempts")
    attempts = attempts if isinstance(attempts, list) else []
    counts = red.get("counts")
    parts = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        "<title>Trajectory comparison</title>",
        f"<style>{_STYLE}</style>",
        "</head>",
        "<body>",
        "<h1>Trajectory comparison</h1>",
    ]
    parts.extend(_flags_html(red.get("flags")))
    parts.append('<div class="lanes">')
    for index, side in enumerate(_SIDES):
        attempt = attempts[index] if index < len(attempts) else None
        side_counts = counts.get(side) if isinstance(counts, Mapping) else None
        parts.extend(_attempt_html(side, attempt, side_counts))
    parts.append("</div>")
    parts.extend(_metrics_html(red.get("metrics")))
    parts.extend(["</body>", "</html>", ""])
    return "\n".join(parts)


# --------------------------------------------------------------------------- #
# CLI: the same engine over stdin/stdout
# --------------------------------------------------------------------------- #


def main(stdin: TextIO, stdout: TextIO, stderr: TextIO) -> int:
    """Read ``{comparison, filters?, swap?}`` on stdin, write redacted JSON.

    ``filters`` (when given as an object) applies :func:`filter_comparison`
    with its ``action_types``/``file``/``errors_only``; a truthy ``swap``
    then applies :func:`swap_comparison`. The result is written as the same
    redacted JSON :func:`export_json` produces, so CLI and UI agree.
    """
    try:
        payload = json.loads(stdin.read())
    except ValueError:
        stderr.write("trajectory_export: stdin is not valid JSON\n")
        return 2
    if not isinstance(payload, Mapping) or not isinstance(payload.get("comparison"), Mapping):
        stderr.write("trajectory_export: stdin must be a JSON object with a 'comparison' object\n")
        return 2
    result: Any = payload["comparison"]
    filters = payload.get("filters")
    if isinstance(filters, Mapping):
        result = filter_comparison(
            result,
            action_types=filters.get("action_types"),
            file=filters.get("file"),
            errors_only=bool(filters.get("errors_only") or False),
        )
    if payload.get("swap"):
        result = swap_comparison(result)
    stdout.write(export_json(result) + "\n")
    return 0


if __name__ == "__main__":  # pragma: no cover - a thin wrapper for offline use
    import sys

    sys.exit(main(sys.stdin, sys.stdout, sys.stderr))
