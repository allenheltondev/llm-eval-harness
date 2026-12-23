"""``sync_bench``: a bench's finished jobs fetched from Updraft, no event involved. Over the
real routes, tools and client; only Updraft's answers are not real."""

# ruff: noqa: F811 - the fixtures are imported, then named as parameters
from __future__ import annotations

import time
from typing import Any

import httpx
import pytest

from nimbus.agentjobs.benches import BenchStore, UpdraftClient, cell_key
from nimbus.agentjobs.benchmark import MAX_CELLS
from nimbus.agentjobs.dispatches import Dispatches
from nimbus.agentjobs.ingestion import ingestion
from nimbus.agentjobs.schemas import JobFinished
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
        return sync_jobs(bench, store, [], jobs, updraft.client(), budget=2.0)[0]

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


class LaggingTable(FakeTable):
    """A table whose index, as DynamoDB's may, has yet to show what was put since ``behind``."""

    behind: int | None = None

    def query(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        if self.behind is None or kwargs.get("IndexName") is None:
            return super().query(*args, **kwargs)
        shown = FakeTable()
        shown.items = self.items[: self.behind]
        return shown.query(*args, **kwargs)


class TestBeforeTheIndexShowsWhatWasStored:
    @pytest.fixture
    def table(self) -> LaggingTable:
        return LaggingTable()

    async def test_a_sync_does_not_wait_for_a_job_it_just_stored(
        self, server, sent, updraft, table
    ):
        table.behind = len(table.items)
        updraft.finish("codex")
        answer = await sync(server)
        assert answer["stored"] == 1
        assert {e["job_id"] for e in answer["ingestion"]["waiting"]} == {"j-flash", "j-kiro"}
        # The report has only the index to read: it says the job is on its way, not lost.
        found = (await report(server))["ingestion"]
        why = {e["job_id"]: e["reason"] for e in found["waiting"]}
        assert why["j-codex"] == "just_stored"
        assert found["needs_attention"] is False

    async def test_grade_bench_grades_the_jobs_it_just_stored(
        self, server, sent, repos, updraft, table
    ):
        table.behind = len(table.items)
        updraft.finish("codex", head=repos.head("first\nsecond\n", 34))
        updraft.finish("flash")
        before = len(sent.started)
        answer = await call(server, "grade_bench", {"benchmark_id": "b1"})
        states = {job["job"].partition("#")[2]: job["state"] for job in answer["jobs"]}
        assert states == {"j-codex": "queued", "j-flash": "graded"}
        assert len(sent.started) == before + 1


def put(table: FakeTable, team: str, stack: str, **more: Any) -> None:
    job = JobFinished.model_validate(event(team, head=None, stack=stack, **more)["detail"])
    AgentJobStore(table).put(job)


async def test_another_stacks_job_of_the_same_id_is_not_this_dispatchs(
    server, sent, updraft, table
):
    put(table, "codex", "updraft-staging", outcome="failed", updraftOutcome="failed")
    # Updraft says ours is running, so what is here is not it.
    answer = await sync(server)
    assert counts(answer) == {"asked": 3, "running": 3}
    assert "j-codex" in {e["job_id"] for e in answer["ingestion"]["waiting"]}
    assert cells(await report(server))["codex"]["outcome"] == "pending"
    graded = await call(server, "grade_bench", {"benchmark_id": "b1"})
    assert graded["jobs"] == []

    updraft.finish("codex", stack="updraft-cloud")
    answer = await sync(server)
    assert answer["stored"] == 1
    assert "j-codex" not in {e["job_id"] for e in answer["ingestion"]["waiting"]}
    codex = cells(await report(server))["codex"]
    assert (codex["outcome"], len(codex["trials"])) == ("success", 1)
    graded = await call(server, "grade_bench", {"benchmark_id": "b1"})
    assert [job["job"] for job in graded["jobs"]] == ["updraft-cloud#j-codex"]


async def test_two_stacks_jobs_of_one_id_count_as_neither_until_updraft_says(
    server, sent, updraft, table
):
    for stack in ("updraft-staging", "updraft-cloud"):
        put(table, "codex", stack)
    assert cells(await report(server))["codex"]["outcome"] == "pending"
    updraft.finish("codex", stack="updraft-cloud")
    await sync(server)
    assert cells(await report(server))["codex"]["outcome"] == "success"


async def test_one_answer_tells_the_stack_of_the_benchs_other_jobs(server, sent, updraft, table):
    for team in ("flash", "codex", "kiro"):
        put(table, team, "updraft-cloud")
        updraft.finish(team, stack="updraft-cloud")
    assert counts(await sync(server)) == {"asked": 1, "stored": 1}
    assert counts(await sync(server)) == {}


async def test_an_updraft_the_job_was_not_dispatched_to_changes_nothing(
    server, sent, updraft, table
):
    # One job told the bench's source; the stack's Updraft then changed, and has another's.
    updraft.finish("flash", stack="updraft-cloud")
    await sync(server)
    updraft.finish("codex", stack="updraft-staging")
    answer = await sync(server)
    (codex,) = [e for e in answer["ingestion"]["waiting"] if e["job_id"] == "j-codex"]
    assert "not the one the bench was dispatched to" in codex["last_sync"]["error"]
    assert [job["id"] for job in AgentJobStore(table).page(limit=10)[0]] == [
        "updraft-cloud#j-flash"
    ]
    # The source stands, for the jobs still to come.
    updraft.finish("codex", stack="updraft-cloud")
    assert (await sync(server))["stored"] == 1


async def test_a_job_not_found_once_is_asked_about_again(server, sent, updraft, table):
    put(table, "codex", "updraft-staging")
    # The key was another installation's for a while.
    updraft.answers = {f"j-{team}": GONE for team in ("flash", "codex", "kiro")}
    assert counts(await sync(server)) == {"asked": 3, "not_found": 3}
    updraft.answers.clear()
    updraft.finish("codex", stack="updraft-cloud")
    assert (await sync(server))["stored"] == 1
    assert cells(await report(server))["codex"]["outcome"] == "success"


async def test_a_job_nobody_confirmed_is_shown_and_not_graded(server, sent, updraft, table):
    put(table, "codex", "updraft-staging")
    updraft.answers = {f"j-{t}": httpx.ConnectError("down") for t in ("flash", "codex", "kiro")}
    graded = await call(server, "grade_bench", {"benchmark_id": "b1"})
    assert graded["jobs"] == [] and graded["ingestion"]["unverified"] == 1
    assert "not yet confirmed" in graded["next"] and "down" in graded["next"]
    assert cells(await report(server))["codex"]["outcome"] == "success"


def test_a_benchs_source_is_recorded_once(table):
    store = BenchStore(table)
    assert store.source("b1") is None
    assert [store.claim_source("b1", s) for s in ("cloud", "staging")] == ["cloud", "cloud"]
    assert store.source("b1") == "cloud"


def test_a_large_pending_grid_is_explained_in_a_few_reads():
    class Counting(FakeTable):
        reads = 0

        def query(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            self.reads += 1
            return super().query(*args, **kwargs)

        def get_item(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            self.reads += 1
            return super().get_item(*args, **kwargs)

    tasks, teams = [f"t{n}" for n in range(MAX_CELLS // 8)], [f"a{n}" for n in range(8)]
    bench = {
        "benchmark_id": "b1",
        "tasks": [{"id": task} for task in tasks],
        "teams": teams,
        "trials": 1,
    }
    done = {
        cell_key(task, team, 1): {"status": 202, "job_id": f"j-{task}-{team}"}
        for task in tasks
        for team in teams
    }
    table = Counting()
    store = AgentJobStore(table)
    store.put_rejection(f"j-{tasks[-1]}-a7", "42", "bad", stack="updraft-cloud")
    syncs = {result["job_id"]: {"state": "running", "at": "x"} for result in done.values()}
    started = time.process_time()
    found = ingestion(Dispatches(bench, done, syncs), [], store)
    assert table.reads <= 3
    assert time.process_time() - started < 1.5, "the grid is passed over once per cell"
    assert found["dispatched"] == found["waiting_total"] == MAX_CELLS
    # Named first, though it is the grid's last, and the rest only counted.
    assert found["waiting"][0]["reason"] == "event_rejected"
    assert len(found["waiting"]) == 100


def test_a_sync_of_a_large_grid_stays_within_its_budget():
    tasks, teams = [f"t{n}" for n in range(MAX_CELLS // 8)], [f"a{n}" for n in range(8)]
    bench = {"benchmark_id": "b1", "tasks": [{"id": t} for t in tasks], "teams": teams, "trials": 1}

    class Benches:
        def records(self, _: str) -> dict[str, Any]:
            return {
                cell_key(t, a, 1): {"status": 202, "job_id": f"j-{t}-{a}"}
                for t in tasks
                for a in teams
            }

        def syncs(self, _: str) -> dict[str, Any]:
            return {}

        def source(self, _: str) -> None:
            return None

    started = time.process_time()
    store = AgentJobStore(FakeTable())
    answer, _ = sync_jobs(bench, Benches(), [], store, Jobs().client(), budget=0.0)  # type: ignore[arg-type]
    assert answer["not_asked"] == MAX_CELLS
    assert time.process_time() - started < 1.5


async def confirm(server, stack: str) -> dict[str, Any]:
    return await call(server, "confirm_bench_source", {"benchmark_id": "b1", "stack": stack})


async def test_retained_events_updraft_no_longer_has_are_graded_once_confirmed(
    server, sent, updraft, table
):
    teams = ("flash", "codex", "kiro")
    for team in teams:
        put(table, team, "updraft-cloud")
    updraft.answers = {f"j-{team}": GONE for team in teams}
    synced = await sync(server)
    # Nothing is waited for, and it is not complete either.
    assert synced["ingestion"]["waiting"] == [] and synced["ingestion"]["unverified"] == 3
    assert "Every dispatched job is on record" not in synced["next"]
    assert "confirm_bench_source" in synced["next"] and "updraft-cloud" in synced["next"]
    assert (await call(server, "grade_bench", {"benchmark_id": "b1"}))["jobs"] == []

    # Only a stack that sent such jobs is taken.
    wrong = {"benchmark_id": "b1", "stack": "updraft-staging"}
    await refused(server, "confirm_bench_source", wrong)
    assert BenchStore(table).source("b1") is None
    answer = await confirm(server, "updraft-cloud")
    assert (answer["source"], answer["gradable"]) == ("updraft-cloud", 3)
    graded = await call(server, "grade_bench", {"benchmark_id": "b1"})
    assert [job["state"] for job in graded["jobs"]] == ["graded"] * 3
    assert "unverified" not in graded["ingestion"]
    # And never replaced; the same answer again changes nothing.
    await confirm(server, "updraft-cloud")
    await refused(server, "confirm_bench_source", wrong)
    assert BenchStore(table).source("b1") == "updraft-cloud"


async def test_a_user_settles_which_of_two_stacks_a_retained_bench_ran_on(
    server, sent, updraft, table
):
    for stack in ("updraft-staging", "updraft-cloud"):
        put(table, "codex", stack)
    updraft.answers = {f"j-{team}": GONE for team in ("flash", "codex", "kiro")}
    synced = await sync(server)
    assert synced["ingestion"]["unverified_stacks"] == ["updraft-cloud", "updraft-staging"]
    await confirm(server, "updraft-cloud")
    graded = await call(server, "grade_bench", {"benchmark_id": "b1"})
    assert [job["job"] for job in graded["jobs"]] == ["updraft-cloud#j-codex"]


async def test_confirming_needs_jobs_on_record(server, sent):
    await refused(server, "confirm_bench_source", {"benchmark_id": "b1", "stack": "updraft-cloud"})
