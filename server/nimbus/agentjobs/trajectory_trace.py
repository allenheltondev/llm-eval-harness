"""A coding trace the user attaches to one side of a comparison (#123).

The stored evidence behind a comparison (:mod:`nimbus.agentjobs.trajectory`)
is what Nimbus itself recorded. A trace file is not: it comes from the user's
machine, nothing here can vouch for it, and so it is always labelled
``user-supplied`` and never written back to the run or job it sits beside.

:func:`validate_trace` reads the file as JSON data and nothing else. It refuses
an oversized or malformed file as a whole (a partial trace would read as a
complete one), checks every identifier the file declares against the attempt
it is being attached to, and returns only the allowlisted display fields.
Raw arguments and outputs are dropped, and secret-looking text in the fields
that are kept is redacted. The redaction matches common shapes only; it is not
a guarantee that a file holds no secret.

Stdlib only, and pure: nothing is read, stored or changed.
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
SOURCE = "browser_attachment"
SIDES = ("left", "right")

#: The only event fields that are kept, in the order they are written out.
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
_TEXT_FIELDS = ("type", "action", "target", "path", "status", "summary")
IDENTIFIER_FIELDS = ("job_id", "stack", "case_id", "trial", "revision")

#: The most problems one refusal lists.
_MAX_ERRORS = 20

_ISO_8601 = re.compile(
    r"\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}([.,]\d+)?)?(Z|[+-]\d{2}(:?\d{2})?)?)?",
    re.ASCII,
)

# A quoted value is taken whole, and an unquoted one up to the next space, so no
# part of a secret is left behind.
_VALUE = r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\S+)"""
# In this order: the Bearer patterns run before the key=value one, which would
# otherwise take "Bearer" for the secret in "token=Bearer abc".
_SECRET_PATTERNS = (
    # Authorization: Bearer|Basic|token <credential>
    re.compile(
        r"""(authorization["']?\s*[:=]\s*["']?(?:(?:bearer|basic|token|apikey)\s+)?)"""
        r"""(?!(?:bearer|basic|token|apikey)\s)[^\s"']+""",
        re.IGNORECASE,
    ),
    re.compile(r"""\b(bearer\s+)[^\s"']+""", re.IGNORECASE),
    # api_key=..., password: ..., AWS_SECRET_ACCESS_KEY=..., access_token=...
    re.compile(
        r"""((?:api[_-]?key|password|passwd|secret|token)(?:_access_key|_key|_token)?"""
        r"""["']?\s*[=:]\s*)""" + _VALUE,
        re.IGNORECASE,
    ),
    # sk-... keys, which need no label to be recognised.
    re.compile(r"(?<![A-Za-z0-9])()sk-[A-Za-z0-9_-]+"),
)


def example_trace() -> dict[str, Any]:
    """A valid synthetic trace, offered for download.

    It declares no identifiers, so it can be attached to any attempt as it is.
    """
    return {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": {},
        "events": [
            {
                "id": "e1",
                "type": "file_read",
                "path": "src/cart.py",
                "status": "ok",
                "timestamp": "2026-01-15T10:00:00Z",
                "duration_ms": 14,
                "summary": "Read the cart total calculation",
            },
            {
                "id": "e2",
                "type": "file_edit",
                "path": "src/cart.py",
                "status": "ok",
                "timestamp": "2026-01-15T10:00:21Z",
                "duration_ms": 32,
                "summary": "Round the total after applying the discount",
            },
            {
                "id": "e3",
                "type": "command",
                "target": "unit tests",
                "status": "failed",
                "timestamp": "2026-01-15T10:00:40Z",
                "duration_ms": 2150,
                "summary": "1 test failed",
            },
        ],
    }


def _problem(code: str, message: str, path: str | None = None) -> dict[str, str]:
    problem = {"code": code, "message": message}
    if path is not None:
        problem["path"] = path
    return problem


def _refused(
    errors: list[dict[str, str]], warnings: list[dict[str, str]] | None = None
) -> dict[str, Any]:
    return {
        "ok": False,
        "errors": errors[:_MAX_ERRORS],
        "warnings": warnings or [],
        "trace": None,
        "evidence_label": EVIDENCE_LABEL,
        "event_count": 0,
    }


def _reject_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


def _parse(payload: Any, max_bytes: int) -> tuple[Any, dict[str, str] | None]:
    """The payload as fresh JSON data, or why it cannot be read."""
    oversized = _problem("oversized", f"The trace is larger than {max_bytes} bytes")
    unreadable = _problem("malformed_json", "The trace is not valid JSON")
    try:
        if isinstance(payload, Mapping):
            # Serialized and read back: held to the same size and JSON rules as a
            # file, and nothing returned shares objects with the caller's.
            raw = json.dumps(
                payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            ).encode("utf-8", "surrogatepass")
        elif isinstance(payload, str):
            raw = payload.encode("utf-8", "surrogatepass")
        elif isinstance(payload, bytes | bytearray):
            raw = bytes(payload)
        else:
            return None, unreadable
        if len(raw) > max_bytes:
            return None, oversized
        return json.loads(raw.decode("utf-8-sig"), parse_constant=_reject_constant), None
    except (ValueError, TypeError, RecursionError):
        return None, unreadable


def _redact(text: str) -> str:
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(r"\1[redacted]", text)
    return text


def _encodable(text: str) -> bool:
    """False for a lone surrogate: JSON can spell one, but no response can carry it."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


# --------------------------------------------------------------------------- #
# Identity
# --------------------------------------------------------------------------- #


def _available(attempt: Mapping[str, Any] | None) -> dict[str, set[str]]:
    """The identifiers an attempt has, each with every spelling that names it.

    Takes flat identifiers or a normalized attempt (#122). A job's attempt id
    is ``{stack}#{jobId}``, so it also names the stack and the job on their own.
    """
    attempt = attempt if isinstance(attempt, Mapping) else {}
    identity = attempt.get("identity")
    identity = identity if isinstance(identity, Mapping) else {}

    def first(*values: Any) -> str | None:
        return next((str(v) for v in values if v is not None and v != ""), None)

    found: dict[str, set[str]] = {field: set() for field in IDENTIFIER_FIELDS}
    job_id = first(attempt.get("job_id"))
    stack = first(attempt.get("stack"))
    attempt_id = first(identity.get("attempt_id"), attempt.get("attempt_id"))
    if job_id:
        found["job_id"].add(job_id)
    if attempt_id:
        found["job_id"].add(attempt_id)
        prefix, separator, suffix = attempt_id.partition("#")
        if separator:
            found["job_id"].add(suffix)
            stack = stack or prefix
    if stack:
        found["stack"].add(stack)
        if job_id:
            found["job_id"].add(f"{stack}#{job_id}")
    for field, value in (
        ("case_id", first(attempt.get("case_id"), identity.get("task_id"), attempt.get("task_id"))),
        ("trial", first(identity.get("trial"), attempt.get("trial"))),
        ("revision", first(attempt.get("starting_revision"), attempt.get("revision"))),
    ):
        if value:
            found[field].add(value)
    return found


def _check_identity(
    declared: Any, attempt: Mapping[str, Any] | None
) -> tuple[dict[str, Any], list[dict[str, str]], list[dict[str, str]]]:
    """The declared identifiers to keep, with what contradicts or cannot be checked.

    Messages name the field and never repeat a value from the file.
    """
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    kept: dict[str, Any] = {}
    if declared is None:
        return kept, errors, warnings
    if not isinstance(declared, Mapping):
        errors.append(_problem("identity_mismatch", "'attempt' must be an object", "attempt"))
        return kept, errors, warnings
    available = _available(attempt)
    for field in IDENTIFIER_FIELDS:
        value = declared.get(field)
        if value is None:
            continue
        path = f"attempt.{field}"
        if isinstance(value, bool) or not isinstance(value, str | int) or value == "":
            errors.append(
                _problem("identity_mismatch", f"{field} must be a string or an integer", path)
            )
        elif isinstance(value, str) and not _encodable(value):
            errors.append(_problem("identity_mismatch", f"{field} is not valid text", path))
        elif not available[field]:
            warnings.append(
                _problem(
                    "unverifiable_identifier",
                    f"The attempt records no {field}, so the file's could not be checked",
                    path,
                )
            )
            kept[field] = _redact(value) if isinstance(value, str) else value
        elif str(value) not in available[field]:
            errors.append(
                _problem(
                    "identity_mismatch",
                    f"The file's {field} does not match the selected attempt",
                    path,
                )
            )
        else:
            kept[field] = _redact(value) if isinstance(value, str) else value
    return kept, errors, warnings


# --------------------------------------------------------------------------- #
# Events
# --------------------------------------------------------------------------- #


def _valid_timestamp(value: Any) -> bool:
    if not isinstance(value, str) or not _ISO_8601.fullmatch(value):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _check_event(event: Any, index: int, seen_ids: set[str]) -> list[dict[str, str]]:
    path = f"events[{index}]"
    if not isinstance(event, Mapping):
        return [_problem("malformed_event", "An event must be an object", path)]
    errors: list[dict[str, str]] = []

    def bad(field: str, message: str) -> None:
        errors.append(_problem("malformed_event", message, f"{path}.{field}"))

    for field in _TEXT_FIELDS:
        value = event.get(field)
        if value is not None and not (isinstance(value, str) and _encodable(value)):
            bad(field, f"{field} must be a string")
    if not any(isinstance(event.get(f), str) and event[f].strip() for f in ("type", "action")):
        bad("type", "An event needs a type or an action")

    event_id = event.get("id")
    if event_id is not None:
        if (
            isinstance(event_id, bool)
            or not isinstance(event_id, str | int)
            or event_id == ""
            or (isinstance(event_id, str) and not _encodable(event_id))
        ):
            bad("id", "id must be a string or an integer")
        elif str(event_id) in seen_ids:
            bad("id", "Another event already has this id")
        else:
            seen_ids.add(str(event_id))

    duration = event.get("duration_ms")
    if duration is not None and (
        isinstance(duration, bool)
        or not isinstance(duration, int | float)
        or (isinstance(duration, float) and not math.isfinite(duration))
        or duration < 0
    ):
        bad("duration_ms", "duration_ms must be a number of 0 or more")

    timestamp = event.get("timestamp")
    if timestamp is not None and not _valid_timestamp(timestamp):
        bad("timestamp", "timestamp must be an ISO-8601 date and time")
    return errors


def _display_event(event: Mapping[str, Any]) -> dict[str, Any]:
    kept: dict[str, Any] = {}
    for field in DISPLAY_FIELDS:
        value = event.get(field)
        if value is not None:
            kept[field] = _redact(value) if isinstance(value, str) else value
    return kept


def validate_trace(
    payload: Any,
    *,
    attempt: Mapping[str, Any] | None = None,
    max_bytes: int = MAX_TRACE_BYTES,
    max_events: int = MAX_EVENTS,
) -> dict[str, Any]:
    """Check one trace file against the attempt it is offered for.

    Args:
        payload: The file as bytes or text, or already parsed into a dict.
        attempt: The selected attempt: flat identifiers (``job_id``, ``stack``,
            ``case_id``, ``trial``, ``revision``) or a normalized attempt from
            the comparison. A declared identifier that contradicts it rejects
            the file; one the attempt does not record only warns.
        max_bytes, max_events: Limits past which the file is refused.

    Returns:
        ``ok``, ``errors`` and ``warnings`` (``{code, message, path?}``),
        ``trace`` (the display-safe copy, ``None`` when refused),
        ``evidence_label`` and ``event_count``.
    """
    data, problem = _parse(payload, max_bytes)
    if problem:
        return _refused([problem])
    if not isinstance(data, dict) or data.get("format") != TRACE_FORMAT:
        return _refused(
            [_problem("unsupported_format", f"'format' must be {TRACE_FORMAT!r}", "format")]
        )
    version = data.get("version")
    if type(version) is not int or version != TRACE_VERSION:
        return _refused(
            [_problem("unsupported_version", f"'version' must be {TRACE_VERSION}", "version")]
        )
    events = data.get("events")
    if not isinstance(events, list) or not events:
        return _refused(
            [_problem("malformed_event", "'events' must be a non-empty list", "events")]
        )
    if len(events) > max_events:
        return _refused(
            [_problem("too_many_events", f"A trace holds at most {max_events} events", "events")]
        )

    declared, errors, warnings = _check_identity(data.get("attempt"), attempt)
    seen_ids: set[str] = set()
    for index, event in enumerate(events):
        errors += _check_event(event, index, seen_ids)
        if len(errors) >= _MAX_ERRORS:
            break
    if errors:
        return _refused(errors, warnings)
    trace = {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": declared,
        "events": [_display_event(event) for event in events],
    }
    return {
        "ok": True,
        "errors": [],
        "warnings": warnings,
        "trace": trace,
        "evidence_label": EVIDENCE_LABEL,
        "event_count": len(events),
    }


# --------------------------------------------------------------------------- #
# Attachments of the current comparison
# --------------------------------------------------------------------------- #


def _check_side(side: str) -> None:
    if side not in SIDES:
        raise ValueError(f"side must be one of {SIDES}")


def attach_trace(
    state: Mapping[str, Any],
    side: str,
    payload: Any,
    *,
    attempt: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """``state`` (``{left, right}``) with ``payload`` attached to one side.

    A refused file leaves the state as it was, so an earlier attachment stays.
    Returns a new state; neither the given one nor the attempt is changed.
    """
    _check_side(side)
    result = validate_trace(payload, attempt=attempt)
    new_state = deepcopy(dict(state))
    attachment = None
    if result["ok"]:
        attachment = {
            "evidence_label": EVIDENCE_LABEL,
            "source": SOURCE,
            "side": side,
            "trace": result["trace"],
            "event_count": result["event_count"],
            "warnings": result["warnings"],
        }
        new_state = {"left": None, "right": None, **new_state, side: deepcopy(attachment)}
    return {
        "ok": result["ok"],
        "state": new_state,
        "errors": result["errors"],
        "warnings": result["warnings"],
        "attachment": attachment,
    }


def remove_trace(state: Mapping[str, Any], side: str) -> dict[str, Any]:
    """``state`` with nothing attached to ``side``. The given state is unchanged."""
    _check_side(side)
    return {"left": None, "right": None, **deepcopy(dict(state)), side: None}
