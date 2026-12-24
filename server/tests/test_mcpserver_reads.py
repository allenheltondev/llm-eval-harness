"""Read-only MCP tools (#133): history, bench reports and suites.

Each tool is called through the real app's routes in-process (InProcessBackend), with
the deployed table and Updraft faked, and its answer is checked against the route's
own answer to the same request. Parts a route cannot reach (a failed report, a full
page) are exercised with the fake backend.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from mcp.server.fastmcp.exceptions import ToolError as SdkToolError

from nimbus.agentjobs.benches import BenchStore
from nimbus.agentjobs.schemas import JobFinished
from nimbus.agentjobs.store import AgentJobStore
from nimbus.agentjobs.suites import SuiteStore
from nimbus.config import Settings, get_settings
from nimbus.evals import cloud
from nimbus.evals.ddb_reader import EvalTable
from nimbus.mcpserver.backend import InProcessBackend
from nimbus.mcpserver.grant import Grant, KeyUser, expand_scopes, local_grant
from nimbus.mcpserver.server import ServerDeps, build_server
from nimbus.mcpserver.shared import ToolError
from nimbus.mcpserver.tools import agent_jobs as agent_job_tools
from nimbus.mcpserver.tools import bench_reports, history
from nimbus.mcpserver.tools import suites as suites_tools
from nimbus.mcpserver.tools._reads import segment
from nimbus.routers import agent_jobs, benches, suites
from nimbus.store import db, ddb_items
from nimbus.store.history import EvaluationRecord
from nimbus.store.repo import get_history_repo, reset_cache
from tests.fake_mcp_backend import FakeBackend
from tests.fake_table import FakeTable
from tests.test_agentjobs_benchmark import bench_detail
from tests.test_benches import BASE, KEY, FakeUpdraft, dispatch
from tests.test_suites import stored_bench, titled

#: A fixed window end, so a tool's answer and the route's have the same window.
UNTIL = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
USER = KeyUser(sub="sub-1", username="ada", email="ada@example.com")


def key_grant(*scopes: str) -> Grant:
    return Grant(key_id="k1", label="laptop", scopes=tuple(expand_scopes(list(scopes))), user=USER)


# --------------------------------------------------------------------------- #
# The stack: the real app, a fake table and a fake Updraft
# --------------------------------------------------------------------------- #


@pytest.fixture
def table() -> FakeTable:
    return FakeTable()


@pytest.fixture
def updraft() -> FakeUpdraft:
    fake = FakeUpdraft()
    fake.catalog = titled()
    return fake


@pytest.fixture
def settings(tmp_path) -> Settings:
    reset_cache()
    db.init_db(str(tmp_path / "history.db"))
    return Settings(
        db_path=str(tmp_path / "history.db"),
        history_backend="sqlite",
        eval_table="nimbus-table",
        aws_region="us-east-1",
        updraft_url=BASE,
        updraft_api_key=KEY,
    )


@pytest.fixture
def stack(app: FastAPI, settings, table, updraft) -> FastAPI:
    o = app.dependency_overrides
    o[get_settings] = lambda: settings
    o[agent_jobs.get_agent_job_store] = lambda: AgentJobStore(table)
    o[agent_jobs.get_optional_bench_store] = lambda: BenchStore(table)
    o[benches.get_bench_store] = lambda: BenchStore(table)
    o[benches.get_updraft] = updraft.client
    o[suites.get_suite_store] = lambda: SuiteStore(table)
    o[suites.get_optional_updraft] = updraft.client
    o[cloud.get_eval_table] = lambda: EvalTable(table)
    return app


@pytest.fixture
async def api(stack) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=stack)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


def timeless(answer: Any) -> Any:
    """An answer without the windows a route computes from the time it is asked."""
    return {k: v for k, v in answer.items() if k not in ("window", "benchmark_window")}


async def route(api: httpx.AsyncClient, path: str, params: Any = None) -> Any:
    response = await api.get(f"/api/v1{path}", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def server_on(app: FastAPI, settings: Settings, grant: Grant | None = None):
    grant = grant or local_grant()
    return build_server(grant, ServerDeps(settings, InProcessBackend(app, grant, "cid"), "cid"))


async def call(server, name: str, arguments: dict | None = None) -> Any:
    result = await server.call_tool(name, arguments or {})
    assert result.isError is False, result.content[0].text
    return result.structuredContent


async def refused(server, name: str, arguments: dict | None = None) -> str:
    result = await server.call_tool(name, arguments or {})
    assert result.isError is True
    return result.content[0].text


def finish(table: FakeTable, case: str, arm: str, *, run: str, ok: bool = True) -> None:
    """A job of ``run`` finished now."""
    now = datetime.now(UTC)
    event = JobFinished.model_validate(
        bench_detail(case, arm, run=run, ok=ok, finishedAt=now.isoformat())
    )
    AgentJobStore(table).put(event, received_at=now)


async def build_bench(api: httpx.AsyncClient, benchmark_id: str, tasks: list[str]) -> None:
    await api.post("/api/v1/benches", json={"benchmark_id": benchmark_id, "workflow": "build"})
    await api.post(f"/api/v1/benches/{benchmark_id}/teams", json={"name": "flash"})
    for task in tasks:
        await api.post(f"/api/v1/benches/{benchmark_id}/tasks", json={"id": task, "issue": 17})


# --------------------------------------------------------------------------- #
# Suites
# --------------------------------------------------------------------------- #


async def test_suite_tools_answer_as_the_suite_routes_do(stack, settings, table, api):
    BenchStore(table).create(stored_bench("pilot"))
    BenchStore(table).create(stored_bench("pilot-2"))
    made = await api.post("/api/v1/suites", json={"suite_id": "core", "bench": "pilot"})
    assert made.status_code == 201
    server = server_on(stack, settings)

    listed = await call(server, "list_bench_suites")
    assert listed == await route(api, "/suites")
    assert [item["suite_id"] for item in listed["items"]] == ["core"]
    assert await call(server, "get_bench_suite", {"suite_id": "core"}) == await route(
        api, "/suites/core"
    )
    for revision in (1, "latest"):
        whole = await call(server, "get_bench_suite", {"suite_id": "core", "revision": revision})
        assert whole == await route(api, "/suites/core/revisions/1")
        assert whole["tasks"]
    finish(table, "retry", "flash-low", run="pilot")
    finish(table, "retry", "flash-low", run="pilot-2")
    compared = await call(server, "compare_benchmarks", {"benchmark_ids": ["pilot", "pilot-2"]})
    assert timeless(compared) == timeless(
        await route(
            api,
            "/agent-jobs/benchmark-comparison",
            [("benchmark", "pilot"), ("benchmark", "pilot-2")],
        )
    )
    assert [b["benchmark_id"] for b in compared["benchmarks"]] == ["pilot", "pilot-2"]


async def test_a_suite_route_refusal_is_the_routes_message(stack, settings):
    server = server_on(stack, settings)
    missing = await refused(server, "get_bench_suite", {"suite_id": "missing"})
    assert missing == "No such suite version"
    message = await refused(server, "get_bench_suite", {"suite_id": "core", "revision": 0})
    assert "revision must be a number" in message
    with pytest.raises(SdkToolError, match="at least 2"):
        await server.call_tool("compare_benchmarks", {"benchmark_ids": ["only-one"]})


@pytest.mark.parametrize("bad", ["a/b", "..", ".", "has space", "q?x", ""])
async def test_an_id_is_one_path_segment(stack, settings, bad):
    server = server_on(stack, settings)
    with pytest.raises(SdkToolError, match="benchmark_id"):
        await server.call_tool("get_bench", {"benchmark_id": bad})


def test_a_segment_is_quoted():
    assert segment("a b:c") == "a%20b%3Ac"


# --------------------------------------------------------------------------- #
# Bench reports
# --------------------------------------------------------------------------- #


async def test_bench_tools_answer_as_the_bench_routes_do(stack, settings, table, api):
    await build_bench(api, "run-1", ["c1", "c2"])
    finish(table, "c1", "flash", run="run-1")
    server = server_on(stack, settings)

    assert timeless(await call(server, "list_benchmarks")) == timeless(
        await route(api, "/agent-jobs/benchmarks")
    )
    now = datetime.now(UTC)
    window = {"since": (now - timedelta(days=2)).isoformat(), "until": now.isoformat()}
    assert await call(server, "list_benchmarks", window) == await route(
        api, "/agent-jobs/benchmarks", window
    )

    report = await call(server, "get_bench_report", {"benchmark_id": "run-1"})
    expected = await route(api, "/agent-jobs/benchmarks/run-1")
    assert timeless(report) == {
        "type": "benchmark_report",
        **timeless(expected),
        "observation_only": False,
    }
    assert report["stored"] is True and report["pending"] == 1

    production = await call(
        server, "get_bench_production", {"benchmark_id": "run-1", "kind": "review"}
    )
    assert timeless(production) == timeless(
        await route(api, "/agent-jobs/benchmarks/run-1/production", {"kind": "review"})
    )

    bench = await call(server, "get_bench", {"benchmark_id": "run-1"})
    assert bench == await route(api, "/benches/run-1")
    listed = await call(server, "list_benches")
    stored = (await route(api, "/benches"))["items"][0]
    assert listed == {
        "count": 1,
        "items": [
            {
                "benchmark_id": "run-1",
                "repository": stored["repository"],
                "workflow": "build",
                "trials": 1,
                "teams": ["flash"],
                "created_at": stored["created_at"],
                "updated_at": stored["updated_at"],
                "task_count": 2,
            }
        ],
    }
    catalog = await call(server, "get_benchmark_catalog")
    assert catalog == await route(api, "/benchmark-catalog")


async def test_a_benchmark_not_built_in_the_app_is_reported_as_an_observation(
    stack, settings, table, api
):
    finish(table, "c1", "a", run="cli-run")
    finish(table, "c1", "b", run="cli-run", ok=False)
    server = server_on(stack, settings)

    report = await call(server, "get_bench_report", {"benchmark_id": "cli-run"})
    expected = await route(api, "/agent-jobs/benchmarks/cli-run")
    assert expected["complete"] is True
    assert report["observation_only"] is True and report["complete"] is False
    assert report["warnings"] == [*expected["warnings"], bench_reports.OBSERVATION_ONLY_WARNING]

    grid = {"benchmark_id": "cli-run", "arms": ["a", "b"], "tasks": ["c1", "c2"], "trials": 2}
    named = await call(server, "get_bench_report", {**grid, "until": UNTIL})
    query = [("trials", "2"), ("arm", "a"), ("arm", "b"), ("task", "c1"), ("task", "c2")]
    assert named == {
        "type": "benchmark_report",
        **await route(api, "/agent-jobs/benchmarks/cli-run", [*query, ("until", UNTIL)]),
        "observation_only": False,
    }
    assert named["pending"] > 0

    assert "not found" in await refused(server, "get_bench_report", {"benchmark_id": "nobody"})


def test_the_report_query_is_the_one_nimbus_bench_report_sends():
    now = datetime(2026, 12, 20, tzinfo=UTC)
    query = bench_reports.report_query(
        "bench-20261210T120000Z-abc",
        since=None,
        until=None,
        stack="prod",
        arms=None,
        tasks=["c1"],
        trials=1,
        now=now,
    )
    assert query == {
        "since": "2026-12-10T11:50:00+00:00",
        "until": None,
        "stack": "prod",
        "trials": 1,
        "arm": None,
        "task": ["c1"],
    }
    given = bench_reports.report_query(
        "x", since="2026-12-01", until="2026-12-02", stack=None, arms=["a"], tasks=None,
        trials=3, now=now,
    )  # fmt: skip
    assert (given["since"], given["trials"], given["arm"]) == ("2026-12-01", 3, ["a"])


def test_without_a_table_or_updraft_the_bench_and_suite_tools_are_not_offered(app, tmp_path):
    bare = Settings(db_path=str(tmp_path / "h.db"), history_backend="sqlite")
    names = {tool.name for tool in server_on(app, bare).list_tools()}
    assert not names & {
        "list_bench_fixtures",
        "list_benchmarks",
        "get_bench_report",
        "get_bench_production",
        "list_benches",
        "get_bench",
        "get_benchmark_catalog",
        "list_bench_suites",
        "get_bench_suite",
        "compare_benchmarks",
        "list_suite_runs",
        "save_bench_suite",
        "get_agent_job",
        "list_agent_jobs",
        "compare_agent_jobs",
    }
    assert {"whats_running", "list_runs", "show"} <= names


# --------------------------------------------------------------------------- #
# History: list_runs and show
# --------------------------------------------------------------------------- #


def make_run(settings: Settings, **fields: Any):
    return get_history_repo(settings).create_run(
        model_id=fields.pop("model_id", "fake-model"),
        system_prompt="sys",
        user_prompt="hi",
        config={"temperature": 0.1},
        **fields,
    )


def make_evaluation(settings: Settings, **fields: Any):
    return get_history_repo(settings).create_evaluation(
        kind=fields.pop("kind", "determinism"), run_ids=["r-1", "r-2"], config={}, **fields
    )


def put_cloud_evaluation(table: FakeTable, evaluation_id: str, status: str, ts: datetime) -> None:
    record = EvaluationRecord(
        id=evaluation_id,
        ts=ts,
        kind="grade",
        status=status,
        config={"source": "api"},
        run_ids=["r-9"],
        result=None,
        progress={"done": 1, "total": 4},
        error=None,
    )
    table.put_item(Item=ddb_items.evaluation_item(record))


async def test_list_runs_pages_as_the_route_does(stack, settings, api):
    for status in ("completed", "completed", "error"):
        make_run(settings, status=status)
    make_run(settings, model_id="other-model", status="completed")
    server = server_on(stack, settings)

    first = await call(server, "list_runs", {"limit": 2})
    assert first == await route(api, "/runs", {"limit": 2})
    assert len(first["items"]) == 2 and first["next_cursor"]
    rest = await call(server, "list_runs", {"limit": 2, "cursor": first["next_cursor"]})
    assert rest == await route(api, "/runs", {"limit": 2, "cursor": first["next_cursor"]})
    assert {item["id"] for item in first["items"] + rest["items"]} == {
        item["id"] for item in (await route(api, "/runs"))["items"]
    }

    filters = {"model_id": "fake-model", "status": "completed", "since": "2000-01-01T00:00:00"}
    assert await call(server, "list_runs", filters) == await route(api, "/runs", filters)
    assert len((await call(server, "list_runs", filters))["items"]) == 2
    assert await call(server, "list_runs", {"execution": "cloud"}) == await route(
        api, "/runs", {"execution": "cloud"}
    )
    assert await call(server, "list_runs", {"execution": "local"}) == await route(api, "/runs")


async def test_show_reads_a_run_or_an_evaluation_in_full(stack, settings, table, api):
    run = make_run(settings, status="completed", output="hello", metrics={"latency_ms": 3})
    evaluation = make_evaluation(settings, status="completed", result={"score": 1})
    put_cloud_evaluation(table, "cloud-eval-1", "running", datetime.now(UTC))
    server = server_on(stack, settings)

    shown = await call(server, "show", {"id": run.id})
    assert shown == await route(api, f"/runs/{run.id}")
    assert shown["output"] == "hello" and shown["user_prompt"] == "hi"
    assert await call(server, "show", {"id": evaluation.id}) == await route(
        api, f"/evaluations/{evaluation.id}"
    )
    assert await call(server, "show", {"id": "cloud-eval-1"}) == await route(
        api, "/evaluations/cloud-eval-1"
    )

    message = await refused(server, "show", {"id": "nothing-here"})
    assert message.startswith("No run or evaluation with id 'nothing-here' could be read.")
    assert "As a run: Run 'nothing-here' not found" in message
    assert "As an evaluation: " in message


# --------------------------------------------------------------------------- #
# whats_running
# --------------------------------------------------------------------------- #


async def test_whats_running_shows_unfinished_benches_and_evaluations(stack, settings, table, api):
    # Not sent at all: two cells unsent.
    await build_bench(api, "unsent", ["c1", "c2"])
    # Sent, no job finished yet: one cell awaiting its job.
    await build_bench(api, "sent", ["c1"])
    assert (await dispatch(api, "sent", "p-1")).status_code == 200
    # Done: every cell finished.
    await build_bench(api, "done", ["c1"])
    finish(table, "c1", "flash", run="done")
    # Empty: nothing to run.
    await api.post("/api/v1/benches", json={"benchmark_id": "empty", "workflow": "build"})

    old = datetime.now(UTC) - timedelta(days=3)
    local = make_evaluation(settings, status="running", ts=old)
    queued = make_evaluation(settings, status="pending", kind="grade")
    make_evaluation(settings, status="completed")
    put_cloud_evaluation(table, "cloud-eval-1", "running", old - timedelta(days=1))
    put_cloud_evaluation(table, "cloud-eval-2", "completed", old)

    body = await call(server_on(stack, settings), "whats_running")

    runs = {r["benchmark_id"]: r for r in body["benchmarks"]["in_progress"]}
    assert set(runs) == {"unsent", "sent"}
    assert runs["unsent"] | {"started_at": None} == {
        "benchmark_id": "unsent",
        "stored": True,
        "arms": 1,
        "tasks": 2,
        "trials": 1,
        "pending": 2,
        "unsent": 2,
        "refused": 0,
        "awaiting": 0,
        "started_at": None,
        "last_finished_at": None,
    }
    assert (runs["sent"]["unsent"], runs["sent"]["awaiting"]) == (0, 1)
    assert body["benchmarks"]["checked"] == 3

    in_flight = body["evaluations"]["in_flight"]
    assert [e["id"] for e in in_flight] == ["cloud-eval-1", local.id, queued.id]
    assert in_flight[0] == {
        "id": "cloud-eval-1",
        "kind": "grade",
        "status": "running",
        "execution": "cloud",
        "source": "api",
        "started_at": in_flight[0]["started_at"],
        "progress": {"done": 1, "total": 4},
        "run_count": 1,
    }
    # Oldest first, benchmarks among them: the benches were built before `queued`.
    assert [w["id"] for w in body["waiting_longest"]] == ["cloud-eval-1", local.id, "unsent"]
    assert body["waiting_longest"][0]["kind"] == "evaluation"
    assert body["skipped"] == []
    assert body["notes"] == [history.NOT_BUILT_IN_APP_NOTE]


async def test_whats_running_names_the_parts_a_key_cannot_read(stack, settings):
    body = await call(server_on(stack, settings, key_grant("history:read")), "whats_running")
    assert "benchmarks" not in body and "evaluations" not in body
    assert body["waiting_longest"] == []
    assert body["skipped"] == [
        {"part": "benchmarks", "reason": "This key cannot read bench (bench:read)."},
        {"part": "evaluations", "reason": "This key cannot read evals (evals:read)."},
    ]


async def test_whats_running_without_a_table_reads_the_local_lane_alone(app, tmp_path):
    bare = Settings(db_path=str(tmp_path / "h.db"), history_backend="sqlite")
    app.dependency_overrides[get_settings] = lambda: bare
    reset_cache()
    db.init_db(bare.db_path)
    running = make_evaluation(bare, status="running")
    body = await call(server_on(app, bare), "whats_running")
    assert [e["id"] for e in body["evaluations"]["in_flight"]] == [running.id]
    assert [w["id"] for w in body["waiting_longest"]] == [running.id]
    assert body["skipped"] == [
        {
            "part": "benchmarks",
            "reason": "This stack has no deployed table, where benchmarks are stored.",
        },
        {
            "part": "cloud evaluations",
            "reason": "This stack has no deployed table, so no cloud evaluation lane.",
        },
    ]


def faked(backend: FakeBackend, settings: Settings, grant: Grant | None = None):
    return build_server(grant or local_grant(), ServerDeps(settings, backend, "cid"))


def empty_page(call) -> dict:
    return {"items": [], "next_cursor": None}


async def test_whats_running_says_what_it_could_not_read_or_did_not_check(monkeypatch, settings):
    monkeypatch.setattr(history, "MAX_BENCHMARKS_CHECKED", 2)
    now = datetime.now(UTC)
    # Naive timestamps (no offset), a day ago: read as UTC, and newer than "old".
    naive_start = (now - timedelta(days=1)).replace(tzinfo=None, microsecond=0)
    naive_first = naive_start.isoformat()
    naive_last = (naive_start + timedelta(hours=1)).isoformat()
    listed = {
        "items": [
            {
                "benchmark_id": "old",
                "task_count": 1,
                "created_at": (now - timedelta(days=9)).isoformat(),
            },
            {"benchmark_id": "broken", "task_count": 1, "last_finished_at": now.isoformat()},
            {"benchmark_id": "fresh", "task_count": 1, "created_at": "not a time"},
            {
                "benchmark_id": "naive",
                "task_count": 1,
                "first_finished_at": naive_first,
                "last_finished_at": naive_last,
            },
        ],
        "truncated": True,
        "window": {"since": "a", "until": "b"},
    }
    report = {"pending": 1, "complete": False, "arms": ["a"], "tasks": [{}], "trials": 1}
    backend = (
        FakeBackend()
        .on("GET", "/api/v1/agent-jobs/benchmarks", listed)
        .on("GET", "/api/v1/agent-jobs/benchmarks/broken", ToolError("table on fire"))
        .on("GET", "/api/v1/agent-jobs/benchmarks/naive", report)
        .on("GET", "/api/v1/evaluations", lambda c: {"items": [], "next_cursor": "more"})
    )
    body = await call(faked(backend, settings), "whats_running")

    checked = [c.path.rsplit("/", 1)[-1] for c in backend.calls if c.path.count("/") == 5]
    assert checked == ["broken", "naive"]
    assert body["benchmarks"] == {
        "in_progress": [history.benchmark_row(listed["items"][3], report)],
        "checked": 2,
        "window": {"since": "a", "until": "b"},
    }
    assert body["benchmarks"]["in_progress"][0]["awaiting"] == 1
    assert body["waiting_longest"] == [
        {"kind": "benchmark", "id": "naive", "started_at": naive_first}
    ]
    notes = body["notes"]
    assert "Benchmark broken: its report could not be read: table on fire" in notes
    assert any(n.startswith("Checked the 2 most recently active of 4") for n in notes)
    assert "The benchmark listing was truncated; some benchmarks may be missing." in notes
    pages = [n for n in notes if n.startswith("More ")]
    assert len(pages) == 4 and "More cloud evaluations" in pages[-1]
    queries = [c.query for c in backend.calls if c.path == "/api/v1/evaluations"]
    assert queries[0] == {"status": "pending", "execution": None, "limit": 100}
    assert queries[-1] == {"status": "running", "execution": "cloud", "limit": 100}


def test_a_time_that_is_not_one_sorts_as_never():
    assert history._when(None) is None
    assert history._when("yesterday") is None
    assert history._when("2026-12-19T00:00:00").tzinfo is UTC
    assert history._latest(None, "x") == history._NEVER
    assert (
        history.waiting_longest(
            [{"benchmark_id": "r", "started_at": None}], [{"id": "e", "started_at": "bad"}]
        )
        == []
    )


async def test_whats_running_still_answers_when_a_part_cannot_be_read(settings):
    """The tool an assistant starts with: a listing that fails is skipped with its
    reason, and the rest is still answered."""

    def cloud_fails(call) -> dict:
        if call.query and call.query.get("execution") == "cloud":
            raise ToolError("GET /api/v1/evaluations failed (500). Try again later.")
        return {"items": [], "next_cursor": None}

    backend = (
        FakeBackend()
        .on("GET", "/api/v1/agent-jobs/benchmarks", ToolError("table on fire"))
        .on("GET", "/api/v1/evaluations", cloud_fails)
    )
    body = await call(faked(backend, settings), "whats_running")

    assert "benchmarks" not in body
    assert body["evaluations"] == {"in_flight": []}
    assert {"part": "benchmarks", "reason": "Not read: table on fire"} in body["skipped"]
    cloud = [s["part"] for s in body["skipped"] if s["part"].startswith("cloud")]
    assert cloud == ["cloud evaluations (pending)", "cloud evaluations (running)"]


# --------------------------------------------------------------------------- #
# Agent jobs
# --------------------------------------------------------------------------- #


async def test_agent_job_tools_answer_as_the_agent_job_routes_do(stack, settings, table, api):
    finish(table, "c1", "flash", run="run-1")
    finish(table, "c2", "flash", run="run-1", ok=False)
    server = server_on(stack, settings)

    listed = await call(server, "list_agent_jobs")
    assert listed == await route(api, "/agent-jobs")
    assert len(listed["items"]) == 2
    first = await call(server, "list_agent_jobs", {"limit": 1})
    assert first == await route(api, "/agent-jobs", {"limit": 1})
    rest = await call(server, "list_agent_jobs", {"limit": 1, "cursor": first["next_cursor"]})
    assert rest == await route(api, "/agent-jobs", {"limit": 1, "cursor": first["next_cursor"]})
    assert rest["items"] != first["items"]

    # A listed job's id is Updraft's stack and jobId: the tool takes them apart.
    job = listed["items"][0]
    stack_name, job_id = job["id"].split("#", 1)
    shown = await call(server, "get_agent_job", {"stack": stack_name, "job_id": job_id})
    assert shown == await route(api, f"/agent-jobs/{segment(job['id'])}")
    assert shown["id"] == job["id"]
    missing = await refused(server, "get_agent_job", {"stack": stack_name, "job_id": "nope"})
    assert missing == "Agent job not found"

    window = {"since": (datetime.now(UTC) - timedelta(days=1)).isoformat(), "until": UNTIL}
    compared = await call(server, "compare_agent_jobs", window)
    assert compared == await route(api, "/agent-jobs/compare", window)
    asked = {**window, "group_by": "agent", "kind": "all", "include_benchmarks": True}
    compared = await call(server, "compare_agent_jobs", asked)
    assert compared == await route(
        api, "/agent-jobs/compare", {**asked, "include_benchmarks": "true"}
    )


def test_a_job_is_one_path_segment():
    assert agent_job_tools.job_path("prod", "j 1") == "/api/v1/agent-jobs/prod%23j%201"


@pytest.mark.parametrize("bad", ["a#b", "a/b", ".."])
async def test_a_stack_or_job_id_is_one_segment_part(stack, settings, bad):
    server = server_on(stack, settings)
    with pytest.raises(SdkToolError, match="job_id"):
        await server.call_tool("get_agent_job", {"stack": "prod", "job_id": bad})


# --------------------------------------------------------------------------- #
# Saving suites and their benchmarks
# --------------------------------------------------------------------------- #


async def test_save_bench_suite_saves_as_the_suite_route_does(stack, settings, table, api):
    BenchStore(table).create(stored_bench("pilot"))
    server = server_on(stack, settings)

    first = await call(server, "save_bench_suite", {"suite_id": "core", "bench": "pilot"})
    assert first["created"] is True and first["revision"] == 1
    assert first["source"] == "bench"
    again = await call(server, "save_bench_suite", {"suite_id": "core", "bench": "pilot"})
    assert again["created"] is False and again["revision"] == 1

    task = first["tasks"][0]["id"]
    revised = await call(
        server,
        "save_bench_suite",
        {
            "suite_id": "core",
            "from_suite_id": "core",
            "difficulty": {task: "hard"},
            "tags": {task: ["flaky"]},
            "description": "harder",
        },
    )
    assert revised["created"] is True and revised["revision"] == 2
    assert revised == {**await route(api, "/suites/core/revisions/2"), "created": True}
    changed = next(t for t in revised["tasks"] if t["id"] == task)
    assert changed["difficulty"] == "hard" and changed["tags"] == ["flaky"]

    clone = await call(
        server,
        "save_bench_suite",
        {"suite_id": "copy", "from_suite_id": "core", "from_revision": 1},
    )
    assert clone["hash"] == first["hash"] and clone["source"] == "clone"

    document = await route(api, "/suites/core/revisions/2")
    imported = await call(server, "save_bench_suite", {"suite_id": "imp", "document": document})
    assert imported["hash"] == revised["hash"]

    message = await refused(
        server, "save_bench_suite", {"suite_id": "core", "from_suite_id": "core", "drop": ["x"]}
    )
    assert "x" in message


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"bench": "pilot", "from_suite_id": "core"},
        {"bench": "pilot", "document": {"tasks": []}},
    ],
)
async def test_save_bench_suite_takes_exactly_one_source(stack, settings, arguments):
    server = server_on(stack, settings)
    message = await refused(server, "save_bench_suite", {"suite_id": "core", **arguments})
    assert "exactly one source" in message


async def test_a_revision_without_its_suite_is_refused(stack, settings):
    server = server_on(stack, settings)
    message = await refused(
        server, "save_bench_suite", {"suite_id": "core", "bench": "pilot", "from_revision": 2}
    )
    assert message == "from_revision needs from_suite_id."


def test_the_save_body_keeps_a_named_revision_and_leaves_out_empty_changes():
    body = suites_tools.save_body(
        "core",
        bench=None,
        from_suite_id="core",
        from_revision=0,
        document=None,
        description=None,
        difficulty={},
        tags=None,
        drop=[],
    )
    assert body == {"suite_id": "core", "from": {"suite_id": "core", "revision": 0}}


async def test_list_suite_runs_answers_as_the_route_does(stack, settings, table, api):
    BenchStore(table).create(stored_bench("pilot"))
    server = server_on(stack, settings)
    await call(server, "save_bench_suite", {"suite_id": "core", "bench": "pilot"})
    spec = {"benchmark_id": "run-a", "workflow": "build", "teams": ["a"]}
    launched = await api.post("/api/v1/suites/core/revisions/1/launch", json=spec)
    assert launched.status_code == 201

    for revision in (1, "latest"):
        runs = await call(server, "list_suite_runs", {"suite_id": "core", "revision": revision})
        assert runs == await route(api, "/suites/core/revisions/1/runs")
    assert "run-a" in {run["benchmark_id"] for run in runs["items"]}
    missing = await refused(server, "list_suite_runs", {"suite_id": "none", "revision": 1})
    assert missing == "No such suite version"


def test_suite_saving_is_the_suites_write_and_job_reads_are_bench_reads(stack, settings):
    reads = {t.name for t in server_on(stack, settings, key_grant("all:read")).list_tools()}
    assert {"get_agent_job", "list_agent_jobs", "compare_agent_jobs", "list_suite_runs"} <= reads
    assert "save_bench_suite" not in reads
    writes = {t.name for t in server_on(stack, settings, key_grant("suites:write")).list_tools()}
    assert "save_bench_suite" in writes and "get_agent_job" not in writes


async def test_record_bench_merge(stack, settings, api):
    ids = ["mistral5-a-v5", "mistral5-a-v6"]
    tasks = ["audio-enhancer-26", "audio-enhancer-29", "failed"]
    for name in ids:
        await build_bench(api, name, tasks)
    server = server_on(stack, settings)
    data = {
        "benchmark_ids": ids,
        "task_id": tasks[0],
        "pr_number": 154,
        "merge_sha": "38d63200d95fb9252089c2d558eb72c5c23eba4f",
        "pr_url": "https://github.com/allenheltondev/audio-enhancer/pull/154",
        "arm": "Claude Haiku",
        "rationale": "best",
        "closed_pr_numbers": [99],
    }
    for reason in ("initial", "best"):
        await call(server, "record_bench_merge", {**data, "rationale": reason})
    await call(
        server,
        "record_bench_merge",
        {
            "benchmark_id": ids[0],
            "task_id": tasks[1],
            "pr_number": 54,
            "merge_sha": "45b127737673b42e5b59a26c5a3229a7c240bfe1",
            "pr_url": "https://github.com/allenheltondev/audio-enhancer/pull/54",
            "rationale": "merged",
        },
    )
    await call(
        server,
        "record_bench_merge",
        {
            "benchmark_ids": ids,
            "task_id": "failed",
            "outcome": "all_failed",
            "rationale": "none passed",
        },
    )
    report = await call(server, "get_bench_report", {"benchmark_id": ids[0]})
    merged = report["merges"]
    assert merged["wins_by_arm"] == {"Claude Haiku": 1}
    assert [row["pr_number"] for row in merged["issues"]] == [154, 54, None]
    assert merged["issues"][0]["rationale"] == "best"
    assert (await call(server, "compare_benchmarks", {"benchmark_ids": ids}))["merges"] == merged

    await call(
        server,
        "record_bench_merge",
        {
            "benchmark_ids": ids,
            "task_id": tasks[0],
            "outcome": "all_failed",
            "rationale": "correction",
        },
    )
    corrected = await call(server, "compare_benchmarks", {"benchmark_ids": ids})
    assert corrected["merges"]["wins_by_arm"] == {}
    assert corrected["merges"]["issues"][0]["pr_number"] is None
    assert await refused(server, "record_bench_merge", {**data, "outcome": "all_failed"})
    assert await refused(server, "record_bench_merge", {**data, "benchmark_ids": []})


def test_merge_tenant_scope_and_benchmark_links(table):
    from nimbus.agentjobs import merges

    decision = merges.MergeDecision(
        benchmark_id="v5", task_id="case", team="one", pr_number=42, rationale="passed"
    )
    merges.record(table, "alice", decision)
    assert not merges.decisions(table, "bob", "v5")
    assert not merges.decisions(table, "alice", "v6")
    assert merges.summary(merges.decisions(table, "alice", "v5"))["wins_by_arm"] == {"one": 1}
