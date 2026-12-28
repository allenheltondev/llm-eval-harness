"""``GET /evaluations/optimize``: selecting from the history a server really holds.

The selection's own rules are in ``test_evals_optimize.py``. What is checked here is the
history it is given: read whole from either lane and store, by a caller with or without an
identity, with a guard on how much of a very long one is read.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.config import Settings
from nimbus.engine.fake_model import FakeModel, Text
from nimbus.errors import register_exception_handlers
from nimbus.evals import jobs as evals_jobs
from nimbus.evals.cloud import get_eval_table
from nimbus.evals.ddb_reader import EvalTable
from nimbus.evals.judge import FakeJudgeModel, get_judge_factory
from nimbus.routers import runs
from nimbus.store import db, ddb_items
from nimbus.store.ddb_history import DynamoHistoryRepo
from nimbus.store.repo import get_history_repo, get_repo
from tests.fake_table import FakeTable
from tests.test_evals_optimize import SUITE, evaluation

URL = "/api/v1/evaluations/optimize"
ME = {"sub": "me", "email": "me@example.com"}


@pytest.fixture(autouse=True)
def initialized_db(tmp_path):
    return db.init_db(str(tmp_path / "optimize-api.db"))


@pytest.fixture(autouse=True)
def clean_job_registry():
    evals_jobs.clear()
    yield
    evals_jobs.clear()


def build_app(claims: dict[str, Any] | None = None) -> FastAPI:
    """The runs router, behind a stand-in for sign-in when ``claims`` are given."""
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(runs.router, prefix="/api/v1")

    @application.middleware("http")
    async def identify(request, call_next):
        if claims is not None:
            request.state.user = claims
        return await call_next(request)

    return application


def client_for(application: FastAPI) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=application)
    return httpx.AsyncClient(transport=transport, base_url="http://testserver")


@pytest.fixture
def client() -> httpx.AsyncClient:
    return client_for(build_app())


def store(*evaluations: dict[str, Any]) -> None:
    """Put hand-built evaluations into this server's history."""
    repo = get_history_repo(Settings(_env_file=None))
    for stored in evaluations:
        fields = {**stored, "ts": datetime.fromisoformat(stored["ts"])}
        repo.create_evaluation(run_ids=[], **fields)


def cloud_table(*evaluations: dict[str, Any]) -> FakeTable:
    """A DynamoDB table holding hand-built evaluations as the worker's items."""
    return FakeTable([ddb_items.evaluation_item(stored) for stored in evaluations])


def ids(body: dict[str, Any]) -> list[str]:
    return [entry["evaluation_id"] for entry in body["compatible"]]


# --------------------------------------------------------------------------- #
# The selection, over HTTP
# --------------------------------------------------------------------------- #


async def test_a_suites_history_is_previewed_with_what_was_left_out(client):
    store(
        evaluation("p", day=1, arm="primary"),
        evaluation("f", day=2, arm="fallback"),
        evaluation("lenient", day=1, pass_threshold=0.5),
        evaluation("other", name="billing"),
    )

    response = await client.get(URL, params={"suite": SUITE})

    assert response.status_code == 200
    body = response.json()
    assert ids(body) == ["p", "f"]
    assert body["source"]["canonical_evaluation_id"] == "f"
    assert {entry["evaluation_id"]: entry["reason"] for entry in body["exclusions"]} == {
        "lenient": "incompatible_threshold",
        "other": "different_suite",
    }
    assert body["truncated"] is False
    assert "paired" not in body
    # SQLite forgets the offset; the reader still gets a moment, not a wall-clock time.
    assert body["compatible"][0]["ts"] == "2026-08-01T12:00:00+00:00"


async def test_choosing_two_arms_adds_their_outcomes(client):
    store(evaluation("p", day=1, arm="primary"), evaluation("f", day=2, arm="fallback"))

    response = await client.get(
        URL, params={"suite": SUITE, "reference_arm": "primary", "candidate_arm": "fallback"}
    )

    assert response.json()["paired"]["paired_cases"] == 2


async def test_the_window_takes_times_and_whole_days(client):
    store(*(evaluation(f"day-{day}", day=day) for day in (1, 2, 3)))

    by_day = await client.get(
        URL, params={"suite": SUITE, "since": "2026-08-02", "until": "2026-08-02"}
    )
    by_time = await client.get(URL, params={"suite": SUITE, "since": "2026-08-02T12:00:00.000Z"})

    assert ids(by_day.json()) == ["day-2"]
    assert ids(by_time.json()) == ["day-2", "day-3"]


@pytest.mark.parametrize(
    ("params", "code"),
    [
        ({"since": "2026-08-02", "until": "2026-08-01"}, "optimize_window_inverted"),
        ({"since": "soon"}, "optimize_window_invalid"),
        ({"reference_arm": "primary"}, "optimize_arm_selection_incomplete"),
        ({"reference_arm": "primary", "candidate_arm": "primary"}, "optimize_same_arm"),
        ({"reference_arm": "primary", "candidate_arm": "nope"}, "optimize_unknown_arm"),
    ],
)
async def test_a_request_that_cannot_be_answered_is_a_named_400(client, params, code):
    store(evaluation("p"))

    response = await client.get(URL, params={"suite": SUITE, **params})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == code


async def test_a_suite_has_to_be_named(client):
    assert (await client.get(URL)).status_code == 422
    assert (await client.get(URL, params={"suite": ""})).status_code == 422


async def test_a_suite_with_no_history_is_an_empty_preview(client):
    body = (await client.get(URL, params={"suite": "never-ran"})).json()

    assert body["source"] is None
    assert body["compatible"] == body["exclusions"] == body["arms"] == []


async def test_the_routes_do_not_shadow_an_evaluation(client):
    store(evaluation("e"))

    assert (await client.get("/api/v1/evaluations/e")).json()["id"] == "e"


# --------------------------------------------------------------------------- #
# The history it is given
# --------------------------------------------------------------------------- #


async def test_every_page_of_the_history_is_read(client, monkeypatch):
    monkeypatch.setattr(runs, "HISTORY_PAGE_SIZE", 2)
    store(*(evaluation(f"e{day}", day=day) for day in range(1, 6)))

    body = (await client.get(URL, params={"suite": SUITE})).json()

    assert ids(body) == ["e1", "e2", "e3", "e4", "e5"]
    assert body["truncated"] is False


@pytest.mark.parametrize(("limit", "read", "truncated"), [(2, 2, True), (3, 3, False)])
async def test_a_very_long_history_is_read_from_the_newest_and_says_so(
    client, monkeypatch, limit, read, truncated
):
    monkeypatch.setattr(runs, "MAX_OPTIMIZE_EVALUATIONS", limit)
    store(*(evaluation(f"e{day}", day=day) for day in (1, 2, 3)))

    body = (await client.get(URL, params={"suite": SUITE})).json()
    suites = (await client.get(f"{URL}/suites")).json()

    assert ids(body) == ["e1", "e2", "e3"][-read:]
    assert body["truncated"] is truncated
    assert suites == {"items": [{"name": SUITE, "evaluations": read}], "truncated": truncated}


async def test_a_deployed_servers_history_is_read_the_same_way(monkeypatch):
    monkeypatch.setattr(runs, "HISTORY_PAGE_SIZE", 1)
    application = build_app()
    table = cloud_table(evaluation("p", day=1), evaluation("f", day=2, arm="fallback"))
    application.dependency_overrides[get_repo] = lambda: DynamoHistoryRepo(table)

    async with client_for(application) as client:
        body = (await client.get(URL, params={"suite": SUITE})).json()

    assert ids(body) == ["p", "f"]


async def test_the_cloud_lane_is_read_only_when_asked_for():
    application = build_app()
    table = EvalTable(cloud_table(evaluation("in-the-cloud")))
    application.dependency_overrides[get_eval_table] = lambda: table
    store(evaluation("here"))

    async with client_for(application) as client:
        here = (await client.get(URL, params={"suite": SUITE})).json()
        cloud = (await client.get(URL, params={"suite": SUITE, "execution": "cloud"})).json()
        suites = (await client.get(f"{URL}/suites", params={"execution": "cloud"})).json()

    assert ids(here) == ["here"]
    assert ids(cloud) == ["in-the-cloud"]
    assert suites["items"] == [{"name": SUITE, "evaluations": 1}]


@pytest.mark.parametrize("path", [URL, f"{URL}/suites"])
async def test_asking_for_a_cloud_lane_there_is_not_is_a_400(client, path):
    response = await client.get(path, params={"suite": SUITE, "execution": "cloud"})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "cloud_lane_unavailable"


async def test_the_suites_to_choose_from_are_listed_last_run_first(client):
    store(
        evaluation("a", day=1, name="billing"),
        evaluation("b", day=2),
        evaluation("c", day=3, name="billing"),
        evaluation("d", day=4, kind="determinism"),
        evaluation("e", day=5, name=None),
    )

    assert (await client.get(f"{URL}/suites")).json() == {
        "items": [{"name": "billing", "evaluations": 2}, {"name": SUITE, "evaluations": 1}],
        "truncated": False,
    }


# --------------------------------------------------------------------------- #
# Who is asking
# --------------------------------------------------------------------------- #


async def test_a_signed_in_caller_does_not_see_other_peoples_evaluations():
    store(
        evaluation("mine", day=1, user="me"),
        evaluation("theirs", day=2, user="them", cases=[{"id": "their-case", "input": "q"}]),
        evaluation("their-suite", day=3, user="them", name="their-suite"),
    )

    async with client_for(build_app(ME)) as client:
        response = await client.get(URL, params={"suite": SUITE})
        suites = await client.get(f"{URL}/suites")

    body = response.json()
    assert ids(body) == ["mine"]
    assert body["source"]["canonical_evaluation_id"] == "mine"
    assert [entry["evaluation_id"] for entry in body["exclusions"]] == [None, None]
    assert "their" not in response.text and "them" not in response.text
    assert suites.json()["items"] == [{"name": SUITE, "evaluations": 1}]


async def test_without_sign_in_everything_is_the_callers(client):
    store(evaluation("a", day=1, user="one"), evaluation("b", day=2, user="another"))

    body = (await client.get(URL, params={"suite": SUITE})).json()

    assert ids(body) == ["a", "b"]


# --------------------------------------------------------------------------- #
# End to end
# --------------------------------------------------------------------------- #

ANSWERS = {"good-model": "The refund is approved.", "bad-model": "No."}


async def test_arms_that_really_ran_are_paired():
    """Two arms run through the engine: the fields read are the ones it writes."""
    application = build_app()
    application.dependency_overrides[runs.get_model_factory] = lambda: lambda request: FakeModel(
        script=[Text(ANSWERS[request.model_id])]
    )
    application.dependency_overrides[get_judge_factory] = lambda: lambda _id: FakeJudgeModel()

    def request(arm: str, model_id: str) -> dict[str, Any]:
        return {
            "kind": "suite",
            "arm": {"name": arm},
            "suite": {
                "name": SUITE,
                "run_config": {"model_id": model_id},
                "repeats": 2,
                "cases": [
                    {
                        "id": "refund",
                        "input": "Refund?",
                        "judge": False,
                        "assert": [{"contains": "refund"}],
                    }
                ],
            },
        }

    async with client_for(application) as client:
        started = {}
        for arm, model_id in (("primary", "good-model"), ("fallback", "bad-model")):
            created = await client.post("/api/v1/evaluations", json=request(arm, model_id))
            started[arm] = created.json()["id"]
            for _ in range(400):
                detail = (await client.get(f"/api/v1/evaluations/{started[arm]}")).json()
                if detail["status"] not in ("pending", "running"):
                    break
                await asyncio.sleep(0)

        body = (
            await client.get(
                URL,
                params={"suite": SUITE, "reference_arm": "primary", "candidate_arm": "fallback"},
            )
        ).json()

    assert body["exclusions"] == []
    [refund] = body["paired"]["cases"]
    assert refund["paired"] is True
    [reference], [candidate] = refund["reference"], refund["candidate"]
    assert (reference["evaluation_id"], reference["outcome"]) == (started["primary"], "passed")
    assert (candidate["evaluation_id"], candidate["outcome"]) == (started["fallback"], "failed")
    assert len(reference["repeats"]) == len(reference["run_ids"]) == 2
    assert not set(reference["run_ids"]) & set(candidate["run_ids"])
