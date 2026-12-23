"""Tests for #121: the deterministic optimizer-workflow fixture and its verification.

The expected totals, case ids and curve below are the disclosed constants from
the issue, asserted independently of the implementation: they are written out
here as literals, not derived from the module under test.
"""

from __future__ import annotations

import copy
import json

import pytest

from nimbus.evals.optimize_workflow_fixture import (
    EXPORT_KIND,
    build_optimizer_fixture,
    export_optimizer_selection,
    reopen_optimizer_export,
    verify_optimizer_workflow,
)

EXPECTED_TOTALS = {
    "selected_ids": ["alpha", "flaky", "protected"],
    "training_regressions": 2,
    "heldout_regressions": 1,
    "heldout_detected": 0,
    "heldout_missed": 1,
    "full_suite_cases": 5,
}

EXPECTED_CURVE = [
    # max_cases, selected_ids, feasible, training_detected, training_total,
    # heldout_detected, heldout_missed
    (0, ["protected"], False, 0, 2, 0, 1),
    (1, ["protected"], True, 0, 2, 0, 1),
    (2, ["alpha", "protected"], True, 1, 2, 0, 1),
    (3, ["alpha", "flaky", "protected"], True, 2, 2, 0, 1),
    (4, ["alpha", "flaky", "protected"], True, 2, 2, 0, 1),
    (5, ["alpha", "flaky", "protected"], True, 2, 2, 0, 1),
]


def test_fixture_cases_match_the_disclosed_table_in_order() -> None:
    fixture = build_optimizer_fixture()
    assert fixture["cases"] == [
        {"id": "alpha", "tags": ["core"], "cost_usd": 1.0, "runtime_s": 10},
        {"id": "beta", "tags": ["core"], "cost_usd": 1.0, "runtime_s": 10},
        {"id": "flaky", "tags": [], "cost_usd": 1.0, "runtime_s": 10},
        {"id": "protected", "tags": ["critical"], "cost_usd": 1.0, "runtime_s": 10},
        {"id": "holdout-unique", "tags": [], "cost_usd": 1.0, "runtime_s": 10},
    ]


def test_fixture_split_constraints_and_expected_are_exact() -> None:
    fixture = build_optimizer_fixture()
    assert fixture["split_at"] == "2026-12-05T00:00:00+00:00"
    assert fixture["constraints"] == {
        "max_cases": 3,
        "pinned_ids": ["protected"],
        "required_tags": ["critical"],
    }
    assert fixture["expected"] == EXPECTED_TOTALS


def test_fixture_comparisons_match_the_disclosed_table() -> None:
    fixture = build_optimizer_fixture()
    case_ids = [c["id"] for c in fixture["cases"]]
    comparisons = fixture["comparisons"]
    assert [c["id"] for c in comparisons] == ["train-1", "train-2", "train-3", "hold-1"]
    assert [c["ts"] for c in comparisons] == [
        "2026-12-01T00:00:00+00:00",
        "2026-12-02T00:00:00+00:00",
        "2026-12-03T00:00:00+00:00",
        "2026-12-10T00:00:00+00:00",
    ]
    failures = {
        "train-1": {"alpha", "beta"},
        "train-2": {"flaky"},
        "train-3": set(),
        "hold-1": {"holdout-unique"},
    }
    for comparison in comparisons:
        assert comparison["reference"] == {case_id: "passed" for case_id in case_ids}
        assert comparison["candidate"] == {
            case_id: ("failed" if case_id in failures[comparison["id"]] else "passed")
            for case_id in case_ids
        }


def test_only_train_1_carries_repeats() -> None:
    fixture = build_optimizer_fixture()
    by_id = {c["id"]: c for c in fixture["comparisons"]}
    assert by_id["train-1"]["repeats"] == {
        "flaky": {"reference": ["passed", "passed"], "candidate": ["passed", "failed"]}
    }
    for comparison_id in ("train-2", "train-3", "hold-1"):
        assert "repeats" not in by_id[comparison_id]


def test_repeated_calls_return_equal_but_fresh_dicts() -> None:
    first = build_optimizer_fixture()
    second = build_optimizer_fixture()
    assert first == second
    assert first is not second
    assert first["cases"] is not second["cases"]
    assert first["cases"][0] is not second["cases"][0]
    assert first["constraints"] is not second["constraints"]
    # Mutating a returned fixture does not affect later calls.
    first["cases"][0]["id"] = "mutated"
    first["comparisons"][0]["reference"]["alpha"] = "failed"
    first["constraints"]["pinned_ids"].append("mutated")
    assert build_optimizer_fixture() == second


def test_verify_totals_match_the_disclosed_constants() -> None:
    result = verify_optimizer_workflow()
    assert result["totals"] == EXPECTED_TOTALS
    assert result["expected"] == EXPECTED_TOTALS
    assert result["totals"] == result["expected"]


def test_verify_checks_are_exactly_the_seven_disclosed_booleans() -> None:
    checks = verify_optimizer_workflow()["checks"]
    assert checks == {
        "totals_match_expected": True,
        "redundant_pair_present": True,
        "flaky_present": True,
        "protected_tag_present": True,
        "holdout_unique_present": True,
        "constraints_feasible": True,
        "no_live_providers": True,
    }
    assert all(isinstance(value, bool) for value in checks.values())


def test_verify_curve_matches_the_disclosed_table() -> None:
    curve = verify_optimizer_workflow()["curve"]
    assert len(curve) == len(EXPECTED_CURVE)
    for point, (budget, selected, feasible, detected, total, held_detected, held_missed) in zip(
        curve, EXPECTED_CURVE, strict=True
    ):
        assert point == {
            "max_cases": budget,
            "selected_ids": selected,
            "feasible": feasible,
            "training_detected": detected,
            "training_total": total,
            "heldout_detected": held_detected,
            "heldout_missed": held_missed,
        }


def test_verify_missed_matches_the_disclosed_constants() -> None:
    assert verify_optimizer_workflow()["missed"] == {
        "training_regression_ids": [],
        "heldout_regression_ids": ["hold-1"],
        "missed_case_ids": ["holdout-unique"],
    }


def test_verify_infeasible_and_missing_data_examples() -> None:
    result = verify_optimizer_workflow()
    assert result["infeasible_example"] == {
        "max_cases": 0,
        "pinned_ids": ["protected"],
        "required_tags": ["critical"],
        "feasible": False,
        "reason": "pins_exceed_max_cases",
    }
    # Unknown cost is None, never 0 and never treated as free.
    assert result["missing_data_example"] == {
        "case_id": "alpha",
        "cost_usd": None,
        "reason": "unknown_cost",
    }


def test_verify_export_is_the_export_function_result() -> None:
    fixture = build_optimizer_fixture()
    result = verify_optimizer_workflow(fixture)
    assert result["export"] == export_optimizer_selection(fixture)


def test_verify_returns_json_serializable_data() -> None:
    result = verify_optimizer_workflow()
    assert json.loads(json.dumps(result)) == result


def test_verify_does_not_mutate_its_input() -> None:
    fixture = build_optimizer_fixture()
    snapshot = copy.deepcopy(fixture)
    verify_optimizer_workflow(fixture)
    assert fixture == snapshot


def test_verify_default_fixture_matches_the_built_fixture() -> None:
    assert verify_optimizer_workflow() == verify_optimizer_workflow(build_optimizer_fixture())


def test_export_has_exactly_the_disclosed_keys_and_values() -> None:
    export = export_optimizer_selection()
    assert set(export) == {"kind", "version", "selected_ids", "constraints", "split_at", "totals"}
    assert export["kind"] == "nimbus-optimizer-workflow-export"
    assert export["version"] == 1
    assert export["selected_ids"] == ["alpha", "flaky", "protected"]
    assert export["constraints"] == {
        "max_cases": 3,
        "pinned_ids": ["protected"],
        "required_tags": ["critical"],
    }
    assert export["split_at"] == "2026-12-05T00:00:00+00:00"
    assert export["totals"] == EXPECTED_TOTALS
    # JSON round-trip and no live-provider substrings.
    assert json.loads(json.dumps(export)) == export
    lowered = json.dumps(export).lower()
    for substring in (
        "http://",
        "https://",
        "api_key",
        "authorization",
        "password",
        "secret",
        "token",
    ):
        assert substring not in lowered


def test_export_does_not_mutate_its_input() -> None:
    fixture = build_optimizer_fixture()
    snapshot = copy.deepcopy(fixture)
    export_optimizer_selection(fixture)
    assert fixture == snapshot


def test_reopen_of_a_fresh_export_is_not_stale() -> None:
    fixture = build_optimizer_fixture()
    result = reopen_optimizer_export(export_optimizer_selection(fixture), fixture)
    assert result == {
        "stale": False,
        "reasons": [],
        "selected_ids": ["alpha", "flaky", "protected"],
        "refreshed_selected_ids": ["alpha", "flaky", "protected"],
        "missing_case_ids": [],
        "lost_required_tags": [],
    }


def test_reopen_reports_missing_cases_first() -> None:
    fixture = build_optimizer_fixture()
    export = export_optimizer_selection(fixture)
    export["selected_ids"] = ["alpha", "ghost", "protected"]
    result = reopen_optimizer_export(export, fixture)
    assert result["missing_case_ids"] == ["ghost"]
    assert result["stale"] is True
    assert result["reasons"][0] == "missing_cases"


def test_reopen_reports_lost_required_tags() -> None:
    fixture = build_optimizer_fixture()
    export = export_optimizer_selection(fixture)
    # Drop the pinned case that carries the required "critical" tag.
    export["selected_ids"] = ["alpha", "flaky"]
    result = reopen_optimizer_export(export, fixture)
    assert result["lost_required_tags"] == ["critical"]
    assert "lost_required_tags" in result["reasons"]
    assert result["stale"] is True


def test_reopen_reports_selection_changed_last() -> None:
    fixture = build_optimizer_fixture()
    export = export_optimizer_selection(fixture)
    export["selected_ids"] = ["alpha", "beta", "flaky", "protected"]
    result = reopen_optimizer_export(export, fixture)
    assert result["refreshed_selected_ids"] == ["alpha", "flaky", "protected"]
    assert result["reasons"] == ["selection_changed"]
    assert result["stale"] is True


def test_reopen_reason_codes_are_ordered() -> None:
    fixture = build_optimizer_fixture()
    export = export_optimizer_selection(fixture)
    export["selected_ids"] = ["ghost"]  # missing, loses "critical", and differs
    result = reopen_optimizer_export(export, fixture)
    assert result["reasons"] == ["missing_cases", "lost_required_tags", "selection_changed"]
    assert result["stale"] is True


def test_reopen_echoes_the_export_selected_ids_unchanged() -> None:
    fixture = build_optimizer_fixture()
    export = export_optimizer_selection(fixture)
    export["selected_ids"] = ["protected", "alpha"]  # deliberately unsorted
    result = reopen_optimizer_export(export, fixture)
    assert result["selected_ids"] == ["protected", "alpha"]


@pytest.mark.parametrize(
    "export",
    [
        None,
        [],
        "not-a-dict",
        42,
        {},
        {"kind": "other", "version": 1, "selected_ids": []},
        {"kind": EXPORT_KIND, "version": 2, "selected_ids": []},
        {"kind": EXPORT_KIND, "version": 1},
        {"kind": EXPORT_KIND, "version": 1, "selected_ids": "alpha"},
        {"kind": EXPORT_KIND, "version": 1, "selected_ids": ["alpha", 7]},
        {"kind": EXPORT_KIND, "version": 1, "selected_ids": None},
    ],
)
def test_reopen_rejects_malformed_exports(export) -> None:
    with pytest.raises(ValueError):
        reopen_optimizer_export(export)


def test_reopen_does_not_mutate_its_inputs() -> None:
    fixture = build_optimizer_fixture()
    export = export_optimizer_selection(fixture)
    fixture_snapshot = copy.deepcopy(fixture)
    export_snapshot = copy.deepcopy(export)
    reopen_optimizer_export(export, fixture)
    assert fixture == fixture_snapshot
    assert export == export_snapshot


def test_reopen_default_fixture_is_the_built_fixture() -> None:
    export = export_optimizer_selection()
    assert reopen_optimizer_export(export) == reopen_optimizer_export(
        export, build_optimizer_fixture()
    )


def test_a_comparison_exactly_at_split_at_is_held_out() -> None:
    fixture = build_optimizer_fixture()
    at_split = {
        "id": "edge-1",
        "ts": fixture["split_at"],
        "reference": {c["id"]: "passed" for c in fixture["cases"]},
        "candidate": {
            c["id"]: ("failed" if c["id"] == "beta" else "passed") for c in fixture["cases"]
        },
    }
    fixture["comparisons"].append(at_split)
    result = verify_optimizer_workflow(fixture)
    # The new comparison is held-out (ts >= split_at), so training is unchanged
    # and the held-out regression count grows by one, missed by the selection.
    assert result["totals"]["training_regressions"] == 2
    assert result["totals"]["heldout_regressions"] == 2
    assert result["totals"]["heldout_missed"] == 2
    assert "edge-1" in result["missed"]["heldout_regression_ids"]
    assert "beta" in result["missed"]["missed_case_ids"]


def test_missing_entries_never_catch() -> None:
    fixture = build_optimizer_fixture()
    sparse = {
        "id": "sparse-1",
        "ts": "2026-12-04T00:00:00+00:00",
        "reference": {"alpha": "passed"},
        "candidate": {"beta": "failed"},
    }
    fixture["comparisons"].append(sparse)
    result = verify_optimizer_workflow(fixture)
    # alpha has no candidate entry and beta has no reference entry: no catch,
    # so the comparison is not a regression and totals are unchanged.
    assert result["totals"]["training_regressions"] == 2
    assert result["totals"] == EXPECTED_TOTALS


def test_held_out_data_never_influences_selection() -> None:
    fixture = build_optimizer_fixture()
    # A held-out comparison that only an unselected case catches must not pull
    # that case into the selection.
    fixture["comparisons"].append(
        {
            "id": "hold-2",
            "ts": "2026-12-11T00:00:00+00:00",
            "reference": {c["id"]: "passed" for c in fixture["cases"]},
            "candidate": {
                c["id"]: ("failed" if c["id"] == "holdout-unique" else "passed")
                for c in fixture["cases"]
            },
        }
    )
    result = verify_optimizer_workflow(fixture)
    assert result["totals"]["selected_ids"] == ["alpha", "flaky", "protected"]
    assert result["totals"]["heldout_regressions"] == 2
    assert result["totals"]["heldout_detected"] == 0
    assert result["totals"]["heldout_missed"] == 2


def test_selection_stops_at_zero_gain_instead_of_padding() -> None:
    # Budgets 4 and 5 select the same three cases as budget 3: beta and
    # holdout-unique add no new training detection, so the budget is not filled.
    curve = verify_optimizer_workflow()["curve"]
    by_budget = {point["max_cases"]: point for point in curve}
    assert by_budget[4]["selected_ids"] == by_budget[3]["selected_ids"]
    assert by_budget[5]["selected_ids"] == by_budget[3]["selected_ids"]


def test_a_pin_outside_the_cases_is_kept_but_infeasible() -> None:
    fixture = build_optimizer_fixture()
    fixture["constraints"]["pinned_ids"] = ["protected", "ghost"]
    result = verify_optimizer_workflow(fixture)
    assert "ghost" in result["totals"]["selected_ids"]
    assert result["checks"]["constraints_feasible"] is False
    assert result["checks"]["totals_match_expected"] is False


def test_an_uncovered_required_tag_is_infeasible() -> None:
    fixture = build_optimizer_fixture()
    fixture["constraints"]["required_tags"] = ["critical", "nonexistent"]
    result = verify_optimizer_workflow(fixture)
    assert result["checks"]["constraints_feasible"] is False
    # required_tags never adds cases: the selection itself is unchanged.
    assert result["totals"]["selected_ids"] == ["alpha", "flaky", "protected"]


# --------------------------------------------------------------------------- #
# HTTP routes (the server half of the browser walkthrough)
# --------------------------------------------------------------------------- #


async def test_optimize_workflow_route_returns_the_verification(client) -> None:
    response = await client.get("/api/v1/evaluations/optimize-workflow")
    assert response.status_code == 200
    body = response.json()
    assert body["totals"] == EXPECTED_TOTALS
    assert all(body["checks"].values())
    assert body["missed"] == {
        "training_regression_ids": [],
        "heldout_regression_ids": ["hold-1"],
        "missed_case_ids": ["holdout-unique"],
    }
    assert body["export"]["kind"] == "nimbus-optimizer-workflow-export"


async def test_optimize_workflow_reopen_route_round_trips_a_fresh_export(client) -> None:
    verification = (await client.get("/api/v1/evaluations/optimize-workflow")).json()
    response = await client.post(
        "/api/v1/evaluations/optimize-workflow/reopen", json=verification["export"]
    )
    assert response.status_code == 200
    assert response.json() == {
        "stale": False,
        "reasons": [],
        "selected_ids": ["alpha", "flaky", "protected"],
        "refreshed_selected_ids": ["alpha", "flaky", "protected"],
        "missing_case_ids": [],
        "lost_required_tags": [],
    }


async def test_optimize_workflow_reopen_route_rejects_a_malformed_export(client) -> None:
    response = await client.post(
        "/api/v1/evaluations/optimize-workflow/reopen", json={"kind": "nope"}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "malformed_optimize_export"
