"""Trajectory comparison: normalizing and comparing two attempts (#122)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from nimbus.errors import AppError
from nimbus.trajectories import (
    REDACTED,
    TrajectoryRestrictedError,
    TrajectoryUnknownSourceError,
    compare_attempts,
)


def native_run(**overrides: Any) -> dict[str, Any]:
    """A native run record in the shape the issue contract describes."""
    base: dict[str, Any] = {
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
                "output": "contents",
                "duration_ms": 12,
                "error": None,
            },
            {
                "tool_use_id": "tu-2",
                "name": "write_file",
                "input": {"path": "a.py"},
                "output": "ok",
                "duration_ms": 30,
                "error": None,
            },
        ],
        "metrics": {"input_tokens": 100, "cost_usd": 0.5},
        "error": None,
    }
    base.update(overrides)
    return base


def updraft_job(**overrides: Any) -> dict[str, Any]:
    """An Updraft job record in the stored (snake_case) shape."""
    base: dict[str, Any] = {
        "id": "job-1",
        "stack": "updraft-prod",
        "job_id": "job-1",
        "tenant_id": "t-1",
        "repository": "acme/app",
        "issue": 12,
        "kind": "implement",
        "status": "finished",
        "outcome": "succeeded",
        "verification_passed": True,
        "tags": {
            "benchmark_id": "bench-1",
            "task_id": "task-1",
            "team": "arm-a",
            "trial": 1,
        },
        "ran": {"base_sha": "abc123", "issue_fingerprint": "fp-1"},
        "steps": [
            {
                "kind": "implement",
                "agent": "main",
                "adapter": "claude",
                "model": "model-a",
                "effort": "high",
                "model_source": "pool",
                "run_id": "step-run-1",
                "usage": {"input_tokens": 10},
                "outcome": "succeeded",
                "verification_passed": True,
                "publication": None,
                "review": None,
            },
            {
                "kind": "review",
                "agent": "rev",
                "adapter": "codex",
                "model": "reviewer-x",
                "run_id": "step-run-2",
            },
        ],
        "telemetry": {"inputTokens": 1000, "costUsd": 1.5},
    }
    base.update(overrides)
    return base


def compare(left: Any, right: Any, **kwargs: Any) -> dict[str, Any]:
    kwargs.setdefault("left_source", "native_run")
    kwargs.setdefault("right_source", "native_run")
    return compare_attempts(left, right, **kwargs)


def flag_codes(result: dict[str, Any]) -> list[str]:
    return [flag["code"] for flag in result["flags"]]


# ---------------------------------------------------------------------------
# Native normalization
# ---------------------------------------------------------------------------


def test_native_identity_and_outcome() -> None:
    result = compare(native_run(), native_run(id="run-2"))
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
    assert attempt["outcome"] == {
        "status": "completed",
        "error": None,
        "outcome_class": "success",
    }
    assert attempt["credited_step"] is None
    assert attempt["usage"] == {"input_tokens": 100, "cost_usd": 0.5}


@pytest.mark.parametrize(
    ("status_value", "expected"),
    [
        ("completed", "success"),
        ("error", "failure"),
        ("cancelled", "unresolved"),
        ("running", "unresolved"),
        (None, "unresolved"),
    ],
)
def test_native_outcome_class(status_value: Any, expected: str) -> None:
    result = compare(native_run(status=status_value), native_run(id="run-2"))
    assert result["attempts"][0]["outcome"]["outcome_class"] == expected


def test_native_steps_preserve_order_and_source_ids() -> None:
    result = compare(native_run(), native_run(id="run-2"))
    steps = result["attempts"][0]["steps"]
    assert [step["source_id"] for step in steps] == ["tu-1", "tu-2"]
    assert [step["name"] for step in steps] == ["read_file", "write_file"]
    assert steps[0]["input"] == {"path": "a.py"}
    assert steps[0]["output"] == "contents"
    assert steps[0]["duration_ms"] == 12
    assert all(step["credited"] is False for step in steps)
    # A successful call records error=None, which the literal None-rule names.
    assert steps[0]["missing_fields"] == ["error"]


def test_native_step_missing_fields() -> None:
    run = native_run(
        tool_transcript=[{"tool_use_id": "tu-1", "name": "read_file"}],
    )
    result = compare(run, native_run(id="run-2"))
    step = result["attempts"][0]["steps"][0]
    assert step["missing_fields"] == ["input", "output", "duration_ms", "error"]


@pytest.mark.parametrize(
    ("transcript", "metrics", "expected"),
    [
        ([{"tool_use_id": "t"}], None, "detailed"),
        ([], {"input_tokens": 1}, "aggregate"),
        (None, {"input_tokens": 1}, "aggregate"),
        ([], {}, "identity_only"),
        (None, None, "identity_only"),
        ({"not": "a list"}, None, "identity_only"),
    ],
)
def test_native_evidence_level(transcript: Any, metrics: Any, expected: str) -> None:
    run = native_run(tool_transcript=transcript, metrics=metrics)
    result = compare(run, native_run(id="run-2"))
    assert result["attempts"][0]["evidence_level"] == expected


def test_native_fingerprint_from_prompts() -> None:
    left = compare(native_run(), native_run(id="run-2"))
    right = compare(native_run(), native_run(id="run-2", user_prompt="Other prompt."))
    fp_left = left["attempts"][0]["task_fingerprint"]
    fp_right = right["attempts"][1]["task_fingerprint"]
    assert isinstance(fp_left, str) and len(fp_left) == 16
    assert fp_left != fp_right
    # Same prompts fingerprint identically across calls.
    again = compare(native_run(), native_run(id="run-2"))
    assert again["attempts"][0]["task_fingerprint"] == fp_left


def test_native_fingerprint_absent_without_prompts() -> None:
    run = native_run(system_prompt=None, user_prompt=None)
    result = compare(run, native_run(id="run-2"))
    attempt = result["attempts"][0]
    assert attempt["task_fingerprint"] is None
    assert "task_fingerprint" in attempt["missing_fields"]


def test_native_missing_fields_name_absent_values() -> None:
    run = native_run(config={"user": "alice"}, model_id=None, metrics=None)
    result = compare(run, native_run(id="run-2"))
    missing = result["attempts"][0]["missing_fields"]
    assert "task_id" in missing
    assert "arm" in missing
    assert "usage" in missing
    # Fields the contract fixes at None for native runs are absent evidence too.
    for name in ("benchmark_id", "trial", "repository", "issue", "kind",
                 "starting_revision", "credited_step"):
        assert name in missing
    # No invented model and no fabricated zero cost.
    attempt = result["attempts"][0]
    assert attempt["identity"]["arm"] is None
    assert attempt["usage"] is None


def test_native_top_level_enriched_fields_are_ignored() -> None:
    """Enriched top-level fields are not part of the native input contract."""
    run = native_run(task_id="injected", arm="injected", trial=3, base_sha="x",
                     issue_fingerprint="y", outcome="succeeded")
    result = compare(run, native_run(id="run-2"))
    attempt = result["attempts"][0]
    assert attempt["identity"]["task_id"] == "case-1"
    assert attempt["identity"]["arm"] == "model-a"
    assert attempt["identity"]["trial"] is None
    assert attempt["starting_revision"] is None
    assert attempt["task_fingerprint"] != "y"


# ---------------------------------------------------------------------------
# Updraft normalization
# ---------------------------------------------------------------------------


def test_updraft_identity_and_outcome() -> None:
    result = compare(
        updraft_job(), updraft_job(id="job-2"),
        left_source="updraft_job", right_source="updraft_job",
    )
    attempt = result["attempts"][0]
    assert attempt["source"] == "updraft_job"
    assert attempt["identity"] == {
        "attempt_id": "job-1",
        "task_id": "task-1",
        "benchmark_id": "bench-1",
        "arm": "arm-a",
        "trial": 1,
        "repository": "acme/app",
        "issue": 12,
        "kind": "implement",
    }
    assert attempt["starting_revision"] == "abc123"
    assert attempt["task_fingerprint"] == "fp-1"
    assert attempt["task_fingerprint_kind"] == "issue"
    assert attempt["outcome"] == {
        "status": "finished",
        "outcome": "succeeded",
        "verification_passed": True,
        "outcome_class": "success",
    }
    assert attempt["usage"] == {"inputTokens": 1000, "costUsd": 1.5}
    assert attempt["evidence_level"] == "step_summary"


def test_updraft_arm_falls_back_to_tags_arm() -> None:
    job = updraft_job(tags={"task_id": "task-1", "arm": "arm-b", "trial": 2})
    result = compare(job, updraft_job(id="job-2"),
                     left_source="updraft_job", right_source="updraft_job")
    assert result["attempts"][0]["identity"]["arm"] == "arm-b"
    assert result["attempts"][0]["identity"]["trial"] == 2


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ("succeeded", "success"),
        ("failed", "failure"),
        ("timed_out", "failure"),
        ("cancelled", "unresolved"),
        (None, "unresolved"),
    ],
)
def test_updraft_outcome_class(outcome: Any, expected: str) -> None:
    result = compare(
        updraft_job(outcome=outcome), updraft_job(id="job-2"),
        left_source="updraft_job", right_source="updraft_job",
    )
    assert result["attempts"][0]["outcome"]["outcome_class"] == expected


def test_updraft_steps_preserve_order_source_ids_and_whitelist() -> None:
    job = updraft_job()
    job["steps"][0]["unknown_extra"] = "must not be copied"
    job["steps"][0]["secret_note"] = "also not copied"
    result = compare(job, updraft_job(id="job-2"),
                     left_source="updraft_job", right_source="updraft_job")
    steps = result["attempts"][0]["steps"]
    assert [step["source_id"] for step in steps] == ["step-run-1", "step-run-2"]
    assert [step["kind"] for step in steps] == ["implement", "review"]
    assert "unknown_extra" not in steps[0]
    assert "secret_note" not in steps[0]
    assert steps[0]["model"] == "model-a"
    assert steps[0]["effort"] == "high"
    assert steps[0]["usage"] == {"input_tokens": 10}
    # The sparse second step names its absent fields.
    assert "effort" in steps[1]["missing_fields"]
    assert "usage" in steps[1]["missing_fields"]


def test_updraft_credited_step_is_first_implement() -> None:
    result = compare(
        updraft_job(), updraft_job(id="job-2"),
        left_source="updraft_job", right_source="updraft_job",
    )
    attempt = result["attempts"][0]
    assert attempt["credited_step"] == {
        "index": 0,
        "source_id": "step-run-1",
        "kind": "implement",
        "agent": "main",
        "model": "model-a",
        "effort": "high",
    }
    assert attempt["steps"][0]["credited"] is True
    assert attempt["steps"][1]["credited"] is False


def test_updraft_credited_step_prefers_first_author_step() -> None:
    job = updraft_job(
        steps=[
            {"kind": "review", "agent": "rev", "run_id": "r0"},
            {"kind": "revision", "agent": "main", "run_id": "r1", "model": "m"},
            {"kind": "implement", "agent": "main", "run_id": "r2"},
        ]
    )
    result = compare(job, updraft_job(id="job-2"),
                     left_source="updraft_job", right_source="updraft_job")
    attempt = result["attempts"][0]
    assert attempt["credited_step"]["index"] == 1
    assert attempt["credited_step"]["kind"] == "revision"
    assert [step["credited"] for step in attempt["steps"]] == [False, True, False]


def test_updraft_review_job_credits_first_review_step() -> None:
    job = updraft_job(
        kind="review",
        steps=[
            {"kind": "implement", "agent": "main", "run_id": "r0"},
            {"kind": "review", "agent": "rev", "run_id": "r1", "model": "reviewer-x"},
            {"kind": "review", "agent": "rev2", "run_id": "r2"},
        ],
    )
    result = compare(job, updraft_job(id="job-2"),
                     left_source="updraft_job", right_source="updraft_job")
    attempt = result["attempts"][0]
    assert attempt["credited_step"]["index"] == 1
    assert attempt["credited_step"]["kind"] == "review"
    assert attempt["credited_step"]["source_id"] == "r1"


def test_updraft_no_author_step_means_no_credited_step() -> None:
    job = updraft_job(steps=[{"kind": "review", "agent": "rev", "run_id": "r0"}])
    result = compare(job, updraft_job(id="job-2"),
                     left_source="updraft_job", right_source="updraft_job")
    attempt = result["attempts"][0]
    assert attempt["credited_step"] is None
    assert "credited_step" in attempt["missing_fields"]
    assert all(step["credited"] is False for step in attempt["steps"])


@pytest.mark.parametrize(
    ("job", "expected_id"),
    [
        (updraft_job(), "job-1"),
        (updraft_job(id=None), "updraft-prod#job-1"),
        (updraft_job(id=None, stack=None), "job-1"),
        (updraft_job(id=None, stack=None, job_id=None), None),
    ],
)
def test_updraft_attempt_id_fallbacks(job: dict[str, Any], expected_id: Any) -> None:
    result = compare(job, updraft_job(id="job-2"),
                     left_source="updraft_job", right_source="updraft_job")
    assert result["attempts"][0]["identity"]["attempt_id"] == expected_id


@pytest.mark.parametrize(
    ("steps", "telemetry", "expected"),
    [
        ([{"kind": "implement"}], None, "step_summary"),
        ([], {"costUsd": 1.0}, "aggregate"),
        (None, {"costUsd": 1.0}, "aggregate"),
        ([], {}, "identity_only"),
        (None, None, "identity_only"),
    ],
)
def test_updraft_evidence_level(steps: Any, telemetry: Any, expected: str) -> None:
    job = updraft_job(steps=steps, telemetry=telemetry)
    result = compare(job, updraft_job(id="job-2"),
                     left_source="updraft_job", right_source="updraft_job")
    assert result["attempts"][0]["evidence_level"] == expected


def test_updraft_missing_fields_and_no_invented_cost() -> None:
    job = updraft_job(tags={}, ran={}, telemetry=None, steps=None)
    result = compare(job, updraft_job(id="job-2"),
                     left_source="updraft_job", right_source="updraft_job")
    attempt = result["attempts"][0]
    for name in ("task_id", "benchmark_id", "arm", "trial", "starting_revision",
                 "task_fingerprint", "usage", "steps"):
        if name == "steps":
            continue
        assert name in attempt["missing_fields"], name
    assert attempt["usage"] is None  # missing cost is not reported as 0
    assert attempt["steps"] == []
    assert attempt["identity"]["arm"] is None  # no invented model/arm


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


def test_redaction_of_secret_keys_and_password_strings() -> None:
    secret = "sk-live-9f8e7d6c"
    run = native_run(
        tool_transcript=[
            {
                "tool_use_id": "tu-1",
                "name": "call_api",
                "input": {
                    "api_key": secret,
                    "Authorization": f"Bearer {secret}",
                    "nested": {"API_KEY": secret, "password": None},
                    "url": f"https://x.test/?password={secret}&a=1",
                    "command": f"curl -p 'password={secret}'",
                },
                "output": f"token={secret}",
                "duration_ms": 5,
                "error": None,
            }
        ],
        metrics={"api_key": secret, "cost_usd": 0.5},
        error=f"failed with password={secret}",
    )
    result = compare(run, native_run(id="run-2"))
    dumped = json.dumps(result)
    assert secret not in dumped
    step_input = result["attempts"][0]["steps"][0]["input"]
    assert step_input["api_key"] == REDACTED
    assert step_input["Authorization"] == REDACTED
    assert step_input["nested"]["API_KEY"] == REDACTED
    # A secret key holding None stays None so missing_fields stays truthful.
    assert step_input["nested"]["password"] is None
    assert "redact" in step_input["api_key"] or "***" in step_input["api_key"]
    assert secret not in step_input["url"]
    assert secret not in step_input["command"]
    assert result["attempts"][0]["usage"]["api_key"] == REDACTED
    assert result["attempts"][0]["usage"]["cost_usd"] == 0.5
    assert secret not in result["attempts"][0]["outcome"]["error"]


def test_redaction_marker_present_and_secret_absent_in_updraft_steps() -> None:
    secret = "hunter2"
    job = updraft_job()
    job["steps"][0]["usage"] = {"password": f"password={secret}", "api_key": secret}
    job["telemetry"] = {"note": f"Authorization: {secret}", "api_key": secret}
    result = compare(job, updraft_job(id="job-2"),
                     left_source="updraft_job", right_source="updraft_job")
    dumped = json.dumps(result)
    assert secret not in dumped
    assert REDACTED in dumped


def test_redaction_leaves_ordinary_values_untouched() -> None:
    run = native_run(user_prompt="Tell me about passwords in general.")
    result = compare(run, native_run(id="run-2"))
    attempt = result["attempts"][0]
    assert attempt["steps"][0]["output"] == "contents"
    assert attempt["usage"] == {"input_tokens": 100, "cost_usd": 0.5}


def test_redaction_of_quoted_password_values() -> None:
    secret = "hunter 2"
    run = native_run(
        tool_transcript=[
            {
                "tool_use_id": "tu-1",
                "name": "connect",
                "input": {"dsn": f'password="{secret}" host=db'},
                "output": f"connected with password='{secret}'",
                "duration_ms": 5,
                "error": None,
            }
        ]
    )
    result = compare(run, native_run(id="run-2"))
    dumped = json.dumps(result)
    assert secret not in dumped
    step = result["attempts"][0]["steps"][0]
    assert step["input"]["dsn"] == 'password=' + REDACTED + " host=db"
    assert step["output"] == "connected with password=" + REDACTED
    # The quoted value is collected without its quotes, so an unquoted echo of
    # the same secret elsewhere is scrubbed too.
    assert REDACTED in dumped


# ---------------------------------------------------------------------------
# Access checks
# ---------------------------------------------------------------------------


def test_native_access_restricted_names_only_the_side() -> None:
    with pytest.raises(AppError) as excinfo:
        compare(native_run(), native_run(id="run-2"), viewer_user="bob")
    error = excinfo.value
    assert error.code == "trajectory_restricted"
    assert error.message == "The left attempt is not available to you"
    assert "run-1" not in error.message
    assert "run-2" not in error.message
    assert error.detail is None


def test_native_access_restricted_on_right_side() -> None:
    with pytest.raises(AppError) as excinfo:
        compare(
            native_run(config={"user": "alice", "case_id": "case-1"}),
            native_run(id="run-2", config={"user": "carol", "case_id": "case-1"}),
            viewer_user="alice",
        )
    assert excinfo.value.code == "trajectory_restricted"
    assert excinfo.value.message == "The right attempt is not available to you"


def test_native_access_allowed_for_owner_and_anonymous_viewer() -> None:
    result = compare(native_run(), native_run(id="run-2"), viewer_user="alice")
    assert len(result["attempts"]) == 2
    result = compare(native_run(), native_run(id="run-2"))
    assert len(result["attempts"]) == 2


def test_native_access_fails_closed_when_owner_missing() -> None:
    with pytest.raises(AppError) as excinfo:
        compare(native_run(config={"case_id": "case-1"}), native_run(id="run-2"),
                viewer_user="alice")
    assert excinfo.value.code == "trajectory_restricted"


def test_updraft_access_checked_against_viewer_tenants() -> None:
    with pytest.raises(AppError) as excinfo:
        compare(updraft_job(), updraft_job(id="job-2"),
                left_source="updraft_job", right_source="updraft_job",
                viewer_tenants=["t-2"])
    assert excinfo.value.code == "trajectory_restricted"
    assert excinfo.value.message == "The left attempt is not available to you"

    result = compare(updraft_job(), updraft_job(id="job-2", tenant_id="t-2"),
                     left_source="updraft_job", right_source="updraft_job",
                     viewer_tenants=["t-1", "t-2"])
    assert len(result["attempts"]) == 2


def test_updraft_access_fails_closed_when_tenant_missing() -> None:
    with pytest.raises(AppError) as excinfo:
        compare(updraft_job(tenant_id=None), updraft_job(id="job-2"),
                left_source="updraft_job", right_source="updraft_job",
                viewer_tenants=["t-1"])
    assert excinfo.value.code == "trajectory_restricted"


def test_updraft_access_unrestricted_without_viewer_tenants() -> None:
    result = compare(updraft_job(), updraft_job(id="job-2"),
                     left_source="updraft_job", right_source="updraft_job")
    assert len(result["attempts"]) == 2


def test_mixed_pair_checks_each_side_by_its_own_rule() -> None:
    with pytest.raises(AppError) as excinfo:
        compare(native_run(), updraft_job(),
                right_source="updraft_job", viewer_user="bob")
    assert excinfo.value.message == "The left attempt is not available to you"

    with pytest.raises(AppError) as excinfo:
        compare(native_run(), updraft_job(),
                right_source="updraft_job", viewer_tenants=["t-9"])
    assert excinfo.value.message == "The right attempt is not available to you"


def test_unknown_source_raises_on_either_side() -> None:
    with pytest.raises(AppError) as excinfo:
        compare(native_run(), native_run(id="run-2"), left_source="mystery")
    assert excinfo.value.code == "trajectory_unknown_source"

    with pytest.raises(AppError) as excinfo:
        compare(native_run(), native_run(id="run-2"), right_source="mystery")
    assert excinfo.value.code == "trajectory_unknown_source"

    assert issubclass(TrajectoryUnknownSourceError, AppError)
    assert issubclass(TrajectoryRestrictedError, AppError)


def test_access_checked_before_normalization() -> None:
    """A restricted side raises even when the other side is malformed."""
    with pytest.raises(AppError) as excinfo:
        compare("not a mapping", native_run(), viewer_user="alice")
    assert excinfo.value.code == "trajectory_restricted"


# ---------------------------------------------------------------------------
# Leniency for malformed records
# ---------------------------------------------------------------------------


def test_non_mapping_records_normalize_to_empty_attempts() -> None:
    result = compare(None, "junk")
    left, right = result["attempts"]
    assert left["identity"]["attempt_id"] is None
    assert left["steps"] == []
    assert left["evidence_level"] == "identity_only"
    assert right["identity"]["attempt_id"] is None


def test_non_mapping_transcript_entries_keep_their_positions() -> None:
    run = native_run(tool_transcript=["junk", {"tool_use_id": "tu-9", "name": "n"}])
    result = compare(run, native_run(id="run-2"))
    steps = result["attempts"][0]["steps"]
    assert len(steps) == 2
    assert steps[0]["source_id"] is None
    assert steps[1]["source_id"] == "tu-9"


# ---------------------------------------------------------------------------
# Flags
# ---------------------------------------------------------------------------


def test_same_attempt_flag() -> None:
    result = compare(native_run(), native_run())
    assert "same_attempt" in flag_codes(result)
    # Different sources never count as the same attempt.
    mixed = compare(native_run(id="same"), updraft_job(id="same"),
                    right_source="updraft_job")
    assert "same_attempt" not in flag_codes(mixed)
    # Missing ids cannot establish sameness.
    anonymous = compare(native_run(id=None), native_run(id=None))
    assert "same_attempt" not in flag_codes(anonymous)


def test_different_task_flag_from_task_ids() -> None:
    result = compare(
        native_run(config={"user": "alice", "case_id": "case-1"}),
        native_run(id="run-2", config={"user": "alice", "case_id": "case-2"}),
    )
    assert "different_task" in flag_codes(result)


def test_different_task_flag_from_fingerprints() -> None:
    result = compare(native_run(), native_run(id="run-2", user_prompt="Different."))
    # Same case_id but differing same-kind fingerprints: differing wins.
    assert "different_task" in flag_codes(result)


def test_different_task_flag_from_repository_and_issue() -> None:
    result = compare(
        updraft_job(), updraft_job(id="job-2", issue=99),
        left_source="updraft_job", right_source="updraft_job",
    )
    assert "different_task" in flag_codes(result)


def test_unverifiable_task_flag() -> None:
    left = native_run(config={"user": "alice"}, system_prompt=None, user_prompt=None)
    right = native_run(id="run-2", config={"user": "alice"},
                       system_prompt=None, user_prompt=None)
    result = compare(left, right)
    assert "unverifiable_task" in flag_codes(result)
    assert "different_task" not in flag_codes(result)


def test_task_verified_by_equal_fingerprints_across_sources() -> None:
    """Same-kind equal fingerprints verify even when task ids are absent."""
    left = updraft_job(tags={}, ran={"base_sha": "abc123", "issue_fingerprint": "fp-1"})
    right = updraft_job(id="job-2", tags={},
                        ran={"base_sha": "abc123", "issue_fingerprint": "fp-1"})
    result = compare(left, right, left_source="updraft_job", right_source="updraft_job")
    assert "unverifiable_task" not in flag_codes(result)
    assert "different_task" not in flag_codes(result)


def test_different_starting_revision_flag() -> None:
    result = compare(
        updraft_job(), updraft_job(id="job-2", ran={"base_sha": "def456",
                                                    "issue_fingerprint": "fp-1"}),
        left_source="updraft_job", right_source="updraft_job",
    )
    assert "different_starting_revision" in flag_codes(result)


def test_unverifiable_starting_revision_flag() -> None:
    result = compare(
        updraft_job(), updraft_job(id="job-2", ran={"issue_fingerprint": "fp-1"}),
        left_source="updraft_job", right_source="updraft_job",
    )
    assert "unverifiable_starting_revision" in flag_codes(result)


def test_two_native_runs_are_exempt_from_revision_checks() -> None:
    result = compare(native_run(), native_run(id="run-2"))
    assert "different_starting_revision" not in flag_codes(result)
    assert "unverifiable_starting_revision" not in flag_codes(result)


def test_mixed_pair_has_unverifiable_starting_revision() -> None:
    result = compare(native_run(), updraft_job(), right_source="updraft_job")
    assert "unverifiable_starting_revision" in flag_codes(result)


def test_mixed_evidence_levels_flag() -> None:
    result = compare(native_run(), native_run(id="run-2", tool_transcript=None,
                                              metrics=None))
    assert "mixed_evidence_levels" in flag_codes(result)
    flag = next(f for f in result["flags"] if f["code"] == "mixed_evidence_levels")
    assert set(flag) == {"code", "severity", "message"}

    same = compare(native_run(), native_run(id="run-2"))
    assert "mixed_evidence_levels" not in flag_codes(same)


def test_outcome_unresolved_flag() -> None:
    result = compare(native_run(status="cancelled"), native_run(id="run-2"))
    assert "outcome_unresolved" in flag_codes(result)
    decided = compare(native_run(), native_run(id="run-2", status="error"))
    assert "outcome_unresolved" not in flag_codes(decided)


def test_mismatches_do_not_raise() -> None:
    result = compare(
        native_run(config={"user": "alice", "case_id": "case-1"}),
        native_run(id="run-2", config={"user": "alice", "case_id": "case-2"},
                   status="cancelled"),
    )
    assert isinstance(result, dict)


# ---------------------------------------------------------------------------
# Paired conclusion
# ---------------------------------------------------------------------------


def test_refusal_shape_is_exact() -> None:
    result = compare(native_run(), native_run())
    conclusion = result["paired_conclusion"]
    assert conclusion["level"] == "none"
    assert conclusion["allowed"] is False
    assert conclusion["reasons"]  # non-empty
    assert set(conclusion) == {"level", "allowed", "reasons"}


def test_detailed_conclusion_for_two_detailed_native_runs() -> None:
    result = compare(native_run(), native_run(id="run-2"))
    conclusion = result["paired_conclusion"]
    assert conclusion == {"level": "detailed", "allowed": True, "reasons": []}


def test_outcome_only_when_evidence_is_not_detailed() -> None:
    result = compare(
        native_run(tool_transcript=None), native_run(id="run-2", tool_transcript=None)
    )
    conclusion = result["paired_conclusion"]
    assert conclusion["level"] == "outcome_only"
    assert conclusion["allowed"] is True


def test_updraft_pair_allowed_at_outcome_only() -> None:
    result = compare(
        updraft_job(), updraft_job(id="job-2", tags={
            "benchmark_id": "bench-1", "task_id": "task-1", "team": "arm-b", "trial": 2,
        }),
        left_source="updraft_job", right_source="updraft_job",
    )
    conclusion = result["paired_conclusion"]
    assert conclusion["allowed"] is True
    assert conclusion["level"] == "outcome_only"


def test_mixed_pair_cannot_support_paired_conclusion() -> None:
    result = compare(native_run(), updraft_job(), right_source="updraft_job")
    conclusion = result["paired_conclusion"]
    assert conclusion["level"] == "none"
    assert conclusion["allowed"] is False
    assert conclusion["reasons"]


def test_unresolved_outcome_refuses_conclusion() -> None:
    result = compare(native_run(status="running"), native_run(id="run-2"))
    conclusion = result["paired_conclusion"]
    assert conclusion["allowed"] is False
    assert any("outcome" in reason for reason in conclusion["reasons"])


def test_repeated_trials_of_one_task_can_be_compared() -> None:
    """Repeated trials: same task and arm, different trial numbers."""
    left = updraft_job(tags={"benchmark_id": "b", "task_id": "task-1",
                             "team": "arm-a", "trial": 1})
    right = updraft_job(id="job-2", tags={"benchmark_id": "b", "task_id": "task-1",
                                          "team": "arm-a", "trial": 2})
    result = compare(left, right, left_source="updraft_job", right_source="updraft_job")
    assert "same_attempt" not in flag_codes(result)
    assert result["paired_conclusion"]["allowed"] is True
    assert result["attempts"][0]["identity"]["trial"] == 1
    assert result["attempts"][1]["identity"]["trial"] == 2


def test_identical_job_is_same_attempt() -> None:
    result = compare(updraft_job(), updraft_job(),
                     left_source="updraft_job", right_source="updraft_job")
    assert "same_attempt" in flag_codes(result)
    assert result["paired_conclusion"]["allowed"] is False


def test_mixed_evidence_never_supports_detailed_conclusion() -> None:
    """One detailed side and one aggregate side: allowed but outcome-only."""
    left = native_run()
    right = native_run(id="run-2", tool_transcript=None)
    result = compare(left, right)
    conclusion = result["paired_conclusion"]
    assert conclusion["allowed"] is True
    assert conclusion["level"] == "outcome_only"
    assert "mixed_evidence_levels" in flag_codes(result)


# ---------------------------------------------------------------------------
# Export document shape
# ---------------------------------------------------------------------------


def test_result_is_json_round_trip_identical() -> None:
    result = compare(native_run(), updraft_job(), right_source="updraft_job")
    assert json.loads(json.dumps(result)) == result
    assert set(result) == {"attempts", "flags", "paired_conclusion"}
    assert len(result["attempts"]) == 2
    for attempt in result["attempts"]:
        assert set(attempt) == {
            "source", "evidence_level", "identity", "starting_revision",
            "task_fingerprint", "task_fingerprint_kind", "outcome",
            "credited_step", "steps", "usage", "missing_fields",
        }
        assert set(attempt["identity"]) == {
            "attempt_id", "task_id", "benchmark_id", "arm", "trial",
            "repository", "issue", "kind",
        }


def test_result_of_two_updraft_jobs_round_trips() -> None:
    result = compare(updraft_job(), updraft_job(id="job-2"),
                     left_source="updraft_job", right_source="updraft_job")
    assert json.loads(json.dumps(result)) == result
