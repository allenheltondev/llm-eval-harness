"""User-supplied trajectory traces attached to a comparison (#123).

A user under evaluation can attach a coding trace of their own -- exported
from their browser or editor -- to either side of a trajectory comparison
(#122), as evidence the recorded attempts do not contain. This module defines
the versioned JSON trace format, validates an attached file, and holds the
attachment state. Three rules keep the evidence safe to display:

* **Data only.** A payload is parsed as JSON and never executed; nothing here
  imports, evaluates or runs what the file says.
* **Display fields only.** Normalized events keep an allowlist of display
  fields; raw ``input``/``output``/``arguments``/``command`` and unknown
  fields are dropped, and secret patterns in kept strings are redacted.
* **Identity is checked, not trusted.** Declared identifiers (job, stack,
  case, trial, revision) are compared against the attempt's available
  identifiers: a mismatch refuses the attachment, an identifier the attempt
  does not record warns ``unverifiable_identifier`` but never refuses.

Every function is pure: inputs and the original job records are never
mutated, and an invalid attachment leaves the state unchanged. Attachments
are labelled ``user-supplied`` everywhere they appear.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime
from typing import Any

#: The trace format identifier every payload must declare.
TRACE_FORMAT = "nimbus.trajectory-trace"
#: The only trace version this module accepts.
TRACE_VERSION = 1
#: The largest payload accepted, in bytes (1 MiB).
MAX_TRACE_BYTES = 1048576
#: The most events one trace may carry.
MAX_EVENTS = 5000

#: Every attachment and validation result carries this label: the evidence is
#: the user's own, not something Nimbus recorded or verified.
EVIDENCE_LABEL = "user-supplied"
#: Where an attachment came from.
ATTACHMENT_SOURCE = "browser_attachment"

#: The display fields a normalized event keeps, and the attempt identifiers a
#: trace may declare. Anything else is dropped during normalization.
_EVENT_FIELDS = (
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
_ATTEMPT_FIELDS = ("job_id", "stack", "case_id", "trial", "revision")

#: Raw tool material that must never reach a display, even under an
#: allowlisted name's shadow -- dropped wherever it appears.
_RAW_FIELDS = frozenset({"input", "output", "arguments", "command"})

#: Secret patterns redacted in kept strings: ``key=value`` credentials,
#: ``Authorization: Bearer ...`` headers, bare ``Bearer ...`` tokens and
#: ``sk-...`` API keys. The credential material is replaced with
#: ``[redacted]``; the key or scheme name is kept so the display still reads.
_KEY_VALUE_SECRET_RE = re.compile(r"(?i)\b(api_key|password|secret|token)=([^\s\"']+)")
_AUTHORIZATION_RE = re.compile(r"(?i)(authorization:\s*bearer\s+)([^\s\"',;]+)")
_BEARER_RE = re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9\-._~+/]+=*)")
_SK_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]+")

_REDACTED = "[redacted]"


def _redact_text(value: str) -> str:
    """One kept string with secret patterns replaced by ``[redacted]``."""
    value = _KEY_VALUE_SECRET_RE.sub(lambda m: f"{m.group(1)}={_REDACTED}", value)
    value = _AUTHORIZATION_RE.sub(lambda m: f"{m.group(1)}{_REDACTED}", value)
    value = _BEARER_RE.sub(lambda m: f"{m.group(1)}{_REDACTED}", value)
    return _SK_KEY_RE.sub(_REDACTED, value)


def _is_iso8601(value: Any) -> bool:
    """Whether *value* is a string reading as an ISO-8601 date/time."""
    if not isinstance(value, str) or not value:
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_duration(value: Any) -> bool:
    """Whether *value* is a number of milliseconds, zero or more."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value == value  # NaN is not a duration
        and value >= 0
    )


def _error(code: str, message: str, path: str | None = None) -> dict[str, Any]:
    problem: dict[str, Any] = {"code": code, "message": message}
    if path is not None:
        problem["path"] = path
    return problem


def _result(
    ok: bool,
    errors: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    trace: dict[str, Any] | None,
    event_count: int,
) -> dict[str, Any]:
    return {
        "ok": ok,
        "errors": errors,
        "warnings": warnings,
        "trace": trace,
        "evidence_label": EVIDENCE_LABEL,
        "event_count": event_count,
    }


def _parse(payload: Any, max_bytes: int) -> tuple[Any, dict[str, Any] | None]:
    """The payload as JSON data, or the refusal that says why not.

    Bytes and strings are decoded and parsed; a mapping is round-tripped
    through JSON so only plain data is kept (and the caller's dict is never
    aliased). Anything else is refused as malformed.
    """
    if isinstance(payload, Mapping):
        try:
            encoded = json.dumps(payload)
        except (TypeError, ValueError):
            return None, _error("malformed_json", "The trace must be plain JSON data.")
        if len(encoded.encode("utf-8")) > max_bytes:
            return None, _error(
                "oversized",
                f"The trace is larger than the {max_bytes}-byte limit.",
            )
        return json.loads(encoded), None
    if isinstance(payload, (bytes, bytearray)):
        if len(payload) > max_bytes:
            return None, _error(
                "oversized", f"The trace is larger than the {max_bytes}-byte limit."
            )
        try:
            text = bytes(payload).decode("utf-8")
        except UnicodeDecodeError:
            return None, _error("malformed_json", "The trace is not valid UTF-8 JSON.")
    elif isinstance(payload, str):
        if len(payload.encode("utf-8")) > max_bytes:
            return None, _error(
                "oversized", f"The trace is larger than the {max_bytes}-byte limit."
            )
        text = payload
    else:
        return None, _error("malformed_json", "The trace must be a JSON object, string or bytes.")
    try:
        return json.loads(text), None
    except json.JSONDecodeError:
        return None, _error("malformed_json", "The trace is not valid JSON.")


def _available_identifiers(attempt: Any) -> dict[str, Any]:
    """The attempt's identifiers, keyed as the trace declares them.

    Accepts the flat shape (``job_id``, ``stack``, ``case_id``, ``trial``,
    ``revision``) and the #122 shape (``identity`` holding ``attempt_id``,
    ``task_id`` and ``trial``, beside ``stack`` and ``starting_revision``);
    the usual aliases are read from either level. An identifier the attempt
    does not record is ``None`` -- unavailable, never a mismatch.
    """
    if not isinstance(attempt, Mapping):
        return {field: None for field in _ATTEMPT_FIELDS}
    identity = attempt.get("identity")
    identity = identity if isinstance(identity, Mapping) else {}

    def pick(*keys: str) -> Any:
        for source in (attempt, identity):
            for key in keys:
                value = source.get(key)
                if value is not None:
                    return value
        return None

    return {
        "job_id": pick("job_id", "attempt_id"),
        "stack": pick(
            "stack",
        ),
        "case_id": pick("case_id", "task_id"),
        "trial": pick(
            "trial",
        ),
        "revision": pick("revision", "starting_revision"),
    }


def _same_identifier(declared: Any, available: Any) -> bool:
    """Two identifiers match when they are equal, allowing type drift."""
    return declared == available or str(declared) == str(available)


def _check_identity(
    declared: Mapping[str, Any], attempt: Any
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Declared identifiers against the attempt's: mismatches and warnings."""
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    available = _available_identifiers(attempt)
    for field in _ATTEMPT_FIELDS:
        declared_value = declared.get(field)
        if declared_value is None:
            continue
        available_value = available.get(field)
        if available_value is None:
            warnings.append(
                _error(
                    "unverifiable_identifier",
                    f"The attempt records no {field} to check the trace's against.",
                    f"attempt.{field}",
                )
            )
        elif not _same_identifier(declared_value, available_value):
            errors.append(
                _error(
                    "identity_mismatch",
                    f"The trace's {field} {declared_value!r} does not match the "
                    f"attempt's {available_value!r}.",
                    f"attempt.{field}",
                )
            )
    return errors, warnings


def _check_event(event: Any, index: int, seen_ids: dict[str, int]) -> list[dict[str, Any]]:
    """The ways one event is malformed; an empty list means it is fine."""
    path = f"events[{index}]"
    if not isinstance(event, Mapping):
        return [_error("malformed_event", "An event must be an object.", path)]
    problems: list[dict[str, Any]] = []
    if not any(isinstance(event.get(key), str) and event.get(key) for key in ("type", "action")):
        problems.append(_error("malformed_event", "An event needs a type or an action.", path))
    duration = event.get("duration_ms")
    if duration is not None and not _is_duration(duration):
        problems.append(
            _error(
                "malformed_event",
                "duration_ms must be a number of milliseconds, zero or more.",
                f"{path}.duration_ms",
            )
        )
    timestamp = event.get("timestamp")
    if timestamp is not None and not _is_iso8601(timestamp):
        problems.append(
            _error(
                "malformed_event",
                "timestamp must be an ISO-8601 string.",
                f"{path}.timestamp",
            )
        )
    event_id = event.get("id")
    if event_id is not None:
        key = json.dumps(event_id, sort_keys=True)
        if key in seen_ids:
            problems.append(
                _error(
                    "malformed_event",
                    f"Duplicate event id (first used at events[{seen_ids[key]}]).",
                    f"{path}.id",
                )
            )
        else:
            seen_ids[key] = index
    return problems


def _normalize_event(event: Mapping[str, Any]) -> dict[str, Any]:
    """One event reduced to its allowlisted display fields, secrets redacted.

    Fields keep their original order; raw tool material (``input``,
    ``output``, ``arguments``, ``command``), unknown fields, and nested
    structures are dropped -- only scalars are displayable.
    """
    kept: dict[str, Any] = {}
    for field, value in event.items():
        if field not in _EVENT_FIELDS or field in _RAW_FIELDS or value is None:
            continue
        if isinstance(value, str):
            kept[field] = _redact_text(value)
        elif isinstance(value, (int, float, bool)):
            kept[field] = value
    return kept


def _normalize_attempt(declared: Mapping[str, Any]) -> dict[str, Any]:
    """The declared attempt identifiers, allowlisted and redacted."""
    kept: dict[str, Any] = {}
    for field, value in declared.items():
        if field not in _ATTEMPT_FIELDS or value is None:
            continue
        if isinstance(value, str):
            kept[field] = _redact_text(value)
        elif isinstance(value, (int, float, bool)):
            kept[field] = value
    return kept


def validate_trace(
    payload: Any,
    *,
    attempt: Any = None,
    max_bytes: int = MAX_TRACE_BYTES,
    max_events: int = MAX_EVENTS,
) -> dict[str, Any]:
    """Validate one user-supplied trace, and normalize it for display.

    ``payload`` is bytes, a string or a dict, parsed as JSON data only --
    never executed. ``attempt`` gives the identifiers the trace's declared
    ``attempt`` is checked against (flat, or the #122 ``identity`` +
    ``stack`` + ``starting_revision`` shape); when it is ``None`` no identity
    checking happens. Refusal is ``ok: False`` with ``trace: None`` and one
    of the codes ``oversized``, ``malformed_json``, ``unsupported_format``,
    ``unsupported_version``, ``identity_mismatch``, ``malformed_event`` or
    ``too_many_events``; an identifier the attempt does not record warns
    ``unverifiable_identifier`` and never refuses.
    """
    data, refusal = _parse(payload, max_bytes)
    if refusal is not None:
        return _result(False, [refusal], [], None, 0)
    if not isinstance(data, Mapping):
        return _result(
            False,
            [_error("malformed_json", "The trace must be a JSON object.")],
            [],
            None,
            0,
        )

    events = data.get("events")
    event_count = len(events) if isinstance(events, list) else 0

    if data.get("format") != TRACE_FORMAT:
        return _result(
            False,
            [_error("unsupported_format", f"format must be {TRACE_FORMAT!r}.", "format")],
            [],
            None,
            event_count,
        )
    version = data.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version != TRACE_VERSION:
        return _result(
            False,
            [_error("unsupported_version", f"version must be {TRACE_VERSION}.", "version")],
            [],
            None,
            event_count,
        )

    declared = data.get("attempt")
    if declared is None:
        declared = {}
    if not isinstance(declared, Mapping):
        return _result(
            False,
            [_error("malformed_event", "attempt must be an object.", "attempt")],
            [],
            None,
            event_count,
        )

    if not isinstance(events, list) or not events:
        return _result(
            False,
            [_error("malformed_event", "events must be a non-empty list.", "events")],
            [],
            None,
            event_count,
        )
    if len(events) > max_events:
        return _result(
            False,
            [
                _error(
                    "too_many_events",
                    f"The trace has {len(events)} events; the limit is {max_events}.",
                    "events",
                )
            ],
            [],
            None,
            event_count,
        )

    seen_ids: dict[str, int] = {}
    event_errors: list[dict[str, Any]] = []
    for index, event in enumerate(events):
        event_errors.extend(_check_event(event, index, seen_ids))

    identity_errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    if attempt is not None:
        identity_errors, warnings = _check_identity(declared, attempt)

    errors = identity_errors + event_errors
    if errors:
        return _result(False, errors, warnings, None, event_count)

    trace = {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": _normalize_attempt(declared),
        "events": [_normalize_event(event) for event in events if isinstance(event, Mapping)],
    }
    return _result(True, [], warnings, trace, len(trace["events"]))


def example_trace() -> dict[str, Any]:
    """A valid synthetic trace, downloadable as the format's example.

    Every field is allowlisted and clean, so the example validates as-is and
    round-trips through :func:`validate_trace` unchanged.
    """
    return {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": {
            "job_id": "example-job-1",
            "stack": "example-stack",
            "case_id": "example-case-1",
            "trial": 1,
            "revision": "0123456789abcdef0123456789abcdef01234567",
        },
        "events": [
            {
                "id": "ev-1",
                "type": "tool_call",
                "target": "read_file",
                "path": "src/app.py",
                "status": "ok",
                "timestamp": "2024-01-15T10:00:00Z",
                "duration_ms": 12,
                "summary": "Read src/app.py to find the failing handler.",
            },
            {
                "id": "ev-2",
                "type": "tool_call",
                "action": "run_tests",
                "target": "pytest",
                "status": "failed",
                "timestamp": "2024-01-15T10:01:00Z",
                "duration_ms": 3000,
                "summary": "Ran the test suite; one test failed.",
            },
            {
                "id": "ev-3",
                "action": "edit_file",
                "path": "src/app.py",
                "status": "ok",
                "timestamp": "2024-01-15T10:05:00Z",
                "duration_ms": 45,
                "summary": "Fixed the handler in src/app.py.",
            },
            {
                "id": "ev-4",
                "type": "tool_call",
                "action": "run_tests",
                "target": "pytest",
                "status": "ok",
                "timestamp": "2024-01-15T10:06:00Z",
                "duration_ms": 2500,
                "summary": "Re-ran the test suite; all tests passed.",
            },
        ],
    }


def _blank_state(state: Any) -> dict[str, Any]:
    """The state as a ``{left, right}`` dict, without aliasing the input."""
    if not isinstance(state, Mapping):
        return {"left": None, "right": None}
    return {"left": deepcopy(state.get("left")), "right": deepcopy(state.get("right"))}


def attach_trace(state: Any, side: str, payload: Any, *, attempt: Any = None) -> dict[str, Any]:
    """Attach a trace to one side of a comparison, purely.

    ``state`` is ``{left, right}`` attachments (or ``None`` per side); the
    input is never mutated. A valid payload replaces any attachment on that
    side; an invalid one returns the state unchanged with the validation's
    errors. The attachment is labelled ``user-supplied`` and records its
    warnings, so unverifiable identifiers stay visible next to the evidence.
    """
    if side not in ("left", "right"):
        return {
            "ok": False,
            "state": state,
            "errors": [_error("invalid_side", "The side must be 'left' or 'right'.", "side")],
            "warnings": [],
            "attachment": None,
        }
    validation = validate_trace(payload, attempt=attempt)
    if not validation["ok"]:
        return {
            "ok": False,
            "state": state,
            "errors": validation["errors"],
            "warnings": validation["warnings"],
            "attachment": None,
        }
    attachment = {
        "evidence_label": EVIDENCE_LABEL,
        "source": ATTACHMENT_SOURCE,
        "side": side,
        "trace": validation["trace"],
        "event_count": validation["event_count"],
        "warnings": validation["warnings"],
    }
    new_state = _blank_state(state)
    new_state[side] = attachment
    return {
        "ok": True,
        "state": new_state,
        "errors": [],
        "warnings": validation["warnings"],
        "attachment": attachment,
    }


def remove_trace(state: Any, side: str) -> dict[str, Any]:
    """The state with one side's attachment removed, purely.

    The input is never mutated; an unknown side returns the state unchanged.
    """
    if not isinstance(state, Mapping) or side not in ("left", "right"):
        return state
    new_state = _blank_state(state)
    new_state[side] = None
    return new_state
