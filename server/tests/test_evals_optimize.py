import copy

import pytest

from nimbus.evals.optimize import select_compatible_history


def ev(eid, ts, arm="a", cases=None, **over):
    cases = cases or [
        {"id": "c1", "input": "x", "expected": "y"},
        {"id": "c2", "input": "p", "expected": "q"},
    ]
    e = {
        "id": eid,
        "ts": ts,
        "kind": "suite",
        "status": "completed",
        "config": {
            "suite": {"name": "s", "cases": cases, "repeats": 1, "pass_threshold": 0.5},
            "rubric": "r",
            "grader": {"provider": "p", "model_id": "m", "system_prompt": "g"},
            "arm": {"name": arm},
        },
        "result": {
            "cases": [
                {"id": "c1", "status": "passed", "score": 1, "run_ids": ["r1"]},
                {"id": "c2", "status": "failed", "score": 0, "run_ids": ["r2"]},
            ]
        },
    }
    e.update(over)
    return e


def reasons(r):
    return {x["evaluation_id"]: x["reason"] for x in r["exclusions"]}


def test_reordered_and_category_compatible():
    a = ev("e1", "2024-01-01T00:00:00Z")
    cs = copy.deepcopy(a["config"]["suite"]["cases"])[::-1]
    cs[0]["category"] = "z"
    b = ev("e2", "2024-01-02T00:00:00Z", "b", cases=cs)
    r = select_compatible_history([b, a], suite_name="s", reference_arm="a", candidate_arm="b")
    assert [e["evaluation_id"] for e in r["compatible"]] == ["e1", "e2"]
    assert r["paired"]["paired_cases"] == 2
    assert r["source"]["canonical_evaluation_id"] == "e2"


def test_changed_prompt_and_rubric_threshold():
    a = ev("e1", "2024-01-01T00:00:00Z")
    b = ev(
        "e2",
        "2024-01-02T00:00:00Z",
        cases=[
            {"id": "c1", "input": "CHANGED", "expected": "y"},
            {"id": "c2", "input": "p", "expected": "q"},
        ],
    )
    c = ev("e3", "2024-01-03T00:00:00Z")
    c["config"]["rubric"] = "other"
    d = ev("e4", "2024-01-04T00:00:00Z")
    d["config"]["suite"]["pass_threshold"] = 0.9
    f = ev("e5", "2024-01-05T00:00:00Z")
    r = select_compatible_history([a, b, c, d, f], suite_name="s")
    assert reasons(r) == {
        "e2": "incompatible_case_definition",
        "e3": "incompatible_rubric",
        "e4": "incompatible_threshold",
    }
    assert [e["evaluation_id"] for e in r["compatible"]] == ["e1", "e5"]


def test_version_ignored_and_case_ids_differ():
    a = ev("e1", "2024-01-01T00:00:00Z")
    a["config"]["schema_version"] = 1
    a["config"]["suite"]["format_version"] = 1
    b = ev("e2", "2024-01-02T00:00:00Z", cases=[{"id": "c1", "input": "x", "expected": "y"}])
    r = select_compatible_history([a, b], suite_name="s")
    assert reasons(r) == {"e1": "incompatible_case_definition"}


def test_restricted_leaks_nothing():
    a = ev("e1", "2024-01-01T00:00:00Z")
    a["config"]["user"] = "bob"
    r = select_compatible_history([a], suite_name="s", viewer_user="al")
    assert r["exclusions"][0]["evaluation_id"] is None
    assert r["exclusions"][0]["reason"] == "restricted"
    assert "e1" not in str(r)
    assert select_compatible_history([a], suite_name="s")["compatible"]


def test_basic_exclusions_and_outcomes():
    ok = ev("e1", "2024-01-05T00:00:00Z")
    ok["result"]["cases"] = [{"id": "c1", "status": "judge_error", "error": "boom"}]
    items = [
        ok,
        ev("k", "2024-01-05T00:00:00Z", kind="run"),
        ev("w", "2024-01-05T00:00:00Z", status="running"),
        ev("old", "2023-01-01T00:00:00Z"),
        ev("n", "2024-01-05T00:00:00Z", result=None),
    ]
    other = ev("o", "2024-01-05T00:00:00Z")
    other["config"]["suite"]["name"] = "zz"
    dup = ev("d", "2024-01-05T00:00:00Z", cases=[{"id": "c1"}, {"id": "c1"}])
    bad = ev("t", "2024-01-05T00:00:00Z")
    bad["config"]["suite"]["pass_threshold"] = "x"
    r = select_compatible_history(
        items + [other, dup, bad], suite_name="s", since="2024-01-01T00:00:00Z"
    )
    assert reasons(r) == {
        "k": "not_suite",
        "w": "incomplete",
        "old": "outside_window",
        "n": "incomplete",
        "o": "different_suite",
        "d": "malformed",
        "t": "malformed",
    }
    e = r["compatible"][0]
    assert e["counts"] == {"passed": 0, "failed": 0, "error": 1, "missing": 1}
    assert e["cases"][0]["outcome"] == "error" and e["cases"][0]["status"] == "judge_error"


def test_pairing_repeat_evals_not_paired_and_errors():
    items = [
        ev("e1", "2024-01-01T00:00:00Z", "a"),
        ev("e2", "2024-01-02T00:00:00Z", "a"),
        ev("e3", "2024-01-03T00:00:00Z", "b"),
        ev("e4", "2024-01-04T00:00:00Z", "c"),
    ]
    r = select_compatible_history(items, suite_name="s", reference_arm="a", candidate_arm="b")
    assert r["paired"]["paired_cases"] == 0
    assert r["paired"]["reference_evaluations"] == ["e1", "e2"]
    assert {a["arm"] for a in r["arms"]} == {"a", "b", "c"}


def test_errors_and_empty():
    items = [ev("e1", "2024-01-01T00:00:00Z", "a")]

    def code(**kw):
        with pytest.raises(Exception) as ei:
            select_compatible_history(items, suite_name="s", **kw)
        return ei.value.code

    assert code(reference_arm="a", candidate_arm="zz") == "optimize_unknown_arm"
    assert code(reference_arm="a", candidate_arm="a") == "optimize_same_arm"
    assert code(reference_arm="a") == "optimize_arm_selection_incomplete"
    assert code(since="2024-02-01", until="2024-01-01") == "optimize_window_inverted"
    r = select_compatible_history([], suite_name="s")
    assert r["source"] is None and r["compatible"] == [] and r["arms"] == []
