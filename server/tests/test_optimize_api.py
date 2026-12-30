"""``GET /evaluations/optimize`` and ``/evaluations/suites``, over evaluations that really ran.

The rules are ``tests/test_optimize.py``'s. These show that what the engine stores is what
they read, that both lanes and both history backends serve it, and who sees what.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.config import Settings, get_settings
from nimbus.engine.fake_model import FakeModel, Text
from nimbus.errors import register_exception_handlers
from nimbus.evals import jobs as evals_jobs
from nimbus.evals.cloud import get_eval_table
from nimbus.evals.ddb_reader import EvalTable
from nimbus.evals.judge import FakeJudgeModel, get_judge_factory
from nimbus.routers import runs
from nimbus.store import db, ddb_items
from nimbus.store.ddb_history import DynamoHistoryRepo
from nimbus.store.history import EvaluationRecord
from nimbus.store.repo import SqliteHistoryRepo, get_repo
from tests.fake_table import FakeTable

OPTIMIZE = "/api/v1/evaluations/optimize"
SUITES = "/api/v1/evaluations/suites"
CASES = [
    {
        "id": "refund",
        "input": "Can I return these?",
        "judge": False,
        "assert": [{"contains": "ok"}],
    },
    {"id": "hours", "input": "When do you open?", "expected": "10am"},
]


def answer(request: Any) -> FakeModel:
    """``good`` answers what ``refund`` checks for, ``bad`` does not, ``flaky`` drops ``hours``."""
    if request.model_id == "flaky" and request.user_prompt == CASES[1]["input"]:
        return FakeModel(script=[{"error": RuntimeError("down")}])
    return FakeModel(script=[Text("no" if request.model_id == "bad" else "ok")])


@pytest.fixture(autouse=True)
def clean_jobs():
    evals_jobs.clear()
    yield
    evals_jobs.clear()


@pytest.fixture
def table() -> FakeTable:
    return FakeTable()


@pytest.fixture(params=["sqlite", "dynamodb"])
def repo(request, tmp_path, table):
    db.init_db(str(tmp_path / "optimize.db"))
    return SqliteHistoryRepo() if request.param == "sqlite" else DynamoHistoryRepo(table)


@pytest.fixture
def client_for(repo) -> Callable[..., httpx.AsyncClient]:
    """A client signed in as ``user`` (nobody, by default), with ``cloud`` as its other lane."""

    def build(user: str | None = None, cloud: FakeTable | None = None) -> httpx.AsyncClient:
        application = FastAPI()
        register_exception_handlers(application)
        application.include_router(runs.router, prefix="/api/v1")
        application.dependency_overrides[get_settings] = lambda: Settings(_env_file=None)
        application.dependency_overrides[get_repo] = lambda: repo
        application.dependency_overrides[runs.get_model_factory] = lambda: answer
        application.dependency_overrides[get_judge_factory] = lambda: lambda _id: FakeJudgeModel()
        application.dependency_overrides[get_eval_table] = lambda: cloud and EvalTable(cloud)

        @application.middleware("http")
        async def identify(request, call_next):
            if user is not None:
                request.state.user = {"sub": user}
            return await call_next(request)

        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application), base_url="http://testserver"
        )

    return build


@pytest.fixture
def client(client_for) -> httpx.AsyncClient:
    return client_for()


async def run_suite(client: httpx.AsyncClient, arm: str, model: str, **suite: Any) -> str:
    """Run the suite as ``arm`` through ``POST /evaluations``; its id, once finished."""
    accepted = await client.post(
        "/api/v1/evaluations",
        json={
            "kind": "suite",
            "arm": {"name": arm},
            "suite": {
                "name": "support",
                "run_config": {"model_id": model, "system_prompt": f"You are {arm}"},
                "cases": CASES,
                **suite,
            },
        },
    )
    assert accepted.status_code == 202, accepted.text
    evaluation_id = accepted.json()["id"]
    for _ in range(400):
        detail = (await client.get(f"/api/v1/evaluations/{evaluation_id}")).json()
        if detail["status"] not in ("pending", "running"):
            return evaluation_id
        await asyncio.sleep(0)
    raise AssertionError("evaluation never finished")


def store(repo: Any, *, ts: datetime | None = None, name: str = "support", **fields: Any) -> str:
    """A finished suite evaluation written straight to the history."""
    config = {
        "suite": {"name": name, "cases": [{"id": "a", "input": "q"}], "pass_threshold": 0.7},
        **fields.pop("config", {}),
    }
    record = repo.create_evaluation(
        kind="suite",
        run_ids=[],
        config=config,
        status="completed",
        result={"cases": [{"id": "a", "status": "passed", "score": 1.0}]},
        ts=ts,
        **fields,
    )
    return record.id


def ids(body: dict[str, Any]) -> list[str]:
    return [entry["evaluation_id"] for entry in body["compatible"]]


# --------------------------------------------------------------------------- #
# The preview
# --------------------------------------------------------------------------- #


async def test_two_arms_that_ran_are_paired_case_by_case(client):
    primary = await run_suite(client, "primary", "good", repeats=2)
    fallback = await run_suite(client, "fallback", "bad", repeats=3)

    response = await client.get(
        OPTIMIZE,
        params={"suite": "support", "reference_arm": "primary", "candidate_arm": "fallback"},
    )

    assert response.status_code == 200
    body = response.json()
    assert ids(body) == [primary, fallback]
    assert body["source"]["canonical_evaluation_id"] == fallback
    assert body["source"]["case_ids"] == ["refund", "hours"]
    assert (body["exclusions"], body["truncated"]) == ([], False)
    # A different model and system prompt per arm, and a different number of repeats.
    assert [entry["repeats"] for entry in body["compatible"]] == [2, 3]
    outcomes = {
        row["id"]: (row["reference"][0]["outcome"], row["candidate"][0]["outcome"], row["paired"])
        for row in body["paired"]["cases"]
    }
    assert outcomes == {"refund": ("passed", "failed", True), "hours": ("passed", "passed", True)}
    assert body["paired"]["paired_cases"] == 2
    # The repeats are the engine's own, and each opens the run it names.
    refund = body["paired"]["cases"][0]["candidate"][0]
    assert refund["evaluation_id"] == fallback
    assert len(refund["repeats"]) == len(refund["run_ids"]) == 3
    assert (await client.get(f"/api/v1/runs/{refund['run_ids'][0]}")).status_code == 200


async def test_a_case_that_never_ran_is_an_error_not_a_failure(client):
    await run_suite(client, "primary", "flaky")

    body = (await client.get(OPTIMIZE, params={"suite": "support"})).json()

    (entry,) = body["compatible"]
    assert entry["counts"] == {"passed": 1, "failed": 0, "error": 1, "missing": 0}
    hours = entry["cases"][1]
    assert (hours["outcome"], hours["status"], hours["run_ids"]) == ("error", "error", [])
    assert hours["error"]["message"]


async def test_editing_a_case_starts_a_new_history(client):
    before = await run_suite(client, "primary", "good")
    edited = [{**CASES[0], "input": "Can I send these back?"}, CASES[1]]
    after = await run_suite(client, "primary", "good", cases=edited[::-1])

    body = (await client.get(OPTIMIZE, params={"suite": "support"})).json()

    assert ids(body) == [after]
    (exclusion,) = body["exclusions"]
    assert (exclusion["evaluation_id"], exclusion["reason"]) == (
        before,
        "incompatible_case_definition",
    )
    assert exclusion["detail"]["changed"] == {"refund": ["input"]}


async def test_the_window_is_read_from_the_history_not_filtered_after(client, repo):
    base = datetime(2026, 8, 10, 12, tzinfo=UTC)
    stored = {day: store(repo, ts=base + timedelta(days=day)) for day in range(5)}

    async def between(**window: str) -> dict[str, Any]:
        return (await client.get(OPTIMIZE, params={"suite": "support", **window})).json()

    body = await between(since="2026-08-11T12:00:00Z", until="2026-08-13T12:00:00Z")
    assert ids(body) == [stored[1], stored[2], stored[3]]
    assert body["exclusions"] == []  # nothing outside it was read
    assert body["window"] == {
        "since": "2026-08-11T12:00:00+00:00",
        "until": "2026-08-13T12:00:00+00:00",
    }
    # A date alone is the whole day; another zone is the same instant; blank is no bound.
    assert ids(await between(since="2026-08-13", until="2026-08-13")) == [stored[3]]
    assert ids(await between(since="2026-08-14T14:00:00+02:00")) == [stored[4]]
    assert ids(await between(since="2026-08-14T14:00:01+02:00")) == []
    assert len(ids(await between(since="", until=""))) == 5


@pytest.mark.parametrize(
    ("params", "code"),
    [
        ({"reference_arm": "primary"}, "optimize_arm_selection_incomplete"),
        ({"reference_arm": "x", "candidate_arm": "x"}, "optimize_same_arm"),
        ({"reference_arm": "x", "candidate_arm": "y"}, "optimize_unknown_arm"),
        ({"since": "2026-08-02", "until": "2026-08-01"}, "optimize_window_inverted"),
        ({"since": "soon"}, "optimize_window_invalid"),
    ],
)
async def test_a_request_that_cannot_be_answered_is_a_named_400(client, params, code):
    response = await client.get(OPTIMIZE, params={"suite": "support", **params})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == code


async def test_a_suite_with_no_history_is_an_empty_preview(client):
    response = await client.get(OPTIMIZE, params={"suite": "never-run"})

    assert response.status_code == 200
    body = response.json()
    assert (body["source"], body["compatible"], body["arms"]) == (None, [], [])


async def test_a_suite_has_to_be_named(client):
    assert (await client.get(OPTIMIZE)).status_code == 422
    assert (await client.get(OPTIMIZE, params={"suite": ""})).status_code == 422


async def test_more_history_than_one_preview_reads_says_so(client, repo, monkeypatch):
    base = datetime(2026, 8, 1, tzinfo=UTC)
    stored = [store(repo, ts=base + timedelta(hours=n)) for n in range(103)]

    monkeypatch.setattr(runs, "MAX_OPTIMIZE_EVALUATIONS", 102)  # past the first page of 100
    body = (await client.get(OPTIMIZE, params={"suite": "support"})).json()
    assert (ids(body), body["truncated"]) == (stored[1:], True)  # the newest are the ones read
    assert (await client.get(SUITES)).json()["truncated"] is True

    monkeypatch.setattr(runs, "MAX_OPTIMIZE_EVALUATIONS", 103)
    body = (await client.get(OPTIMIZE, params={"suite": "support"})).json()
    assert (ids(body), body["truncated"]) == (stored, False)
    assert (await client.get(SUITES)).json()["truncated"] is False


# --------------------------------------------------------------------------- #
# The suites to choose from
# --------------------------------------------------------------------------- #


async def test_the_suites_with_history_are_listed(client, repo):
    base = datetime(2026, 8, 10, tzinfo=UTC)
    store(repo, ts=base, name="billing")
    store(repo, ts=base + timedelta(days=1))
    store(repo, ts=base + timedelta(days=2), name="billing")
    repo.create_evaluation(kind="determinism", run_ids=[], config={"n": 2})

    body = (await client.get(SUITES)).json()

    assert body == {
        "items": [
            {"name": "billing", "evaluations": 2, "last_ts": "2026-08-12T00:00:00+00:00"},
            {"name": "support", "evaluations": 1, "last_ts": "2026-08-11T00:00:00+00:00"},
        ],
        "truncated": False,
    }


async def test_neither_route_shadows_an_evaluation(client, repo):
    evaluation_id = store(repo)

    assert (await client.get(f"/api/v1/evaluations/{evaluation_id}")).status_code == 200


# --------------------------------------------------------------------------- #
# Who sees what
# --------------------------------------------------------------------------- #


async def test_a_signed_in_caller_reads_their_own_history(client_for):
    ada, grace = client_for("ada"), client_for("grace")
    mine = await run_suite(ada, "primary", "good")
    theirs = await run_suite(grace, "secret-arm", "good")
    await run_suite(grace, "secret-arm", "good", name="secret-suite")

    response = await ada.get(OPTIMIZE, params={"suite": "support"})

    body = response.json()
    assert ids(body) == [mine]
    assert [(e["evaluation_id"], e["reason"]) for e in body["exclusions"]] == [
        (None, "restricted")
    ] * 2
    for leaked in (theirs, "secret-arm", "secret-suite", "grace"):
        assert leaked not in response.text
    assert [suite["name"] for suite in (await ada.get(SUITES)).json()["items"]] == ["support"]
    # With no sign-in there is no one to keep it from.
    everyone = client_for()
    assert ids((await everyone.get(OPTIMIZE, params={"suite": "support"})).json()) == [mine, theirs]


# --------------------------------------------------------------------------- #
# The cloud lane
# --------------------------------------------------------------------------- #


async def test_the_cloud_lane_has_its_own_history(client_for, repo):
    base = datetime(2026, 8, 10, 12, tzinfo=UTC)
    local = store(repo)
    cloud = FakeTable(
        [
            ddb_items.evaluation_item(
                EvaluationRecord(
                    id=f"cloud-{day}",
                    ts=base + timedelta(days=day),
                    kind="suite",
                    status="completed",
                    config={
                        "suite": {
                            "name": "support",
                            "cases": [{"id": "a", "input": "q"}],
                            "pass_threshold": 0.7,
                        }
                    },
                    run_ids=[],
                    result={"cases": [{"id": "a", "status": "failed", "score": 0.0}]},
                    progress=None,
                    error=None,
                )
            )
            for day in range(3)
        ]
    )
    client = client_for(cloud=cloud)
    query = {"suite": "support", "execution": "cloud"}

    body = (await client.get(OPTIMIZE, params={**query, "since": "2026-08-11"})).json()
    assert ids(body) == ["cloud-1", "cloud-2"]
    assert body["compatible"][0]["ts"] == "2026-08-11T12:00:00+00:00"
    suites = (await client.get(SUITES, params={"execution": "cloud"})).json()["items"]
    assert [(suite["name"], suite["evaluations"]) for suite in suites] == [("support", 3)]
    assert ids((await client.get(OPTIMIZE, params={"suite": "support"})).json()) == [local]


@pytest.mark.parametrize("path", [OPTIMIZE, SUITES])
async def test_the_cloud_lane_is_a_400_where_there_is_none(client, path):
    response = await client.get(path, params={"suite": "support", "execution": "cloud"})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "cloud_lane_unavailable"
