"""Selecting compatible evaluation history for suite optimization."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from nimbus.evals.optimize import select_compatible_history

CASES = [
    {
        "id": "a",
        "input": "one",
        "expected": "1",
        "criteria": "c",
        "assert": [],
        "critical": False,
        "category": "x",
    },
    {
        "id": "b",
        "input": "two",
        "expected": "2",
        "criteria": "c",
        "assert": [],
        "critical": True,
        "category": "y",
    },
]


def result_case(case_id: str, status: str = "passed", **extra: Any) -> dict[str, Any]:
    return {
        "id": case_id,
        "status": status,
        "score": 1.0,
        "scores": [1.0],
        "repeats": [{"run_id": f"run-{case_id}", "ran": True, "score": 1.0}],
        "run_ids": [f"run-{case_id}"],
        **extra,
    }


def evaluation(eid: str, day: int, arm: str = "ref", **over: Any) -> dict[str, Any]:
    record = {
        "id": eid,
        "ts": f"2025-01-{day:02d}T00:00:00Z",
        "kind": "suite",
        "status": "completed",
        "config": {
            "suite": {
                "name": "s",
                "cases": copy.deepcopy(CASES),
                "repeats": 1,
                "pass_threshold": 0.7,
                "run_config": {"model_id": "m", "provider": "p", "system_prompt": "x"},
            },
            "rubric": "be right",
            "grader": {"model_id": "g", "provider": "p", "system_prompt": "judge"},
            "arm": {"name": arm, "baseline": False},
            "user": "ann",
        },
        "result": {"cases": [result_case("a"), result_case("b", "failed")]},
    }
    record.update(over)
    return record


def reasons(out: dict[str, Any]) -> dict[Any, str]:
    return {e["evaluation_id"]: e["reason"] for e in out["exclusions"]}


def select(evals: list[dict[str, Any]], **kw: Any) -> dict[str, Any]:
    return select_compatible_history(evals, suite_name="s", **kw)


def test_empty_history_is_an_empty_preview() -> None:
    out = select([])
    assert out["source"] is None
    assert out["compatible"] == [] and out["arms"] == [] and out["exclusions"] == []
    json.dumps(out)


def test_reordered_cases_and_ignored_fields_are_compatible() -> None:
    other = evaluation("e2", 2, "cand")
    other["config"]["suite"]["cases"].reverse()
    other["config"]["suite"]["cases"][0]["category"] = "changed"
    other["config"]["suite"]["repeats"] = 5
    other["config"]["suite"]["run_config"]["model_id"] = "other"
    other["config"]["schema_version"] = 9
    out = select([other, evaluation("e1", 1)])
    assert [e["evaluation_id"] for e in out["compatible"]] == ["e1", "e2"]
    assert out["source"]["canonical_evaluation_id"] == "e2"
    assert out["source"]["case_ids"] == ["a", "b"]
    assert out["compatible"][1]["repeats"] == 5
    assert out["compatible"][0]["counts"] == {"passed": 1, "failed": 1, "error": 0, "missing": 0}
    assert [a["arm"] for a in out["arms"]] == ["ref", "cand"]


def test_changed_prompt_and_unknown_field_are_incompatible() -> None:
    changed = evaluation("e1", 1)
    changed["config"]["suite"]["cases"][0]["input"] = "different"
    extra = evaluation("e2", 2)
    extra["config"]["suite"]["cases"][1]["new_field"] = True
    latest = evaluation("e3", 3)
    out = select([changed, extra, latest])
    assert reasons(out) == {
        "e1": "incompatible_case_definition",
        "e2": "incompatible_case_definition",
    }
    assert out["exclusions"][0]["detail"] == {"changed_case_ids": ["a"]}


def test_case_id_set_mismatch() -> None:
    old = evaluation("e1", 1)
    old["config"]["suite"]["cases"].pop()
    out = select([old, evaluation("e2", 2)])
    assert reasons(out) == {"e1": "incompatible_case_definition"}
    assert out["exclusions"][0]["detail"]["missing_case_ids"] == ["b"]


def test_rubric_grader_panel_and_threshold() -> None:
    rubric = evaluation("e1", 1)
    rubric["config"]["rubric"] = "other"
    grader = evaluation("e2", 2)
    grader["config"]["grader"]["system_prompt"] = "other"
    panel = evaluation("e3", 3)
    panel["config"]["panel"] = [{"model_id": "z"}]
    threshold = evaluation("e4", 4)
    threshold["config"]["suite"]["pass_threshold"] = 0.5
    out = select([rubric, grader, panel, threshold, evaluation("e5", 5)])
    assert reasons(out) == {
        "e1": "incompatible_rubric",
        "e2": "incompatible_rubric",
        "e3": "incompatible_rubric",
        "e4": "incompatible_threshold",
    }


def test_versions_are_ignored() -> None:
    old = evaluation("e1", 1)
    old["config"]["suite"]["format_version"] = 1
    new = evaluation("e2", 2)
    new["config"]["suite"]["format_version"] = 2
    assert len(select([old, new])["compatible"]) == 2


def test_restricted_history_leaks_nothing() -> None:
    mine = evaluation("e1", 1)
    theirs = evaluation("secret", 2, "cand")
    theirs["config"]["user"] = "bob"
    anonymous = evaluation("e3", 3)
    del anonymous["config"]["user"]
    out = select([mine, theirs, anonymous], viewer_user="ann")
    assert out["exclusions"] == [
        {"evaluation_id": None, "reason": "restricted", "message": out["exclusions"][0]["message"]}
    ]
    assert "secret" not in json.dumps(out)
    assert len(out["compatible"]) == 2
    # No viewer: nothing is restricted.
    assert len(select([mine, theirs])["compatible"]) == 2


def test_filter_exclusions() -> None:
    evals = [
        evaluation("kind", 1, kind="determinism"),
        evaluation("other", 1),
        evaluation("early", 1),
        evaluation("late", 20),
        evaluation("running", 5, status="running"),
        evaluation("noresult", 5, result=None),
        evaluation("dupe", 5),
        evaluation("nan", 5),
        evaluation("nocases", 5),
        evaluation("ok", 6),
    ]
    evals[1]["config"]["suite"]["name"] = "other"
    evals[6]["config"]["suite"]["cases"][1]["id"] = "a"
    evals[7]["config"]["suite"]["pass_threshold"] = "high"
    evals[8]["config"]["suite"]["cases"] = []
    out = select(evals, since="2025-01-02T00:00:00Z", until=datetime(2025, 1, 10, tzinfo=UTC))
    assert reasons(out) == {
        "kind": "not_suite",
        "other": "different_suite",
        "early": "outside_window",
        "late": "outside_window",
        "running": "incomplete",
        "noresult": "incomplete",
        "dupe": "malformed",
        "nan": "malformed",
        "nocases": "malformed",
    }
    assert [e["evaluation_id"] for e in out["compatible"]] == ["ok"]


def test_missing_errors_and_failures_are_distinct() -> None:
    e = evaluation("e1", 1)
    e["config"]["suite"]["cases"].append({**CASES[0], "id": "c"})
    e["config"]["suite"]["cases"].append({**CASES[0], "id": "d"})
    e["result"]["cases"] = [
        result_case("a", "judge_error", error="boom"),
        result_case("b", "error"),
        result_case("c", "failed"),
    ]
    out = select([e])
    cases = {c["id"]: c for c in out["compatible"][0]["cases"]}
    assert cases["a"]["outcome"] == "error" and cases["a"]["status"] == "judge_error"
    assert cases["a"]["error"] == "boom"
    assert cases["b"]["outcome"] == "error" and "error" not in cases["b"]
    assert cases["c"]["outcome"] == "failed"
    assert cases["d"]["outcome"] == "missing"
    assert out["compatible"][0]["counts"] == {"passed": 0, "failed": 1, "error": 2, "missing": 1}


def test_paired_outcomes_keep_repeats_inside_their_evaluation() -> None:
    ref = evaluation("r1", 1, "ref")
    cand1 = evaluation("c1", 2, "cand")
    cand2 = evaluation("c2", 3, "cand")
    third = evaluation("t1", 4, "third")
    ref["result"]["cases"][0]["repeats"] = [{"run_id": "x"}, {"run_id": "y"}]
    cand1["result"]["cases"] = [result_case("a", "failed")]
    cand2["result"]["cases"] = [result_case("b")]
    out = select([ref, cand1, cand2, third], reference_arm="ref", candidate_arm="cand")
    paired = out["paired"]
    assert paired["reference_evaluations"] == ["r1"]
    assert paired["candidate_evaluations"] == ["c1", "c2"]
    by_id = {c["id"]: c for c in paired["cases"]}
    # Two candidate evaluations: ambiguous, so never paired.
    assert not by_id["a"]["paired"] and not by_id["b"]["paired"]
    assert paired["paired_cases"] == 0
    assert len(by_id["a"]["candidate"]) == 2
    assert by_id["a"]["reference"][0]["repeats"] == [{"run_id": "x"}, {"run_id": "y"}]
    assert by_id["a"]["reference"][0]["evaluation_id"] == "r1"
    assert {a["arm"] for a in out["arms"]} == {"ref", "cand", "third"}

    out = select([ref, cand1, third], reference_arm="ref", candidate_arm="cand")
    by_id = {c["id"]: c for c in out["paired"]["cases"]}
    assert by_id["a"]["paired"]
    assert not by_id["b"]["paired"]  # missing on the candidate side
    assert out["paired"]["paired_cases"] == 1


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"reference_arm": "ref"}, "optimize_arm_selection_incomplete"),
        ({"candidate_arm": "ref"}, "optimize_arm_selection_incomplete"),
        ({"reference_arm": "ref", "candidate_arm": "ref"}, "optimize_same_arm"),
        ({"reference_arm": "ref", "candidate_arm": "nope"}, "optimize_unknown_arm"),
        ({"since": "2025-02-01", "until": "2025-01-01"}, "optimize_window_inverted"),
    ],
)
def test_selection_errors(kwargs: dict[str, Any], code: str) -> None:
    with pytest.raises(Exception) as caught:
        select([evaluation("e1", 1)], **kwargs)
    assert caught.value.code == code  # type: ignore[attr-defined]


def test_unknown_arm_when_history_is_empty() -> None:
    with pytest.raises(Exception) as caught:
        select([], reference_arm="a", candidate_arm="b")
    assert caught.value.code == "optimize_unknown_arm"  # type: ignore[attr-defined]
