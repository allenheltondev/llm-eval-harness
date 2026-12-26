"""User-supplied trajectory trace validation and attachment (#123)."""

from __future__ import annotations

import copy
import json

from nimbus.agentjobs import trajectory_trace as tt

ATTEMPT = {
    "identity": {"attempt_id": "prod#job-1", "task_id": "case-1", "trial": 2},
    "stack": "prod",
    "starting_revision": "abc123",
}


def trace(**over):
    t = {
        "format": tt.TRACE_FORMAT,
        "version": 1,
        "attempt": {},
        "events": [{"id": "a", "type": "edit", "path": "x.py"}],
    }
    t.update(over)
    return t


def codes(result):
    return [e["code"] for e in result["errors"]]


def test_example_is_valid_and_labelled():
    result = tt.validate_trace(json.dumps(tt.example_trace()))
    assert result["ok"] and result["evidence_label"] == "user-supplied"
    assert result["event_count"] == 3


def test_accepts_bytes_str_dict():
    t = trace()
    for payload in (json.dumps(t), json.dumps(t).encode(), t):
        assert tt.validate_trace(payload)["ok"]


def test_refusals():
    assert codes(tt.validate_trace(b"x" * 20, max_bytes=5)) == ["oversized"]
    assert codes(tt.validate_trace("{nope")) == ["malformed_json"]
    assert codes(tt.validate_trace(b"\xff\xfe")) == ["malformed_json"]
    assert codes(tt.validate_trace(trace(format="other"))) == ["unsupported_format"]
    assert codes(tt.validate_trace(trace(version=2))) == ["unsupported_version"]
    assert codes(tt.validate_trace(trace(events=[{"type": "a"}] * 3), max_events=2)) == [
        "too_many_events"
    ]
    bad = [
        [],
        "x",
        [{"path": "a"}],
        [{"type": "a", "duration_ms": -1}],
        [{"type": "a", "timestamp": "yesterday"}],
        [{"id": "1", "type": "a"}, {"id": "1", "type": "b"}],
        ["str"],
    ]
    for events in bad:
        r = tt.validate_trace(trace(events=events))
        assert not r["ok"] and r["trace"] is None
        assert codes(r)[0] == "malformed_event"


def test_identity_checks():
    ok = tt.validate_trace(
        trace(attempt={"job_id": "job-1", "stack": "prod", "case_id": "case-1", "trial": 2}),
        attempt=ATTEMPT,
    )
    assert ok["ok"] and not ok["warnings"]
    for field, value in (("job_id", "job-9"), ("stack", "dev"), ("trial", 3), ("revision", "z")):
        r = tt.validate_trace(trace(attempt={field: value}), attempt=ATTEMPT)
        assert codes(r) == ["identity_mismatch"] and r["trace"] is None
    r = tt.validate_trace(trace(attempt={"job_id": "j"}))
    assert r["ok"] and r["warnings"][0]["code"] == "unverifiable_identifier"


def test_events_are_sanitized():
    event = {
        "id": "1",
        "type": "run",
        "summary": "used api_key=abc123 and Authorization: Bearer xyz and sk-live99",
        "command": "rm -rf /",
        "output": "secret",
        "arguments": {"a": 1},
        "extra": 1,
        "duration_ms": 5,
    }
    r = tt.validate_trace(trace(events=[event, {"action": "b", "target": "token=zzz"}]))
    first, second = r["trace"]["events"]
    assert set(first) == {"id", "type", "summary", "duration_ms"}
    assert "abc123" not in first["summary"] and "xyz" not in first["summary"]
    assert "sk-live99" not in first["summary"] and "[redacted]" in first["summary"]
    assert second["target"] == "[redacted]"


def test_attach_replace_remove_are_pure():
    attempt = copy.deepcopy(ATTEMPT)
    state = {"left": None, "right": None}
    first = tt.attach_trace(state, "left", trace(), attempt=attempt)
    assert first["ok"] and state == {"left": None, "right": None}
    att = first["attachment"]
    assert att["source"] == "browser_attachment" and att["side"] == "left"
    assert att["evidence_label"] == "user-supplied" and att["event_count"] == 1
    second = tt.attach_trace(
        first["state"], "left", trace(events=[{"type": "a"}, {"type": "b"}]), attempt=attempt
    )
    assert second["state"]["left"]["event_count"] == 2
    assert first["state"]["left"]["event_count"] == 1
    bad = tt.attach_trace(second["state"], "left", "{", attempt=attempt)
    assert not bad["ok"] and bad["attachment"] is None and bad["state"] == second["state"]
    removed = tt.remove_trace(second["state"], "left")
    assert removed["left"] is None and second["state"]["left"] is not None
    assert attempt == ATTEMPT
