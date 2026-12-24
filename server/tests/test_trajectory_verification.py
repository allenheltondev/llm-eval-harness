import copy
import json

from nimbus.agentjobs.trajectory_verification import (
    synthetic_scenario,
    verify_trajectory_workflow,
)

IDS = {"known_counts", "attach_trace", "invalid_attachment", "divergence", "recovery",
       "unknown_vs_zero", "filter", "swap", "export_redacted", "access_denied"}


def test_workflow_passes_and_never_leaks_the_sentinel():
    result = verify_trajectory_workflow()
    assert result["ok"], result
    assert {c["id"] for c in result["checks"]} >= IDS
    assert synthetic_scenario()["sentinel_secret"] not in json.dumps(result)


def test_scenario_shape():
    s = synthetic_scenario()
    assert s["native_attempt"]["evidence_level"] == "detailed"
    assert s["updraft_attempt"]["evidence_level"] == "step_summary"
    assert s["sentinel_secret"] in json.dumps(s["left_trace"])


def test_tampered_expected_counts_fail():
    for key in ("left_events", "right_events", "right_steps",
                "first_divergence_index", "recovered_errors"):
        s = synthetic_scenario()
        s["expected"][key] += 1
        result = verify_trajectory_workflow(copy.deepcopy(s))
        assert not result["ok"], key
        assert synthetic_scenario()["sentinel_secret"] not in json.dumps(result)


def test_unknown_is_not_zero():
    detail = next(c for c in verify_trajectory_workflow()["checks"]
                  if c["id"] == "unknown_vs_zero")["detail"]
    assert "zero" in detail and "unknown" in detail
