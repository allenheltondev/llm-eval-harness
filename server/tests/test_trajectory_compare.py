"""Two-attempt trajectory comparison (#122)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from copy import deepcopy
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.agentjobs.trajectory import (
    TrajectoryAccessError,
    TrajectoryError,
    compare_attempts,
    normalize_native_run,
    normalize_updraft_job,
    select_benchmark_attempt,
)
from nimbus.config import Settings
from nimbus.errors import register_exception_handlers
from nimbus.routers import agent_jobs
from nimbus.store import db
from nimbus.store.repo import get_history_repo

BASE_SHA = "a" * 40


def native_run(run_id: str = "run-1", **overrides: Any) -> dict[str, Any]:
    run: dict[str, Any] = {
        "id": run_id,
        "model_id": "model-a",
        "system_prompt": "You are helpful.",
        "user_prompt": "Fix the bug.",
        "config": {"provider": "bedrock"},
        "output": "Done.",
        "tool_transcript": [
            {
                "tool_use_id": "t1",
                "name": "read_file",
                "input": {"path": "a.py"},
                "output": "contents",
                "duration_ms": 12,
                "error": None,
            },
            {
                "tool_use_id": "t2",
                "name": "run_tests",
                "input": {},
                "output": None,
                "duration_ms": 300,
                "error": {"code": "test_failed", "message": "1 failed"},
            },
        ],
        "metrics": {"input_tokens": 100, "output_tokens": 20, "cost_usd": 0.01},
        "status": "completed",
        "error": None,
    }
    run.update(overrides)
    return run


def updraft_job(job_id: str = "job-1", **overrides: Any) -> dict[str, Any]:
    job: dict[str, Any] = {
        "id": f"prod#{job_id}",
        "stack": "prod",
        "tenant_id": "tenant-1",
        "job_id": job_id,
        "kind": "implement",
        "repository": "owner/repo",
        "issue": 115,
        "status": "finished",
        "outcome": "succeeded",
        "updraft_outcome": "succeeded",
        "verification_passed": True,
        "steps": [
            {
                "kind": "review",
                "agent": "reviewer",
                "adapter": "claude",
                "model": "review-model",
                "run_id": "step-review",
                "outcome": "changes-requested",
                "usage": {"cost_usd": 0.02},
            },
            {
                "kind": "implement",
                "agent": "coder",
                "adapter": "kiro",
                "model": "ergo",
                "effort": "high",
                "model_source": "response",
                "run_id": "step-impl",
                "outcome": "succeeded",
                "verification_passed": True,
                "publication": "pr-opened",
                "usage": {"input_tokens": 1000, "cost_usd": 0.5},
            },
        ],
        "telemetry": {"input_tokens": 1200, "cost_usd": 0.52, "tool_calls": 9},
        "tags": {"benchmark_id": "bench-1", "task_id": "case-115", "team": "kiro-ergo", "trial": 2},
        "ran": {"base_sha": BASE_SHA, "issue_fingerprint": "0123456789abcdef"},
    }
    job.update(overrides)
    return job


def codes(result: dict[str, Any]) -> set[str]:
    return {flag["code"] for flag in result["flags"]}


def test_native_calls_keep_order_source_ids_and_missing_fields() -> None:
    run = native_run()
    del run["tool_transcript"][0]["duration_ms"]
    attempt = normalize_native_run(run)
    assert attempt["evidence_level"] == "detailed"
    assert [step["source_id"] for step in attempt["steps"]] == ["t1", "t2"]
    assert attempt["steps"][0]["missing_fields"] == ["duration_ms", "error"]
    assert attempt["steps"][0]["duration_ms"] is None
    assert attempt["credited_step"] is None
    assert "starting_revision" in attempt["missing_fields"]


def test_updraft_steps_mark_the_credited_step_not_the_first() -> None:
    attempt = normalize_updraft_job(updraft_job())
    assert attempt["evidence_level"] == "step_summary"
    assert [step["source_id"] for step in attempt["steps"]] == ["step-review", "step-impl"]
    assert [step["credited"] for step in attempt["steps"]] == [False, True]
    assert attempt["credited_step"]["source_id"] == "step-impl"
    assert attempt["credited_step"]["model"] == "ergo"
    assert attempt["identity"] == {
        "attempt_id": "prod#job-1",
        "task_id": "case-115",
        "benchmark_id": "bench-1",
        "arm": "kiro-ergo",
        "trial": 2,
        "repository": "owner/repo",
        "issue": 115,
        "kind": "implement",
    }
    assert attempt["starting_revision"] == BASE_SHA
    assert "effort" in attempt["steps"][0]["missing_fields"]


def test_mixed_evidence_compares_outcomes_only_when_inputs_verify() -> None:
    other = updraft_job("job-2")
    other["tags"] = {**other["tags"], "team": "claude", "trial": 1}
    result = compare_attempts(
        updraft_job(), other, left_source="updraft_job", right_source="updraft_job"
    )
    assert codes(result) == set()
    assert result["paired_conclusion"]["level"] == "outcome_only"

    mixed = compare_attempts(
        native_run(), updraft_job(), left_source="native_run", right_source="updraft_job"
    )
    assert "mixed_evidence_levels" in codes(mixed)
    assert "unverifiable_task" in codes(mixed)
    assert mixed["paired_conclusion"]["allowed"] is False


def test_mismatched_task_and_revision_block_a_paired_conclusion() -> None:
    other = updraft_job("job-2")
    other["tags"] = {**other["tags"], "task_id": "case-999"}
    other["ran"] = {"base_sha": "b" * 40, "issue_fingerprint": "fedcba9876543210"}
    result = compare_attempts(
        updraft_job(), other, left_source="updraft_job", right_source="updraft_job"
    )
    assert {"different_task", "different_starting_revision"} <= codes(result)
    assert result["paired_conclusion"] == {
        "level": "none",
        "allowed": False,
        "reasons": [flag["message"] for flag in result["flags"]],
    }


def test_missing_revision_and_unresolved_outcome_are_unverifiable() -> None:
    other = updraft_job("job-2", ran={}, outcome="succeeded", updraft_outcome=None)
    result = compare_attempts(
        updraft_job(), other, left_source="updraft_job", right_source="updraft_job"
    )
    assert {"unverifiable_starting_revision", "outcome_unresolved"} <= codes(result)
    assert result["paired_conclusion"]["allowed"] is False


def test_two_native_runs_of_one_prompt_compare_in_detail() -> None:
    result = compare_attempts(
        native_run("run-1"),
        native_run("run-2", model_id="model-b"),
        left_source="native_run",
        right_source="native_run",
    )
    assert result["flags"] == []
    assert result["paired_conclusion"]["level"] == "detailed"
    same = compare_attempts(
        native_run(), native_run(), left_source="native_run", right_source="native_run"
    )
    assert "same_attempt" in codes(same)


def test_repeated_trials_must_be_named() -> None:
    jobs = [updraft_job("job-1"), updraft_job("job-2")]
    jobs[0]["tags"] = {**jobs[0]["tags"], "trial": 1}
    picked = select_benchmark_attempt(
        jobs, benchmark_id="bench-1", case_id="case-115", arm="kiro-ergo", trial=2
    )
    assert picked["id"] == "prod#job-2"
    with pytest.raises(TrajectoryError) as ambiguous:
        select_benchmark_attempt(jobs, benchmark_id="bench-1", case_id="case-115", arm="kiro-ergo")
    assert ambiguous.value.code == "trajectory_attempt_ambiguous"
    assert ambiguous.value.detail["trials"] == [1, 2]
    with pytest.raises(TrajectoryError) as missing:
        select_benchmark_attempt(
            jobs, benchmark_id="bench-1", case_id="case-115", arm="nope", trial=1
        )
    assert missing.value.code == "trajectory_attempt_not_found"


def test_access_is_checked_on_both_sides() -> None:
    theirs = native_run(config={"provider": "bedrock", "user": "someone-else"})
    with pytest.raises(TrajectoryAccessError):
        compare_attempts(
            theirs,
            native_run("run-2"),
            left_source="native_run",
            right_source="native_run",
            viewer_user="me",
        )
    with pytest.raises(TrajectoryAccessError):
        compare_attempts(
            native_run(),
            updraft_job(),
            left_source="native_run",
            right_source="updraft_job",
            viewer_tenants=frozenset({"other-tenant"}),
        )
    # The viewer's own tenant, and local history with no viewer, both pass.
    compare_attempts(
        native_run(),
        updraft_job(),
        left_source="native_run",
        right_source="updraft_job",
        viewer_user="me",
        viewer_tenants=frozenset({"tenant-1"}),
    )


@pytest.fixture
def initialized_db(tmp_path):
    return db.init_db(str(tmp_path / "trajectory-api.db"))


@pytest.fixture
async def client(initialized_db) -> AsyncIterator[httpx.AsyncClient]:
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(agent_jobs.router, prefix="/api/v1")
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


async def test_trajectory_compare_route_for_native_runs(client: httpx.AsyncClient) -> None:
    repo = get_history_repo(Settings(_env_file=None))
    ids = []
    for model in ("model-a", "model-b"):
        stored = native_run(model_id=model)
        record = repo.create_run(
            model_id=model,
            system_prompt=stored["system_prompt"],
            user_prompt=stored["user_prompt"],
            config=stored["config"],
            status="running",
        )
        repo.update_run(
            record.id,
            output="Done.",
            tool_transcript=stored["tool_transcript"],
            metrics=stored["metrics"],
            status="completed",
        )
        ids.append(record.id)
    response = await client.get(
        "/api/v1/agent-jobs/trajectory-compare",
        params={"left_source": "run", "left_id": ids[0], "right_source": "run", "right_id": ids[1]},
    )
    assert response.status_code == 200
    body = response.json()
    assert [a["identity"]["attempt_id"] for a in body["attempts"]] == ids
    assert body["paired_conclusion"]["level"] == "detailed"

    # A job side without an agent-job table explains itself, not a 500.
    response = await client.get(
        "/api/v1/agent-jobs/trajectory-compare",
        params={
            "left_source": "run",
            "left_id": ids[0],
            "right_source": "job",
            "right_id": "prod#job-1",
        },
    )
    assert response.status_code == 400
    assert deepcopy(response.json())["error"]["code"] == "agent_jobs_unavailable"
