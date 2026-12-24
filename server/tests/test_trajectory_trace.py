import copy
import json

from nimbus.agentjobs import trajectory_trace as tt

ATTEMPT = {
    "identity": {"attempt_id": "stk#j1", "task_id": "c1", "trial": 2},
    "stack": "stk",
    "starting_revision": "abc",
}


def trace(**over):
    t = tt.example_trace()
    t.update(over)
    return t


def codes(r):
    return [e["code"] for e in r["errors"]]


def test_example_valid_and_json_roundtrip():
    ex = tt.example_trace()
    r = tt.validate_trace(json.dumps(ex).encode())
    assert r["ok"] and r["event_count"] == 3
    assert r["evidence_label"] == "user-supplied"
    assert {w["code"] for w in r["warnings"]} == {"unverifiable_identifier"}


def test_identity_match_and_mismatch():
    t = trace(attempt={"job_id": "j1", "stack": "stk", "case_id": "c1", "trial": 2, "revision": "abc"})
    r = tt.validate_trace(t, attempt=ATTEMPT)
    assert r["ok"] and not r["warnings"]
    t["attempt"]["case_id"] = "other"
    r = tt.validate_trace(t, attempt=ATTEMPT)
    assert not r["ok"] and r["trace"] is None and codes(r) == ["identity_mismatch"]


def test_refusals():
    assert codes(tt.validate_trace("x" * 20, max_bytes=5)) == ["oversized"]
    assert codes(tt.validate_trace("{nope")) == ["malformed_json"]
    assert codes(tt.validate_trace(b"\xff")) == ["malformed_json"]
    assert codes(tt.validate_trace(trace(format="x"))) == ["unsupported_format"]
    assert codes(tt.validate_trace(trace(version=2))) == ["unsupported_version"]
    assert codes(tt.validate_trace(trace(events=[{"type": "a"}] * 3), max_events=2)) == [
        "too_many_events"
    ]
    for events in ([], "x", [{"summary": "no type"}], [{"type": "a", "duration_ms": -1}],
                   [{"type": "a", "timestamp": "yesterday"}],
                   [{"id": "1", "type": "a"}, {"id": "1", "type": "b"}]):
        assert codes(tt.validate_trace(trace(events=events))) == ["malformed_event"]


def test_sanitizes_events():
    ev = {
        "type": "run",
        "command": "curl",
        "output": "o",
        "arguments": {"a": 1},
        "extra": 1,
        "summary": "used api_key=abc123 and Authorization: Bearer xyz and sk-abcdef123",
    }
    r = tt.validate_trace(trace(events=[ev]))
    out = r["trace"]["events"][0]
    assert set(out) == {"type", "summary"}
    assert "abc123" not in out["summary"] and "xyz" not in out["summary"]
    assert "sk-" not in out["summary"] and "[redacted]" in out["summary"]


def test_attach_replace_remove_pure():
    state = {"left": None, "right": None}
    orig = copy.deepcopy(state)
    a = tt.attach_trace(state, "left", tt.example_trace())
    assert a["ok"] and state == orig
    assert a["attachment"]["source"] == "browser_attachment"
    s1 = a["state"]
    bad = tt.attach_trace(s1, "left", "{bad")
    assert not bad["ok"] and bad["state"] == s1 and bad["attachment"] is None
    t2 = trace(events=[{"type": "only"}])
    s2 = tt.attach_trace(s1, "left", t2)["state"]
    assert s2["left"]["event_count"] == 1 and s1["left"]["event_count"] == 3
    s3 = tt.remove_trace(s2, "left")
    assert s3["left"] is None and s2["left"] is not None


def test_attempt_not_mutated():
    a = copy.deepcopy(ATTEMPT)
    tt.validate_trace(tt.example_trace(), attempt=a)
    assert a == ATTEMPT
