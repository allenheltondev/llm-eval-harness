import json

import pytest

from nimbus.trajectory import compare_attempts


def native(id="r1", case="c1", user="u", status="completed", calls=None, prompt="p"):
    return {
        "id": id,
        "status": status,
        "config": {"user": user, "case_id": case},
        "model_id": "m",
        "user_prompt": prompt,
        "tool_transcript": calls or [],
        "metrics": None,
        "error": None,
    }


def job(id="j1", sha="abc", steps=None, tenant="t1", outcome="success", **kw):
    d = {
        "id": id,
        "tenant_id": tenant,
        "repository": "o/r",
        "issue": 1,
        "kind": "implement",
        "status": "completed",
        "outcome": outcome,
        "verification_passed": True,
        "tags": {"task_id": "c1", "arm": "a", "trial": 2},
        "ran": {"base_sha": sha, "issue_fingerprint": "f"},
        "steps": steps
        if steps is not None
        else [
            {"kind": "review", "run_id": "s0", "bogus": 1},
            {"kind": "implement", "run_id": "s1", "agent": "x"},
        ],
        "telemetry": None,
    }
    d.update(kw)
    return d


CALL = {
    "tool_use_id": "t1",
    "name": "n",
    "input": {"api_key": "SECRETVAL", "q": "password=hunter2"},
    "output": "ok",
    "duration_ms": 3,
    "error": None,
}


def test_native_pair_detailed_and_roundtrip():
    out = compare_attempts(
        native(calls=[CALL]),
        native(id="r2", calls=[CALL]),
        left_source="native_run",
        right_source="native_run",
        viewer_user="u",
    )
    assert out["paired_conclusion"]["level"] == "detailed"
    assert json.loads(json.dumps(out)) == out
    assert "SECRETVAL" not in json.dumps(out) and "hunter2" not in json.dumps(out)


def test_updraft_credit_mixed_and_missing_cost():
    out = compare_attempts(
        job(), native(calls=[CALL]), left_source="updraft_job", right_source="native_run"
    )
    left = out["attempts"][0]
    assert left["credited_step"]["source_id"] == "s1" and left["steps"][1]["credited"]
    assert (
        "bogus" not in left["steps"][0]
        and left["usage"] is None
        and "usage" in left["missing_fields"]
    )
    codes = {f["code"] for f in out["flags"]}
    assert {"mixed_evidence_levels", "unverifiable_starting_revision"} <= codes
    assert out["paired_conclusion"] == {
        "level": "none",
        "allowed": False,
        "reasons": out["paired_conclusion"]["reasons"],
    }
    assert out["paired_conclusion"]["reasons"]


def test_repeated_trials_outcome_only():
    out = compare_attempts(
        job(),
        job(id="j2", tags={"task_id": "c1", "arm": "a", "trial": 3}),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    assert out["paired_conclusion"]["level"] == "outcome_only"
    assert out["attempts"][1]["identity"]["trial"] == 3


def test_mismatches():
    out = compare_attempts(
        job(),
        job(id="j2", sha="zzz", tags={"task_id": "c2"}),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    codes = {f["code"] for f in out["flags"]}
    assert {"different_task", "different_starting_revision"} <= codes
    assert not out["paired_conclusion"]["allowed"]
    same = compare_attempts(job(), job(), left_source="updraft_job", right_source="updraft_job")
    assert "same_attempt" in {f["code"] for f in same["flags"]}


def test_access_both_sides_and_unknown_source():
    with pytest.raises(Exception) as e:
        compare_attempts(
            native(),
            native(user="other"),
            left_source="native_run",
            right_source="native_run",
            viewer_user="u",
        )
    assert e.value.code == "trajectory_restricted" and "right" in str(e.value)
    with pytest.raises(Exception) as e:
        compare_attempts(
            job(tenant="x"),
            job(),
            left_source="updraft_job",
            right_source="updraft_job",
            viewer_tenants=["t1"],
        )
    assert "left attempt is not available" in str(e.value)
    with pytest.raises(Exception) as e:
        compare_attempts({}, {}, left_source="x", right_source="native_run")
    assert e.value.code == "trajectory_unknown_source"
