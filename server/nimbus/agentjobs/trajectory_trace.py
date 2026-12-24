"""User-supplied detailed coding traces for trajectory comparison (#123).

A trace is parsed as JSON data only and never executed. Only allowlisted
display fields are kept; raw arguments/outputs and secrets are dropped.
"""

from __future__ import annotations

import copy
import json
import re
from datetime import datetime
from typing import Any

TRACE_FORMAT = "nimbus.trajectory-trace"
TRACE_VERSION = 1
MAX_TRACE_BYTES = 1048576
MAX_EVENTS = 5000
EVIDENCE_LABEL = "user-supplied"

ALLOWED_FIELDS = ("id", "type", "action", "target", "path", "status",
                  "timestamp", "duration_ms", "summary")
_IDENTITY_KEYS = ("job_id", "stack", "case_id", "trial", "revision")
_SECRET_RES = [
    re.compile(r"(?i)authorization\s*[:=]\s*bearer\s+\S+"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r"(?i)\b(?:api[_-]?key|password|secret|token)\s*[=:]\s*\S+"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{6,}"),
]


def example_trace() -> dict:
    return {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": {"job_id": "example-job", "stack": "example-stack",
                    "case_id": "example-case", "trial": 1,
                    "revision": "0000000"},
        "events": [
            {"id": "e1", "type": "read_file", "path": "src/app.py",
             "status": "ok", "timestamp": "2025-01-01T00:00:00Z",
             "duration_ms": 12, "summary": "Read the module under test"},
            {"id": "e2", "type": "edit_file", "path": "src/app.py",
             "status": "ok", "timestamp": "2025-01-01T00:00:05Z",
             "duration_ms": 40, "summary": "Fixed the off-by-one"},
            {"id": "e3", "type": "run_tests", "target": "tests/",
             "status": "ok", "timestamp": "2025-01-01T00:00:09Z",
             "duration_ms": 1500, "summary": "All tests pass"},
        ],
    }


def _err(code, message, path=None):
    e = {"code": code, "message": message}
    if path is not None:
        e["path"] = path
    return e


def _refuse(errors, warnings=None):
    return {"ok": False, "errors": errors, "warnings": warnings or [],
            "trace": None, "evidence_label": EVIDENCE_LABEL, "event_count": 0}


def redact(text: str) -> str:
    for rx in _SECRET_RES:
        text = rx.sub("[redacted]", text)
    return text


def _available_identity(attempt: Any) -> dict:
    if not isinstance(attempt, dict):
        return {}
    ident = attempt.get("identity") if isinstance(attempt.get("identity"), dict) else {}
    out = {
        "job_id": attempt.get("job_id") or ident.get("attempt_id") or attempt.get("attempt_id"),
        "stack": attempt.get("stack"),
        "case_id": attempt.get("case_id") or ident.get("task_id") or attempt.get("task_id"),
        "trial": attempt.get("trial") if attempt.get("trial") is not None else ident.get("trial"),
        "revision": attempt.get("revision") or attempt.get("starting_revision"),
    }
    return {k: v for k, v in out.items() if v is not None and v != ""}


def _valid_ts(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        datetime.fromisoformat(value.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return False
    return True


def validate_trace(payload, *, attempt=None, max_bytes=MAX_TRACE_BYTES,
                   max_events=MAX_EVENTS) -> dict:
    if isinstance(payload, (bytes, bytearray)):
        if len(payload) > max_bytes:
            return _refuse([_err("oversized", f"trace exceeds {max_bytes} bytes")])
        try:
            payload = bytes(payload).decode("utf-8")
        except UnicodeDecodeError:
            return _refuse([_err("malformed_json", "trace is not valid UTF-8")])
    if isinstance(payload, str):
        if len(payload.encode("utf-8")) > max_bytes:
            return _refuse([_err("oversized", f"trace exceeds {max_bytes} bytes")])
        try:
            data = json.loads(payload)
        except (ValueError, RecursionError) as exc:
            return _refuse([_err("malformed_json", f"invalid JSON: {exc}")])
    elif isinstance(payload, dict):
        data = payload
    else:
        return _refuse([_err("malformed_json", "trace must be JSON bytes, text or an object")])
    if not isinstance(data, dict) or data.get("format") != TRACE_FORMAT:
        return _refuse([_err("unsupported_format", f"format must be {TRACE_FORMAT!r}", "format")])
    version = data.get("version")
    if version != TRACE_VERSION or isinstance(version, bool):
        return _refuse([_err("unsupported_version", f"version must be {TRACE_VERSION}", "version")])

    warnings: list = []
    declared = data.get("attempt")
    if declared is None:
        declared = {}
    if not isinstance(declared, dict):
        return _refuse([_err("identity_mismatch", "attempt must be an object", "attempt")])
    available = _available_identity(attempt)
    mismatches = []
    for key in _IDENTITY_KEYS:
        want = declared.get(key)
        if want is None:
            continue
        have = available.get(key)
        if have is None:
            if attempt is not None:
                warnings.append({"code": "unverifiable_identifier",
                                 "message": f"{key} cannot be verified against the attempt",
                                 "path": f"attempt.{key}"})
        elif str(want) != str(have):
            mismatches.append(_err("identity_mismatch",
                                   f"{key} {want!r} does not match the attempt ({have!r})",
                                   f"attempt.{key}"))
    if mismatches:
        return _refuse(mismatches, warnings)

    events = data.get("events")
    if not isinstance(events, list) or not events:
        return _refuse([_err("malformed_event", "events must be a non-empty list", "events")], warnings)
    if len(events) > max_events:
        return _refuse([_err("too_many_events", f"more than {max_events} events", "events")], warnings)

    errors, normalized, seen = [], [], set()
    for i, ev in enumerate(events):
        p = f"events[{i}]"
        if not isinstance(ev, dict):
            errors.append(_err("malformed_event", "event must be an object", p))
            continue
        kind = ev.get("type", ev.get("action"))
        if not isinstance(kind, str) or not kind.strip():
            errors.append(_err("malformed_event", "event needs a type or action", p))
            continue
        bad = False
        eid = ev.get("id")
        if eid is not None:
            if isinstance(eid, bool) or not isinstance(eid, (str, int)):
                errors.append(_err("malformed_event", "id must be a string or integer", f"{p}.id"))
                bad = True
            elif eid in seen:
                errors.append(_err("malformed_event", f"duplicate id {eid!r}", f"{p}.id"))
                bad = True
            else:
                seen.add(eid)
        dur = ev.get("duration_ms")
        if dur is not None and (isinstance(dur, bool) or not isinstance(dur, (int, float))
                                or dur < 0 or dur != dur or dur == float("inf")):
            errors.append(_err("malformed_event", "duration_ms must be a number >= 0", f"{p}.duration_ms"))
            bad = True
        ts = ev.get("timestamp")
        if ts is not None and not _valid_ts(ts):
            errors.append(_err("malformed_event", "timestamp must be ISO-8601", f"{p}.timestamp"))
            bad = True
        out = {}
        for f in ALLOWED_FIELDS:
            if f not in ev or ev[f] is None:
                continue
            v = ev[f]
            if f in ("duration_ms",):
                out[f] = v
            elif isinstance(v, str):
                out[f] = redact(v)
            elif f == "id" and isinstance(v, int) and not isinstance(v, bool):
                out[f] = v
            elif isinstance(v, (int, float)) and not isinstance(v, bool):
                out[f] = redact(str(v))
            else:
                errors.append(_err("malformed_event", f"{f} must be a string", f"{p}.{f}"))
                bad = True
        if not bad:
            normalized.append(out)
    if errors:
        return _refuse(errors, warnings)

    safe_attempt = {k: redact(str(v)) if isinstance(v, str) else v
                    for k, v in declared.items() if k in _IDENTITY_KEYS}
    trace = {"format": TRACE_FORMAT, "version": TRACE_VERSION,
             "attempt": safe_attempt, "events": normalized}
    return {"ok": True, "errors": [], "warnings": warnings, "trace": trace,
            "evidence_label": EVIDENCE_LABEL, "event_count": len(normalized)}


def _side(side):
    if side not in ("left", "right"):
        raise ValueError("side must be 'left' or 'right'")
    return side


def _state(state) -> dict:
    s = state if isinstance(state, dict) else {}
    return {"left": copy.deepcopy(s.get("left")), "right": copy.deepcopy(s.get("right"))}


def attach_trace(state, side, payload, *, attempt=None) -> dict:
    _side(side)
    result = validate_trace(payload, attempt=attempt)
    if not result["ok"]:
        return {"ok": False, "state": _state(state), "errors": result["errors"],
                "warnings": result["warnings"], "attachment": None}
    attachment = {"evidence_label": EVIDENCE_LABEL, "source": "browser_attachment",
                  "side": side, "trace": result["trace"],
                  "event_count": result["event_count"], "warnings": result["warnings"]}
    new = _state(state)
    new[side] = attachment
    return {"ok": True, "state": new, "errors": [], "warnings": result["warnings"],
            "attachment": copy.deepcopy(attachment)}


def remove_trace(state, side) -> dict:
    _side(side)
    new = _state(state)
    new[side] = None
    return new
