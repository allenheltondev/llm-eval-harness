import copy
import json

from nimbus.agentjobs import trajectory_trace as t


def _ex(**kw):
    d = t.example_trace()
    d.update(kw)
    return d


def test_example_valid():
    r = t.validate_trace(json.dumps(t.example_trace()))
    assert r["ok"] and r["event_count"] == 3 and r["evidence_label"] == "user-supplied"
    assert {w["code"] for w in r["warnings"]} == set()


def test_refusals():
    code = lambda p, **k: t.validate_trace(p, **k)["errors"][0]["code"]
    assert code(b"x" * 20, max_bytes=5) == "oversized"
    assert code("{nope") == "malformed_json"
    assert code(_ex(format="x")) == "unsupported_format"
    assert code(_ex(version=2)) == "unsupported_version"
    assert code(_ex(events=[])) == "malformed_event"
    assert code(_ex(events=[{"path": "a"}])) == "malformed_event"
    assert code(_ex(events=[{"type": "a", "duration_ms": -1}])) == "malformed_event"
    assert code(_ex(events=[{"type": "a", "timestamp": "yesterday"}])) == "malformed_event"
    assert code(_ex(events=[{"id": "1", "type": "a"}, {"id": "1", "type": "b"}])) == "malformed_event"
    assert code(_ex(events=[{"type": "a"}] * 3), max_events=2) == "too_many_events"
    r = t.validate_trace(_ex(events=[]))
    assert r["trace"] is None and not r["ok"]


def test_identity():
    r = t.validate_trace(t.example_trace(), attempt={"job_id": "other"})
    assert r["errors"][0]["code"] == "identity_mismatch"
    att = {"identity": {"attempt_id": "example-job", "task_id": "example-case", "trial": 1},
           "stack": "example-stack"}
    r = t.validate_trace(t.example_trace(), attempt=att)
    assert r["ok"] and [w["path"] for w in r["warnings"]] == ["attempt.revision"]
    assert all(w["code"] == "unverifiable_identifier" for w in r["warnings"])


def test_sanitize():
    d = _ex(events=[{"type": "run", "command": "rm -rf /", "output": "x", "extra": 1,
                     "summary": "used api_key=abc123 and Bearer tok.en and sk-abcdef123456"}])
    r = t.validate_trace(d)
    ev = r["trace"]["events"][0]
    assert set(ev) == {"type", "summary"}
    assert "abc123" not in ev["summary"] and "tok.en" not in ev["summary"]
    assert "sk-abc" not in ev["summary"] and "[redacted]" in ev["summary"]


def test_attach_remove_pure():
    state = {"left": None, "right": None}
    before = copy.deepcopy(state)
    payload = t.example_trace()
    pb = copy.deepcopy(payload)
    r = t.attach_trace(state, "left", payload)
    assert r["ok"] and state == before and payload == pb
    s1 = r["state"]
    assert s1["left"]["source"] == "browser_attachment" and s1["right"] is None
    bad = t.attach_trace(s1, "left", "{")
    assert not bad["ok"] and bad["state"] == s1 and bad["attachment"] is None
    s2 = t.attach_trace(s1, "left", _ex(events=[{"type": "z"}]))["state"]
    assert s2["left"]["event_count"] == 1
    s3 = t.remove_trace(s2, "left")
    assert s3["left"] is None and s2["left"] is not None
