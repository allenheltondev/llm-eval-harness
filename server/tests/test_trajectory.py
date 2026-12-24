"""Trajectory comparison: two attempts, normalized per source and compared (#122).

The tests build both sides by hand so each rule of the contract is pinned on
its own: normalization per source, redaction, access checks, flags, and the
paired conclusion's refusal conditions.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from nimbus.trajectory import (
    REDACTED,
    TrajectoryRestrictedError,
    TrajectoryUnknownSourceError,
    compare_attempts,
)

# --------------------------------------------------------------------------- #
# Builders
# --------------------------------------------------------------------------- #

BASE_SHA = "a" * 40
OTHER_SHA = "b" * 40
ISSUE_FP = "c" * 16
OTHER_FP = "d" * 16


def native_run(**overrides: Any) -> dict[str, Any]:
    """A native run as the history store serves it."""
    base: dict[str, Any] = {
        "id": "run-1",
        "status": "completed",
        "config": {"user": "user-1", "case_id": "case-1"},
        "model_id": "model-a",
        "system_prompt": "You are a helper.",
        "user_prompt": "Fix the bug.",
        "tool_transcript": [
            {
                "tool_use_id": "tu-1",
                "name": "read_file",
                "input": {"path": "/tmp/a.py"},
                "output": {"content": "print(1)"},
                "duration_ms": 12,
                "error": None,
            },
            {
                "tool_use_id": "tu-2",
                "name": "write_file",
                "input": {"path": "/tmp/a.py", "content": "print(2)"},
                "output": {"ok": True},
                "duration_ms": 30,
                "error": None,
            },
        ],
        "metrics": {"input_tokens": 100, "output_tokens": 50, "cost_usd": 0.01},
        "error": None,
    }
    base.update(overrides)
    return base


def updraft_job(**overrides: Any) -> dict[str, Any]:
    """An Updraft job as the agent-job store serves it (snake_case)."""
    base: dict[str, Any] = {
        "id": "stack#job-1",
        "stack": "stack",
        "job_id": "job-1",
        "tenant_id": "tenant-1",
        "repository": "acme/app",
        "issue": 12,
        "kind": "implement",
        "status": "finished",
        "outcome": "succeeded",
        "updraft_outcome": "succeeded",
        "verification_passed": True,
        "tags": {"benchmark_id": "bench-1", "task_id": "case-1", "team": "arm-a", "trial": 1},
        "ran": {"base_sha": BASE_SHA, "issue_fingerprint": ISSUE_FP},
        "steps": [
            {
                "kind": "implement",
                "agent": "main",
                "adapter": "claude",
                "model": "model-a",
                "effort": "high",
                "model_source": "response",
                "run_id": "run-1",
                "usage": {"input_tokens": 500, "output_tokens": 200, "cost_usd": 0.5},
                "outcome": "succeeded",
                "verification_passed": True,
                "publication": "published",
            },
            {
                "kind": "review",
                "agent": "rev",
                "adapter": "codex",
                "model": "reviewer-x",
                "run_id": "run-2",
                "outcome": "succeeded",
            },
        ],
        "telemetry": {"input_tokens": 600, "output_tokens": 250, "cost_usd": 0.6},
    }
    base.update(overrides)
    return base


def flag_codes(result: dict[str, Any]) -> list[str]:
    return [flag["code"] for flag in result["flags"]]


# --------------------------------------------------------------------------- #
# Native run normalization
# --------------------------------------------------------------------------- #


def test_native_run_normalization_identity():
    result = compare_attempts(
        native_run(), native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    left = result["attempts"][0]
    assert left["source"] == "native_run"
    assert left["identity"] == {
        "attempt_id": "run-1",
        "task_id": "case-1",
        "benchmark_id": None,
        "arm": "model-a",
        "trial": None,
        "repository": None,
        "issue": None,
        "kind": None,
    }
    assert left["starting_revision"] is None
    assert left["task_fingerprint_kind"] == "prompt"
    assert left["task_fingerprint"] is not None
    assert left["credited_step"] is None


def test_native_run_outcome_class_from_status():
    for status, expected in (
        ("completed", "success"),
        ("error", "failure"),
        ("running", "unresolved"),
        ("cancelled", "unresolved"),
        (None, "unresolved"),
    ):
        result = compare_attempts(
            native_run(status=status),
            native_run(id="run-2"),
            left_source="native_run",
            right_source="native_run",
        )
        assert result["attempts"][0]["outcome"]["outcome_class"] == expected


def test_native_run_steps_preserve_order_and_source_ids():
    result = compare_attempts(
        native_run(), native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    steps = result["attempts"][0]["steps"]
    assert [s["source_id"] for s in steps] == ["tu-1", "tu-2"]
    assert [s["name"] for s in steps] == ["read_file", "write_file"]
    assert all(s["credited"] is False for s in steps)
    assert steps[0]["duration_ms"] == 12
    assert steps[0]["input"] == {"path": "/tmp/a.py"}
    assert steps[0]["output"] == {"content": "print(1)"}


def test_native_run_evidence_level_detailed_with_transcript():
    result = compare_attempts(
        native_run(), native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    assert result["attempts"][0]["evidence_level"] == "detailed"


def test_native_run_evidence_level_aggregate_with_metrics_only():
    result = compare_attempts(
        native_run(tool_transcript=None),
        native_run(id="run-2"),
        left_source="native_run",
        right_source="native_run",
    )
    assert result["attempts"][0]["evidence_level"] == "aggregate"


def test_native_run_evidence_level_identity_only_without_metrics_or_transcript():
    result = compare_attempts(
        native_run(tool_transcript=None, metrics=None),
        native_run(id="run-2"),
        left_source="native_run",
        right_source="native_run",
    )
    assert result["attempts"][0]["evidence_level"] == "identity_only"


def test_native_run_missing_fields_are_named():
    result = compare_attempts(
        native_run(config={}, model_id=None, metrics=None, tool_transcript=None),
        native_run(id="run-2"),
        left_source="native_run",
        right_source="native_run",
    )
    missing = result["attempts"][0]["missing_fields"]
    assert "task_id" in missing
    assert "arm" in missing
    assert "usage" in missing


def test_native_run_missing_cost_is_not_reported_as_zero():
    result = compare_attempts(
        native_run(metrics={"input_tokens": 100}),
        native_run(id="run-2"),
        left_source="native_run",
        right_source="native_run",
    )
    usage = result["attempts"][0]["usage"]
    assert usage is not None
    assert "cost_usd" not in usage or usage.get("cost_usd") is None


def test_native_run_top_level_enriched_fields_are_not_read():
    """Top-level task_id/arm/trial/base_sha etc. are not part of the native contract."""
    run = native_run(
        task_id="injected-task",
        arm="injected-arm",
        trial=3,
        base_sha=BASE_SHA,
        issue_fingerprint=ISSUE_FP,
        outcome="injected-outcome",
    )
    result = compare_attempts(
        run, native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    left = result["attempts"][0]
    assert left["identity"]["task_id"] == "case-1"  # from config.case_id, not top-level
    assert left["identity"]["arm"] == "model-a"  # from model_id, not top-level
    assert left["identity"]["trial"] is None
    assert left["starting_revision"] is None


# --------------------------------------------------------------------------- #
# Updraft job normalization
# --------------------------------------------------------------------------- #


def test_updraft_job_normalization_identity():
    result = compare_attempts(
        updraft_job(),
        updraft_job(id="stack#job-2"),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    left = result["attempts"][0]
    assert left["source"] == "updraft_job"
    assert left["identity"] == {
        "attempt_id": "stack#job-1",
        "task_id": "case-1",
        "benchmark_id": "bench-1",
        "arm": "arm-a",
        "trial": 1,
        "repository": "acme/app",
        "issue": 12,
        "kind": "implement",
    }
    assert left["starting_revision"] == BASE_SHA
    assert left["task_fingerprint"] == ISSUE_FP
    assert left["task_fingerprint_kind"] == "issue"


def test_updraft_job_arm_falls_back_to_arm_tag():
    result = compare_attempts(
        updraft_job(tags={"benchmark_id": "bench-1", "task_id": "case-1", "arm": "arm-b"}),
        updraft_job(id="stack#job-2"),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    assert result["attempts"][0]["identity"]["arm"] == "arm-b"


def test_updraft_job_outcome_preserves_status_outcome_verification():
    result = compare_attempts(
        updraft_job(),
        updraft_job(id="stack#job-2"),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    outcome = result["attempts"][0]["outcome"]
    assert outcome["status"] == "finished"
    assert outcome["outcome"] == "succeeded"
    assert outcome["verification_passed"] is True
    assert outcome["outcome_class"] == "success"


def test_updraft_job_outcome_class_failure():
    result = compare_attempts(
        updraft_job(outcome="failed", updraft_outcome="failed"),
        updraft_job(id="stack#job-2"),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    assert result["attempts"][0]["outcome"]["outcome_class"] == "failure"


def test_updraft_job_outcome_class_unresolved_when_missing():
    result = compare_attempts(
        updraft_job(outcome=None, updraft_outcome=None),
        updraft_job(id="stack#job-2"),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    assert result["attempts"][0]["outcome"]["outcome_class"] == "unresolved"


def test_contract_shaped_job_without_updraft_outcome_classifies_by_outcome():
    """The contract's job shape has no updraft_outcome; outcome alone decides."""
    for outcome, expected in (
        ("succeeded", "success"),
        ("failed", "failure"),
        ("timed_out", "failure"),
        ("launch_failed", "unresolved"),
        (None, "unresolved"),
    ):
        job = updraft_job(outcome=outcome)
        job.pop("updraft_outcome", None)
        result = compare_attempts(
            job,
            updraft_job(id="stack#job-2"),
            left_source="updraft_job",
            right_source="updraft_job",
        )
        assert result["attempts"][0]["outcome"]["outcome_class"] == expected


def test_contract_shaped_succeeded_jobs_support_a_paired_conclusion():
    """Two contract-shaped jobs (no updraft_outcome) that succeeded can be paired."""
    left = updraft_job()
    left.pop("updraft_outcome", None)
    right = updraft_job(id="stack#job-2", job_id="job-2")
    right.pop("updraft_outcome", None)
    result = compare_attempts(left, right, left_source="updraft_job", right_source="updraft_job")
    assert result["attempts"][0]["outcome"]["outcome_class"] == "success"
    assert result["attempts"][1]["outcome"]["outcome_class"] == "success"
    assert result["paired_conclusion"]["allowed"] is True


def test_updraft_job_steps_preserve_order_and_source_ids():
    result = compare_attempts(
        updraft_job(),
        updraft_job(id="stack#job-2"),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    steps = result["attempts"][0]["steps"]
    assert [s["source_id"] for s in steps] == ["run-1", "run-2"]
    assert [s["kind"] for s in steps] == ["implement", "review"]


def test_updraft_job_credited_step_is_first_implement_step():
    result = compare_attempts(
        updraft_job(),
        updraft_job(id="stack#job-2"),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    left = result["attempts"][0]
    assert left["credited_step"] == {
        "index": 0,
        "source_id": "run-1",
        "kind": "implement",
        "agent": "main",
        "model": "model-a",
        "effort": "high",
    }
    assert left["steps"][0]["credited"] is True
    assert left["steps"][1]["credited"] is False


def test_updraft_job_credited_step_is_first_review_step_for_review_jobs():
    result = compare_attempts(
        updraft_job(kind="review"),
        updraft_job(id="stack#job-2", kind="review"),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    left = result["attempts"][0]
    assert left["credited_step"]["kind"] == "review"
    assert left["credited_step"]["index"] == 1
    assert left["steps"][1]["credited"] is True
    assert left["steps"][0]["credited"] is False


def test_updraft_job_credited_step_is_first_revision_step():
    job = updraft_job(
        steps=[
            {"kind": "review", "agent": "rev", "run_id": "run-0"},
            {"kind": "revision", "agent": "main", "model": "model-b", "run_id": "run-1"},
            {"kind": "implement", "agent": "main", "model": "model-a", "run_id": "run-2"},
        ]
    )
    result = compare_attempts(
        job, updraft_job(id="stack#job-2"), left_source="updraft_job", right_source="updraft_job"
    )
    # First implement/revision step in stored order is the revision at index 1
    assert result["attempts"][0]["credited_step"]["index"] == 1
    assert result["attempts"][0]["credited_step"]["kind"] == "revision"


def test_updraft_job_no_credited_step_when_no_author_step():
    job = updraft_job(steps=[{"kind": "review", "agent": "rev", "run_id": "run-1"}])
    result = compare_attempts(
        job, updraft_job(id="stack#job-2"), left_source="updraft_job", right_source="updraft_job"
    )
    assert result["attempts"][0]["credited_step"] is None
    assert "credited_step" in result["attempts"][0]["missing_fields"]


def test_updraft_job_evidence_level_step_summary_with_steps():
    result = compare_attempts(
        updraft_job(),
        updraft_job(id="stack#job-2"),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    assert result["attempts"][0]["evidence_level"] == "step_summary"


def test_updraft_job_evidence_level_aggregate_with_telemetry_only():
    result = compare_attempts(
        updraft_job(steps=[]),
        updraft_job(id="stack#job-2"),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    assert result["attempts"][0]["evidence_level"] == "aggregate"


def test_updraft_job_evidence_level_identity_only():
    result = compare_attempts(
        updraft_job(steps=[], telemetry=None),
        updraft_job(id="stack#job-2"),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    assert result["attempts"][0]["evidence_level"] == "identity_only"


def test_updraft_job_usage_is_telemetry():
    result = compare_attempts(
        updraft_job(),
        updraft_job(id="stack#job-2"),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    usage = result["attempts"][0]["usage"]
    assert usage["input_tokens"] == 600
    assert usage["cost_usd"] == 0.6


def test_updraft_job_unknown_step_fields_are_not_copied():
    job = updraft_job(
        steps=[
            {
                "kind": "implement",
                "agent": "main",
                "run_id": "run-1",
                "unknown_field": "secret-value",
                "another_unknown": {"nested": "data"},
            }
        ]
    )
    result = compare_attempts(
        job, updraft_job(id="stack#job-2"), left_source="updraft_job", right_source="updraft_job"
    )
    step = result["attempts"][0]["steps"][0]
    assert "unknown_field" not in step
    assert "another_unknown" not in step


def test_updraft_job_missing_fields_are_named():
    job = updraft_job(tags={}, ran={}, steps=[], telemetry=None)
    result = compare_attempts(
        job, updraft_job(id="stack#job-2"), left_source="updraft_job", right_source="updraft_job"
    )
    missing = result["attempts"][0]["missing_fields"]
    assert "task_id" in missing
    assert "starting_revision" in missing
    assert "task_fingerprint" in missing
    assert "usage" in missing
    assert "credited_step" in missing


# --------------------------------------------------------------------------- #
# Redaction
# --------------------------------------------------------------------------- #


def test_redaction_of_api_key_in_tool_input():
    run = native_run(
        tool_transcript=[
            {
                "tool_use_id": "tu-1",
                "name": "call_api",
                "input": {"api_key": "sk-secret-123", "url": "https://example.com"},
                "output": {"ok": True},
                "duration_ms": 5,
                "error": None,
            }
        ]
    )
    result = compare_attempts(
        run, native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    step_input = result["attempts"][0]["steps"][0]["input"]
    assert step_input["api_key"] == REDACTED
    assert step_input["url"] == "https://example.com"
    # The secret must not appear anywhere in the output
    assert "sk-secret-123" not in json.dumps(result)


def test_redaction_of_authorization_key():
    run = native_run(
        tool_transcript=[
            {
                "tool_use_id": "tu-1",
                "name": "call_api",
                "input": {"headers": {"Authorization": "Bearer secret-token"}},
                "output": None,
                "duration_ms": 5,
                "error": None,
            }
        ]
    )
    result = compare_attempts(
        run, native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    assert "secret-token" not in json.dumps(result)
    assert REDACTED in json.dumps(result)


def test_redaction_of_password_in_string():
    run = native_run(
        tool_transcript=[
            {
                "tool_use_id": "tu-1",
                "name": "run_command",
                "input": {"command": "mysql -u root password=hunter2 -e 'select 1'"},
                "output": "connected",
                "duration_ms": 5,
                "error": None,
            }
        ]
    )
    result = compare_attempts(
        run, native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    output_json = json.dumps(result)
    assert "hunter2" not in output_json
    assert REDACTED in output_json


def test_redaction_in_nested_structures():
    run = native_run(
        tool_transcript=[
            {
                "tool_use_id": "tu-1",
                "name": "complex",
                "input": {
                    "level1": {
                        "level2": {
                            "api_key": "deep-secret",
                            "items": [{"Authorization": "Bearer xyz"}, "plain"],
                        }
                    }
                },
                "output": None,
                "duration_ms": 5,
                "error": None,
            }
        ]
    )
    result = compare_attempts(
        run, native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    output_json = json.dumps(result)
    assert "deep-secret" not in output_json
    assert "xyz" not in output_json


def test_redaction_in_updraft_step_usage():
    job = updraft_job(
        steps=[
            {
                "kind": "implement",
                "agent": "main",
                "run_id": "run-1",
                "usage": {"input_tokens": 100, "api_key": "should-not-appear"},
            }
        ]
    )
    result = compare_attempts(
        job, updraft_job(id="stack#job-2"), left_source="updraft_job", right_source="updraft_job"
    )
    assert "should-not-appear" not in json.dumps(result)


def test_redaction_marker_contains_redact_and_stars():
    assert "redact" in REDACTED
    assert "***" in REDACTED


# --------------------------------------------------------------------------- #
# Access checks
# --------------------------------------------------------------------------- #


def test_access_denied_when_viewer_user_differs_from_native_run_owner():
    with pytest.raises(TrajectoryRestrictedError) as exc_info:
        compare_attempts(
            native_run(config={"user": "other-user", "case_id": "case-1"}),
            native_run(id="run-2"),
            left_source="native_run",
            right_source="native_run",
            viewer_user="user-1",
        )
    assert exc_info.value.code == "trajectory_restricted"
    assert "left" in exc_info.value.message
    # No identity or marker leaks
    assert "other-user" not in exc_info.value.message
    assert "case-1" not in exc_info.value.message


def test_access_denied_names_the_right_side():
    with pytest.raises(TrajectoryRestrictedError) as exc_info:
        compare_attempts(
            native_run(),
            native_run(id="run-2", config={"user": "other-user", "case_id": "case-1"}),
            left_source="native_run",
            right_source="native_run",
            viewer_user="user-1",
        )
    assert exc_info.value.code == "trajectory_restricted"
    assert "right" in exc_info.value.message


def test_access_allowed_when_viewer_user_matches():
    result = compare_attempts(
        native_run(),
        native_run(id="run-2"),
        left_source="native_run",
        right_source="native_run",
        viewer_user="user-1",
    )
    assert result["attempts"][0]["identity"]["attempt_id"] == "run-1"


def test_access_allowed_when_no_viewer_user_given():
    result = compare_attempts(
        native_run(config={"user": "anyone", "case_id": "case-1"}),
        native_run(id="run-2"),
        left_source="native_run",
        right_source="native_run",
    )
    assert result["attempts"][0]["identity"]["attempt_id"] == "run-1"


def test_access_denied_when_job_tenant_outside_viewer_tenants():
    with pytest.raises(TrajectoryRestrictedError) as exc_info:
        compare_attempts(
            updraft_job(tenant_id="tenant-2"),
            updraft_job(id="stack#job-2"),
            left_source="updraft_job",
            right_source="updraft_job",
            viewer_tenants=["tenant-1"],
        )
    assert exc_info.value.code == "trajectory_restricted"
    assert "left" in exc_info.value.message
    assert "tenant-2" not in exc_info.value.message


def test_access_allowed_when_job_tenant_inside_viewer_tenants():
    result = compare_attempts(
        updraft_job(tenant_id="tenant-1"),
        updraft_job(id="stack#job-2", tenant_id="tenant-1"),
        left_source="updraft_job",
        right_source="updraft_job",
        viewer_tenants=["tenant-1", "tenant-2"],
    )
    assert result["attempts"][0]["identity"]["attempt_id"] == "stack#job-1"


def test_access_denied_on_right_side_for_tenant():
    with pytest.raises(TrajectoryRestrictedError) as exc_info:
        compare_attempts(
            updraft_job(tenant_id="tenant-1"),
            updraft_job(id="stack#job-2", tenant_id="tenant-3"),
            left_source="updraft_job",
            right_source="updraft_job",
            viewer_tenants=["tenant-1"],
        )
    assert "right" in exc_info.value.message


def test_unknown_source_raises():
    with pytest.raises(TrajectoryUnknownSourceError) as exc_info:
        compare_attempts(
            native_run(), native_run(id="run-2"), left_source="unknown", right_source="native_run"
        )
    assert exc_info.value.code == "trajectory_unknown_source"


def test_unknown_source_on_right_side_raises():
    with pytest.raises(TrajectoryUnknownSourceError) as exc_info:
        compare_attempts(
            native_run(), native_run(id="run-2"), left_source="native_run", right_source="bogus"
        )
    assert exc_info.value.code == "trajectory_unknown_source"


# --------------------------------------------------------------------------- #
# Flags
# --------------------------------------------------------------------------- #


def test_same_attempt_flag():
    result = compare_attempts(
        native_run(), native_run(), left_source="native_run", right_source="native_run"
    )
    assert "same_attempt" in flag_codes(result)
    assert result["paired_conclusion"]["level"] == "none"
    assert result["paired_conclusion"]["allowed"] is False


def test_same_attempt_flag_for_updraft_jobs():
    result = compare_attempts(
        updraft_job(), updraft_job(), left_source="updraft_job", right_source="updraft_job"
    )
    assert "same_attempt" in flag_codes(result)


def test_different_task_flag_for_differing_task_ids():
    result = compare_attempts(
        native_run(config={"user": "user-1", "case_id": "case-1"}),
        native_run(id="run-2", config={"user": "user-1", "case_id": "case-2"}),
        left_source="native_run",
        right_source="native_run",
    )
    assert "different_task" in flag_codes(result)
    assert result["paired_conclusion"]["allowed"] is False


def test_different_task_flag_for_differing_same_kind_fingerprints():
    result = compare_attempts(
        updraft_job(ran={"base_sha": BASE_SHA, "issue_fingerprint": ISSUE_FP}),
        updraft_job(id="stack#job-2", ran={"base_sha": BASE_SHA, "issue_fingerprint": OTHER_FP}),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    assert "different_task" in flag_codes(result)


def test_unverifiable_task_flag_when_nothing_matches():
    result = compare_attempts(
        native_run(config={"user": "user-1"}, system_prompt="", user_prompt=""),
        native_run(id="run-2", config={"user": "user-1"}, system_prompt="", user_prompt=""),
        left_source="native_run",
        right_source="native_run",
    )
    assert "unverifiable_task" in flag_codes(result)


def test_task_verified_by_equal_task_ids():
    result = compare_attempts(
        native_run(),
        native_run(id="run-2"),
        left_source="native_run",
        right_source="native_run",
    )
    assert "different_task" not in flag_codes(result)
    assert "unverifiable_task" not in flag_codes(result)


def test_task_verified_by_equal_repository_and_issue():
    left = updraft_job(tags={"benchmark_id": "b1"}, repository="acme/app", issue=12)
    right = updraft_job(
        id="stack#job-2", tags={"benchmark_id": "b2"}, repository="acme/app", issue=12
    )
    result = compare_attempts(left, right, left_source="updraft_job", right_source="updraft_job")
    assert "different_task" not in flag_codes(result)
    assert "unverifiable_task" not in flag_codes(result)


def test_task_verified_by_equal_same_kind_fingerprints():
    left = native_run(config={"user": "u"}, system_prompt="same", user_prompt="same")
    right = native_run(id="run-2", config={"user": "u"}, system_prompt="same", user_prompt="same")
    result = compare_attempts(left, right, left_source="native_run", right_source="native_run")
    assert "different_task" not in flag_codes(result)
    assert "unverifiable_task" not in flag_codes(result)


def test_different_starting_revision_flag():
    result = compare_attempts(
        updraft_job(ran={"base_sha": BASE_SHA, "issue_fingerprint": ISSUE_FP}),
        updraft_job(id="stack#job-2", ran={"base_sha": OTHER_SHA, "issue_fingerprint": ISSUE_FP}),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    assert "different_starting_revision" in flag_codes(result)
    assert result["paired_conclusion"]["allowed"] is False


def test_unverifiable_starting_revision_flag_when_missing():
    result = compare_attempts(
        updraft_job(ran={"issue_fingerprint": ISSUE_FP}),
        updraft_job(id="stack#job-2", ran={"base_sha": BASE_SHA, "issue_fingerprint": ISSUE_FP}),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    assert "unverifiable_starting_revision" in flag_codes(result)


def test_two_native_runs_exempt_from_starting_revision_check():
    result = compare_attempts(
        native_run(), native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    assert "different_starting_revision" not in flag_codes(result)
    assert "unverifiable_starting_revision" not in flag_codes(result)


def test_mixed_source_pair_requires_starting_revision_on_both_sides():
    # Native side has no starting revision; Updraft side does
    result = compare_attempts(
        native_run(),
        updraft_job(),
        left_source="native_run",
        right_source="updraft_job",
    )
    assert "unverifiable_starting_revision" in flag_codes(result)


def test_mixed_evidence_levels_flag():
    result = compare_attempts(
        native_run(),  # detailed (has transcript)
        updraft_job(steps=[], telemetry={"input_tokens": 1}),  # aggregate
        left_source="native_run",
        right_source="updraft_job",
    )
    assert "mixed_evidence_levels" in flag_codes(result)


def test_no_mixed_evidence_flag_when_levels_match():
    result = compare_attempts(
        native_run(), native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    assert "mixed_evidence_levels" not in flag_codes(result)


def test_outcome_unresolved_flag():
    result = compare_attempts(
        native_run(status="running"),
        native_run(id="run-2"),
        left_source="native_run",
        right_source="native_run",
    )
    assert "outcome_unresolved" in flag_codes(result)


def test_no_outcome_unresolved_flag_when_both_resolved():
    result = compare_attempts(
        native_run(status="completed"),
        native_run(id="run-2", status="error"),
        left_source="native_run",
        right_source="native_run",
    )
    assert "outcome_unresolved" not in flag_codes(result)


def test_flag_entries_have_code_severity_message():
    result = compare_attempts(
        native_run(status="running"),
        native_run(id="run-2"),
        left_source="native_run",
        right_source="native_run",
    )
    for flag in result["flags"]:
        assert set(flag.keys()) == {"code", "severity", "message"}
        assert isinstance(flag["code"], str)
        assert isinstance(flag["severity"], str)
        assert isinstance(flag["message"], str)


# --------------------------------------------------------------------------- #
# Paired conclusion
# --------------------------------------------------------------------------- #


def test_paired_conclusion_detailed_when_both_detailed():
    result = compare_attempts(
        native_run(), native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    conclusion = result["paired_conclusion"]
    assert conclusion["level"] == "detailed"
    assert conclusion["allowed"] is True


def test_paired_conclusion_outcome_only_when_evidence_not_detailed():
    result = compare_attempts(
        updraft_job(),  # step_summary
        updraft_job(id="stack#job-2"),  # step_summary
        left_source="updraft_job",
        right_source="updraft_job",
    )
    conclusion = result["paired_conclusion"]
    assert conclusion["level"] == "outcome_only"
    assert conclusion["allowed"] is True


def test_paired_conclusion_refused_for_same_attempt():
    result = compare_attempts(
        native_run(), native_run(), left_source="native_run", right_source="native_run"
    )
    conclusion = result["paired_conclusion"]
    assert conclusion["level"] == "none"
    assert conclusion["allowed"] is False
    assert len(conclusion["reasons"]) > 0


def test_paired_conclusion_refused_for_different_task():
    result = compare_attempts(
        native_run(config={"user": "u", "case_id": "case-1"}),
        native_run(id="run-2", config={"user": "u", "case_id": "case-2"}),
        left_source="native_run",
        right_source="native_run",
    )
    conclusion = result["paired_conclusion"]
    assert conclusion["level"] == "none"
    assert conclusion["allowed"] is False


def test_paired_conclusion_refused_for_unverifiable_task():
    result = compare_attempts(
        native_run(config={"user": "u"}, system_prompt="", user_prompt=""),
        native_run(id="run-2", config={"user": "u"}, system_prompt="", user_prompt=""),
        left_source="native_run",
        right_source="native_run",
    )
    conclusion = result["paired_conclusion"]
    assert conclusion["level"] == "none"
    assert conclusion["allowed"] is False


def test_paired_conclusion_refused_for_different_starting_revision():
    result = compare_attempts(
        updraft_job(ran={"base_sha": BASE_SHA, "issue_fingerprint": ISSUE_FP}),
        updraft_job(id="stack#job-2", ran={"base_sha": OTHER_SHA, "issue_fingerprint": ISSUE_FP}),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    conclusion = result["paired_conclusion"]
    assert conclusion["level"] == "none"
    assert conclusion["allowed"] is False


def test_paired_conclusion_refused_for_unresolved_outcome():
    result = compare_attempts(
        native_run(status="running"),
        native_run(id="run-2"),
        left_source="native_run",
        right_source="native_run",
    )
    conclusion = result["paired_conclusion"]
    assert conclusion["level"] == "none"
    assert conclusion["allowed"] is False


def test_paired_conclusion_refusal_has_reasons():
    result = compare_attempts(
        native_run(), native_run(), left_source="native_run", right_source="native_run"
    )
    conclusion = result["paired_conclusion"]
    assert conclusion["level"] == "none"
    assert conclusion["allowed"] is False
    assert isinstance(conclusion["reasons"], list)
    assert len(conclusion["reasons"]) > 0
    assert all(isinstance(r, str) for r in conclusion["reasons"])


def test_mixed_evidence_never_supports_detailed_conclusion():
    # Two Updraft jobs with different evidence levels (step_summary vs
    # aggregate): even when everything else lines up, the conclusion cannot
    # be "detailed".
    result = compare_attempts(
        updraft_job(),  # step_summary
        updraft_job(id="stack#job-2", steps=[], telemetry={"input_tokens": 1}),  # aggregate
        left_source="updraft_job",
        right_source="updraft_job",
    )
    conclusion = result["paired_conclusion"]
    # Mixed evidence is flagged
    assert "mixed_evidence_levels" in flag_codes(result)
    # And the conclusion is at most outcome_only, never detailed
    assert conclusion["level"] != "detailed"


# --------------------------------------------------------------------------- #
# Round-trip / JSON-ability
# --------------------------------------------------------------------------- #


def test_result_is_json_round_trip_identical():
    result = compare_attempts(
        native_run(), updraft_job(), left_source="native_run", right_source="updraft_job"
    )
    dumped = json.dumps(result)
    loaded = json.loads(dumped)
    assert loaded == result


def test_result_has_expected_top_level_keys():
    result = compare_attempts(
        native_run(), native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    assert set(result.keys()) == {"attempts", "flags", "paired_conclusion"}
    assert len(result["attempts"]) == 2


def test_attempt_has_expected_keys():
    result = compare_attempts(
        native_run(), native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    attempt = result["attempts"][0]
    assert set(attempt.keys()) == {
        "source",
        "evidence_level",
        "identity",
        "starting_revision",
        "task_fingerprint",
        "task_fingerprint_kind",
        "outcome",
        "credited_step",
        "steps",
        "usage",
        "missing_fields",
    }
    assert set(attempt["identity"].keys()) == {
        "attempt_id",
        "task_id",
        "benchmark_id",
        "arm",
        "trial",
        "repository",
        "issue",
        "kind",
    }


# --------------------------------------------------------------------------- #
# Repeated trials and mixed evidence (from the issue's acceptance text)
# --------------------------------------------------------------------------- #


def test_repeated_trials_of_same_task_and_arm():
    """Two trials of the same task/arm are the same task at the same revision."""
    trial1 = updraft_job(
        id="stack#job-t1",
        job_id="job-t1",
        tags={"benchmark_id": "bench-1", "task_id": "case-1", "team": "arm-a", "trial": 1},
    )
    trial2 = updraft_job(
        id="stack#job-t2",
        job_id="job-t2",
        tags={"benchmark_id": "bench-1", "task_id": "case-1", "team": "arm-a", "trial": 2},
    )
    result = compare_attempts(trial1, trial2, left_source="updraft_job", right_source="updraft_job")
    # Same task, same revision, different attempts -- comparison is allowed
    assert "same_attempt" not in flag_codes(result)
    assert "different_task" not in flag_codes(result)
    assert "unverifiable_task" not in flag_codes(result)
    assert result["attempts"][0]["identity"]["trial"] == 1
    assert result["attempts"][1]["identity"]["trial"] == 2


def test_different_arms_of_same_task():
    arm_a = updraft_job(
        id="stack#job-a",
        job_id="job-a",
        tags={"benchmark_id": "bench-1", "task_id": "case-1", "team": "arm-a", "trial": 1},
    )
    arm_b = updraft_job(
        id="stack#job-b",
        job_id="job-b",
        tags={"benchmark_id": "bench-1", "task_id": "case-1", "team": "arm-b", "trial": 1},
    )
    result = compare_attempts(arm_a, arm_b, left_source="updraft_job", right_source="updraft_job")
    assert "different_task" not in flag_codes(result)
    assert result["paired_conclusion"]["allowed"] is True
    assert result["attempts"][0]["identity"]["arm"] == "arm-a"
    assert result["attempts"][1]["identity"]["arm"] == "arm-b"


def test_mixed_evidence_native_vs_updraft():
    """A native run (detailed) vs an Updraft job (step_summary) is mixed evidence."""
    result = compare_attempts(
        native_run(),
        updraft_job(),
        left_source="native_run",
        right_source="updraft_job",
    )
    assert "mixed_evidence_levels" in flag_codes(result)
    # Native has no starting revision, so the pair cannot be verified
    assert result["paired_conclusion"]["allowed"] is False


def test_access_checks_on_both_sides_mixed_sources():
    """Access is checked on each side by that side's own rule."""
    # Left native run owned by someone else
    with pytest.raises(TrajectoryRestrictedError) as exc_info:
        compare_attempts(
            native_run(config={"user": "other", "case_id": "case-1"}),
            updraft_job(tenant_id="tenant-1"),
            left_source="native_run",
            right_source="updraft_job",
            viewer_user="user-1",
            viewer_tenants=["tenant-1"],
        )
    assert "left" in exc_info.value.message

    # Right Updraft job in a tenant the viewer may not see
    with pytest.raises(TrajectoryRestrictedError) as exc_info:
        compare_attempts(
            native_run(config={"user": "user-1", "case_id": "case-1"}),
            updraft_job(tenant_id="tenant-2"),
            left_source="native_run",
            right_source="updraft_job",
            viewer_user="user-1",
            viewer_tenants=["tenant-1"],
        )
    assert "right" in exc_info.value.message


def test_mismatches_do_not_raise():
    """Mismatched inputs produce flags, not exceptions."""
    result = compare_attempts(
        native_run(config={"user": "u", "case_id": "case-1"}, status="completed"),
        updraft_job(
            id="stack#job-2",
            tags={"benchmark_id": "b", "task_id": "case-2", "team": "arm-b", "trial": 1},
            ran={"base_sha": OTHER_SHA, "issue_fingerprint": OTHER_FP},
            outcome="failed",
            updraft_outcome="failed",
        ),
        left_source="native_run",
        right_source="updraft_job",
    )
    # Multiple flags, no exception
    assert len(result["flags"]) > 0
    assert result["paired_conclusion"]["allowed"] is False
