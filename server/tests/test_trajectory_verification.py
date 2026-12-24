"""Trajectory comparison verified end to end on synthetic data (#127)."""

from __future__ import annotations

import copy
import json

from nimbus.agentjobs.trajectory_verification import (
    synthetic_scenario,
    verify_trajectory_workflow,
)

REQUIRED = {"known_counts", "attach_trace", "invalid_attachment", "divergence", "recovery",
            "unknown_vs_zero", "filter", "swap", "export_redacted", "access_denied"}


def test_workflow_passes_with_known_counts() -> None:
    scenario = synthetic_scenario()
    result = verify_trajectory_workflow(scenario)
    assert result["ok"], result["checks"]
    assert {c["id"] for c in result["checks"]} >= REQUIRED
    assert result["counts"] == {**scenario["expected"]}
    assert scenario["native_attempt"]["evidence_level"] == "detailed"
    assert scenario["updraft_attempt"]["evidence_level"] == "step_summary"


def test_default_scenario_is_used() -> None:
    assert verify_trajectory_workflow()["ok"]


def test_sentinel_only_in_raw_fields_and_never_in_output() -> None:
    scenario = synthetic_scenario()
    result = verify_trajectory_workflow(scenario)
    assert scenario["sentinel_secret"] not in json.dumps(result)
    for event in scenario["left_trace"]["events"]:
        assert scenario["sentinel_secret"] in json.dumps(
            {k: event[k] for k in ("raw", "input", "output")})
        assert scenario["sentinel_secret"] not in event["summary"]


def test_tampered_expected_counts_fail() -> None:
    for key in ("left_events", "right_events", "right_steps",
                "first_divergence_index", "recovered_errors"):
        scenario = synthetic_scenario()
        scenario["expected"][key] += 1
        assert not verify_trajectory_workflow(scenario)["ok"], key


def test_does_not_mutate_scenario() -> None:
    scenario = synthetic_scenario()
    before = copy.deepcopy(scenario)
    verify_trajectory_workflow(scenario)
    assert scenario == before


def test_unknown_detail_distinguishes_zero() -> None:
    check = next(c for c in verify_trajectory_workflow()["checks"]
                 if c["id"] == "unknown_vs_zero")
    assert "real zero" in check["detail"] and "unknown" in check["detail"]
