"""Filter, share and export a trajectory comparison (#126, part of #114).

The comparison document this module works on pairs two attempts (``left``
and ``right``) with the metric rows and flags a comparison carries::

    {attempts: [{identity: {attempt_id, ...}, source, accessible?,
                 attachment?, steps|events: [{id, type, path?, target?,
                 status?, error?}]},
                ...],
     metrics: [{metric, left, right, delta, delta_percent,
                supporting_event_ids: {left: [], right: []}, ...}],
     flags: [...]}

Every function is pure: inputs are never mutated, and each returns a new
document.

* :func:`filter_comparison` filters both lanes by action type, file and
  errors (all given criteria must hold), keeps each metric's supporting
  event ids to the events that survived, and reports ``counts``
  (``filtered`` vs ``total`` per side) so a filtered view is
  distinguishable from the full totals. No criteria means reset: the full
  comparison.
* :func:`swap_comparison` exchanges the two sides -- attempts, metric
  left/right values, supporting ids, source and coverage -- and recomputes
  ``delta``/``delta_percent`` against the new baseline (the percent is
  ``None`` on a zero baseline, never infinite).
* :func:`share_link` builds a link that carries only the stored attempt
  ids and sources. Local attachment content and names never enter the URL;
  their presence sets ``requires_reattachment``. A side marked
  ``accessible: False`` or restricted is refused with
  ``trajectory_restricted``, naming the side and nothing else.
* :func:`export_json` and :func:`export_html` write the comparison
  redacted: ``input``/``output``/``arguments``/``args``/``raw`` keys are
  dropped, secret keys and secret patterns become ``[redacted]``. The JSON
  is deterministic (sorted keys) and round-trips; the HTML is standalone
  and offline -- no script, no remote resources, untrusted text escaped.

Run as ``python -m nimbus.agentjobs.trajectory_export`` it reads one JSON
object on stdin (``{comparison, filters?, swap?}``) and writes the same
engine's filtered/swapped comparison as redacted JSON on stdout, so the
CLI and any other caller agree by construction.
"""

from __future__ import annotations

import copy
import html
import json
import re
import sys
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlencode

from nimbus.agentjobs.trajectory_metrics import _classify, _failed, normalize_path

#: Event-list keys an attempt may carry, in priority order: ``events``
#: (an attached or normalized event list) before ``steps``.
_EVENT_KEYS = ("events", "steps")

#: Keys whose values never leave in an export: native tool input/output is
#: recorded verbatim by the runner, so secrets a tool was handed must not
#: be echoed back (#122 redaction ruling).
_DROP_KEYS = frozenset({"input", "output", "arguments", "args", "raw"})

#: Keys whose *value* is a secret whatever it holds.
_SECRET_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "api-key",
        "authorization",
        "password",
        "passwd",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "private_key",
        "client_secret",
        "x_api_key",
    }
)

#: Secret *patterns* inside string values: ``Authorization: Bearer ...``,
#: ``Bearer ...``, ``api_key=...``/``password: ...`` and ``sk-...`` keys.
_SECRET_RE = re.compile(
    r"(?i)authorization\s*[:=]\s*(?:bearer\s+)?\S+|bearer\s+\S+"
    r"|(?:api[_-]?key|password|secret|token)\s*[:=]\s*\S+"
    r"|\bsk-[A-Za-z0-9_-]{4,}"
)

#: URL schemes and attribute openers that must not survive into the
#: standalone HTML export, even inside escaped text.
_URL_SCHEME_RE = re.compile(r"(?i)https?://")
_SRC_ATTR_RE = re.compile(r"(?i)src=")

REDACTED = "[redacted]"


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _event_id(event: Mapping[str, Any]) -> Any:
    """The identifier a supporting-event id would reference."""
    identifier = event.get("id")
    if identifier is None:
        identifier = event.get("source_id")
    return identifier


def _event_path(event: Mapping[str, Any]) -> str | None:
    """The file an event touched, normalized; ``target`` counts too."""
    for key in ("path", "file", "file_path", "target"):
        if event.get(key):
            return normalize_path(event[key])
    raw_input = event.get("input")
    if isinstance(raw_input, Mapping):
        for key in ("path", "file", "file_path"):
            if raw_input.get(key):
                return normalize_path(raw_input[key])
    return None


def _event_labels(event: Mapping[str, Any]) -> set[str]:
    """Every name an event answers to: its raw types and its action class."""
    labels: set[str] = set()
    for key in ("type", "action", "name", "kind"):
        raw = event.get(key)
        if isinstance(raw, str) and raw.strip():
            labels.add(raw.strip().lower())
    classified = _classify(dict(event))
    if classified:
        labels.add(str(classified).lower())
    return labels


def _wanted_types(action_types: Any) -> set[str] | None:
    """The action types asked for, raw and classified; ``None`` = no filter."""
    if action_types is None:
        return None
    if isinstance(action_types, str):
        action_types = [action_types]
    if not isinstance(action_types, (list, tuple, set)):
        return None
    wanted: set[str] = set()
    for item in action_types:
        if not isinstance(item, str) or not item.strip():
            continue
        wanted.add(item.strip().lower())
        classified = _classify({"type": item})
        if classified:
            wanted.add(str(classified).lower())
    return wanted or None


def _matches(
    event: Mapping[str, Any],
    wanted_types: set[str] | None,
    wanted_file: str | None,
    errors_only: bool,
) -> bool:
    """All given criteria must hold for an event to survive."""
    if wanted_types and not (_event_labels(event) & wanted_types):
        return False
    if wanted_file is not None:
        path = _event_path(event)
        if path is None or not (path == wanted_file or path.endswith("/" + wanted_file)):
            return False
    return not (errors_only and not _failed(dict(event)))


def _attempts_of(document: Mapping[str, Any]) -> list[Any]:
    attempts = document.get("attempts")
    return attempts if isinstance(attempts, list) else []


def _side_attempt(document: Mapping[str, Any], index: int) -> Mapping[str, Any]:
    attempts = _attempts_of(document)
    if index < len(attempts) and isinstance(attempts[index], Mapping):
        return attempts[index]
    return {}


# --------------------------------------------------------------------------- #
# Filtering
# --------------------------------------------------------------------------- #


def filter_comparison(
    comparison: Any,
    *,
    action_types: Any = None,
    file: Any = None,
    errors_only: Any = False,
) -> dict[str, Any]:
    """Filter both lanes; no criteria means reset (the full comparison).

    An event survives when every given criterion holds: its action type
    (raw type or the classified read/edit/command/test category) is among
    ``action_types``, its normalized path equals ``file`` or ends with
    ``/" + file`` (so ``a.py`` matches ``src/a.py``), and -- with
    ``errors_only`` -- it failed. Metric ``supporting_event_ids`` keep only
    ids whose event survived, with ``supporting_counts`` (``filtered`` vs
    ``total``) per side; lane ``counts`` do the same for the events
    themselves. The input is not mutated.
    """
    data = copy.deepcopy(comparison) if isinstance(comparison, Mapping) else {}
    wanted_types = _wanted_types(action_types)
    wanted_file = normalize_path(file) if isinstance(file, str) else None
    only_errors = _as_bool(errors_only)
    active = bool(wanted_types) or wanted_file is not None or only_errors

    counts: dict[str, Any] = {}
    surviving_ids: dict[str, set[Any]] = {}
    attempts = data.get("attempts")
    attempts = attempts if isinstance(attempts, list) else []
    for index, side in ((0, "left"), (1, "right")):
        raw_attempt = attempts[index] if index < len(attempts) else None
        attempt = raw_attempt if isinstance(raw_attempt, dict) else None
        total = 0
        kept_count = 0
        ids: set[Any] = set()
        if attempt is not None:
            primary = next((key for key in _EVENT_KEYS if isinstance(attempt.get(key), list)), None)
            for key in _EVENT_KEYS:
                events = attempt.get(key)
                if not isinstance(events, list):
                    continue
                kept = [
                    event
                    for event in events
                    if not isinstance(event, Mapping)
                    or not active
                    or _matches(event, wanted_types, wanted_file, only_errors)
                ]
                attempt[key] = kept
                for event in kept:
                    if isinstance(event, Mapping):
                        identifier = _event_id(event)
                        if identifier is not None:
                            ids.add(identifier)
                if key == primary:
                    total, kept_count = len(events), len(kept)
        counts[side] = {"filtered": kept_count, "total": total}
        surviving_ids[side] = ids

    metrics = data.get("metrics")
    if isinstance(metrics, list):
        for row in metrics:
            if not isinstance(row, dict):
                continue
            supporting = row.get("supporting_event_ids")
            if not isinstance(supporting, Mapping):
                continue
            new_supporting = dict(supporting)
            supporting_counts: dict[str, Any] = {}
            for side in ("left", "right"):
                id_list = supporting.get(side)
                if not isinstance(id_list, list):
                    continue
                if active:
                    kept_ids = [i for i in id_list if i in surviving_ids[side]]
                else:
                    kept_ids = list(id_list)
                new_supporting[side] = kept_ids
                supporting_counts[side] = {
                    "filtered": len(kept_ids),
                    "total": len(id_list),
                }
            row["supporting_event_ids"] = new_supporting
            if supporting_counts:
                row["supporting_counts"] = supporting_counts

    if isinstance(action_types, str):
        action_types = [action_types]
    data["counts"] = counts
    data["filters"] = {
        "action_types": list(action_types) if isinstance(action_types, (list, tuple)) else None,
        "file": file if isinstance(file, str) else None,
        "errors_only": only_errors,
    }
    return data


# --------------------------------------------------------------------------- #
# Swapping sides
# --------------------------------------------------------------------------- #


def _recompute_delta(row: dict[str, Any]) -> None:
    """Delta and percent against the current left baseline, as the engine does."""
    left, right = row.get("left"), row.get("right")
    numeric = isinstance(left, (int, float)) and isinstance(right, (int, float))
    if numeric:
        delta = right - left
        row["delta"] = delta
        row["delta_percent"] = (delta / left * 100) if left != 0 else None
    else:
        row["delta"] = None
        row["delta_percent"] = None


def swap_comparison(comparison: Any) -> dict[str, Any]:
    """Exchange the two sides and recompute deltas against the new baseline.

    Attempts swap places; each metric row swaps ``left``/``right``, its
    supporting event ids, and the per-side ``source``/``coverage`` (and
    ``supporting_counts``) maps; ``delta`` and ``delta_percent`` are
    recomputed, the percent ``None`` when the new baseline is zero or the
    values are not numeric. A filtered comparison's lane ``counts`` swap
    too. The input is not mutated.
    """
    data = copy.deepcopy(comparison) if isinstance(comparison, Mapping) else {}
    attempts = data.get("attempts")
    if isinstance(attempts, list) and len(attempts) >= 2:
        attempts[0], attempts[1] = attempts[1], attempts[0]
    metrics = data.get("metrics")
    if isinstance(metrics, list):
        for row in metrics:
            if not isinstance(row, dict):
                continue
            if "left" in row or "right" in row:
                row["left"], row["right"] = row.get("right"), row.get("left")
            for key in ("supporting_event_ids", "source", "coverage", "supporting_counts"):
                sub = row.get(key)
                if isinstance(sub, dict) and ("left" in sub or "right" in sub):
                    sub["left"], sub["right"] = sub.get("right"), sub.get("left")
            _recompute_delta(row)
    counts = data.get("counts")
    if isinstance(counts, dict) and ("left" in counts or "right" in counts):
        counts["left"], counts["right"] = counts.get("right"), counts.get("left")
    return data


# --------------------------------------------------------------------------- #
# Share links
# --------------------------------------------------------------------------- #


def _restricted(attempt: Mapping[str, Any]) -> bool:
    """Whether a side may not be shared; names no identity either way."""
    accessible = attempt.get("accessible")
    if accessible is False:
        return True
    if isinstance(accessible, str) and accessible.strip().lower() == "restricted":
        return True
    if attempt.get("restricted"):
        return True
    access = attempt.get("access")
    return isinstance(access, str) and access.strip().lower() == "restricted"


def _stored_id(attempt: Mapping[str, Any]) -> Any:
    identity = attempt.get("identity")
    if isinstance(identity, Mapping) and identity.get("attempt_id") is not None:
        return identity.get("attempt_id")
    if attempt.get("attempt_id") is not None:
        return attempt.get("attempt_id")
    return attempt.get("id")


def share_link(base_url: str, comparison: Any) -> dict[str, Any]:
    """A link to the stored attempts, or a coded refusal.

    The URL carries only ``left_id``/``right_id``/``left_source``/
    ``right_source`` -- never attachment content or names. A side with a
    local attachment sets ``requires_reattachment`` so the recipient knows
    to attach it again. A side marked ``accessible: False`` or restricted
    refuses the whole link with ``trajectory_restricted``, naming the side
    and leaking no identity or secret.
    """
    document = comparison if isinstance(comparison, Mapping) else {}
    attempts = _attempts_of(document)
    sides = {side: _side_attempt(document, index) for index, side in ((0, "left"), (1, "right"))}
    requires_reattachment = any(
        isinstance(attempt, Mapping) and attempt.get("attachment") is not None
        for attempt in attempts
    )

    errors: list[dict[str, str]] = []
    for side in ("left", "right"):
        if _restricted(sides[side]):
            errors.append(
                {
                    "code": "trajectory_restricted",
                    "message": f"The {side} attempt is not available to you",
                }
            )
    if errors:
        return {
            "ok": False,
            "url": None,
            "requires_reattachment": requires_reattachment,
            "errors": errors,
        }

    params: dict[str, str] = {}
    stored_ids: list[Any] = []
    for side in ("left", "right"):
        attempt = sides[side]
        attempt_id = _stored_id(attempt)
        stored_ids.append(attempt_id)
        if attempt_id is not None:
            params[f"{side}_id"] = str(attempt_id)
        source = attempt.get("source")
        if source is not None:
            params[f"{side}_source"] = str(source)
    if all(attempt_id is None for attempt_id in stored_ids):
        return {
            "ok": False,
            "url": None,
            "requires_reattachment": requires_reattachment,
            "errors": [
                {
                    "code": "trajectory_id_required",
                    "message": "The comparison names no stored attempt to link to",
                }
            ],
        }

    base = str(base_url or "")
    query = urlencode(params)
    separator = "&" if "?" in base else "?"
    url = f"{base}{separator}{query}" if query else base
    return {
        "ok": True,
        "url": url,
        "requires_reattachment": requires_reattachment,
        "errors": [],
    }


# --------------------------------------------------------------------------- #
# Redaction and exports
# --------------------------------------------------------------------------- #


def _redact(value: Any) -> Any:
    """Recursively redacted copy: drop raw payload keys, mask secrets."""
    if isinstance(value, Mapping):
        redacted = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if lowered in _DROP_KEYS:
                continue
            if lowered in _SECRET_KEYS:
                redacted[key] = REDACTED
            else:
                redacted[key] = _redact(item)
        return redacted
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        return _SECRET_RE.sub(REDACTED, value)
    return value


def export_json(comparison: Any) -> str:
    """The comparison as deterministic, redacted JSON (sorted keys)."""
    document = comparison if isinstance(comparison, Mapping) else {}
    return json.dumps(_redact(document), sort_keys=True, indent=2, default=str)


_STYLE = """body { font-family: system-ui, sans-serif; margin: 2rem; color: #1a1a1a; }
h1 { font-size: 1.4rem; }
h2 { font-size: 1.1rem; margin-top: 1.5rem; }
h3 { font-size: 1rem; margin-bottom: 0.3rem; }
table { border-collapse: collapse; width: 100%; margin: 0.5rem 0; }
th, td { border: 1px solid #ccc; padding: 0.3rem 0.5rem; text-align: left;
         vertical-align: top; font-size: 0.85rem; }
th { background: #f0f0f0; }
.lanes { display: flex; gap: 1rem; flex-wrap: wrap; }
.lane { flex: 1 1 20rem; }
.flag { padding: 0.4rem 0.6rem; margin: 0.3rem 0; border-left: 4px solid #c00;
        background: #fdf0f0; }
.flag-info { border-left-color: #06c; background: #f0f6fd; }
.muted { color: #666; }"""


def _safe_text(value: Any) -> str:
    """Escape untrusted text and defang anything that could fetch remotely.

    HTML-escaped first, so no text can become markup; then URL schemes are
    defanged (``https://`` -> ``hxxps://``) and ``src=`` openers are
    broken with a character reference, so the standalone file contains no
    remote resource reference even as inert text.
    """
    if value is None:
        return ""
    text = html.escape(str(value), quote=True)
    text = _URL_SCHEME_RE.sub(
        lambda match: "hxxps://" if match.group(0).lower().startswith("https") else "hxxp://",
        text,
    )
    return _SRC_ATTR_RE.sub(lambda match: match.group(0)[:-1] + "&#61;", text)


def _supporting_cell(row: Mapping[str, Any], side: str) -> str:
    counts = row.get("supporting_counts")
    if isinstance(counts, Mapping) and isinstance(counts.get(side), Mapping):
        entry = counts[side]
        return f"{_safe_text(entry.get('filtered'))}/{_safe_text(entry.get('total'))}"
    supporting = row.get("supporting_event_ids")
    if isinstance(supporting, Mapping) and isinstance(supporting.get(side), list):
        return _safe_text(len(supporting[side]))
    return ""


def export_html(comparison: Any) -> str:
    """The comparison as one standalone, offline HTML file.

    Rendered from the redacted document: no script, no remote resource (no
    http(s) URL, no ``src=``), and every untrusted value HTML-escaped.
    """
    data = _redact(comparison if isinstance(comparison, Mapping) else {})
    parts = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<title>Trajectory comparison</title>",
        f"<style>{_STYLE}</style>",
        "</head>",
        "<body>",
        "<h1>Trajectory comparison</h1>",
    ]

    flags = data.get("flags")
    if isinstance(flags, list) and flags:
        parts.append("<h2>Flags</h2>")
        for flag in flags:
            if not isinstance(flag, Mapping):
                continue
            severity = str(flag.get("severity") or "")
            klass = "flag" if severity in ("mismatch", "error") else "flag flag-info"
            parts.append(
                f'<p class="{klass}"><strong>{_safe_text(flag.get("code"))}</strong> '
                f"{_safe_text(flag.get('message'))}</p>"
            )

    attempts = data.get("attempts")
    if isinstance(attempts, list):
        parts.append('<div class="lanes">')
        for index, side in ((0, "Left"), (1, "Right")):
            attempt = attempts[index] if index < len(attempts) else {}
            if not isinstance(attempt, Mapping):
                attempt = {}
            parts.append(f'<section class="lane"><h2>{side} attempt</h2>')
            identity = attempt.get("identity")
            if not isinstance(identity, Mapping):
                identity = {}
            parts.append("<table>")
            for label, key in (
                ("Attempt", "attempt_id"),
                ("Task", "task_id"),
                ("Benchmark", "benchmark_id"),
                ("Arm", "arm"),
                ("Trial", "trial"),
                ("Repository", "repository"),
                ("Issue", "issue"),
                ("Kind", "kind"),
            ):
                parts.append(f"<tr><th>{label}</th><td>{_safe_text(identity.get(key))}</td></tr>")
            parts.append(f"<tr><th>Source</th><td>{_safe_text(attempt.get('source'))}</td></tr>")
            outcome = attempt.get("outcome")
            if not isinstance(outcome, Mapping):
                outcome = {}
            parts.append(
                "<tr><th>Outcome</th><td>"
                f"{_safe_text(outcome.get('outcome_class') or outcome.get('status'))}"
                "</td></tr>"
            )
            parts.append("</table>")
            for key in _EVENT_KEYS:
                events = attempt.get(key)
                if not isinstance(events, list) or not events:
                    continue
                parts.append(f"<h3>{key.capitalize()}</h3>")
                parts.append(
                    "<table><tr><th>Id</th><th>Type</th><th>Path</th>"
                    "<th>Target</th><th>Status</th><th>Error</th><th>Summary</th></tr>"
                )
                for event in events:
                    if not isinstance(event, Mapping):
                        continue
                    cells = "".join(
                        f"<td>{_safe_text(event.get(field))}</td>"
                        for field in (
                            "id",
                            "type",
                            "path",
                            "target",
                            "status",
                            "error",
                            "summary",
                        )
                    )
                    parts.append(f"<tr>{cells}</tr>")
                parts.append("</table>")
            parts.append("</section>")
        parts.append("</div>")

    metrics = data.get("metrics")
    if isinstance(metrics, list) and metrics:
        parts.append("<h2>Metrics</h2>")
        parts.append(
            "<table><tr><th>Metric</th><th>Left</th><th>Right</th><th>Delta</th>"
            "<th>Delta %</th><th>Supporting (left)</th>"
            "<th>Supporting (right)</th></tr>"
        )
        for row in metrics:
            if not isinstance(row, Mapping):
                continue
            parts.append(
                "<tr>"
                f"<td>{_safe_text(row.get('metric'))}</td>"
                f"<td>{_safe_text(row.get('left'))}</td>"
                f"<td>{_safe_text(row.get('right'))}</td>"
                f"<td>{_safe_text(row.get('delta'))}</td>"
                f"<td>{_safe_text(row.get('delta_percent'))}</td>"
                f"<td>{_supporting_cell(row, 'left')}</td>"
                f"<td>{_supporting_cell(row, 'right')}</td>"
                "</tr>"
            )
        parts.append("</table>")

    counts = data.get("counts")
    if isinstance(counts, Mapping):
        parts.append("<h2>Filtered counts</h2>")
        parts.append("<table><tr><th>Side</th><th>Filtered</th><th>Total</th></tr>")
        for side in ("left", "right"):
            entry = counts.get(side)
            if isinstance(entry, Mapping):
                parts.append(
                    f"<tr><td>{side}</td><td>{_safe_text(entry.get('filtered'))}</td>"
                    f"<td>{_safe_text(entry.get('total'))}</td></tr>"
                )
        parts.append("</table>")

    filters = data.get("filters")
    if isinstance(filters, Mapping):
        parts.append("<h2>Filters</h2>")
        parts.append("<table>")
        for key in ("action_types", "file", "errors_only"):
            if key not in filters:
                continue
            value = filters.get(key)
            if isinstance(value, list):
                value = ", ".join(str(item) for item in value)
            parts.append(f"<tr><th>{_safe_text(key)}</th><td>{_safe_text(value)}</td></tr>")
        parts.append("</table>")

    parts.append("</body>")
    parts.append("</html>")
    return "\n".join(parts)


# --------------------------------------------------------------------------- #
# CLI: the same engine behind stdin/stdout
# --------------------------------------------------------------------------- #


def apply_request(payload: Any) -> dict[str, Any]:
    """One CLI request: the comparison after its filters and swap.

    ``filters`` (when present) is applied through :func:`filter_comparison`
    -- an empty object is the reset -- and ``swap`` through
    :func:`swap_comparison`. Raises ``ValueError`` on a malformed request.
    """
    if not isinstance(payload, Mapping):
        raise ValueError("request must be a JSON object with a 'comparison'")
    comparison = payload.get("comparison")
    if not isinstance(comparison, Mapping):
        raise ValueError("request needs a 'comparison' object")
    result: dict[str, Any] = dict(comparison)
    filters = payload.get("filters")
    if filters is not None:
        if not isinstance(filters, Mapping):
            raise ValueError("'filters' must be an object")
        result = filter_comparison(
            result,
            action_types=filters.get("action_types"),
            file=filters.get("file"),
            errors_only=filters.get("errors_only", False),
        )
    if _as_bool(payload.get("swap")):
        result = swap_comparison(result)
    return result


def main(stdin: Any = None, stdout: Any = None, stderr: Any = None) -> int:
    """Read one request on stdin, write the redacted comparison on stdout.

    Exit codes follow the CLI convention: 0 finished, 2 bad invocation.
    """
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    try:
        payload = json.loads(stdin.read())
    except ValueError:
        print("trajectory_export: stdin is not valid JSON", file=stderr)
        return 2
    try:
        result = apply_request(payload)
    except ValueError as exc:
        print(f"trajectory_export: {exc}", file=stderr)
        return 2
    stdout.write(export_json(result) + "\n")
    return 0


if __name__ == "__main__":  # pragma: no cover - thin stdin/stdout wrapper
    raise SystemExit(main())
