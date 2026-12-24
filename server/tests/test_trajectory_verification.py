import copy
import json

from nimbus.agentjobs.trajectory_verification import (
    synthetic_scenario,
    verify_trajectory_workflow,
)

REQUIRED = {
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


def test_scenario_shape():
    s = synthetic_scenario()
    assert s["native_attempt"]["evidence_level"] == "detailed"
    assert s["updraft_attempt"]["evidence_level"] == "step_summary"
    assert s["sentinel_secret"] in json.dumps(s["left_trace"])
    assert s["sentinel_secret"] not in json.dumps(s["native_attempt"])
    assert s["sentinel_secret"] not in json.dumps(s["updraft_attempt"])


def test_workflow_passes_without_leaking():
    result = verify_trajectory_workflow()
    failed = [c for c in result["checks"] if not c["ok"]]
    assert result["ok"], failed
    assert {c["id"] for c in result["checks"]} >= REQUIRED
    assert synthetic_scenario()["sentinel_secret"] not in json.dumps(result)
    assert result["counts"]["first_divergence_index"] == 1


def test_tampered_expected_counts_fail():
    for key in (
        "left_events",
        "right_events",
        "right_steps",
        "first_divergence_index",
        "recovered_errors",
    ):
        scenario = synthetic_scenario()
        scenario["expected"][key] += 1
        result = verify_trajectory_workflow(scenario)
        assert not result["ok"], key
        assert not next(c for c in result["checks"] if c["id"] == "known_counts")["ok"]


def test_unknown_is_distinguished_from_zero():
    detail = next(
        c for c in verify_trajectory_workflow()["checks"] if c["id"] == "unknown_vs_zero"
    )["detail"]
    assert "unavailable" in detail and "real zero" in detail


def test_scenario_is_not_mutated():
    s = synthetic_scenario()
    before = copy.deepcopy(s)
    verify_trajectory_workflow(s)
    assert s == before
