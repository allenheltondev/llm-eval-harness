"""User-supplied coding trace attached to one side of a comparison (#123).

A trace is a small, versioned JSON document a user uploads from the browser.
It is parsed as data only (never executed), checked against the identifiers
of the attempt it is attached to, and reduced to allowlisted display fields.
Raw arguments, outputs and commands are dropped and secret-looking strings
are redacted. Attaching never mutates the attempt or the original job; the
result is always labelled ``user-supplied`` evidence.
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
MAX_TRACE_BYTES = 1048576
MAX_EVENTS = 5000
EVIDENCE_LABEL = "user-supplied"
ATTACHMENT_SOURCE = "browser_attachment"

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
_STRING_FIELDS = ("id", "type", "action", "target", "path", "status", "summary")
_MAX_STRING = 2000
_IDENTITY_FIELDS = ("job_id", "stack", "case_id", "trial", "revision")

_SECRET_PATTERNS = (
    re.compile(r"(?i)authorization\s*[:=]\s*bearer\s+[^\s\"']+"),
    re.compile(r"(?i)\b(?:api[_-]?key|password|secret|token)\s*[=:]\s*[^\s\"',;&]+"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r"\bsk-[A-Za-z0-9_-]+"),
)


def redact_text(text: str) -> str:
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[redacted]", text)
    return text


def example_trace() -> dict[str, Any]:
    """A valid, synthetic trace users can download as a starting point."""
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
                "id": "e1",
                "type": "read_file",
                "path": "src/app.py",
                "status": "ok",
                "timestamp": "2025-01-01T10:00:00Z",
                "duration_ms": 12,
                "summary": "Read the module under test",
            },
            {
                "id": "e2",
                "type": "edit_file",
                "path": "src/app.py",
                "status": "ok",
                "timestamp": "2025-01-01T10:00:05Z",
                "duration_ms": 40,
                "summary": "Fixed the off-by-one error",
            },
            {
                "id": "e3",
                "action": "run_tests",
                "target": "tests/test_app.py",
                "status": "passed",
                "timestamp": "2025-01-01T10:00:20Z",
                "duration_ms": 2300,
                "summary": "All tests pass",
            },
        ],
    }


def _err(code: str, message: str, path: str | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if path is not None:
        error["path"] = path
    return error


def _refuse(errors: list[dict[str, Any]], warnings: list[dict[str, Any]], count: int = 0):
    return {
        "ok": False,
        "errors": errors,
        "warnings": warnings,
        "trace": None,
        "evidence_label": EVIDENCE_LABEL,
        "event_count": count,
    }


def _parse_timestamp(value: str) -> bool:
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        datetime.fromisoformat(text)
    except ValueError:
        return False
    return "T" in text or len(text) >= 10


def _available(attempt: Mapping[str, Any] | None) -> dict[str, list[str]]:
    """Identifier values (as strings) the attempt offers, per trace field."""
    out: dict[str, list[str]] = {f: [] for f in _IDENTITY_FIELDS}
    if not isinstance(attempt, Mapping):
        return out
    identity = attempt.get("identity")
    identity = identity if isinstance(identity, Mapping) else {}

    def add(field: str, *values: Any) -> None:
        for value in values:
            if value is not None and value != "" and not isinstance(value, (dict, list)):
                out[field].append(str(value))

    attempt_id = identity.get("attempt_id")
    add("job_id", attempt.get("job_id"))
    add("stack", attempt.get("stack"))
    if isinstance(attempt_id, str) and attempt_id:
        if "#" in attempt_id:
            stack, _, job = attempt_id.partition("#")
            add("job_id", attempt_id, job)
            if not out["stack"]:
                add("stack", stack)
        else:
            add("job_id", attempt_id)
    add("case_id", attempt.get("case_id"), identity.get("task_id"))
    add("trial", attempt.get("trial"), identity.get("trial"))
    add("revision", attempt.get("revision"), attempt.get("starting_revision"))
    return out


def _check_identity(
    declared: Any, attempt: Mapping[str, Any] | None, errors: list, warnings: list
) -> None:
    if declared is None:
        return
    if not isinstance(declared, Mapping):
        errors.append(_err("malformed_event", "attempt must be an object", "attempt"))
        return
    available = _available(attempt)
    for field in _IDENTITY_FIELDS:
        value = declared.get(field)
        if value is None or isinstance(value, (dict, list)):
            continue
        options = available[field]
        if not options:
            warnings.append(
                _err(
                    "unverifiable_identifier",
                    f"{field} cannot be verified: the attempt has no {field} recorded",
                    f"attempt.{field}",
                )
            )
        elif str(value) not in options:
            errors.append(
                _err(
                    "identity_mismatch",
                    f"{field} does not match the attempt it is attached to",
                    f"attempt.{field}",
                )
            )


def _normalize_event(event: Any, index: int, seen: set[str], errors: list) -> dict | None:
    base = f"events[{index}]"
    if not isinstance(event, Mapping):
        errors.append(_err("malformed_event", "event must be an object", base))
        return None
    before = len(errors)
    kind = event.get("type", event.get("action"))
    if not isinstance(kind, str) or not kind.strip():
        errors.append(_err("malformed_event", "event needs a type or action", base))
    out: dict[str, Any] = {}
    for field in DISPLAY_FIELDS:
        if field not in event or event[field] is None:
            continue
        value = event[field]
        if field == "duration_ms":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                errors.append(
                    _err(
                        "malformed_event",
                        "duration_ms must be a number >= 0",
                        f"{base}.duration_ms",
                    )
                )
                continue
            out[field] = value
        elif field == "timestamp":
            if not isinstance(value, str) or not _parse_timestamp(value):
                errors.append(
                    _err(
                        "malformed_event",
                        "timestamp must be ISO-8601",
                        f"{base}.timestamp",
                    )
                )
                continue
            out[field] = value
        else:
            if isinstance(value, bool) or not isinstance(value, (str, int, float)):
                errors.append(
                    _err("malformed_event", f"{field} must be a string", f"{base}.{field}")
                )
                continue
            out[field] = redact_text(str(value))[:_MAX_STRING]
    if "id" in out:
        if out["id"] in seen:
            errors.append(_err("malformed_event", "duplicate event id", f"{base}.id"))
        seen.add(out["id"])
    return out if len(errors) == before else None


def validate_trace(
    payload: Any,
    *,
    attempt: Mapping[str, Any] | None = None,
    max_bytes: int = MAX_TRACE_BYTES,
    max_events: int = MAX_EVENTS,
) -> dict[str, Any]:
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    if isinstance(payload, (bytes, bytearray)):
        if len(payload) > max_bytes:
            return _refuse([_err("oversized", f"trace exceeds {max_bytes} bytes")], warnings)
        try:
            data = json.loads(bytes(payload).decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return _refuse([_err("malformed_json", "trace is not valid UTF-8 JSON")], warnings)
    elif isinstance(payload, str):
        if len(payload.encode("utf-8", "replace")) > max_bytes:
            return _refuse([_err("oversized", f"trace exceeds {max_bytes} bytes")], warnings)
        try:
            data = json.loads(payload)
        except (ValueError, RecursionError):
            return _refuse([_err("malformed_json", "trace is not valid JSON")], warnings)
    elif isinstance(payload, Mapping):
        try:
            size = len(json.dumps(payload).encode("utf-8"))
        except (TypeError, ValueError):
            return _refuse([_err("malformed_json", "trace is not JSON data")], warnings)
        if size > max_bytes:
            return _refuse([_err("oversized", f"trace exceeds {max_bytes} bytes")], warnings)
        data = copy.deepcopy(dict(payload))
    else:
        return _refuse([_err("malformed_json", "trace must be JSON")], warnings)

    if not isinstance(data, dict) or data.get("format") != TRACE_FORMAT:
        return _refuse(
            [_err("unsupported_format", f"format must be {TRACE_FORMAT}", "format")], warnings
        )
    version = data.get("version")
    if isinstance(version, bool) or version != TRACE_VERSION:
        return _refuse(
            [_err("unsupported_version", f"version must be {TRACE_VERSION}", "version")],
            warnings,
        )

    _check_identity(data.get("attempt"), attempt, errors, warnings)
    mismatches = [e for e in errors if e["code"] == "identity_mismatch"]
    if mismatches or errors:
        return _refuse(errors, warnings)

    events = data.get("events")
    if not isinstance(events, list) or not events:
        return _refuse(
            [_err("malformed_event", "events must be a non-empty list", "events")], warnings
        )
    if len(events) > max_events:
        return _refuse(
            [_err("too_many_events", f"trace has more than {max_events} events", "events")],
            warnings,
            len(events),
        )

    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, event in enumerate(events):
        item = _normalize_event(event, index, seen, errors)
        if item is not None:
            normalized.append(item)
    if errors:
        return _refuse(errors, warnings, len(events))

    declared = data.get("attempt") if isinstance(data.get("attempt"), Mapping) else {}
    safe_attempt = {
        f: redact_text(str(declared[f]))[:_MAX_STRING]
        for f in _IDENTITY_FIELDS
        if declared.get(f) is not None and not isinstance(declared[f], (dict, list))
    }
    trace = {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": safe_attempt,
        "events": normalized,
    }
    return {
        "ok": True,
        "errors": [],
        "warnings": warnings,
        "trace": trace,
        "evidence_label": EVIDENCE_LABEL,
        "event_count": len(normalized),
    }


def _empty_state(state: Mapping[str, Any] | None) -> dict[str, Any]:
    state = state if isinstance(state, Mapping) else {}
    return {"left": copy.deepcopy(state.get("left")), "right": copy.deepcopy(state.get("right"))}


def _check_side(side: str) -> None:
    if side not in ("left", "right"):
        raise ValueError("side must be 'left' or 'right'")


def attach_trace(
    state: Mapping[str, Any] | None,
    side: str,
    payload: Any,
    *,
    attempt: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Attach (or replace) a trace on one side. Invalid input leaves state as is."""
    _check_side(side)
    result = validate_trace(payload, attempt=attempt)
    new_state = _empty_state(state)
    if not result["ok"]:
        return {
            "ok": False,
            "state": new_state,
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
    new_state[side] = attachment
    return {
        "ok": True,
        "state": new_state,
        "errors": [],
        "warnings": result["warnings"],
        "attachment": attachment,
    }


def remove_trace(state: Mapping[str, Any] | None, side: str) -> dict[str, Any]:
    _check_side(side)
    new_state = _empty_state(state)
    new_state[side] = None
    return new_state
