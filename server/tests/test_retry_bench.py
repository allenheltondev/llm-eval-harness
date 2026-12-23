"""``retry_bench_cell``: a finished job set aside, its cell sent again in the same bench. Over
the real tools, routes and client; only Updraft's answers are not real."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from nimbus.agentjobs import retries
from nimbus.agentjobs.benches import BenchStore, cell_key, retry_key, run_state_key
from nimbus.agentjobs.grades import GRADE_PREFIX
from nimbus.agentjobs.preflight import cell_blocks, preflight
from nimbus.agentjobs.schemas import JobFinished
from nimbus.agentjobs.store import AgentJobStore
from nimbus.config import Settings, get_settings
from nimbus.mcpserver import server as server_module
from nimbus.mcpserver.backend import InProcessBackend
from nimbus.mcpserver.grant import local_grant
from nimbus.mcpserver.server import ServerDeps, build_server
from nimbus.mcpserver.tools import bench_dispatch, bench_reports
from nimbus.routers import agent_jobs, benches
from nimbus.store import ddb_items
from tests.fake_table import FakeTable
from tests.test_agentjobs_benchmark import bench_detail
from tests.test_benches import SHA, FakeUpdraft
from tests.test_mcpserver_bench_dispatch import call, refused
from tests.test_suites import make_app, stored_bench, titled

CAP = "monthly included API usage is used up"
STACK = "updraft-test"
TEAMS = ["mistral", "sonnet"]
POOLS = [{"name": team, "agents": [{"name": team, "enabled": True}]} for team in TEAMS]


@pytest.fixture
def table() -> FakeTable:
    table = FakeTable()
    BenchStore(table).create(stored_bench(teams=TEAMS, trials=2))
    return table


@pytest.fixture
def updraft() -> FakeUpdraft:
    fake = FakeUpdraft()
    fake.catalog = titled(teams=POOLS)
    fake.stack = STACK
    return fake


@pytest.fixture
def app(table, updraft):
    app = make_app(table, updraft)
    app.include_router(agent_jobs.router, prefix="/api/v1")
    app.dependency_overrides[agent_jobs.get_optional_bench_store] = lambda: BenchStore(table)
    app.dependency_overrides[agent_jobs.get_grade_store] = lambda: benches.GradeStore(table)
    app.dependency_overrides[get_settings] = lambda: Settings()
    # The fake names a job by its team alone; here every cell's must be its own.
    handler = updraft.handler

    def own_ids(request):
        response = handler(request)
        if request.method == "POST" and response.status_code == 200:
            body, sent = response.json(), updraft.posts()[-1]
            for run in body["runs"]:
                if run.get("jobId"):
                    run["jobId"] = job_id(sent["runKey"], run["team"])
            return type(response)(200, json=body)
        return response

    updraft.handler = own_ids
    return app


@pytest.fixture
def server(app, monkeypatch):
    tools = [("bench", bench_dispatch), ("bench", bench_reports)]
    monkeypatch.setattr(server_module, "TOOL_MODULES", tools)
    monkeypatch.setattr(server_module, "requirement_met", lambda requires, ctx: True)
    backend = InProcessBackend(app, local_grant(), "cid")
    return build_server(local_grant(), ServerDeps(Settings(), backend, "cid"))


def job_id(run_key: str, team: str) -> str:
    return f"job_{run_key}:{team}"


def finish(
    table,
    team: str,
    *,
    task="retry",
    trial=1,
    attempt=0,
    ok=True,
    pr=True,
    stack=STACK,
    job=None,
    **more: Any,
):
    """Updraft's ``Job Finished`` event of a cell's job; returns the job's id in the API."""
    key = f"pilot:{task}:{trial}" + (f":retry{attempt}" if attempt else "")
    body = bench_detail(
        task,
        team,
        run="pilot",
        ok=ok,
        stack=stack,
        jobId=job or job_id(key, team),
        tags={"benchmarkId": "pilot", "taskId": task, "team": team, "trial": trial},
        finishedAt=(datetime.now(UTC) - timedelta(minutes=9 - attempt)).isoformat(),
        **more,
    )
    body.pop("pr", None)
    if pr:
        body["pr"] = {"url": "https://github.com/a/b/pull/3", "number": 3, "headSha": SHA}
    AgentJobStore(table).put(JobFinished.model_validate(body))
    return f"{stack}#{body['jobId']}"


def capped(table, team="mistral", **more: Any) -> str:
    """A job a usage cap stopped: seconds long, free, and no submission."""
    telemetry = {"costUsd": 0.0, "durationMs": 13_000}
    return finish(table, team, ok=False, pr=False, telemetry=telemetry, **more)


def grade(table, ref: str, status: str) -> None:
    given = ddb_items.dump_json({"hidden_tests": {"status": status, "head_sha": SHA}})
    table.put_item(Item={"pk": "BENCHMARK#pilot", "sk": GRADE_PREFIX + ref, "grade": given})


def one(team="mistral", task="retry", trial=1) -> dict[str, Any]:
    return {"task_id": task, "team": team, "trial": trial}


async def dispatch(server) -> list[tuple[str, str, int]]:
    answer = await call(server, "dispatch_bench", {"benchmark_id": "pilot"})
    assert answer["refused"] == [] and answer["remaining"] == 0
    return sorted((c["task_id"], c["team"], c["trial"]) for c in answer["sent"])


async def retry(server, **given: Any) -> dict[str, Any]:
    return await call(server, "retry_bench_cell", {"benchmark_id": "pilot", "reason": CAP, **given})


async def report(server) -> dict[str, Any]:
    return await call(server, "get_bench_report", {"benchmark_id": "pilot"})


def cell(found: dict[str, Any], team="mistral", task="retry") -> dict[str, Any]:
    return next(t for t in found["tasks"] if t["task_id"] == task)["results"][team]


async def test_a_capped_job_is_retried_in_place_end_to_end(server, table, updraft):
    assert len(await dispatch(server)) == 8
    for task in ("retry", "docs"):
        for trial in (1, 2):
            finish(table, "sonnet", task=task, trial=trial)
            if (task, trial) != ("retry", 1):
                finish(table, "mistral", task=task, trial=trial)
    old = capped(table)
    before = await report(server)
    assert before["summary"]["mistral"]["success_rate"]["trials"] == 4
    assert before["summary"]["mistral"]["success_rate"]["successes"] == 3
    assert cell(before)["retries"] == 0 and cell(before)["superseded_jobs"] == []
    assert before["superseded_jobs"] == 0

    # A config published since is not what the first job ran on.
    updraft.catalog = titled(teams=POOLS)
    posts = len(updraft.posts())
    answer = await retry(server, **one())
    assert answer["counts"] == {"superseded": 1, "already_requested": 0, "refused": 0}
    (done,) = answer["cells"]
    assert (done["retries"], done["run_key"]) == (1, "pilot:retry:1:retry1")
    assert "dispatch_bench" in answer["next"]
    assert len(updraft.posts()) == posts, "a retry dispatches nothing itself"
    waiting = await report(server)
    assert waiting["progress"] == {"dispatched": 7, "refused": 0, "unsent": 1}
    assert waiting["pending"] == 1 and waiting["complete"] is False
    assert waiting["summary"]["mistral"]["success_rate"]["trials"] == 3
    plan = await call(server, "preflight_bench", {"benchmark_id": "pilot"})
    assert plan["cells"]["to_send"] == 1 and plan["blockers"] == []

    # Exactly that cell, as a new job on the same base and config, tagged as its cell's.
    assert await dispatch(server) == [("retry", "mistral", 1)]
    (sent,) = updraft.posts()[posts:]
    assert sent["runKey"] == "pilot:retry:1:retry1" and sent["teams"] == ["mistral"]
    assert sent["tags"] == {"benchmarkId": "pilot", "taskId": "retry", "trial": 1}
    assert (sent["baseSha"], sent["configVersion"]) == (SHA, 8)
    assert await dispatch(server) == []

    finish(table, "mistral", attempt=1)
    after = await report(server)
    assert after["complete"] is True and after["ingestion"]["received"] == 8
    rate = after["summary"]["mistral"]["success_rate"]
    assert (rate["successes"], rate["trials"]) == (4, 4)
    assert after["summary"]["mistral"]["excluded"] == 0
    found = cell(after)
    assert found["retries"] == 1 and found["trials"][1]["retries"] == 0
    first = found["trials"][0]
    assert first["job_id"] == job_id("pilot:retry:1:retry1", "mistral")
    (gone,) = first["superseded_jobs"]
    assert (gone["id"], gone["reason"], gone["state"]) == (old, CAP, "no_submission")
    assert (gone["cost_usd"], gone["duration_ms"], gone["forced"]) == (0.0, 13_000, False)
    assert datetime.fromisoformat(gone["superseded_at"]) and gone["superseded_by"]
    assert "idempotency_key" not in gone
    assert found["superseded_jobs"] == [{**gone, "trial": 1}]
    assert after["superseded_jobs"] == 1
    assert any("superseded by a retry" in w for w in after["warnings"])
    assert not any("more than one current job" in w for w in after["warnings"])
    # The job itself is kept.
    assert AgentJobStore(table).get(old)["outcome"] == "failed"


async def test_a_superseded_job_is_in_no_comparison_or_estimate(server, app, table):
    await dispatch(server)
    capped(table)
    finish(table, "mistral", trial=2, telemetry={"costUsd": 2.0})
    await retry(server, **one())
    backend = InProcessBackend(app, local_grant(), "cid")
    query = {"include_benchmarks": True}
    compared = await backend.request("GET", "/api/v1/agent-jobs/compare", query=query)
    assert sum(arm["jobs"] for arm in compared["arms"]) == 1
    plan = await call(server, "preflight_bench", {"benchmark_id": "pilot"})
    estimate = plan["estimates"]["per_team"]["mistral"]
    assert (estimate["coverage"]["jobs"], estimate["mean_cost_usd"]) == (1, 2.0)


async def test_many_cells_are_retried_in_one_call_each_answered_for_alone(server, table, updraft):
    await dispatch(server)
    for task in ("retry", "docs"):
        capped(table, task=task, trial=1)
        capped(table, task=task, trial=2)
    finish(table, "sonnet")
    asked = [one(task=task, trial=trial) for task in ("retry", "docs") for trial in (1, 2)]
    more = [one("sonnet"), one("sonnet", trial=2), one("nobody"), asked[0]]
    answer = await retry(server, cells=[*asked, *more])
    assert answer["counts"] == {"superseded": 4, "already_requested": 0, "refused": 3}
    codes = {(c["team"], c["trial"]): c["code"] for c in answer["cells"] if "code" in c}
    assert codes == {
        ("sonnet", 1): "succeeded",
        ("sonnet", 2): "not_finished",
        ("nobody", 1): "unknown_cell",
    }
    posts = len(updraft.posts())
    assert await dispatch(server) == sorted((c["task_id"], c["team"], c["trial"]) for c in asked)
    assert {p["runKey"] for p in updraft.posts()[posts:]} == {
        f"pilot:{c['task_id']}:{c['trial']}:retry1" for c in asked
    }


async def test_repeating_a_retry_never_sends_a_cell_twice(server, table, updraft):
    await dispatch(server)
    capped(table)
    key = {"idempotency_key": "cap-2026-12-23"}
    assert (await retry(server, **one(), **key))["counts"]["superseded"] == 1
    # Before it is sent, while it runs, and (by its key) after it has finished.
    for step in range(3):
        again = await retry(server, **one(), **(key if step == 2 else {}))
        assert again["counts"] == {"superseded": 0, "already_requested": 1, "refused": 0}
        assert again["cells"][0]["retries"] == 1
        if step == 0:
            assert await dispatch(server) == [("retry", "mistral", 1)]
        if step == 1:
            capped(table, attempt=1)
    assert await dispatch(server) == []
    assert len([p for p in updraft.posts() if ":retry1" in p["runKey"]]) == 1


async def test_two_retries_at_once_supersede_one_job(server, table, monkeypatch):
    await dispatch(server)
    capped(table)
    store = BenchStore(table)
    entry = {"job_id": "x", "job_ids": ["x"]}
    real = BenchStore.supersede

    def raced(self, benchmark_id, key, before, given):
        assert real(store, benchmark_id, key, before, entry)
        return real(self, benchmark_id, key, before, given)

    monkeypatch.setattr(BenchStore, "supersede", raced)
    answer = await retry(server, **one())
    assert answer["cells"][0]["state"] == "already_requested"
    kept = store.records("pilot")[retry_key("retry", "mistral", 1)]["superseded"]
    assert kept == [entry]


@pytest.mark.parametrize("status", ["passed", "failed"])
async def test_a_graded_submission_is_replaced_only_by_force(server, table, status):
    await dispatch(server)
    grade(table, finish(table, "mistral", ok=False), status)
    answer = await retry(server, **one())
    assert answer["cells"][0]["code"] == "graded"
    assert await dispatch(server) == []
    forced = await retry(server, **one(), force=True)
    assert forced["cells"][0]["superseded_job"]["forced"] is True
    assert await dispatch(server) == [("retry", "mistral", 1)]
    found = await report(server)
    assert any("by force" in w for w in found["warnings"])
    assert cell(found)["trials"][0]["superseded_jobs"][0]["hidden_tests"]["status"] == status


async def test_a_job_graded_no_submission_needs_no_force(server, table):
    await dispatch(server)
    grade(table, capped(table), "not-run")
    answer = await retry(server, **one())
    assert answer["cells"][0]["superseded_job"]["state"] == "no_submission"
    assert answer["cells"][0]["superseded_job"]["forced"] is False


async def test_a_failed_job_with_an_ungraded_submission_is_retried(server, table):
    await dispatch(server)
    finish(table, "mistral", ok=False)
    answer = await retry(server, **one())
    assert answer["cells"][0]["superseded_job"]["state"] == "failed"


async def test_a_cell_is_retried_at_most_so_often_even_by_force(server, table):
    await dispatch(server)
    capped(table)
    for attempt in (1, 2, 3):
        answer = await retry(server, **one())
        assert answer["cells"][0]["run_key"] == f"pilot:retry:1:retry{attempt}"
        assert await dispatch(server) == [("retry", "mistral", 1)]
        capped(table, attempt=attempt)
    assert answer["max_retries"] == 3
    for force in (False, True):
        over = await retry(server, **one(), force=force)
        assert over["cells"][0]["code"] == "retry_limit"
    assert await dispatch(server) == []
    found = await report(server)
    assert cell(found)["retries"] == 3
    # The last one is the cell's, and counts like any job.
    assert cell(found)["trials"][0]["job_id"] == job_id("pilot:retry:1:retry3", "mistral")


async def test_only_a_job_that_is_over_is_retried(server, table):
    assert (await retry(server, **one()))["cells"][0]["code"] == "not_dispatched"
    await dispatch(server)
    answer = await retry(server, **one())
    assert answer["cells"][0]["code"] == "not_finished"
    assert "sync_bench" in answer["cells"][0]["message"]
    # Another Updraft stack's job with the same id says nothing of this one.
    finish(table, "mistral", ok=False)
    BenchStore(table)._table.add(
        {"pk": "BENCHMARK#pilot", "sk": "SOURCE", "stack": "another", "at": "2026-12-23"}
    )
    assert (await retry(server, **one()))["cells"][0]["code"] == "not_finished"


async def test_teams_retried_unequally_go_under_their_own_run_keys(server, table, updraft):
    await dispatch(server)
    capped(table)
    await retry(server, **one())
    await dispatch(server)
    capped(table, attempt=1)
    capped(table, team="sonnet")
    await retry(server, cells=[one(), one("sonnet")])
    posts = len(updraft.posts())
    assert await dispatch(server) == [("retry", "mistral", 1), ("retry", "sonnet", 1)]
    sent = {p["runKey"]: p["teams"] for p in updraft.posts()[posts:]}
    assert sent == {"pilot:retry:1:retry1": ["sonnet"], "pilot:retry:1:retry2": ["mistral"]}


async def test_a_retry_updraft_throttled_is_sent_again_under_its_own_key(server, table, updraft):
    await dispatch(server)
    capped(table)
    await retry(server, **one())
    updraft.room = 0
    full = await call(server, "dispatch_bench", {"benchmark_id": "pilot"})
    assert full["capacity"]["jobs"] == 1 and full["sent"] == []
    assert (await retry(server, **one()))["cells"][0]["state"] == "already_requested"
    updraft.room = None
    assert await dispatch(server) == [("retry", "mistral", 1)]
    assert updraft.posts()[-1]["runKey"] == "pilot:retry:1:retry1"


async def test_the_base_is_kept_when_only_the_superseded_jobs_know_it(server, table, updraft):
    """A bench dispatched before runs were recorded, every cell of a task retried."""
    await dispatch(server)
    table.items = [i for i in table.items if not i["sk"].startswith("RUN#")]
    asked = [one(team, trial=trial) for team in TEAMS for trial in (1, 2)]
    for each in asked:
        capped(table, team=each["team"], trial=each["trial"])
    await retry(server, cells=asked)
    updraft.base = "f" * 40
    posts = len(updraft.posts())
    assert len(await dispatch(server)) == 4
    assert {p["baseSha"] for p in updraft.posts()[posts:]} == {SHA}


async def test_the_active_config_does_not_block_a_retry_that_keeps_its_own(server, table):
    await dispatch(server)
    capped(table)
    await retry(server, **one())
    bench, done = BenchStore(table).require("pilot"), BenchStore(table).records("pilot")
    off = titled(teams=[POOLS[1]])
    assert cell_blocks(bench, done, catalog=off, validations={}) == {}
    plan = preflight(bench, done, catalog=off, history={}, validations={})
    assert "team_config_pinned" in {w["code"] for w in plan["warnings"]}
    # With no config on record the retry goes on the active one, which decides.
    first = done.pop(run_state_key("retry", 1))
    assert first["config_version"] == 8
    blocked = cell_blocks(bench, done, catalog=off, validations={})
    assert set(blocked) == {cell_key("retry", "mistral", 1)}


async def test_the_tool_takes_one_cell_or_several_and_a_reason(server, table):
    both = {"benchmark_id": "pilot", "reason": CAP, **one(), "cells": [one()]}
    assert "not both" in await refused(server, "retry_bench_cell", both)
    part = {"benchmark_id": "pilot", "reason": CAP, "task_id": "retry"}
    assert "all of task_id" in await refused(server, "retry_bench_cell", part)
    blank = {"benchmark_id": "pilot", "reason": "  ", **one()}
    assert "reason" in await refused(server, "retry_bench_cell", blank)
    assert "No benchmark" in await refused(
        server, "retry_bench_cell", {"benchmark_id": "nope", "reason": CAP, **one()}
    )


async def test_a_bench_from_before_team_runs_is_refused_whole(server, table):
    old = {k: v for k, v in stored_bench("old", teams=TEAMS).items() if k != "transport"}
    BenchStore(table).create(old)
    given = {"benchmark_id": "old", "reason": CAP, **one()}
    assert "new benchmark id" in await refused(server, "retry_bench_cell", given)


def test_job_state_reads_an_unattributable_job_as_failed():
    job = {"outcome": "cancelled", "pr": {"number": 3}}
    assert retries.job_state(job) == "failed"


@pytest.mark.parametrize("stray", [{"job": "stray"}, {"job": "stray", "stack": "another"}])
async def test_another_job_with_the_cells_tags_decides_nothing(server, table, stray):
    """Tagged the same, and finished later than the one dispatched, whichever way it went."""
    await dispatch(server)
    grade(table, finish(table, "mistral"), "passed")
    capped(table, attempt=5, **stray)
    capped(table, team="sonnet")
    finish(table, "sonnet", attempt=5, **stray)
    answer = await retry(server, cells=[one(), one("sonnet")])
    kept, gone = answer["cells"]
    assert (kept["state"], kept["code"]) == ("refused", "graded")
    assert gone["state"] == "superseded"
    assert gone["superseded_job"]["job_ids"] == [job_id("pilot:retry:1", "sonnet")]
    # Nor does it stand in for the retry's own job.
    assert cell(await report(server), "sonnet")["trials"][0]["outcome"] == "pending"
    await dispatch(server)
    finish(table, "sonnet", attempt=1)
    done = cell(await report(server), "sonnet")["trials"][0]
    assert done["job_id"] == job_id("pilot:retry:1:retry1", "sonnet")


async def test_a_job_updraft_retried_itself_is_answered_for_by_that_retry(server, table):
    await dispatch(server)
    capped(table, retriedAs="again")
    assert (await retry(server, **one()))["cells"][0]["code"] == "not_finished"
    capped(table, job="again")
    gone = (await retry(server, **one()))["cells"][0]["superseded_job"]
    assert gone["job_id"] == "again"
    assert gone["job_ids"] == [job_id("pilot:retry:1", "mistral"), "again"]


async def test_no_benchs_estimate_counts_a_job_superseded_in_another(server, app, table):
    await dispatch(server)
    capped(table)
    finish(table, "mistral", trial=2, telemetry={"costUsd": 2.0})
    BenchStore(table).create(stored_bench("other", teams=TEAMS))
    backend = InProcessBackend(app, local_grant(), "cid")

    async def estimates() -> list[tuple[int, float]]:
        plan = await call(server, "preflight_bench", {"benchmark_id": "other"})
        known = await backend.request(
            "GET", "/api/v1/benchmark-cost-history", query={"team": "mistral"}
        )
        there, cli = plan["estimates"]["per_team"]["mistral"], known["teams"]["mistral"]
        return [
            (there["coverage"]["jobs"], there["mean_cost_usd"]),
            (cli["jobs"], cli["mean_cost_usd"]),
        ]

    assert await estimates() == [(2, 1.0)] * 2
    await retry(server, **one())
    assert await estimates() == [(1, 2.0)] * 2


async def test_another_stacks_job_with_a_superseded_ones_id_still_counts(server, app, table):
    """Updraft derives the same id for a run key and team on every stack."""
    await dispatch(server)
    capped(table)
    finish(table, "mistral", stack="another", telemetry={"costUsd": 2.0})
    backend = InProcessBackend(app, local_grant(), "cid")

    async def counted() -> list[int]:
        found = []
        for stack in ({}, {"stack": STACK}, {"stack": "another"}):
            query = {"include_benchmarks": True, **stack}
            compared = await backend.request("GET", "/api/v1/agent-jobs/compare", query=query)
            found.append(sum(arm["jobs"] for arm in compared["arms"]))
        known = await backend.request(
            "GET", "/api/v1/benchmark-cost-history", query={"team": "mistral"}
        )
        return [*found, known["teams"]["mistral"]["jobs"]]

    assert await counted() == [2, 1, 1, 2]
    assert (await retry(server, **one()))["cells"][0]["state"] == "superseded"
    assert await counted() == [1, 0, 1, 1]
