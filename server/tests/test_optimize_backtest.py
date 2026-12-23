"""Backtest selection against held-out history (#118)."""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

import pytest

from nimbus.evals.optimize_backtest import (
    OptimizeBacktestError,
    backtest_selection,
)

SPLIT = "2026-12-01T00:00:00+00:00"

CASES = [
    {"id": "a", "tags": ["math"], "cost_usd": 0.01, "runtime_s": 1.0},
    {"id": "b", "tags": ["code"], "cost_usd": 0.02, "runtime_s": 2.0},
]


def comp(
    comparison_id: str,
    ts: Any,
    reference: dict[str, Any],
    candidate: dict[str, Any],
    **extra: Any,
) -> dict[str, Any]:
    return {
        "id": comparison_id,
        "ts": ts,
        "reference": reference,
        "candidate": candidate,
        **extra,
    }


def training_comp(
    comparison_id: str = "train-1", ts: str = "2026-11-01T00:00:00+00:00"
) -> dict[str, Any]:
    """A training-side comparison where case ``a`` catches a regression."""
    return comp(
        comparison_id,
        ts,
        {"a": "passed", "b": "passed"},
        {"a": "failed", "b": "passed"},
    )


def heldout_comp(
    comparison_id: str = "held-1",
    ts: str = "2026-12-15T00:00:00+00:00",
    catching: str = "a",
) -> dict[str, Any]:
    """A held-out-side comparison with a regression on exactly one case."""
    candidate = {"a": "passed", "b": "passed"}
    candidate[catching] = "failed"
    return comp(comparison_id, ts, {"a": "passed", "b": "passed"}, candidate)


def train_b_catches() -> dict[str, Any]:
    """A training-side comparison where case ``b`` catches a regression."""
    return comp(
        "train-2",
        "2026-11-02T00:00:00+00:00",
        {"a": "passed", "b": "passed"},
        {"a": "passed", "b": "failed"},
    )


def test_backtest_selection_exists() -> None:
    assert callable(backtest_selection)


def test_split_boundary_ties_go_heldout() -> None:
    result = backtest_selection(
        [
            training_comp("t1", ts="2026-11-01T00:00:00+00:00"),
            heldout_comp("edge", ts=SPLIT),
            heldout_comp("h1", ts="2026-12-02T00:00:00+00:00"),
        ],
        cases=CASES,
        split_at=SPLIT,
    )
    assert result["split_at"] == SPLIT
    assert result["training"]["comparison_ids"] == ["t1"]
    assert result["heldout"]["comparison_ids"] == ["edge", "h1"]
    assert result["training"]["count"] == 1
    assert result["heldout"]["count"] == 2
    assert result["training"]["from"] == "2026-11-01T00:00:00+00:00"
    assert result["training"]["to"] == "2026-11-01T00:00:00+00:00"
    assert result["heldout"]["from"] == SPLIT
    assert result["heldout"]["to"] == "2026-12-02T00:00:00+00:00"


def test_comparison_and_its_repeats_stay_on_one_side() -> None:
    edge = heldout_comp("edge", ts=SPLIT)
    edge["repeats"] = {
        "a": {"reference": ["passed", "passed"], "candidate": ["failed", "passed"]}
    }
    result = backtest_selection([training_comp(), edge], cases=CASES, split_at=SPLIT)
    assert result["training"]["comparison_ids"] == ["train-1"]
    assert result["heldout"]["comparison_ids"] == ["edge"]
    # The boundary comparison's outcomes never leak into the training inputs.
    detections = {c["id"]: c["detections"] for c in result["candidates"]}
    assert detections == {"a": ["train-1"], "b": []}


def test_changing_heldout_outcomes_leaves_selection_unchanged() -> None:
    comparisons = [
        training_comp("train-1"),
        training_comp("train-2", ts="2026-11-15T00:00:00+00:00"),
        heldout_comp("held-1"),
        heldout_comp("held-2", ts="2026-12-20T00:00:00+00:00", catching="b"),
    ]
    baseline = backtest_selection(comparisons, cases=CASES, split_at=SPLIT)

    mutated = deepcopy(comparisons)
    for comparison in mutated:
        if datetime.fromisoformat(comparison["ts"]) >= datetime.fromisoformat(SPLIT):
            comparison["reference"], comparison["candidate"] = (
                comparison["candidate"],
                comparison["reference"],
            )
    changed = backtest_selection(mutated, cases=CASES, split_at=SPLIT)

    assert changed["selection"] == baseline["selection"]
    assert changed["candidates"] == baseline["candidates"]
    assert changed["training"] == baseline["training"]
    assert changed["heldout"] == baseline["heldout"]
    assert changed["exclusions"] == baseline["exclusions"]
    # The flip did change the held-out score, so the comparison is meaningful.
    assert changed["heldout_results"] != baseline["heldout_results"]


def test_novel_missed_regression_is_reported_with_link() -> None:
    result = backtest_selection(
        [training_comp(), heldout_comp("held-1", catching="b")],
        cases=CASES,
        split_at=SPLIT,
    )
    assert result["feasible"] is True
    assert result["selection"]["selected_ids"] == ["a"]
    heldout = result["heldout_results"]
    assert heldout["regressions_total"] == 1
    assert heldout["detected"] == 0
    assert heldout["missed"] == 1
    assert heldout["detection_rate"] == 0.0
    assert heldout["detected_comparison_ids"] == []
    assert heldout["missed_comparison_ids"] == ["held-1"]
    assert heldout["missed_links"] == [
        {"evaluation_id": "held-1", "link": "#/evals/held-1"}
    ]
    assert heldout["comparisons"] == [
        {
            "evaluation_id": "held-1",
            "link": "#/evals/held-1",
            "ts": "2026-12-15T00:00:00+00:00",
            "regression_case_ids": ["b"],
            "detected_case_ids": [],
            "missed_case_ids": ["b"],
            "detected": False,
        }
    ]


def test_heldout_regression_on_a_selected_case_is_detected() -> None:
    result = backtest_selection(
        [training_comp(), heldout_comp("held-1", catching="a")],
        cases=CASES,
        split_at=SPLIT,
    )
    heldout = result["heldout_results"]
    assert heldout["regressions_total"] == 1
    assert heldout["detected"] == 1
    assert heldout["missed"] == 0
    assert heldout["detection_rate"] == 1.0
    assert heldout["detected_comparison_ids"] == ["held-1"]
    assert heldout["missed_comparison_ids"] == []
    assert heldout["missed_links"] == []


def test_detected_and_missed_partition_the_heldout_regressions() -> None:
    result = backtest_selection(
        [
            training_comp(),
            heldout_comp("h-det", ts="2026-12-10T00:00:00+00:00", catching="a"),
            heldout_comp("h-miss", ts="2026-12-11T00:00:00+00:00", catching="b"),
        ],
        cases=CASES,
        split_at=SPLIT,
    )
    heldout = result["heldout_results"]
    assert heldout["regressions_total"] == 2
    assert heldout["detected"] == 1
    assert heldout["missed"] == 1
    assert heldout["detection_rate"] == 0.5
    assert heldout["detected_comparison_ids"] == ["h-det"]
    assert heldout["missed_comparison_ids"] == ["h-miss"]


def test_zero_heldout_regressions_gives_no_detection_rate() -> None:
    quiet = comp(
        "held-1",
        "2026-12-15T00:00:00+00:00",
        {"a": "passed", "b": "passed"},
        {"a": "passed", "b": "passed"},
    )
    result = backtest_selection([training_comp(), quiet], cases=CASES, split_at=SPLIT)
    assert result["feasible"] is True
    heldout = result["heldout_results"]
    assert heldout["regressions_total"] == 0
    assert heldout["detected"] == 0
    assert heldout["missed"] == 0
    assert heldout["detection_rate"] is None
    assert heldout["detected_comparison_ids"] == []
    assert heldout["missed_comparison_ids"] == []
    assert heldout["missed_links"] == []


def test_no_heldout_history_is_insufficient() -> None:
    result = backtest_selection(
        [training_comp("t1"), training_comp("t2", ts="2026-11-15T00:00:00+00:00")],
        cases=CASES,
        split_at=SPLIT,
    )
    assert result["feasible"] is False
    assert [r["code"] for r in result["reasons"]] == ["insufficient_history"]
    assert result["selection"]["selected_ids"] == []
    assert result["selection"]["selected"] == []
    assert result["selected_ids"] == []
    assert result["heldout"]["count"] == 0
    assert result["heldout_results"]["regressions_total"] == 0
    assert result["heldout_results"]["detection_rate"] is None


def test_no_training_history_is_insufficient() -> None:
    result = backtest_selection(
        [heldout_comp("h1"), heldout_comp("h2", ts="2026-12-20T00:00:00+00:00")],
        cases=CASES,
        split_at=SPLIT,
    )
    assert result["feasible"] is False
    assert [r["code"] for r in result["reasons"]] == ["insufficient_history"]
    assert result["selection"]["selected_ids"] == []
    assert result["training"]["count"] == 0
    # The held-out side is still scored against the empty selection.
    assert result["heldout_results"]["regressions_total"] == 2
    assert result["heldout_results"]["detected"] == 0
    assert result["heldout_results"]["missed"] == 2


def test_no_comparisons_at_all_is_insufficient() -> None:
    result = backtest_selection([], cases=CASES, split_at=SPLIT)
    assert result["feasible"] is False
    assert [r["code"] for r in result["reasons"]] == ["insufficient_history"]
    assert result["selection"]["selected_ids"] == []
    assert result["training"]["count"] == 0
    assert result["heldout"]["count"] == 0


def test_comparison_with_no_paired_outcomes_is_excluded_with_link() -> None:
    unpaired = comp("bad", "2026-11-05T00:00:00+00:00", {"a": "error"}, {"a": None})
    result = backtest_selection(
        [training_comp(), unpaired, heldout_comp()], cases=CASES, split_at=SPLIT
    )
    assert result["feasible"] is True
    assert result["exclusions"] == [
        {"evaluation_id": "bad", "reason": "no_paired_outcomes", "link": "#/evals/bad"}
    ]
    assert "bad" not in result["training"]["comparison_ids"]
    assert "bad" not in result["heldout"]["comparison_ids"]
    assert result["training"]["count"] == 1


def test_unpaired_history_on_one_side_is_insufficient() -> None:
    unpaired = comp("bad", "2026-11-05T00:00:00+00:00", {"a": "error"}, {"a": None})
    result = backtest_selection([unpaired, heldout_comp()], cases=CASES, split_at=SPLIT)
    assert result["feasible"] is False
    assert [r["code"] for r in result["reasons"]] == ["insufficient_history"]
    assert result["training"]["count"] == 0


def test_comparison_without_a_readable_timestamp_is_excluded() -> None:
    notime = comp("notime", "not-a-date", {"a": "passed"}, {"a": "failed"})
    result = backtest_selection(
        [training_comp(), notime, heldout_comp()], cases=CASES, split_at=SPLIT
    )
    assert result["exclusions"] == [
        {"evaluation_id": "notime", "reason": "no_timestamp", "link": "#/evals/notime"}
    ]


def test_restricted_history_leaks_no_identity() -> None:
    theirs = training_comp("secret")
    theirs["user"] = "someone-else"
    mine = training_comp("mine", ts="2026-11-02T00:00:00+00:00")
    mine["user"] = "me"
    result = backtest_selection(
        [theirs, mine, heldout_comp()], cases=CASES, split_at=SPLIT, viewer_user="me"
    )
    assert result["exclusions"] == [{"evaluation_id": None, "reason": "restricted"}]
    assert result["training"]["comparison_ids"] == ["mine"]
    # The restricted comparison was not used: its detection is absent.
    detections = {c["id"]: c["detections"] for c in result["candidates"]}
    assert detections["a"] == ["mine"]


def test_restricted_history_alone_is_insufficient() -> None:
    theirs = training_comp("secret")
    theirs["config"] = {"user": "someone-else"}
    result = backtest_selection(
        [theirs, heldout_comp()], cases=CASES, split_at=SPLIT, viewer_user="me"
    )
    assert result["feasible"] is False
    assert [r["code"] for r in result["reasons"]] == ["insufficient_history"]
    assert result["exclusions"] == [{"evaluation_id": None, "reason": "restricted"}]


def test_no_viewer_means_nothing_is_restricted() -> None:
    theirs = training_comp("secret")
    theirs["user"] = "someone-else"
    result = backtest_selection([theirs, heldout_comp()], cases=CASES, split_at=SPLIT)
    assert result["exclusions"] == []
    assert result["training"]["comparison_ids"] == ["secret"]


def test_result_is_json_able_and_labelled_as_an_estimate() -> None:
    result = backtest_selection(
        [training_comp(), heldout_comp()], cases=CASES, split_at=SPLIT
    )
    assert result["label"] == "historical estimate"
    assert result["is_estimate"] is True
    assert json.loads(json.dumps(result)) == result


def test_infeasible_result_is_still_labelled_as_an_estimate() -> None:
    result = backtest_selection([training_comp()], cases=CASES, split_at=SPLIT)
    assert result["feasible"] is False
    assert result["label"] == "historical estimate"
    assert result["is_estimate"] is True


def test_pinned_cases_are_selected_through_the_backtest() -> None:
    result = backtest_selection(
        [training_comp(), heldout_comp(catching="b")],
        cases=CASES,
        split_at=SPLIT,
        pinned_ids=["b"],
    )
    assert result["feasible"] is True
    assert result["selection"]["selected_ids"] == ["b", "a"]
    reasons = {entry["id"]: entry["reason"] for entry in result["selection"]["selected"]}
    assert reasons == {"b": "pinned", "a": "distinct_regression_detection"}


def test_unknown_cost_is_never_free() -> None:
    cases = [
        {"id": "a", "tags": ["math"], "cost_usd": 0.01, "runtime_s": 1.0},
        {"id": "b", "tags": ["code"], "cost_usd": None, "runtime_s": 2.0},
    ]
    result = backtest_selection(
        [training_comp(), train_b_catches(), heldout_comp()],
        cases=cases,
        split_at=SPLIT,
        max_cost_usd=1.0,
    )
    assert result["feasible"] is True
    assert result["selection"]["selected_ids"] == ["a"]
    omitted = {entry["id"]: entry["reason"] for entry in result["selection"]["omitted"]}
    assert omitted == {"b": "unknown_cost"}


def test_pinned_case_with_unknown_cost_is_infeasible_under_a_budget() -> None:
    cases = [
        {"id": "a", "tags": ["math"], "cost_usd": None, "runtime_s": 1.0},
        {"id": "b", "tags": ["code"], "cost_usd": 0.02, "runtime_s": 2.0},
    ]
    result = backtest_selection(
        [training_comp(), heldout_comp()],
        cases=cases,
        split_at=SPLIT,
        max_cost_usd=1.0,
        pinned_ids=["a"],
    )
    assert result["feasible"] is False
    assert [r["code"] for r in result["reasons"]] == ["unknown_cost_pin"]
    assert result["selection"]["selected_ids"] == []


def test_required_tags_are_covered_by_the_selection() -> None:
    result = backtest_selection(
        [training_comp(), heldout_comp()],
        cases=CASES,
        split_at=SPLIT,
        required_tags=["code"],
    )
    assert result["feasible"] is True
    assert set(result["selection"]["selected_ids"]) == {"a", "b"}
    reasons = {entry["id"]: entry["reason"] for entry in result["selection"]["selected"]}
    assert reasons["b"] == "required_tag_coverage"


def test_constraints_are_echoed_and_enforced() -> None:
    result = backtest_selection(
        [training_comp(), train_b_catches(), heldout_comp()],
        cases=CASES,
        split_at=SPLIT,
        max_cases=1,
    )
    assert result["constraints"] == {
        "max_cases": 1,
        "max_cost_usd": None,
        "max_runtime_s": None,
        "pinned_ids": [],
        "required_tags": [],
    }
    assert result["selection"]["selected_ids"] == ["a"]
    omitted = {entry["id"]: entry["reason"] for entry in result["selection"]["omitted"]}
    assert omitted == {"b": "case_count_budget"}


def test_split_at_accepts_a_datetime_and_rejects_garbage() -> None:
    result = backtest_selection(
        [training_comp(), heldout_comp()],
        cases=CASES,
        split_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    assert result["split_at"] == "2026-12-01T00:00:00+00:00"
    assert result["training"]["comparison_ids"] == ["train-1"]
    with pytest.raises(OptimizeBacktestError) as caught:
        backtest_selection([training_comp()], cases=CASES, split_at="not-a-date")
    assert caught.value.code == "invalid_split_at"
    assert isinstance(caught.value, ValueError)


def test_z_timestamps_are_read_and_normalized() -> None:
    result = backtest_selection(
        [
            training_comp("train-1", ts="2026-11-01T00:00:00Z"),
            heldout_comp("held-1", ts="2026-12-15T00:00:00Z"),
        ],
        cases=CASES,
        split_at="2026-12-01T00:00:00Z",
    )
    assert result["split_at"] == "2026-12-01T00:00:00+00:00"
    assert result["training"]["from"] == "2026-11-01T00:00:00+00:00"
    assert result["heldout"]["from"] == "2026-12-15T00:00:00+00:00"
