"""Backtest selection against unseen historical comparisons (#118)."""

from __future__ import annotations

from typing import Any

import pytest

from nimbus.evals.optimize_backtest import backtest_selection

CASES = [
    {"id": "refund", "tags": ["billing"], "cost_usd": 0.01, "runtime_s": 1.0},
    {"id": "hours", "tags": ["info"], "cost_usd": 0.02, "runtime_s": 2.0},
    {"id": "shipping", "tags": ["info"], "cost_usd": 0.03, "runtime_s": 3.0},
]


def comparison(
    comparison_id: str,
    *,
    ts: str,
    reference: dict[str, str] | None = None,
    candidate: dict[str, str] | None = None,
    repeats: dict[str, Any] | None = None,
    user: str | None = None,
) -> dict[str, Any]:
    return {
        "id": comparison_id,
        "ts": ts,
        "reference": reference if reference is not None else {
            "refund": "passed",
            "hours": "passed",
        },
        "candidate": candidate if candidate is not None else {
            "refund": "passed",
            "hours": "passed",
        },
        **({"repeats": repeats} if repeats is not None else {}),
        **({"user": user} if user is not None else {}),
    }


def test_split_boundary_ties_go_held_out() -> None:
    """ts < split_at trains; ts >= split_at is held out, ties included."""
    comparisons = [
        comparison("early", ts="2026-11-01T00:00:00+00:00"),
        comparison("boundary", ts="2026-12-01T00:00:00+00:00"),
        comparison("late", ts="2026-12-15T00:00:00+00:00"),
    ]
    result = backtest_selection(
        comparisons, cases=CASES, split_at="2026-12-01T00:00:00+00:00"
    )
    assert result["training"]["comparison_ids"] == ["early"]
    assert result["heldout"]["comparison_ids"] == ["boundary", "late"]
    assert result["training"]["count"] == 1
    assert result["heldout"]["count"] == 2


def test_training_and_heldout_date_ranges() -> None:
    comparisons = [
        comparison("a", ts="2026-11-01T00:00:00+00:00"),
        comparison("b", ts="2026-11-15T00:00:00+00:00"),
        comparison("c", ts="2026-12-01T00:00:00+00:00"),
        comparison("d", ts="2026-12-20T00:00:00+00:00"),
    ]
    result = backtest_selection(
        comparisons, cases=CASES, split_at="2026-12-01T00:00:00+00:00"
    )
    assert result["training"]["from"] == "2026-11-01T00:00:00+00:00"
    assert result["training"]["to"] == "2026-11-15T00:00:00+00:00"
    assert result["heldout"]["from"] == "2026-12-01T00:00:00+00:00"
    assert result["heldout"]["to"] == "2026-12-20T00:00:00+00:00"


def test_changing_heldout_outcomes_leaves_selection_unchanged() -> None:
    """Selection inputs come from training alone; held-out edits cannot move them."""
    training = [
        comparison(
            "t1",
            ts="2026-11-01T00:00:00+00:00",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "passed"},
        ),
        comparison(
            "t2",
            ts="2026-11-02T00:00:00+00:00",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "passed", "hours": "failed"},
        ),
    ]
    heldout_a = [
        comparison(
            "h1",
            ts="2026-12-01T00:00:00+00:00",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "failed"},
        ),
    ]
    heldout_b = [
        comparison(
            "h1",
            ts="2026-12-01T00:00:00+00:00",
            reference={"refund": "failed", "hours": "failed"},
            candidate={"refund": "passed", "hours": "passed"},
        ),
    ]
    base = backtest_selection(
        training + heldout_a, cases=CASES, split_at="2026-12-01T00:00:00+00:00"
    )
    changed = backtest_selection(
        training + heldout_b, cases=CASES, split_at="2026-12-01T00:00:00+00:00"
    )
    assert base["selection"]["selected_ids"] == changed["selection"]["selected_ids"]
    assert base["feasible"] == changed["feasible"]


def test_novel_missed_regression_is_reported_with_link() -> None:
    """A held-out regression no selected case catches is a miss, with a link."""
    comparisons = [
        # Training: only "refund" ever catches a regression.
        comparison(
            "t1",
            ts="2026-11-01T00:00:00+00:00",
            reference={"refund": "passed", "hours": "passed", "shipping": "passed"},
            candidate={"refund": "failed", "hours": "passed", "shipping": "passed"},
        ),
        # Held out: "shipping" regresses -- a case never seen failing in training.
        comparison(
            "h1",
            ts="2026-12-01T00:00:00+00:00",
            reference={"refund": "passed", "hours": "passed", "shipping": "passed"},
            candidate={"refund": "passed", "hours": "passed", "shipping": "failed"},
        ),
    ]
    result = backtest_selection(
        comparisons, cases=CASES, split_at="2026-12-01T00:00:00+00:00", max_cases=1
    )
    heldout_results = result["heldout_results"]
    # The selection picked "refund" (the only case with a training detection),
    # so the novel "shipping" regression is missed.
    assert heldout_results["regressions_total"] == 1
    assert heldout_results["detected"] == 0
    assert heldout_results["missed"] == 1
    assert heldout_results["detection_rate"] == 0.0
    assert heldout_results["missed_comparison_ids"] == ["h1"]
    assert heldout_results["missed_links"] == [
        {"evaluation_id": "h1", "link": "#/evals/h1"}
    ]


def test_detected_heldout_regression() -> None:
    comparisons = [
        comparison(
            "t1",
            ts="2026-11-01T00:00:00+00:00",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "passed"},
        ),
        comparison(
            "h1",
            ts="2026-12-01T00:00:00+00:00",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "passed"},
        ),
    ]
    result = backtest_selection(
        comparisons, cases=CASES, split_at="2026-12-01T00:00:00+00:00"
    )
    heldout_results = result["heldout_results"]
    assert heldout_results["regressions_total"] == 1
    assert heldout_results["detected"] == 1
    assert heldout_results["missed"] == 0
    assert heldout_results["detection_rate"] == 1.0
    assert heldout_results["detected_comparison_ids"] == ["h1"]
    assert heldout_results["missed_comparison_ids"] == []
    assert heldout_results["missed_links"] == []


def test_zero_heldout_regressions_gives_none_detection_rate() -> None:
    """Zero denominator: no held-out regressions means no rate, not 100%."""
    comparisons = [
        comparison(
            "t1",
            ts="2026-11-01T00:00:00+00:00",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
        ),
        # Held out: everything passes on both sides -- no regression at all.
        comparison(
            "h1",
            ts="2026-12-01T00:00:00+00:00",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "passed", "hours": "passed"},
        ),
    ]
    result = backtest_selection(
        comparisons, cases=CASES, split_at="2026-12-01T00:00:00+00:00"
    )
    heldout_results = result["heldout_results"]
    assert heldout_results["regressions_total"] == 0
    assert heldout_results["detected"] == 0
    assert heldout_results["missed"] == 0
    assert heldout_results["detection_rate"] is None


def test_insufficient_history_no_training() -> None:
    comparisons = [
        comparison("h1", ts="2026-12-01T00:00:00+00:00"),
        comparison("h2", ts="2026-12-02T00:00:00+00:00"),
    ]
    result = backtest_selection(
        comparisons, cases=CASES, split_at="2026-11-01T00:00:00+00:00"
    )
    assert result["feasible"] is False
    assert result["selection"]["selected_ids"] == []
    assert any(r["code"] == "insufficient_history" for r in result["reasons"])


def test_insufficient_history_no_heldout() -> None:
    comparisons = [
        comparison("t1", ts="2026-11-01T00:00:00+00:00"),
        comparison("t2", ts="2026-11-02T00:00:00+00:00"),
    ]
    result = backtest_selection(
        comparisons, cases=CASES, split_at="2026-12-01T00:00:00+00:00"
    )
    assert result["feasible"] is False
    assert result["selection"]["selected_ids"] == []
    assert any(r["code"] == "insufficient_history" for r in result["reasons"])


def test_no_paired_outcomes_are_exclusions_with_links() -> None:
    comparisons = [
        comparison(
            "t1",
            ts="2026-11-01T00:00:00+00:00",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
        ),
        # Only errors/missing on one side: no paired verdict for any case.
        comparison(
            "bad",
            ts="2026-11-15T00:00:00+00:00",
            reference={"refund": "error", "hours": None},
            candidate={"refund": "passed", "hours": "judge_error"},
        ),
        comparison("h1", ts="2026-12-01T00:00:00+00:00"),
    ]
    result = backtest_selection(
        comparisons, cases=CASES, split_at="2026-12-01T00:00:00+00:00"
    )
    exclusion = next(e for e in result["exclusions"] if e["reason"] == "no_paired_outcomes")
    assert exclusion["evaluation_id"] == "bad"
    assert exclusion["link"] == "#/evals/bad"
    # The excluded comparison is on neither side.
    all_ids = result["training"]["comparison_ids"] + result["heldout"]["comparison_ids"]
    assert "bad" not in all_ids


def test_restricted_comparisons_leak_no_identity() -> None:
    theirs = comparison("secret", ts="2026-11-01T00:00:00+00:00", user="someone-else")
    mine = comparison("mine", ts="2026-11-02T00:00:00+00:00", user="me")
    heldout = comparison("h1", ts="2026-12-01T00:00:00+00:00", user="me")
    result = backtest_selection(
        [theirs, mine, heldout],
        cases=CASES,
        split_at="2026-12-01T00:00:00+00:00",
        viewer_user="me",
    )
    restricted = [e for e in result["exclusions"] if e["reason"] == "restricted"]
    assert len(restricted) == 1
    assert restricted[0]["evaluation_id"] is None
    assert "secret" not in str(result["exclusions"])
    # Local history (no viewer) restricts nothing.
    local = backtest_selection(
        [theirs, mine, heldout], cases=CASES, split_at="2026-12-01T00:00:00+00:00"
    )
    assert not [e for e in local["exclusions"] if e["reason"] == "restricted"]


def test_results_are_labelled_as_historical_estimate() -> None:
    comparisons = [
        comparison("t1", ts="2026-11-01T00:00:00+00:00"),
        comparison("h1", ts="2026-12-01T00:00:00+00:00"),
    ]
    result = backtest_selection(
        comparisons, cases=CASES, split_at="2026-12-01T00:00:00+00:00"
    )
    assert result["label"] == "historical estimate"
    assert result["is_estimate"] is True


def test_pins_and_required_tags_flow_through_to_selection() -> None:
    comparisons = [
        comparison(
            "t1",
            ts="2026-11-01T00:00:00+00:00",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "passed"},
        ),
        comparison("h1", ts="2026-12-01T00:00:00+00:00"),
    ]
    result = backtest_selection(
        comparisons,
        cases=CASES,
        split_at="2026-12-01T00:00:00+00:00",
        pinned_ids=("hours",),
        required_tags=("info",),
    )
    assert result["feasible"] is True
    assert "hours" in result["selection"]["selected_ids"]
    assert result["constraints"]["pinned_ids"] == ["hours"]
    assert result["constraints"]["required_tags"] == ["info"]


def test_unknown_pin_is_infeasible_with_reason() -> None:
    comparisons = [
        comparison("t1", ts="2026-11-01T00:00:00+00:00"),
        comparison("h1", ts="2026-12-01T00:00:00+00:00"),
    ]
    result = backtest_selection(
        comparisons,
        cases=CASES,
        split_at="2026-12-01T00:00:00+00:00",
        pinned_ids=("nonexistent",),
    )
    assert result["feasible"] is False
    assert any(r["code"] == "unknown_pin" for r in result["reasons"])


def test_comparison_and_its_repeats_stay_on_one_side() -> None:
    """Repeats belong to their comparison; the split never divides them."""
    repeats = {
        "refund": {
            "reference": ["passed", "passed"],
            "candidate": ["failed", "passed"],
        }
    }
    comp = comparison(
        "t1",
        ts="2026-11-01T00:00:00+00:00",
        reference={"refund": "passed"},
        candidate={"refund": "failed"},
        repeats=repeats,
    )
    result = backtest_selection(
        [comp, comparison("h1", ts="2026-12-01T00:00:00+00:00")],
        cases=CASES,
        split_at="2026-12-01T00:00:00+00:00",
    )
    # The whole comparison (with its repeats) is on the training side.
    assert result["training"]["comparison_ids"] == ["t1"]
    assert result["heldout"]["comparison_ids"] == ["h1"]


def test_result_is_json_serializable() -> None:
    import json

    comparisons = [
        comparison(
            "t1",
            ts="2026-11-01T00:00:00+00:00",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
        ),
        comparison("h1", ts="2026-12-01T00:00:00+00:00"),
    ]
    result = backtest_selection(
        comparisons, cases=CASES, split_at="2026-12-01T00:00:00+00:00"
    )
    json.dumps(result)  # raises if anything is not JSON-able


def test_split_at_accepts_datetime() -> None:
    from datetime import UTC, datetime

    comparisons = [
        comparison("t1", ts="2026-11-01T00:00:00+00:00"),
        comparison("h1", ts="2026-12-01T00:00:00+00:00"),
    ]
    result = backtest_selection(
        comparisons,
        cases=CASES,
        split_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    assert result["training"]["comparison_ids"] == ["t1"]
    assert result["heldout"]["comparison_ids"] == ["h1"]


def test_unparseable_split_at_raises() -> None:
    with pytest.raises(ValueError):
        backtest_selection([], cases=CASES, split_at="not-a-date")
