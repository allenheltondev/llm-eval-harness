"""User-supplied trajectory traces attached to a comparison (#123, part of #114).

A user under evaluation can attach a coding trace they recorded in the browser
to either side of a trajectory comparison (#122), as evidence the harness did
not produce. Because the harness did not produce it, the trace is held to a
versioned JSON format and labelled ``user-supplied`` everywhere it appears;
it never executes and never mutates the attempts it is attached to.

Nothing here runs, fetches or evaluates anything. A trace arrives as bytes,
text or an already-parsed mapping, is parsed as JSON data only, and is either
refused with a named reason or normalized to display fields:

* size, JSON well-formedness, the ``format``/``version`` declaration, and the
  event list are checked first (``oversized``, ``malformed_json``,
  ``unsupported_format``, ``unsupported_version``, ``too_many_events``,
  ``malformed_event``);
* identifiers the trace declares (``job_id``, ``stack``, ``case_id``,
  ``trial``, ``revision``) are checked against the attempt it is attached
  to, when that attempt's identifiers are available -- flat, or #122's
  ``identity{attempt_id,task_id,trial}`` + ``stack`` + ``starting_revision``.
  A mismatch refuses the trace (``identity_mismatch``); an identifier the
  attempt does not record is warned about (``unverifiable_identifier``) and
  never refused, because absence of evidence is not a mismatch;
* kept events carry only the allowlisted display fields, in their original
  order; raw ``input``/``output``/``arguments``/``command`` and unknown
  fields are dropped, and secret patterns in kept strings are replaced with
  ``[redacted]``.

:func:`attach_trace` and :func:`remove_trace` are pure over a
``{left, right}`` state of attachments: the inputs and the original jobs are
never mutated, an invalid attach leaves the state unchanged, and re-attaching
replaces.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

#: The ``format`` declaration every trace of this kind carries.
TRACE_FORMAT = "nimbus.trajectory-trace"
#: The only ``version`` this module accepts.
TRACE_VERSION = 1
#: The largest trace accepted, in bytes of the payload as given.
MAX_TRACE_BYTES = 1048576
#: The most events one trace may carry.
MAX_EVENTS = 5000

#: The label attached to every trace and attachment: the harness did not
#: produce this evidence, and it is never presented as if it had.
EVIDENCE_LABEL = "user-supplied"
#: Where an attachment came from.
ATTACHMENT_SOURCE = "browser_attachment"

#: The display fields a normalized event keeps, in the order listed here when
#: the source event does not declare one. Raw fields (``input``, ``output``,
#: ``arguments``, ``command``) and anything unknown are dropped, never kept.
EVENT_FIELDS = (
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

#: The identifiers a trace may declare about the attempt it describes.
ATTEMPT_FIELDS = ("job_id", "stack", "case_id", "trial", "revision")

#: Where each declared identifier is looked up in the attempt it is attached
#: to, in order: the flat names first, then #122's ``identity{...}`` +
#: ``stack`` + ``starting_revision`` shape. The first non-``None`` value wins.
_IDENTIFIER_LOOKUPS = {
    "job_id": (("job_id",), ("attempt_id",), ("identity", "attempt_id"), ("identity", "job_id")),
    "stack": (("stack",), ("identity", "stack")),
    "case_id": (
        ("case_id",),
        ("task_id",),
        ("identity", "task_id"),
        ("identity", "case_id"),
    ),
    "trial": (("trial",), ("identity", "trial")),
    "revision": (
        ("revision",),
        ("starting_revision",),
        ("identity", "starting_revision"),
        ("identity", "revision"),
    ),
}

#: Secret patterns in kept strings, replaced with ``[redacted]``. The longer
#: ``Authorization: Bearer ...`` form is applied before bare ``Bearer ...`` so
#: the whole header goes, and key=value secrets before either.
_SECRET_PATTERNS = (
    re.compile(r"authorization\s*:\s*bearer\s+[^\s,\"';]+", re.IGNORECASE),
    re.compile(r"\b(?:api_key|password|secret|token)\s*=\s*[^\s,\"';]+", re.IGNORECASE),
    re.compile(r"\bbearer\s+[A-Za-z0-9._~+/-]+=*", re.IGNORECASE),
    re.compile(r"\bsk-[A-Za-z0-9_-]+"),
)

_REDACTED = "[redacted]"


def _redact(value: Any) -> Any:
    """Secret patterns in strings replaced with ``[redacted]``; anything else
    copied unchanged, recursing into mappings and lists."""
    if isinstance(value, str):
        for pattern in _SECRET_PATTERNS:
            value = pattern.sub(_REDACTED, value)
        return value
    if isinstance(value, Mapping):
        return {key: _redact(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def _error(code: str, message: str, path: str | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"code": code, "message": message}
    if path is not None:
        entry["path"] = path
    return entry


def example_trace() -> dict[str, Any]:
    """A valid synthetic trace, downloadable as the format's example.

    Freshly built on every call; validating it (against a matching attempt or
    none) returns ``ok``.
    """
    return {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": {
            "job_id": "example-job-1",
            "stack": "example-stack",
            "case_id": "example-case",
            "trial": 1,
            "revision": "0123456789abcdef0123456789abcdef01234567",
        },
        "events": [
            {
                "id": "evt-1",
                "type": "tool_call",
                "target": "read_file",
                "path": "src/app.py",
                "status": "ok",
                "timestamp": "2025-01-15T10:00:00Z",
                "duration_ms": 42,
                "summary": "Read src/app.py",
            },
            {
                "id": "evt-2",
                "type": "tool_call",
                "target": "run_tests",
                "path": "tests/test_app.py",
                "status": "ok",
                "timestamp": "2025-01-15T10:01:00Z",
                "duration_ms": 1530,
                "summary": "Ran the test suite: 12 passed",
            },
            {
                "id": "evt-3",
                "action": "edit",
                "target": "src/app.py",
                "path": "src/app.py",
                "status": "ok",
                "timestamp": "2025-01-15T10:02:00Z",
                "duration_ms": 87,
                "summary": "Fixed the off-by-one error",
            },
        ],
    }


def _parse_payload(
    payload: Any, *, max_bytes: int, errors: list[dict[str, Any]]
) -> Any | None:
    """The payload as parsed JSON data, or ``None`` after recording why not.

    Bytes and text are size-checked as given and parsed; a mapping is used
    directly (size-checked as its JSON encoding). Nothing is executed.
    """
    if isinstance(payload, Mapping):
        try:
            size = len(json.dumps(payload).encode("utf-8"))
        except (TypeError, ValueError):
            errors.append(
                _error("malformed_json", "The payload is not JSON-serializable data.")
            )
            return None
        if size > max_bytes:
            errors.append(
                _error(
                    "oversized",
                    f"The trace is {size} bytes; at most {max_bytes} are accepted.",
                )
            )
            return None
        return payload
    if isinstance(payload, bytes):
        size = len(payload)
        if size > max_bytes:
            errors.append(
                _error(
                    "oversized",
                    f"The trace is {size} bytes; at most {max_bytes} are accepted.",
                )
            )
            return None
        try:
            return json.loads(payload)
        except (json.JSONDecodeError, UnicodeDecodeError):
            errors.append(_error("malformed_json", "The payload is not valid JSON."))
            return None
    if isinstance(payload, str):
        size = len(payload.encode("utf-8"))
        if size > max_bytes:
            errors.append(
                _error(
                    "oversized",
                    f"The trace is {size} bytes; at most {max_bytes} are accepted.",
                )
            )
            return None
        try:
            return json.loads(payload)
        except json.JSONDecodeError:
            errors.append(_error("malformed_json", "The payload is not valid JSON."))
            return None
    errors.append(
        _error("malformed_json", "The payload must be bytes, text or a JSON object.")
    )
    return None


def _available_identifier(attempt: Any, field: str) -> Any:
    """The attempt's value for a declared identifier, ``None`` when the
    attempt does not record it (flat or #122 shape; see _IDENTIFIER_LOOKUPS)."""
    if not isinstance(attempt, Mapping):
        return None
    for lookup in _IDENTIFIER_LOOKUPS[field]:
        value: Any = attempt
        for key in lookup:
            if not isinstance(value, Mapping):
                value = None
                break
            value = value.get(key)
        if value is not None:
            return value
    return None


def _check_identity(
    declared: Any,
    *,
    attempt: Any,
    errors: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
) -> dict[str, Any]:
    """The normalized ``attempt`` block, after checking declared identifiers
    against the attempt's available ones.

    A declared identifier the attempt records differently refuses the trace;
    one the attempt does not record is warned about, never refused.
    """
    if declared is None:
        return {}
    if not isinstance(declared, Mapping):
        errors.append(
            _error(
                "identity_mismatch",
                "The attempt block must be an object of identifiers.",
                "attempt",
            )
        )
        return {}
    normalized: dict[str, Any] = {}
    for field in ATTEMPT_FIELDS:
        if field not in declared or declared[field] is None:
            continue
        value = declared[field]
        normalized[field] = value
        available = _available_identifier(attempt, field)
        if available is None:
            warnings.append(
                _error(
                    "unverifiable_identifier",
                    f"The trace declares {field}={value!r}, but the attempt records no "
                    f"{field} to check it against.",
                    f"attempt.{field}",
                )
            )
        elif available != value:
            errors.append(
                _error(
                    "identity_mismatch",
                    f"The trace declares {field}={value!r}; the attempt's is {available!r}.",
                    f"attempt.{field}",
                )
            )
    return normalized


def _valid_timestamp(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _valid_duration(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value >= 0
    )


def _check_events(
    raw_events: Any,
    *,
    max_events: int,
    errors: list[dict[str, Any]],
) -> list[dict[str, Any]] | None:
    """The normalized events, or ``None`` after recording what refused them.

    Only the allowlisted display fields are kept, in the event's own key
    order; raw and unknown fields are dropped and kept strings redacted.
    """
    if not isinstance(raw_events, list) or not raw_events:
        errors.append(
            _error(
                "malformed_event",
                "The trace must carry a non-empty list of events.",
                "events",
            )
        )
        return None
    if len(raw_events) > max_events:
        errors.append(
            _error(
                "too_many_events",
                f"The trace carries {len(raw_events)} events; at most {max_events} "
                "are accepted.",
                "events",
            )
        )
        return None
    events: list[dict[str, Any]] = []
    seen_ids: set[Any] = set()
    for index, raw in enumerate(raw_events):
        path = f"events[{index}]"
        if not isinstance(raw, Mapping):
            errors.append(_error("malformed_event", "An event must be an object.", path))
            continue
        event: dict[str, Any] = {}
        problem = False
        if not any(
            isinstance(raw.get(key), str) and raw[key] for key in ("type", "action")
        ):
            errors.append(
                _error(
                    "malformed_event",
                    "An event needs a non-empty `type` or `action`.",
                    f"{path}.type",
                )
            )
            problem = True
        if "id" in raw and raw["id"] is not None:
            event_id = raw["id"]
            if isinstance(event_id, bool) or not isinstance(event_id, (str, int)):
                errors.append(
                    _error(
                        "malformed_event",
                        "An event `id` must be a string or an integer.",
                        f"{path}.id",
                    )
                )
                problem = True
            elif event_id in seen_ids:
                errors.append(
                    _error(
                        "malformed_event",
                        f"Duplicate event id {event_id!r}.",
                        f"{path}.id",
                    )
                )
                problem = True
            else:
                seen_ids.add(event_id)
        if (
            "duration_ms" in raw
            and raw["duration_ms"] is not None
            and not _valid_duration(raw["duration_ms"])
        ):
            errors.append(
                _error(
                    "malformed_event",
                    "`duration_ms` must be a number >= 0.",
                    f"{path}.duration_ms",
                )
            )
            problem = True
        if (
            "timestamp" in raw
            and raw["timestamp"] is not None
            and not _valid_timestamp(raw["timestamp"])
        ):
            errors.append(
                _error(
                    "malformed_event",
                    "`timestamp` must be an ISO-8601 time.",
                    f"{path}.timestamp",
                )
            )
            problem = True
        for key in raw:
            if key in EVENT_FIELDS:
                event[key] = _redact(raw[key])
        if not problem:
            events.append(event)
    if errors:
        return None
    return events


def validate_trace(
    payload: Any,
    *,
    attempt: Any = None,
    max_bytes: int = MAX_TRACE_BYTES,
    max_events: int = MAX_EVENTS,
) -> dict[str, Any]:
    """Check a user-supplied trace and normalize it for display.

    ``payload`` is bytes, text or a mapping, parsed as JSON data only and
    never executed. ``attempt`` is the attempt the trace would be attached
    to, flat or in #122's ``identity`` shape; identifiers the trace declares
    are checked against the ones it records.

    Returns ``{ok, errors, warnings, trace, evidence_label, event_count}``.
    Refusal is ``ok: False`` with ``trace: None`` and one or more named
    errors; errors and warnings are ``{code, message, path?}`` entries.
    """
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    data = _parse_payload(payload, max_bytes=max_bytes, errors=errors)
    if errors:
        return {
            "ok": False,
            "errors": errors,
            "warnings": warnings,
            "trace": None,
            "evidence_label": EVIDENCE_LABEL,
            "event_count": 0,
        }
    if not isinstance(data, Mapping):
        errors.append(
            _error(
                "unsupported_format",
                f"A trace must be a JSON object declaring format {TRACE_FORMAT!r}.",
            )
        )
        return {
            "ok": False,
            "errors": errors,
            "warnings": warnings,
            "trace": None,
            "evidence_label": EVIDENCE_LABEL,
            "event_count": 0,
        }
    if data.get("format") != TRACE_FORMAT:
        errors.append(
            _error(
                "unsupported_format",
                f"Expected format {TRACE_FORMAT!r}, got {data.get('format')!r}.",
                "format",
            )
        )
    version = data.get("version")
    if isinstance(version, bool) or version != TRACE_VERSION:
        errors.append(
            _error(
                "unsupported_version",
                f"Expected version {TRACE_VERSION}, got {version!r}.",
                "version",
            )
        )
    declared_attempt = _check_identity(
        data.get("attempt"), attempt=attempt, errors=errors, warnings=warnings
    )
    events = _check_events(data.get("events"), max_events=max_events, errors=errors)
    if errors:
        return {
            "ok": False,
            "errors": errors,
            "warnings": warnings,
            "trace": None,
            "evidence_label": EVIDENCE_LABEL,
            "event_count": 0,
        }
    assert events is not None
    return {
        "ok": True,
        "errors": [],
        "warnings": warnings,
        "trace": {
            "format": TRACE_FORMAT,
            "version": TRACE_VERSION,
            "attempt": declared_attempt,
            "events": events,
        },
        "evidence_label": EVIDENCE_LABEL,
        "event_count": len(events),
    }


def attach_trace(
    state: Mapping[str, Any] | None,
    side: str,
    payload: Any,
    *,
    attempt: Any = None,
) -> dict[str, Any]:
    """Attach a trace to one side of a comparison, purely.

    ``state`` is the ``{left, right}`` mapping of attachments; neither it nor
    the attempts behind it is mutated. An invalid trace returns the state
    unchanged with the validation's errors; a valid one returns a new state
    with the side's attachment replaced, labelled ``user-supplied``.
    """
    result = validate_trace(payload, attempt=attempt)
    if not result["ok"]:
        return {
            "ok": False,
            "state": state if state is not None else {},
            "errors": result["errors"],
            "warnings": result["warnings"],
            "attachment": None,
        }
    attachment = {
        "evidence_label": EVIDENCE_LABEL,
        "source": ATTACHMENT_SOURCE,
        "side": side,
        "trace": result["trace"],
        "event_count": result["event_count"],
        "warnings": result["warnings"],
    }
    new_state = dict(state) if state is not None else {}
    new_state[side] = attachment
    return {
        "ok": True,
        "state": new_state,
        "errors": [],
        "warnings": result["warnings"],
        "attachment": attachment,
    }


def remove_trace(state: Mapping[str, Any] | None, side: str) -> dict[str, Any]:
    """The state without one side's attachment, purely.

    Returns a new mapping; the input is never mutated. A side with no
    attachment is left as it was.
    """
    new_state = dict(state) if state is not None else {}
    if side in new_state:
        new_state[side] = None
    return new_state
