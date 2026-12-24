"""End-to-end verification of the trajectory-comparison workflow (#127)."""

from __future__ import annotations

import copy
import json

import pytest

from nimbus.agentjobs.trajectory_verification import (
    EXPECTED,
    SENTINEL_SECRET,
    synthetic_scenario,
    verify_trajectory_workflow,
)

REQUIRED_CHECK_IDS = {
    "known_counts",
    "attach_trace",
    "invalid_attachment",
    "divergence",
    "recovery",
    "unknown_vs_zero",
    "filter",
    "swap",
    "export_redacted",
    "access_denied",
}


def test_scenario_shape_and_evidence_levels() -> None:
    scenario = synthetic_scenario()
    assert scenario["sentinel_secret"] == SENTINEL_SECRET
    assert scenario["native_attempt"]["evidence_level"] == "detailed"
    assert scenario["updraft_attempt"]["evidence_level"] == "step_summary"
    assert scenario["expected"] == EXPECTED
    assert set(EXPECTED) == {
        "left_events",
        "right_events",
        "right_steps",
        "first_divergence_index",
        "recovered_errors",
    }


def test_sentinel_appears_only_in_raw_trace_fields() -> None:
    scenario = synthetic_scenario()
    sentinel = scenario["sentinel_secret"]
    # Present in both raw trace payloads ...
    assert sentinel in json.dumps(scenario["left_trace"])
    assert sentinel in json.dumps(scenario["right_trace"])
    # ... and nowhere else in the scenario.
    for key in ("native_attempt", "updraft_attempt", "expected", "native_run", "updraft_job"):
        assert sentinel not in json.dumps(scenario[key]), key


def test_verify_passes_with_all_required_checks() -> None:
    result = verify_trajectory_workflow()
    assert result["ok"] is True
    ids = {check["id"] for check in result["checks"]}
    assert ids >= REQUIRED_CHECK_IDS
    assert all(check["ok"] for check in result["checks"])
    assert result["counts"]["checks_passed"] == result["counts"]["checks_total"]


def test_verify_output_never_contains_the_sentinel() -> None:
    scenario = synthetic_scenario()
    result = verify_trajectory_workflow(scenario)
    assert scenario["sentinel_secret"] not in json.dumps(result)


def test_unknown_vs_zero_detail_distinguishes_real_zero_from_unknown() -> None:
    result = verify_trajectory_workflow()
    detail = next(c["detail"] for c in result["checks"] if c["id"] == "unknown_vs_zero")
    assert "unknown" in detail
    assert "not zero" in detail
    assert "real zero" in detail


@pytest.mark.parametrize(
    "key",
    ["left_events", "right_events", "right_steps", "first_divergence_index", "recovered_errors"],
)
def test_tampered_expected_counts_fail(key: str) -> None:
    scenario = synthetic_scenario()
    scenario["expected"][key] = scenario["expected"][key] + 1
    result = verify_trajectory_workflow(scenario)
    assert result["ok"] is False
    assert any(not check["ok"] for check in result["checks"])
    # Even a failing result never leaks the sentinel.
    assert scenario["sentinel_secret"] not in json.dumps(result)


def test_verify_does_not_mutate_the_scenario() -> None:
    scenario = synthetic_scenario()
    before = copy.deepcopy(scenario)
    verify_trajectory_workflow(scenario)
    assert scenario == before


def test_verify_accepts_an_explicit_scenario() -> None:
    scenario = synthetic_scenario()
    assert verify_trajectory_workflow(scenario)["ok"] is True
    repeated = verify_trajectory_workflow(copy.deepcopy(scenario))
    assert repeated["counts"] == verify_trajectory_workflow(scenario)["counts"]
