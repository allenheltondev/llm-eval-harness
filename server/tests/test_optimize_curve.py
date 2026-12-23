"""Tests for #119: savings curve, shortlist adjustment, stale-response gate."""

import json

from nimbus.evals.optimize_curve import (
    FULL_SUITE_LABEL,
    accept_curve_response,
    adjust_shortlist,
    build_savings_curve,
)

SPLIT = "2024-01-15"

CASES = [
    {"id": "a", "tags": ["tag1"], "cost_usd": 1.0, "runtime_s": 10},
    {"id": "b", "tags": ["tag2"], "cost_usd": 2.0, "runtime_s": 20},
    {"id": "c", "tags": ["tag1"], "cost_usd": 3.0, "runtime_s": 30},
]


def _comp(cid, ts, candidate, reference=None, **extra):
    reference = reference or {c["id"]: "passed" for c in CASES}
    return {
        "id": cid,
        "ts": ts,
        "reference": reference,
        "candidate": candidate,
        **extra,
    }


def _comparisons():
    return [
        # Training: a catches t1, b catches t2, c catches nothing.
        _comp("t1", "2024-01-01", {"a": "failed", "b": "passed", "c": "passed"}),
        _comp("t2", "2024-01-02", {"a": "passed", "b": "failed", "c": "passed"}),
        # Held out: h1 is caught by a and c, h2 by b, h3 is no regression.
        _comp("h1", "2024-02-01", {"a": "failed", "b": "passed", "c": "failed"}),
        _comp("h2", "2024-02-02", {"a": "passed", "b": "failed", "c": "passed"}),
        _comp("h3", "2024-02-03", {"a": "passed", "b": "passed", "c": "passed"}),
    ]


def _curve(**overrides):
    args = {
        "cases": CASES,
        "split_at": SPLIT,
        "budgets": [{"label": "one", "max_cases": 1}, {"label": "all", "max_cases": 3}],
    }
    args.update(overrides)
    return build_savings_curve(_comparisons(), **args)


def _point(curve, label):
    return next(p for p in curve["points"] if p["label"] == label)


def test_build_savings_curve_returns_contract_keys():
    curve = _curve()
    for key in (
        "split_at",
        "training",
        "heldout",
        "points",
        "table",
        "request_id",
        "constraints",
        "validation_label",
        "is_independent_validation",
        "exclusions",
    ):
        assert key in curve, key
    assert curve["split_at"] == SPLIT
    assert curve["is_independent_validation"] is False
    # Pure and JSON-able.
    json.dumps(curve)


def test_same_split_for_every_point_and_selection_uses_training_alone():
    curve = _curve()
    assert curve["training"]["comparison_ids"] == ["t1", "t2"]
    assert curve["heldout"]["comparison_ids"] == ["h1", "h2", "h3"]
    # c catches the held-out regression h1 but nothing in training, so
    # training-only selection never picks it even when the budget allows.
    assert _point(curve, "all")["selected_ids"] == ["a", "b"]
    assert "c" not in _point(curve, "all")["selected_ids"]


def test_full_suite_point_is_always_included():
    curve = _curve(budgets=[])
    assert [p["label"] for p in curve["points"]] == [FULL_SUITE_LABEL]
    full = curve["points"][0]
    assert full["selected_ids"] == ["a", "b", "c"]
    assert full["case_count"] == 3
    assert full["feasible"] is True
    assert full["cost_usd"] == 6.0
    assert full["runtime_s"] == 60
    # Every case selected, so every held-out regression is detected.
    assert full["detection"] == {"detected": 2, "total": 2, "rate": 1.0}
    assert full["missed_regression_ids"] == []
    assert full["missed_case_ids"] == []


def test_point_metrics_and_missed_cases():
    curve = _curve()
    one = _point(curve, "one")
    assert one["feasible"] is True
    assert one["selected_ids"] == ["a"]
    assert one["case_count"] == 1
    assert one["cost_usd"] == 1.0
    assert one["runtime_s"] == 10
    # h1 is caught by selected a; h2 (caught only by b) is missed.
    assert one["detection"] == {"detected": 1, "total": 2, "rate": 0.5}
    assert one["missed_regression_ids"] == ["h2"]
    assert one["missed_case_ids"] == ["b"]


def test_infeasible_points_are_marked_with_reasons_and_never_dropped():
    curve = _curve(required_tags=["no-such-tag"])
    assert len(curve["points"]) == 3  # two budgets + full suite, none dropped
    for label in ("one", "all"):
        point = _point(curve, label)
        assert point["feasible"] is False
        assert point["reasons"]
        assert point["selected_ids"] == []
    # The full-suite baseline selects every case, so it stays feasible.
    assert _point(curve, FULL_SUITE_LABEL)["feasible"] is True
    # Infeasible points still appear in the table.
    assert [row["label"] for row in curve["table"]] == [
        p["label"] for p in curve["points"]
    ]


def test_table_agrees_with_points_exactly():
    curve = _curve()
    assert len(curve["table"]) == len(curve["points"])
    for row, point in zip(curve["table"], curve["points"], strict=True):
        assert row["label"] == point["label"]
        assert row["feasible"] == point["feasible"]
        assert row["case_count"] == point["case_count"]
        assert row["cost_usd"] == point["cost_usd"]
        assert row["runtime_s"] == point["runtime_s"]
        assert row["detection"] == point["detection"]
        assert row["detection_rate"] == point["detection"]["rate"]
        assert row["selected_ids"] == point["selected_ids"]
        assert row["missed_regression_ids"] == point["missed_regression_ids"]
        assert row["missed_case_ids"] == point["missed_case_ids"]


def test_tuned_on_heldout_is_labelled_as_exploratory_not_independent():
    plain = _curve()
    tuned = _curve(tuned_on_heldout=True)
    assert "exploratory" not in plain["validation_label"].lower()
    assert "exploratory" in tuned["validation_label"].lower()
    assert "held-out" in tuned["validation_label"].lower()
    assert "not independent validation" in tuned["validation_label"].lower()
    assert tuned["is_independent_validation"] is False
    assert plain["is_independent_validation"] is False


def test_restricted_comparisons_are_excluded_for_other_viewers():
    comparisons = _comparisons() + [
        _comp("h4", "2024-02-04", {"a": "failed", "b": "passed", "c": "passed"},
              config={"user": "alice"}),
    ]
    curve = build_savings_curve(
        comparisons, cases=CASES, split_at=SPLIT, budgets=[], viewer_user="bob"
    )
    assert "h4" not in curve["heldout"]["comparison_ids"]
    assert any(e["reason"] == "restricted" for e in curve["exclusions"])
    # The same history is visible to its owner.
    own = build_savings_curve(
        comparisons, cases=CASES, split_at=SPLIT, budgets=[], viewer_user="alice"
    )
    assert "h4" in own["heldout"]["comparison_ids"]


def test_adjust_shortlist_recomputes_with_changed_pins_and_preserves_constraints():
    result = adjust_shortlist(
        _comparisons(),
        cases=CASES,
        split_at=SPLIT,
        budget={"label": "one", "max_cases": 1},
        pinned_ids=["b"],
        required_tags=["tag2"],
        request_id=7,
    )
    point = result["point"]
    # The pin is honoured; the case budget still binds (a cannot be added).
    assert point["selected_ids"] == ["b"]
    assert point["feasible"] is True
    # Constraints are echoed: budget, required tags and split preserved.
    assert result["constraints"]["pinned_ids"] == ["b"]
    assert result["constraints"]["required_tags"] == ["tag2"]
    assert result["constraints"]["budget"]["max_cases"] == 1
    assert result["constraints"]["split_at"] == SPLIT
    assert result["split_at"] == SPLIT
    assert result["request_id"] == 7
    assert result["stale"] is False
    assert result["is_independent_validation"] is False
    # b catches h2 but not h1 (caught by a and c).
    assert point["detection"] == {"detected": 1, "total": 2, "rate": 0.5}
    assert point["missed_regression_ids"] == ["h1"]
    assert point["missed_case_ids"] == ["a", "c"]
    json.dumps(result)


def test_adjust_shortlist_flags_stale_request_ids():
    def _adjust(request_id, latest_request_id):
        return adjust_shortlist(
            _comparisons(),
            cases=CASES,
            split_at=SPLIT,
            budget={"label": "one", "max_cases": 1},
            request_id=request_id,
            latest_request_id=latest_request_id,
        )

    assert _adjust(1, 2)["stale"] is True
    assert _adjust(2, 2)["stale"] is False
    assert _adjust(3, 2)["stale"] is False
    assert _adjust(1, None)["stale"] is False


def test_accept_curve_response_refuses_stale_and_accepts_fresh():
    assert accept_curve_response({"request_id": 1}, latest_request_id=2) == {
        "accepted": False,
        "reason": "stale_response",
    }
    assert accept_curve_response({"request_id": 2}, latest_request_id=2) == {
        "accepted": True
    }
    assert accept_curve_response({"request_id": 3}, latest_request_id=2) == {
        "accepted": True
    }
    # A real curve response flows through the gate.
    curve = _curve(request_id=5)
    assert accept_curve_response(curve, latest_request_id=5) == {"accepted": True}
    assert accept_curve_response(curve, latest_request_id=6) == {
        "accepted": False,
        "reason": "stale_response",
    }
