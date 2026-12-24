"""Attach a user-supplied coding trace to a trajectory comparison (#123, part of #114).

A trace is a versioned JSON document a user exports from their own browser
session and attaches to either side of a comparison, as *evidence they supply*
-- never as something this server recorded. The module is stdlib-only and pure:

* :func:`validate_trace` parses the payload as JSON data only (nothing is
  ever executed), checks it against the format, and normalizes it to
  allowlisted display fields. Raw ``input``/``output``/``arguments``/
  ``command`` and unknown fields are dropped, and secret patterns in kept
  strings are replaced with ``[redacted]``.
* Declared identity (``attempt.job_id``/``stack``/``case_id``/``trial``/
  ``revision``) is checked against the identifiers the selected attempt
  makes available -- flat keys, or the #122 normalized shape
  (``identity{attempt_id,task_id,trial}`` + ``stack`` + ``starting_revision``,
  and the raw job's own ``id``/``tags``/``ran``). A mismatch rejects; an
  identifier the attempt does not make available warns
  ``unverifiable_identifier`` and never rejects.
* :func:`attach_trace` / :func:`remove_trace` are pure functions over a
  ``{left, right}`` attachment state: inputs and the original job record are
  never mutated, an invalid attach leaves the state unchanged, and re-attaching
  replaces.

Every attachment is labelled ``user-supplied`` so a reader can tell it from
recorded evidence before drawing conclusions from it.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

#: The trace format this module reads and writes.
TRACE_FORMAT = "nimbus.trajectory-trace"
#: The only trace version accepted.
TRACE_VERSION = 1
#: The largest trace accepted, in bytes (1 MiB).
MAX_TRACE_BYTES = 1048576
#: The most events one trace may carry.
MAX_EVENTS = 5000

#: How every attachment and validation result is labelled.
EVIDENCE_LABEL = "user-supplied"
#: Where an attachment came from.
ATTACHMENT_SOURCE = "browser_attachment"

#: Display fields a normalized event keeps, in order. Everything else --
#: raw ``input``/``output``/``arguments``/``command`` and unknown fields --
#: is dropped.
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

#: Identity fields a trace may declare, in order.
_ATTEMPT_FIELDS = ("job_id", "stack", "case_id", "trial", "revision")

#: Sides an attachment state holds.
_SIDES = ("left", "right")

#: Secret patterns in kept strings, replaced with ``[redacted]``. Applied in
#: order: the specific ``Authorization: Bearer`` form first, then ``key=value``
#: secrets, then a bare ``Bearer`` token, then ``sk-...`` keys.
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(authorization\s*:\s*bearer\s+)[^\s\"']+", re.IGNORECASE),
        r"\1[redacted]",
    ),
    (
        re.compile(
            r"\b(api_key|password|secret|token)(\s*=\s*)[^\s\"']+", re.IGNORECASE
        ),
        r"\1\2[redacted]",
    ),
    (
        re.compile(r"\b(bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE),
        r"\1[redacted]",
    ),
    (re.compile(r"\bsk-[A-Za-z0-9\-_]+"), "[redacted]"),
)


def _redact(text: str) -> str:
    """Replace secret patterns in one kept string with ``[redacted]``."""
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _is_iso8601(value: Any) -> bool:
    """Whether ``value`` is an ISO-8601 timestamp string."""
    if not isinstance(value, str) or not value.strip():
        return False
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        datetime.fromisoformat(text)
    except ValueError:
        return False
    return True


def _is_duration(value: Any) -> bool:
    """Whether ``value`` is a finite number >= 0 (booleans are not)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, float) and not math.isfinite(value):
        return False
    return value >= 0


def _error(code: str, message: str, path: str | None = None) -> dict[str, Any]:
    problem: dict[str, Any] = {"code": code, "message": message}
    if path is not None:
        problem["path"] = path
    return problem


def _parse(payload: Any, max_bytes: int) -> tuple[Any, list[dict[str, Any]]]:
    """Measure and parse the payload as JSON data. Returns ``(data, errors)``;
    on error ``data`` is ``None`` and ``errors`` names the single refusal."""
    if isinstance(payload, bytes):
        raw = payload
    elif isinstance(payload, str):
        raw = payload.encode("utf-8")
    elif isinstance(payload, Mapping):
        try:
            raw = json.dumps(payload).encode("utf-8")
        except (TypeError, ValueError):
            return None, [
                _error("malformed_json", "The payload is not JSON data.")
            ]
    else:
        return None, [
            _error(
                "malformed_json",
                "The payload must be bytes, a string or a JSON object.",
            )
        ]
    if len(raw) > max_bytes:
        return None, [
            _error(
                "oversized",
                f"The trace is {len(raw)} bytes; the limit is {max_bytes} bytes.",
            )
        ]
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, [_error("malformed_json", "The payload is not valid JSON.")]
    if not isinstance(data, Mapping):
        return None, [
            _error("malformed_json", "The trace must be a single JSON object.")
        ]
    return data, []


def _available_identifiers(attempt: Any) -> dict[str, Any]:
    """The identifiers an attempt record makes available, by trace field name.

    Understands a flat ``{job_id, stack, case_id, trial, revision}`` mapping,
    the #122 normalized attempt (``identity{attempt_id, task_id, trial}`` plus
    top-level ``stack``/``starting_revision``), and a raw Updraft job
    (``id``/``stack``/``tags.task_id``/``tags.trial``/``ran.base_sha``).
    Anything not found is ``None``: unavailable, never guessed.
    """
    available: dict[str, Any] = {field: None for field in _ATTEMPT_FIELDS}
    if not isinstance(attempt, Mapping):
        return available

    def mapping_of(key: str) -> Mapping[str, Any]:
        value = attempt.get(key)
        return value if isinstance(value, Mapping) else {}

    identity = mapping_of("identity")
    tags = mapping_of("tags")
    ran = mapping_of("ran")

    def first(*values: Any) -> Any:
        for value in values:
            if value is not None:
                return value
        return None

    available["job_id"] = first(
        attempt.get("job_id"),
        attempt.get("attempt_id"),
        identity.get("attempt_id"),
        attempt.get("id"),
    )
    available["stack"] = first(attempt.get("stack"), identity.get("stack"))
    available["case_id"] = first(
        attempt.get("case_id"),
        attempt.get("task_id"),
        identity.get("task_id"),
        tags.get("task_id"),
    )
    available["trial"] = first(
        attempt.get("trial"), identity.get("trial"), tags.get("trial")
    )
    available["revision"] = first(
        attempt.get("revision"),
        attempt.get("starting_revision"),
        identity.get("starting_revision"),
        ran.get("base_sha"),
    )
    return available


def _check_identity(
    declared: Any,
    attempt: Any,
    errors: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
) -> None:
    """Check declared identifiers against the attempt's available ones.

    A declared identifier that mismatches an available one rejects
    (``identity_mismatch``); one the attempt does not make available warns
    (``unverifiable_identifier``) and never rejects. A missing or non-object
    ``attempt`` block declares nothing and is not checked.
    """
    if not isinstance(declared, Mapping):
        return
    available = _available_identifiers(attempt)
    for field in _ATTEMPT_FIELDS:
        declared_value = declared.get(field)
        if declared_value is None:
            continue
        path = f"attempt.{field}"
        available_value = available.get(field)
        if available_value is None:
            warnings.append(
                _error(
                    "unverifiable_identifier",
                    f"attempt.{field} is declared but the selected attempt "
                    "records no value to check it against.",
                    path,
                )
            )
        elif str(declared_value) != str(available_value):
            errors.append(
                _error(
                    "identity_mismatch",
                    f"attempt.{field} is {declared_value!r}; the selected "
                    f"attempt's is {available_value!r}.",
                    path,
                )
            )


def _normalize_event(raw: Mapping[str, Any]) -> dict[str, Any]:
    """One event reduced to its allowlisted display fields, secrets redacted.

    Only scalar values are kept: a mapping or list in a display field could
    smuggle raw arguments or outputs past the allowlist, so it is dropped.
    """
    event: dict[str, Any] = {}
    for field in _EVENT_FIELDS:
        if field not in raw:
            continue
        value = raw.get(field)
        if value is None or isinstance(value, (Mapping, list)):
            continue
        event[field] = _redact(value) if isinstance(value, str) else value
    return event


def _validate_event(
    raw: Any, index: int, seen_ids: dict[str, int], errors: list[dict[str, Any]]
) -> None:
    """Append a ``malformed_event`` error for each problem in one event."""
    path = f"events[{index}]"
    if not isinstance(raw, Mapping):
        errors.append(_error("malformed_event", "The event must be an object.", path))
        return
    named = [field for field in ("type", "action") if raw.get(field) is not None]
    if not named:
        errors.append(
            _error("malformed_event", "The event names no type or action.", path)
        )
    for field in named:
        value = raw.get(field)
        if not isinstance(value, str) or not value.strip():
            errors.append(
                _error(
                    "malformed_event",
                    f"The event's {field} must be a non-empty string.",
                    f"{path}.{field}",
                )
            )
    duration = raw.get("duration_ms")
    if duration is not None and not _is_duration(duration):
        errors.append(
            _error(
                "malformed_event",
                "The event's duration_ms must be a number >= 0.",
                f"{path}.duration_ms",
            )
        )
    timestamp = raw.get("timestamp")
    if timestamp is not None and not _is_iso8601(timestamp):
        errors.append(
            _error(
                "malformed_event",
                "The event's timestamp must be an ISO-8601 time.",
                f"{path}.timestamp",
            )
        )
    event_id = raw.get("id")
    if event_id is not None:
        key = str(event_id)
        if key in seen_ids:
            errors.append(
                _error(
                    "malformed_event",
                    f"The event id {event_id!r} is already used at "
                    f"events[{seen_ids[key]}].",
                    f"{path}.id",
                )
            )
        else:
            seen_ids[key] = index


def validate_trace(
    payload: Any,
    *,
    attempt: Any = None,
    max_bytes: int = MAX_TRACE_BYTES,
    max_events: int = MAX_EVENTS,
) -> dict[str, Any]:
    """Validate one user-supplied trace and normalize it for display.

    ``payload`` is bytes, a string or a dict, parsed as JSON data only --
    nothing in it is ever executed. ``attempt`` is the selected attempt the
    trace is attached to; its available identifiers check the trace's declared
    ones (mismatch rejects, unavailable warns). Returns ``{ok, errors,
    warnings, trace, evidence_label, event_count}``; on refusal ``ok`` is
    false and ``trace`` is ``None``. Errors and warnings are
    ``{code, message, path?}`` entries.
    """
    data, errors = _parse(payload, max_bytes)
    if errors:
        return {
            "ok": False,
            "errors": errors,
            "warnings": [],
            "trace": None,
            "evidence_label": EVIDENCE_LABEL,
            "event_count": 0,
        }

    warnings: list[dict[str, Any]] = []
    if data.get("format") != TRACE_FORMAT:
        errors.append(
            _error(
                "unsupported_format",
                f"The trace's format must be {TRACE_FORMAT!r}.",
                "format",
            )
        )
    version = data.get("version")
    if isinstance(version, bool) or version != TRACE_VERSION:
        errors.append(
            _error(
                "unsupported_version",
                f"The trace's version must be {TRACE_VERSION}.",
                "version",
            )
        )

    raw_events = data.get("events")
    event_count = len(raw_events) if isinstance(raw_events, list) else 0
    if not isinstance(raw_events, list) or not raw_events:
        errors.append(
            _error(
                "malformed_event",
                "The trace's events must be a non-empty list.",
                "events",
            )
        )
        raw_events = []
    elif len(raw_events) > max_events:
        errors.append(
            _error(
                "too_many_events",
                f"The trace carries {len(raw_events)} events; the limit is "
                f"{max_events}.",
                "events",
            )
        )

    seen_ids: dict[str, int] = {}
    for index, raw_event in enumerate(raw_events):
        _validate_event(raw_event, index, seen_ids, errors)

    declared = data.get("attempt")
    _check_identity(declared, attempt, errors, warnings)

    trace = None
    if not errors:
        trace = {
            "format": TRACE_FORMAT,
            "version": TRACE_VERSION,
            "attempt": (
                {
                    field: _redact(declared[field])
                    if isinstance(declared.get(field), str)
                    else declared.get(field)
                    for field in _ATTEMPT_FIELDS
                    if declared.get(field) is not None
                    and not isinstance(declared.get(field), (Mapping, list))
                }
                if isinstance(declared, Mapping)
                else {}
            ),
            "events": [
                _normalize_event(raw_event)
                for raw_event in raw_events
                if isinstance(raw_event, Mapping)
            ],
        }
    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "trace": trace,
        "evidence_label": EVIDENCE_LABEL,
        "event_count": event_count,
    }


def example_trace() -> dict[str, Any]:
    """A valid synthetic trace, downloadable as a starting point for a user's
    own export. Its identifiers are examples; a real trace names the attempt
    it was recorded from."""
    return {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": {
            "job_id": "example-stack#example-job",
            "stack": "example-stack",
            "case_id": "example-case",
            "trial": 1,
            "revision": "0123456789abcdef0123456789abcdef01234567",
        },
        "events": [
            {
                "id": "ev-1",
                "type": "file_read",
                "path": "src/app.py",
                "status": "ok",
                "timestamp": "2025-01-01T00:00:00Z",
                "duration_ms": 12,
                "summary": "Read the failing module.",
            },
            {
                "id": "ev-2",
                "type": "file_edit",
                "path": "src/app.py",
                "target": "src/app.py",
                "status": "ok",
                "timestamp": "2025-01-01T00:00:01Z",
                "duration_ms": 40,
                "summary": "Fixed the off-by-one error.",
            },
            {
                "id": "ev-3",
                "action": "run_tests",
                "status": "passed",
                "timestamp": "2025-01-01T00:00:02Z",
                "duration_ms": 1500,
                "summary": "All 42 tests pass.",
            },
        ],
    }


def _blank_state(state: Any) -> dict[str, Any]:
    """A copy of the attachment state with both sides present."""
    new_state = dict(state) if isinstance(state, Mapping) else {}
    for side in _SIDES:
        new_state.setdefault(side, None)
    return new_state


def attach_trace(
    state: Any, side: str, payload: Any, *, attempt: Any = None
) -> dict[str, Any]:
    """Attach a validated trace to one side of a comparison, purely.

    Returns ``{ok, state, errors, warnings, attachment}``. An invalid side or
    an invalid trace leaves the state unchanged (``ok`` false, ``attachment``
    ``None``); a valid attach replaces whatever the side held. Neither the
    state nor the attempt record is mutated. The attachment is labelled
    ``user-supplied`` and names its ``browser_attachment`` source.
    """
    if side not in _SIDES:
        return {
            "ok": False,
            "state": state,
            "errors": [
                _error("invalid_side", f"The side must be 'left' or 'right'.")
            ],
            "warnings": [],
            "attachment": None,
        }
    result = validate_trace(payload, attempt=attempt)
    if not result["ok"]:
        return {
            "ok": False,
            "state": state,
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
    new_state = _blank_state(state)
    new_state[side] = attachment
    return {
        "ok": True,
        "state": new_state,
        "errors": [],
        "warnings": result["warnings"],
        "attachment": attachment,
    }


def remove_trace(state: Any, side: str) -> dict[str, Any]:
    """The state without one side's attachment, purely. An unknown side
    leaves the state unchanged."""
    new_state = _blank_state(state)
    if side in _SIDES:
        new_state[side] = None
    return new_state
