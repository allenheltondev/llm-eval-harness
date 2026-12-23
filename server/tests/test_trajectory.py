import json

import pytest

from nimbus.trajectory import compare_attempts


def native(id="r1", user="u", case="c1", status="completed", calls=True, **kw):
    doc = {
        "id": id,
        "status": status,
        "config": {"user": user, "case_id": case},
        "model_id": "m1",
        "system_prompt": "s",
        "user_prompt": "p",
        "tool_transcript": [
            {
                "tool_use_id": "t1",
                "name": "a",
                "input": {"api_key": "SECRET1", "q": "password=hunter2"},
                "output": "ok",
                "duration_ms": 5,
                "error": None,
            },
            {
                "tool_use_id": "t2",
                "name": "b",
                "input": {},
                "output": None,
                "duration_ms": None,
                "error": None,
            },
        ]
        if calls
        else [],
        "metrics": {"tokens": 3},
        "error": None,
    }
    doc.update(kw)
    return doc


def job(id="j1", tenant="t", sha="abc", issue=1, kind="implement", **kw):
    doc = {
        "id": id,
        "stack": "s",
        "job_id": id,
        "tenant_id": tenant,
        "repository": "o/r",
        "issue": issue,
        "kind": kind,
        "status": "done",
        "outcome": "success",
        "verification_passed": True,
        "tags": {"benchmark_id": "b", "task_id": "c1", "team": "A", "trial": 2},
        "ran": {"base_sha": sha, "issue_fingerprint": "fp"},
        "steps": [
            {"kind": "plan", "agent": "x", "run_id": "r0", "extra": "LEAK"},
            {"kind": "revision", "agent": "y", "model": "mm", "run_id": "r1"},
            {"kind": "implement", "agent": "z", "run_id": "r2"},
        ],
        "telemetry": {"cost": 1.5},
    }
    doc.update(kw)
    return doc


def cmp(lhs, rhs, ls="native_run", rs="native_run", **kw):
    return compare_attempts(lhs, rhs, left_source=ls, right_source=rs, **kw)


def codes(out):
    return {f["code"] for f in out["flags"]}


def test_native_pair_detailed_and_redacted():
    out = cmp(native("a"), native("b"))
    assert out["paired_conclusion"] == {"level": "detailed", "allowed": True, "reasons": []}
    assert json.loads(json.dumps(out)) == out
    text = json.dumps(out)
    assert "SECRET1" not in text and "hunter2" not in text and "redact" in text
    s = out["attempts"][0]["steps"]
    assert [x["source_id"] for x in s] == ["t1", "t2"]
    assert "duration_ms" in s[1]["missing_fields"]
    assert out["attempts"][0]["identity"]["trial"] is None


def test_same_attempt_refused():
    out = cmp(native("a"), native("a"))
    assert "same_attempt" in codes(out)
    assert out["paired_conclusion"]["level"] == "none" and not out["paired_conclusion"]["allowed"]
    assert out["paired_conclusion"]["reasons"]


def test_different_and_unverifiable_task():
    assert "different_task" in codes(cmp(native("a"), native("b", case="c2")))
    out = cmp(native("a", case=None), native("b", case=None, user_prompt="q"))
    assert "different_task" in codes(out)
    out = cmp(native("a", case=None, system_prompt=None, user_prompt=None), native("b", case=None))
    assert "unverifiable_task" in codes(out) and not out["paired_conclusion"]["allowed"]


def test_updraft_credit_and_unknown_fields():
    out = cmp(job("a"), job("b"), "updraft_job", "updraft_job")
    a = out["attempts"][0]
    assert a["credited_step"] == {
        "index": 1,
        "source_id": "r1",
        "kind": "revision",
        "agent": "y",
        "model": "mm",
        "effort": None,
    }
    assert [s["credited"] for s in a["steps"]] == [False, True, False]
    assert "LEAK" not in json.dumps(out)
    assert a["identity"]["arm"] == "A" and a["identity"]["trial"] == 2
    assert a["evidence_level"] == "step_summary" and a["usage"] == {"cost": 1.5}
    assert out["paired_conclusion"]["level"] == "outcome_only"


def test_review_job_credits_review_step():
    j = job(
        kind="review",
        steps=[{"kind": "implement", "run_id": "x"}, {"kind": "review", "run_id": "y"}],
    )
    assert (
        cmp(j, job("b"), "updraft_job", "updraft_job")["attempts"][0]["credited_step"]["source_id"]
        == "y"
    )


def test_revisions():
    out = cmp(job("a"), job("b", sha="zzz"), "updraft_job", "updraft_job")
    assert "different_starting_revision" in codes(out) and not out["paired_conclusion"]["allowed"]
    out = cmp(job("a"), native("n"), "updraft_job", "native_run")
    assert "unverifiable_starting_revision" in codes(out)
    assert "mixed_evidence_levels" in codes(out)


def test_mixed_evidence_outcome_only_and_missing_not_zero():
    out = cmp(native("a", calls=False, metrics=None), native("b"))
    assert out["attempts"][0]["evidence_level"] == "identity_only"
    assert out["attempts"][0]["usage"] is None and "usage" in out["attempts"][0]["missing_fields"]
    assert "mixed_evidence_levels" in codes(out)
    assert out["paired_conclusion"]["level"] == "outcome_only"


def test_unresolved_outcome():
    out = cmp(native("a", status="running"), native("b"))
    assert "outcome_unresolved" in codes(out) and out["paired_conclusion"]["level"] == "none"
    assert (
        cmp(native("a", status="error"), native("b"))["attempts"][0]["outcome"]["outcome_class"]
        == "failure"
    )


def test_access_both_sides():
    with pytest.raises(Exception) as e:
        cmp(native("a", user="me"), native("b", user="other"), viewer_user="me")
    assert e.value.code == "trajectory_restricted" and "right" in e.value.message
    assert "other" not in e.value.message
    with pytest.raises(Exception) as e:
        cmp(native("a", user="other"), native("b", user="me"), viewer_user="me")
    assert "left" in e.value.message
    with pytest.raises(Exception) as e:
        cmp(job("a"), job("b", tenant="x"), "updraft_job", "updraft_job", viewer_tenants=["t"])
    assert e.value.code == "trajectory_restricted" and "right" in e.value.message
    cmp(job("a"), job("b"), "updraft_job", "updraft_job", viewer_tenants=["t"])


def test_unknown_source():
    with pytest.raises(Exception) as e:
        cmp(native(), native(), "bogus")
    assert e.value.code == "trajectory_unknown_source"
