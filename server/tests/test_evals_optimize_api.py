"""``GET /evaluations/optimize`` and ``/evaluations/suites``: selecting from a real history.

The rules themselves are pinned in ``test_evals_optimize.py``. Here: that they hold for what the
engine stores, that both lanes and both history backends are read (in full, up to a limit), and
that who is asking is the verified token's to say.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.config import Settings, get_settings
from nimbus.engine.fake_model import FakeModel, Text
from nimbus.errors import register_exception_handlers
from nimbus.evals import cloud
from nimbus.evals import engine as evals_engine
from nimbus.evals import jobs as evals_jobs
from nimbus.evals.ddb_reader import EvalTable
from nimbus.evals.judge import FakeJudgeModel, get_judge_factory
from nimbus.routers import runs
from nimbus.store import db, ddb_items
from nimbus.store.ddb_history import DynamoHistoryRepo
from nimbus.store.history import EvaluationRecord
from nimbus.store.repo import SqliteHistoryRepo, get_repo
from tests.fake_table import FakeTable
from tests.test_evals_optimize import SUITE, came_out, case, evaluation

NOON = datetime(2026, 8, 1, 12, tzinfo=UTC)

Client = Callable[..., httpx.AsyncClient]


@pytest.fixture(autouse=True)
def clean_jobs(monkeypatch):
    monkeypatch.setattr(evals_engine, "RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    evals_jobs.clear()
    yield
    evals_jobs.clear()


@pytest.fixture
def repo(tmp_path) -> SqliteHistoryRepo:
    db.init_db(str(tmp_path / "optimize-api.db"))
    return SqliteHistoryRepo()


@pytest.fixture
def table() -> FakeTable:
    return FakeTable()


@pytest.fixture
def client(repo, table) -> Client:
    """A client for a server whose verified caller is ``user`` (nobody, without sign-in)."""

    def build(user: str | None = None, *, history: Any = repo, lane: bool = True):
        application = FastAPI()
        register_exception_handlers(application)
        application.include_router(runs.router, prefix="/api/v1")
        application.dependency_overrides[get_settings] = lambda: Settings(_env_file=None)
        application.dependency_overrides[get_repo] = lambda: history
        application.dependency_overrides[cloud.get_eval_table] = lambda: (
            EvalTable(table) if lane else None
        )
        application.dependency_overrides[runs.get_model_factory] = lambda: answering
        application.dependency_overrides[get_judge_factory] = lambda: lambda _id: FakeJudgeModel()

        @application.middleware("http")
        async def identify(request, call_next):
            if user is not None:
                request.state.user = {"sub": user}
            return await call_next(request)

        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application), base_url="http://testserver/api/v1"
        )

    return build


def answering(request: Any) -> FakeModel:
    answers = {"good-model": "Refunds take 14 days. Happy to help.", "curt-model": "14 days."}
    return FakeModel(script=[Text(answers[request.model_id])])


def store(repo: Any, *evaluations: dict[str, Any]) -> None:
    for stored in evaluations:
        fields = ("id", "ts", "kind", "status", "config", "result")
        repo.create_evaluation(run_ids=[], **{field: stored[field] for field in fields})


async def optimize(client: httpx.AsyncClient, **params: Any) -> httpx.Response:
    return await client.get("/evaluations/optimize", params={"suite": SUITE, **params})


async def run_arm(client: httpx.AsyncClient, arm: str, model_id: str) -> str:
    """Run the suite for real, on a scripted model, and wait for it."""
    accepted = await client.post(
        "/evaluations",
        json={
            "kind": "suite",
            "arm": {"name": arm},
            "suite": {
                "name": SUITE,
                "repeats": 2,
                "run_config": {"model_id": model_id, "system_prompt": f"You are {arm}"},
                "cases": [
                    {
                        "id": name,
                        "input": f"{name}?",
                        "judge": False,
                        "assert": [{"contains": said}],
                    }
                    for name, said in (("refund", "14 days"), ("polite", "help"))
                ],
            },
        },
    )
    evaluation_id = accepted.json()["id"]
    for _ in range(400):
        detail = (await client.get(f"/evaluations/{evaluation_id}")).json()
        if detail["status"] not in ("pending", "running"):
            assert detail["status"] == "completed"
            return evaluation_id
        await asyncio.sleep(0)
    raise AssertionError("evaluation never finished")


# --------------------------------------------------------------------------- #
# What the engine stores
# --------------------------------------------------------------------------- #


async def test_two_arms_that_really_ran_are_found_and_paired(client):
    async with client() as http:
        primary = await run_arm(http, "primary", "good-model")
        fallback = await run_arm(http, "fallback", "curt-model")

        preview = (await optimize(http)).json()
        body = (await optimize(http, reference_arm="primary", candidate_arm="fallback")).json()
        stored = (await http.get(f"/evaluations/{fallback}")).json()

    assert [entry["evaluation_id"] for entry in preview["compatible"]] == [primary, fallback]
    assert preview["exclusions"] == []
    assert preview["source"]["case_ids"] == ["refund", "polite"]
    assert [arm["arm"] for arm in preview["arms"]] == ["primary", "fallback"]
    assert "paired" not in preview

    refund, polite = body["paired"]["cases"]
    assert (refund["paired"], polite["paired"]) == (True, True)
    assert body["paired"]["paired_cases"] == 2
    assert [side[0]["outcome"] for side in (refund["reference"], refund["candidate"])] == [
        "passed",
        "passed",
    ]
    assert [side[0]["outcome"] for side in (polite["reference"], polite["candidate"])] == [
        "passed",
        "failed",
    ]
    # Each side's repeats are the ones its own evaluation made.
    ran = {entry["id"]: entry for entry in stored["result"]["cases"]}["polite"]
    assert polite["candidate"][0]["evaluation_id"] == fallback
    assert polite["candidate"][0]["repeats"] == ran["repeats"]
    assert polite["candidate"][0]["run_ids"] == ran["run_ids"]
    assert len(ran["repeats"]) == 2


async def test_a_local_evaluations_time_comes_with_its_offset(client, repo):
    """SQLite hands it back without one, and a browser would read that as local time."""
    store(repo, evaluation("e", NOON))

    async with client() as http:
        body = (await optimize(http)).json()

    assert body["compatible"][0]["ts"] == "2026-08-01T12:00:00+00:00"


# --------------------------------------------------------------------------- #
# The request
# --------------------------------------------------------------------------- #


async def test_the_window_is_taken_from_the_query(client, repo):
    store(repo, *(evaluation(f"d{day}", NOON + timedelta(days=day)) for day in range(4)))

    async with client() as http:
        exact = (
            await optimize(http, since="2026-08-02T12:00:00.000Z", until="2026-08-03T12:00:00.000Z")
        ).json()
        days = (await optimize(http, since="2026-08-02", until="2026-08-03")).json()

    for body in (exact, days):
        assert [entry["evaluation_id"] for entry in body["compatible"]] == ["d1", "d2"]
        assert {entry["evaluation_id"]: entry["reason"] for entry in body["exclusions"]} == {
            "d0": "outside_window",
            "d3": "outside_window",
        }


async def test_a_blank_parameter_is_one_not_given(client, repo):
    store(repo, evaluation("e", NOON))

    async with client() as http:
        response = await optimize(http, since="", until="", reference_arm="", candidate_arm="")

    assert response.status_code == 200
    assert response.json()["window"] == {"since": None, "until": None}
    assert "paired" not in response.json()


@pytest.mark.parametrize(
    ("params", "code"),
    [
        ({"since": "2026-08-02", "until": "2026-08-01"}, "optimize_window_inverted"),
        ({"since": "yesterday"}, "optimize_window_invalid"),
        ({"reference_arm": "base"}, "optimize_arm_selection_incomplete"),
        ({"reference_arm": "base", "candidate_arm": "base"}, "optimize_same_arm"),
        ({"reference_arm": "base", "candidate_arm": "gone"}, "optimize_unknown_arm"),
    ],
)
async def test_what_is_wrong_with_a_request_is_a_named_400(client, repo, params, code):
    store(repo, evaluation("e", NOON, arm="base"))

    async with client() as http:
        response = await optimize(http, **params)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == code
    assert response.json()["error"]["message"]


@pytest.mark.parametrize("params", [{}, {"suite": ""}])
async def test_a_suite_has_to_be_named(client, params):
    async with client() as http:
        assert (await http.get("/evaluations/optimize", params=params)).status_code == 422


async def test_a_suite_nobody_ran_is_an_empty_preview(client):
    async with client() as http:
        response = await optimize(http)

    assert response.status_code == 200
    assert response.json() == {
        "source": None,
        "window": {"since": None, "until": None},
        "compatible": [],
        "exclusions": [],
        "arms": [],
        "truncated": False,
    }


# --------------------------------------------------------------------------- #
# Who is asking
# --------------------------------------------------------------------------- #


async def test_a_signed_in_viewer_learns_nothing_of_another_users_evaluation(client, repo):
    theirs = evaluation(
        "their-id",
        NOON + timedelta(days=1),
        arm="their-arm",
        results=[came_out("a", "failed", reasoning="their-reasoning")],
        config={"user": "them", "user_email": "them@example.com"},
    )
    store(repo, evaluation("mine", NOON, config={"user": "me"}), theirs)

    async with client("me") as http:
        body = (await optimize(http)).json()
        # Naming somebody else in the request is not how a viewer is decided.
        forged = (await optimize(http, viewer_user="them", user="them")).json()

    assert body == forged
    assert [entry["evaluation_id"] for entry in body["compatible"]] == ["mine"]
    assert body["source"]["canonical_evaluation_id"] == "mine"
    assert [(e["evaluation_id"], e["reason"]) for e in body["exclusions"]] == [(None, "restricted")]
    assert "their" not in json.dumps(body) and "them" not in json.dumps(body)


async def test_a_token_that_names_nobody_is_not_everybodys(client, repo):
    store(
        repo,
        evaluation("someones", NOON, config={"user": "them"}),
        evaluation("nobodys", NOON - timedelta(days=1)),
    )

    async with client("") as http:
        body = (await optimize(http)).json()

    assert [entry["evaluation_id"] for entry in body["compatible"]] == ["nobodys"]
    assert [entry["reason"] for entry in body["exclusions"]] == ["restricted"]


async def test_without_sign_in_nothing_is_restricted(client, repo):
    store(repo, evaluation("e", NOON, config={"user": "them"}))

    async with client() as http:
        assert (await optimize(http)).json()["exclusions"] == []


async def test_a_suite_only_another_user_ran_is_not_offered(client, repo):
    store(
        repo,
        evaluation("mine", NOON, config={"user": "me"}),
        evaluation("theirs", NOON, suite={"name": "secret"}, config={"user": "them"}),
    )

    async with client("me") as http:
        mine = (await http.get("/evaluations/suites")).json()
    async with client() as http:
        everyones = (await http.get("/evaluations/suites")).json()

    assert [suite["name"] for suite in mine["items"]] == [SUITE]
    assert {suite["name"] for suite in everyones["items"]} == {SUITE, "secret"}


# --------------------------------------------------------------------------- #
# The history that is read
# --------------------------------------------------------------------------- #


async def test_the_suites_offered_are_the_ones_in_the_history(client, repo):
    store(
        repo,
        evaluation("e1", NOON),
        evaluation("e2", NOON + timedelta(days=2)),
        evaluation("other", NOON + timedelta(days=5), suite={"name": "billing"}),
    )

    async with client() as http:
        body = (await http.get("/evaluations/suites")).json()

    assert body["truncated"] is False
    assert [suite["name"] for suite in body["items"]] == ["billing", SUITE]
    assert body["items"][1] == {
        "name": SUITE,
        "evaluations": 2,
        "first_ts": "2026-08-01T12:00:00+00:00",
        "last_ts": "2026-08-03T12:00:00+00:00",
    }


async def test_a_history_longer_than_a_page_is_read_to_the_end(client, repo):
    store(repo, *(evaluation(f"e{n:03}", NOON + timedelta(hours=n)) for n in range(205)))

    async with client() as http:
        body = (await optimize(http)).json()

    assert [entry["evaluation_id"] for entry in body["compatible"]] == [
        f"e{n:03}" for n in range(205)
    ]
    assert body["truncated"] is False


@pytest.mark.parametrize(("limit", "read"), [(3, 3), (102, 102), (105, 105), (200, 105)])
async def test_what_is_read_has_a_limit_and_leaving_some_out_is_said(
    client, repo, monkeypatch, limit, read
):
    monkeypatch.setattr(runs, "MAX_HISTORY_EVALUATIONS", limit)
    store(repo, *(evaluation(f"e{n:03}", NOON + timedelta(hours=n)) for n in range(105)))

    async with client() as http:
        preview = (await optimize(http)).json()
        suites = (await http.get("/evaluations/suites")).json()

    # The newest are the ones kept: they say what the suite is.
    assert [entry["evaluation_id"] for entry in preview["compatible"]] == [
        f"e{n:03}" for n in range(105 - read, 105)
    ]
    assert suites["items"][0]["evaluations"] == read
    assert preview["truncated"] is suites["truncated"] is (read < 105)


async def test_the_cloud_lane_is_read_when_asked_for_and_never_mixed_in(client, repo, table):
    store(repo, evaluation("local", NOON))
    cloud_row = evaluation("cloud", NOON, arm="base")
    table.add(
        ddb_items.evaluation_item(
            EvaluationRecord(**cloud_row, run_ids=[], progress=None, error=None)
        )
    )

    async with client() as http:
        local = (await optimize(http)).json()
        remote = (await optimize(http, execution="cloud")).json()
        suites = (await http.get("/evaluations/suites", params={"execution": "cloud"})).json()

    assert [entry["evaluation_id"] for entry in local["compatible"]] == ["local"]
    assert [entry["evaluation_id"] for entry in remote["compatible"]] == ["cloud"]
    assert remote["arms"] == [{"arm": "base", "evaluations": ["cloud"], "count": 1}]
    assert [suite["name"] for suite in suites["items"]] == [SUITE]


@pytest.mark.parametrize("path", ["/evaluations/optimize?suite=s", "/evaluations/suites?"])
async def test_the_cloud_lane_is_a_named_400_where_there_is_none(client, path):
    async with client(lane=False) as http:
        response = await http.get(f"{path}&execution=cloud")

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "cloud_lane_unavailable"


async def test_a_deployed_history_is_read_the_same_way(client, table):
    history = DynamoHistoryRepo(table)
    store(
        history,
        evaluation("e1", NOON, arm="base", results=[came_out("a"), came_out("b", "failed")]),
        evaluation("e2", NOON + timedelta(hours=1), arm="new", cases=[case("b"), case("a")]),
        evaluation("e3", NOON + timedelta(hours=2), kind="determinism"),
        *(evaluation(f"old{n}", NOON - timedelta(days=n + 1)) for n in range(120)),
    )

    async with client(history=history) as http:
        body = (
            await optimize(http, since=NOON.isoformat(), reference_arm="base", candidate_arm="new")
        ).json()

    assert [entry["evaluation_id"] for entry in body["compatible"]] == ["e1", "e2"]
    assert body["paired"]["paired_cases"] == 2
    left_out = [entry["reason"] for entry in body["exclusions"]]
    assert left_out.count("outside_window") == 120
    assert left_out.count("not_suite") == 1


async def test_these_routes_do_not_shadow_an_evaluations_own(client, repo):
    store(repo, evaluation("optimized", NOON))

    async with client() as http:
        assert (await http.get("/evaluations/optimized")).json()["id"] == "optimized"
