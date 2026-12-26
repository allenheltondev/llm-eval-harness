"""User-supplied coding traces for a trajectory comparison (#123).

An Updraft job records a step summary and no tool transcript, so a user who has
the detailed trace of an attempt can attach it beside the comparison (#122) as
a JSON file::

    {"format": "nimbus.trajectory-trace", "version": 1,
     "attempt": {"job_id"?, "stack"?, "case_id"?, "trial"?, "revision"?},
     "events": [{"id"?, "type" | "action", "target"?, "path"?, "status"?,
                 "timestamp"?, "duration_ms"?, "summary"?}]}

The file is untrusted. It is parsed as JSON data and nothing in it is executed;
it is refused whole when it is too large, malformed, or declares an identifier
that contradicts the attempt it is attached to. Only :data:`EVENT_FIELDS`
survive: raw arguments, outputs, commands and unknown fields are dropped, and
recognizable secrets in the kept strings are redacted. What is left is labeled
user-supplied: neither Nimbus nor Updraft recorded it.

Everything here is pure. A trace is never stored, and attaching one leaves the
attempt it describes as it was. Standard library only.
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

#: The only event fields kept, all of them for display.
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
_TEXT_FIELDS = ("type", "action", "target", "path", "status", "summary")
IDENTIFIER_FIELDS = ("job_id", "stack", "case_id", "trial", "revision")

#: A file with thousands of bad events is refused once, not thousands of times.
_MAX_ERRORS = 50

_REDACTED = "[redacted]"
# Each pattern keeps its first group (the name of the secret) and replaces the
# rest. Repetitions are bounded or cannot overlap, so a hostile string cannot
# make matching quadratic.
_SECRET_PATTERNS = (
    re.compile(
        r"""(\bauthorization["']?[ \t]{0,8}[:=][ \t]{0,8}["']?(?:(?:bearer|basic|token)[ \t]+)?)"""
        r"""[^\s"']+""",
        re.IGNORECASE,
    ),
    re.compile(r"(\bbearer[ \t]+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE),
    re.compile(
        r"""((?:api[_-]?key|password|passwd|secret|token(?!s))[A-Za-z0-9_-]{0,64}["']?"""
        r"""[ \t]{0,8}[:=][ \t]{0,8})"""
        r"""(?:"[^"]*"?|'[^']*'?|[^\s"']+)""",
        re.IGNORECASE,
    ),
    re.compile(r"()(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{3,}"),
    re.compile(r"()(?<![A-Za-z0-9])(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,})"),
    re.compile(r"()(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}"),
)

_ISO_8601 = re.compile(
    r"\d{4}-?\d{2}-?\d{2}"
    r"(?:[T ]\d{2}(?::?\d{2}(?::?\d{2}(?:[.,]\d+)?)?)?(?:Z|[+-]\d{2}(?::?\d{2})?)?)?",
    re.ASCII,
)


def example_trace() -> dict[str, Any]:
    """A small synthetic trace to download and start from.

    It declares no identifiers, so it attaches to any attempt; a real trace
    should name the ones it knows.
    """
    return {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": {},
        "events": [
            {
                "id": "e1",
                "type": "file_read",
                "path": "src/example.py",
                "status": "ok",
                "timestamp": "2026-01-01T12:00:00Z",
                "duration_ms": 12,
                "summary": "Read the module under change (synthetic example).",
            },
            {
                "id": "e2",
                "type": "file_edit",
                "path": "src/example.py",
                "status": "ok",
                "timestamp": "2026-01-01T12:00:05Z",
                "duration_ms": 40,
                "summary": "Handled the empty-input case.",
            },
            {
                "id": "e3",
                "action": "run_tests",
                "target": "tests/test_example.py",
                "status": "passed",
                "timestamp": "2026-01-01T12:00:20Z",
                "duration_ms": 1500,
                "summary": "All example tests passed.",
            },
        ],
    }


def _clean(text: str) -> str:
    """A string safe to serve and show: valid UTF-8, secrets redacted."""
    text = text.encode("utf-8", "replace").decode("utf-8")
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(lambda match: match.group(1) + _REDACTED, text)
    return text


def _error(code: str, message: str, path: str | None = None) -> dict[str, str]:
    entry = {"code": code, "message": message}
    if path is not None:
        entry["path"] = path
    return entry


def _result(
    errors: list[dict[str, str]],
    warnings: list[dict[str, str]] | None = None,
    trace: dict[str, Any] | None = None,
) -> dict[str, Any]:
    accepted = not errors
    return {
        "ok": accepted,
        "errors": errors,
        "warnings": warnings or [],
        "trace": trace if accepted else None,
        "evidence_label": EVIDENCE_LABEL,
        "event_count": len(trace["events"]) if accepted and trace else 0,
    }


def _refused(code: str, message: str, path: str | None = None) -> dict[str, Any]:
    return _result([_error(code, message, path)])


def _reject_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


def _parse(payload: Any, max_bytes: int) -> tuple[Any, dict[str, Any] | None]:
    """The payload as fresh JSON data, or the refusal. Size is checked first."""
    too_big = _refused("oversized", f"The trace is larger than {max_bytes} bytes")
    malformed = _refused("malformed_json", "The trace is not valid UTF-8 JSON")
    try:
        if isinstance(payload, Mapping):
            # Round-tripped, so the caller's object is never shared or changed.
            payload = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        if isinstance(payload, str):
            if len(payload) > max_bytes:
                return None, too_big
            size = len(payload.encode("utf-8", "surrogatepass"))
        elif isinstance(payload, bytes | bytearray):
            size = len(payload)
        else:
            return None, malformed
        if size > max_bytes:
            return None, too_big
        if not isinstance(payload, str):
            payload = bytes(payload).decode("utf-8")
        return json.loads(payload.removeprefix("﻿"), parse_constant=_reject_constant), None
    except (TypeError, ValueError, RecursionError):
        return None, malformed


def _scalar(value: Any) -> str | None:
    """An identifier as text; ``None`` for a missing one or anything else."""
    if isinstance(value, str):
        return value or None
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


def _available_identifiers(attempt: Mapping[str, Any] | None) -> dict[str, set[str]]:
    """What the attempt records, as the values a trace may name each identifier by.

    Takes a flat mapping or a normalized attempt (#122). The latter has no stack
    or job id of its own: a job's ``attempt_id`` is ``{stack}#{jobId}``, so both
    are read from it. A native run has neither.
    """
    attempt = attempt if isinstance(attempt, Mapping) else {}
    identity = attempt.get("identity")
    identity = identity if isinstance(identity, Mapping) else {}

    def first(*values: Any) -> str | None:
        return next((text for text in map(_scalar, values) if text is not None), None)

    found = {
        "job_id": first(attempt.get("job_id")),
        "stack": first(attempt.get("stack")),
        "case_id": first(attempt.get("case_id"), identity.get("task_id")),
        "trial": first(attempt.get("trial"), identity.get("trial")),
        "revision": first(attempt.get("revision"), attempt.get("starting_revision")),
    }
    available = {name: {value} for name, value in found.items() if value is not None}
    attempt_id = first(identity.get("attempt_id"), attempt.get("attempt_id"))
    if attempt_id is not None and attempt.get("source") != "native_run":
        stack, separator, job_id = attempt_id.partition("#")
        if separator:
            available.setdefault("stack", {stack})
            job_id = found["job_id"] or job_id
        else:
            job_id = found["job_id"] or attempt_id
        available["job_id"] = {job_id, attempt_id}
    return available


def _check_identity(
    declared: Any, attempt: Mapping[str, Any] | None
) -> tuple[dict[str, Any], list[dict[str, str]], list[dict[str, str]]]:
    """The declared identifiers as kept, with mismatches and what went unchecked."""
    if declared is None:
        return {}, [], []
    if not isinstance(declared, dict):
        error = _error("unsupported_format", "`attempt` must be an object", "attempt")
        return {}, [error], []
    available = _available_identifiers(attempt)
    kept: dict[str, Any] = {}
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    for name in IDENTIFIER_FIELDS:
        value = declared.get(name)
        if value is None:
            continue
        path = f"attempt.{name}"
        text = _scalar(value)
        if text is None:
            errors.append(
                _error("unsupported_format", f"`{path}` must be text or a whole number", path)
            )
            continue
        kept[name] = _clean(value) if isinstance(value, str) else value
        if name not in available:
            warnings.append(
                _error(
                    "unverifiable_identifier",
                    f"The attempt records no {name}, so the trace's could not be checked",
                    path,
                )
            )
        elif text not in available[name]:
            # The values are not echoed: the declared one is untrusted text.
            errors.append(
                _error("identity_mismatch", f"The trace's {name} is not this attempt's", path)
            )
    return kept, errors, warnings


def _timestamp_ok(value: Any) -> bool:
    if not isinstance(value, str) or not _ISO_8601.fullmatch(value):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _duration_ok(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    return value >= 0 and (isinstance(value, int) or math.isfinite(value))


def _normalize_events(events: list[Any]) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Each event cut down to its allowlisted fields, in the order given."""
    kept: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    seen: set[str] = set()

    def bad(message: str, path: str) -> None:
        errors.append(_error("malformed_event", message, path))

    for index, event in enumerate(events):
        if len(errors) >= _MAX_ERRORS:
            break
        path = f"events[{index}]"
        if not isinstance(event, dict):
            bad("An event must be an object", path)
            continue
        entry: dict[str, Any] = {}
        for field in EVENT_FIELDS:
            value = event.get(field)
            if value is None:
                continue
            if field == "duration_ms":
                if not _duration_ok(value):
                    bad("`duration_ms` must be a number of 0 or more", f"{path}.{field}")
                    continue
            elif field == "timestamp":
                if not _timestamp_ok(value):
                    bad("`timestamp` must be an ISO-8601 date and time", f"{path}.{field}")
                    continue
            elif field == "id":
                identifier = _scalar(value)
                if identifier is None:
                    bad("`id` must be text or a whole number", f"{path}.{field}")
                    continue
                if identifier in seen:
                    bad("Another event has the same `id`", f"{path}.{field}")
                    continue
                seen.add(identifier)
            elif not isinstance(value, str):
                bad(f"`{field}` must be text", f"{path}.{field}")
                continue
            entry[field] = _clean(value) if isinstance(value, str) else value
        if not any(isinstance(event.get(name), str) and event[name] for name in ("type", "action")):
            bad("An event needs a `type` or an `action`", path)
        kept.append(entry)
    return kept, errors


def validate_trace(
    payload: Any,
    *,
    attempt: Mapping[str, Any] | None = None,
    max_bytes: int = MAX_TRACE_BYTES,
    max_events: int = MAX_EVENTS,
) -> dict[str, Any]:
    """Check one trace file against the format and, if given, the attempt.

    Returns ``{ok, errors, warnings, trace, evidence_label, event_count}``.
    ``trace`` is the normalized trace, or ``None`` when anything was wrong:
    there is no partial acceptance. An identifier the trace declares and the
    attempt does not record is a warning, never a refusal.
    """
    data, refusal = _parse(payload, max_bytes)
    if refusal is not None:
        return refusal
    if not isinstance(data, dict) or data.get("format") != TRACE_FORMAT:
        return _refused("unsupported_format", f"`format` must be {TRACE_FORMAT!r}", "format")
    version = data.get("version")
    if type(version) is not int or version != TRACE_VERSION:
        return _refused("unsupported_version", f"`version` must be {TRACE_VERSION}", "version")
    events = data.get("events")
    if not isinstance(events, list) or not events:
        return _refused("malformed_event", "`events` must be a non-empty list", "events")
    if len(events) > max_events:
        return _refused("too_many_events", f"A trace holds at most {max_events} events", "events")
    identifiers, mismatches, warnings = _check_identity(data.get("attempt"), attempt)
    kept, malformed = _normalize_events(events)
    trace = {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": identifiers,
        "events": kept,
    }
    return _result(mismatches + malformed, warnings, trace)


def _check_side(side: str) -> None:
    if side not in SIDES:
        raise ValueError(f"side must be one of {SIDES}, not {side!r}")


def attach_trace(
    state: Mapping[str, Any],
    side: str,
    payload: Any,
    *,
    attempt: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """``state`` with a validated trace attached to ``side``, replacing any there.

    Returns ``{ok, state, errors, warnings, attachment}``. A refused trace leaves
    the state as it was, so a bad replacement keeps the earlier attachment.
    """
    _check_side(side)
    checked = validate_trace(payload, attempt=attempt)
    updated = deepcopy(dict(state))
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
        updated[side] = deepcopy(attachment)
    return {
        "ok": checked["ok"],
        "state": updated,
        "errors": checked["errors"],
        "warnings": checked["warnings"],
        "attachment": attachment,
    }


def remove_trace(state: Mapping[str, Any], side: str) -> dict[str, Any]:
    """``state`` without ``side``'s attachment."""
    _check_side(side)
    updated = deepcopy(dict(state))
    updated[side] = None
    return updated
