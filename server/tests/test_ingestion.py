"""From a dispatched job to its grade: what a bench says while no ``Job Finished`` event has
come, and what an event (live, or replayed later) changes. Over the real routes, tools, ingest
handler, broker and grader."""

# ruff: noqa: F811 - the fixtures are imported, then named as parameters
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from nimbus.agentjobs import lambda_app
from nimbus.agentjobs.benches import BenchStore
from nimbus.agentjobs.dispatches import Dispatches
from nimbus.agentjobs.ingestion import ingestion
from nimbus.agentjobs.store import AgentJobStore
from nimbus.config import Settings, get_settings
from nimbus.mcpserver import server as server_module
from nimbus.mcpserver.backend import InProcessBackend
from nimbus.mcpserver.grant import local_grant
from nimbus.mcpserver.server import ServerDeps, build_server
from nimbus.mcpserver.tools import bench_dispatch, bench_reports
from nimbus.routers import agent_jobs, benches
from nimbus.routers import fixtures as fixtures_router
from nimbus.tenants import InstallationClaims
from tests.fake_table import FakeTable
from tests.test_agentjobs import envelope
from tests.test_agentjobs_benchmark import bench_detail
from tests.test_benches import FakeUpdraft, full
from tests.test_cli_bench_grading import Repos, repos  # noqa: F401
from tests.test_mcpserver_bench_dispatch import call
from tests.test_stored_fixtures import (  # noqa: F401
    bucket,
    docker,
    machines,
    make,
    s3,
    settings,
    validated,
)
from tests.test_suites import make_app as make_bench_app
from tests.test_tenants import ADA, BOB, build, caller, make_app, table  # noqa: F401

NOW = datetime(2026, 12, 23, 3, 0, tzinfo=UTC)


def event(team: str, *, head: str | None, bench: str = "b1", task: str = "t1", **more: Any):
    """The event of the job Updraft (the fake one) started for ``team``."""
    body = bench_detail(
        task,
        team,
        run=bench,
        jobId=f"j-{team}",
        tags={"benchmarkId": bench, "taskId": task, "team": team, "trial": 1},
        finishedAt=datetime.now(UTC).isoformat(),
        **more,
    )
    body.pop("pr")
    if head is not None:
        body["pr"] = {"url": "https://github.com/a/b/pull/34", "number": 34, "headSha": head}
    return envelope(body)


def cells(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return report["tasks"][0]["results"]


@pytest.fixture
def server(table, machines, monkeypatch):
    """The bench tools over the bench and report routes, on one table."""
    tools = [("bench", bench_dispatch), ("bench", bench_reports)]
    monkeypatch.setattr(server_module, "TOOL_MODULES", tools)
    monkeypatch.setattr(server_module, "requirement_met", lambda requires, ctx: True)
    app = make_bench_app(table, FakeUpdraft())
    for router in (fixtures_router.router, agent_jobs.router):
        app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[agent_jobs.get_optional_bench_store] = lambda: BenchStore(table)
    app.dependency_overrides[benches.get_validation_starter] = lambda: machines
    app.dependency_overrides[get_settings] = settings
    backend = InProcessBackend(app, local_grant(), "cid")
    return build_server(local_grant(), ServerDeps(Settings(), backend, "cid"))


@pytest.fixture
async def sent(server, repos, table, s3, machines):
    """A validated bench whose three arms' jobs were dispatched, and no event has come."""
    await make(server, repos, table, s3)
    assert (await validated(server, machines))["state"] == "validated"
    bench = BenchStore(table).require("b1")
    teams = ["flash", "codex", "kiro"]
    BenchStore(table).save({**bench, "teams": teams}, expected_version=bench["version"])
    for team in teams:
        BenchStore(table).put_cell(
            "b1", f"CELL#t1#{team}#1", {"status": 202, "job_id": f"j-{team}"}
        )
    return machines


async def test_a_job_whose_event_never_came_is_named_with_why_and_what_to_do(server, sent):
    report = await call(server, "get_bench_report", {"benchmark_id": "b1"})
    grading = await call(server, "grade_bench", {"benchmark_id": "b1"})
    for answer in (report, grading):
        found = answer["ingestion"]
        assert (found["dispatched"], found["received"]) == (3, 0)
        assert [(each["job_id"], each["reason"]) for each in found["waiting"]] == [
            ("j-flash", "no_event"),
            ("j-codex", "no_event"),
            ("j-kiro", "no_event"),
        ]
        assert all(each["dispatched_at"] for each in found["waiting"])
        assert found["last_job_received"] is None
        assert "events are off" in found["message"] and "sync_bench" in found["message"]
        assert found["if_finished_in_updraft"]["turn_events_on"][0]["body"] == {"enabled": True}
    assert report["ingestion"]["message"] in report["warnings"]
    assert grading["all_graded"] is False
    assert "if_finished_in_updraft" in grading["next"]


async def test_events_replayed_later_fill_the_cells_and_every_job_is_graded(
    server, sent, repos, table
):
    store = AgentJobStore(table)
    good, bad = repos.head("first\nsecond\n", 34), repos.head("first\n", 34)
    # Finished long before the events were on: Updraft's replay marks them, and sends no
    # pull request for the one that opened none.
    usage = {"telemetry": {"costUsd": 0.5, "durationMs": 90_000}, "replayed": True}
    for sending in (event("flash", head=None, **usage), event("codex", head=good, **usage)):
        lambda_app.handle(sending, store)
        lambda_app.handle(sending, store)

    report = await call(server, "get_bench_report", {"benchmark_id": "b1"})
    assert [each["job_id"] for each in report["ingestion"]["waiting"]] == ["j-kiro"]
    # Events do arrive, so this one is just as likely still running: no warning.
    assert report["ingestion"]["last_job_received"]["id"].endswith(("#j-flash", "#j-codex"))
    assert report["ingestion"]["message"] not in report["warnings"]
    found = cells(report)["codex"]
    assert (found["job_id"], found["outcome"], found["head_sha"]) == ("j-codex", "success", good)
    assert (found["pull_request"], found["cost_usd"], found["duration_ms"]) == (34, 0.5, 90_000)
    assert cells(report)["kiro"]["outcome"] == "pending"

    lambda_app.handle(event("kiro", head=bad), store)
    # No grade rests on an event alone: another Updraft stack could have sent it.
    held = await call(server, "grade_bench", {"benchmark_id": "b1"})
    assert held["jobs"] == [] and held["ingestion"]["unverified"] == 3
    assert "not yet confirmed" in held["next"]
    stack = report["ingestion"]["last_job_received"]["id"].partition("#")[0]
    BenchStore(table).claim_source("b1", stack)
    before = len(sent.started)
    await call(server, "grade_bench", {"benchmark_id": "b1"})
    assert len(sent.started) == before + 2  # nothing to run for the job with no pull request
    for index in range(before, len(sent.started)):
        sent.run(index)
    done = await call(server, "grade_bench", {"benchmark_id": "b1"})
    assert done["all_graded"] is True
    assert done["ingestion"] == {"dispatched": 3, "received": 3, "waiting": []}

    report = await call(server, "get_bench_report", {"benchmark_id": "b1"})
    results = cells(report)
    grades = {team: results[team]["hidden_tests"] for team in results}
    assert (grades["codex"]["passed"], grades["codex"]["total"]) == (2, 2)
    assert (grades["kiro"]["passed"], grades["kiro"]["total"]) == (1, 2)
    assert (grades["flash"]["status"], grades["flash"]["reason"]) == ("not-run", "no_submission")
    rates = {arm: report["summary"][arm]["hidden_test_pass_rate"] for arm in results}
    # Decided, and in the rate: 0 of 1, not left out.
    assert {arm: (r["successes"], r["trials"]) for arm, r in rates.items()} == {
        "flash": (0, 1),
        "codex": (1, 1),
        "kiro": (0, 1),
    }
    assert report["pending"] == 0


async def test_an_event_that_cannot_be_read_says_so_until_it_is_sent_again(server, sent, table):
    store = AgentJobStore(table)
    unreadable = event("codex", head=None, repository="secret-org/" + "x" * 300)
    with pytest.raises(lambda_app.UnreadableEventError):
        lambda_app.handle(unreadable, store)
    report = await call(server, "get_bench_report", {"benchmark_id": "b1"})
    (found,) = [e for e in report["ingestion"]["waiting"] if e["job_id"] == "j-codex"]
    assert found["reason"] == "event_rejected" and found["rejected_at"]
    assert "repository" in found["error"] and "secret-org" not in json.dumps(report)
    assert report["ingestion"]["message"] in report["warnings"]
    # It is no job: not listed, and not counted as one received.
    assert store.page(limit=10)[0] == []
    lambda_app.handle(event("codex", head=None), store)
    report = await call(server, "get_bench_report", {"benchmark_id": "b1"})
    assert "j-codex" not in {e["job_id"] for e in report["ingestion"]["waiting"]}


async def test_a_job_outside_the_reports_window_is_not_waited_for(server, sent, table):
    lambda_app.handle(event("codex", head=None), AgentJobStore(table))
    until = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    report = await call(server, "get_bench_report", {"benchmark_id": "b1", "until": until})
    assert cells(report)["codex"]["outcome"] == "pending"
    assert "j-codex" not in {e["job_id"] for e in report["ingestion"]["waiting"]}


@pytest.mark.parametrize(
    "changes",
    [
        {"jobId": "../x"},
        {"tenantId": None},
        {"stack": "nimbus-smoke-1", "schemaVersion": 2},
    ],
)
def test_an_event_that_does_not_say_whose_it_is_records_nothing(changes):
    table = FakeTable()
    sending = event("codex", head=None, **{"schemaVersion": 2, "tenantId": "42"})
    sending["detail"].update(changes)
    with pytest.raises(lambda_app.UnreadableEventError):
        lambda_app.handle(sending, AgentJobStore(table))
    assert table.items == []


def test_a_rejection_that_cannot_be_recorded_still_reaches_the_dead_letter_queue():
    class Down(AgentJobStore):
        def put_rejection(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("throttled")

    with pytest.raises(lambda_app.UnreadableEventError):
        lambda_app.handle(event("codex", head=None, schemaVersion=2), Down(FakeTable()))


def test_the_replay_named_covers_every_job_waited_for_within_what_updraft_keeps():
    def window(at: datetime) -> dict[str, str]:
        done = {"CELL#retry#flash-team#1": {"status": 202, "job_id": "j", "at": at.isoformat()}}
        found = ingestion(
            Dispatches(full(), done), [], AgentJobStore(FakeTable()), installations=["42"], now=NOW
        )
        (replay,) = found["if_finished_in_updraft"]["send_missed_events"]
        assert replay["post"] == "/api/v1/admin/tenants/42/job-finished-events/replay"
        return replay["body"]

    assert window(NOW - timedelta(hours=5)) == {
        "since": "2026-12-22T21:00:00Z",
        "until": "2026-12-23T03:00:00Z",
    }
    assert window(NOW - timedelta(days=90))["since"] == "2026-11-23T03:00:00Z"


async def test_only_the_installations_owner_is_told_of_its_rejected_event(table):
    InstallationClaims(table).claim("42", ADA)
    app = make_app(Settings(eval_table="t"))
    with pytest.raises(lambda_app.UnreadableEventError):
        lambda_app.handle(
            event("flash", head=None, bench="pilot", tenantId="42", schemaVersion=2),
            AgentJobStore(table),
        )
    seen = {}
    for sub in (ADA, BOB):
        async with caller(app, sub) as client:
            await build(client)
            await client.post("/benches/pilot/teams", json={"name": "flash"})
            BenchStore(table, tenant=sub).put_cell(
                "pilot", "CELL#t0#flash#1", {"status": 202, "job_id": "j-flash"}
            )
            report = (await client.get("/agent-jobs/benchmarks/pilot")).json()
            seen[sub] = report["ingestion"]
    assert seen[ADA]["waiting"][0]["reason"] == "event_rejected"
    assert seen[BOB]["waiting"][0]["reason"] == "no_event"
    assert "tenants/42" not in json.dumps(seen[BOB])
