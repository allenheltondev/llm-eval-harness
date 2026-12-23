"""Reference tests for #119 (separate from hidden tests)."""

from __future__ import annotations

import json
from typing import Any

from nimbus.evals.optimize_curve import (
    EXPLORATORY_LABEL,
    accept_curve_response,
    adjust_shortlist,
    build_savings_curve,
)

CASES = [
    {"id": "a", "tags": ["t1"], "cost_usd": 1.0, "runtime_s": 10.0},
    {"id": "b", "tags": ["t2"], "cost_usd": 2.0, "runtime_s": 20.0},
    {"id": "c", "tags": ["t1"], "cost_usd": 3.0, "runtime_s": 30.0},
]

SPLIT = "2026-01-15T00:00:00Z"


def comp(
    cid: str, ts: str, candidate: dict[str, str], **extra: Any
) -> dict[str, Any]:
    reference = {c["id"]: "passed" for c in CASES}
    return {"id": cid, "ts": ts, "reference": reference, "candidate": candidate, **extra}


COMPARISONS = [
    # training (ts < split): a catches t1, b catches t2, c catches nothing
    comp("t1", "2026-01-01T00:00:00Z", {"a": "failed", "b": "passed", "c": "passed"}),
    comp("t2", "2026-01-02T00:00:00Z", {"a": "passed", "b": "failed", "c": "passed"}),
    # held-out (ts >= split): h1 is caught by a and b, h2 only by c
    comp("h1", "2026-02-01T00:00:00Z", {"a": "failed", "b": "failed", "c": "passed"}),
    comp("h2", "2026-02-02T00:00:00Z", {"a": "passed", "b": "passed", "c": "failed"}),
]


def curve(**overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "cases": CASES,
        "split_at": SPLIT,
        "budgets": [{"label": "one", "max_cases": 1}, {"label": "three", "max_cases": 3}],
    }
    args.update(overrides)
    return build_savings_curve(COMPARISONS, **args)


def by_label(response: dict[str, Any], label: str) -> dict[str, Any]:
    return next(p for p in response["points"] if p["label"] == label)


def test_functions_exist():
    assert callable(build_savings_curve)
    assert callable(adjust_shortlist)
    assert callable(accept_curve_response)


def test_full_suite_point_is_always_present_and_first():
    response = curve()
    labels = [p["label"] for p in response["points"]]
    assert labels[0] == "full_suite"
    assert len(labels) == 3  # full suite + one point per budget
    full = response["points"][0]
    assert full["feasible"] is True
    assert full["reasons"] == []
    assert full["selected_ids"] == ["a", "b", "c"]
    assert full["case_count"] == 3
    assert full["cost_usd"] == 6.0
    assert full["runtime_s"] == 60.0
    assert full["detection"] == {"detected": 2, "total": 2, "rate": 1.0}
    assert full["missed_regression_ids"] == []
    assert full["missed_case_ids"] == []


def test_full_suite_point_present_when_no_budgets():
    response = curve(budgets=[])
    assert [p["label"] for p in response["points"]] == ["full_suite"]


def test_same_split_across_points_and_selection_uses_training_alone():
    response = curve()
    assert response["split_at"] == SPLIT
    assert response["training"]["comparison_ids"] == ["t1", "t2"]
    assert response["heldout"]["comparison_ids"] == ["h1", "h2"]
    # every point measures detection against the same held-out regressions
    for point in response["points"]:
        assert point["detection"]["total"] == 2
    # max_cases=3 leaves room for c, but c catches nothing in training, so
    # the greedy (training-only) never picks it even though it catches h2.
    three = by_label(response, "three")
    assert three["selected_ids"] == ["a", "b"]
    assert three["case_count"] == 2
    assert three["detection"] == {"detected": 1, "total": 2, "rate": 0.5}
    assert three["missed_regression_ids"] == ["h2"]
    assert three["missed_case_ids"] == ["c"]


def test_budget_point_selection_and_misses():
    one = by_label(curve(), "one")
    assert one["feasible"] is True
    assert one["selected_ids"] == ["a"]  # ties on detections break by lower cost
    assert one["cost_usd"] == 1.0
    assert one["runtime_s"] == 10.0
    assert one["detection"] == {"detected": 1, "total": 2, "rate": 0.5}
    assert one["missed_regression_ids"] == ["h2"]
    assert one["missed_case_ids"] == ["c"]


def test_infeasible_point_is_kept_with_reasons():
    response = curve(
        budgets=[{"label": "impossible", "max_cases": 1}], pinned_ids=["a", "b"]
    )
    point = by_label(response, "impossible")
    assert point["feasible"] is False
    assert point["reasons"]
    assert point["selected_ids"] == []
    assert point["case_count"] == 0
    assert point["detection"]["detected"] == 0
    assert point["missed_regression_ids"] == ["h1", "h2"]
    # never dropped from points or table
    assert [p["label"] for p in response["points"]] == ["full_suite", "impossible"]
    assert [r["label"] for r in response["table"]["rows"]] == ["full_suite", "impossible"]
    # the reference point is unaffected
    assert response["points"][0]["feasible"] is True


def test_uncoverable_required_tag_makes_budget_points_infeasible():
    response = curve(budgets=[{"label": "x", "max_cases": 2}], required_tags=["nope"])
    point = by_label(response, "x")
    assert point["feasible"] is False
    assert any(r.get("code") == "uncoverable_tag" for r in point["reasons"])


def test_table_agrees_with_points_exactly():
    response = curve(pinned_ids=["a"])
    table = response["table"]
    assert len(table["rows"]) == len(response["points"])
    for row, point in zip(table["rows"], response["points"], strict=True):
        for key in table["columns"]:
            assert row[key] == point[key]
        # selected cases agree between chart, table and point
        assert row["selected_ids"] == point["selected_ids"]
        assert row["detection"] == point["detection"]


def test_validation_label_marks_exploratory_tuning():
    plain = curve()
    assert plain["is_independent_validation"] is False
    assert plain["validation_label"] != EXPLORATORY_LABEL
    assert "exploratory" not in plain["validation_label"].lower()

    tuned = curve(tuned_on_heldout=True)
    assert tuned["is_independent_validation"] is False
    label = tuned["validation_label"].lower()
    assert "exploratory" in label
    assert "held-out" in label
    assert "not independent validation" in label


def test_constraints_echo():
    response = curve(pinned_ids=["a"], required_tags=["t1"])
    constraints = response["constraints"]
    assert constraints["pinned_ids"] == ["a"]
    assert constraints["required_tags"] == ["t1"]
    assert [b["label"] for b in constraints["budgets"]] == ["one", "three"]
    assert constraints["budgets"][0]["max_cases"] == 1


def test_adjust_shortlist_recomputes_point_and_preserves_constraints():
    response = adjust_shortlist(
        COMPARISONS,
        cases=CASES,
        split_at=SPLIT,
        budget={"label": "two", "max_cases": 2},
        pinned_ids=["c"],
        required_tags=["t2"],
        request_id=1,
        latest_request_id=1,
    )
    assert response["split_at"] == SPLIT
    assert response["stale"] is False
    assert response["request_id"] == 1
    assert len(response["points"]) == 1
    point = response["points"][0]
    assert point["label"] == "two"
    assert point["selected_ids"] == ["c", "b"]  # pin first, then required-tag coverage
    assert point["detection"] == {"detected": 2, "total": 2, "rate": 1.0}
    # constraints echoed, nothing lost
    assert response["constraints"]["pinned_ids"] == ["c"]
    assert response["constraints"]["required_tags"] == ["t2"]
    assert response["constraints"]["budget"]["max_cases"] == 2
    # adjusting pins after inspecting misses is exploratory tuning
    assert response["validation_label"] == EXPLORATORY_LABEL
    assert response["is_independent_validation"] is False


def test_adjust_shortlist_agrees_with_curve_point_for_same_inputs():
    adjusted = adjust_shortlist(
        COMPARISONS,
        cases=CASES,
        split_at=SPLIT,
        budget={"label": "three", "max_cases": 3},
        request_id=7,
    )
    built = curve(request_id=7)
    assert adjusted["points"][0] == by_label(built, "three")


def test_adjust_shortlist_flags_stale_and_accept_refuses():
    stale = adjust_shortlist(
        COMPARISONS,
        cases=CASES,
        split_at=SPLIT,
        budget={"label": "two", "max_cases": 2},
        request_id=1,
        latest_request_id=2,
    )
    assert stale["stale"] is True
    verdict = accept_curve_response(stale, latest_request_id=2)
    assert verdict["accepted"] is False
    assert verdict["reason"] == "stale_response"

    fresh = accept_curve_response(stale, latest_request_id=1)
    assert fresh["accepted"] is True


def test_accept_curve_response_refuses_only_stale_request_ids():
    response = curve(request_id=5)
    assert accept_curve_response(response, latest_request_id=5)["accepted"] is True
    assert accept_curve_response(response, latest_request_id=4)["accepted"] is True
    verdict = accept_curve_response(response, latest_request_id=6)
    assert verdict == {
        "accepted": False,
        "reason": "stale_response",
        "request_id": 5,
        "latest_request_id": 6,
    }


def test_restricted_history_is_excluded_without_leaking_ids():
    comparisons = COMPARISONS + [
        comp("h3", "2026-02-03T00:00:00Z", {"a": "failed", "b": "passed", "c": "passed"},
             user="alice"),
    ]
    response = build_savings_curve(
        comparisons, cases=CASES, split_at=SPLIT, budgets=[], viewer_user="bob"
    )
    assert response["heldout"]["comparison_ids"] == ["h1", "h2"]
    assert any(e["reason"] == "restricted" for e in response["exclusions"])
    restricted = next(e for e in response["exclusions"] if e["reason"] == "restricted")
    assert restricted["evaluation_id"] is None
    # no viewer means local history: the same comparison is included
    local = build_savings_curve(comparisons, cases=CASES, split_at=SPLIT, budgets=[])
    assert local["heldout"]["comparison_ids"] == ["h1", "h2", "h3"]


def test_no_paired_outcomes_are_reported_as_exclusions():
    comparisons = COMPARISONS + [
        {"id": "t3", "ts": "2026-01-03T00:00:00Z", "reference": {}, "candidate": {}},
    ]
    response = build_savings_curve(comparisons, cases=CASES, split_at=SPLIT, budgets=[])
    exclusion = next(e for e in response["exclusions"] if e["reason"] == "no_paired_outcomes")
    assert exclusion["evaluation_id"] == "t3"
    assert exclusion["side"] == "training"


def test_empty_heldout_split_gives_null_rates():
    response = build_savings_curve(
        COMPARISONS, cases=CASES, split_at="2027-01-01T00:00:00Z", budgets=[]
    )
    assert response["heldout"]["count"] == 0
    for point in response["points"]:
        assert point["detection"] == {"detected": 0, "total": 0, "rate": None}
        assert point["missed_regression_ids"] == []
        assert point["missed_case_ids"] == []


def test_responses_are_json_able():
    json.dumps(curve(tuned_on_heldout=True, pinned_ids=["a"]))
    json.dumps(
        adjust_shortlist(
            COMPARISONS,
            cases=CASES,
            split_at=SPLIT,
            budget={"max_cases": 2},
            request_id=1,
            latest_request_id=2,
        )
    )
