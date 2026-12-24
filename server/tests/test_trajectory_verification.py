"""End-to-end verification of the trajectory-comparison workflow (#127).

Pure tests: no fixtures, no live services. The scenario's sentinel must
appear in the raw payloads but never in a verification report, and tampering
with the declared expected counts must fail the run.
"""

from __future__ import annotations

import copy
import json

from nimbus.agentjobs.trajectory import normalize_native_run, normalize_updraft_job
from nimbus.agentjobs.trajectory_verification import (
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

COUNT_KEYS = (
    "left_events",
    "right_events",
    "right_steps",
    "first_divergence_index",
    "recovered_errors",
)


def test_scenario_shape_and_known_counts() -> None:
    scenario = synthetic_scenario()
    for key in (
        "sentinel_secret",
        "native_attempt",
        "updraft_attempt",
        "left_trace",
        "right_trace",
        "expected",
    ):
        assert key in scenario
    expected = scenario["expected"]
    assert expected["left_events"] == len(scenario["left_trace"]["events"])
    assert expected["right_events"] == len(scenario["right_trace"]["events"])
    assert expected["right_steps"] == len(scenario["updraft_attempt"]["steps"])
    assert normalize_native_run(scenario["native_attempt"])["evidence_level"] == "detailed"
    assert (
        normalize_updraft_job(scenario["updraft_attempt"])["evidence_level"]
        == "step_summary"
    )
    # The sentinel is planted in the raw payloads (transcript input/output and
    # raw trace fields) so the redaction checks are non-vacuous.
    assert scenario["sentinel_secret"] == SENTINEL_SECRET
    assert SENTINEL_SECRET in json.dumps(scenario["native_attempt"])
    assert SENTINEL_SECRET in json.dumps(scenario["left_trace"])
    assert SENTINEL_SECRET in json.dumps(scenario["right_trace"])


def test_verify_passes_end_to_end() -> None:
    scenario = synthetic_scenario()
    result = verify_trajectory_workflow(scenario)
    assert result["ok"] is True
    ids = {check["id"] for check in result["checks"]}
    assert ids >= REQUIRED_CHECK_IDS
    assert all(check["ok"] for check in result["checks"])
    for key in COUNT_KEYS:
        assert result["counts"][key] == scenario["expected"][key]
    assert result["counts"]["checks_passed"] == result["counts"]["checks_total"]
    # The sentinel never appears in the output.
    assert SENTINEL_SECRET not in json.dumps(result)


def test_verify_defaults_to_the_synthetic_scenario() -> None:
    assert verify_trajectory_workflow()["ok"] is True
    assert verify_trajectory_workflow(synthetic_scenario())["ok"] is True


def test_tampered_expected_counts_fail() -> None:
    scenario = synthetic_scenario()
    for key in COUNT_KEYS:
        tampered = copy.deepcopy(scenario)
        tampered["expected"][key] = tampered["expected"][key] + 1
        result = verify_trajectory_workflow(tampered)
        assert result["ok"] is False, key
        failed = {check["id"] for check in result["checks"] if not check["ok"]}
        assert "known_counts" in failed, key
        assert SENTINEL_SECRET not in json.dumps(result), key


def test_tampered_expected_cannot_leak_the_sentinel() -> None:
    scenario = synthetic_scenario()
    scenario["expected"]["left_events"] = SENTINEL_SECRET
    result = verify_trajectory_workflow(scenario)
    assert result["ok"] is False
    assert SENTINEL_SECRET not in json.dumps(result)


def test_unknown_vs_zero_detail_distinguishes_zero_from_unknown() -> None:
    result = verify_trajectory_workflow()
    check = next(c for c in result["checks"] if c["id"] == "unknown_vs_zero")
    assert check["ok"] is True
    detail = check["detail"]
    assert "zero" in detail
    assert "unknown" in detail
    assert "unavailable" in detail


def test_incomplete_scenario_fails() -> None:
    scenario = synthetic_scenario()
    del scenario["expected"]
    result = verify_trajectory_workflow(scenario)
    assert result["ok"] is False
    ids = {check["id"] for check in result["checks"]}
    assert "scenario_incomplete" in ids
    assert SENTINEL_SECRET not in json.dumps(result)
