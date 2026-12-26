"""Attach a detailed coding trace from the browser (#123).

A user-supplied trace is *evidence the user brought*, never a stored job:
it is validated against the selected attempt's available identifiers,
reduced to allowlisted display fields (raw arguments, outputs and secrets
are omitted, never executed), and labelled ``user-supplied`` everywhere.
Attaching, replacing or removing one is a pure state transition for the
current comparison; the original job/attempt is never mutated.
"""

from __future__ import annotations

import copy
import json
import re
from datetime import datetime
from typing import Any

TRACE_FORMAT = "nimbus.trajectory-trace"
TRACE_VERSION = 1
MAX_TRACE_BYTES = 1_048_576
MAX_EVENTS = 5_000
EVIDENCE_LABEL = "user-supplied"

_EVENT_FIELDS = ("id", "type", "action", "target", "path", "status",
                 "timestamp", "duration_ms", "summary")
_ATTEMPT_FIELDS = ("job_id", "stack", "case_id", "trial", "revision")
_SECRET_RE = re.compile(
    r"(?i)authorization\s*[:=]\s*(?:bearer\s+)?\S+|bearer\s+\S+"
    r"|(api[_-]?key|password|secret|token)\s*[:=]\s*\S+"
    r"|sk-[A-Za-z0-9_-]{8,}")


def _redact(value: Any) -> Any:
    if isinstance(value, str):
        return _SECRET_RE.sub("[redacted]", value)
    return value


def example_trace() -> dict[str, Any]:
    """The downloadable example: synthetic, valid, no real identifiers."""
    return {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": {"job_id": "example-job", "stack": "example-stack",
                    "case_id": "example-case", "trial": 1,
                    "revision": "0" * 40},
        "events": [
            {"id": "e1", "type": "read", "path": "src/example.py",
             "status": "success", "timestamp": "2026-01-01T00:00:00Z",
             "duration_ms": 12, "summary": "Read the example module"},
            {"id": "e2", "type": "edit", "path": "src/example.py",
             "status": "success", "timestamp": "2026-01-01T00:00:05Z",
             "duration_ms": 30, "summary": "Edited the example module"},
            {"id": "e3", "type": "test", "target": "tests/test_example.py",
             "status": "success", "timestamp": "2026-01-01T00:00:09Z",
             "duration_ms": 400, "summary": "Ran the example tests"},
        ],
    }


def _attempt_identifiers(attempt: Any) -> dict[str, Any]:
    """Available identifiers from a #122 normalized attempt or a flat dict."""
    if not isinstance(attempt, dict):
        return {}
    identity = attempt.get("identity") if isinstance(attempt.get("identity"), dict) else {}
    flat = {
        "job_id": attempt.get("job_id") or attempt.get("id") or identity.get("attempt_id"),
        "stack": attempt.get("stack"),
        "case_id": attempt.get("case_id") or attempt.get("task_id") or identity.get("task_id"),
        "trial": (attempt.get("trial") if attempt.get("trial") is not None
                  else identity.get("trial")),
        "revision": (attempt.get("revision") or attempt.get("base_sha")
                     or attempt.get("starting_revision")),
    }
    return {k: v for k, v in flat.items() if v is not None}


def _err(code: str, message: str, path: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"code": code, "message": message}
    if path:
        out["path"] = path
    return out


def validate_trace(payload: Any, *, attempt: Any = None,
                   max_bytes: int = MAX_TRACE_BYTES,
                   max_events: int = MAX_EVENTS) -> dict[str, Any]:
    """Validate + normalize a trace. Refusal is ``ok: False`` with coded
    errors and ``trace: None``; content is parsed as JSON data only."""
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    def refuse() -> dict[str, Any]:
        return {"ok": False, "errors": errors, "warnings": warnings,
                "trace": None, "evidence_label": EVIDENCE_LABEL, "event_count": 0}

    data = payload
    if isinstance(payload, (bytes, bytearray, str)):
        raw = payload.encode() if isinstance(payload, str) else bytes(payload)
        if len(raw) > max_bytes:
            errors.append(_err("oversized", f"trace is {len(raw)} bytes; limit is {max_bytes}"))
            return refuse()
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            errors.append(_err("malformed_json", "trace is not valid JSON"))
            return refuse()
    elif isinstance(payload, dict):
        if len(json.dumps(payload, default=str).encode()) > max_bytes:
            errors.append(_err("oversized", f"trace exceeds {max_bytes} bytes"))
            return refuse()
    if not isinstance(data, dict):
        errors.append(_err("malformed_json", "trace must be a JSON object"))
        return refuse()
    if data.get("format") != TRACE_FORMAT:
        errors.append(_err("unsupported_format", f"format must be {TRACE_FORMAT!r}", "format"))
    if data.get("version") != TRACE_VERSION or isinstance(data.get("version"), bool):
        errors.append(_err("unsupported_version", f"version must be {TRACE_VERSION}", "version"))

    declared = data.get("attempt") if isinstance(data.get("attempt"), dict) else {}
    declared = {k: declared[k] for k in _ATTEMPT_FIELDS if declared.get(k) is not None}
    if attempt is not None:
        available = _attempt_identifiers(attempt)
        for field in _ATTEMPT_FIELDS:
            if field in declared and field in available:
                if str(declared[field]) != str(available[field]):
                    errors.append(_err(
                        "identity_mismatch",
                        f"trace {field} does not match the selected attempt",
                        f"attempt.{field}"))
            elif field in declared:
                warnings.append(_err(
                    "unverifiable_identifier",
                    f"attempt has no {field} to check the trace against",
                    f"attempt.{field}"))

    events = data.get("events")
    normalized: list[dict[str, Any]] = []
    if not isinstance(events, list) or not events:
        errors.append(_err("malformed_event", "events must be a non-empty list", "events"))
    elif len(events) > max_events:
        errors.append(_err("too_many_events",
                           f"{len(events)} events; limit is {max_events}", "events"))
    else:
        seen_ids: set[str] = set()
        for i, event in enumerate(events):
            path = f"events[{i}]"
            if not isinstance(event, dict):
                errors.append(_err("malformed_event", "event must be an object", path))
                continue
            kind = event.get("type") or event.get("action")
            if not isinstance(kind, str) or not kind.strip():
                errors.append(_err("malformed_event", "event needs a type/action", path))
                continue
            duration = event.get("duration_ms")
            if duration is not None and (not isinstance(duration, (int, float))
                                          or isinstance(duration, bool) or duration < 0):
                errors.append(_err("malformed_event", "duration_ms must be >= 0", path))
                continue
            stamp = event.get("timestamp")
            if stamp is not None:
                try:
                    datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
                except ValueError:
                    errors.append(_err("malformed_event", "timestamp is not ISO-8601", path))
                    continue
            event_id = str(event.get("id") or f"event-{i + 1}")
            if event_id in seen_ids:
                errors.append(_err("malformed_event", f"duplicate event id {event_id!r}", path))
                continue
            seen_ids.add(event_id)
            clean = {k: _redact(event[k]) for k in _EVENT_FIELDS
                     if event.get(k) is not None}
            clean["id"] = event_id
            clean["type"] = kind
            normalized.append(clean)
    if errors:
        return refuse()
    trace = {"format": TRACE_FORMAT, "version": TRACE_VERSION,
             "attempt": declared, "events": normalized,
             "evidence_label": EVIDENCE_LABEL}
    return {"ok": True, "errors": [], "warnings": warnings, "trace": trace,
            "evidence_label": EVIDENCE_LABEL, "event_count": len(normalized)}


def attach_trace(state: dict[str, Any] | None, side: str, payload: Any,
                 *, attempt: Any = None) -> dict[str, Any]:
    """Attach (or replace) one side's trace. Pure: inputs are not mutated,
    and a refused attachment returns the state unchanged."""
    if side not in ("left", "right"):
        raise ValueError(f"side must be 'left' or 'right', got {side!r}")
    current = {"left": None, "right": None, **copy.deepcopy(state or {})}
    result = validate_trace(payload, attempt=attempt)
    if not result["ok"]:
        return {"ok": False, "state": current, "errors": result["errors"],
                "warnings": result["warnings"], "attachment": None}
    attachment = {"evidence_label": EVIDENCE_LABEL, "source": "browser_attachment",
                  "side": side, "trace": result["trace"],
                  "event_count": result["event_count"],
                  "warnings": result["warnings"]}
    current[side] = attachment
    return {"ok": True, "state": current, "errors": [],
            "warnings": result["warnings"], "attachment": attachment}


def remove_trace(state: dict[str, Any] | None, side: str) -> dict[str, Any]:
    """Remove one side's attachment. Pure; the other side is preserved."""
    if side not in ("left", "right"):
        raise ValueError(f"side must be 'left' or 'right', got {side!r}")
    current = {"left": None, "right": None, **copy.deepcopy(state or {})}
    current[side] = None
    return current
