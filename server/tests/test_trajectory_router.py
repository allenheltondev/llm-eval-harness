"""Router tests for POST /agent-jobs/compare-attempts (#122)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlmodel import Session

from nimbus.agentjobs.schemas import JobFinished
from nimbus.agentjobs.store import AgentJobStore
from nimbus.errors import register_exception_handlers
from nimbus.routers import agent_jobs
from nimbus.store import db, history
from nimbus.store.repo import SqliteHistoryRepo
from tests.fake_table import FakeTable

RECEIVED = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
BASE_SHA = "a" * 40
ISSUE_FP = "b" * 16


def job_detail(**overrides: Any) -> dict[str, Any]:
    """A v1 ``Job Finished`` detail, as Updraft publishes it (camelCase)."""
    base: dict[str, Any] = {
        "schemaVersion": 1,
        "stack": "updraft-prod",
        "tenantId": "t-1",
        "jobId": "job-1",
        "kind": "implement",
        "repository": "acme/app",
        "issue": 12,
        "status": "finished",
        "outcome": "succeeded",
        "updraftOutcome": "succeeded",
        "verificationPassed": True,
        "tags": {
            "benchmarkId": "bench-1",
            "taskId": "task-1",
            "team": "team-a",
            "trial": 1,
        },
        "ran": {"baseSha": BASE_SHA, "issueFingerprint": ISSUE_FP},
        "steps": [
            {
                "kind": "implement",
                "agent": "main",
                "adapter": "claude",
                "model": "model-a",
                "effort": "high",
                "runId": "run-1",
            },
        ],
        "telemetry": {"inputTokens": 1000, "costUsd": 1.5},
    }
    base.update(overrides)
    return base


@pytest.fixture
def initialized_db(tmp_path):
    return db.init_db(str(tmp_path / "trajectory_router.db"))


@pytest.fixture
def table() -> FakeTable:
    return FakeTable()


@pytest.fixture
async def client(initialized_db, table) -> AsyncIterator[httpx.AsyncClient]:
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(agent_jobs.router, prefix="/api/v1")
    application.dependency_overrides[agent_jobs.get_agent_job_store] = (
        lambda: AgentJobStore(table)
    )
    application.dependency_overrides[agent_jobs.get_repo] = lambda: SqliteHistoryRepo()
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


def seed_job(table: FakeTable, **overrides: Any) -> None:
    AgentJobStore(table).put(
        JobFinished.model_validate(job_detail(**overrides)), received_at=RECEIVED
    )


def make_run(**overrides: Any) -> None:
    kwargs: dict[str, Any] = {
        "model_id": "model-a",
        "system_prompt": "sys",
        "user_prompt": "hi",
        "config": {"user": "alice", "case_id": "case-1"},
        "status": "completed",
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
        "metrics": {"input_tokens": 10},
    }
    kwargs.update(overrides)
    with Session(db.get_engine()) as session:
        history.create_run(session, **kwargs)


async def test_compare_two_native_runs(client, initialized_db):
    make_run(id="run-1")
    make_run(id="run-2")

    response = await client.post(
        "/api/v1/agent-jobs/compare-attempts",
        json={
            "left": {"id": "run-1", "source": "native_run"},
            "right": {"id": "run-2", "source": "native_run"},
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert [a["source"] for a in body["attempts"]] == ["native_run", "native_run"]
    assert body["attempts"][0]["identity"]["attempt_id"] == "run-1"
    assert body["attempts"][1]["identity"]["attempt_id"] == "run-2"
    assert "attempts" in body
    assert "flags" in body
    assert "paired_conclusion" in body


async def test_compare_two_updraft_jobs(client, table):
    seed_job(table, jobId="job-1")
    seed_job(table, jobId="job-2")

    response = await client.post(
        "/api/v1/agent-jobs/compare-attempts",
        json={
            "left": {"id": "updraft-prod#job-1", "source": "updraft_job"},
            "right": {"id": "updraft-prod#job-2", "source": "updraft_job"},
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert [a["source"] for a in body["attempts"]] == ["updraft_job", "updraft_job"]
    assert body["attempts"][0]["identity"]["task_id"] == "task-1"
    assert body["attempts"][0]["starting_revision"] == BASE_SHA


async def test_compare_mixed_sources(client, initialized_db, table):
    make_run(id="run-1")
    seed_job(table, jobId="job-1")

    response = await client.post(
        "/api/v1/agent-jobs/compare-attempts",
        json={
            "left": {"id": "run-1", "source": "native_run"},
            "right": {"id": "updraft-prod#job-1", "source": "updraft_job"},
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert [a["source"] for a in body["attempts"]] == ["native_run", "updraft_job"]


async def test_unknown_native_run_is_404(client, initialized_db):
    response = await client.post(
        "/api/v1/agent-jobs/compare-attempts",
        json={
            "left": {"id": "missing-run", "source": "native_run"},
            "right": {"id": "also-missing", "source": "native_run"},
        },
    )
    assert response.status_code == 404


async def test_unknown_updraft_job_is_404(client, table):
    response = await client.post(
        "/api/v1/agent-jobs/compare-attempts",
        json={
            "left": {"id": "updraft-prod#missing", "source": "updraft_job"},
            "right": {"id": "updraft-prod#also-missing", "source": "updraft_job"},
        },
    )
    assert response.status_code == 404


async def test_unknown_source_is_400(client, initialized_db):
    make_run(id="run-1")
    response = await client.post(
        "/api/v1/agent-jobs/compare-attempts",
        json={
            "left": {"id": "run-1", "source": "bogus"},
            "right": {"id": "run-1", "source": "native_run"},
        },
    )
    # The Literal validation rejects it at the request-model layer (422),
    # before compare_attempts is even called.
    assert response.status_code == 422


async def test_updraft_job_without_table_is_400(client, initialized_db):
    """A server with no agent-job table cannot serve an updraft_job side."""
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(agent_jobs.router, prefix="/api/v1")
    application.dependency_overrides[agent_jobs.get_agent_job_store] = lambda: None
    application.dependency_overrides[agent_jobs.get_repo] = lambda: SqliteHistoryRepo()
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.post(
            "/api/v1/agent-jobs/compare-attempts",
            json={
                "left": {"id": "updraft-prod#job-1", "source": "updraft_job"},
                "right": {"id": "updraft-prod#job-2", "source": "updraft_job"},
            },
        )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "agent_jobs_unavailable"