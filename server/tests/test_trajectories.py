"""Trajectory comparison: two attempts normalized, flagged and concluded (#122)."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

import pytest

from nimbus.trajectories import (
    NATIVE_RUN,
    UPDRAFT_JOB,
    TrajectoryRestricted,
    TrajectoryUnknownSource,
    compare_attempts,
)

BASE_SHA = "a" * 40
ISSUE_FINGERPRINT = "b" * 16
MARKER = "***redacted***"

ATTEMPT_KEYS = {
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
IDENTITY_KEYS = {
    "attempt_id",
    "task_id",
    "benchmark_id",
    "arm",
    "trial",
    "repository",
    "issue",
    "kind",
}


def native_run(**overrides: Any) -> dict[str, Any]:
    """A native run as the contract records it."""
    run = {
        "id": "run-1",
        "status": "completed",
        "config": {"user": "alice", "case_id": "case-1"},
        "model_id": "model-a",
        "system_prompt": "sys",
        "user_prompt": "user",
        "tool_transcript": [
            {
                "tool_use_id": "tu-1",
                "name": "read",
                "input": {"path": "a.py"},
                "output": "content",
                "duration_ms": 12,
                "error": None,
            }
        ],
        "metrics": {"input_tokens": 100, "cost_usd": 0.5},
        "error": None,
    }
    run.update(overrides)
    return run


def updraft_job(**overrides: Any) -> dict[str, Any]:
    """An Updraft job as the contract records it."""
    job = {
        "id": "stack#job-1",
        "stack": "stack",
        "job_id": "job-1",
        "tenant_id": "t-1",
        "repository": "acme/app",
        "issue": 12,
        "kind": "implement",
        "status": "finished",
        "outcome": "succeeded",
        "verification_passed": True,
        "tags": {"benchmark_id": "bench-1", "task_id": "case-1", "team": "arm-a", "trial": 1},
        "ran": {"base_sha": BASE_SHA, "issue_fingerprint": ISSUE_FINGERPRINT},
        "steps": [
            {
                "kind": "implement",
                "agent": "main",
                "adapter": "claude",
                "model": "model-a",
                "effort": "high",
                "model_source": "catalog",
                "run_id": "run-1",
                "usage": {"cost_usd": 1.5},
                "outcome": "succeeded",
                "verification_passed": True,
                "publication": "published",
                "review": None,
            },
            {"kind": "review", "agent": "rev", "model": "reviewer-x", "run_id": "run-2"},
        ],
        "telemetry": {"input_tokens": 1000, "cost_usd": 1.5},
    }
    job.update(overrides)
    return job


def compare_native(left: Any, right: Any, **kwargs: Any) -> dict[str, Any]:
    return compare_attempts(left, right, left_source=NATIVE_RUN, right_source=NATIVE_RUN, **kwargs)


def compare_updraft(left: Any, right: Any, **kwargs: Any) -> dict[str, Any]:
    return compare_attempts(
        left, right, left_source=UPDRAFT_JOB, right_source=UPDRAFT_JOB, **kwargs
    )


def compare_mixed(left: Any, right: Any, **kwargs: Any) -> dict[str, Any]:
    return compare_attempts(left, right, left_source=NATIVE_RUN, right_source=UPDRAFT_JOB, **kwargs)


def codes(result: dict[str, Any]) -> list[str]:
    """The flag codes of a comparison result, in order."""
    return [flag["code"] for flag in result["flags"]]


def severities(result: dict[str, Any]) -> dict[str, str]:
    return {flag["code"]: flag["severity"] for flag in result["flags"]}


# --------------------------------------------------------------------------- #
# Native normalization
# --------------------------------------------------------------------------- #


def test_native_attempt_normalizes_identity_outcome_and_steps():
    result = compare_native(native_run(), native_run(id="run-2"))
    left = result["attempts"][0]

    assert set(left) == ATTEMPT_KEYS
    assert left["source"] == "native_run"
    assert left["evidence_level"] == "detailed"
    assert set(left["identity"]) == IDENTITY_KEYS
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
    assert left["outcome"] == {
        "status": "completed",
        "error": None,
        "outcome_class": "success",
    }
    assert left["credited_step"] is None
    assert left["usage"] == {"input_tokens": 100, "cost_usd": 0.5}

    step = left["steps"][0]
    assert step["source_id"] == "tu-1"
    assert step["name"] == "read"
    assert step["input"] == {"path": "a.py"}
    assert step["output"] == "content"
    assert step["duration_ms"] == 12
    assert step["error"] is None
    assert step["credited"] is False
    assert step["missing_fields"] == ["error"]

    assert left["missing_fields"] == [
        "benchmark_id",
        "trial",
        "repository",
        "issue",
        "kind",
        "starting_revision",
        "credited_step",
    ]


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("completed", "success"),
        ("error", "failure"),
        ("cancelled", "unresolved"),
        (None, "unresolved"),
        ("running", "unresolved"),
    ],
)
def test_native_outcome_classes(status: Any, expected: str):
    result = compare_native(native_run(status=status), native_run(id="run-2"))
    outcome = result["attempts"][0]["outcome"]
    assert outcome["status"] == status
    assert outcome["outcome_class"] == expected


@pytest.mark.parametrize(
    ("transcript", "metrics", "expected"),
    [
        ("default", "default", "detailed"),
        ([], "default", "aggregate"),
        (None, "default", "aggregate"),
        (None, None, "identity_only"),
        (None, {}, "identity_only"),
        (None, "junk", "identity_only"),
        ("default", None, "detailed"),
    ],
)
def test_native_evidence_levels(transcript: Any, metrics: Any, expected: str):
    overrides = {}
    if transcript != "default":
        overrides["tool_transcript"] = transcript
    if metrics != "default":
        overrides["metrics"] = metrics
    result = compare_native(native_run(**overrides), native_run(id="run-2"))
    attempt = result["attempts"][0]
    assert attempt["evidence_level"] == expected
    if expected == "identity_only":
        assert attempt["usage"] is None
        assert "usage" in attempt["missing_fields"]


def test_native_steps_preserve_order_source_ids_and_missing_fields():
    transcript = [
        {
            "tool_use_id": "tu-1",
            "name": "read",
            "input": {},
            "output": "o",
            "duration_ms": 1,
            "error": None,
        },
        {"tool_use_id": "tu-2", "name": "write", "input": {}, "output": "o"},
        "junk",
    ]
    result = compare_native(native_run(tool_transcript=transcript), native_run(id="run-2"))
    steps = result["attempts"][0]["steps"]

    assert [step["source_id"] for step in steps] == ["tu-1", "tu-2"]
    assert steps[0]["missing_fields"] == ["error"]
    assert steps[1]["missing_fields"] == ["duration_ms", "error"]
    assert steps[1]["duration_ms"] is None
    assert all(step["credited"] is False for step in steps)


def test_native_ignores_enriched_top_level_fields():
    run = native_run(
        id="run-9",
        task_id="bogus-task",
        arm="bogus-arm",
        trial=99,
        base_sha="bogus-sha",
        issue_fingerprint="bogus-fp",
        outcome="succeeded",
    )
    result = compare_native(run, native_run(id="run-2"))
    left = result["attempts"][0]

    assert left["identity"]["task_id"] == "case-1"
    assert left["identity"]["arm"] == "model-a"
    assert left["identity"]["trial"] is None
    assert left["starting_revision"] is None
    assert left["task_fingerprint_kind"] == "prompt"
    assert left["outcome"] == {
        "status": "completed",
        "error": None,
        "outcome_class": "success",
    }


def test_native_missing_fields_are_named_never_invented():
    run = native_run(
        id=None,
        config=None,
        model_id=None,
        system_prompt=None,
        user_prompt=None,
        tool_transcript=None,
        metrics=None,
    )
    result = compare_native(run, native_run(id="run-2"))
    left = result["attempts"][0]

    assert left["evidence_level"] == "identity_only"
    assert left["usage"] is None
    assert left["task_fingerprint"] is None
    assert left["missing_fields"] == [
        "attempt_id",
        "task_id",
        "benchmark_id",
        "arm",
        "trial",
        "repository",
        "issue",
        "kind",
        "starting_revision",
        "task_fingerprint",
        "credited_step",
        "usage",
    ]


def test_native_prompt_fingerprint_derivation():
    result = compare_native(native_run(), native_run(id="run-2"))
    fingerprint = result["attempts"][0]["task_fingerprint"]
    assert fingerprint == hashlib.sha256(b"sys\nuser").hexdigest()[:16]

    only_system = compare_native(
        native_run(user_prompt=None), native_run(id="run-2", user_prompt=None)
    )
    assert only_system["attempts"][0]["task_fingerprint"] == hashlib.sha256(
        b"sys"
    ).hexdigest()[:16]

    no_prompts = compare_native(
        native_run(system_prompt=None, user_prompt=None),
        native_run(id="run-2", system_prompt=None, user_prompt=None),
    )
    assert no_prompts["attempts"][0]["task_fingerprint"] is None
    assert "task_fingerprint" in no_prompts["attempts"][0]["missing_fields"]

    not_strings = compare_native(
        native_run(system_prompt=123, user_prompt=None), native_run(id="run-2")
    )
    assert not_strings["attempts"][0]["task_fingerprint"] is None


# --------------------------------------------------------------------------- #
# Updraft normalization
# --------------------------------------------------------------------------- #


def test_updraft_attempt_normalizes_identity_outcome_and_steps():
    result = compare_updraft(updraft_job(), updraft_job(id="stack#job-2", job_id="job-2"))
    left = result["attempts"][0]

    assert set(left) == ATTEMPT_KEYS
    assert left["source"] == "updraft_job"
    assert left["evidence_level"] == "step_summary"
    assert set(left["identity"]) == IDENTITY_KEYS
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
    assert left["task_fingerprint"] == ISSUE_FINGERPRINT
    assert left["task_fingerprint_kind"] == "issue"
    assert left["outcome"] == {
        "status": "finished",
        "outcome": "succeeded",
        "verification_passed": True,
        "outcome_class": "success",
    }
    assert left["usage"] == {"input_tokens": 1000, "cost_usd": 1.5}
    assert left["missing_fields"] == []

    assert left["credited_step"] == {
        "index": 0,
        "source_id": "run-1",
        "kind": "implement",
        "agent": "main",
        "model": "model-a",
        "effort": "high",
    }
    assert [step["credited"] for step in left["steps"]] == [True, False]
    assert [step["source_id"] for step in left["steps"]] == ["run-1", "run-2"]
    assert left["steps"][0]["missing_fields"] == ["review"]
    assert left["steps"][1]["missing_fields"] == [
        "adapter",
        "effort",
        "model_source",
        "usage",
        "outcome",
        "verification_passed",
        "publication",
        "review",
    ]


def test_updraft_attempt_id_falls_back_to_job_id():
    no_id = updraft_job()
    del no_id["id"]
    result = compare_updraft(no_id, updraft_job(id="j2", job_id="j2"))
    assert result["attempts"][0]["identity"]["attempt_id"] == "job-1"

    no_ids = updraft_job()
    del no_ids["id"]
    del no_ids["job_id"]
    result = compare_updraft(no_ids, updraft_job(id="j2", job_id="j2"))
    attempt = result["attempts"][0]
    assert attempt["identity"]["attempt_id"] is None
    assert "attempt_id" in attempt["missing_fields"]


def test_updraft_arm_prefers_team_then_arm():
    team_wins = compare_updraft(
        updraft_job(tags={"team": "arm-a", "arm": "arm-b"}),
        updraft_job(id="j2", job_id="j2"),
    )
    assert team_wins["attempts"][0]["identity"]["arm"] == "arm-a"

    arm_only = compare_updraft(
        updraft_job(tags={"arm": "arm-b"}), updraft_job(id="j2", job_id="j2")
    )
    assert arm_only["attempts"][0]["identity"]["arm"] == "arm-b"

    no_tags = compare_updraft(updraft_job(tags=None), updraft_job(id="j2", job_id="j2"))
    assert no_tags["attempts"][0]["identity"]["arm"] is None
    assert no_tags["attempts"][0]["identity"]["task_id"] is None


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ("succeeded", "success"),
        ("failed", "failure"),
        ("timed_out", "failure"),
        (None, "unresolved"),
        ("cancelled", "unresolved"),
    ],
)
def test_updraft_outcome_classes(outcome: Any, expected: str):
    result = compare_updraft(updraft_job(outcome=outcome), updraft_job(id="j2", job_id="j2"))
    attempt_outcome = result["attempts"][0]["outcome"]
    assert attempt_outcome["outcome"] == outcome
    assert attempt_outcome["outcome_class"] == expected
    assert attempt_outcome["status"] == "finished"
    assert attempt_outcome["verification_passed"] is True


def test_updraft_credited_step_is_first_author_step_in_stored_order():
    steps = [
        {"kind": "review", "agent": "rev", "run_id": "r1"},
        {"kind": "implement", "agent": "main", "run_id": "r2"},
    ]
    result = compare_updraft(updraft_job(steps=steps), updraft_job(id="j2", job_id="j2"))
    attempt = result["attempts"][0]

    assert attempt["credited_step"]["index"] == 1
    assert attempt["credited_step"]["source_id"] == "r2"
    assert attempt["credited_step"]["kind"] == "implement"
    assert [step["credited"] for step in attempt["steps"]] == [False, True]


def test_updraft_credited_step_may_be_a_revision_step():
    steps = [{"kind": "revision", "agent": "a", "model": "m", "effort": "low", "run_id": "r1"}]
    result = compare_updraft(updraft_job(steps=steps), updraft_job(id="j2", job_id="j2"))
    attempt = result["attempts"][0]

    assert attempt["credited_step"] == {
        "index": 0,
        "source_id": "r1",
        "kind": "revision",
        "agent": "a",
        "model": "m",
        "effort": "low",
    }
    assert attempt["steps"][0]["credited"] is True


def test_updraft_review_kind_job_credits_the_first_review_step():
    result = compare_updraft(updraft_job(kind="review"), updraft_job(id="j2", job_id="j2"))
    attempt = result["attempts"][0]

    assert attempt["credited_step"] == {
        "index": 1,
        "source_id": "run-2",
        "kind": "review",
        "agent": "rev",
        "model": "reviewer-x",
        "effort": None,
    }
    assert [step["credited"] for step in attempt["steps"]] == [False, True]


def test_updraft_no_matching_step_means_no_credited_step():
    steps = [{"kind": "review", "agent": "rev", "run_id": "r1"}]
    result = compare_updraft(updraft_job(steps=steps), updraft_job(id="j2", job_id="j2"))
    attempt = result["attempts"][0]

    assert attempt["credited_step"] is None
    assert all(step["credited"] is False for step in attempt["steps"])
    assert "credited_step" in attempt["missing_fields"]


def test_updraft_steps_whitelist_order_and_unknown_fields_not_copied():
    steps = [
        {
            "kind": "implement",
            "agent": "main",
            "run_id": "r1",
            "somethingNew": "not-copied",
            "secret_note": "sk-hidden",
        },
        {"kind": "review", "agent": "rev", "run_id": "r2"},
    ]
    result = compare_updraft(updraft_job(steps=steps), updraft_job(id="j2", job_id="j2"))
    left_steps = result["attempts"][0]["steps"]

    assert [step["source_id"] for step in left_steps] == ["r1", "r2"]
    assert set(left_steps[0]) == {
        "source_id",
        "kind",
        "agent",
        "adapter",
        "model",
        "effort",
        "model_source",
        "usage",
        "outcome",
        "verification_passed",
        "publication",
        "review",
        "credited",
        "missing_fields",
    }
    dumped = json.dumps(result)
    assert "not-copied" not in dumped
    assert "sk-hidden" not in dumped


def test_updraft_non_mapping_step_entries_are_skipped():
    steps = [{"kind": "implement", "run_id": "r1"}, "junk", 42, None]
    result = compare_updraft(updraft_job(steps=steps), updraft_job(id="j2", job_id="j2"))
    assert len(result["attempts"][0]["steps"]) == 1


@pytest.mark.parametrize(
    ("steps", "telemetry", "expected"),
    [
        ("default", "default", "step_summary"),
        (None, "default", "aggregate"),
        ([], "default", "aggregate"),
        ("junk", "default", "aggregate"),
        (None, None, "identity_only"),
        (None, {}, "identity_only"),
        (None, "junk", "identity_only"),
    ],
)
def test_updraft_evidence_levels(steps: Any, telemetry: Any, expected: str):
    overrides = {}
    if steps != "default":
        overrides["steps"] = steps
    if telemetry != "default":
        overrides["telemetry"] = telemetry
    result = compare_updraft(updraft_job(**overrides), updraft_job(id="j2", job_id="j2"))
    attempt = result["attempts"][0]

    assert attempt["evidence_level"] == expected
    if expected == "identity_only":
        assert attempt["usage"] is None
        assert "usage" in attempt["missing_fields"]


def test_updraft_ran_fields_and_missing_telemetry():
    result = compare_updraft(updraft_job(ran=None), updraft_job(id="j2", job_id="j2"))
    left = result["attempts"][0]
    assert left["starting_revision"] is None
    assert left["task_fingerprint"] is None
    assert "starting_revision" in left["missing_fields"]
    assert "task_fingerprint" in left["missing_fields"]

    result = compare_updraft(
        updraft_job(telemetry="junk"), updraft_job(id="j2", job_id="j2")
    )
    assert result["attempts"][0]["usage"] is None


# --------------------------------------------------------------------------- #
# Redaction and JSON sanitizing
# --------------------------------------------------------------------------- #


def test_secrets_are_redacted_anywhere_in_the_document():
    native = native_run(
        tool_transcript=[
            {
                "tool_use_id": "tu-1",
                "name": "http",
                "input": {
                    "api_key": "sk-native-input",
                    "nested": {"Authorization": "Bearer native-token"},
                    "API_KEY": "sk-upper",
                },
                "output": "connect password=hunter2 now",
                "duration_ms": 5,
                "error": "auth failed PASSWORD = letmein",
            }
        ],
        metrics={"api_key": "sk-metrics", "cost_usd": 0.5},
        error="failed: password=topsecret1",
    )
    job = updraft_job(
        telemetry={"Authorization": "Bearer job-token", "cost_usd": 1.5},
        steps=[
            {
                "kind": "implement",
                "agent": "main",
                "run_id": "r1",
                "usage": {"api_key": "sk-step"},
                "review": {"authorization": "Bearer review-token"},
            }
        ],
    )
    result = compare_mixed(native, job)
    dumped = json.dumps(result)

    for secret in [
        "sk-native-input",
        "Bearer native-token",
        "sk-upper",
        "hunter2",
        "letmein",
        "sk-metrics",
        "topsecret1",
        "Bearer job-token",
        "sk-step",
        "Bearer review-token",
    ]:
        assert secret not in dumped
    assert MARKER in dumped
    assert "redact" in MARKER
    assert "***" in MARKER

    step = result["attempts"][0]["steps"][0]
    assert step["input"] == {
        "api_key": MARKER,
        "nested": {"Authorization": MARKER},
        "API_KEY": MARKER,
    }
    assert step["output"] == f"connect password={MARKER} now"
    assert step["error"] == f"auth failed PASSWORD = {MARKER}"
    assert result["attempts"][0]["usage"] == {"api_key": MARKER, "cost_usd": 0.5}
    assert result["attempts"][0]["outcome"]["error"] == f"failed: password={MARKER}"

    job_attempt = result["attempts"][1]
    assert job_attempt["usage"] == {"Authorization": MARKER, "cost_usd": 1.5}
    assert job_attempt["steps"][0]["usage"] == {"api_key": MARKER}
    assert job_attempt["steps"][0]["review"] == {"authorization": MARKER}


def test_non_json_values_are_sanitized():
    run = native_run(
        metrics={
            "when": datetime(2024, 1, 2, 3, 4, 5),
            "pair": ("a", "b"),
            "misc": {1, 2},
            7: "int-key",
        }
    )
    result = compare_native(run, native_run(id="run-2"))

    assert json.loads(json.dumps(result)) == result
    usage = result["attempts"][0]["usage"]
    assert usage["pair"] == ["a", "b"]
    assert usage["7"] == "int-key"
    assert isinstance(usage["when"], str)
    assert isinstance(usage["misc"], str)


# --------------------------------------------------------------------------- #
# Access checks
# --------------------------------------------------------------------------- #


def test_viewer_user_must_match_native_config_user():
    result = compare_native(native_run(), native_run(id="run-2"), viewer_user="alice")
    assert result["attempts"][0]["identity"]["attempt_id"] == "run-1"

    with pytest.raises(TrajectoryRestricted) as exc:
        compare_native(native_run(), native_run(id="run-2"), viewer_user="bob")
    assert exc.value.code == "trajectory_restricted"
    assert exc.value.status_code == 403
    assert exc.value.message == "The left attempt is not available to you"
    assert str(exc.value) == "The left attempt is not available to you"
    assert exc.value.detail is None
    assert "run-1" not in exc.value.message
    assert "bob" not in exc.value.message
    assert MARKER not in exc.value.message

    with pytest.raises(TrajectoryRestricted) as exc:
        compare_native(
            native_run(),
            native_run(id="run-2", config={"user": "bob", "case_id": "case-1"}),
            viewer_user="alice",
        )
    assert exc.value.message == "The right attempt is not available to you"


def test_viewer_user_with_unattributed_run_fails_closed():
    with pytest.raises(TrajectoryRestricted):
        compare_native(
            native_run(config={"case_id": "case-1"}),
            native_run(id="run-2"),
            viewer_user="alice",
        )


def test_no_viewer_means_no_restriction():
    result = compare_native(
        native_run(config={"user": "bob"}),
        native_run(id="run-2", config={"user": "carol"}),
    )
    assert result["attempts"][0]["identity"]["attempt_id"] == "run-1"


def test_viewer_tenants_gate_updraft_jobs():
    result = compare_updraft(
        updraft_job(), updraft_job(id="j2", job_id="j2"), viewer_tenants=["t-1"]
    )
    assert result["attempts"][0]["identity"]["attempt_id"] == "stack#job-1"

    with pytest.raises(TrajectoryRestricted) as exc:
        compare_updraft(
            updraft_job(), updraft_job(id="j2", job_id="j2"), viewer_tenants=["t-2"]
        )
    assert exc.value.code == "trajectory_restricted"
    assert exc.value.message == "The left attempt is not available to you"

    with pytest.raises(TrajectoryRestricted) as exc:
        compare_updraft(
            updraft_job(),
            updraft_job(id="j2", job_id="j2", tenant_id="t-9"),
            viewer_tenants=["t-1"],
        )
    assert exc.value.message == "The right attempt is not available to you"

    with pytest.raises(TrajectoryRestricted):
        compare_updraft(
            updraft_job(tenant_id=None),
            updraft_job(id="j2", job_id="j2"),
            viewer_tenants=["t-1"],
        )

    # A plain string is one tenant; a non-iterable is one tenant too.
    result = compare_updraft(
        updraft_job(), updraft_job(id="j2", job_id="j2"), viewer_tenants="t-1"
    )
    assert result["attempts"]
    result = compare_updraft(
        updraft_job(tenant_id=123),
        updraft_job(id="j2", job_id="j2", tenant_id=123),
        viewer_tenants=123,
    )
    assert result["attempts"]
    with pytest.raises(TrajectoryRestricted):
        compare_updraft(
            updraft_job(),
            updraft_job(id="j2", job_id="j2", tenant_id=123),
            viewer_tenants=123,
        )


def test_viewer_user_gates_native_sides_and_tenants_gate_updraft_sides():
    result = compare_mixed(native_run(), updraft_job(), viewer_user="alice")
    assert result["attempts"][1]["source"] == "updraft_job"

    result = compare_mixed(native_run(), updraft_job(), viewer_tenants=["t-1"])
    assert result["attempts"][0]["source"] == "native_run"

    with pytest.raises(TrajectoryRestricted) as exc:
        compare_mixed(native_run(), updraft_job(), viewer_user="bob")
    assert exc.value.message == "The left attempt is not available to you"

    with pytest.raises(TrajectoryRestricted) as exc:
        compare_mixed(native_run(), updraft_job(), viewer_tenants=["t-2"])
    assert exc.value.message == "The right attempt is not available to you"


def test_left_side_is_checked_first():
    with pytest.raises(TrajectoryRestricted) as exc:
        compare_updraft(
            updraft_job(tenant_id="t-x"),
            updraft_job(id="j2", job_id="j2", tenant_id="t-y"),
            viewer_tenants=["t-1"],
        )
    assert exc.value.message == "The left attempt is not available to you"


def test_unknown_source_raises():
    with pytest.raises(TrajectoryUnknownSource) as exc:
        compare_attempts(
            native_run(), native_run(id="run-2"), left_source="bogus", right_source=NATIVE_RUN
        )
    assert exc.value.code == "trajectory_unknown_source"
    assert exc.value.status_code == 400

    with pytest.raises(TrajectoryUnknownSource) as exc:
        compare_attempts(
            native_run(), native_run(id="run-2"), left_source=NATIVE_RUN, right_source="bogus"
        )
    assert exc.value.code == "trajectory_unknown_source"

    # Sources are validated before any access check.
    with pytest.raises(TrajectoryUnknownSource):
        compare_attempts(
            native_run(),
            native_run(id="run-2"),
            left_source="bogus",
            right_source=NATIVE_RUN,
            viewer_user="bob",
        )


# --------------------------------------------------------------------------- #
# Flags
# --------------------------------------------------------------------------- #


def test_same_attempt_flag_and_refusal():
    run = native_run()
    result = compare_native(run, run)

    assert codes(result) == ["same_attempt"]
    assert severities(result)["same_attempt"] == "error"
    for flag in result["flags"]:
        assert set(flag) == {"code", "severity", "message"}
    conclusion = result["paired_conclusion"]
    assert conclusion["level"] == "none"
    assert conclusion["allowed"] is False
    assert conclusion["reasons"]
    assert all(isinstance(reason, str) for reason in conclusion["reasons"])

    job = updraft_job()
    result = compare_updraft(job, job)
    assert codes(result) == ["same_attempt"]

    # No recorded attempt id means no same-attempt claim.
    result = compare_native(native_run(id=None), native_run(id=None))
    assert "same_attempt" not in codes(result)


def test_different_task_flag():
    result = compare_native(
        native_run(),
        native_run(
            id="run-2",
            config={"user": "alice", "case_id": "case-2"},
            user_prompt="different",
        ),
    )
    assert codes(result) == ["different_task"]
    assert severities(result)["different_task"] == "error"
    assert result["paired_conclusion"]["allowed"] is False
    assert result["paired_conclusion"]["level"] == "none"


def test_different_task_by_repository_and_issue():
    left = updraft_job(
        tags={"benchmark_id": "bench-1"}, ran={"base_sha": BASE_SHA}, issue=12
    )
    right = updraft_job(
        id="j2",
        job_id="j2",
        tags={"benchmark_id": "bench-1"},
        ran={"base_sha": BASE_SHA},
        issue=13,
    )
    result = compare_updraft(left, right)
    assert codes(result) == ["different_task"]


def test_different_task_by_fingerprint():
    left = native_run(config={"user": "alice"}, user_prompt="prompt-a")
    right = native_run(id="run-2", config={"user": "alice"}, user_prompt="prompt-b")
    result = compare_native(left, right)
    assert codes(result) == ["different_task"]


def test_any_differing_channel_means_different_tasks():
    # Equal task ids but differing same-kind fingerprints: the conservative
    # reading -- any channel that differs means different tasks.
    left = native_run(user_prompt="prompt-a")
    right = native_run(id="run-2", user_prompt="prompt-b")
    result = compare_native(left, right)
    assert "different_task" in codes(result)
    assert result["paired_conclusion"]["allowed"] is False


def test_task_verified_by_repository_and_issue():
    left = updraft_job(tags={"benchmark_id": "bench-1"}, ran={"base_sha": BASE_SHA})
    right = updraft_job(
        id="j2", job_id="j2", tags={"benchmark_id": "bench-1"}, ran={"base_sha": BASE_SHA}
    )
    result = compare_updraft(left, right)

    assert codes(result) == []
    assert result["paired_conclusion"] == {
        "level": "outcome_only",
        "allowed": True,
        "reasons": [],
    }


def test_task_verified_by_fingerprint():
    left = native_run(config={"user": "alice"})
    right = native_run(id="run-2", config={"user": "alice"})
    result = compare_native(left, right)

    assert codes(result) == []
    assert result["paired_conclusion"] == {
        "level": "detailed",
        "allowed": True,
        "reasons": [],
    }


def test_unverifiable_task_flag():
    left = native_run(
        config={"user": "alice"}, system_prompt=None, user_prompt=None
    )
    right = native_run(
        id="run-2", config={"user": "alice"}, system_prompt=None, user_prompt=None
    )
    result = compare_native(left, right)

    assert codes(result) == ["unverifiable_task"]
    assert severities(result)["unverifiable_task"] == "warning"
    assert result["paired_conclusion"]["allowed"] is False


def test_cross_source_fingerprint_kinds_do_not_compare():
    left = native_run(config={"user": "alice"})
    right = updraft_job(
        tags={"benchmark_id": "bench-1"},
        repository=None,
        issue=None,
        ran={"base_sha": BASE_SHA, "issue_fingerprint": ISSUE_FINGERPRINT},
    )
    result = compare_mixed(left, right)

    assert "unverifiable_task" in codes(result)
    assert "different_task" not in codes(result)


def test_repository_channel_requires_an_issue_on_both_sides():
    result = compare_updraft(
        updraft_job(tags={"benchmark_id": "b"}, ran={"base_sha": BASE_SHA}, issue=None),
        updraft_job(
            id="j2",
            job_id="j2",
            tags={"benchmark_id": "b"},
            ran={"base_sha": BASE_SHA},
            issue=None,
        ),
    )
    assert "unverifiable_task" in codes(result)
    assert "different_task" not in codes(result)


def test_issue_zero_counts_as_present():
    result = compare_updraft(
        updraft_job(tags={"benchmark_id": "b"}, ran={"base_sha": BASE_SHA}, issue=0),
        updraft_job(
            id="j2",
            job_id="j2",
            tags={"benchmark_id": "b"},
            ran={"base_sha": BASE_SHA},
            issue=0,
        ),
    )
    assert "unverifiable_task" not in codes(result)
    assert "different_task" not in codes(result)
    assert result["paired_conclusion"]["allowed"] is True


def test_empty_task_id_is_not_evidence():
    result = compare_native(
        native_run(config={"user": "alice", "case_id": ""}),
        native_run(id="run-2", config={"user": "alice", "case_id": ""}),
    )
    # The empty ids compare as absent; the prompt fingerprints verify the task.
    assert "different_task" not in codes(result)
    assert "unverifiable_task" not in codes(result)
    assert result["paired_conclusion"]["allowed"] is True


def test_revision_flags():
    left = updraft_job(
        ran={"base_sha": "a" * 40, "issue_fingerprint": ISSUE_FINGERPRINT}
    )
    right = updraft_job(
        id="j2",
        job_id="j2",
        ran={"base_sha": "c" * 40, "issue_fingerprint": ISSUE_FINGERPRINT},
    )
    result = compare_updraft(left, right)
    assert codes(result) == ["different_starting_revision"]
    assert severities(result)["different_starting_revision"] == "error"
    assert result["paired_conclusion"]["allowed"] is False

    # The right side is missing its revision.
    result = compare_updraft(
        updraft_job(),
        updraft_job(
            id="j2", job_id="j2", ran={"issue_fingerprint": ISSUE_FINGERPRINT}
        ),
    )
    assert "unverifiable_starting_revision" in codes(result)
    assert severities(result)["unverifiable_starting_revision"] == "warning"

    # A native side never carries a revision, so a mixed pair cannot verify it.
    result = compare_mixed(native_run(), updraft_job())
    assert "unverifiable_starting_revision" in codes(result)

    # Two native runs are exempt: no revision flag even though both are None.
    result = compare_native(native_run(), native_run(id="run-2"))
    assert "unverifiable_starting_revision" not in codes(result)
    assert "different_starting_revision" not in codes(result)


def test_mixed_evidence_levels_flag():
    detailed = native_run()
    aggregate = native_run(id="run-2", tool_transcript=None)
    result = compare_native(detailed, aggregate)

    assert "mixed_evidence_levels" in codes(result)
    assert severities(result)["mixed_evidence_levels"] == "warning"
    conclusion = result["paired_conclusion"]
    assert conclusion["allowed"] is True
    assert conclusion["level"] == "outcome_only"
    assert conclusion["reasons"] == []

    result = compare_mixed(native_run(), updraft_job())
    assert "mixed_evidence_levels" in codes(result)


def test_outcome_unresolved_flag():
    result = compare_native(native_run(status="cancelled"), native_run(id="run-2"))
    assert codes(result) == ["outcome_unresolved"]
    assert severities(result)["outcome_unresolved"] == "warning"
    assert result["paired_conclusion"]["allowed"] is False
    assert result["paired_conclusion"]["level"] == "none"

    result = compare_updraft(updraft_job(outcome=None), updraft_job(id="j2", job_id="j2"))
    assert "outcome_unresolved" in codes(result)


# --------------------------------------------------------------------------- #
# Conclusions and the export document
# --------------------------------------------------------------------------- #


def test_detailed_conclusion():
    result = compare_native(native_run(), native_run(id="run-2"))

    assert codes(result) == []
    assert result["paired_conclusion"] == {
        "level": "detailed",
        "allowed": True,
        "reasons": [],
    }
    assert [a["identity"]["attempt_id"] for a in result["attempts"]] == ["run-1", "run-2"]


def test_refusal_shape():
    result = compare_native(
        native_run(),
        native_run(
            id="run-2",
            config={"user": "alice", "case_id": "case-2"},
            user_prompt="other",
        ),
    )
    conclusion = result["paired_conclusion"]
    assert set(conclusion) == {"level", "allowed", "reasons"}
    assert conclusion["level"] == "none"
    assert conclusion["allowed"] is False
    assert conclusion["reasons"]
    assert all(isinstance(reason, str) for reason in conclusion["reasons"])


def test_repeated_trials_of_one_task_compare():
    tags1 = {"benchmark_id": "bench-1", "task_id": "case-1", "team": "arm-a", "trial": 1}
    tags2 = {"benchmark_id": "bench-1", "task_id": "case-1", "team": "arm-a", "trial": 2}
    result = compare_updraft(
        updraft_job(tags=tags1),
        updraft_job(id="stack#job-2", job_id="job-2", tags=tags2),
    )
    attempts = result["attempts"]

    assert attempts[0]["identity"]["trial"] == 1
    assert attempts[1]["identity"]["trial"] == 2
    assert "different_task" not in codes(result)
    assert result["paired_conclusion"]["allowed"] is True
    assert result["paired_conclusion"]["level"] == "outcome_only"


def test_mismatches_do_not_raise():
    result = compare_native(
        native_run(),
        native_run(
            id="run-2",
            config={"user": "alice", "case_id": "case-2"},
            status="error",
            user_prompt="x",
        ),
    )
    assert isinstance(result, dict)
    assert "different_task" in codes(result)


def test_non_mapping_inputs_normalize_to_empty_attempts():
    result = compare_attempts(None, None, left_source=NATIVE_RUN, right_source=NATIVE_RUN)
    attempts = result["attempts"]

    assert attempts[0]["identity"]["attempt_id"] is None
    assert attempts[0]["evidence_level"] == "identity_only"
    assert attempts[0]["steps"] == []
    assert attempts[0]["usage"] is None
    assert codes(result) == ["unverifiable_task", "outcome_unresolved"]
    assert result["paired_conclusion"]["allowed"] is False

    result = compare_attempts(
        "junk", updraft_job(), left_source=UPDRAFT_JOB, right_source=UPDRAFT_JOB
    )
    assert result["attempts"][0]["source"] == "updraft_job"
    assert result["attempts"][0]["identity"]["attempt_id"] is None


def test_result_is_the_json_export_document():
    result = compare_mixed(native_run(), updraft_job())

    assert set(result) == {"attempts", "flags", "paired_conclusion"}
    assert len(result["attempts"]) == 2
    assert json.loads(json.dumps(result)) == result
