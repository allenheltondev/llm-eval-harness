"""Trajectory comparison: normalization, access, flags and the paired conclusion."""

from __future__ import annotations

import json

import pytest

from nimbus.agentjobs.trajectory import compare_attempts

N, U = "native_run", "updraft_job"


def native(rid="r1", user="u1", case="c1", status="completed", calls=None, **kw):
    return {
        "id": rid,
        "status": status,
        "config": {"user": user, "case_id": case},
        "model_id": "m1",
        "system_prompt": "sys",
        "user_prompt": "do it",
        "tool_transcript": [] if calls is None else calls,
        "metrics": {"cost": 0.1},
        "error": None,
        **kw,
    }


def job(jid="j1", tenant="t1", sha="abc", trial=1, **kw):
    base = {
        "id": jid,
        "tenant_id": tenant,
        "repository": "o/r",
        "issue": 5,
        "kind": "issue",
        "status": "done",
        "outcome": "succeeded",
        "verification_passed": True,
        "tags": {"benchmark_id": "b", "task_id": "t", "team": "A", "trial": trial},
        "ran": {"base_sha": sha, "issue_fingerprint": "fp"},
        "steps": [
            {"kind": "plan", "agent": "p", "model": "m", "run_id": "s0", "mystery": "x"},
            {"kind": "implement", "agent": "i", "model": "m2", "run_id": "s1"},
            {"kind": "revision", "run_id": "s2"},
        ],
        "telemetry": {"tokens": 3},
    }
    base.update(kw)
    return base


def codes(res):
    return {f["code"] for f in res["flags"]}


def cmp(a, b, sa=U, sb=U, **kw):
    return compare_attempts(a, b, left_source=sa, right_source=sb, **kw)


def test_updraft_normalization_and_credit():
    res = cmp(job(), job("j2", trial=2))
    left = res["attempts"][0]
    assert left["evidence_level"] == "step_summary"
    assert left["credited_step"]["source_id"] == "s1"
    assert [s["credited"] for s in left["steps"]] == [False, True, False]
    assert [s["source_id"] for s in left["steps"]] == ["s0", "s1", "s2"]
    assert "mystery" not in json.dumps(res)
    assert left["steps"][2]["model"] is None and "model" in left["steps"][2]["missing_fields"]
    assert res["paired_conclusion"]["level"] == "outcome_only"
    assert json.loads(json.dumps(res)) == res


def test_review_job_credits_review_step():
    j = job(
        kind="review",
        steps=[{"kind": "implement", "run_id": "a"}, {"kind": "review", "run_id": "b"}],
    )
    assert cmp(j, job("j2"))["attempts"][0]["credited_step"]["source_id"] == "b"


def test_native_detailed_and_redaction():
    calls = [
        {
            "tool_use_id": "t1",
            "name": "x",
            "input": {"api_key": "SECRET1", "q": "password=SECRET2"},
            "output": {"Authorization": "SECRET3"},
            "duration_ms": 5,
            "error": None,
        },
        {
            "tool_use_id": "t0",
            "name": "y",
            "input": {},
            "output": "ok",
            "duration_ms": None,
            "error": None,
        },
    ]
    res = cmp(native("a", calls=calls), native("b"), N, N)
    text = json.dumps(res)
    for s in ("SECRET1", "SECRET2", "SECRET3"):
        assert s not in text
    assert "redact" in text
    steps = res["attempts"][0]["steps"]
    assert [s["source_id"] for s in steps] == ["t1", "t0"]
    assert "duration_ms" in steps[1]["missing_fields"]
    assert res["paired_conclusion"]["level"] == "detailed"
    assert res["attempts"][0]["starting_revision"] is None


def test_enriched_native_fields_ignored():
    res = cmp(native("a", task_id="zz", arm="q", trial=3), native("b"), N, N)
    ident = res["attempts"][0]["identity"]
    assert ident["task_id"] == "c1" and ident["arm"] == "m1" and ident["trial"] is None


def test_same_attempt_refused():
    res = cmp(job(), job())
    assert "same_attempt" in codes(res)
    assert res["paired_conclusion"]["level"] == "none" and not res["paired_conclusion"]["allowed"]
    assert res["paired_conclusion"]["reasons"]


def test_different_and_unverifiable_task():
    res = cmp(native("a", case="c1"), native("b", case="c2"), N, N)
    assert "different_task" in codes(res) and not res["paired_conclusion"]["allowed"]
    res = cmp(native("a", case=None), native("b", case=None, user="u1"), N, N)
    assert "unverifiable_task" in codes(res) or "different_task" not in codes(res)
    a = job("a", tags={}, ran={"base_sha": "x"}, repository=None, issue=None)
    res = cmp(a, job("b"))
    assert "unverifiable_task" in codes(res)


def test_revisions():
    assert "different_starting_revision" in codes(cmp(job(), job("j2", sha="zzz")))
    assert "unverifiable_starting_revision" in codes(
        cmp(job(), job("j2", ran={"issue_fingerprint": "fp"}))
    )
    mixed = cmp(native("a", case="t"), job(), N, U)
    assert "mixed_evidence_levels" in codes(mixed)
    assert "unverifiable_starting_revision" in codes(mixed)
    assert not mixed["paired_conclusion"]["allowed"]
    assert "unverifiable_starting_revision" not in codes(cmp(native("a"), native("b"), N, N))


def test_unresolved_outcome():
    res = cmp(job(), job("j2", outcome="canceled", verification_passed=None))
    assert "outcome_unresolved" in codes(res)
    assert res["paired_conclusion"]["level"] == "none"
    res = cmp(native("a", status="running"), native("b"), N, N)
    assert res["paired_conclusion"]["level"] == "none"


def test_access_checks_both_sides():
    with pytest.raises(Exception) as e:
        cmp(native("a"), native("b", user="other"), N, N, viewer_user="u1")
    assert e.value.code == "trajectory_restricted"
    assert "right attempt is not available" in e.value.message
    with pytest.raises(Exception) as e:
        cmp(job(tenant="no"), job("j2"), viewer_tenants={"t1"})
    assert "left attempt" in e.value.message and "no" not in e.value.message.split("left")[0]
    ok = cmp(job(), job("j2"), viewer_tenants=["t1"])
    assert ok["attempts"]


def test_unknown_source():
    with pytest.raises(Exception) as e:
        cmp(job(), job(), "bogus", U)
    assert e.value.code == "trajectory_unknown_source"
