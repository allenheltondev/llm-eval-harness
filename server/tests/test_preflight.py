"""A benchmark's preflight: cells, the catalog and cost, for information only (#97).

Nothing here gates a dispatch: whether the arms of a task ran the same work is read from
each finished job's ``ran``.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.agentjobs.benches import BenchStore, add_task, add_team, cell_key
from nimbus.agentjobs.preflight import (
    MIN_SIGNIFICANT_TASKS,
    SMALL_SAMPLE_TASKS,
    estimate,
    preflight,
    team_history,
)
from nimbus.agentjobs.schemas import JobFinished
from nimbus.agentjobs.store import AgentJobStore, build_item, record_of
from nimbus.errors import register_exception_handlers
from nimbus.routers import agent_jobs, benches
from tests.fake_table import FakeTable
from tests.test_agentjobs import detail
from tests.test_benches import FakeUpdraft, bench, catalog


def job(team: str, cost: float | None, *, n: int = 0, duration: float = 600, **extra: Any):
    """A stored implement job its pool ``team`` ran."""
    telemetry = {"inputTokens": 10} if cost is None else {"costUsd": cost}
    body = detail(
        jobId=f"{team}-{n}-{cost}",
        steps=[{"kind": "implement", "agent": "a", "adapter": "claude", "model": "m"}],
        routing={"source": "pool", "pool": team},
        telemetry=telemetry,
        durationSeconds=duration,
        **extra,
    )
    return record_of(build_item(JobFinished.model_validate(body)))


def planned(tasks: int = 1) -> dict[str, Any]:
    b = bench()
    b = add_team(add_team(b, "flash"), "sonnet")
    for i in range(tasks):
        b = add_task(b, {"id": f"c{i}", "issue": 17})
    return b


def run(b: dict[str, Any], done: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    kwargs.setdefault("catalog", catalog())
    kwargs.setdefault("history", team_history([], b["teams"]))
    return preflight(b, done or {}, **kwargs)


def codes(result: dict[str, Any], kind: str) -> list[str]:
    return [issue["code"] for issue in result[kind]]


# --------------------------------------------------------------------------- #
# Cells and the sample
# --------------------------------------------------------------------------- #


def test_the_planned_cells_and_sample_size():
    result = run(planned(3))
    assert result["cells"] == {
        "total": 6,
        "dispatched": 0,
        "refused": 0,
        "unsent": 6,
        "to_send": 6,
        "per_team": {
            "flash": {"total": 3, "to_send": 3},
            "sonnet": {"total": 3, "to_send": 3},
        },
    }
    assert result["sample"] == {"tasks": 3, "teams": 2, "trials": 1, "trials_per_team": 3}
    assert result["ready"] is True


def test_a_resumed_run_sends_and_costs_only_what_is_left():
    b = planned(2)
    done = {
        cell_key("c0", "flash", 1): {"status": 202},
        cell_key("c0", "sonnet", 1): {"status": 202},
        cell_key("c1", "flash", 1): {"status": 409, "disposition": "nope"},
    }
    history = team_history([job("flash", 2.0), job("sonnet", 4.0, n=1)], ["flash", "sonnet"])
    result = run(b, done, history=history)
    assert {k: result["cells"][k] for k in ("dispatched", "refused", "unsent", "to_send")} == {
        "dispatched": 2,
        "refused": 1,
        "unsent": 1,
        "to_send": 2,
    }
    assert result["estimates"]["per_team"]["flash"]["cells"] == 1
    assert result["estimates"]["total"]["cost_usd"] == pytest.approx(6.0)


def test_trials_multiply_the_cells():
    b = planned(1)
    b["trials"] = 3
    result = run(b, {cell_key("c0", "sonnet", 2): {"status": 202}})
    assert result["cells"]["total"] == 6 and result["cells"]["to_send"] == 5
    assert result["sample"]["trials_per_team"] == 3


def test_a_small_sample_is_a_warning_that_says_how_small():
    tiny = run(planned(MIN_SIGNIFICANT_TASKS - 1))
    (warning,) = [w for w in tiny["warnings"] if w["code"] == "small_sample"]
    assert "no difference between teams can be significant" in warning["message"]
    some = run(planned(MIN_SIGNIFICANT_TASKS))
    (warning,) = [w for w in some["warnings"] if w["code"] == "small_sample"]
    assert "only a large difference" in warning["message"]
    assert "small_sample" not in codes(run(planned(SMALL_SAMPLE_TASKS)), "warnings")


# --------------------------------------------------------------------------- #
# Blockers: what Updraft would refuse
# --------------------------------------------------------------------------- #


def test_no_teams_or_tasks_blocks():
    result = run(bench())
    assert codes(result, "blockers") == ["no_teams", "no_tasks"]
    assert result["ready"] is False


def test_too_many_cells_blocks():
    assert "too_many_cells" in codes(run(planned(2), max_cells=3), "blockers")


def test_a_repository_updraft_no_longer_benchmarks_blocks():
    result = run(planned(1), catalog=catalog(repository="acme/other"))
    assert "repository_changed" in codes(result, "blockers")


def test_a_missing_workflow_blocks():
    assert "workflow_missing" in codes(run(planned(1), catalog=catalog(workflows=[])), "blockers")


def test_an_actor_no_longer_allowed_blocks():
    gone = catalog()
    gone["workflows"][0]["actors"] = ["mallory"]
    result = run(planned(1), catalog=gone)
    assert codes(result, "blockers") == ["actor_not_allowed"]
    assert result["blockers"][0]["subjects"] == ["allen"]


def test_a_team_updraft_has_no_pool_for_blocks():
    teams = [{"name": "flash", "agents": [{"name": "flash", "adapter": "vibe"}]}]
    result = run(planned(1), catalog=catalog(teams=teams))
    assert codes(result, "blockers") == ["team_unknown"]
    assert result["blockers"][0]["subjects"] == ["sonnet"]
    both = [*teams, {"name": "sonnet"}]  # no agents listed: nothing is known against it
    assert run(planned(1), catalog=catalog(teams=both))["blockers"] == []


def test_a_team_with_no_enabled_agent_blocks_naming_its_disabled_agents():
    flash = {"name": "flash", "agents": [{"name": "f", "enabled": True}]}
    off = [{"name": "s1", "enabled": False}, {"name": "s2", "enabled": False}]
    disabled = catalog(teams=[flash, {"name": "sonnet", "agents": off}])
    result = run(planned(1), catalog=disabled)
    assert result["ready"] is False
    (blocker,) = result["blockers"]
    assert blocker["code"] == "team_no_enabled_agent" and blocker["subjects"] == ["sonnet"]
    assert blocker["message"].startswith("sonnet: no enabled agent in Updraft (disabled: s1, s2)")
    # Held back while flash starts, sonnet could never join that task and trial.
    assert "a team fixed later needs a new benchmark" in blocker["message"]
    # It is its own blocker, beside a team that is not there at all.
    both = run(planned(1), catalog=catalog(teams=[{"name": "sonnet", "agents": off}]))
    assert [(b["code"], b["subjects"]) for b in both["blockers"]] == [
        ("team_unknown", ["flash"]),
        ("team_no_enabled_agent", ["sonnet"]),
    ]
    # Every cell of the team already sent: it is in no request, so it blocks nothing.
    sent = {cell_key("c0", "sonnet", 1): {"status": 202}}
    assert run(planned(1), sent, catalog=disabled)["blockers"] == []


def test_the_full_roster_is_read_from_pools_and_an_older_catalog_from_teams():
    flash = {"name": "flash", "agents": [{"name": "f"}]}
    roster = [
        {"name": "flash", "agents": [{"name": "f", "enabled": True}]},
        {"name": "sonnet", "agents": [{"name": "s1", "enabled": False}]},
    ]
    # Updraft lists only what can run in `teams`, and says why sonnet is not there in `pools`.
    (blocker,) = run(planned(1), catalog=catalog(teams=[flash], pools=roster))["blockers"]
    assert blocker["code"] == "team_no_enabled_agent" and "(disabled: s1)" in blocker["message"]
    (older,) = run(planned(1), catalog=catalog(teams=[flash]))["blockers"]
    assert (older["code"], older["subjects"]) == ("team_unknown", ["sonnet"])
    # An empty roster is a roster: no fallback.
    (none,) = run(planned(1), catalog=catalog(teams=[flash], pools=[]))["blockers"]
    assert none["subjects"] == ["flash", "sonnet"]


def test_a_run_that_may_have_started_is_left_to_the_config_updraft_pinned():
    off = catalog(pools=[{"name": n, "agents": []} for n in ("flash", "sonnet")])
    b = planned(1)
    for earlier in (
        {"status": 202, "base_sha": "a" * 40},
        {"status": 429, "base_sha": "a" * 40},
        {"status": None, "disposition": "unreachable"},
        {"status": 409, "disposition": "issue_closed", "unheard": True},
        {"status": 409, "disposition": "team_run_conflict"},
    ):
        result = run(b, {cell_key("c0", "flash", 1): earlier}, catalog=off)
        assert result["blockers"] == []
        assert "team_config_pinned" in codes(result, "warnings")
    # Refused before anything was accepted: nothing is pinned.
    refused = {cell_key("c0", "flash", 1): {"status": 409, "disposition": "issue_closed"}}
    assert codes(run(b, refused, catalog=off), "blockers") == ["team_no_enabled_agent"]
    # Another trial has not started: it blocks, for that one.
    b["trials"] = 2
    both = run(b, {cell_key("c0", "flash", 1): {"status": 202}}, catalog=off)
    assert codes(both, "blockers") == ["team_no_enabled_agent"]
    assert "team_config_pinned" in codes(both, "warnings")


@pytest.mark.parametrize(
    "agents",
    [
        [{"name": "a", "enabled": True}, {"name": "b", "enabled": True}],
        [{"name": "a", "enabled": False}, {"name": "b", "enabled": True}],
        [{"name": "a", "enabled": False}, {"name": "b"}],
        [{"name": "a"}],
    ],
)
def test_a_team_with_an_enabled_agent_is_ready(agents):
    teams = [{"name": name, "agents": agents} for name in ("flash", "sonnet")]
    assert run(planned(1), catalog=catalog(teams=teams))["ready"] is True


def test_an_issue_without_the_team_run_label_blocks_only_while_it_has_cells_to_send():
    b = add_task(planned(1), {"id": "other", "issue": 18})
    result = run(b)
    assert codes(result, "blockers") == ["issue_not_labeled"]
    blocker = result["blockers"][0]
    assert blocker["subjects"] == ["other"]
    assert "#18 (other)" in blocker["message"] and "updraft:team-run" in blocker["message"]
    assert "Apply the label as allen" in blocker["message"]
    # Every cell of that task already sent: its issue no longer matters.
    sent = {cell_key("other", team, 1): {"status": 202} for team in b["teams"]}
    assert run(b, sent)["blockers"] == []
    # A list Updraft cut short, or did not send, proves nothing.
    assert run(b, catalog=catalog(issuesTruncated=True))["blockers"] == []
    without = catalog()
    del without["issues"]
    assert run(b, catalog=without)["blockers"] == []


def test_an_unreadable_catalog_warns_and_checks_nothing_it_holds():
    result = run(planned(1), catalog=None)
    assert "catalog_unavailable" in codes(result, "warnings")
    assert result["blockers"] == []


# --------------------------------------------------------------------------- #
# Cost
# --------------------------------------------------------------------------- #


def test_history_counts_the_teams_own_implement_jobs_benchmark_jobs_first():
    jobs = [
        job("flash", 1.0, n=1),
        job("flash", 3.0, n=2),
        job("flash", 100.0, n=3, kind="review"),
        job("other", 9.0, n=4),
        job("other", 5.0, n=5, tags={"benchmarkId": "r", "taskId": "c", "team": "sonnet"}),
        job("other", 8.0, n=8, tags={"benchmarkId": "r", "taskId": "c", "arm": "sonnet"}),
        job("sonnet", 50.0, n=6),
        job("flash", 7.0, n=7, stack="nimbus-smoke-x"),
        # A benchmark job of the dispatch before tags is neither its pool's nor a team's.
        job("flash", 40.0, n=9, benchmark={"runId": "old", "caseId": "c", "arm": "x"}),
    ]
    history = team_history(jobs, ["flash", "sonnet", "nobody"])
    assert history["flash"]["source"] == "all" and history["flash"]["jobs"] == 2
    assert history["flash"]["mean_cost_usd"] == pytest.approx(2.0)
    # Its benchmark jobs, the older per-agent dispatch's included, and none of its pool's.
    assert history["sonnet"]["source"] == "benchmark" and history["sonnet"]["jobs"] == 2
    assert history["sonnet"]["mean_cost_usd"] == pytest.approx(6.5)
    assert history["nobody"] == {
        "source": None,
        "jobs": 0,
        "costed": 0,
        "mean_cost_usd": None,
        "sd_cost_usd": None,
        "timed": 0,
        "mean_duration_ms": None,
        "duration_ms_p50": None,
        "duration_ms_p90": None,
    }


def test_partial_pricing_never_counts_a_missing_cost_as_zero():
    jobs = [job("flash", 2.0, n=1), job("flash", 4.0, n=2), job("flash", None, n=3)]
    history = team_history(jobs, ["flash", "sonnet"])
    assert history["flash"]["jobs"] == 3 and history["flash"]["costed"] == 2
    # The mean is over the jobs that reported a cost: 3.0, not 2.0.
    assert history["flash"]["mean_cost_usd"] == pytest.approx(3.0)
    result = run(planned(2), history=history)
    flash = result["estimates"]["per_team"]["flash"]
    assert flash["cost_usd"] == pytest.approx(6.0)
    assert flash["coverage"] == {"jobs": 3, "costed": 2}
    assert "partial_cost" in codes(result, "warnings")
    # sonnet has no history: the total is not known, but what is known is said.
    total = result["estimates"]["total"]
    assert total["cost_usd"] is None and total["interval"] is None
    assert total["known_cost_usd"] == pytest.approx(6.0)
    assert total["unknown_teams"] == ["sonnet"]
    (unknown,) = [w for w in result["warnings"] if w["code"] == "unknown_cost"]
    assert unknown["subjects"] == ["sonnet"]
    assert result["estimates"]["coverage"] == {
        "cells": 4,
        "cells_estimated": 2,
        "jobs": 3,
        "costed": 2,
    }


def test_jobs_with_no_cost_at_all_leave_the_team_unknown():
    history = team_history([job("flash", None, n=1), job("sonnet", 1.0, n=2)], ["flash", "sonnet"])
    result = run(planned(1), history=history)
    assert result["estimates"]["per_team"]["flash"]["cost_usd"] is None
    assert result["estimates"]["total"]["cost_usd"] is None


def test_a_fully_costed_estimate_has_a_total_and_an_interval():
    jobs = [job("flash", c, n=i) for i, c in enumerate([1.0, 2.0, 3.0])] + [
        job("sonnet", c, n=10 + i, duration=1200) for i, c in enumerate([4.0, 6.0])
    ]
    history = team_history(jobs, ["flash", "sonnet"])
    result = run(planned(4), history=history)
    assert [w["code"] for w in result["warnings"] if "cost" in w["code"]] == []
    total = result["estimates"]["total"]
    assert total["cost_usd"] == pytest.approx(4 * 2.0 + 4 * 5.0)
    low, high = total["interval"]
    assert 0 <= low < total["cost_usd"] < high
    flash = result["estimates"]["per_team"]["flash"]
    assert flash["interval"][0] < 8.0 < flash["interval"][1]
    assert result["estimates"]["per_team"]["sonnet"]["duration_ms_p50"] == 1_200_000
    assert result["estimates"]["job_ms"] == pytest.approx(4 * 600_000 + 4 * 1_200_000)


def test_one_costed_job_gives_an_estimate_without_an_interval():
    out = estimate({"a": 3}, team_history([job("a", 2.0)], ["a"]))
    assert out["per_team"]["a"]["cost_usd"] == pytest.approx(6.0)
    assert out["per_team"]["a"]["interval"] is None
    assert out["total"]["cost_usd"] == pytest.approx(6.0) and out["total"]["interval"] is None


def test_a_team_with_nothing_left_to_send_costs_nothing():
    out = estimate({"a": 0}, team_history([], ["a"]))
    assert out["total"] == {
        "cost_usd": 0,
        "known_cost_usd": 0,
        "unknown_teams": [],
        "interval": [0.0, 0.0],
    }
    known = estimate({"a": 0}, team_history([job("a", 2.0)], ["a"]))
    assert known["per_team"]["a"]["interval"] == [0.0, 0.0]


# --------------------------------------------------------------------------- #
# The routes
# --------------------------------------------------------------------------- #


class RecordingTable(FakeTable):
    """A table that counts every write."""

    def __init__(self) -> None:
        super().__init__()
        self.writes = 0

    def put_item(self, **kwargs: Any) -> dict[str, Any]:
        self.writes += 1
        return super().put_item(**kwargs)

    def delete_item(self, **kwargs: Any) -> dict[str, Any]:
        self.writes += 1
        return super().delete_item(**kwargs)


@pytest.fixture
def table() -> RecordingTable:
    return RecordingTable()


@pytest.fixture
def updraft() -> FakeUpdraft:
    return FakeUpdraft()


def _app(table: FakeTable, updraft: FakeUpdraft, jobs: bool = True) -> FastAPI:
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(benches.router, prefix="/api/v1")
    application.dependency_overrides[benches.get_bench_store] = lambda: BenchStore(table)
    application.dependency_overrides[benches.get_updraft] = updraft.client
    application.dependency_overrides[agent_jobs.get_agent_job_store] = (
        (lambda: AgentJobStore(table)) if jobs else (lambda: None)
    )
    return application


@pytest.fixture
async def client(table, updraft) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=_app(table, updraft))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


async def _built(client: httpx.AsyncClient, table: FakeTable) -> None:
    await client.post("/api/v1/benches", json={"benchmark_id": "pilot", "workflow": "build"})
    await client.post("/api/v1/benches/pilot/teams", json={"name": "flash"})
    await client.post("/api/v1/benches/pilot/tasks", json={"id": "c0", "issue": 17})
    now = datetime.now(UTC)
    event = JobFinished.model_validate(
        detail(
            jobId="old",
            finishedAt=now.isoformat(),
            steps=[{"kind": "implement", "agent": "a"}],
            routing={"source": "pool", "pool": "flash"},
            telemetry={"costUsd": 2.5},
        )
    )
    AgentJobStore(table).put(event, received_at=now)


def _posts(updraft: FakeUpdraft) -> list[httpx.Request]:
    return [r for r in updraft.requests if r.method != "GET"]


async def test_the_preflight_writes_nothing_and_dispatches_nothing(client, table, updraft):
    await _built(client, table)
    writes, posts = table.writes, len(_posts(updraft))
    before = (await client.get("/api/v1/benches/pilot")).json()
    response = await client.post("/api/v1/benches/pilot/preflight")
    assert response.status_code == 200
    result = response.json()
    assert result["cells"]["to_send"] == 1
    assert result["estimates"]["per_team"]["flash"]["cost_usd"] == pytest.approx(2.5)
    # An ungraded bench: dispatch gates nothing, and preflight says so.
    assert codes(result, "warnings") == ["ungated", "small_sample"]
    assert (table.writes, len(_posts(updraft))) == (writes, posts)
    after = (await client.get("/api/v1/benches/pilot")).json()
    assert after == before
    assert (await client.post("/api/v1/benches/nope/preflight")).status_code == 404


async def test_a_dispatch_is_not_gated_by_the_preflight(client, table, updraft):
    await _built(client, table)
    # The preflight warns (a small sample), but a dispatch needs no acknowledgement.
    sent = (await client.post("/api/v1/benches/pilot/dispatch", json={"pass": "p"})).json()
    assert len(sent["sent"]) == 1 and sent["remaining"] == 0
    (post,) = _posts(updraft)
    assert json.loads(post.content)["teams"] == ["flash"]
    after = (await client.post("/api/v1/benches/pilot/preflight")).json()
    assert after["cells"]["dispatched"] == 1 and after["cells"]["to_send"] == 0


async def test_an_unreadable_catalog_is_a_warning_in_the_preflight(client, table, updraft):
    await _built(client, table)
    updraft.catalog = None  # type: ignore[assignment]

    def broken(request: httpx.Request) -> httpx.Response:
        updraft.requests.append(request)
        return httpx.Response(503, json={})

    updraft.handler = broken  # type: ignore[method-assign]
    result = (await client.post("/api/v1/benches/pilot/preflight")).json()
    assert "catalog_unavailable" in codes(result, "warnings")


async def test_without_stored_jobs_every_cost_is_unknown(table, updraft):
    transport = httpx.ASGITransport(app=_app(table, updraft, jobs=False))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        await _built(ac, table)
        result = (await ac.post("/api/v1/benches/pilot/preflight")).json()
        assert result["estimates"]["total"]["cost_usd"] is None
        assert "unknown_cost" in codes(result, "warnings")
        history = await ac.get("/api/v1/benchmark-cost-history", params={"team": "flash"})
        assert history.status_code == 400


async def test_the_cost_history_route_serves_each_team(client, table):
    await _built(client, table)
    response = await client.get(
        "/api/v1/benchmark-cost-history", params=[("team", "flash"), ("team", "nobody")]
    )
    body = response.json()
    assert body["history_days"] == 90
    assert body["teams"]["flash"]["mean_cost_usd"] == pytest.approx(2.5)
    assert body["teams"]["nobody"]["jobs"] == 0
