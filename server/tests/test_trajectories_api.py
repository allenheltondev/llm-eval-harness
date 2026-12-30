"""``GET /trajectories/compare``: two stored attempts compared (#122)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from nimbus.agentjobs import lambda_app
from nimbus.agentjobs.store import AgentJobStore
from nimbus.config import Settings
from nimbus.evals.cloud import get_eval_table
from nimbus.evals.ddb_reader import EvalTable
from nimbus.routers.agent_jobs import get_agent_job_store
from nimbus.routers.runs import get_claims
from nimbus.store import db, ddb_items
from nimbus.store.repo import get_history_repo
from tests.fake_table import FakeTable
from tests.test_agentjobs import envelope
from tests.test_agentjobs_benchmark import bench_detail

URL = "/api/v1/trajectories/compare"
#: The window ``tests.test_agentjobs.detail``'s jobs finished in.
WINDOW = {"since": "2026-11-01T00:00:00Z", "until": "2026-11-30T00:00:00Z"}
CALL = {
    "tool_use_id": "tu-1",
    "name": "search",
    "input": {"api_key": "sk-live-9"},
    "output": "ok",
    "duration_ms": 5,
    "error": None,
}


@pytest.fixture(autouse=True)
def history(tmp_path):
    return db.init_db(str(tmp_path / "trajectories.db"))


@pytest.fixture
def table(app) -> FakeTable:
    """The stack's table, holding the Updraft jobs and the cloud lane's runs."""
    table = FakeTable()
    app.dependency_overrides[get_agent_job_store] = lambda: AgentJobStore(table)
    app.dependency_overrides[get_eval_table] = lambda: EvalTable(table)
    return table


def store_run(**overrides: Any) -> str:
    run = {
        "model_id": "model-a",
        "system_prompt": "You are support.",
        "user_prompt": "Can I return shoes?",
        "config": {"case_id": "refund"},
        "tool_transcript": [CALL],
        "metrics": {"cost_usd": 0.01},
        "status": "completed",
        **overrides,
    }
    return get_history_repo(Settings(_env_file=None)).create_run(**run).id


def store_job(table: FakeTable, arm: str, **overrides: Any) -> str:
    body = bench_detail("t-1", arm, **overrides)
    lambda_app.handle(envelope(body), AgentJobStore(table))
    return f"{body['stack']}#{body['jobId']}"


async def compare(client: httpx.AsyncClient, left: str, right: str, **sources: str):
    named = {"left_source": "native_run", "right_source": "native_run", **sources}
    return await client.get(URL, params={"left": left, "right": right, **named})


async def test_two_runs_of_a_case_compare_in_detail(client):
    body = (await compare(client, store_run(), store_run(model_id="model-b"))).json()

    assert [a["identity"]["arm"] for a in body["attempts"]] == ["model-a", "model-b"]
    assert [a["identity"]["task_id"] for a in body["attempts"]] == ["refund", "refund"]
    assert body["flags"] == []
    assert body["paired_conclusion"] == {"level": "detailed", "allowed": True, "reasons": []}
    assert body["attempts"][0]["steps"][0]["input"] == {"api_key": "[redacted]"}


async def test_two_trials_of_a_benchmark_task_compare(client, table):
    first = store_job(table, "flash")
    second = store_job(table, "nano", ok=False)

    response = await compare(
        client, first, second, left_source="updraft_job", right_source="updraft_job"
    )

    body = response.json()
    assert [a["identity"]["arm"] for a in body["attempts"]] == ["flash", "nano"]
    assert [a["outcome"]["outcome_class"] for a in body["attempts"]] == ["success", "failure"]
    assert body["paired_conclusion"]["level"] == "outcome_only"


async def test_each_side_is_read_from_its_own_store(client, table):
    run, job = store_run(), store_job(table, "flash")

    body = (await compare(client, job, run, left_source="updraft_job")).json()

    assert [a["source"] for a in body["attempts"]] == ["updraft_job", "native_run"]
    assert "mixed_evidence_levels" in [flag["code"] for flag in body["flags"]]
    assert body["paired_conclusion"]["level"] == "none"


async def test_a_job_that_lost_updrafts_own_outcome_is_as_undecided_as_in_its_report(client, table):
    lost = store_job(table, "flash", updraftOutcome=None)
    other = store_job(table, "nano")

    body = (
        await compare(client, lost, other, left_source="updraft_job", right_source="updraft_job")
    ).json()

    assert body["attempts"][0]["outcome"]["outcome"] == "succeeded"
    assert body["attempts"][0]["outcome"]["outcome_class"] == "unresolved"
    report = (await client.get("/api/v1/agent-jobs/benchmarks/run-1", params=WINDOW)).json()
    assert report["tasks"][0]["results"]["flash"]["outcome"] == "excluded"


async def test_a_cloud_run_is_found_where_the_history_store_has_none(client, table):
    cloud = {
        "id": "cloud-1",
        "ts": "2026-11-20T10:00:00+00:00",
        "model_id": "model-c",
        "system_prompt": "You are support.",
        "user_prompt": "Can I return shoes?",
        "config": {"case_id": "refund"},
        "status": "completed",
    }
    table.put_item(Item=ddb_items.run_item(cloud, evaluation_id="e-1"))

    body = (await compare(client, "cloud-1", store_run())).json()

    assert body["attempts"][0]["identity"]["arm"] == "model-c"


async def test_an_attempt_that_is_not_there_is_a_404(client, table):
    run = store_run()
    assert (await compare(client, "missing", run)).status_code == 404
    missing_job = await compare(client, run, "prod#missing", right_source="updraft_job")
    assert missing_job.status_code == 404


async def test_a_server_without_the_jobs_table_says_so(client):
    response = await compare(client, store_run(), "prod#a", right_source="updraft_job")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "agent_jobs_unavailable"


@pytest.mark.parametrize("sources", [{"left_source": "elsewhere"}, {"right_source": ""}])
async def test_a_source_nothing_comes_from_is_a_422(client, sources):
    assert (await compare(client, store_run(), store_run(), **sources)).status_code == 422


async def test_a_run_of_somebody_elses_is_refused_and_an_unowned_one_is_not(client, app):
    app.dependency_overrides[get_claims] = lambda: {"sub": "alice"}
    unowned = store_run()
    mine = store_run(config={"case_id": "refund", "user": "alice"})
    theirs = store_run(config={"case_id": "refund", "user": "bob"}, model_id="secret-arm")

    assert (await compare(client, unowned, mine)).status_code == 200

    for pair, side in (((theirs, mine), "left"), ((mine, theirs), "right")):
        response = await compare(client, *pair)
        assert response.status_code == 403
        assert response.json() == {
            "error": {
                "code": "trajectory_restricted",
                "message": f"The {side} attempt is not available to you",
                "detail": {"side": side},
            }
        }


async def test_the_route_is_behind_sign_in(client, monkeypatch):
    monkeypatch.setenv("NIMBUS_AUTH_USER_POOL_ID", "us-east-1_TestPool1")
    monkeypatch.setenv("NIMBUS_AUTH_CLIENT_ID", "client")
    assert (await compare(client, store_run(), store_run())).status_code == 401
