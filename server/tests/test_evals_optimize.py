import copy

import pytest

from nimbus.evals.optimize import select_compatible_history


def ev(id, ts, arm="a", cases=None, **over):
    cases = cases or [
        {"id": "c1", "input": "x", "expected": "y", "criteria": None, "assert": None,
         "critical": False, "category": "k"},
        {"id": "c2", "input": "p", "expected": "q", "criteria": None, "assert": None,
         "critical": False, "category": "k"},
    ]
    e = {
        "id": id, "ts": ts, "kind": "suite", "status": "completed",
        "config": {
            "suite": {"name": "s", "cases": cases, "repeats": 1, "pass_threshold": 0.7,
                      "run_config": {"model_id": "m", "provider": "p", "system_prompt": ""}},
            "rubric": "r",
            "grader": {"model_id": "g", "provider": "p", "system_prompt": ""},
            "arm": {"name": arm, "baseline": False},
            "user": "u1",
        },
        "result": {"cases": [
            {"id": "c1", "status": "passed", "score": 1, "scores": [1],
             "repeats": [{"run_id": "r"}], "run_ids": ["r"], "error": None},
            {"id": "c2", "status": "failed", "score": 0, "scores": [0], "repeats": [],
             "run_ids": [], "error": None},
        ]},
    }
    e.update(over)
    return e


def run(evs, **kw):
    return select_compatible_history(evs, suite_name="s", **kw)


def reasons(r):
    return {x["evaluation_id"]: x["reason"] for x in r["exclusions"]}


def test_reordered_cases_and_category_compatible():
    a = ev("e1", "2025-01-01T00:00:00Z")
    b = ev("e2", "2025-01-02T00:00:00Z", arm="b")
    b["config"]["suite"]["cases"].reverse()
    b["config"]["suite"]["cases"][0]["category"] = "other"
    r = run([b, a])
    assert [e["evaluation_id"] for e in r["compatible"]] == ["e1", "e2"]
    assert r["exclusions"] == []
    assert r["source"]["canonical_evaluation_id"] == "e2"


def test_changed_prompt_and_other_incompatibilities():
    a = ev("e1", "2025-01-01T00:00:00Z")
    b = ev("e2", "2025-01-02T00:00:00Z")
    b["config"]["suite"]["cases"][0]["input"] = "changed"
    c = ev("e3", "2025-01-06T00:00:00Z")
    c["config"]["suite"]["cases"][0]["extra"] = 1
    c["config"]["suite"]["cases"][1]["extra"] = 1
    d = copy.deepcopy(c)
    d["id"], d["ts"] = "e0", "2025-01-01T12:00:00Z"
    d["config"]["rubric"] = "other"
    f = copy.deepcopy(c)
    f["id"], f["ts"] = "e4", "2025-01-01T13:00:00Z"
    f["config"]["suite"]["pass_threshold"] = 0.5
    g = ev("e5", "2025-01-01T14:00:00Z", cases=[{"id": "c1", "input": "x"}])
    r = run([a, b, c, d, f, g])
    assert [e["evaluation_id"] for e in r["compatible"]] == ["e3"]
    assert reasons(r) == {
        "e1": "incompatible_case_definition", "e2": "incompatible_case_definition",
        "e0": "incompatible_rubric", "e4": "incompatible_threshold",
        "e5": "incompatible_case_definition",
    }


def test_exclusion_reasons():
    ok = ev("ok", "2025-01-05T00:00:00Z")
    other = ev("o", "2025-01-05T00:00:00Z")
    other["config"]["suite"]["name"] = "z"
    notsuite = ev("n", "2025-01-05T00:00:00Z", kind="bench")
    inc = ev("i", "2025-01-05T00:00:00Z", status="running", result=None)
    out = ev("w", "2024-01-05T00:00:00Z")
    dup = ev("d", "2025-01-05T00:00:00Z", cases=[{"id": "c1"}, {"id": "c1"}])
    thr = ev("t", "2025-01-05T00:00:00Z")
    thr["config"]["suite"]["pass_threshold"] = "x"
    r = run([ok, other, notsuite, inc, out, dup, thr], since="2025-01-01T00:00:00Z")
    assert reasons(r) == {"o": "different_suite", "n": "not_suite", "i": "incomplete",
                          "w": "outside_window", "d": "malformed", "t": "malformed"}


def test_restricted_leaks_nothing():
    mine = ev("m", "2025-01-01T00:00:00Z")
    theirs = ev("secret", "2025-01-02T00:00:00Z")
    theirs["config"]["user"] = "u2"
    r = run([mine, theirs], viewer_user="u1")
    assert r["exclusions"] == [{"evaluation_id": None, "reason": "restricted",
                                "message": r["exclusions"][0]["message"]}]
    assert "secret" not in str(r)
    assert len(run([mine, theirs])["compatible"]) == 2


def test_outcomes_and_repeats_not_pooled():
    a = ev("e1", "2025-01-01T00:00:00Z")
    a["result"]["cases"][0]["status"] = "judge_error"
    a["result"]["cases"].pop(1)
    r = run([a])
    c = r["compatible"][0]
    assert [x["outcome"] for x in c["cases"]] == ["error", "missing"]
    assert c["cases"][0]["status"] == "judge_error"
    assert c["counts"] == {"passed": 0, "failed": 0, "error": 1, "missing": 1}


def test_pairing():
    r = run([ev("r1", "2025-01-01T00:00:00Z", arm="ref"),
             ev("k1", "2025-01-02T00:00:00Z", arm="cand"),
             ev("k2", "2025-01-03T00:00:00Z", arm="cand"),
             ev("x", "2025-01-03T00:00:00Z", arm="other")],
            reference_arm="ref", candidate_arm="cand")
    assert [a["arm"] for a in r["arms"]] == ["cand", "other", "ref"]
    p = r["paired"]
    assert p["paired_cases"] == 0 and p["candidate_evaluations"] == ["k1", "k2"]
    r = run([ev("r1", "2025-01-01T00:00:00Z", arm="ref"),
             ev("k1", "2025-01-02T00:00:00Z", arm="cand")],
            reference_arm="ref", candidate_arm="cand")
    assert r["paired"]["paired_cases"] == 2
    assert r["paired"]["cases"][0]["reference"][0]["evaluation_id"] == "r1"


@pytest.mark.parametrize("kw,code", [
    ({"reference_arm": "a", "candidate_arm": "a"}, "optimize_same_arm"),
    ({"reference_arm": "a"}, "optimize_arm_selection_incomplete"),
    ({"reference_arm": "a", "candidate_arm": "zz"}, "optimize_unknown_arm"),
    ({"since": "2025-02-01", "until": "2025-01-01"}, "optimize_window_inverted"),
])
def test_errors(kw, code):
    with pytest.raises(Exception) as ei:
        run([ev("e1", "2025-01-01T00:00:00Z")], **kw)
    assert ei.value.code == code


def test_empty_history():
    r = run([])
    assert r["source"] is None and r["compatible"] == [] and r["arms"] == []
