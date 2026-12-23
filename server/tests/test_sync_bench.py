"""``sync_bench``: a bench's finished jobs fetched from Updraft, no event involved. Over the
real routes, tools and client; only Updraft's answers are not real."""

# ruff: noqa: F811 - the fixtures are imported, then named as parameters
from __future__ import annotations

from typing import Any

import httpx
import pytest

from nimbus.agentjobs.benches import BenchStore, UpdraftClient
from nimbus.agentjobs.store import AgentJobStore
from nimbus.agentjobs.sync import sync_jobs
from nimbus.agentjobs.updraft import UpdraftInstallationError
from nimbus.config import Settings, get_settings
from nimbus.mcpserver import server as server_module
from nimbus.mcpserver.backend import InProcessBackend
from nimbus.mcpserver.grant import local_grant
from nimbus.mcpserver.server import ServerDeps, build_server
from nimbus.mcpserver.tools import bench_dispatch, bench_reports
from nimbus.routers import agent_jobs, benches
from nimbus.routers import fixtures as fixtures_router
from tests.fake_table import FakeTable
from tests.test_benches import BASE, KEY, FakeUpdraft
from tests.test_cli_bench_grading import repos  # noqa: F401
from tests.test_ingestion import cells, event
from tests.test_ingestion import sent as sent
from tests.test_mcpserver_bench_dispatch import call, refused
from tests.test_stored_fixtures import (  # noqa: F401
    bucket,
    docker,
    machines,
    s3,
    settings,
)
from tests.test_suites import make_app as make_bench_app

GONE = httpx.Response(404, json={"status": 404, "disposition": "job_not_found"})


class Jobs:
    """Updraft's ``GET /api/team-runs/jobs/{jobId}``: each job's answer, running by default."""

    def __init__(self) -> None:
        self.answers: dict[str, httpx.Response | Exception] = {}
        self.asked: list[str] = []
        self.catalog = FakeUpdraft()
        self.now = 0.0
        self.takes = 0.0

    def finish(self, team: str, *, head: str | None = None, **more: Any) -> None:
        self.say(f"j-{team}", state="finished", job=event(team, head=head, **more)["detail"])

    def say(self, job_id: str, **body: Any) -> None:
        self.answers[job_id] = httpx.Response(200, json={"status": 200, "jobId": job_id, **body})

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET", "a sync starts nothing"
        assert request.headers["x-api-key"] == KEY
        if request.url.path.endswith("/api/team-runs/catalog"):
            return self.catalog.handler(request)
        path, _, job_id = request.url.path.rpartition("/")
        assert path.endswith("/api/team-runs/jobs")
        self.asked.append(job_id)
        self.now += self.takes
        running = httpx.Response(200, json={"jobId": job_id, "state": "running"})
        answer = self.answers.get(job_id, running)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def client(self) -> UpdraftClient:
        http = httpx.Client(transport=httpx.MockTransport(self.handler))
        return UpdraftClient(BASE, api_key=KEY, http=http, clock=lambda: self.now)


@pytest.fixture
def table() -> FakeTable:
    return FakeTable()


@pytest.fixture
def updraft() -> Jobs:
    return Jobs()


@pytest.fixture
def app(table, updraft, machines):
    app = make_bench_app(table, FakeUpdraft())
    for router in (fixtures_router.router, agent_jobs.router):
        app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[agent_jobs.get_optional_bench_store] = lambda: BenchStore(table)
    app.dependency_overrides[benches.get_validation_starter] = lambda: machines
    app.dependency_overrides[benches.get_updraft] = updraft.client
    app.dependency_overrides[benches.get_grading_updraft] = updraft.client
    app.dependency_overrides[get_settings] = settings
    return app


@pytest.fixture
def server(app, monkeypatch):
    tools = [("bench", bench_dispatch), ("bench", bench_reports)]
    monkeypatch.setattr(server_module, "TOOL_MODULES", tools)
    monkeypatch.setattr(server_module, "requirement_met", lambda requires, ctx: True)
    backend = InProcessBackend(app, local_grant(), "cid")
    return build_server(local_grant(), ServerDeps(Settings(), backend, "cid"))


async def sync(server, **given: Any) -> dict[str, Any]:
    return await call(server, "sync_bench", {"benchmark_id": "b1", **given})


async def report(server) -> dict[str, Any]:
    return await call(server, "get_bench_report", {"benchmark_id": "b1"})


def counts(answer: dict[str, Any]) -> dict[str, int]:
    names = ("asked", "stored", "running", "not_found", "failed", "not_asked")
    return {name: answer[name] for name in names if answer[name]}


async def test_finished_jobs_fill_their_cells_without_any_event(server, sent, updraft):
    head = "a" * 40
    updraft.finish("codex", head=head, telemetry={"costUsd": 0.5, "durationMs": 90_000})
    updraft.finish("flash")  # finished, and left no pull request
    answer = await sync(server)
    assert counts(answer) == {"asked": 3, "stored": 2, "running": 1}
    assert answer["error"] is None
    (kiro,) = answer["ingestion"]["waiting"]
    assert (kiro["job_id"], kiro["reason"]) == ("j-kiro", "running")
    assert kiro["last_sync"]["state"] == "running" and kiro["last_sync"]["at"]

    found = await report(server)
    codex = cells(found)["codex"]
    assert (codex["job_id"], codex["outcome"], codex["head_sha"]) == ("j-codex", "success", head)
    assert (codex["pull_request"], codex["cost_usd"], codex["duration_ms"]) == (34, 0.5, 90_000)
    assert cells(found)["flash"]["job_id"] == "j-flash"
    # What Updraft says is running is no reason to warn.
    assert found["ingestion"]["message"] not in found["warnings"]

    # Only what is still missing is asked for again.
    updraft.asked.clear()
    updraft.finish("kiro")
    assert (await sync(server))["next"] == "Every dispatched job is on record: call grade_bench."
    assert updraft.asked == ["j-kiro"]


async def test_grade_bench_fetches_the_finished_jobs_and_grades_them(server, sent, repos, updraft):
    updraft.finish("codex", head=repos.head("first\nsecond\n", 34))
    updraft.finish("kiro", head=repos.head("first\n", 34))
    updraft.finish("flash")
    before = len(sent.started)
    asked = await call(server, "grade_bench", {"benchmark_id": "b1"})
    assert asked["sync"]["stored"] == 3
    for index in range(before, len(sent.started)):
        sent.run(index)
    done = await call(server, "grade_bench", {"benchmark_id": "b1"})
    assert done["all_graded"] is True
    assert done["sync"]["asked"] == 0
    grades = {team: cell["hidden_tests"] for team, cell in cells(await report(server)).items()}
    assert (grades["codex"]["passed"], grades["codex"]["total"]) == (2, 2)
    assert (grades["kiro"]["passed"], grades["kiro"]["total"]) == (1, 2)
    assert (grades["flash"]["status"], grades["flash"]["reason"]) == ("not-run", "no_submission")


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (httpx.ConnectError("refused"), "could not be reached"),
        (httpx.Response(401, json={"disposition": "unauthorized"}), "rejected the API key"),
        (
            httpx.Response(403, json={"disposition": "scope_missing", "scope": "team-runs:read"}),
            "team-runs:read",
        ),
        # An Updraft from before the route: API Gateway's answers, and the console's page.
        (httpx.Response(403, json={"message": "Missing Authentication Token"}), "single jobs yet"),
        (httpx.Response(404, json={"disposition": "not_found"}), "single jobs yet"),
        (httpx.Response(200, text="<!doctype html>"), "single jobs yet"),
    ],
)
async def test_what_stops_every_job_ends_the_sync_and_is_said(server, sent, updraft, answer, error):
    updraft.answers["j-flash"] = answer
    found = await sync(server)
    assert error in found["error"] and error in found["next"]
    assert counts(found) == {"asked": 1, "failed": 1, "not_asked": 2}
    # It never stops the grading, and the report says it too.
    updraft.answers = {f"j-{team}": answer for team in ("flash", "codex", "kiro")}
    graded = await call(server, "grade_bench", {"benchmark_id": "b1"})
    assert error in graded["sync"]["error"]
    seen = await report(server)
    assert error in seen["ingestion"]["message"]
    assert seen["ingestion"]["message"] in seen["warnings"]


async def test_one_jobs_problem_is_its_own(server, sent, updraft, table):
    updraft.answers["j-flash"] = httpx.Response(500, json={})
    updraft.answers["j-codex"] = GONE
    updraft.finish("kiro")
    answer = await sync(server)
    assert counts(answer) == {"asked": 3, "stored": 1, "not_found": 1, "failed": 1}
    assert answer["error"] is None
    why = {each["job_id"]: each["last_sync"] for each in answer["ingestion"]["waiting"]}
    assert "answered 500" in why["j-flash"]["error"]
    assert why["j-codex"]["state"] == "not_found" and "30 days" in why["j-codex"]["error"]


@pytest.mark.parametrize(
    "changes",
    [
        {"jobId": "j-other"},
        {"tags": {"benchmarkId": "b2", "taskId": "t1", "team": "codex", "trial": 1}},
        {"tags": {"benchmarkId": "b1", "taskId": "t1", "team": "kiro", "trial": 1}},
        {"tags": None},
        {"stack": "nimbus-smoke-1"},
        {"schemaVersion": 2},
    ],
)
async def test_a_job_that_is_not_the_cells_is_not_stored(server, sent, updraft, table, changes):
    job = event("codex", head=None)["detail"] | changes
    updraft.say("j-codex", state="finished", job=job)
    answer = await sync(server)
    assert counts(answer) == {"asked": 3, "running": 2, "failed": 1}
    assert AgentJobStore(table).page(limit=10)[0] == []


async def test_a_job_of_anothers_installation_is_not_stored(server, sent, app, updraft, table):
    updraft.finish("codex", tenantId="7")
    app.dependency_overrides[agent_jobs.get_agent_job_store] = lambda: AgentJobStore(
        table, sees=lambda job: job.get("tenant_id") == "42"
    )
    answer = await sync(server)
    (codex,) = [e for e in answer["ingestion"]["waiting"] if e["job_id"] == "j-codex"]
    assert "not yours" in codex["last_sync"]["error"]
    assert AgentJobStore(table).page(limit=10)[0] == []


async def test_a_sync_out_of_time_leaves_the_rest_for_the_next(sent, updraft, table):
    updraft.takes = 1.0
    store, bench = BenchStore(table), BenchStore(table).require("b1")

    def once() -> dict[str, Any]:
        jobs = AgentJobStore(table)
        return sync_jobs(bench, store, [], jobs, updraft.client(), budget=2.0)

    assert counts(once()) == {"asked": 2, "running": 2, "not_asked": 1}
    once()
    # The one never asked about goes first.
    assert updraft.asked == ["j-flash", "j-codex", "j-kiro", "j-flash"]


async def test_grading_goes_on_when_the_stack_cannot_ask(server, sent, app):
    app.dependency_overrides[benches.get_grading_updraft] = lambda: UpdraftInstallationError("no")
    answer = await call(server, "grade_bench", {"benchmark_id": "b1"})
    assert answer["sync"]["error"] == "no"


async def test_a_task_the_bench_does_not_have_is_refused(server, sent, updraft):
    assert "no such task" in await refused(
        server, "sync_bench", {"benchmark_id": "b1", "task_id": "t9"}
    )
    assert counts(await sync(server, task_id="t1"))["asked"] == 3
