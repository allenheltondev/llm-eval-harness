import json

import pytest

from nimbus.trajectory import compare_attempts


def native(i="r1", user="u", case="c1", status="completed", calls=True, **kw):
    rec = {"id": i, "status": status, "config": {"user": user, "case_id": case},
           "model_id": "m", "system_prompt": "s", "user_prompt": "p",
           "tool_transcript": [{"tool_use_id": "t1", "name": "x",
                                "input": {"api_key": "SECRET1", "q": "password=SECRET2"},
                                "output": "ok", "duration_ms": 3, "error": None}] if calls else [],
           "metrics": {"tokens": 5}, "error": None}
    rec.update(kw)
    return rec


def job(i="j1", tenant="t", sha="abc", trial=1, kind="implement", **kw):
    rec = {"id": i, "tenant_id": tenant, "repository": "o/r", "issue": 5, "kind": kind,
           "status": "done", "outcome": "success", "verification_passed": True,
           "tags": {"benchmark_id": "b", "task_id": "c1", "arm": "a", "trial": trial},
           "ran": {"base_sha": sha, "issue_fingerprint": "f"},
           "steps": [{"kind": "review", "run_id": "s0", "junk": "x"},
                     {"kind": "implement", "agent": "ag", "run_id": "s1"}],
           "telemetry": None}
    rec.update(kw)
    return rec


def cmp(l, r, ls="native_run", rs="native_run", **kw):
    return compare_attempts(l, r, left_source=ls, right_source=rs, **kw)


def codes(out):
    return {f["code"] for f in out["flags"]}


def test_native_detailed_pair_and_redaction():
    out = cmp(native(), native("r2"))
    assert out["paired_conclusion"]["level"] == "detailed"
    text = json.dumps(out)
    assert "SECRET1" not in text and "SECRET2" not in text
    assert json.loads(text) == out
    assert out["attempts"][0]["steps"][0]["source_id"] == "t1"


def test_same_attempt_refused():
    out = cmp(native(), native())
    assert "same_attempt" in codes(out)
    assert out["paired_conclusion"]["level"] == "none"
    assert out["paired_conclusion"]["allowed"] is False
    assert out["paired_conclusion"]["reasons"]


def test_updraft_credit_and_trials():
    out = cmp(job(trial=1), job("j2", trial=2), "updraft_job", "updraft_job")
    a = out["attempts"][0]
    assert a["credited_step"]["source_id"] == "s1" and a["credited_step"]["index"] == 1
    assert [s["credited"] for s in a["steps"]] == [False, True]
    assert "junk" not in a["steps"][0]
    assert a["identity"]["trial"] == 1 and out["attempts"][1]["identity"]["trial"] == 2
    assert out["paired_conclusion"]["level"] == "outcome_only"
    assert a["usage"] is None and "usage" in a["missing_fields"]


def test_review_job_credits_review_step():
    a = cmp(job(kind="review"), job("j2", kind="review"), "updraft_job", "updraft_job")
    assert a["attempts"][0]["credited_step"]["kind"] == "review"


def test_mixed_evidence_and_revision():
    out = cmp(native(), job(), "native_run", "updraft_job")
    assert {"mixed_evidence_levels", "unverifiable_starting_revision"} <= codes(out)
    assert out["paired_conclusion"]["level"] == "none"
    out = cmp(job(sha="a"), job("j2", sha="b"), "updraft_job", "updraft_job")
    assert "different_starting_revision" in codes(out)


def test_different_and_unverifiable_task():
    assert "different_task" in codes(cmp(native(), native("r2", case="c2")))
    out = cmp(native(case=None), native("r2", case=None, user_prompt="q"))
    assert "different_task" in codes(out)
    out = cmp(native(case=None), job(), "native_run", "updraft_job")
    assert "unverifiable_task" in codes(out)


def test_unresolved_outcome():
    out = cmp(native(), native("r2", status="running"))
    assert "outcome_unresolved" in codes(out)
    assert out["paired_conclusion"]["level"] == "none"


def test_access_checks_both_sides():
    with pytest.raises(Exception) as e:
        cmp(native(), native("r2", user="other"), viewer_user="u")
    assert e.value.code == "trajectory_restricted"
    assert "right" in str(e.value) and "r2" not in str(e.value)
    with pytest.raises(Exception) as e:
        cmp(job(tenant="x"), job("j2"), "updraft_job", "updraft_job", viewer_tenants=["t"])
    assert e.value.code == "trajectory_restricted" and "left" in str(e.value)


def test_unknown_source():
    with pytest.raises(Exception) as e:
        cmp(native(), native("r2"), rs="bogus")
    assert e.value.code == "trajectory_unknown_source"
