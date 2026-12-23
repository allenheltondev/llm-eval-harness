"""Reference tests for #121 (separate from hidden tests).

Asserts the disclosed constants from the issue independently of the
implementation: specific totals, case ids, curve points and reason codes.
"""

from __future__ import annotations

import copy
import json

import pytest

from nimbus.evals.optimize_workflow_fixture import (
    EXPORT_KIND,
    EXPORT_VERSION,
    build_optimizer_fixture,
    export_optimizer_selection,
    reopen_optimizer_export,
    verify_optimizer_workflow,
)

# Disclosed constants from the issue, written out independently of the module.
EXPECTED_TOTALS = {
    "selected_ids": ["alpha", "flaky", "protected"],
    "training_regressions": 2,
    "heldout_regressions": 1,
    "heldout_detected": 0,
    "heldout_missed": 1,
    "full_suite_cases": 5,
}

EXPECTED_CURVE = [
    # (max_cases, selected_ids, feasible, training_detected, training_total,
    #  heldout_detected, heldout_missed)
    (0, ["protected"], False, 0, 2, 0, 1),
    (1, ["protected"], True, 0, 2, 0, 1),
    (2, ["alpha", "protected"], True, 1, 2, 0, 1),
    (3, ["alpha", "flaky", "protected"], True, 2, 2, 0, 1),
    (4, ["alpha", "flaky", "protected"], True, 2, 2, 0, 1),
    (5, ["alpha", "flaky", "protected"], True, 2, 2, 0, 1),
]

EXPECTED_MISSED = {
    "training_regression_ids": [],
    "heldout_regression_ids": ["hold-1"],
    "missed_case_ids": ["holdout-unique"],
}

EXPECTED_INFEASIBLE = {
    "max_cases": 0,
    "pinned_ids": ["protected"],
    "required_tags": ["critical"],
    "feasible": False,
    "reason": "pins_exceed_max_cases",
}

EXPECTED_MISSING_DATA = {"case_id": "alpha", "cost_usd": None, "reason": "unknown_cost"}

EXPECTED_CHECKS = {
    "totals_match_expected": True,
    "redundant_pair_present": True,
    "flaky_present": True,
    "protected_tag_present": True,
    "holdout_unique_present": True,
    "constraints_feasible": True,
    "no_live_providers": True,
}


def test_fixture_shape_and_disclosed_constants() -> None:
    fixture = build_optimizer_fixture()
    assert [c["id"] for c in fixture["cases"]] == [
        "alpha",
        "beta",
        "flaky",
        "protected",
        "holdout-unique",
    ]
    assert fixture["cases"][0] == {
        "id": "alpha",
        "tags": ["core"],
        "cost_usd": 1.0,
        "runtime_s": 10,
    }
    assert fixture["cases"][3]["tags"] == ["critical"]
    assert fixture["split_at"] == "2026-12-05T00:00:00+00:00"
    assert fixture["constraints"] == {
        "max_cases": 3,
        "pinned_ids": ["protected"],
        "required_tags": ["critical"],
    }
    assert [c["id"] for c in fixture["comparisons"]] == [
        "train-1",
        "train-2",
        "train-3",
        "hold-1",
    ]
    # Only train-1 carries repeats, with exactly the disclosed entry.
    assert "repeats" not in fixture["comparisons"][1]
    assert "repeats" not in fixture["comparisons"][2]
    assert "repeats" not in fixture["comparisons"][3]
    assert fixture["comparisons"][0]["repeats"] == {
        "flaky": {"reference": ["passed", "passed"], "candidate": ["passed", "failed"]}
    }
    # train-1 candidate failures are alpha and beta; reference is all passed.
    train1 = fixture["comparisons"][0]
    assert train1["candidate"]["alpha"] == "failed"
    assert train1["candidate"]["beta"] == "failed"
    assert train1["candidate"]["flaky"] == "passed"
    assert all(v == "passed" for v in train1["reference"].values())
    assert fixture["expected"] == EXPECTED_TOTALS


def test_repeated_calls_return_equal_but_fresh_dicts() -> None:
    first = build_optimizer_fixture()
    second = build_optimizer_fixture()
    assert first == second
    assert first is not second
    first["cases"][0]["id"] = "mutated"
    first["constraints"]["pinned_ids"].append("mutated")
    assert build_optimizer_fixture() == second


def test_verify_totals_match_expected_and_all_checks_pass() -> None:
    result = verify_optimizer_workflow()
    assert result["totals"] == EXPECTED_TOTALS
    assert result["expected"] == EXPECTED_TOTALS
    assert result["checks"] == EXPECTED_CHECKS
    assert all(result["checks"].values())


def test_verify_curve_matches_disclosed_table() -> None:
    result = verify_optimizer_workflow()
    curve = result["curve"]
    assert len(curve) == len(EXPECTED_CURVE)
    for point, expected in zip(curve, EXPECTED_CURVE, strict=True):
        budget, selected, feasible, train_det, train_total, held_det, held_missed = expected
        assert set(point.keys()) == {
            "max_cases",
            "selected_ids",
            "feasible",
            "training_detected",
            "training_total",
            "heldout_detected",
            "heldout_missed",
        }
        assert point["max_cases"] == budget
        assert point["selected_ids"] == selected
        assert point["feasible"] is feasible
        assert point["training_detected"] == train_det
        assert point["training_total"] == train_total
        assert point["heldout_detected"] == held_det
        assert point["heldout_missed"] == held_missed


def test_verify_missed_infeasible_and_missing_data() -> None:
    result = verify_optimizer_workflow()
    assert result["missed"] == EXPECTED_MISSED
    assert result["infeasible_example"] == EXPECTED_INFEASIBLE
    assert result["missing_data_example"] == EXPECTED_MISSING_DATA


def test_verify_export_is_identical_to_export_function() -> None:
    result = verify_optimizer_workflow()
    assert result["export"] == export_optimizer_selection()
    assert result["export"] == export_optimizer_selection(build_optimizer_fixture())


def test_verify_is_json_serializable() -> None:
    json.dumps(verify_optimizer_workflow())


def test_verify_does_not_mutate_its_input() -> None:
    fixture = build_optimizer_fixture()
    snapshot = copy.deepcopy(fixture)
    verify_optimizer_workflow(fixture)
    assert fixture == snapshot


def test_export_shape_and_constants() -> None:
    export = export_optimizer_selection()
    assert set(export.keys()) == {
        "kind",
        "version",
        "selected_ids",
        "constraints",
        "split_at",
        "totals",
    }
    assert export["kind"] == EXPORT_KIND == "nimbus-optimizer-workflow-export"
    assert export["version"] == EXPORT_VERSION == 1
    assert export["selected_ids"] == ["alpha", "flaky", "protected"]
    assert export["constraints"] == {
        "max_cases": 3,
        "pinned_ids": ["protected"],
        "required_tags": ["critical"],
    }
    assert export["split_at"] == "2026-12-05T00:00:00+00:00"
    assert export["totals"] == EXPECTED_TOTALS
    json.dumps(export)


def test_export_does_not_mutate_its_input() -> None:
    fixture = build_optimizer_fixture()
    snapshot = copy.deepcopy(fixture)
    export_optimizer_selection(fixture)
    assert fixture == snapshot


def test_reopen_round_trip_is_not_stale() -> None:
    export = export_optimizer_selection()
    reopened = reopen_optimizer_export(export)
    assert set(reopened.keys()) == {
        "stale",
        "reasons",
        "selected_ids",
        "refreshed_selected_ids",
        "missing_case_ids",
        "lost_required_tags",
    }
    assert reopened["stale"] is False
    assert reopened["reasons"] == []
    assert reopened["selected_ids"] == ["alpha", "flaky", "protected"]
    assert reopened["refreshed_selected_ids"] == ["alpha", "flaky", "protected"]
    assert reopened["missing_case_ids"] == []
    assert reopened["lost_required_tags"] == []


def test_reopen_detects_missing_cases() -> None:
    export = export_optimizer_selection()
    export["selected_ids"] = ["alpha", "flaky", "protected", "ghost"]
    reopened = reopen_optimizer_export(export)
    assert reopened["stale"] is True
    assert reopened["missing_case_ids"] == ["ghost"]
    assert reopened["reasons"][0] == "missing_cases"


def test_reopen_detects_lost_required_tags() -> None:
    export = export_optimizer_selection()
    # alpha+beta carry only "core"; nothing covers "critical".
    export["selected_ids"] = ["alpha", "beta"]
    reopened = reopen_optimizer_export(export)
    assert reopened["stale"] is True
    assert reopened["lost_required_tags"] == ["critical"]
    assert "lost_required_tags" in reopened["reasons"]


def test_reopen_detects_selection_changed() -> None:
    export = export_optimizer_selection()
    fixture = build_optimizer_fixture()
    fixture["constraints"]["max_cases"] = 1  # refreshed selection becomes ["protected"]
    reopened = reopen_optimizer_export(export, fixture)
    assert reopened["stale"] is True
    assert reopened["refreshed_selected_ids"] == ["protected"]
    assert "selection_changed" in reopened["reasons"]


def test_reopen_reason_ordering() -> None:
    export = export_optimizer_selection()
    export["selected_ids"] = ["alpha", "ghost"]
    fixture = build_optimizer_fixture()
    fixture["constraints"]["max_cases"] = 1
    reopened = reopen_optimizer_export(export, fixture)
    assert reopened["reasons"] == [
        "missing_cases",
        "lost_required_tags",
        "selection_changed",
    ]


def test_reopen_does_not_mutate_its_inputs() -> None:
    export = export_optimizer_selection()
    fixture = build_optimizer_fixture()
    export_snapshot = copy.deepcopy(export)
    fixture_snapshot = copy.deepcopy(fixture)
    reopen_optimizer_export(export, fixture)
    assert export == export_snapshot
    assert fixture == fixture_snapshot


@pytest.mark.parametrize(
    "bad_export",
    [
        "not a dict",
        ["not", "a", "dict"],
        None,
        {"kind": "wrong", "version": 1, "selected_ids": []},
        {"kind": EXPORT_KIND, "version": 2, "selected_ids": []},
        {"kind": EXPORT_KIND, "version": 1},
        {"kind": EXPORT_KIND, "version": 1, "selected_ids": "notalist"},
        {"kind": EXPORT_KIND, "version": 1, "selected_ids": [1, 2]},
        {"kind": EXPORT_KIND, "version": 1, "selected_ids": None},
    ],
)
def test_reopen_rejects_malformed_exports(bad_export) -> None:
    with pytest.raises(ValueError):
        reopen_optimizer_export(bad_export)


def test_no_live_provider_substrings_in_fixture_or_export() -> None:
    forbidden = ("http://", "https://", "api_key", "authorization", "password", "secret", "token")
    fixture_json = json.dumps(build_optimizer_fixture()).lower()
    export_json = json.dumps(export_optimizer_selection()).lower()
    for substring in forbidden:
        assert substring not in fixture_json
        assert substring not in export_json
