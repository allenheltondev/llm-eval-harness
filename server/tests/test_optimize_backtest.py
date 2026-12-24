"""Backtest selection against held-out history (#118).

Covers the acceptance scenarios: repeats stay on one side, held-out outcomes
leave the selection unchanged, a novel missed regression, boundary ties,
insufficient history, a zero denominator, exclusions (with and without
leaks), and the estimate labelling.
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

import pytest

from nimbus.evals.optimize_backtest import (
    LABEL,
    OptimizeBacktestError,
    backtest_selection,
)

CASES = [
    {"id": "refund", "tags": ["billing"], "cost_usd": 0.10, "runtime_s": 5.0},
    {"id": "hours", "tags": ["info"], "cost_usd": 0.05, "runtime_s": 2.0},
    {"id": "password", "tags": ["account"], "cost_usd": None, "runtime_s": None},
]

SPLIT = "2026-06-01T00:00:00Z"


def comparison(
    cid: str,
    ts: str,
    reference: dict[str, Any],
    candidate: dict[str, Any],
    **extra: Any,
) -> dict[str, Any]:
    return {"id": cid, "ts": ts, "reference": reference, "candidate": candidate, **extra}


def both(case_id: str, ref: str, cand: str) -> tuple[dict[str, Any], dict[str, Any]]:
    return {case_id: ref}, {case_id: cand}


def caught(case_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Fresh outcome dicts for a catch, so comparisons never share objects."""
    return {case_id: "passed"}, {case_id: "failed"}


def history() -> list[dict[str, Any]]:
    """Two training comparisons and two held-out ones, all paired."""
    training = [
        comparison("t1", "2026-01-01T00:00:00Z", *caught("refund")),
        comparison(
            "t2",
            "2026-03-01T00:00:00Z",
            {"refund": "passed", "hours": "passed"},
            {"refund": "passed", "hours": "passed"},
        ),
    ]
    heldout = [
        comparison("h1", "2026-07-01T00:00:00Z", *caught("refund")),
        comparison(
            "h2",
            "2026-08-01T00:00:00Z",
            {"hours": "passed"},
            {"hours": "failed"},
        ),
    ]
    return training + heldout


def test_split_boundary_ties_go_heldout():
    ref, cand = both("refund", "passed", "failed")
    comparisons = [
        comparison("before", "2026-05-31T23:59:59Z", ref, cand),
        comparison("tie", SPLIT, ref, cand),
        comparison("after", "2026-06-01T00:00:01Z", ref, cand),
    ]
    result = backtest_selection(comparisons, cases=CASES, split_at=SPLIT)
    assert result["training"]["comparison_ids"] == ["before"]
    assert result["heldout"]["comparison_ids"] == ["tie", "after"]
    assert result["training"]["count"] == 1
    assert result["heldout"]["count"] == 2
    assert result["training"]["from"] == "2026-05-31T23:59:59Z"
    assert result["training"]["to"] == "2026-05-31T23:59:59Z"
    assert result["heldout"]["from"] == SPLIT
    assert result["heldout"]["to"] == "2026-06-01T00:00:01Z"
    assert result["split_at"] == SPLIT


def test_comparison_and_its_repeats_stay_on_one_side():
    ref, cand = both("refund", "passed", "failed")
    repeats = {
        "refund": {"reference": ["passed", "passed"], "candidate": ["failed", "passed"]}
    }
    comparisons = [
        comparison("t1", "2026-01-01T00:00:00Z", ref, cand, repeats=repeats),
        comparison("h1", SPLIT, ref, cand, repeats=repeats),
    ]
    result = backtest_selection(comparisons, cases=CASES, split_at=SPLIT)
    sides = result["training"]["comparison_ids"] + result["heldout"]["comparison_ids"]
    assert sorted(sides) == ["h1", "t1"]
    # Each comparison appears exactly once, on the side its own ts dictates;
    # no repeat spawned an extra entry on either side.
    assert result["training"]["comparison_ids"] == ["t1"]
    assert result["heldout"]["comparison_ids"] == ["h1"]
    assert result["training"]["count"] == 1
    assert result["heldout"]["count"] == 1


def test_changing_heldout_outcomes_leaves_selection_unchanged():
    base = history()
    flipped = deepcopy(base)
    for comp in flipped:
        if comp["id"].startswith("h"):
            for side in ("reference", "candidate"):
                for case_id, outcome in comp[side].items():
                    comp[side][case_id] = (
                        "failed" if outcome == "passed" else "passed"
                    )
    first = backtest_selection(base, cases=CASES, split_at=SPLIT)
    second = backtest_selection(flipped, cases=CASES, split_at=SPLIT)
    assert first["selection"] == second["selection"]
    assert first["selected_ids"] == second["selected_ids"]
    assert first["feasible"] == second["feasible"]
    assert first["reasons"] == second["reasons"]
    # The held-out scoring is what changes.
    assert first["heldout_results"] != second["heldout_results"]


def test_selection_uses_training_detections_only():
    result = backtest_selection(history(), cases=CASES, split_at=SPLIT)
    # "refund" is caught in training (t1); "hours" is only caught held-out
    # (h2), so it has no training detections and is not selected.
    assert result["feasible"] is True
    assert result["selection"]["selected_ids"] == ["refund"]
    assert result["selected_ids"] == ["refund"]


def test_novel_missed_regression():
    result = backtest_selection(history(), cases=CASES, split_at=SPLIT)
    heldout = result["heldout_results"]
    # h1 regresses on "refund" (selected) -> detected; h2 regresses on
    # "hours", never caught in training and not selected -> a novel miss.
    assert heldout["regressions_total"] == 2
    assert heldout["detected"] == 1
    assert heldout["missed"] == 1
    assert heldout["detection_rate"] == 0.5
    assert heldout["detected_comparison_ids"] == ["h1"]
    assert heldout["missed_comparison_ids"] == ["h2"]
    assert heldout["missed_links"] == [{"evaluation_id": "h2", "link": "#/evals/h2"}]
    assert heldout["detected_links"] == [{"evaluation_id": "h1", "link": "#/evals/h1"}]
    detail = {entry["evaluation_id"]: entry for entry in heldout["comparisons"]}
    assert detail["h2"]["caught_cases"] == ["hours"]
    assert detail["h2"]["detected"] is False
    assert detail["h2"]["missed_cases"] == ["hours"]
    assert detail["h1"]["detected"] is True


def test_zero_denominator_detection_rate_is_none():
    ref, cand = both("refund", "passed", "failed")
    comparisons = [
        comparison("t1", "2026-01-01T00:00:00Z", ref, cand),
        comparison(
            "h1",
            "2026-07-01T00:00:00Z",
            {"refund": "passed", "hours": "passed"},
            {"refund": "passed", "hours": "passed"},
        ),
    ]
    result = backtest_selection(comparisons, cases=CASES, split_at=SPLIT)
    heldout = result["heldout_results"]
    assert result["feasible"] is True
    assert heldout["regressions_total"] == 0
    assert heldout["detected"] == 0
    assert heldout["missed"] == 0
    assert heldout["detection_rate"] is None
    assert heldout["detected_comparison_ids"] == []
    assert heldout["missed_comparison_ids"] == []
    assert heldout["missed_links"] == []


def test_insufficient_history_no_training():
    ref, cand = both("refund", "passed", "failed")
    comparisons = [
        comparison("h1", SPLIT, ref, cand),
        comparison("h2", "2026-07-01T00:00:00Z", ref, cand),
    ]
    result = backtest_selection(comparisons, cases=CASES, split_at=SPLIT)
    assert result["feasible"] is False
    assert [reason["code"] for reason in result["reasons"]] == ["insufficient_history"]
    assert result["selection"]["selected_ids"] == []
    assert result["selection"]["selected"] == []
    assert result["selection"]["feasible"] is False
    assert result["selected_ids"] == []
    assert result["training"]["count"] == 0
    assert result["training"]["comparison_ids"] == []
    assert result["training"]["from"] is None
    assert result["heldout"]["count"] == 2


def test_insufficient_history_no_heldout():
    ref, cand = both("refund", "passed", "failed")
    comparisons = [
        comparison("t1", "2026-01-01T00:00:00Z", ref, cand),
        comparison("t2", "2026-05-31T23:59:59Z", ref, cand),
    ]
    result = backtest_selection(comparisons, cases=CASES, split_at=SPLIT)
    assert result["feasible"] is False
    assert [reason["code"] for reason in result["reasons"]] == ["insufficient_history"]
    assert result["selection"]["selected_ids"] == []
    assert result["heldout"]["count"] == 0
    assert result["heldout"]["from"] is None
    assert result["heldout_results"]["regressions_total"] == 0
    assert result["heldout_results"]["detection_rate"] is None


def test_no_paired_outcomes_is_an_exclusion_with_a_link():
    ref, cand = both("refund", "passed", "failed")
    comparisons = [
        comparison("t1", "2026-01-01T00:00:00Z", ref, cand),
        comparison("h1", "2026-07-01T00:00:00Z", ref, cand),
        # Every arm outcome is an error or missing: no paired verdict.
        comparison(
            "bad",
            "2026-08-01T00:00:00Z",
            {"refund": "error", "hours": "judge_error"},
            {"refund": "error"},
        ),
    ]
    result = backtest_selection(comparisons, cases=CASES, split_at=SPLIT)
    assert {
        "evaluation_id": "bad",
        "reason": "no_paired_outcomes",
        "link": "#/evals/bad",
    } in result["exclusions"]
    sides = result["training"]["comparison_ids"] + result["heldout"]["comparison_ids"]
    assert "bad" not in sides
    assert result["heldout"]["comparison_ids"] == ["h1"]


def test_restricted_comparison_is_excluded_without_leak():
    ref, cand = both("refund", "passed", "failed")
    comparisons = [
        comparison("t1", "2026-01-01T00:00:00Z", ref, cand, user="alice"),
        comparison("h1", "2026-07-01T00:00:00Z", ref, cand, user="alice"),
        comparison("secret", "2026-02-01T00:00:00Z", ref, cand, user="bob"),
        comparison(
            "secret-config",
            "2026-09-01T00:00:00Z",
            ref,
            cand,
            config={"user": "bob"},
        ),
    ]
    result = backtest_selection(
        comparisons, cases=CASES, split_at=SPLIT, viewer_user="alice"
    )
    restricted = [e for e in result["exclusions"] if e["reason"] == "restricted"]
    assert len(restricted) == 2
    for exclusion in restricted:
        # Exactly the #116 shape: no id, no link, no date, no outcomes.
        assert exclusion == {"evaluation_id": None, "reason": "restricted"}
    leaked = json.dumps(result)
    assert "secret" not in leaked
    assert "bob" not in leaked
    assert result["training"]["comparison_ids"] == ["t1"]
    assert result["heldout"]["comparison_ids"] == ["h1"]


def test_unparseable_ts_is_excluded():
    ref, cand = both("refund", "passed", "failed")
    comparisons = [
        comparison("t1", "2026-01-01T00:00:00Z", ref, cand),
        comparison("h1", "2026-07-01T00:00:00Z", ref, cand),
        comparison("broken", "not-a-date", ref, cand),
    ]
    result = backtest_selection(comparisons, cases=CASES, split_at=SPLIT)
    assert {
        "evaluation_id": "broken",
        "reason": "unparseable_ts",
        "link": "#/evals/broken",
    } in result["exclusions"]
    sides = result["training"]["comparison_ids"] + result["heldout"]["comparison_ids"]
    assert "broken" not in sides


def test_estimate_labelling():
    result = backtest_selection(history(), cases=CASES, split_at=SPLIT)
    assert result["label"] == "historical estimate"
    assert result["label"] == LABEL
    assert result["is_estimate"] is True


def test_result_is_json_able_and_inputs_are_not_mutated():
    comparisons = history()
    cases = deepcopy(CASES)
    snapshot = deepcopy(comparisons)
    result = backtest_selection(
        comparisons,
        cases=cases,
        split_at=SPLIT,
        max_cases=2,
        pinned_ids=("refund",),
        required_tags=("info",),
        viewer_user=None,
    )
    json.dumps(result)
    assert comparisons == snapshot
    assert cases == CASES


def test_selection_semantics_pass_through_pins_tags_and_budgets():
    ref, cand = both("refund", "passed", "failed")
    comparisons = [
        comparison("t1", "2026-01-01T00:00:00Z", ref, cand),
        comparison("h1", "2026-07-01T00:00:00Z", ref, cand),
    ]
    # A pin selects a case with no training detections of its own;
    # the greedy pass then adds the case with detections.
    result = backtest_selection(
        comparisons, cases=CASES, split_at=SPLIT, pinned_ids=("hours",)
    )
    assert result["feasible"] is True
    assert result["selection"]["selected_ids"] == ["hours", "refund"]
    assert result["constraints"]["pinned_ids"] == ["hours"]

    # Required tags are covered even without detections.
    result = backtest_selection(
        comparisons, cases=CASES, split_at=SPLIT, required_tags=("account",)
    )
    assert "password" in result["selection"]["selected_ids"]

    # Unknown cost is never free when a spend limit is set.
    result = backtest_selection(
        comparisons,
        cases=CASES,
        split_at=SPLIT,
        max_cost_usd=1.0,
        pinned_ids=("password",),
    )
    assert result["feasible"] is False
    assert any(
        reason["code"] == "unknown_cost_pin" for reason in result["reasons"]
    )

    # The case-count budget binds the greedy selection.
    result = backtest_selection(
        comparisons, cases=CASES, split_at=SPLIT, max_cases=1
    )
    assert result["feasible"] is True
    assert len(result["selection"]["selected_ids"]) <= 1


def test_invalid_split_at_raises():
    with pytest.raises(OptimizeBacktestError) as caught:
        backtest_selection(history(), cases=CASES, split_at="not-a-date")
    assert caught.value.code == "invalid_split_at"


def test_duplicate_case_ids_raise():
    with pytest.raises(OptimizeBacktestError) as caught:
        backtest_selection(
            history(),
            cases=[{"id": "refund"}, {"id": "refund"}],
            split_at=SPLIT,
        )
    assert caught.value.code == "duplicate_case"


def test_datetime_inputs_are_accepted_and_echoed_json_ably():
    from datetime import UTC, datetime

    ref, cand = both("refund", "passed", "failed")
    comparisons = [
        comparison(
            "t1", datetime(2026, 1, 1, tzinfo=UTC), ref, cand
        ),
        comparison(
            "h1", datetime(2026, 7, 1, tzinfo=UTC), ref, cand
        ),
    ]
    result = backtest_selection(
        comparisons,
        cases=CASES,
        split_at=datetime(2026, 6, 1, tzinfo=UTC),
    )
    assert result["training"]["comparison_ids"] == ["t1"]
    assert result["heldout"]["comparison_ids"] == ["h1"]
    assert result["split_at"] == "2026-06-01T00:00:00+00:00"
    assert result["training"]["from"] == "2026-01-01T00:00:00+00:00"
    json.dumps(result)
