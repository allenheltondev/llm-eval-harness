"""Tests for the trajectory-comparison REST API (nimbus.routers.trajectories).

Standalone FastAPI app per shared-tree test conventions: only
``trajectories.router``, the existing error handlers, a tmp_path sqlite history
store, and the agent-job store overridden with an in-memory table (or ``None``
for a server without one). The viewer is set the way ``require_auth`` leaves
it: claims on ``request.state.user``.
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from sqlmodel import Session

from nimbus.agentjobs.schemas import JobFinished
from nimbus.agentjobs.store import AgentJobStore
from nimbus.engine.fake_model import FakeModel, Text
from nimbus.errors import register_exception_handlers
from nimbus.routers import agent_jobs, runs, trajectories
from nimbus.store import db, history
from tests.fake_table import FakeTable

RECEIVED = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)

BASE_SHA = "a" * 40
OTHER_SHA = "b" * 40
FINGERPRINT = "0123456789abcdef"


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
        "verificationPassed": True,
        "tags": {"benchmarkId": "bench-1", "taskId": "case-1", "team": "arm-a", "trial": 1},
        "ran": {"baseSha": BASE_SHA, "issueFingerprint": FINGERPRINT},
        "steps": [
            {
                "kind": "implement",
                "agent": "main",
                "adapter": "claude",
                "model": "model-a",
                "effort": "high",
                "runId": "run-1",
            },
            {"kind": "review", "agent": "rev", "adapter": "codex", "model": "reviewer-x"},
        ],
        "telemetry": {"inputTokens": 1000, "outputTokens": 200, "costUsd": 1.5},
    }
    base.update(overrides)
    return base


def seed_job(table: FakeTable, **overrides: Any) -> None:
    AgentJobStore(table).put(
        JobFinished.model_validate(job_detail(**overrides)), received_at=RECEIVED
    )


def build_app(viewer: str | None = None, jobs: AgentJobStore | None = None) -> FastAPI:
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(trajectories.router, prefix="/api/v1")
    application.dependency_overrides[agent_jobs.get_agent_job_store] = lambda: jobs
    if viewer is not None:

        @application.middleware("http")
        async def _viewer(request: Request, call_next):  # type: ignore[no-untyped-def]
            # What nimbus.auth.require_auth leaves behind for a verified caller.
            request.state.user = {"sub": viewer}
            return await call_next(request)

    return application


@pytest.fixture
def initialized_db(tmp_path):
    """Point the history store at a fresh sqlite file for this test."""
    return db.init_db(str(tmp_path / "trajectories_router.db"))


@pytest.fixture
def table() -> FakeTable:
    return FakeTable()


@pytest.fixture
def app(initialized_db, table) -> FastAPI:
    return build_app(jobs=AgentJobStore(table))


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


@pytest.fixture
def make_run(initialized_db):
    def _make(**overrides: Any):
        kwargs: dict[str, Any] = {
            "model_id": "model-a",
            "system_prompt": "sys",
            "user_prompt": "hi",
            "config": {"user": "alice", "case_id": "case-1"},
            "status": "completed",
        }
        kwargs.update(overrides)
        with Session(db.get_engine()) as session:
            return history.create_run(session, **kwargs)

    return _make


def compare_body(left: dict[str, str], right: dict[str, str]) -> dict[str, Any]:
    return {"left": left, "right": right}


def native(ref_id: str) -> dict[str, str]:
    return {"source": "native_run", "id": ref_id}


def updraft(ref_id: str) -> dict[str, str]:
    return {"source": "updraft_job", "id": ref_id}


# --------------------------------------------------------------------------- #
# Native runs
# --------------------------------------------------------------------------- #


async def test_compare_two_native_runs(client, make_run):
    transcript = [
        {
            "tool_use_id": "tu-1",
            "name": "read_file",
            "input": {"path": "a.py"},
            "output": "contents",
            "duration_ms": 12,
            "error": None,
        }
    ]
    left = make_run(tool_transcript=transcript, metrics={"cost_usd": 0.5})
    right = make_run(model_id="model-b", tool_transcript=transcript)

    response = await client.post(
        "/api/v1/trajectories/compare",
        json=compare_body(native(left.id), native(right.id)),
    )
    assert response.status_code == 200
    body = response.json()
    assert set(body.keys()) == {"attempts", "flags", "paired_conclusion"}

    left_attempt, right_attempt = body["attempts"]
    assert left_attempt["source"] == "native_run"
    assert left_attempt["identity"]["attempt_id"] == left.id
    assert left_attempt["identity"]["task_id"] == "case-1"
    assert left_attempt["identity"]["arm"] == "model-a"
    assert right_attempt["identity"]["arm"] == "model-b"
    assert left_attempt["evidence_level"] == "detailed"
    assert left_attempt["steps"][0]["source_id"] == "tu-1"
    assert left_attempt["steps"][0]["credited"] is False
    assert left_attempt["credited_step"] is None
    assert left_attempt["starting_revision"] is None
    assert left_attempt["task_fingerprint_kind"] == "prompt"
    assert left_attempt["outcome"]["outcome_class"] == "success"

    # Same case, two native runs: task verified, revision exempt, both detailed.
    assert body["flags"] == []
    assert body["paired_conclusion"] == {"level": "detailed", "allowed": True, "reasons": []}


async def test_compare_native_run_not_found(client, make_run):
    run = make_run()
    response = await client.post(
        "/api/v1/trajectories/compare",
        json=compare_body(native(run.id), native("no-such-run")),
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


async def test_compare_same_attempt_is_refused(client, make_run):
    run = make_run()
    response = await client.post(
        "/api/v1/trajectories/compare",
        json=compare_body(native(run.id), native(run.id)),
    )
    assert response.status_code == 200
    body = response.json()
    assert [flag["code"] for flag in body["flags"]] == ["same_attempt"]
    assert body["paired_conclusion"]["level"] == "none"
    assert body["paired_conclusion"]["allowed"] is False
    assert body["paired_conclusion"]["reasons"]


# --------------------------------------------------------------------------- #
# Access control
# --------------------------------------------------------------------------- #


async def test_compare_restricted_viewer_names_only_the_side(initialized_db, make_run):
    left = make_run(config={"user": "bob", "case_id": "case-1"})
    right = make_run(config={"user": "alice", "case_id": "case-1"})
    app = build_app(viewer="alice")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.post(
            "/api/v1/trajectories/compare",
            json=compare_body(native(left.id), native(right.id)),
        )
    assert response.status_code == 403
    error = response.json()["error"]
    assert error["code"] == "trajectory_restricted"
    assert error["message"] == "The left attempt is not available to you"
    # The refusal leaks nothing about the attempt it protects.
    assert left.id not in response.text
    assert "case-1" not in response.text


async def test_compare_restricted_viewer_right_side(initialized_db, make_run):
    left = make_run(config={"user": "alice", "case_id": "case-1"})
    right = make_run(config={"user": "bob", "case_id": "case-1"})
    app = build_app(viewer="alice")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.post(
            "/api/v1/trajectories/compare",
            json=compare_body(native(left.id), native(right.id)),
        )
    assert response.status_code == 403
    assert response.json()["error"]["message"] == "The right attempt is not available to you"


async def test_compare_without_a_viewer_checks_nothing(client, make_run):
    """No verified claims on the request means no viewer to restrict against."""
    left = make_run(config={"user": "bob", "case_id": "case-1"})
    right = make_run(config={"user": "carol", "case_id": "case-1"})
    response = await client.post(
        "/api/v1/trajectories/compare",
        json=compare_body(native(left.id), native(right.id)),
    )
    assert response.status_code == 200


async def test_compare_allows_a_run_with_no_recorded_owner(initialized_db, make_run):
    """A run that records no owner stays comparable for a signed-in viewer.

    Every run created before owners were recorded is in this state; refusing
    them would lock signed-in users out of their own history.
    """
    left = make_run(config={"case_id": "case-1"})
    right = make_run(config={"case_id": "case-1"})
    app = build_app(viewer="alice")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.post(
            "/api/v1/trajectories/compare",
            json=compare_body(native(left.id), native(right.id)),
        )
    assert response.status_code == 200


async def test_posted_runs_record_their_owner_and_compare(initialized_db):
    """End to end with auth on: POST /runs records the caller, and comparing
    the runs it created works for that caller and is refused for another."""

    def build(viewer: str) -> FastAPI:
        application = FastAPI()
        register_exception_handlers(application)
        application.include_router(runs.router, prefix="/api/v1")
        application.include_router(trajectories.router, prefix="/api/v1")
        application.dependency_overrides[runs.get_model_factory] = (
            lambda: (lambda _request: FakeModel(script=[Text("hi")]))
        )
        application.dependency_overrides[agent_jobs.get_agent_job_store] = lambda: None

        @application.middleware("http")
        async def _viewer(request: Request, call_next):  # type: ignore[no-untyped-def]
            # What nimbus.auth.require_auth leaves behind for a verified caller.
            request.state.user = {"sub": viewer}
            return await call_next(request)

        return application

    transport = httpx.ASGITransport(app=build("alice"))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        created = []
        for _ in range(2):
            response = await ac.post(
                "/api/v1/runs",
                json={"model_id": "model-a", "user_prompt": "hi", "stream": False},
            )
            assert response.status_code == 200
            created.append(response.json())

        # The run row records the owner the token verified, not the body's.
        assert created[0]["config"]["user"] == "alice"
        assert created[1]["config"]["user"] == "alice"
        left_id, right_id = created[0]["id"], created[1]["id"]

        response = await ac.post(
            "/api/v1/trajectories/compare",
            json=compare_body(native(left_id), native(right_id)),
        )
        assert response.status_code == 200

    # The same runs, compared by a different signed-in user, are refused.
    transport = httpx.ASGITransport(app=build("bob"))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.post(
            "/api/v1/trajectories/compare",
            json=compare_body(native(left_id), native(right_id)),
        )
    assert response.status_code == 403
    error = response.json()["error"]
    assert error["code"] == "trajectory_restricted"
    assert error["message"] == "The left attempt is not available to you"


# --------------------------------------------------------------------------- #
# Updraft jobs
# --------------------------------------------------------------------------- #


async def test_compare_two_updraft_jobs(client, table):
    seed_job(table, jobId="job-1", outcome="succeeded")
    seed_job(
        table,
        jobId="job-2",
        outcome="failed",
        verificationPassed=False,
        tags={"benchmarkId": "bench-1", "taskId": "case-1", "team": "arm-b", "trial": 2},
    )

    response = await client.post(
        "/api/v1/trajectories/compare",
        json=compare_body(updraft("updraft-prod#job-1"), updraft("updraft-prod#job-2")),
    )
    assert response.status_code == 200
    body = response.json()
    left_attempt, right_attempt = body["attempts"]

    assert left_attempt["source"] == "updraft_job"
    assert left_attempt["identity"] == {
        "attempt_id": "updraft-prod#job-1",
        "task_id": "case-1",
        "benchmark_id": "bench-1",
        "arm": "arm-a",
        "trial": 1,
        "repository": "acme/app",
        "issue": 12,
        "kind": "implement",
    }
    assert right_attempt["identity"]["arm"] == "arm-b"
    assert right_attempt["identity"]["trial"] == 2
    assert left_attempt["starting_revision"] == BASE_SHA
    assert left_attempt["task_fingerprint"] == FINGERPRINT
    assert left_attempt["task_fingerprint_kind"] == "issue"
    assert left_attempt["evidence_level"] == "step_summary"
    assert left_attempt["outcome"]["outcome_class"] == "success"
    assert right_attempt["outcome"]["outcome_class"] == "failure"
    assert left_attempt["outcome"]["verification_passed"] is True
    assert right_attempt["outcome"]["verification_passed"] is False

    # The credited step is the first implement step, marked on both shapes.
    credited = left_attempt["credited_step"]
    assert credited["index"] == 0
    assert credited["source_id"] == "run-1"
    assert credited["kind"] == "implement"
    assert credited["model"] == "model-a"
    assert left_attempt["steps"][0]["credited"] is True
    assert left_attempt["steps"][1]["credited"] is False
    # Steps keep their stored order and only the contract fields.
    assert [step["kind"] for step in left_attempt["steps"]] == ["implement", "review"]
    assert "run_id" not in left_attempt["steps"][0]

    # Same task, same base sha, decided outcomes, same evidence level.
    assert body["flags"] == []
    assert body["paired_conclusion"]["level"] == "outcome_only"
    assert body["paired_conclusion"]["allowed"] is True


async def test_compare_updraft_jobs_with_different_starting_revisions(client, table):
    seed_job(table, jobId="job-1")
    seed_job(table, jobId="job-2", ran={"baseSha": OTHER_SHA, "issueFingerprint": FINGERPRINT})

    response = await client.post(
        "/api/v1/trajectories/compare",
        json=compare_body(updraft("updraft-prod#job-1"), updraft("updraft-prod#job-2")),
    )
    assert response.status_code == 200
    body = response.json()
    assert [flag["code"] for flag in body["flags"]] == ["different_starting_revision"]
    assert body["paired_conclusion"]["allowed"] is False


async def test_compare_updraft_job_not_found(client, table):
    seed_job(table, jobId="job-1")
    response = await client.post(
        "/api/v1/trajectories/compare",
        json=compare_body(updraft("updraft-prod#job-1"), updraft("updraft-prod#zzz")),
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


async def test_compare_updraft_job_without_a_table(initialized_db, make_run):
    """A server with no job table answers like the rest of /agent-jobs."""
    run = make_run()
    app = build_app(jobs=None)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.post(
            "/api/v1/trajectories/compare",
            json=compare_body(native(run.id), updraft("updraft-prod#job-1")),
        )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "agent_jobs_unavailable"


# --------------------------------------------------------------------------- #
# Mixed sources and request validation
# --------------------------------------------------------------------------- #


async def test_compare_mixed_sources_flags_unverifiable_revision(client, table, make_run):
    run = make_run(
        tool_transcript=[
            {
                "tool_use_id": "tu-1",
                "name": "read_file",
                "input": {},
                "output": "x",
                "duration_ms": 1,
                "error": None,
            }
        ]
    )
    seed_job(table, jobId="job-1")

    response = await client.post(
        "/api/v1/trajectories/compare",
        json=compare_body(native(run.id), updraft("updraft-prod#job-1")),
    )
    assert response.status_code == 200
    body = response.json()
    codes = [flag["code"] for flag in body["flags"]]
    # A native run records no starting revision, so a pair with an Updraft
    # job can never verify one; the evidence levels differ too.
    assert "unverifiable_starting_revision" in codes
    assert "mixed_evidence_levels" in codes
    assert body["paired_conclusion"]["level"] == "none"
    assert body["paired_conclusion"]["allowed"] is False


async def test_compare_rejects_an_unknown_source(client, make_run):
    run = make_run()
    response = await client.post(
        "/api/v1/trajectories/compare",
        json=compare_body({"source": "something_else", "id": run.id}, native(run.id)),
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


async def test_compare_rejects_a_missing_side(client):
    response = await client.post(
        "/api/v1/trajectories/compare", json={"left": native("run-1")}
    )
    assert response.status_code == 422
