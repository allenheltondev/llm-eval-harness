"""Immutable suite versions, and the benchmarks launched from them (#96)."""

from __future__ import annotations

import copy
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from botocore.exceptions import ClientError
from fastapi import FastAPI

from nimbus.agentjobs import suites as suite_mod
from nimbus.agentjobs.benches import BenchStore, new_bench
from nimbus.agentjobs.store import AgentJobStore
from nimbus.agentjobs.suites import (
    SuiteStore,
    content_hash,
    from_bench,
    launch_bench,
    parse_document,
    revise,
    suite_content,
    suite_task,
    version_hash,
)
from nimbus.errors import BadRequestError, ConflictError, NotFoundError, register_exception_handlers
from nimbus.routers import agent_jobs, benches, suites
from nimbus.tenants import Tenant
from tests.fake_table import FakeTable
from tests.test_benches import FakeUpdraft, catalog

REPO = "acme/sandbox"


def stored_bench(benchmark_id: str = "pilot", **overrides: Any) -> dict[str, Any]:
    """A bench with two tasks."""
    b = new_bench({"benchmark_id": benchmark_id, "workflow": "build"}, catalog())
    b["teams"] = ["flash-team"]
    b["tasks"] = [
        {"id": "retry", "issue": 17, "tags": ["ui"]},
        {"id": "docs", "issue": 18, "tags": []},
    ]
    return {**b, **overrides}


ISSUES = [{"number": 17, "title": "Retry backoff"}, {"number": 18, "title": "Docs"}]


def titled(**overrides: Any) -> dict[str, Any]:
    return catalog(**{"issues": copy.deepcopy(ISSUES), **overrides})


def content() -> dict[str, Any]:
    return from_bench(stored_bench(), titled())


def _task(**overrides: Any) -> dict[str, Any]:
    return {"id": "retry", "issue": 17, **overrides}


# --------------------------------------------------------------------------- #
# A version's content
# --------------------------------------------------------------------------- #


def test_a_snapshot_keeps_each_tasks_issue_tags_and_title_in_id_order():
    snap = content()
    assert snap == {
        "format": "nimbus.suite/v2",
        "repository": REPO,
        "tasks": [
            {"id": "docs", "issue": 18, "issue_title": "Docs", "tags": [], "difficulty": None},
            {
                "id": "retry",
                "issue": 17,
                "issue_title": "Retry backoff",
                "tags": ["ui"],
                "difficulty": None,
            },
        ],
    }
    # Without the catalog the titles are unknown, and nothing else changes.
    untitled = from_bench(stored_bench())
    assert [t["issue_title"] for t in untitled["tasks"]] == [None, None]


def test_the_hash_covers_the_tasks_not_their_order_or_where_they_came_from():
    snap = content()
    reordered = suite_content(REPO, list(reversed(snap["tasks"])))
    assert version_hash(reordered) == version_hash(snap)
    assert version_hash(revise(snap, tags={"retry": ["ui", "api"]})) != version_hash(snap)
    assert version_hash(revise(snap, difficulty={"docs": "easy"})) != version_hash(snap)
    assert content_hash({"b": 1, "a": 2}) == content_hash({"a": 2, "b": 1})


def test_a_revision_changes_difficulty_tags_or_drops_tasks_and_names_only_real_ones():
    snap = revise(content(), difficulty={"retry": "hard"}, tags={"docs": ["b", "a"]}, drop=[])
    assert snap["tasks"][1]["difficulty"] == "hard"
    assert snap["tasks"][0]["tags"] == ["a", "b"]
    assert [t["id"] for t in revise(snap, drop=["docs"])["tasks"]] == ["retry"]
    with pytest.raises(BadRequestError, match="No task nope"):
        revise(snap, drop=["nope"])
    with pytest.raises(BadRequestError, match="difficulty must be one of"):
        revise(snap, difficulty={"retry": "brutal"})
    with pytest.raises(BadRequestError, match="at least one task"):
        revise(snap, drop=["docs", "retry"])


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("nope", "Each task must be an object"),
        (_task(id="no spaces"), "id must be an id"),
        (_task(extra=1), "unknown keys extra"),
        (_task(base_sha="a" * 40), "unknown keys base_sha"),
        (_task(issue=0), "issue must be"),
        (_task(issue_title="x" * 301), "issue_title must be"),
        (_task(tags=["no spaces"]), "tags must be"),
        (_task(difficulty="trivial"), "difficulty must be"),
    ],
)
def test_a_task_that_is_not_one_is_refused(raw, message):
    with pytest.raises(BadRequestError, match=message):
        suite_task(raw)


def test_a_suite_is_one_repository_and_distinct_tasks_within_limits(monkeypatch):
    with pytest.raises(BadRequestError, match="owner/name"):
        suite_content("nope", [_task()])
    with pytest.raises(BadRequestError, match="once"):
        suite_content(REPO, [_task(), _task()])
    monkeypatch.setattr(suite_mod, "MAX_TASKS", 1)
    with pytest.raises(BadRequestError, match="at most 1 tasks"):
        suite_content(REPO, [_task(), _task(id="other")])


def test_an_export_imports_as_the_same_hash_and_an_edited_one_is_refused():
    snap = content()
    exported = {**snap, "suite_id": "core", "revision": 3, "hash": version_hash(snap)}
    assert version_hash(parse_document(exported)) == exported["hash"]
    edited = copy.deepcopy(exported)
    edited["tasks"][0]["tags"] = ["sneaky"]
    with pytest.raises(BadRequestError, match="changed after export"):
        parse_document(edited)
    del edited["hash"]
    assert version_hash(parse_document(edited)) != exported["hash"]
    for bad, message in (
        ("x", "must be an object"),
        ({"format": "nimbus.suite/v1"}, "Only nimbus.suite/v2"),
        ({"repository": REPO}, "list of tasks"),
    ):
        with pytest.raises(BadRequestError, match=message):
            parse_document(bad)


# --------------------------------------------------------------------------- #
# Storage: written once, never changed
# --------------------------------------------------------------------------- #


def test_each_change_is_a_new_revision_and_the_same_content_is_not():
    store = SuiteStore(FakeTable())
    first, created = store.save("core", content(), source="bench", source_ref="pilot")
    assert created and first["revision"] == 1 and first["parent"] is None
    again, created = store.save("core", content(), source="bench")
    assert not created and again == first
    second, created = store.save("core", revise(content(), drop=["docs"]), source="clone")
    assert created and second["revision"] == 2
    assert second["parent"] == {"suite_id": "core", "revision": 1, "hash": first["hash"]}
    assert store.require("core", 1) == first
    assert store.require("core") == second
    assert [r["revision"] for r in store.revisions("core")] == [1, 2]
    with pytest.raises(ConflictError, match="never changed"):
        store.put({**first, "tasks": []})
    with pytest.raises(NotFoundError):
        store.require("core", 9)
    with pytest.raises(NotFoundError):
        store.require("missing")


def test_a_suite_stays_on_one_repository_and_a_description_is_short():
    store = SuiteStore(FakeTable())
    store.save("core", content(), source="bench")
    elsewhere = suite_content("acme/other", [_task()])
    with pytest.raises(ConflictError, match="another repository"):
        store.save("core", elsewhere, source="import")
    with pytest.raises(BadRequestError, match="description"):
        store.save("core", content(), source="bench", description="x" * 501)


def test_a_revision_that_keeps_losing_the_race_gives_up(monkeypatch):
    store = SuiteStore(FakeTable())

    def taken(version: dict[str, Any]) -> dict[str, Any]:
        raise ConflictError("taken")

    monkeypatch.setattr(store, "put", taken)
    with pytest.raises(ConflictError, match="kept getting new revisions"):
        store.save("core", content(), source="bench")


def test_a_put_failing_otherwise_is_raised():
    class Broken(FakeTable):
        def put_item(self, **_: Any) -> dict[str, Any]:
            raise ClientError({"Error": {"Code": "Throttled"}}, "PutItem")

    with pytest.raises(ClientError):
        SuiteStore(Broken()).save("core", content(), source="bench")


def test_the_listing_has_each_suites_latest_revision_without_tasks():
    table = FakeTable()
    store = SuiteStore(table)
    store.save("core", content(), source="bench")
    store.save("core", revise(content(), drop=["docs"]), source="clone")
    store.save("other", content(), source="clone")
    listed = {item["suite_id"]: item for item in store.list()}
    assert set(listed) == {"core", "other"}
    assert listed["core"]["revision"] == 2 and listed["core"]["revisions"] == 2
    assert listed["core"]["task_count"] == 1 and "tasks" not in listed["core"]


# --------------------------------------------------------------------------- #
# Launching
# --------------------------------------------------------------------------- #


def version() -> dict[str, Any]:
    saved, _ = SuiteStore(FakeTable()).save(
        "core", revise(content(), difficulty={"retry": "hard"}), source="bench"
    )
    return saved


def test_a_launched_benchmark_runs_the_versions_tasks_with_the_teams_named():
    v = version()
    b = launch_bench(
        v,
        {"benchmark_id": "run-a", "workflow": "build", "teams": ["a", "r"]},
        titled(),
    )
    assert b["teams"] == ["a", "r"] and b["actor"] == "allen"
    assert b["tasks"] == [
        {"id": "docs", "issue": 18, "tags": [], "difficulty": None},
        {"id": "retry", "issue": 17, "tags": ["ui"], "difficulty": "hard"},
    ]
    assert b["suite"] == {"suite_id": "core", "revision": 1, "hash": v["hash"]}


@pytest.mark.parametrize(
    ("spec", "cat", "error", "message"),
    [
        ({"workflow": "build"}, titled(), BadRequestError, "at least one team"),
        ({"workflow": "build", "teams": ["no spaces"]}, titled(), BadRequestError, "team must be"),
        (
            {"workflow": "build", "teams": ["a"], "actor": "mallory"},
            titled(),
            BadRequestError,
            "allowed to dispatch",
        ),
        (
            {"workflow": "build", "teams": ["a"]},
            titled(repository="acme/other"),
            ConflictError,
            "another repository",
        ),
    ],
)
def test_a_launch_updraft_would_refuse_is_refused(spec, cat, error, message):
    with pytest.raises(error, match=message):
        launch_bench(version(), spec, cat)


# --------------------------------------------------------------------------- #
# The routes
# --------------------------------------------------------------------------- #


def make_app(table: FakeTable, updraft: FakeUpdraft | None) -> FastAPI:
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(benches.router, prefix="/api/v1")
    application.include_router(suites.router, prefix="/api/v1")
    application.dependency_overrides[benches.get_bench_store] = lambda: BenchStore(table)
    application.dependency_overrides[suites.get_suite_store] = lambda: SuiteStore(table)
    if updraft is not None:
        application.dependency_overrides[benches.get_updraft] = updraft.client
    application.dependency_overrides[agent_jobs.get_agent_job_store] = lambda: AgentJobStore(table)
    application.dependency_overrides[suites.get_optional_updraft] = (
        updraft.client if updraft is not None else (lambda: None)
    )
    return application


@pytest.fixture
def table() -> FakeTable:
    table = FakeTable()
    BenchStore(table).create(stored_bench())
    return table


@pytest.fixture
def updraft() -> FakeUpdraft:
    fake = FakeUpdraft()
    fake.catalog = titled()
    return fake


@pytest.fixture
async def client(table, updraft) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=make_app(table, updraft))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


async def test_a_suite_is_snapshotted_revised_cloned_exported_and_imported(client):
    made = await client.post("/api/v1/suites", json={"suite_id": "core", "bench": "pilot"})
    assert made.status_code == 201
    first = made.json()
    assert first["created"] and first["revision"] == 1 and first["source"] == "bench"
    assert first["tasks"][1]["issue_title"] == "Retry backoff"
    same = (await client.post("/api/v1/suites", json={"suite_id": "core", "bench": "pilot"})).json()
    assert not same["created"] and same["revision"] == 1

    revised = await client.post(
        "/api/v1/suites",
        json={
            "suite_id": "core",
            "from": {"suite_id": "core", "revision": 1},
            "difficulty": {"retry": "hard"},
            "tags": {"docs": ["docs"]},
            "drop": [],
            "description": "harder",
        },
    )
    second = revised.json()
    assert second["revision"] == 2 and second["parent"]["hash"] == first["hash"]
    assert second["source"] == "clone" and second["source_ref"] == "core@1"

    clone = (
        await client.post("/api/v1/suites", json={"suite_id": "copy", "from": {"suite_id": "core"}})
    ).json()
    assert clone["revision"] == 1 and clone["hash"] == second["hash"]

    exported = (await client.get("/api/v1/suites/core/revisions/1")).json()
    assert exported["hash"] == first["hash"]
    assert (await client.get("/api/v1/suites/core/revisions/latest")).json()["revision"] == 2
    imported = (
        await client.post("/api/v1/suites", json={"suite_id": "imported", "document": exported})
    ).json()
    assert imported["hash"] == first["hash"] and imported["source"] == "import"
    exported["tasks"][0]["tags"] = ["edited"]
    edited = await client.post("/api/v1/suites", json={"suite_id": "x", "document": exported})
    assert edited.status_code == 400

    listed = (await client.get("/api/v1/suites")).json()["items"]
    assert {item["suite_id"] for item in listed} == {"core", "copy", "imported"}
    history = (await client.get("/api/v1/suites/core")).json()
    assert [r["revision"] for r in history["revisions"]] == [1, 2]
    assert "tasks" not in history["revisions"][0] and history["revisions"][0]["task_count"] == 2
    assert (await client.get("/api/v1/suites/missing")).status_code == 404
    assert (await client.get("/api/v1/suites/core/revisions/0")).status_code == 400
    assert (await client.get("/api/v1/suites/core/revisions/abc")).status_code == 400
    assert (await client.get("/api/v1/suites/core/revisions/9")).status_code == 404


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"suite_id": "no spaces", "bench": "pilot"}, 400),
        ({"suite_id": "core"}, 400),
        ({"suite_id": "core", "bench": "pilot", "document": {}}, 400),
        ({"suite_id": "core", "bench": "missing"}, 404),
        ({"suite_id": "core", "from": "core"}, 400),
        ({"suite_id": "core", "bench": "pilot", "tags": ["x"]}, 400),
        ({"suite_id": "core", "bench": "pilot", "drop": "docs"}, 400),
        ({"suite_id": "core", "bench": "pilot", "drop": ["nope"]}, 400),
    ],
)
async def test_a_suite_request_that_cannot_be_saved_is_refused(client, body, status):
    assert (await client.post("/api/v1/suites", json=body)).status_code == status


async def test_without_updraft_a_snapshot_has_no_issue_titles(table):
    transport = httpx.ASGITransport(app=make_app(table, None))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        made = (await ac.post("/api/v1/suites", json={"suite_id": "core", "bench": "pilot"})).json()
    assert made["tasks"][1]["issue_title"] is None


def test_without_a_table_or_updraft_the_routes_say_so():
    from nimbus.config import Settings

    with pytest.raises(benches.BenchesUnavailableError):
        suites.get_suite_store(Settings(eval_table=None), Tenant())
    assert suites.get_optional_updraft(Settings(updraft_url=None), Tenant()) is None
    connected = suites.get_optional_updraft(
        Settings(updraft_url="https://u.example", updraft_api_key="upd_live_0123456789abcdef"),
        Tenant(),
    )
    assert connected is not None
    store = suites.get_suite_store(Settings(eval_table="t", aws_region="us-east-1"), Tenant())
    assert isinstance(store, SuiteStore)


async def test_a_launched_benchmark_is_a_bench_dispatched_and_resumed_as_any(client, updraft):
    await client.post("/api/v1/suites", json={"suite_id": "core", "bench": "pilot"})
    spec = {"benchmark_id": "run-a", "workflow": "build", "teams": ["a"]}
    launched = await client.post("/api/v1/suites/core/revisions/1/launch", json=spec)
    assert launched.status_code == 201
    assert launched.json()["progress"] == {"dispatched": 0, "refused": 0, "unsent": 2}

    # One cell refused: the next pass sends only it.
    updraft.answers.append(httpx.Response(409, json={"disposition": "base_unavailable"}))
    url = "/api/v1/benches/run-a/dispatch"
    first = (await client.post(url, json={"pass": "p1"})).json()
    assert (len(first["sent"]), len(first["refused"])) == (1, 1)
    resumed = (await client.post(url, json={"pass": "p2"})).json()
    assert (len(resumed["sent"]), resumed["remaining"]) == (1, 0)
    posts = [json.loads(r.content) for r in updraft.requests if r.method == "POST"]
    assert {p["tags"]["taskId"] for p in posts} == {"retry", "docs"}
    assert all(p["teams"] == ["a"] for p in posts)
    assert all(p["tags"]["benchmarkId"] == "run-a" for p in posts)

    # A launched benchmark may still be appended to: it is a bench.
    team = await client.post("/api/v1/benches/run-a/teams", json={"name": "b"})
    assert team.status_code == 200

    await client.post(
        "/api/v1/suites/core/revisions/latest/launch",
        json={**spec, "benchmark_id": "run-b", "teams": ["b"]},
    )
    runs = (await client.get("/api/v1/suites/core/revisions/1/runs")).json()
    assert {r["benchmark_id"] for r in runs["items"]} == {"run-a", "run-b"}
    assert (
        await client.post("/api/v1/suites/core/revisions/1/launch", json=spec)
    ).status_code == 409


async def test_a_launch_names_every_team_updraft_would_not_run(client, updraft):
    await client.post("/api/v1/suites", json={"suite_id": "core", "bench": "pilot"})
    updraft.catalog = titled(
        teams=[
            {"name": "some", "agents": [{"name": "a", "enabled": False}, {"name": "b"}]},
            {"name": "off", "agents": [{"name": "c", "enabled": False}]},
        ]
    )
    path = "/api/v1/suites/core/revisions/1/launch"
    spec = {"benchmark_id": "launched", "workflow": "build"}
    refused = await client.post(path, json={**spec, "teams": ["some", "off", "nope"]})
    assert refused.status_code == 400
    message = refused.json()["error"]["message"]
    assert "off: no enabled agent in Updraft (disabled: c)" in message
    assert "nope: not a pool in Updraft's catalog" in message and "some:" not in message
    # Nothing was created, so the id is still free.
    launched = await client.post(path, json={**spec, "teams": ["some"]})
    assert launched.status_code == 201 and launched.json()["teams"] == ["some"]
