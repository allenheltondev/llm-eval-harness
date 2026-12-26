"""User-supplied coding traces attached to a compared attempt (#123).

A job records a step summary, not what its agent did inside a step. A reader
who has that detail can attach it from their browser as a JSON trace. It is
*user-supplied* evidence: nothing here stores it, merges it into the job, or
lets it change what a comparison concludes.

The file is parsed as JSON data only and never executed. Only allowlisted
display fields survive (:data:`DISPLAY_FIELDS`), so raw inputs, outputs,
arguments and commands are dropped, and secret-looking substrings in the kept
strings are replaced. That redaction matches known patterns; it cannot
recognise every secret.

Every function is pure and uses only the standard library: callers' inputs,
including the attempt the trace is checked against, are never mutated.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime
from typing import Any

TRACE_FORMAT = "nimbus.trajectory-trace"
TRACE_VERSION = 1
MAX_TRACE_BYTES = 1048576
MAX_EVENTS = 5000

EVIDENCE_LABEL = "user-supplied"
ATTACHMENT_SOURCE = "browser_attachment"
SIDES = ("left", "right")

#: What an event may keep, and the order it is written in.
DISPLAY_FIELDS = (
    "id",
    "type",
    "action",
    "target",
    "path",
    "status",
    "timestamp",
    "duration_ms",
    "summary",
)
#: The identifiers a trace may declare about the attempt it came from.
IDENTIFIERS = ("job_id", "stack", "case_id", "trial", "revision")

_REDACTED = "[redacted]"
# Quantifiers next to the key names are bounded: a long adversarial string must
# not make matching quadratic.
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(authorization[\"']?\s{0,8}[:=]\s{0,8}[\"']?)"
            r"(?:(?:bearer|basic|token|apikey)\s+)?[^\s\"',]+",
            re.IGNORECASE,
        ),
        rf"\1{_REDACTED}",
    ),
    (
        re.compile(r"\b(bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE),
        rf"\1{_REDACTED}",
    ),
    (
        re.compile(
            r"((?:api[_-]?key|password|passwd|secret|token)(?:[_-][A-Za-z0-9_-]{0,40})?"
            r"(?:[\"']?\s{0,8}[=:]\s{0,8}|(?<=--password)\s+|(?<=--token)\s+"
            r"|(?<=--secret)\s+|(?<=--api-key)\s+))"
            r"(?:\"[^\"]*\"?|'[^']*'?|[^\s\"'&]+)",
            re.IGNORECASE,
        ),
        rf"\1{_REDACTED}",
    ),
    (re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{3,}"), _REDACTED),
    (re.compile(r"(://[^/\s:@]{0,256}:)[^/\s@]{1,256}(@)"), rf"\1{_REDACTED}\2"),
)

_TIMESTAMP_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}(:?\d{2})?)?)?",
    re.ASCII,
)


class _Refused(Exception):
    """The whole file is refused for one reason."""

    def __init__(self, code: str, message: str, path: str | None = None) -> None:
        self.error = _issue(code, message, path)
        super().__init__(message)


def _issue(code: str, message: str, path: str | None = None) -> dict[str, str]:
    issue = {"code": code, "message": message}
    if path is not None:
        issue["path"] = path
    return issue


def _clean(value: str) -> str:
    """A string safe to show and send: valid UTF-8, with known secrets replaced."""
    # JSON can spell a lone surrogate, which no response could encode.
    value = value.encode("utf-8", "replace").decode("utf-8")
    for pattern, replacement in _SECRET_PATTERNS:
        value = pattern.sub(replacement, value)
    return value


def example_trace() -> dict[str, Any]:
    """A small, valid, synthetic trace to download and adapt."""
    return {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": {
            "job_id": "example-job",
            "stack": "example-stack",
            "case_id": "example-case",
            "trial": 1,
            "revision": "0" * 40,
        },
        "events": [
            {
                "id": "1",
                "type": "file_read",
                "path": "src/example.py",
                "status": "ok",
                "timestamp": "2026-01-01T12:00:00Z",
                "duration_ms": 12,
                "summary": "Read the module named in the issue.",
            },
            {
                "id": "2",
                "type": "file_edit",
                "path": "src/example.py",
                "status": "ok",
                "timestamp": "2026-01-01T12:00:05Z",
                "duration_ms": 40,
                "summary": "Handled the empty input case.",
            },
            {
                "id": "3",
                "action": "run_tests",
                "target": "tests/test_example.py",
                "status": "passed",
                "timestamp": "2026-01-01T12:00:09Z",
                "duration_ms": 3200,
                "summary": "4 tests passed.",
            },
        ],
    }


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #


def _reject_constant(value: str) -> None:
    raise ValueError(f"{value} is not JSON")


def _parse(payload: Any, max_bytes: int) -> Any:
    """The payload as freshly parsed JSON data, within the size limit."""
    malformed = _Refused("malformed_json", "The file is not valid UTF-8 JSON")
    try:
        if isinstance(payload, Mapping):
            payload = json.dumps(
                payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            )
        if isinstance(payload, str):
            raw = payload.encode("utf-8", "surrogatepass")
        elif isinstance(payload, (bytes, bytearray)):
            raw = bytes(payload)
        else:
            raise malformed
        if len(raw) > max_bytes:
            raise _Refused("oversized", f"The trace is larger than {max_bytes} bytes")
        return json.loads(raw.decode("utf-8-sig"), parse_constant=_reject_constant)
    # ValueError covers decode and JSON errors; RecursionError, absurd nesting.
    except (TypeError, ValueError, RecursionError):
        raise malformed from None


# --------------------------------------------------------------------------- #
# Identity
# --------------------------------------------------------------------------- #


def _available(attempt: Mapping[str, Any]) -> dict[str, set[Any]]:
    """The values each declared identifier may match, where the attempt has any.

    ``attempt`` is either flat (``job_id``, ``stack``, ...) or a normalized
    comparison attempt (#122): ``identity`` plus ``stack`` and
    ``starting_revision``. An Updraft job's attempt id is ``{stack}#{jobId}``,
    so it names both.
    """
    identity = attempt.get("identity")
    identity = identity if isinstance(identity, Mapping) else {}

    def first(*values: Any) -> Any:
        return next((value for value in values if value is not None and value != ""), None)

    attempt_id = first(identity.get("attempt_id"), attempt.get("attempt_id"))
    stack = first(attempt.get("stack"), identity.get("stack"))
    job_ids = {first(attempt.get("job_id"), identity.get("job_id"))}
    if attempt_id is not None:
        attempt_id = str(attempt_id)
        job_ids.add(attempt_id)
        prefix, separator, job_id = attempt_id.partition("#")
        if separator:
            job_ids.add(job_id)
            stack = first(stack, prefix)
    case_id = first(attempt.get("case_id"), identity.get("task_id"), attempt.get("task_id"))
    trial = first(attempt.get("trial"), identity.get("trial"))
    revision = first(attempt.get("revision"), attempt.get("starting_revision"))
    return {
        "job_id": {str(value) for value in job_ids if value is not None},
        "stack": set() if stack is None else {str(stack)},
        "case_id": set() if case_id is None else {str(case_id)},
        "trial": set() if trial is None else {str(trial)},
        "revision": set() if revision is None else {str(revision).lower()},
    }


def _check_identity(
    declared: Any, attempt: Mapping[str, Any] | None
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """The declared identifiers to keep, and warnings for the unverifiable ones."""
    if declared is None:
        declared = {}
    if not isinstance(declared, Mapping):
        raise _Refused("unsupported_format", "`attempt` must be an object", "attempt")
    available = _available(attempt or {})
    kept: dict[str, Any] = {}
    warnings = []
    for name in IDENTIFIERS:
        value = declared.get(name)
        if value is None:
            continue
        path = f"attempt.{name}"
        valid = type(value) is int if name == "trial" else isinstance(value, str) and value != ""
        # Messages never repeat the declared value: it is unchecked text.
        if not valid:
            raise _Refused("identity_mismatch", f"The trace's {name} is not an identifier", path)
        if not available[name]:
            warnings.append(
                _issue(
                    "unverifiable_identifier",
                    f"The attempt records no {name} to check the trace's against",
                    path,
                )
            )
        else:
            compared = value.lower() if name == "revision" else str(value)
            if compared not in available[name]:
                raise _Refused(
                    "identity_mismatch",
                    f"The trace's {name} does not match the selected attempt",
                    path,
                )
        kept[name] = value if name == "trial" else _clean(value)
    if not kept:
        warnings.append(
            _issue(
                "unverifiable_identifier",
                "The trace declares no identifiers, so nothing ties it to this attempt",
                "attempt",
            )
        )
    return kept, warnings


# --------------------------------------------------------------------------- #
# Events
# --------------------------------------------------------------------------- #


def _valid_timestamp(value: str) -> bool:
    if not _TIMESTAMP_RE.fullmatch(value):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _normalize_event(event: Any, path: str, seen_ids: set[str]) -> dict[str, Any]:
    def bad(message: str, field: str | None = None) -> _Refused:
        return _Refused("malformed_event", message, f"{path}.{field}" if field else path)

    if not isinstance(event, Mapping):
        raise bad("An event must be an object")
    kept: dict[str, Any] = {}
    for field in DISPLAY_FIELDS:
        value = event.get(field)
        if value is None:
            continue
        if field == "duration_ms":
            if (
                type(value) not in (int, float)
                or (type(value) is float and not math.isfinite(value))
                or value < 0
            ):
                raise bad("duration_ms must be a number of 0 or more", field)
        elif field == "id":
            if type(value) is int:
                value = str(value)
            if not isinstance(value, str) or not value:
                raise bad("id must be a non-empty string", field)
            if value in seen_ids:
                raise bad("Two events have the same id", field)
            seen_ids.add(value)
            value = _clean(value)
        elif not isinstance(value, str):
            raise bad(f"{field} must be a string", field)
        elif field == "timestamp":
            if not _valid_timestamp(value):
                raise bad("timestamp must be ISO-8601", field)
        else:
            value = _clean(value)
        kept[field] = value
    if not (kept.get("type", "").strip() or kept.get("action", "").strip()):
        raise bad("An event needs a `type` or an `action`", "type")
    return kept


def _normalize_events(events: Any, max_events: int) -> list[dict[str, Any]]:
    if not isinstance(events, list) or not events:
        raise _Refused("malformed_event", "`events` must be a non-empty list", "events")
    if len(events) > max_events:
        raise _Refused("too_many_events", f"The trace has more than {max_events} events", "events")
    seen_ids: set[str] = set()
    return [
        _normalize_event(event, f"events[{index}]", seen_ids) for index, event in enumerate(events)
    ]


# --------------------------------------------------------------------------- #
# Validation and attachments
# --------------------------------------------------------------------------- #


def _result(
    trace: dict[str, Any] | None,
    errors: list[dict[str, str]],
    warnings: list[dict[str, str]],
) -> dict[str, Any]:
    return {
        "ok": trace is not None,
        "errors": errors,
        "warnings": warnings,
        "trace": trace,
        "evidence_label": EVIDENCE_LABEL,
        "event_count": len(trace["events"]) if trace else 0,
    }


def validate_trace(
    payload: bytes | str | Mapping[str, Any],
    *,
    attempt: Mapping[str, Any] | None = None,
    max_bytes: int = MAX_TRACE_BYTES,
    max_events: int = MAX_EVENTS,
) -> dict[str, Any]:
    """Check one trace file and return what of it may be shown.

    A refused file yields ``ok: False``, its ``errors`` and no trace at all.
    Declared identifiers must match those ``attempt`` records; one the attempt
    does not record only warns.
    """
    try:
        data = _parse(payload, max_bytes)
        if not isinstance(data, dict) or data.get("format") != TRACE_FORMAT:
            raise _Refused("unsupported_format", f"Not a {TRACE_FORMAT} file", "format")
        version = data.get("version")
        if type(version) is not int or version != TRACE_VERSION:
            raise _Refused(
                "unsupported_version", f"Only version {TRACE_VERSION} is supported", "version"
            )
        identifiers, warnings = _check_identity(data.get("attempt"), attempt)
        events = _normalize_events(data.get("events"), max_events)
    except _Refused as refused:
        return _result(None, [refused.error], [])
    trace = {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": identifiers,
        "events": events,
    }
    return _result(trace, [], warnings)


def _check_side(side: str) -> None:
    if side not in SIDES:
        raise ValueError(f"side must be one of {SIDES}, not {side!r}")


def _copy_state(state: Mapping[str, Any] | None) -> dict[str, Any]:
    return {"left": None, "right": None} if state is None else deepcopy(dict(state))


def attach_trace(
    state: Mapping[str, Any] | None,
    side: str,
    payload: bytes | str | Mapping[str, Any],
    *,
    attempt: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Attach a trace to one side, replacing any there; a refused one changes nothing."""
    _check_side(side)
    checked = validate_trace(payload, attempt=attempt)
    new_state = _copy_state(state)
    attachment = None
    if checked["ok"]:
        attachment = {
            "evidence_label": EVIDENCE_LABEL,
            "source": ATTACHMENT_SOURCE,
            "side": side,
            "trace": checked["trace"],
            "event_count": checked["event_count"],
            "warnings": checked["warnings"],
        }
        new_state[side] = deepcopy(attachment)
    return {
        "ok": checked["ok"],
        "state": new_state,
        "errors": checked["errors"],
        "warnings": checked["warnings"],
        "attachment": attachment,
    }


def remove_trace(state: Mapping[str, Any] | None, side: str) -> dict[str, Any]:
    """The state without one side's attachment."""
    _check_side(side)
    new_state = _copy_state(state)
    new_state[side] = None
    return new_state
