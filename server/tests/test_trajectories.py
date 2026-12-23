"""Tests for :mod:`nimbus.trajectories` (issue #122)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from nimbus.errors import AppError
from nimbus.trajectories import (
    AGGREGATE,
    DETAILED,
    IDENTITY_ONLY,
    STEP_SUMMARY,
    TrajectoryRestricted,
    TrajectoryUnknownSource,
    compare_attempts,
    redact,
)

BASE_SHA = "a" * 40
OTHER_SHA = "b" * 40
ISSUE_FP = "c" * 16
OTHER_FP = "d" * 16


# --------------------------------------------------------------------------- #
# Fixtures: attempt documents in each source's contract shape
# --------------------------------------------------------------------------- #


def native_run(**overrides: Any) -> dict[str, Any]:
    """A native run in the contract shape (id, status, config, model, prompts, transcript…)."""
    run: dict[str, Any] = {
        "id": "run-1",
        "status": "completed",
        "config": {"user": "alice", "case_id": "case-1"},
        "model_id": "model-a",
        "system_prompt": "You are helpful.",
        "user_prompt": "Fix the bug.",
        "tool_transcript": [
            {
                "tool_use_id": "tu-1",
                "name": "read_file",
                "input": {"path": "a.py"},
                "output": {"content": "print(1)"},
                "duration_ms": 12,
                "error": None,
            },
            {
                "tool_use_id": "tu-2",
                "name": "write_file",
                "input": {"path": "a.py", "content": "print(2)"},
                "output": {"ok": True},
                "duration_ms": 30,
                "error": None,
            },
        ],
        "metrics": {"input_tokens": 100, "output_tokens": 50, "cost_usd": 0.01},
        "error": None,
    }
    run.update(overrides)
    return run


def updraft_job(**overrides: Any) -> dict[str, Any]:
    """An Updraft job in the contract shape."""
    job: dict[str, Any] = {
        "id": "stack#job-1",
        "stack": "stack",
        "job_id": "job-1",
        "tenant_id": "tenant-1",
        "repository": "org/repo",
        "issue": 7,
        "kind": "implement",
        "status": "finished",
        "outcome": "succeeded",
        "verification_passed": True,
        "tags": {"benchmark_id": "bench-1", "task_id": "case-1", "team": "arm-a", "trial": 1},
        "ran": {"base_sha": BASE_SHA, "issue_fingerprint": ISSUE_FP},
        "steps": [
            {
                "kind": "implement",
                "agent": "dev",
                "adapter": "codex",
                "model": "model-a",
                "effort": "high",
                "model_source": "response",
                "run_id": "run-1",
                "usage": {"input_tokens": 100, "cost_usd": 0.02},
                "outcome": "succeeded",
                "verification_passed": True,
                "publication": "published",
                "review": None,
            },
            {
                "kind": "review",
                "agent": "rev",
                "adapter": "codex",
                "model": "model-b",
                "run_id": "run-2",
                "outcome": "succeeded",
            },
        ],
        "telemetry": {"input_tokens": 200, "output_tokens": 80, "cost_usd": 0.05},
    }
    job.update(overrides)
    return job


def flag_codes(result: dict[str, Any]) -> list[str]:
    return [flag["code"] for flag in result["flags"]]


# --------------------------------------------------------------------------- #
# Native normalization
# --------------------------------------------------------------------------- #


def test_native_attempt_identity_and_outcome():
    result = compare_attempts(
        native_run(), native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    attempt = result["attempts"][0]
    assert attempt["source"] == "native_run"
    assert attempt["identity"] == {
        "attempt_id": "run-1",
        "task_id": "case-1",
        "benchmark_id": None,
        "arm": "model-a",
        "trial": None,
        "repository": None,
        "issue": None,
        "kind": None,
    }
    assert attempt["starting_revision"] is None
    assert attempt["task_fingerprint_kind"] == "prompt"
    assert isinstance(attempt["task_fingerprint"], str) and attempt["task_fingerprint"]
    assert attempt["outcome"]["status"] == "completed"
    assert attempt["outcome"]["outcome_class"] == "success"
    assert attempt["credited_step"] is None
    assert attempt["usage"] == {"input_tokens": 100, "output_tokens": 50, "cost_usd": 0.01}
    assert attempt["evidence_level"] == DETAILED


def test_native_outcome_classes():
    for status, expected in (
        ("completed", "success"),
        ("error", "failure"),
        ("cancelled", "unresolved"),
        ("running", "unresolved"),
        (None, "unresolved"),
    ):
        result = compare_attempts(
            native_run(status=status),
            native_run(id="run-2"),
            left_source="native_run",
            right_source="native_run",
        )
        assert result["attempts"][0]["outcome"]["outcome_class"] == expected


def test_native_steps_preserve_stored_order_and_source_ids():
    result = compare_attempts(
        native_run(), native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    steps = result["attempts"][0]["steps"]
    assert [step["source_id"] for step in steps] == ["tu-1", "tu-2"]
    assert [step["name"] for step in steps] == ["read_file", "write_file"]
    assert steps[0]["input"] == {"path": "a.py"}
    assert steps[0]["output"] == {"content": "print(1)"}
    assert steps[0]["duration_ms"] == 12
    assert steps[0]["error"] is None
    assert all(step["credited"] is False for step in steps)
    assert all(isinstance(step["missing_fields"], list) for step in steps)


def test_native_step_missing_fields_name_absent_values():
    run = native_run(
        tool_transcript=[{"tool_use_id": "tu-1", "name": "read_file", "input": {}, "output": None}]
    )
    result = compare_attempts(
        run, native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    step = result["attempts"][0]["steps"][0]
    assert step["duration_ms"] is None
    assert step["error"] is None
    assert "duration_ms" in step["missing_fields"]
    assert "error" in step["missing_fields"]
    assert "output" in step["missing_fields"]
    assert "source_id" not in step["missing_fields"]


def test_native_enriched_top_level_fields_are_not_read():
    """Top-level task_id/arm/trial/base_sha/issue_fingerprint/outcome are not the contract."""
    run = native_run(
        task_id="smuggled",
        arm="smuggled",
        trial=3,
        base_sha=BASE_SHA,
        issue_fingerprint=ISSUE_FP,
        outcome="succeeded",
    )
    result = compare_attempts(
        run, native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    attempt = result["attempts"][0]
    assert attempt["identity"]["task_id"] == "case-1"  # from config.case_id, not the top level
    assert attempt["identity"]["arm"] == "model-a"
    assert attempt["identity"]["trial"] is None
    assert attempt["starting_revision"] is None
    assert attempt["task_fingerprint_kind"] == "prompt"


def test_native_evidence_levels():
    detailed = compare_attempts(
        native_run(), native_run(id="r2"), left_source="native_run", right_source="native_run"
    )
    assert detailed["attempts"][0]["evidence_level"] == DETAILED

    aggregate = compare_attempts(
        native_run(tool_transcript=None),
        native_run(id="r2", tool_transcript=None),
        left_source="native_run",
        right_source="native_run",
    )
    assert aggregate["attempts"][0]["evidence_level"] == AGGREGATE

    empty_transcript = compare_attempts(
        native_run(tool_transcript=[]),
        native_run(id="r2", tool_transcript=[]),
        left_source="native_run",
        right_source="native_run",
    )
    assert empty_transcript["attempts"][0]["evidence_level"] == AGGREGATE

    identity_only = compare_attempts(
        native_run(tool_transcript=None, metrics=None),
        native_run(id="r2", tool_transcript=None, metrics=None),
        left_source="native_run",
        right_source="native_run",
    )
    assert identity_only["attempts"][0]["evidence_level"] == IDENTITY_ONLY
    assert identity_only["attempts"][0]["usage"] is None
    assert "usage" in identity_only["attempts"][0]["missing_fields"]


def test_native_missing_fields_name_structural_nones():
    result = compare_attempts(
        native_run(), native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    missing = result["attempts"][0]["missing_fields"]
    for name in (
        "benchmark_id",
        "trial",
        "repository",
        "issue",
        "kind",
        "starting_revision",
        "credited_step",
    ):
        assert name in missing
    assert "task_id" not in missing
    assert "arm" not in missing
    assert "attempt_id" not in missing


def test_native_prompt_fingerprint_is_stable_and_distinct():
    same = compare_attempts(
        native_run(), native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    left_fp = same["attempts"][0]["task_fingerprint"]
    right_fp = same["attempts"][1]["task_fingerprint"]
    assert left_fp == right_fp

    different = compare_attempts(
        native_run(),
        native_run(id="run-2", user_prompt="Something else."),
        left_source="native_run",
        right_source="native_run",
    )
    assert (
        different["attempts"][0]["task_fingerprint"]
        != different["attempts"][1]["task_fingerprint"]
    )

    neither = compare_attempts(
        native_run(system_prompt=None, user_prompt=None),
        native_run(id="run-2"),
        left_source="native_run",
        right_source="native_run",
    )
    assert neither["attempts"][0]["task_fingerprint"] is None
    assert neither["attempts"][0]["task_fingerprint_kind"] is None
    assert "task_fingerprint" in neither["attempts"][0]["missing_fields"]


# --------------------------------------------------------------------------- #
# Updraft normalization
# --------------------------------------------------------------------------- #


def test_updraft_attempt_identity_and_outcome():
    result = compare_attempts(
        updraft_job(), updraft_job(id="stack#job-2", job_id="job-2"),
        left_source="updraft_job", right_source="updraft_job",
    )
    attempt = result["attempts"][0]
    assert attempt["source"] == "updraft_job"
    assert attempt["identity"] == {
        "attempt_id": "stack#job-1",
        "task_id": "case-1",
        "benchmark_id": "bench-1",
        "arm": "arm-a",
        "trial": 1,
        "repository": "org/repo",
        "issue": 7,
        "kind": "implement",
    }
    assert attempt["starting_revision"] == BASE_SHA
    assert attempt["task_fingerprint"] == ISSUE_FP
    assert attempt["task_fingerprint_kind"] == "issue"
    assert attempt["outcome"] == {
        "status": "finished",
        "outcome": "succeeded",
        "verification_passed": True,
        "outcome_class": "success",
    }
    assert attempt["usage"] == {"input_tokens": 200, "output_tokens": 80, "cost_usd": 0.05}
    assert attempt["evidence_level"] == STEP_SUMMARY


def test_updraft_arm_falls_back_to_arm_tag():
    job = updraft_job(
        tags={"benchmark_id": "bench-1", "task_id": "case-1", "arm": "arm-old", "trial": 2}
    )
    result = compare_attempts(
        job, updraft_job(id="stack#job-2", job_id="job-2"),
        left_source="updraft_job", right_source="updraft_job",
    )
    assert result["attempts"][0]["identity"]["arm"] == "arm-old"
    assert result["attempts"][0]["identity"]["trial"] == 2


def test_updraft_outcome_classes():
    for outcome, expected in (
        ("succeeded", "success"),
        ("failed", "failure"),
        ("timed_out", "failure"),
        ("unknown", "unresolved"),
        (None, "unresolved"),
    ):
        result = compare_attempts(
            updraft_job(outcome=outcome),
            updraft_job(id="stack#job-2", job_id="job-2"),
            left_source="updraft_job",
            right_source="updraft_job",
        )
        assert result["attempts"][0]["outcome"]["outcome_class"] == expected


def test_updraft_steps_whitelist_and_order():
    job = updraft_job()
    job["steps"][0]["brandNewField"] = {"secret": "not-copied"}
    result = compare_attempts(
        job, updraft_job(id="stack#job-2", job_id="job-2"),
        left_source="updraft_job", right_source="updraft_job",
    )
    steps = result["attempts"][0]["steps"]
    assert [step["source_id"] for step in steps] == ["run-1", "run-2"]
    assert [step["kind"] for step in steps] == ["implement", "review"]
    # Unknown extra fields are not copied.
    assert "brandNewField" not in steps[0]
    assert steps[0]["model"] == "model-a"
    assert steps[0]["effort"] == "high"
    assert steps[0]["model_source"] == "response"
    assert steps[0]["usage"] == {"input_tokens": 100, "cost_usd": 0.02}
    assert steps[0]["publication"] == "published"
    # Known fields left unreported stay None and are named.
    assert steps[1]["effort"] is None
    assert "effort" in steps[1]["missing_fields"]
    assert "usage" in steps[1]["missing_fields"]


def test_updraft_credited_step_is_first_author_step():
    result = compare_attempts(
        updraft_job(), updraft_job(id="stack#job-2", job_id="job-2"),
        left_source="updraft_job", right_source="updraft_job",
    )
    attempt = result["attempts"][0]
    credited = attempt["credited_step"]
    assert credited == {
        "index": 0,
        "source_id": "run-1",
        "kind": "implement",
        "agent": "dev",
        "model": "model-a",
        "effort": "high",
    }
    assert attempt["steps"][0]["credited"] is True
    assert attempt["steps"][1]["credited"] is False


def test_updraft_credited_step_skips_reviewer_steps_in_implement_job():
    job = updraft_job(steps=[
        {"kind": "review", "agent": "rev", "model": "model-b", "run_id": "run-0"},
        {"kind": "revision", "agent": "dev", "model": "model-a", "run_id": "run-1"},
    ])
    result = compare_attempts(
        job, updraft_job(id="stack#job-2", job_id="job-2"),
        left_source="updraft_job", right_source="updraft_job",
    )
    attempt = result["attempts"][0]
    assert attempt["credited_step"]["index"] == 1
    assert attempt["credited_step"]["kind"] == "revision"
    assert attempt["steps"][0]["credited"] is False
    assert attempt["steps"][1]["credited"] is True


def test_updraft_review_job_is_credited_to_first_review_step():
    job = updraft_job(
        kind="review",
        steps=[
            {"kind": "implement", "agent": "dev", "model": "model-a", "run_id": "run-1"},
            {"kind": "review", "agent": "rev", "model": "model-b", "run_id": "run-2"},
        ],
    )
    result = compare_attempts(
        job, updraft_job(id="stack#job-2", job_id="job-2"),
        left_source="updraft_job", right_source="updraft_job",
    )
    attempt = result["attempts"][0]
    assert attempt["credited_step"]["index"] == 1
    assert attempt["credited_step"]["kind"] == "review"


def test_updraft_no_credited_step_when_no_author_step():
    job = updraft_job(steps=[{"kind": "review", "agent": "rev", "run_id": "run-1"}])
    result = compare_attempts(
        job, updraft_job(id="stack#job-2", job_id="job-2"),
        left_source="updraft_job", right_source="updraft_job",
    )
    attempt = result["attempts"][0]
    assert attempt["credited_step"] is None
    assert "credited_step" in attempt["missing_fields"]
    assert all(step["credited"] is False for step in attempt["steps"])


def test_updraft_evidence_levels():
    no_steps = compare_attempts(
        updraft_job(steps=[]),
        updraft_job(id="stack#job-2", job_id="job-2", steps=[]),
        left_source="updraft_job", right_source="updraft_job",
    )
    assert no_steps["attempts"][0]["evidence_level"] == AGGREGATE

    bare = compare_attempts(
        updraft_job(steps=[], telemetry=None),
        updraft_job(id="stack#job-2", job_id="job-2", steps=[], telemetry=None),
        left_source="updraft_job", right_source="updraft_job",
    )
    assert bare["attempts"][0]["evidence_level"] == IDENTITY_ONLY
    assert bare["attempts"][0]["usage"] is None
    assert "usage" in bare["attempts"][0]["missing_fields"]


def test_updraft_missing_fields_name_absent_identity():
    job = updraft_job(tags=None, ran=None, repository=None, issue=None, kind=None)
    result = compare_attempts(
        job, updraft_job(id="stack#job-2", job_id="job-2"),
        left_source="updraft_job", right_source="updraft_job",
    )
    attempt = result["attempts"][0]
    missing = attempt["missing_fields"]
    for name in ("task_id", "benchmark_id", "arm", "trial", "repository", "issue", "kind",
                 "starting_revision", "task_fingerprint", "task_fingerprint_kind"):
        assert name in missing
    assert attempt["starting_revision"] is None
    assert attempt["task_fingerprint"] is None


def test_updraft_attempt_id_falls_back_to_stack_and_job_id():
    job = updraft_job(id=None)
    result = compare_attempts(
        job, updraft_job(id="stack#job-2", job_id="job-2"),
        left_source="updraft_job", right_source="updraft_job",
    )
    assert result["attempts"][0]["identity"]["attempt_id"] == "stack#job-1"


def test_missing_cost_is_never_reported_as_zero():
    job = updraft_job(telemetry={"input_tokens": 200})
    result = compare_attempts(
        job, updraft_job(id="stack#job-2", job_id="job-2"),
        left_source="updraft_job", right_source="updraft_job",
    )
    usage = result["attempts"][0]["usage"]
    assert "cost_usd" not in usage
    assert usage.get("cost_usd") is None


def test_updraft_non_boolean_verification_passed_is_not_kept():
    job = updraft_job(verification_passed="yes")
    result = compare_attempts(
        job, updraft_job(id="stack#job-2", job_id="job-2"),
        left_source="updraft_job", right_source="updraft_job",
    )
    outcome = result["attempts"][0]["outcome"]
    assert outcome["verification_passed"] is None
    assert "verification_passed" in result["attempts"][0]["missing_fields"]


# --------------------------------------------------------------------------- #
# Redaction
# --------------------------------------------------------------------------- #


def test_redaction_under_secret_keys_is_recursive():
    run = native_run(
        tool_transcript=[
            {
                "tool_use_id": "tu-1",
                "name": "call",
                "input": {
                    "api_key": "sk-secret-123",
                    "nested": {"Authorization": "Bearer token-abc"},
                },
                "output": {"headers": {"authorization": "Bearer token-abc"}},
                "duration_ms": 1,
                "error": None,
            }
        ]
    )
    result = compare_attempts(
        run, native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    document = json.dumps(result)
    assert "sk-secret-123" not in document
    assert "token-abc" not in document
    step = result["attempts"][0]["steps"][0]
    assert step["input"]["api_key"] == "***redacted***"
    assert step["input"]["nested"]["Authorization"] == "***redacted***"
    assert step["output"]["headers"]["authorization"] == "***redacted***"
    # Non-secret siblings survive.
    assert step["input"]["nested"] is not None


def test_redaction_of_password_values_in_strings():
    run = native_run(
        tool_transcript=[
            {
                "tool_use_id": "tu-1",
                "name": "call",
                "input": {"command": "connect --password=hunter2 --host db"},
                "output": "url=https://x.test/?password=hunter2&y=1",
                "duration_ms": 1,
                "error": None,
            }
        ]
    )
    result = compare_attempts(
        run, native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    document = json.dumps(result)
    assert "hunter2" not in document
    step = result["attempts"][0]["steps"][0]
    assert "password=***redacted***" in step["input"]["command"]
    assert "hunter2" not in step["output"]


def test_secret_value_is_scrubbed_wherever_it_appears():
    """A secret echoed into a neighbouring field must not leak through it."""
    run = native_run(
        tool_transcript=[
            {
                "tool_use_id": "tu-1",
                "name": "call",
                "input": {"api_key": "sk-secret-123", "note": "used sk-secret-123 here"},
                "output": "the key sk-secret-123 was accepted",
                "duration_ms": 1,
                "error": None,
            }
        ]
    )
    result = compare_attempts(
        run, native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    assert "sk-secret-123" not in json.dumps(result)


def test_redaction_applies_to_updraft_steps_and_usage():
    job = updraft_job()
    job["steps"][0]["usage"] = {"input_tokens": 5, "api_key": "sk-secret-123"}
    job["telemetry"] = {"cost_usd": 0.05, "note": "password=hunter2"}
    result = compare_attempts(
        job, updraft_job(id="stack#job-2", job_id="job-2"),
        left_source="updraft_job", right_source="updraft_job",
    )
    document = json.dumps(result)
    assert "sk-secret-123" not in document
    assert "hunter2" not in document


def test_redact_handles_plain_values():
    assert redact({"a": 1, "b": [1, 2], "c": "text", "d": None}) == {
        "a": 1, "b": [1, 2], "c": "text", "d": None,
    }
    assert redact("plain string") == "plain string"
    assert redact(None) is None
    assert redact(3.5) == 3.5


# --------------------------------------------------------------------------- #
# Access control
# --------------------------------------------------------------------------- #


def test_native_access_refused_for_a_different_user():
    with pytest.raises(TrajectoryRestricted) as excinfo:
        compare_attempts(
            native_run(),
            native_run(id="run-2"),
            left_source="native_run",
            right_source="native_run",
            viewer_user="bob",
        )
    assert excinfo.value.code == "trajectory_restricted"
    assert str(excinfo.value) == "The left attempt is not available to you"
    # Nothing about the attempt leaks: no id, no case, no steps.
    message = str(excinfo.value)
    assert "run-1" not in message
    assert "case-1" not in message


def test_native_access_refused_on_the_right_side():
    with pytest.raises(TrajectoryRestricted) as excinfo:
        compare_attempts(
            native_run(config={"user": "alice", "case_id": "case-1"}),
            native_run(id="run-2", config={"user": "bob", "case_id": "case-1"}),
            left_source="native_run",
            right_source="native_run",
            viewer_user="alice",
        )
    assert excinfo.value.code == "trajectory_restricted"
    assert str(excinfo.value) == "The right attempt is not available to you"


def test_native_access_allowed_for_the_owner_and_for_no_viewer():
    result = compare_attempts(
        native_run(),
        native_run(id="run-2"),
        left_source="native_run",
        right_source="native_run",
        viewer_user="alice",
    )
    assert result["attempts"][0]["identity"]["attempt_id"] == "run-1"
    # No viewer: no check.
    compare_attempts(native_run(), native_run(id="run-2"),
                     left_source="native_run", right_source="native_run")


def test_native_access_fails_closed_when_owner_unreported():
    with pytest.raises(TrajectoryRestricted):
        compare_attempts(
            native_run(config={"case_id": "case-1"}),
            native_run(id="run-2"),
            left_source="native_run",
            right_source="native_run",
            viewer_user="alice",
        )


def test_updraft_access_refused_outside_viewer_tenants():
    with pytest.raises(TrajectoryRestricted) as excinfo:
        compare_attempts(
            updraft_job(),
            updraft_job(id="stack#job-2", job_id="job-2"),
            left_source="updraft_job",
            right_source="updraft_job",
            viewer_tenants=["tenant-2"],
        )
    assert excinfo.value.code == "trajectory_restricted"
    assert str(excinfo.value) == "The left attempt is not available to you"
    assert "stack#job-1" not in str(excinfo.value)
    assert "tenant-1" not in str(excinfo.value)


def test_updraft_access_allowed_inside_viewer_tenants():
    result = compare_attempts(
        updraft_job(),
        updraft_job(id="stack#job-2", job_id="job-2", tenant_id="tenant-2"),
        left_source="updraft_job",
        right_source="updraft_job",
        viewer_tenants=["tenant-1", "tenant-2"],
    )
    assert result["attempts"][0]["identity"]["attempt_id"] == "stack#job-1"


def test_updraft_access_fails_closed_when_tenant_unreported():
    with pytest.raises(TrajectoryRestricted):
        compare_attempts(
            updraft_job(tenant_id=None),
            updraft_job(id="stack#job-2", job_id="job-2"),
            left_source="updraft_job",
            right_source="updraft_job",
            viewer_tenants=["tenant-1"],
        )


def test_updraft_access_fails_closed_for_a_non_container_tenant_list():
    with pytest.raises(TrajectoryRestricted):
        compare_attempts(
            updraft_job(),
            updraft_job(id="stack#job-2", job_id="job-2"),
            left_source="updraft_job",
            right_source="updraft_job",
            viewer_tenants=42,
        )


def test_access_checked_before_normalization_on_both_sides():
    """A restricted left side raises even when the right side is fine, and vice versa."""
    with pytest.raises(TrajectoryRestricted) as excinfo:
        compare_attempts(
            native_run(config={"user": "mallory", "case_id": "case-1"}),
            updraft_job(tenant_id="tenant-9"),
            left_source="native_run",
            right_source="updraft_job",
            viewer_user="alice",
            viewer_tenants=["tenant-1"],
        )
    assert "left" in str(excinfo.value)

    with pytest.raises(TrajectoryRestricted) as excinfo:
        compare_attempts(
            native_run(),
            updraft_job(tenant_id="tenant-9"),
            left_source="native_run",
            right_source="updraft_job",
            viewer_user="alice",
            viewer_tenants=["tenant-1"],
        )
    assert "right" in str(excinfo.value)


def test_unknown_source_raises():
    for kwargs in (
        {"left_source": "bogus", "right_source": "native_run"},
        {"left_source": "native_run", "right_source": "bogus"},
    ):
        with pytest.raises(TrajectoryUnknownSource) as excinfo:
            compare_attempts(native_run(), native_run(id="run-2"), **kwargs)
        assert excinfo.value.code == "trajectory_unknown_source"
        assert isinstance(excinfo.value, AppError)


# --------------------------------------------------------------------------- #
# Flags
# --------------------------------------------------------------------------- #


def test_same_attempt_flag_and_refusal():
    result = compare_attempts(
        native_run(), native_run(), left_source="native_run", right_source="native_run"
    )
    assert "same_attempt" in flag_codes(result)
    conclusion = result["paired_conclusion"]
    assert conclusion == {"level": "none", "allowed": False, "reasons": conclusion["reasons"]}
    assert conclusion["allowed"] is False
    assert conclusion["level"] == "none"
    assert conclusion["reasons"]


def test_same_attempt_for_updraft_jobs():
    result = compare_attempts(
        updraft_job(), updraft_job(), left_source="updraft_job", right_source="updraft_job"
    )
    assert "same_attempt" in flag_codes(result)
    assert result["paired_conclusion"]["allowed"] is False


def test_same_source_different_ids_is_not_same_attempt():
    result = compare_attempts(
        native_run(), native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    assert "same_attempt" not in flag_codes(result)


def test_different_task_by_task_id():
    result = compare_attempts(
        native_run(),
        native_run(id="run-2", config={"user": "alice", "case_id": "case-2"}),
        left_source="native_run",
        right_source="native_run",
    )
    assert "different_task" in flag_codes(result)
    assert result["paired_conclusion"]["allowed"] is False


def test_different_task_by_fingerprint():
    result = compare_attempts(
        updraft_job(),
        updraft_job(
            id="stack#job-2", job_id="job-2",
            tags={"benchmark_id": "bench-1", "task_id": "case-1", "team": "arm-a", "trial": 2},
            ran={"base_sha": BASE_SHA, "issue_fingerprint": OTHER_FP},
        ),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    # Same task id but a differing same-kind fingerprint: the mismatch wins.
    assert "different_task" in flag_codes(result)
    assert result["paired_conclusion"]["allowed"] is False


def test_different_task_by_repository():
    result = compare_attempts(
        updraft_job(tags=None),
        updraft_job(id="stack#job-2", job_id="job-2", tags=None, repository="org/other"),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    assert "different_task" in flag_codes(result)


def test_different_task_by_issue_number():
    result = compare_attempts(
        updraft_job(tags=None),
        updraft_job(id="stack#job-2", job_id="job-2", tags=None, issue=8),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    assert "different_task" in flag_codes(result)
    assert result["paired_conclusion"]["allowed"] is False


def test_task_verified_by_equal_repository_and_issue():
    result = compare_attempts(
        updraft_job(tags=None),
        updraft_job(id="stack#job-2", job_id="job-2", tags=None),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    codes = flag_codes(result)
    assert "different_task" not in codes
    assert "unverifiable_task" not in codes


def test_unverifiable_task_when_nothing_matches():
    result = compare_attempts(
        native_run(config={"user": "alice"}),
        native_run(id="run-2", config={"user": "alice"}, system_prompt=None, user_prompt=None),
        left_source="native_run",
        right_source="native_run",
    )
    assert "unverifiable_task" in flag_codes(result)
    assert result["paired_conclusion"]["allowed"] is False


def test_task_verified_by_equal_fingerprints():
    """Two native runs with no case id but identical prompts share a task."""
    result = compare_attempts(
        native_run(config={"user": "alice"}, system_prompt="s", user_prompt="u"),
        native_run(id="run-2", config={"user": "alice"}, system_prompt="s", user_prompt="u"),
        left_source="native_run",
        right_source="native_run",
    )
    codes = flag_codes(result)
    assert "different_task" not in codes
    assert "unverifiable_task" not in codes


def test_different_starting_revision():
    result = compare_attempts(
        updraft_job(),
        updraft_job(
            id="stack#job-2", job_id="job-2",
            ran={"base_sha": OTHER_SHA, "issue_fingerprint": ISSUE_FP},
        ),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    assert "different_starting_revision" in flag_codes(result)
    assert result["paired_conclusion"]["allowed"] is False


def test_unverifiable_starting_revision_when_missing():
    result = compare_attempts(
        updraft_job(ran={"issue_fingerprint": ISSUE_FP}),
        updraft_job(id="stack#job-2", job_id="job-2"),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    assert "unverifiable_starting_revision" in flag_codes(result)
    assert result["paired_conclusion"]["allowed"] is False


def test_two_native_runs_are_exempt_from_the_revision_check():
    result = compare_attempts(
        native_run(), native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    codes = flag_codes(result)
    assert "different_starting_revision" not in codes
    assert "unverifiable_starting_revision" not in codes


def test_mixed_source_comparison_flags_unverifiable_revision():
    """A native run records no revision, so a native/updraft pair cannot verify one."""
    result = compare_attempts(
        native_run(),
        updraft_job(),
        left_source="native_run",
        right_source="updraft_job",
    )
    assert "unverifiable_starting_revision" in flag_codes(result)
    assert result["paired_conclusion"]["allowed"] is False
    assert result["paired_conclusion"]["level"] == "none"


def test_mixed_evidence_levels_flagged():
    result = compare_attempts(
        native_run(),
        updraft_job(),
        left_source="native_run",
        right_source="updraft_job",
    )
    assert "mixed_evidence_levels" in flag_codes(result)
    flag = next(f for f in result["flags"] if f["code"] == "mixed_evidence_levels")
    assert flag["severity"] == "warning"
    assert set(flag) == {"code", "severity", "message"}


def test_outcome_unresolved_flagged_on_either_side():
    result = compare_attempts(
        native_run(status="cancelled"),
        native_run(id="run-2"),
        left_source="native_run",
        right_source="native_run",
    )
    assert "outcome_unresolved" in flag_codes(result)
    assert result["paired_conclusion"]["allowed"] is False

    result = compare_attempts(
        native_run(),
        native_run(id="run-2", status="running"),
        left_source="native_run",
        right_source="native_run",
    )
    assert "outcome_unresolved" in flag_codes(result)


def test_mismatches_do_not_raise():
    """Flags, not exceptions, carry mismatches."""
    result = compare_attempts(
        native_run(),
        updraft_job(outcome="failed", ran={"base_sha": OTHER_SHA, "issue_fingerprint": OTHER_FP}),
        left_source="native_run",
        right_source="updraft_job",
    )
    assert isinstance(result, dict)
    assert result["flags"]


# --------------------------------------------------------------------------- #
# Paired conclusion
# --------------------------------------------------------------------------- #


def test_paired_conclusion_detailed_for_two_detailed_native_runs():
    result = compare_attempts(
        native_run(),
        native_run(id="run-2", model_id="model-b"),
        left_source="native_run",
        right_source="native_run",
    )
    assert result["paired_conclusion"] == {"level": "detailed", "allowed": True, "reasons": []}


def test_paired_conclusion_outcome_only_when_not_both_detailed():
    result = compare_attempts(
        updraft_job(),
        updraft_job(id="stack#job-2", job_id="job-2", tags={
            "benchmark_id": "bench-1", "task_id": "case-1", "team": "arm-b", "trial": 1,
        }),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    conclusion = result["paired_conclusion"]
    assert conclusion["allowed"] is True
    assert conclusion["level"] == "outcome_only"


def test_paired_conclusion_refusal_shape():
    result = compare_attempts(
        native_run(), native_run(), left_source="native_run", right_source="native_run"
    )
    conclusion = result["paired_conclusion"]
    assert set(conclusion) == {"level", "allowed", "reasons"}
    assert conclusion["level"] == "none"
    assert conclusion["allowed"] is False
    assert isinstance(conclusion["reasons"], list) and conclusion["reasons"]
    assert all(isinstance(reason, str) for reason in conclusion["reasons"])


def test_repeated_trials_compare_as_distinct_attempts():
    """Two trials of the same task and arm are different attempts and comparable."""
    result = compare_attempts(
        updraft_job(),
        updraft_job(
            id="stack#job-2", job_id="job-2",
            tags={"benchmark_id": "bench-1", "task_id": "case-1", "team": "arm-a", "trial": 2},
        ),
        left_source="updraft_job",
        right_source="updraft_job",
    )
    assert "same_attempt" not in flag_codes(result)
    assert result["attempts"][0]["identity"]["trial"] == 1
    assert result["attempts"][1]["identity"]["trial"] == 2
    assert result["paired_conclusion"]["allowed"] is True


def test_mixed_evidence_never_supports_detailed_conclusion():
    """Detailed vs step_summary caps the conclusion at outcome_only even when allowed."""
    # Two native runs where one lost its transcript: same task, both decided.
    result = compare_attempts(
        native_run(),
        native_run(id="run-2", tool_transcript=None),
        left_source="native_run",
        right_source="native_run",
    )
    assert "mixed_evidence_levels" in flag_codes(result)
    conclusion = result["paired_conclusion"]
    assert conclusion["allowed"] is True
    assert conclusion["level"] == "outcome_only"


# --------------------------------------------------------------------------- #
# The export document
# --------------------------------------------------------------------------- #


def test_result_is_json_round_trip_identical():
    result = compare_attempts(
        native_run(),
        updraft_job(),
        left_source="native_run",
        right_source="updraft_job",
    )
    assert json.loads(json.dumps(result)) == result


def test_result_shape():
    result = compare_attempts(
        native_run(), native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )
    assert set(result) == {"attempts", "flags", "paired_conclusion"}
    assert len(result["attempts"]) == 2
    for attempt in result["attempts"]:
        assert set(attempt) == {
            "source", "evidence_level", "identity", "starting_revision", "task_fingerprint",
            "task_fingerprint_kind", "outcome", "credited_step", "steps", "usage", "missing_fields",
        }
        assert set(attempt["identity"]) == {
            "attempt_id", "task_id", "benchmark_id", "arm", "trial", "repository", "issue", "kind",
        }


def test_inputs_are_not_mutated():
    left, right = native_run(), updraft_job()
    snapshot = json.dumps([left, right], sort_keys=True)
    compare_attempts(left, right, left_source="native_run", right_source="updraft_job")
    assert json.dumps([left, right], sort_keys=True) == snapshot


# --------------------------------------------------------------------------- #
# Review findings: updraft_outcome, redaction, structural protection, cost
# --------------------------------------------------------------------------- #


def _compare_left(job: dict[str, Any]) -> dict[str, Any]:
    return compare_attempts(
        job,
        updraft_job(id="stack#job-2", job_id="job-2"),
        left_source="updraft_job",
        right_source="updraft_job",
    )


def test_updraft_outcome_failed_is_a_failure_not_a_success():
    """A succeeded runner outcome with a failed updraft outcome is a failure."""
    result = _compare_left(updraft_job(updraft_outcome="failed"))
    attempt = result["attempts"][0]
    assert attempt["outcome"]["outcome_class"] == "failure"
    # A failure is a decided outcome, so a paired conclusion is still allowed.
    assert result["paired_conclusion"]["allowed"] is True


def test_updraft_outcome_not_attributable_is_unresolved():
    """No-op or cancelled jobs are unresolved and refuse a paired conclusion."""
    for updraft_outcome in ("nothing-to-do", "canceled", "publish-failed"):
        result = _compare_left(updraft_job(updraft_outcome=updraft_outcome))
        attempt = result["attempts"][0]
        assert attempt["outcome"]["outcome_class"] == "unresolved", updraft_outcome
        assert "outcome_unresolved" in flag_codes(result)
        assert result["paired_conclusion"]["level"] == "none"
        assert result["paired_conclusion"]["allowed"] is False
        assert result["paired_conclusion"]["reasons"]


def test_updraft_outcome_succeeded_with_succeeded_runner_is_success():
    result = _compare_left(updraft_job(updraft_outcome="succeeded"))
    assert result["attempts"][0]["outcome"]["outcome_class"] == "success"


def test_updraft_outcome_absent_keeps_the_runner_rule():
    """Inputs with only the contract's fields keep the previous behaviour."""
    result = _compare_left(updraft_job(outcome="succeeded"))
    assert "updraft_outcome" not in result["attempts"][0]["outcome"]
    assert result["attempts"][0]["outcome"]["outcome_class"] == "success"


def test_runner_failure_wins_over_a_succeeded_updraft_outcome():
    result = _compare_left(updraft_job(outcome="failed", updraft_outcome="succeeded"))
    assert result["attempts"][0]["outcome"]["outcome_class"] == "failure"


def _native_with_call(input_value: Any, output_value: Any) -> dict[str, Any]:
    return native_run(
        tool_transcript=[
            {
                "tool_use_id": "tu-1",
                "name": "call",
                "input": input_value,
                "output": output_value,
                "duration_ms": 1,
                "error": None,
            }
        ]
    )


def _compare_native(run: dict[str, Any]) -> dict[str, Any]:
    return compare_attempts(
        run, native_run(id="run-2"), left_source="native_run", right_source="native_run"
    )


def test_password_value_stops_at_a_semicolon():
    """`--password=hunter2xyz;` collects `hunter2xyz`, so its echo is scrubbed."""
    run = _native_with_call(
        {"cmd": "--password=hunter2xyz; echo done"},
        "the password hunter2xyz was echoed",
    )
    result = _compare_native(run)
    assert "hunter2xyz" not in json.dumps(result)


def test_quoted_password_value_is_collected_whole():
    """`password=\"correct horse battery\"` leaves no ` horse battery\"` behind."""
    run = _native_with_call({"cmd": 'password="correct horse battery"'}, "ok")
    result = _compare_native(run)
    document = json.dumps(result)
    assert "correct horse battery" not in document
    assert "horse" not in document
    assert "battery" not in document


def test_bearer_token_echo_is_scrubbed():
    """The bare token from `Authorization: Bearer <token>` cannot leak via an echo."""
    run = _native_with_call(
        {"Authorization": "Bearer sk-secret-token-123"},
        "echo of sk-secret-token-123 here",
    )
    result = _compare_native(run)
    assert "sk-secret-token-123" not in json.dumps(result)


def test_strings_nested_under_a_secret_key_are_collected():
    run = _native_with_call(
        {"api_key": {"deep": {"deeper": "sk-nested-secret"}}},
        "echo of sk-nested-secret",
    )
    result = _compare_native(run)
    assert "sk-nested-secret" not in json.dumps(result)


def test_secrets_are_scrubbed_longest_first():
    """A short secret that is a substring of a longer one leaves no remainder."""
    run = _native_with_call(
        {"api_key": "sk-ab", "other_key": "sk-abcdef"},
        "both sk-ab and sk-abcdef appear",
    )
    result = _compare_native(run)
    document = json.dumps(result)
    assert "sk-abcdef" not in document
    # The short secret is below the scrub length, so it is redacted where it
    # sits (under its secret key) but not scrubbed out of free text.
    assert result["attempts"][0]["steps"][0]["input"]["api_key"] == "***redacted***"


def test_tool_output_cannot_corrupt_the_verdict_fields():
    """`password=detail` in a tool output must not rewrite enum fields."""
    run = _native_with_call({"cmd": "x"}, "result: password=detail")
    result = _compare_native(run)
    attempt = result["attempts"][0]
    assert attempt["evidence_level"] == "detailed"
    assert attempt["outcome"]["outcome_class"] == "success"
    assert attempt["source"] == "native_run"
    assert result["paired_conclusion"]["level"] == "detailed"
    for flag in result["flags"]:
        assert not flag["code"].startswith("***redacted***")
        assert flag["severity"] in ("error", "warning", "info")


def test_password_none_and_success_do_not_corrupt_levels():
    run = _native_with_call({"cmd": "password=none"}, "password=success")
    result = _compare_native(run)
    attempt = result["attempts"][0]
    assert attempt["evidence_level"] == "detailed"
    assert attempt["outcome"]["outcome_class"] == "success"
    assert result["paired_conclusion"]["level"] == "detailed"


def test_free_form_echoes_are_still_scrubbed():
    """Protection is path-based: free-form content is scrubbed even when a
    key name collides with a structural field name."""
    run = _native_with_call(
        {"cmd": "password=detail", "note": "the word detail appears", "outcome": "password=none"},
        "ok",
    )
    result = _compare_native(run)
    step = result["attempts"][0]["steps"][0]
    assert step["input"]["note"] == "the word ***redacted*** appears"
    assert step["input"]["cmd"] == "password=***redacted***"
    # A colliding key name inside free-form input is still scrubbed.
    assert step["input"]["outcome"] == "password=***redacted***"


def test_missing_cost_inside_usage_is_named():
    result = _compare_left(updraft_job(telemetry={"input_tokens": 200}))
    attempt = result["attempts"][0]
    assert attempt["usage"] == {"input_tokens": 200}
    assert "usage.cost_usd" in attempt["missing_fields"]
    assert attempt["usage"].get("cost_usd") is None


def test_missing_cost_inside_native_metrics_is_named():
    run = native_run(metrics={"input_tokens": 100})
    result = _compare_native(run)
    attempt = result["attempts"][0]
    assert "usage.cost_usd" in attempt["missing_fields"]
    assert attempt["usage"].get("cost_usd") is None


def test_present_cost_is_not_named_missing():
    result = _compare_left(updraft_job())
    assert "usage.cost_usd" not in result["attempts"][0]["missing_fields"]
    result = _compare_native(native_run())
    assert "usage.cost_usd" not in result["attempts"][0]["missing_fields"]
