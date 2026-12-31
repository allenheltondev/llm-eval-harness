"""``GET /attempts/compare``, and what a run keeps so that it can be compared (#122).

Runs come from a real SQLite history and jobs from an in-memory table, each through the code
that writes them. Identity is injected as :func:`nimbus.auth.require_auth` leaves it.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlmodel import Session

from nimbus.agentjobs.schemas import JobFinished
from nimbus.agentjobs.store import AgentJobStore
from nimbus.config import Settings, get_settings
from nimbus.engine.fake_model import FakeModel, Text, ToolUseStep
from nimbus.errors import register_exception_handlers
from nimbus.evals import jobs as evals_jobs
from nimbus.evals.cloud import get_eval_table
from nimbus.evals.ddb_reader import EvalTable
from nimbus.evals.judge import FakeJudgeModel, get_judge_factory
from nimbus.routers import agent_jobs, attempts, runs
from nimbus.store import db, ddb_items, history
from tests.fake_table import FakeTable
from tests.test_agentjobs_benchmark import bench_detail

ALICE = {"sub": "alice", "email": "alice@example.com"}
BOB = {"sub": "bob", "email": "bob@example.com"}

FREEZE = ToolUseStep(
    "freeze_account",
    {
        "account_id": "A1",
        "transaction_ids": ["T1"],
        "reason": "velocity spike",
        "severity": "high",
        "freeze_duration": "temporary",
    },
)


@pytest.fixture(autouse=True)
def clean_jobs():
    evals_jobs.clear()
    yield
    evals_jobs.clear()


@pytest.fixture
def table() -> FakeTable:
    return FakeTable()


@pytest.fixture
def client_for(tmp_path, table) -> Callable[..., httpx.AsyncClient]:
    """A client signed in as ``claims``, or with sign-in off."""
    db.init_db(str(tmp_path / "attempts.db"))

    def build(claims: dict[str, Any] | None = None, *, deployed: bool = True):
        application = FastAPI()
        register_exception_handlers(application)
        application.include_router(runs.router, prefix="/api/v1")
        application.include_router(attempts.router, prefix="/api/v1")
        application.dependency_overrides |= {
            get_settings: lambda: Settings(_env_file=None, db_path="unused"),
            runs.get_model_factory: lambda: lambda _r: FakeModel(script=[FREEZE, Text("done")]),
            get_judge_factory: lambda: lambda _id: FakeJudgeModel(),
            get_eval_table: lambda: EvalTable(table) if deployed else None,
            agent_jobs.get_agent_job_store: lambda: AgentJobStore(table) if deployed else None,
        }

        @application.middleware("http")
        async def identify(request, call_next):
            if claims is not None:
                request.state.user = claims
            return await call_next(request)

        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application), base_url="http://testserver"
        )

    return build


def add_run(user: str | None = None, **fields: Any) -> str:
    config = {"case_id": "refund-1"} | ({"user": user} if user else {})
    with Session(db.get_engine()) as session:
        return history.create_run(
            session,
            **{
                "model_id": "model-a",
                "system_prompt": "",
                "user_prompt": "hi",
                "config": config,
                "status": "completed",
                **fields,
            },
        ).id


def add_job(table: FakeTable, arm: str, **overrides: Any) -> str:
    stored = AgentJobStore(table).put(
        JobFinished.model_validate(bench_detail("auth-fix", arm, **overrides))
    )
    return stored["id"]


async def compare(client: httpx.AsyncClient, left: str, right: str) -> httpx.Response:
    """Compare two ids, telling a job's (``stack#jobId``) from a run's."""
    params = {"left": left, "right": right}
    for side, ref in list(params.items()):
        params[f"{side}_source"] = "updraft_job" if "#" in ref else "native_run"
    return await client.get("/api/v1/attempts/compare", params=params)


def error(response: httpx.Response) -> tuple[int, str, str]:
    body = response.json()["error"]
    return response.status_code, body["code"], body["message"]


# --------------------------------------------------------------------------- #
# Reading both sources
# --------------------------------------------------------------------------- #


async def test_two_benchmark_attempts_compare_from_their_stored_events(client_for, table):
    left = add_job(table, "flash", tags={"benchmarkId": "b", "taskId": "auth-fix", "team": "flash"})
    right = add_job(table, "nano", ok=False)

    response = await compare(client_for(), left, right)

    assert response.status_code == 200
    body = response.json()
    assert [a["identity"]["arm"] for a in body["attempts"]] == ["flash", "nano"]
    assert [a["outcome"]["outcome_class"] for a in body["attempts"]] == ["success", "failure"]
    assert body["attempts"][0]["credited_step"]["model"] == "model-a"
    assert body["flags"] == []
    assert body["paired_conclusion"] == {"level": "outcome_only", "allowed": True, "reasons": []}


async def test_a_job_that_lost_updrafts_own_outcome_is_unresolved_here_as_in_its_report(
    client_for, table
):
    left = add_job(table, "flash", updraftOutcome=None)
    right = add_job(table, "nano")

    body = (await compare(client_for(), left, right)).json()

    assert body["attempts"][0]["outcome"]["outcome"] == "succeeded"
    assert body["attempts"][0]["outcome"]["outcome_class"] == "unresolved"
    assert body["paired_conclusion"]["reasons"] == ["outcome_unresolved"]


async def test_a_run_and_a_job_compare_with_their_evidence_kept_apart(client_for, table):
    call = {"tool_use_id": "c1", "name": "read", "input": {"api_key": "sk-live-1234"}}
    left = add_run(config={"case_id": "auth-fix"}, tool_transcript=[call])
    right = add_job(table, "flash")

    body = (await compare(client_for(), left, right)).json()

    assert [a["evidence_level"] for a in body["attempts"]] == ["detailed", "step_summary"]
    assert [f["code"] for f in body["flags"]] == [
        "unverifiable_starting_revision",
        "mixed_evidence_levels",
    ]
    assert body["paired_conclusion"]["level"] == "none"
    assert "sk-live-1234" not in json.dumps(body)


async def test_a_run_only_the_cloud_lane_has_is_found_there(client_for, table):
    with Session(db.get_engine()) as session:
        record = history.create_run(
            session, model_id="m", system_prompt="", user_prompt="hi", status="completed"
        )
        history.delete_run(session, record.id)
    table.add(ddb_items.run_item(record))

    response = await compare(client_for(), record.id, add_run(config={}))
    assert response.status_code == 200
    assert response.json()["attempts"][0]["identity"]["attempt_id"] == record.id


async def test_an_attempt_that_cannot_be_read_is_that_routes_own_error(client_for, table):
    known = add_run()
    client = client_for()
    assert error(await compare(client, known, "missing"))[:2] == (404, "not_found")
    assert error(await compare(client, "missing", known))[:2] == (404, "not_found")
    assert error(await compare(client, known, "updraft-prod#missing"))[:2] == (404, "not_found")
    # A laptop has no table of jobs, but its runs still compare.
    local = client_for(deployed=False)
    unavailable = await compare(local, known, "updraft-prod#job")
    assert error(unavailable)[:2] == (400, "agent_jobs_unavailable")
    assert (await compare(local, known, add_run())).status_code == 200


async def test_both_attempts_and_their_sources_are_asked_for_by_name(client_for):
    client = client_for()
    both = {"left": "a", "right": "b", "left_source": "native_run", "right_source": "native_run"}
    for wrong in (
        {k: v for k, v in both.items() if k != "right"},
        {k: v for k, v in both.items() if k != "left_source"},
        both | {"right_source": "zip"},
        both | {"left": ""},
    ):
        response = await client.get("/api/v1/attempts/compare", params=wrong)
        assert response.status_code == 422


# --------------------------------------------------------------------------- #
# Who may compare what
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("side", ["left", "right"])
async def test_another_users_run_is_refused_on_either_side(client_for, side):
    mine, theirs = add_run("alice"), add_run("bob", user_prompt="Bob's private prompt")
    pair = (theirs, mine) if side == "left" else (mine, theirs)

    response = await compare(client_for(ALICE), *pair)

    assert error(response) == (
        403,
        "trajectory_restricted",
        f"The {side} attempt is not available to you",
    )
    assert theirs not in response.text and "private" not in response.text
    # Whose it is decides, not which stack it is on: Bob may, and so may a stack with no sign-in.
    assert (await compare(client_for(BOB), theirs, add_run("bob"))).status_code == 200
    assert (await compare(client_for(), *pair)).status_code == 200


async def test_what_belongs_to_the_stack_is_anyones_to_compare(client_for, table):
    """A run from before runs kept their user, and a job, which has none."""
    client = client_for(ALICE)
    unowned = add_run()
    assert (await compare(client, unowned, add_run("alice"))).status_code == 200
    assert (await compare(client, unowned, add_job(table, "flash"))).status_code == 200
    assert (await compare(client, unowned, add_run("bob"))).status_code == 403


# --------------------------------------------------------------------------- #
# What a run keeps, so that it can be matched and shown to its user
# --------------------------------------------------------------------------- #


def body_for(**fields: Any) -> dict[str, Any]:
    return {"model_id": "m", "user_prompt": "hi", "toolset": "fraud-detection", **fields}


async def finished(client: httpx.AsyncClient, evaluation: dict[str, Any]) -> dict[str, Any]:
    accepted = await client.post("/api/v1/evaluations", json=evaluation)
    assert accepted.status_code == 202, accepted.text
    for _ in range(400):
        detail = (await client.get(f"/api/v1/evaluations/{accepted.json()['id']}")).json()
        if detail["status"] not in ("pending", "running"):
            return detail
        await asyncio.sleep(0)
    raise AssertionError("evaluation never finished")


async def test_a_signed_in_users_runs_are_theirs_and_compare_in_detail(client_for):
    alice = client_for(ALICE)
    first, second = [
        (await alice.post("/api/v1/runs", json=body_for(stream=False))).json() for _ in range(2)
    ]
    assert first["config"]["user"] == "alice"
    assert "case_id" not in first["config"]

    compared = await compare(alice, first["id"], second["id"])

    assert compared.json()["paired_conclusion"]["level"] == "detailed"
    assert [s["name"] for s in compared.json()["attempts"][0]["steps"]] == ["freeze_account"]
    assert (await compare(client_for(BOB), first["id"], second["id"])).status_code == 403


async def test_a_run_request_cannot_claim_a_user_or_a_case(client_for):
    alice = client_for(ALICE)
    for claimed in ({"user": "bob"}, {"case_id": "refund-1"}, {"attribution": {"user": "bob"}}):
        assert (await alice.post("/api/v1/runs", json=body_for(**claimed))).status_code == 422


@pytest.mark.parametrize("claims", [ALICE, None], ids=["signed in", "sign-in off"])
async def test_a_suites_runs_keep_their_case_so_its_repeats_can_be_matched(client_for, claims):
    client = client_for(claims)
    suite = {
        "run_config": {"model_id": "m", "toolset": "fraud-detection"},
        "repeats": 2,
        "cases": [
            {"id": "freeze", "input": "Freeze A1", "criteria": "froze it"},
            {"id": "refund", "input": "Refund A1", "criteria": "refunded it"},
        ],
    }
    detail = await finished(client, {"kind": "suite", "suite": suite})
    freeze, refund = [case["run_ids"] for case in detail["result"]["cases"]]

    kept = (await client.get(f"/api/v1/runs/{freeze[0]}")).json()["config"]
    assert kept["case_id"] == "freeze"
    assert kept.get("user") == (claims or {}).get("sub")

    trials = (await compare(client, *freeze)).json()
    assert [a["identity"]["task_id"] for a in trials["attempts"]] == ["freeze", "freeze"]
    # Which repeat each was is not recorded on a run, and is not made up.
    assert [a["identity"]["trial"] for a in trials["attempts"]] == [None, None]
    assert trials["paired_conclusion"]["level"] == "detailed"
    crossed = (await compare(client, freeze[0], refund[0])).json()
    assert crossed["paired_conclusion"]["reasons"] == ["different_task"]


async def test_a_determinism_evaluations_repeats_are_its_users_too(client_for):
    alice = client_for(ALICE)
    detail = await finished(alice, {"kind": "determinism", "n": 2, "run_config": body_for()})
    first, second = detail["run_ids"]
    assert (await compare(alice, first, second)).json()["flags"] == []
    assert (await compare(client_for(BOB), first, second)).status_code == 403
