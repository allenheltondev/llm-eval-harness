import pytest

from nimbus.evals.optimize import select_compatible_history as sel


def ev(i, ts, arm="a", cases=None, user=None, result=None, **over):
    cases = cases or [{"id": "c1", "input": "x"}, {"id": "c2", "input": "y"}]
    cfg = {
        "suite": {
            "name": "s",
            "cases": cases,
            "repeats": 1,
            "pass_threshold": 0.7,
            "run_config": {"model_id": "m"},
        },
        "rubric": "r",
        "grader": {"model_id": "g", "provider": "p", "system_prompt": ""},
        "arm": {"name": arm},
    }
    if user:
        cfg["user"] = user
    e = {
        "id": i,
        "ts": ts,
        "kind": "suite",
        "status": "completed",
        "config": cfg,
        "result": result
        if result is not None
        else {"cases": [{"id": "c1", "status": "passed"}, {"id": "c2", "status": "failed"}]},
    }
    e.update(over)
    return e


def reasons(r):
    return {x["evaluation_id"]: x["reason"] for x in r["exclusions"]}


def test_reordered_cases_compatible_and_pairing():
    e1 = ev("1", "2024-01-01T00:00:00Z", "a")
    e2 = ev(
        "2",
        "2024-01-02T00:00:00Z",
        "b",
        cases=[{"id": "c2", "input": "y"}, {"id": "c1", "input": "x"}],
    )
    r = sel([e2, e1], suite_name="s", reference_arm="a", candidate_arm="b")
    assert [e["evaluation_id"] for e in r["compatible"]] == ["1", "2"]
    assert r["paired"]["paired_cases"] == 2


def test_changed_prompt_excluded():
    e1 = ev("1", "2024-01-01T00:00:00Z")
    e2 = ev(
        "2",
        "2024-01-02T00:00:00Z",
        cases=[{"id": "c1", "input": "CHANGED"}, {"id": "c2", "input": "y"}],
    )
    r = sel([e1, e2], suite_name="s")
    assert reasons(r) == {"1": "incompatible_case_definition"}
    assert r["source"]["canonical_evaluation_id"] == "2"


def test_rubric_threshold_malformed_and_filters():
    base = ev("1", "2024-01-03T00:00:00Z")
    bad_r = ev("2", "2024-01-02T00:00:00Z")
    bad_r["config"]["rubric"] = "other"
    bad_t = ev("3", "2024-01-02T00:00:00Z")
    bad_t["config"]["suite"]["pass_threshold"] = 0.5
    mal = ev("4", "2024-01-02T00:00:00Z", cases=[{"id": "c1"}, {"id": "c1"}])
    nan = ev("5", "2024-01-02T00:00:00Z")
    nan["config"]["suite"]["pass_threshold"] = "x"
    old = ev("6", "2023-01-01T00:00:00Z")
    inc = ev("7", "2024-01-02T00:00:00Z", status="running", result=None)
    oth = ev("8", "2024-01-02T00:00:00Z")
    oth["config"]["suite"]["name"] = "z"
    ns = ev("9", "2024-01-02T00:00:00Z", kind="bench")
    r = sel(
        [base, bad_r, bad_t, mal, nan, old, inc, oth, ns],
        suite_name="s",
        since="2024-01-01T00:00:00Z",
    )
    assert reasons(r) == {
        "2": "incompatible_rubric",
        "3": "incompatible_threshold",
        "4": "malformed",
        "5": "malformed",
        "6": "outside_window",
        "7": "incomplete",
        "8": "different_suite",
        "9": "not_suite",
    }


def test_restricted_leaks_nothing():
    r = sel([ev("1", "2024-01-01T00:00:00Z", user="bob")], suite_name="s", viewer_user="amy")
    assert r["exclusions"] == [
        {"evaluation_id": None, "reason": "restricted", "message": r["exclusions"][0]["message"]}
    ]
    assert "1" not in str(r)
    assert sel([ev("1", "2024-01-01T00:00:00Z", user="bob")], suite_name="s")["compatible"]


def test_outcomes_and_repeats_not_pooled():
    res = {
        "cases": [
            {"id": "c1", "status": "judge_error", "repeats": [{"run_id": "r1"}], "run_ids": ["r1"]}
        ]
    }
    e1 = ev("1", "2024-01-01T00:00:00Z", "a", result=res)
    e2 = ev("2", "2024-01-02T00:00:00Z", "a")
    e3 = ev("3", "2024-01-03T00:00:00Z", "b")
    r = sel([e1, e2, e3], suite_name="s", reference_arm="a", candidate_arm="b")
    c = r["compatible"][0]
    assert c["counts"] == {"passed": 0, "failed": 0, "error": 1, "missing": 1}
    assert c["cases"][0]["status"] == "judge_error" and c["cases"][0]["run_ids"] == ["r1"]
    assert r["paired"]["paired_cases"] == 0  # two reference evaluations


def test_errors_and_empty():
    assert sel([], suite_name="s")["compatible"] == []
    e = [ev("1", "2024-01-01T00:00:00Z", "a"), ev("2", "2024-01-02T00:00:00Z", "b")]
    for kw, code in [
        ({"reference_arm": "a"}, "optimize_arm_selection_incomplete"),
        ({"reference_arm": "a", "candidate_arm": "a"}, "optimize_same_arm"),
        ({"reference_arm": "a", "candidate_arm": "zz"}, "optimize_unknown_arm"),
        ({"since": "2024-02-01", "until": "2024-01-01"}, "optimize_window_inverted"),
    ]:
        with pytest.raises(Exception) as ei:
            sel(e, suite_name="s", **kw)
        assert ei.value.code == code
