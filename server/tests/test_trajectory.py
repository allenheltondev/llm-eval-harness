"""Trajectory comparison: two attempts (native runs or Updraft jobs) side by side (#122)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from nimbus.agentjobs.trajectory import (
    REDACTED,
    TrajectoryRestrictedError,
    TrajectoryUnknownSourceError,
    compare_attempts,
)

BASE_SHA = "a" * 40
OTHER_SHA = "c" * 40
ISSUE_FP = "b" * 16
OTHER_FP = "d" * 16


def native(**overrides: Any) -> dict[str, Any]:
    """A native run in the contract's shape."""
    base: dict[str, Any] = {
        "id": "run-1",
        "status": "completed",
        "config": {"user": "alice", "case_id": "case-1"},
        "model_id": "model-a",
        "system_prompt": "You are helpful.",
        "user_prompt": "Hello",
        "tool_transcript": [
            {
                "tool_use_id": "tu-1",
                "name": "search",
                "input": {"query": "test"},
                "output": "result",
                "duration_ms": 100,
                "error": None,
            }
        ],
        "metrics": {"input_tokens": 10, "output_tokens": 20, "cost_usd": 0.01},
        "error": None,
    }
    base.update(overrides)
    return base


def updraft(**overrides: Any) -> dict[str, Any]:
    """An Updraft job in the contract's shape."""
    base: dict[str, Any] = {
        "id": "stack#job-1",
        "stack": "stack",
        "job_id": "job-1",
        "tenant_id": "t-1",
        "repository": "acme/app",
        "issue": 12,
        "kind": "implement",
        "status": "finished",
        "outcome": "succeeded",
        "updraft_outcome": "succeeded",
        "verification_passed": True,
        "tags": {
            "benchmark_id": "bench-1",
            "task_id": "task-1",
            "team": "team-a",
            "trial": 1,
        },
        "ran": {"base_sha": BASE_SHA, "issue_fingerprint": ISSUE_FP},
        "steps": [
            {
                "kind": "implement",
                "agent": "main",
                "adapter": "claude",
                "model": "model-a",
                "effort": "high",
                "run_id": "run-1",
                "usage": {"input_tokens": 100},
            },
            {"kind": "review", "agent": "rev", "model": "reviewer-x", "run_id": "run-2"},
        ],
        "telemetry": {"input_tokens": 1000, "cost_usd": 1.5},
    }
    base.update(overrides)
    return base


def codes(result: dict[str, Any]) -> list[str]:
    return [f["code"] for f in result["flags"]]


# --------------------------------------------------------------------------- #
# JSON round-trip
# --------------------------------------------------------------------------- #


def test_result_is_json_round_trip_identical():
    result = compare_attempts(
        native(), updraft(), left_source="native_run", right_source="updraft_job"
    )
    assert json.loads(json.dumps(result)) == result


# --------------------------------------------------------------------------- #
# Native normalization
# --------------------------------------------------------------------------- #


def test_native_identity_comes_from_config_and_model():
    result = compare_attempts(
        native(), native(id="run-2"), left_source="native_run", right_source="native_run"
    )
    left = result["attempts"][0]
    assert left["source"] == "native_run"
    identity = left["identity"]
    assert identity["attempt_id"] == "run-1"
    assert identity["task_id"] == "case-1"
    assert identity["arm"] == "model-a"
    assert identity["trial"] is None
    assert identity["benchmark_id"] is None
    assert identity["repository"] is None
    assert identity["issue"] is None
    assert identity["kind"] is None


def test_native_starting_revision_and_credited_step_are_none():
    result = compare_attempts(
        native(), native(id="run-2"), left_source="native_run", right_source="native_run"
    )
    left = result["attempts"][0]
    assert left["starting_revision"] is None
    assert left["credited_step"] is None
    assert left["task_fingerprint_kind"] == "prompt"


def test_native_outcome_class_from_status():
    for status, expected in (
        ("completed", "success"),
        ("error", "failure"),
        ("cancelled", "unresolved"),
        ("running", "unresolved"),
        (None, "unresolved"),
    ):
        result = compare_attempts(
            native(status=status),
            native(id="run-2"),
            left_source="native_run",
            right_source="native_run",
        )
        assert result["attempts"][0]["outcome"]["outcome_class"] == expected


def test_native_steps_preserve_stored_order_and_source_ids():
    transcript = [
        {
            "tool_use_id": "tu-b",
            "name": "second",
            "input": {},
            "output": None,
            "duration_ms": 5,
            "error": None,
        },
        {
            "tool_use_id": "tu-a",
            "name": "first",
            "input": {},
            "output": None,
            "duration_ms": 3,
            "error": None,
        },
    ]
    result = compare_attempts(
        native(tool_transcript=transcript),
        native(id="run-2"),
        left_source="native_run",
        right_source="native_run",
    )
    steps = result["attempts"][0]["steps"]
    assert [s["source_id"] for s in steps] == ["tu-b", "tu-a"]
    assert [s["name"] for s in steps] == ["second", "first"]
    assert all(s["credited"] is False for s in steps)


def test_native_evidence_level_detailed_with_transcript():
    result = compare_attempts(
        native(), native(id="run-2"), left_source="native_run", right_source="native_run"
    )
    assert result["attempts"][0]["evidence_level"] == "detailed"


def test_native_evidence_level_aggregate_with_metrics_only():
    result = compare_attempts(
        native(tool_transcript=[]),
        native(id="run-2", tool_transcript=[]),
        left_source="native_run",
        right_source="native_run",
    )
    assert result["attempts"][0]["evidence_level"] == "aggregate"


def test_native_evidence_level_identity_only_with_nothing():
    result = compare_attempts(
        native(tool_transcript=[], metrics=None),
        native(id="run-2", tool_transcript=[], metrics=None),
        left_source="native_run",
        right_source="native_run",
    )
    assert result["attempts"][0]["evidence_level"] == "identity_only"


def test_native_missing_fields_name_none_values():
    result = compare_attempts(
        native(config={"user": "alice"}),  # no case_id
        native(id="run-2"),
        left_source="native_run",
        right_source="native_run",
    )
    missing = result["attempts"][0]["missing_fields"]
    assert "task_id" in missing
    assert "benchmark_id" in missing
    assert "trial" in missing
    assert "starting_revision" in missing
    assert "credited_step" in missing


def test_native_prompt_fingerprint_is_deterministic():
    a = compare_attempts(
        native(), native(id="run-2"), left_source="native_run", right_source="native_run"
    )
    b = compare_attempts(
        native(), native(id="run-3"), left_source="native_run", right_source="native_run"
    )
    assert a["attempts"][0]["task_fingerprint"] == b["attempts"][0]["task_fingerprint"]
    c = compare_attempts(
        native(user_prompt="Different"),
        native(id="run-2"),
        left_source="native_run",
        right_source="native_run",
    )
    assert c["attempts"][0]["task_fingerprint"] != a["attempts"][0]["task_fingerprint"]


# --------------------------------------------------------------------------- #
# Updraft normalization
# --------------------------------------------------------------------------- #


def test_updraft_identity_comes_from_tags_and_job_fields():
    result = compare_attempts(
        updraft(), updraft(id="stack#job-2"), left_source="updraft_job", right_source="updraft_job"
    )
    identity = result["attempts"][0]["identity"]
    assert identity["attempt_id"] == "stack#job-1"
    assert identity["task_id"] == "task-1"
    assert identity["benchmark_id"] == "bench-1"
    assert identity["arm"] == "team-a"
    assert identity["trial"] == 1
    assert identity["repository"] == "acme/app"
    assert identity["issue"] == 12
    assert identity["kind"] == "implement"


def test_updraft_arm_falls_back_to_arm_tag():
    job = updraft(tags={"benchmark_id": "b", "task_id": "t", "arm": "arm-x", "trial": 2})
    result = compare_attempts(
        job, updraft(id="stack#job-2"), left_source="updraft_job", right_source="updraft_job"
    )
    assert result["attempts"][0]["identity"]["arm"] == "arm-x"
    assert result["attempts"][0]["identity"]["trial"] == 2


def test_updraft_starting_revision_and_fingerprint_from_ran():
    result = compare_attempts(
        updraft(), updraft(id="stack#job-2"), left_source="updraft_job", right_source="updraft_job"
    )
    left = result["attempts"][0]
    assert left["starting_revision"] == BASE_SHA
    assert left["task_fingerprint"] == ISSUE_FP
    assert left["task_fingerprint_kind"] == "issue"


def test_updraft_outcome_preserves_status_outcome_verification():
    result = compare_attempts(
        updraft(), updraft(id="stack#job-2"), left_source="updraft_job", right_source="updraft_job"
    )
    outcome = result["attempts"][0]["outcome"]
    assert outcome["status"] == "finished"
    assert outcome["outcome"] == "succeeded"
    assert outcome["verification_passed"] is True
    assert outcome["outcome_class"] == "success"


def test_updraft_steps_preserve_order_and_source_ids():
    result = compare_attempts(
        updraft(), updraft(id="stack#job-2"), left_source="updraft_job", right_source="updraft_job"
    )
    steps = result["attempts"][0]["steps"]
    assert [s["source_id"] for s in steps] == ["run-1", "run-2"]
    assert [s["kind"] for s in steps] == ["implement", "review"]


def test_updraft_credited_step_is_first_implement_step():
    result = compare_attempts(
        updraft(), updraft(id="stack#job-2"), left_source="updraft_job", right_source="updraft_job"
    )
    left = result["attempts"][0]
    credited = left["credited_step"]
    assert credited["index"] == 0
    assert credited["source_id"] == "run-1"
    assert credited["kind"] == "implement"
    assert credited["agent"] == "main"
    assert credited["model"] == "model-a"
    assert credited["effort"] == "high"
    assert left["steps"][0]["credited"] is True
    assert left["steps"][1]["credited"] is False


def test_updraft_credited_step_is_first_revision_step_when_no_implement():
    job = updraft(
        steps=[
            {"kind": "review", "agent": "rev", "run_id": "run-0"},
            {"kind": "revision", "agent": "main", "model": "model-b", "run_id": "run-1"},
        ]
    )
    result = compare_attempts(
        job, updraft(id="stack#job-2"), left_source="updraft_job", right_source="updraft_job"
    )
    credited = result["attempts"][0]["credited_step"]
    assert credited["kind"] == "revision"
    assert credited["index"] == 1


def test_updraft_review_job_credited_to_first_review_step():
    job = updraft(
        kind="review",
        steps=[
            {"kind": "implement", "agent": "main", "run_id": "run-0"},
            {"kind": "review", "agent": "rev", "model": "reviewer-x", "run_id": "run-1"},
        ],
    )
    result = compare_attempts(
        job, updraft(id="stack#job-2"), left_source="updraft_job", right_source="updraft_job"
    )
    credited = result["attempts"][0]["credited_step"]
    assert credited["kind"] == "review"
    assert credited["index"] == 1


def test_updraft_no_credited_step_when_no_matching_kind():
    job = updraft(steps=[{"kind": "review", "agent": "rev", "run_id": "run-1"}])
    result = compare_attempts(
        job, updraft(id="stack#job-2"), left_source="updraft_job", right_source="updraft_job"
    )
    assert result["attempts"][0]["credited_step"] is None


def test_updraft_evidence_level_step_summary_with_steps():
    result = compare_attempts(
        updraft(), updraft(id="stack#job-2"), left_source="updraft_job", right_source="updraft_job"
    )
    assert result["attempts"][0]["evidence_level"] == "step_summary"


def test_updraft_evidence_level_aggregate_with_telemetry_only():
    result = compare_attempts(
        updraft(steps=[]),
        updraft(id="stack#job-2", steps=[]),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    assert result["attempts"][0]["evidence_level"] == "aggregate"


def test_updraft_evidence_level_identity_only_with_nothing():
    result = compare_attempts(
        updraft(steps=[], telemetry=None),
        updraft(id="stack#job-2", steps=[], telemetry=None),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    assert result["attempts"][0]["evidence_level"] == "identity_only"


def test_updraft_usage_is_telemetry():
    result = compare_attempts(
        updraft(), updraft(id="stack#job-2"), left_source="updraft_job", right_source="updraft_job"
    )
    assert result["attempts"][0]["usage"] == {"input_tokens": 1000, "cost_usd": 1.5}


def test_updraft_unknown_step_fields_are_not_copied():
    job = updraft(
        steps=[
            {
                "kind": "implement",
                "agent": "main",
                "run_id": "run-1",
                "someUnknownField": "secret-value",
                "anotherExtra": {"nested": "data"},
            }
        ]
    )
    result = compare_attempts(
        job, updraft(id="stack#job-2"), left_source="updraft_job", right_source="updraft_job"
    )
    step = result["attempts"][0]["steps"][0]
    assert "someUnknownField" not in step
    assert "anotherExtra" not in step
    # The secret must not appear anywhere in the output.
    assert "secret-value" not in json.dumps(result)


# --------------------------------------------------------------------------- #
# Redaction
# --------------------------------------------------------------------------- #


def test_redaction_replaces_api_key_values():
    run = native(
        tool_transcript=[
            {
                "tool_use_id": "tu-1",
                "name": "search",
                "input": {"query": "test", "api_key": "super-secret-key"},
                "output": "result",
                "duration_ms": 100,
                "error": None,
            }
        ]
    )
    result = compare_attempts(
        run, native(id="run-2"), left_source="native_run", right_source="native_run"
    )
    step = result["attempts"][0]["steps"][0]
    assert step["input"]["api_key"] == REDACTED
    assert "super-secret-key" not in json.dumps(result)


def test_redaction_replaces_authorization_values():
    run = native(
        tool_transcript=[
            {
                "tool_use_id": "tu-1",
                "name": "search",
                "input": {"headers": {"Authorization": "Bearer token-123"}},
                "output": "result",
                "duration_ms": 100,
                "error": None,
            }
        ]
    )
    result = compare_attempts(
        run, native(id="run-2"), left_source="native_run", right_source="native_run"
    )
    step = result["attempts"][0]["steps"][0]
    assert step["input"]["headers"]["Authorization"] == REDACTED
    assert "token-123" not in json.dumps(result)


def test_redaction_replaces_password_in_strings():
    run = native(
        tool_transcript=[
            {
                "tool_use_id": "tu-1",
                "name": "search",
                "input": {"cmd": "connect --password=hunter2 --host=example.com"},
                "output": "password=hunter2 failed",
                "duration_ms": 100,
                "error": None,
            }
        ]
    )
    result = compare_attempts(
        run, native(id="run-2"), left_source="native_run", right_source="native_run"
    )
    step = result["attempts"][0]["steps"][0]
    assert "hunter2" not in json.dumps(result)
    assert REDACTED in step["input"]["cmd"]
    assert REDACTED in step["output"]


def test_redaction_is_recursive_in_nested_structures():
    run = native(
        tool_transcript=[
            {
                "tool_use_id": "tu-1",
                "name": "search",
                "input": {"outer": {"inner": {"api_key": "deep-secret"}}},
                "output": [{"Authorization": "Bearer xyz"}, "plain"],
                "duration_ms": 100,
                "error": None,
            }
        ]
    )
    result = compare_attempts(
        run, native(id="run-2"), left_source="native_run", right_source="native_run"
    )
    assert "deep-secret" not in json.dumps(result)
    assert "xyz" not in json.dumps(result)
    step = result["attempts"][0]["steps"][0]
    assert step["input"]["outer"]["inner"]["api_key"] == REDACTED
    assert step["output"][0]["Authorization"] == REDACTED
    assert step["output"][1] == "plain"


def test_redaction_marker_contains_redact():
    assert "redact" in REDACTED


def test_redaction_applies_to_updraft_step_usage_and_review():
    job = updraft(
        steps=[
            {
                "kind": "implement",
                "agent": "main",
                "run_id": "run-1",
                "usage": {"api_key": "secret-usage"},
                "review": {"pull_request": 1, "head_sha": BASE_SHA, "verdict": "ready-to-merge"},
            }
        ]
    )
    result = compare_attempts(
        job, updraft(id="stack#job-2"), left_source="updraft_job", right_source="updraft_job"
    )
    assert "secret-usage" not in json.dumps(result)


def test_redaction_does_not_mutate_input():
    run = native(
        tool_transcript=[
            {
                "tool_use_id": "tu-1",
                "name": "search",
                "input": {"api_key": "secret"},
                "output": "result",
                "duration_ms": 100,
                "error": None,
            }
        ]
    )
    original_input = dict(run["tool_transcript"][0]["input"])
    compare_attempts(run, native(id="run-2"), left_source="native_run", right_source="native_run")
    assert run["tool_transcript"][0]["input"] == original_input


# --------------------------------------------------------------------------- #
# Access control
# --------------------------------------------------------------------------- #


def test_viewer_user_mismatch_on_native_raises_restricted():
    with pytest.raises(TrajectoryRestrictedError) as exc_info:
        compare_attempts(
            native(),
            native(id="run-2"),
            left_source="native_run",
            right_source="native_run",
            viewer_user="bob",
        )
    assert exc_info.value.code == "trajectory_restricted"
    assert "left" in exc_info.value.message


def test_viewer_user_mismatch_on_right_side_names_right():
    with pytest.raises(TrajectoryRestrictedError) as exc_info:
        compare_attempts(
            native(),
            native(id="run-2", config={"user": "bob", "case_id": "case-1"}),
            left_source="native_run",
            right_source="native_run",
            viewer_user="alice",
        )
    assert exc_info.value.code == "trajectory_restricted"
    assert "right" in exc_info.value.message


def test_viewer_user_match_allows_access():
    result = compare_attempts(
        native(),
        native(id="run-2"),
        left_source="native_run",
        right_source="native_run",
        viewer_user="alice",
    )
    assert result["attempts"][0]["identity"]["attempt_id"] == "run-1"


def test_viewer_tenants_mismatch_on_updraft_raises_restricted():
    with pytest.raises(TrajectoryRestrictedError) as exc_info:
        compare_attempts(
            updraft(),
            updraft(id="stack#job-2"),
            left_source="updraft_job",
            right_source="updraft_job",
            viewer_tenants=["t-2"],
        )
    assert exc_info.value.code == "trajectory_restricted"
    assert "left" in exc_info.value.message


def test_viewer_tenants_match_allows_access():
    result = compare_attempts(
        updraft(),
        updraft(id="stack#job-2"),
        left_source="updraft_job",
        right_source="updraft_job",
        viewer_tenants=["t-1", "t-2"],
    )
    assert result["attempts"][0]["identity"]["attempt_id"] == "stack#job-1"


def test_restricted_error_leaks_no_identity():
    with pytest.raises(TrajectoryRestrictedError) as exc_info:
        compare_attempts(
            native(),
            updraft(),
            left_source="native_run",
            right_source="updraft_job",
            viewer_tenants=["t-other"],
        )
    message = exc_info.value.message
    assert "stack#job-1" not in message
    assert "task-1" not in message
    assert "acme" not in message
    assert exc_info.value.detail is None or "stack#job-1" not in str(exc_info.value.detail)


def test_unknown_source_raises():
    with pytest.raises(TrajectoryUnknownSourceError) as exc_info:
        compare_attempts(
            native(), native(id="run-2"), left_source="bogus", right_source="native_run"
        )
    assert exc_info.value.code == "trajectory_unknown_source"


def test_unknown_right_source_raises():
    with pytest.raises(TrajectoryUnknownSourceError) as exc_info:
        compare_attempts(
            native(), native(id="run-2"), left_source="native_run", right_source="nope"
        )
    assert exc_info.value.code == "trajectory_unknown_source"


def test_access_checked_before_normalization():
    """A restricted side raises even when its record is malformed."""
    with pytest.raises(TrajectoryRestrictedError):
        compare_attempts(
            {"id": "run-1", "config": {"user": "mallory"}},  # no other fields
            native(id="run-2"),
            left_source="native_run",
            right_source="native_run",
            viewer_user="alice",
        )


# --------------------------------------------------------------------------- #
# Flags
# --------------------------------------------------------------------------- #


def test_same_attempt_flag():
    result = compare_attempts(
        native(), native(), left_source="native_run", right_source="native_run"
    )
    assert "same_attempt" in codes(result)


def test_same_attempt_requires_same_source():
    """Same id but different sources are not the same attempt."""
    result = compare_attempts(
        native(id="shared-id"),
        updraft(id="shared-id"),
        left_source="native_run",
        right_source="updraft_job",
    )
    assert "same_attempt" not in codes(result)


def test_different_task_flag_for_differing_task_ids():
    result = compare_attempts(
        native(config={"user": "alice", "case_id": "case-a"}),
        native(id="run-2", config={"user": "alice", "case_id": "case-b"}),
        left_source="native_run",
        right_source="native_run",
    )
    assert "different_task" in codes(result)


def test_same_task_verified_by_equal_task_ids():
    result = compare_attempts(
        native(),
        native(id="run-2"),
        left_source="native_run",
        right_source="native_run",
    )
    assert "different_task" not in codes(result)
    assert "unverifiable_task" not in codes(result)


def test_same_task_verified_by_equal_repository_and_issue():
    job_a = updraft(tags={"benchmark_id": "b", "task_id": None, "team": "a", "trial": 1})
    job_b = updraft(
        id="stack#job-2", tags={"benchmark_id": "b", "task_id": None, "team": "b", "trial": 1}
    )
    result = compare_attempts(job_a, job_b, left_source="updraft_job", right_source="updraft_job")
    assert "different_task" not in codes(result)
    assert "unverifiable_task" not in codes(result)


def test_different_task_flag_for_differing_repository():
    """No task ids, so repository+issue is what identifies the task."""
    tags = {"benchmark_id": "b", "task_id": None, "team": "a", "trial": 1}
    job_a = updraft(repository="acme/app", issue=12, tags=tags)
    job_b = updraft(id="stack#job-2", repository="acme/other", issue=12, tags=tags)
    result = compare_attempts(job_a, job_b, left_source="updraft_job", right_source="updraft_job")
    assert "different_task" in codes(result)


def test_same_task_verified_by_equal_same_kind_fingerprints():
    run_a = native(config={"user": "alice", "case_id": None})
    run_b = native(id="run-2", config={"user": "alice", "case_id": None})
    result = compare_attempts(run_a, run_b, left_source="native_run", right_source="native_run")
    # Same prompts -> same prompt fingerprint -> same task.
    assert "different_task" not in codes(result)
    assert "unverifiable_task" not in codes(result)


def test_different_task_flag_for_differing_same_kind_fingerprints():
    run_a = native(config={"user": "alice", "case_id": None}, user_prompt="Prompt A")
    run_b = native(
        id="run-2", config={"user": "alice", "case_id": None}, user_prompt="Prompt B"
    )
    result = compare_attempts(run_a, run_b, left_source="native_run", right_source="native_run")
    assert "different_task" in codes(result)


def test_unverifiable_task_when_nothing_matches():
    run = native(config={"user": "alice", "case_id": None}, system_prompt=None, user_prompt=None)
    job = updraft(tags={"benchmark_id": "b", "task_id": None, "team": "a", "trial": 1},
                  repository=None, issue=None, ran={})
    result = compare_attempts(run, job, left_source="native_run", right_source="updraft_job")
    assert "unverifiable_task" in codes(result)


def test_different_starting_revision_flag():
    job_a = updraft(ran={"base_sha": BASE_SHA, "issue_fingerprint": ISSUE_FP})
    job_b = updraft(
        id="stack#job-2", ran={"base_sha": OTHER_SHA, "issue_fingerprint": ISSUE_FP}
    )
    result = compare_attempts(job_a, job_b, left_source="updraft_job", right_source="updraft_job")
    assert "different_starting_revision" in codes(result)


def test_unverifiable_starting_revision_when_missing_on_one_side():
    result = compare_attempts(
        native(), updraft(), left_source="native_run", right_source="updraft_job"
    )
    assert "unverifiable_starting_revision" in codes(result)


def test_unverifiable_starting_revision_when_ran_missing():
    job_a = updraft(ran={})
    job_b = updraft(id="stack#job-2")
    result = compare_attempts(job_a, job_b, left_source="updraft_job", right_source="updraft_job")
    assert "unverifiable_starting_revision" in codes(result)


def test_two_native_runs_exempt_from_starting_revision_check():
    result = compare_attempts(
        native(), native(id="run-2"), left_source="native_run", right_source="native_run"
    )
    assert "unverifiable_starting_revision" not in codes(result)
    assert "different_starting_revision" not in codes(result)


def test_mixed_evidence_levels_flag():
    result = compare_attempts(
        native(), updraft(), left_source="native_run", right_source="updraft_job"
    )
    assert "mixed_evidence_levels" in codes(result)


def test_no_mixed_evidence_flag_when_levels_match():
    result = compare_attempts(
        native(), native(id="run-2"), left_source="native_run", right_source="native_run"
    )
    assert "mixed_evidence_levels" not in codes(result)


def test_outcome_unresolved_flag():
    result = compare_attempts(
        native(status="cancelled"),
        native(id="run-2"),
        left_source="native_run",
        right_source="native_run",
    )
    assert "outcome_unresolved" in codes(result)


def test_outcome_unresolved_flag_for_updraft_not_attributable():
    job = updraft(outcome="launch_failed", updraft_outcome=None)
    result = compare_attempts(
        job, updraft(id="stack#job-2"), left_source="updraft_job", right_source="updraft_job"
    )
    assert "outcome_unresolved" in codes(result)


def test_flag_entries_have_code_severity_message():
    result = compare_attempts(
        native(), updraft(), left_source="native_run", right_source="updraft_job"
    )
    for flag in result["flags"]:
        assert set(flag.keys()) == {"code", "severity", "message"}
        assert isinstance(flag["code"], str)
        assert isinstance(flag["severity"], str)
        assert isinstance(flag["message"], str)


# --------------------------------------------------------------------------- #
# Paired conclusion
# --------------------------------------------------------------------------- #


def test_paired_conclusion_detailed_for_two_detailed_native_runs():
    result = compare_attempts(
        native(), native(id="run-2"), left_source="native_run", right_source="native_run"
    )
    conclusion = result["paired_conclusion"]
    assert conclusion["level"] == "detailed"
    assert conclusion["allowed"] is True


def test_paired_conclusion_outcome_only_for_mixed_evidence():
    """Same task, same revision, decided outcomes, but different evidence levels."""
    job_a = updraft(
        tags={"benchmark_id": "b", "task_id": "case-1", "team": "a", "trial": 1},
        ran={"base_sha": BASE_SHA, "issue_fingerprint": ISSUE_FP},
    )
    job_b = updraft(
        id="stack#job-2",
        tags={"benchmark_id": "b", "task_id": "case-1", "team": "b", "trial": 1},
        ran={"base_sha": BASE_SHA, "issue_fingerprint": ISSUE_FP},
        steps=[],
    )
    result = compare_attempts(job_a, job_b, left_source="updraft_job", right_source="updraft_job")
    conclusion = result["paired_conclusion"]
    # Both are step_summary vs aggregate -> mixed evidence -> outcome_only at best.
    assert conclusion["allowed"] is True
    assert conclusion["level"] == "outcome_only"


def test_paired_conclusion_refused_for_same_attempt():
    result = compare_attempts(
        native(), native(), left_source="native_run", right_source="native_run"
    )
    conclusion = result["paired_conclusion"]
    assert conclusion["level"] == "none"
    assert conclusion["allowed"] is False
    assert len(conclusion["reasons"]) > 0


def test_paired_conclusion_refused_for_different_task():
    result = compare_attempts(
        native(config={"user": "alice", "case_id": "case-a"}),
        native(id="run-2", config={"user": "alice", "case_id": "case-b"}),
        left_source="native_run",
        right_source="native_run",
    )
    conclusion = result["paired_conclusion"]
    assert conclusion["level"] == "none"
    assert conclusion["allowed"] is False


def test_paired_conclusion_refused_for_unverifiable_task():
    run = native(config={"user": "alice", "case_id": None}, system_prompt=None, user_prompt=None)
    job = updraft(
        tags={"benchmark_id": "b", "task_id": None, "team": "a", "trial": 1},
        repository=None,
        issue=None,
        ran={"base_sha": BASE_SHA, "issue_fingerprint": None},
    )
    result = compare_attempts(run, job, left_source="native_run", right_source="updraft_job")
    conclusion = result["paired_conclusion"]
    assert conclusion["level"] == "none"
    assert conclusion["allowed"] is False


def test_paired_conclusion_refused_for_different_starting_revision():
    job_a = updraft(ran={"base_sha": BASE_SHA, "issue_fingerprint": ISSUE_FP})
    job_b = updraft(
        id="stack#job-2", ran={"base_sha": OTHER_SHA, "issue_fingerprint": ISSUE_FP}
    )
    result = compare_attempts(job_a, job_b, left_source="updraft_job", right_source="updraft_job")
    conclusion = result["paired_conclusion"]
    assert conclusion["level"] == "none"
    assert conclusion["allowed"] is False


def test_paired_conclusion_refused_for_unresolved_outcome():
    result = compare_attempts(
        native(status="cancelled"),
        native(id="run-2"),
        left_source="native_run",
        right_source="native_run",
    )
    conclusion = result["paired_conclusion"]
    assert conclusion["level"] == "none"
    assert conclusion["allowed"] is False


def test_paired_conclusion_refusal_has_reasons():
    result = compare_attempts(
        native(), native(), left_source="native_run", right_source="native_run"
    )
    conclusion = result["paired_conclusion"]
    assert conclusion["level"] == "none"
    assert conclusion["allowed"] is False
    assert isinstance(conclusion["reasons"], list)
    assert all(isinstance(r, str) for r in conclusion["reasons"])


def test_paired_conclusion_allowed_for_two_updraft_jobs_same_task_and_revision():
    job_a = updraft(
        tags={"benchmark_id": "b", "task_id": "task-1", "team": "a", "trial": 1},
        ran={"base_sha": BASE_SHA, "issue_fingerprint": ISSUE_FP},
    )
    job_b = updraft(
        id="stack#job-2",
        tags={"benchmark_id": "b", "task_id": "task-1", "team": "b", "trial": 1},
        ran={"base_sha": BASE_SHA, "issue_fingerprint": ISSUE_FP},
    )
    result = compare_attempts(job_a, job_b, left_source="updraft_job", right_source="updraft_job")
    conclusion = result["paired_conclusion"]
    assert conclusion["allowed"] is True
    # Both step_summary -> not detailed -> outcome_only.
    assert conclusion["level"] == "outcome_only"


def test_paired_conclusion_detailed_only_when_both_detailed():
    """Two native runs with transcripts and the same task get 'detailed'."""
    result = compare_attempts(
        native(), native(id="run-2"), left_source="native_run", right_source="native_run"
    )
    assert result["paired_conclusion"]["level"] == "detailed"

    # One side loses its transcript -> aggregate -> outcome_only.
    result = compare_attempts(
        native(),
        native(id="run-2", tool_transcript=[]),
        left_source="native_run",
        right_source="native_run",
    )
    assert result["paired_conclusion"]["level"] == "outcome_only"
    assert result["paired_conclusion"]["allowed"] is True


# --------------------------------------------------------------------------- #
# Repeated trials and mixed evidence
# --------------------------------------------------------------------------- #


def test_repeated_trials_differing_only_by_trial_number():
    job_a = updraft(
        tags={"benchmark_id": "b", "task_id": "task-1", "team": "a", "trial": 1},
    )
    job_b = updraft(
        id="stack#job-2",
        tags={"benchmark_id": "b", "task_id": "task-1", "team": "a", "trial": 2},
    )
    result = compare_attempts(job_a, job_b, left_source="updraft_job", right_source="updraft_job")
    assert result["attempts"][0]["identity"]["trial"] == 1
    assert result["attempts"][1]["identity"]["trial"] == 2
    # Same task, same revision -> allowed.
    assert result["paired_conclusion"]["allowed"] is True


def test_mismatches_do_not_raise():
    """Differing tasks, revisions, evidence levels: flags, not exceptions."""
    result = compare_attempts(
        native(config={"user": "alice", "case_id": "case-a"}),
        updraft(
            tags={"benchmark_id": "b", "task_id": "case-b", "team": "a", "trial": 1},
            ran={"base_sha": OTHER_SHA, "issue_fingerprint": OTHER_FP},
        ),
        left_source="native_run",
        right_source="updraft_job",
    )
    assert result["paired_conclusion"]["allowed"] is False
    assert len(result["flags"]) > 0
