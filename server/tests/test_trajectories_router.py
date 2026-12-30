"""``GET /trajectories/compare``: stored attempts, looked up, checked and compared."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.agentjobs.schemas import JobFinished
from nimbus.agentjobs.store import AgentJobStore
from nimbus.errors import register_exception_handlers
from nimbus.evals.cloud import get_eval_table
from nimbus.evals.ddb_reader import EvalTable
from nimbus.routers import agent_jobs, trajectories
from nimbus.store import db, ddb_items
from nimbus.store.repo import SqliteHistoryRepo, get_repo
from tests.fake_table import FakeTable
from tests.test_agentjobs import detail
from tests.test_auth import _bearer, _Signer, auth_enabled, jwks, signer  # noqa: F401

URL = "/api/v1/trajectories/compare"
RAN = {"baseSha": "a" * 40, "issueFingerprint": "f" * 16}
CALL = {
    "tool_use_id": "t-1",
    "name": "charge",
    "input": {"api_key": "sk-stored-1"},
    "output": "charged with sk-stored-1",
    "duration_ms": 3,
    "error": None,
}


@pytest.fixture
def table() -> FakeTable:
    return FakeTable()


@pytest.fixture
def repo(tmp_path) -> SqliteHistoryRepo:
    db.init_db(str(tmp_path / "trajectories.db"))
    return SqliteHistoryRepo()


@pytest.fixture
def make_run(repo) -> Callable[..., str]:
    def make(run_id: str, *, user: str | None = None, **fields: Any) -> str:
        config = {"case_id": "refund-1", **({"user": user} if user else {})}
        repo.create_run(
            **{
                "id": run_id,
                "model_id": "model-a",
                "system_prompt": "Be brief.",
                "user_prompt": "Refund order 7",
                "config": config,
                "status": "completed",
                "tool_transcript": [CALL],
                "metrics": {"cost_usd": 0.01},
                **fields,
            }
        )
        return run_id

    return make


@pytest.fixture
def make_job(table) -> Callable[..., str]:
    def make(job_id: str, team: str, trial: int = 1, **fields: Any) -> str:
        tags = {"benchmarkId": "pilot", "taskId": "checkout", "team": team, "trial": trial}
        AgentJobStore(table).put(
            JobFinished.model_validate(detail(jobId=job_id, ran=RAN, tags=tags, **fields))
        )
        return f"updraft-prod#{job_id}"

    return make


@pytest.fixture
def make_client(repo, table):
    """A client signed in with ``claims``, as ``require_auth`` leaves them; ``None`` where no
    one signs in."""

    def make(claims: dict[str, Any] | None = None, *, jobs: bool = True) -> httpx.AsyncClient:
        application = FastAPI()
        register_exception_handlers(application)
        application.include_router(trajectories.router, prefix="/api/v1")
        overrides = application.dependency_overrides
        overrides[get_repo] = lambda: repo
        overrides[get_eval_table] = lambda: EvalTable(table) if jobs else None
        overrides[agent_jobs.get_agent_job_store] = lambda: AgentJobStore(table) if jobs else None

        @application.middleware("http")
        async def identify(request, call_next):
            if claims is not None:
                request.state.user = claims
            return await call_next(request)

        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application), base_url="http://testserver"
        )

    return make


@pytest.fixture
async def client(make_client) -> AsyncIterator[httpx.AsyncClient]:
    async with make_client() as ac:
        yield ac


def pair(left: str, right: str, left_source="native_run", right_source="native_run"):
    return {
        "left": left,
        "right": right,
        "left_source": left_source,
        "right_source": right_source,
    }


def jobs(left: str, right: str) -> dict[str, str]:
    return pair(left, right, "updraft_job", "updraft_job")


async def test_two_runs_of_one_case_are_compared_in_detail(client, make_run):
    params = pair(make_run("a"), make_run("b", model_id="model-b", status="error"))
    response = await client.get(URL, params=params)
    assert response.status_code == 200
    body = response.json()
    assert body["paired_conclusion"] == {"level": "detailed", "allowed": True, "reasons": []}
    assert body["flags"] == []
    assert [a["identity"]["arm"] for a in body["attempts"]] == ["model-a", "model-b"]
    assert [a["outcome"]["outcome_class"] for a in body["attempts"]] == ["success", "failure"]
    assert body["attempts"][0]["steps"][0]["output"] == "charged with [redacted]"
    assert "sk-stored-1" not in response.text


async def test_two_trials_of_one_team_are_compared_on_their_outcome(client, make_job):
    params = jobs(make_job("j1", "flash"), make_job("j2", "flash", trial=2, outcome="failed"))
    body = (await client.get(URL, params=params)).json()
    assert [a["identity"]["trial"] for a in body["attempts"]] == [1, 2]
    assert [a["starting_revision"] for a in body["attempts"]] == ["a" * 40] * 2
    assert body["paired_conclusion"]["level"] == "outcome_only"


async def test_a_run_beside_a_job_says_why_nothing_follows(client, make_run, make_job):
    params = pair(make_run("a"), make_job("j1", "flash"), right_source="updraft_job")
    body = (await client.get(URL, params=params)).json()
    assert [a["source"] for a in body["attempts"]] == ["native_run", "updraft_job"]
    assert body["paired_conclusion"]["allowed"] is False
    assert [flag["code"] for flag in body["flags"]] == [
        "different_task",
        "unverifiable_starting_revision",
        "mixed_evidence_levels",
    ]


async def test_a_run_only_the_cloud_lane_has_is_found(client, table, make_run, repo):
    make_run("local")
    record = repo.get_run("local")
    table.put_item(Item=ddb_items.run_item({**vars(record), "id": "cloud"}))
    response = await client.get(URL, params=pair("local", "cloud"))
    assert response.json()["paired_conclusion"]["level"] == "detailed"


@pytest.mark.parametrize("missing", ["left", "right"])
@pytest.mark.parametrize("source", ["native_run", "updraft_job"])
async def test_an_attempt_that_is_not_there_is_named_by_its_side(
    client, make_run, make_job, missing, source
):
    here = make_run("a") if source == "native_run" else make_job("j1", "flash")
    ids = {"left": here, "right": here, missing: "gone"}
    response = await client.get(URL, params=pair(ids["left"], ids["right"], source, source))
    assert response.status_code == 404
    assert response.json()["error"] == {
        "code": "not_found",
        "message": f"The {missing} attempt was not found",
        "detail": {"side": missing},
    }


async def test_an_unknown_source_is_refused_before_anything_is_looked_up(client):
    response = await client.get(URL, params=pair("gone", "gone", right_source="evaluation"))
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "trajectory_unknown_source"
    assert error["detail"]["side"] == "right"


@pytest.mark.parametrize("absent", ["left", "right", "left_source", "right_source"])
async def test_both_attempts_must_be_named_in_full(client, absent):
    params = pair("a", "b")
    del params[absent]
    response = await client.get(URL, params=params)
    assert response.status_code == 422


async def test_a_server_with_no_job_table_says_so(make_client):
    async with make_client(jobs=False) as client:
        response = await client.get(URL, params=jobs("s#a", "s#b"))
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "agent_jobs_unavailable"


# --------------------------------------------------------------------------- #
# Who may compare what
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("side", ["left", "right"])
async def test_a_run_someone_else_started_is_refused_on_either_side(make_client, make_run, side):
    mine, theirs = make_run("mine", user="ada"), make_run("MARK-theirs", user="grace")
    ids = (theirs, mine) if side == "left" else (mine, theirs)
    async with make_client({"sub": "ada"}) as client:
        response = await client.get(URL, params=pair(*ids))
    assert response.status_code == 403
    assert response.json() == {
        "error": {
            "code": "trajectory_restricted",
            "message": f"The {side} attempt is not available to you",
            "detail": {"side": side},
        }
    }


async def test_someone_elses_run_is_refused_beside_a_job_too(make_client, make_run, make_job):
    params = pair(make_job("j1", "flash"), make_run("a", user="grace"), "updraft_job")
    async with make_client({"sub": "ada"}) as client:
        response = await client.get(URL, params=params)
    assert response.json()["error"]["detail"] == {"side": "right"}


async def test_a_run_is_compared_for_the_person_who_started_it(make_client, make_run, make_job):
    runs = pair(make_run("a", user="ada"), make_run("b", user="ada"))
    async with make_client({"sub": "ada"}) as client:
        assert (await client.get(URL, params=runs)).status_code == 200
        # Jobs are no one's: everyone granted the stack may read them.
        both = jobs(make_job("j1", "flash"), make_job("j2", "nano"))
        assert (await client.get(URL, params=both)).status_code == 200


async def test_a_run_from_before_owners_were_recorded_is_compared_for_anyone(make_client, make_run):
    """``GET /runs/{id}`` shows it to them already, and there is no one it is recorded as."""
    params = pair(make_run("old"), make_run("mine", user="ada"))
    async with make_client({"sub": "ada"}) as client:
        response = await client.get(URL, params=params)
    assert response.status_code == 200
    # Nor does the document say whose either is.
    assert "ada" not in response.text


async def test_claims_that_name_no_one_own_nothing(make_client, make_run):
    params = pair(make_run("a", user="ada"), make_run("b", user="ada"))
    async with make_client({"email": "someone@example.com"}) as client:
        assert (await client.get(URL, params=params)).status_code == 403


async def test_where_no_one_signs_in_every_run_is_compared(client, make_run):
    params = pair(make_run("a", user="ada"), make_run("b", user="grace"))
    assert (await client.get(URL, params=params)).status_code == 200


@pytest.mark.usefixtures("auth_enabled", "jwks")
async def test_the_route_is_behind_the_sign_in(app, repo, make_run, signer: _Signer):  # noqa: F811
    """Through the whole app: no token is a 401, and a token's ``sub`` is who is checked."""
    app.dependency_overrides[get_repo] = lambda: repo
    params = pair(make_run("mine", user="user-123"), make_run("theirs", user="someone-else"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        assert (await client.get(URL, params=params)).status_code == 401
        response = await client.get(URL, params=params, headers=_bearer(signer.token()))
    assert response.status_code == 403
    assert response.json()["error"]["detail"] == {"side": "right"}


def test_the_document_is_the_same_whoever_asks_for_it(repo, make_run):
    """What the route returns is what a comparison is exported as: nothing is added to it."""
    from nimbus.trajectory import compare_attempts

    make_run("a")
    make_run("b")
    document = trajectories.get_trajectory_comparison(
        "a", "b", "native_run", "native_run", repo=repo, table=None, jobs=None, claims=None
    )
    direct = compare_attempts(
        vars(repo.get_run("a")),
        vars(repo.get_run("b")),
        left_source="native_run",
        right_source="native_run",
    )
    assert document == direct == json.loads(json.dumps(document))
