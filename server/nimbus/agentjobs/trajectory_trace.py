"""User-supplied coding traces attached to a trajectory comparison (#123).

A trace is a small, versioned JSON document a user attaches in the browser to
one side of a comparison. It is *evidence the user supplied*, not something the
job recorded, so every result carries ``evidence_label: "user-supplied"``.

The payload is parsed as JSON data only and never executed. Only allowlisted
display fields survive normalization; raw ``input``/``output``/``arguments``/
``command`` and unknown fields are dropped, and secret-looking text in kept
strings is replaced with ``[redacted]``. Declared identifiers are checked
against the attempt they are attached to: a mismatch rejects the trace, an
identifier the attempt does not record only warns.

All functions are pure; neither the payload, the attempt nor the attachment
state is mutated.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

TRACE_FORMAT = "nimbus.trajectory-trace"
TRACE_VERSION = 1
MAX_TRACE_BYTES = 1_048_576
MAX_EVENTS = 5000
EVIDENCE_LABEL = "user-supplied"
SOURCE = "browser_attachment"
SIDES = ("left", "right")

ALLOWED_EVENT_FIELDS = (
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
_STRING_FIELDS = ("id", "type", "action", "target", "path", "status", "summary")
_IDENTITY_FIELDS = ("job_id", "stack", "case_id", "trial", "revision")
_MAX_STRING = 500

_REDACTED = "[redacted]"
_SECRET_PATTERNS = (
    re.compile(r"(?i)authorization\s*[:=]\s*bearer\s+\S+"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r"(?i)\b(?:api[_-]?key|password|passwd|secret|token)\b\s*[:=]\s*\S+"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{6,}"),
)


def _redact(text: str) -> str:
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(_REDACTED, text)
    return text


def _error(code: str, message: str, path: str | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"code": code, "message": message}
    if path is not None:
        entry["path"] = path
    return entry


def example_trace() -> dict[str, Any]:
    """A valid synthetic trace users can download and edit."""
    return {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": {
            "job_id": "job-example",
            "stack": "example-stack",
            "case_id": "case-example",
            "trial": 1,
            "revision": "0000000000000000000000000000000000000000",
        },
        "events": [
            {
                "id": "e1",
                "type": "read_file",
                "path": "src/app.py",
                "status": "ok",
                "timestamp": "2025-01-01T12:00:00Z",
                "duration_ms": 12,
                "summary": "Read the module under test",
            },
            {
                "id": "e2",
                "type": "edit_file",
                "path": "src/app.py",
                "status": "ok",
                "timestamp": "2025-01-01T12:00:05Z",
                "duration_ms": 40,
                "summary": "Fixed the off-by-one in pagination",
            },
            {
                "id": "e3",
                "type": "run_tests",
                "target": "tests/test_app.py",
                "status": "passed",
                "timestamp": "2025-01-01T12:00:20Z",
                "duration_ms": 1500,
                "summary": "Targeted tests pass",
            },
        ],
    }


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


def _refuse(error: dict[str, Any], warnings: list[dict[str, Any]] | None = None, count: int = 0):
    return _result(False, [error], warnings or [], None, count)


def _available_identifiers(attempt: Mapping[str, Any] | None) -> dict[str, Any]:
    """Identifiers the attempt records, from flat keys or the #122 shape."""
    if not isinstance(attempt, Mapping):
        return {}
    identity = attempt.get("identity")
    identity = identity if isinstance(identity, Mapping) else {}
    attempt_id = identity.get("attempt_id")
    stack = attempt.get("stack")
    job_id = attempt.get("job_id")
    if isinstance(attempt_id, str) and "#" in attempt_id:
        prefix, _, suffix = attempt_id.partition("#")
        stack = stack if stack is not None else prefix
        job_id = job_id if job_id is not None else suffix
    elif job_id is None:
        job_id = attempt_id if attempt_id is not None else attempt.get("id")
    found = {
        "job_id": job_id,
        "stack": stack,
        "case_id": attempt.get("case_id") if attempt.get("case_id") is not None else identity.get("task_id"),
        "trial": attempt.get("trial") if attempt.get("trial") is not None else identity.get("trial"),
        "revision": attempt.get("revision")
        if attempt.get("revision") is not None
        else attempt.get("starting_revision"),
    }
    return {key: value for key, value in found.items() if value not in (None, "")}


def _check_identity(
    declared: Mapping[str, Any], attempt: Mapping[str, Any] | None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    available = _available_identifiers(attempt)
    for key in _IDENTITY_FIELDS:
        value = declared.get(key)
        if value is None:
            continue
        path = f"attempt.{key}"
        if key not in available:
            warnings.append(
                _error(
                    "unverifiable_identifier",
                    f"The attempt does not record {key}, so the trace's {key} cannot be verified.",
                    path,
                )
            )
        elif str(value) != str(available[key]):
            errors.append(
                _error(
                    "identity_mismatch",
                    f"The trace's {key} does not match the selected attempt.",
                    path,
                )
            )
    return errors, warnings


def _parse_timestamp(value: str) -> bool:
    try:
        datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value)
    except ValueError:
        return False
    return True


def _normalize_event(index: int, event: Any) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    base = f"events[{index}]"
    if not isinstance(event, dict):
        return None, [_error("malformed_event", "Event must be an object.", base)]
    errors: list[dict[str, Any]] = []
    out: dict[str, Any] = {}
    if not (event.get("type") or event.get("action")):
        errors.append(_error("malformed_event", "Event needs a type.", f"{base}.type"))
    for field in ALLOWED_EVENT_FIELDS:
        if field not in event or event[field] is None:
            continue
        value = event[field]
        path = f"{base}.{field}"
        if field in _STRING_FIELDS:
            if not isinstance(value, str) or (field in ("type", "action") and not value.strip()):
                errors.append(_error("malformed_event", f"{field} must be a string.", path))
                continue
            out[field] = _redact(value)[:_MAX_STRING]
        elif field == "timestamp":
            if not isinstance(value, str) or not _parse_timestamp(value):
                errors.append(_error("malformed_event", "timestamp must be ISO-8601.", path))
                continue
            out[field] = value
        elif field == "duration_ms":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0 or value != value:
                errors.append(
                    _error("malformed_event", "duration_ms must be a number >= 0.", path)
                )
                continue
            out[field] = value
    return (None if errors else out), errors


def validate_trace(
    payload: Any,
    *,
    attempt: Mapping[str, Any] | None = None,
    max_bytes: int = MAX_TRACE_BYTES,
    max_events: int = MAX_EVENTS,
) -> dict[str, Any]:
    """Validate and normalize a trace. Never raises on bad input."""
    if isinstance(payload, (bytes, bytearray)):
        raw: bytes | None = bytes(payload)
    elif isinstance(payload, str):
        raw = payload.encode("utf-8", "replace")
    else:
        raw = None
    if raw is not None:
        size = len(raw)
    else:
        try:
            size = len(json.dumps(payload).encode("utf-8"))
        except (TypeError, ValueError):
            return _refuse(_error("malformed_json", "Trace is not JSON data."))
    if size > max_bytes:
        return _refuse(_error("oversized", f"Trace is larger than {max_bytes} bytes."))

    if raw is not None:
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return _refuse(_error("malformed_json", "Trace is not valid JSON."))
    else:
        data = payload
    if not isinstance(data, dict):
        return _refuse(_error("malformed_json", "Trace must be a JSON object."))

    if data.get("format") != TRACE_FORMAT:
        return _refuse(_error("unsupported_format", f"format must be {TRACE_FORMAT}.", "format"))
    version = data.get("version")
    if isinstance(version, bool) or version != TRACE_VERSION:
        return _refuse(_error("unsupported_version", f"version must be {TRACE_VERSION}.", "version"))

    declared = data.get("attempt", {})
    if declared is None:
        declared = {}
    if not isinstance(declared, dict):
        return _refuse(_error("malformed_event", "attempt must be an object.", "attempt"))
    id_errors, warnings = _check_identity(declared, attempt)
    if id_errors:
        return _result(False, id_errors, warnings, None, 0)

    events = data.get("events")
    if not isinstance(events, list) or not events:
        return _refuse(
            _error("malformed_event", "events must be a non-empty list.", "events"), warnings
        )
    if len(events) > max_events:
        return _refuse(
            _error("too_many_events", f"Trace has more than {max_events} events.", "events"),
            warnings,
            len(events),
        )

    normalized: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, event in enumerate(events):
        clean, event_errors = _normalize_event(index, event)
        errors.extend(event_errors)
        if clean is not None:
            raw_id = event.get("id")
            if raw_id is not None:
                if raw_id in seen:
                    errors.append(
                        _error("malformed_event", "Duplicate event id.", f"events[{index}].id")
                    )
                seen.add(raw_id)
            normalized.append(clean)
    if errors:
        return _result(False, errors, warnings, None, len(events))

    shown: dict[str, Any] = {}
    for key in _IDENTITY_FIELDS:
        value = declared.get(key)
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            shown[key] = _redact(value)[:_MAX_STRING] if isinstance(value, str) else value
    trace = {"format": TRACE_FORMAT, "version": TRACE_VERSION, "attempt": shown, "events": normalized}
    return _result(True, [], warnings, trace, len(normalized))


def attach_trace(
    state: Mapping[str, Any] | None,
    side: str,
    payload: Any,
    *,
    attempt: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Attach (or replace) a trace on ``side``. Invalid input leaves state as is."""
    current = copy.deepcopy(dict(state)) if state else {}
    current.setdefault("left", None)
    current.setdefault("right", None)
    if side not in SIDES:
        return {
            "ok": False,
            "state": current,
            "errors": [_error("invalid_side", "side must be 'left' or 'right'.")],
            "warnings": [],
            "attachment": None,
        }
    result = validate_trace(payload, attempt=attempt)
    if not result["ok"]:
        return {
            "ok": False,
            "state": current,
            "errors": result["errors"],
            "warnings": result["warnings"],
            "attachment": None,
        }
    attachment = {
        "evidence_label": EVIDENCE_LABEL,
        "source": SOURCE,
        "side": side,
        "trace": result["trace"],
        "event_count": result["event_count"],
        "warnings": result["warnings"],
    }
    current[side] = attachment
    return {
        "ok": True,
        "state": current,
        "errors": [],
        "warnings": result["warnings"],
        "attachment": attachment,
    }


def remove_trace(state: Mapping[str, Any] | None, side: str) -> dict[str, Any]:
    current = copy.deepcopy(dict(state)) if state else {}
    current.setdefault("left", None)
    current.setdefault("right", None)
    if side in SIDES:
        current[side] = None
    return current
