"""Bench tools that build, preflight and dispatch benchmarks (#134).

The tools call the real ``/benches`` and ``/suites`` routes in-process, on a fake table
and a fake Updraft: the safety rules under test are the routes' own (passes that never
send a cell twice, one Updraft team run per task and trial), reached through MCP.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from mcp.server.fastmcp.exceptions import ToolError as SdkToolError

from nimbus.agentjobs import benches as benches_mod
from nimbus.config import Settings
from nimbus.mcpserver import server as server_module
from nimbus.mcpserver.backend import InProcessBackend, error_message
from nimbus.mcpserver.grant import local_grant
from nimbus.mcpserver.server import ServerDeps, build_server
from nimbus.mcpserver.shared import READ, WRITE, ToolError
from nimbus.mcpserver.tools import bench_dispatch
from nimbus.routers import benches
from tests import test_grading_evidence as evidence_mod
from tests.fake_mcp_backend import FakeBackend
from tests.fake_table import FakeTable
from tests.test_benches import FakeUpdraft
from tests.test_suites import make_app, stored_bench, titled


class Clock:
    """One clock for the route's budget and the tool's: each Updraft answer takes time."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def only_these_tools(monkeypatch):
    monkeypatch.setattr(server_module, "TOOL_MODULES", [("bench", bench_dispatch)])
    monkeypatch.setattr(server_module, "requirement_met", lambda requires, ctx: True)


@pytest.fixture
def table() -> FakeTable:
    table = FakeTable()
    from nimbus.agentjobs.benches import BenchStore

    BenchStore(table).create(stored_bench())
    return table


@pytest.fixture
def updraft() -> FakeUpdraft:
    fake = FakeUpdraft()
    fake.catalog = titled()
    return fake


@pytest.fixture
def clock(monkeypatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(bench_dispatch, "clock", clock)
    return clock


@pytest.fixture
def app(table, updraft, clock) -> FastAPI:
    application = make_app(table, updraft)
    application.dependency_overrides[benches.get_updraft] = lambda: updraft.client(clock=clock)
    return application


@pytest.fixture
def server(app):
    backend = InProcessBackend(app, local_grant(), "cid")
    return build_server(local_grant(), ServerDeps(Settings(), backend, "cid"))


async def call(server, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    result = await server.call_tool(name, arguments)
    assert not result.isError, result.content[0].text
    return result.structuredContent


async def refused(server, name: str, arguments: dict[str, Any]) -> str:
    result = await server.call_tool(name, arguments)
    assert result.isError
    return result.content[0].text


def runs_sent(updraft: FakeUpdraft) -> list[dict[str, Any]]:
    return [
        json.loads(r.content)
        for r in updraft.requests
        if r.method == "POST" and r.url.path.endswith("/api/team-runs")
    ]


def cells_sent(updraft: FakeUpdraft) -> list[tuple[str, str]]:
    return [(b["tags"]["taskId"], team) for b in runs_sent(updraft) for team in b["teams"]]


async def build(server, tasks: int = 1, teams: int = 1) -> None:
    await call(server, "create_bench", {"benchmark_id": "b1", "workflow": "build"})
    for team in ("flash", "sonnet")[:teams]:
        await call(server, "add_bench_team", {"benchmark_id": "b1", "name": team})
    batch = [{"id": f"t{i}", "issue": 17} for i in range(tasks)]
    await call(server, "add_bench_tasks", {"benchmark_id": "b1", "tasks": batch})


# --------------------------------------------------------------------------- #
# The tools and their scopes
# --------------------------------------------------------------------------- #


def test_every_tool_is_bench_write_but_the_preflight():
    catalog = build_server(local_grant(), ServerDeps(Settings(), FakeBackend(), "cid"))
    tools = {t.name: t for t in catalog.list_tools() if t.name != "whoami"}
    assert set(tools) == {
        "create_bench",
        "add_bench_team",
        "add_bench_tasks",
        "upload_bench_fixture",
        "preflight_bench",
        "dispatch_bench",
        "launch_bench_suite",
        "validate_bench",
        "grade_bench",
        "record_bench_validation",
        "record_bench_grades",
    }
    assert bench_dispatch.SPENDING_TOOLS == ("dispatch_bench",)
    assert bench_dispatch.EVIDENCE_TOOLS == (
        "validate_bench",
        "grade_bench",
        "record_bench_validation",
        "record_bench_grades",
    )
    assert tools.pop("preflight_bench").annotations == READ
    assert all(tool.annotations == WRITE for tool in tools.values())
    assert {catalog.areas[name] for name in tools} == {"bench"}
    schema = tools["dispatch_bench"].inputSchema
    assert set(schema["required"]) == {"benchmark_id"}
    assert set(schema["properties"]) == {"benchmark_id", "pass_id", "idempotency_key"}
    # The Updraft key is the stack's configuration, never an argument.
    for tool in tools.values():
        names = set(tool.inputSchema["properties"])
        assert not {n for n in names if "key" in n or "token" in n} - {"idempotency_key"}


def test_without_a_table_or_updraft_no_tool_is_offered(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(server_module, "TOOL_MODULES", [("bench", bench_dispatch)])
    bare = build_server(local_grant(), ServerDeps(Settings(), FakeBackend(), "cid"))
    assert [t.name for t in bare.list_tools()] == ["whoami"]
    monkeypatch.setattr(bench_dispatch, "updraft_connected", lambda ctx: False)
    tabled = Settings(eval_table="nimbus-evals")
    only_table = build_server(local_grant(), ServerDeps(tabled, FakeBackend(), "cid"))
    assert [t.name for t in only_table.list_tools()] == ["whoami"]
    monkeypatch.setattr(bench_dispatch, "updraft_connected", lambda ctx: True)
    ready = build_server(local_grant(), ServerDeps(tabled, FakeBackend(), "cid"))
    assert "dispatch_bench" in {t.name for t in ready.list_tools()}


# --------------------------------------------------------------------------- #
# Building, preflight and dispatch through the routes
# --------------------------------------------------------------------------- #


async def test_a_bench_is_built_preflighted_and_dispatched(server, updraft):
    await build(server, tasks=2)
    added = await call(
        server,
        "add_bench_tasks",
        {"benchmark_id": "b1", "tasks": [{"id": "tagged", "issue": 18, "tags": ["ui"]}]},
    )
    assert added["added"] == ["tagged"]
    assert added["bench"]["tasks"][-1] == {"id": "tagged", "issue": 18, "tags": ["ui"]}
    await call(server, "add_bench_team", {"benchmark_id": "b1", "name": "routed"})

    checked = await call(server, "preflight_bench", {"benchmark_id": "b1"})
    assert checked["cells"]["to_send"] == 6 and checked["warnings"]
    assert checked["cells"]["per_team"]["routed"] == {"total": 3, "to_send": 3}
    assert "availability" not in checked and "plan" not in checked
    assert runs_sent(updraft) == []

    ran = await call(server, "dispatch_bench", {"benchmark_id": "b1"})
    assert ran["pass"].startswith("mcp-") and ran["benchmark_id"] == "b1"
    assert (len(ran["sent"]), ran["remaining"], ran["total"], ran["done"]) == (6, 0, 6, True)
    assert "next" not in ran and ran["calls"] == 1
    sent = runs_sent(updraft)
    assert len(sent) == 3  # one request per task, with both teams
    assert all(body["teams"] == ["flash", "routed"] for body in sent)
    assert all(body["actor"] == "allen" and "idempotencyKey" not in body for body in sent)
    assert sorted(b["tags"]["taskId"] for b in sent) == ["t0", "t1", "tagged"]


async def test_a_budget_spent_mid_run_resumes_with_the_same_pass_and_never_resends(
    server, updraft, clock
):
    await build(server, tasks=6, teams=2)
    handler = updraft.handler

    def slow(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            clock.now += 8.0  # each dispatch takes 8 seconds
        return handler(request)

    updraft.handler = slow
    first = await call(server, "dispatch_bench", {"benchmark_id": "b1"})
    assert first["remaining"] > 0 and not first["done"] and first["calls"] == 1
    # The continuation names the argument the tool takes, set to the returned pass.
    assert f"pass_id {first['pass']!r} (this result's pass)" in first["next"]

    results = [first]
    while results[-1]["remaining"]:
        results.append(
            await call(server, "dispatch_bench", {"benchmark_id": "b1", "pass_id": first["pass"]})
        )
    assert len(results) >= 2
    sent = [(c["task_id"], c["team"]) for r in results for c in r["sent"]]
    assert len(sent) == len(set(sent)) == 12
    assert sorted(cells_sent(updraft)) == sorted(sent)

    # A finished pass, repeated, sends nothing; so does a fresh pass.
    for again in ({"pass_id": first["pass"]}, {}):
        repeat = await call(server, "dispatch_bench", {"benchmark_id": "b1", **again})
        assert (repeat["sent"], repeat["remaining"], repeat["done"]) == ([], 0, True)
    assert len(cells_sent(updraft)) == 12


async def test_the_tool_keeps_calling_while_it_has_time(server, updraft, clock, monkeypatch):
    """Two requests fit in each of the route's calls here."""
    monkeypatch.setattr(benches_mod, "DISPATCH_CONCURRENCY", 1)
    monkeypatch.setattr(benches, "run_bench", _small_budget(benches.run_bench))
    handler = updraft.handler

    def slow(request: httpx.Request) -> httpx.Response:
        clock.now += 1 if request.method == "POST" else 0
        return handler(request)

    updraft.handler = slow
    await build(server, tasks=5)
    ran = await call(server, "dispatch_bench", {"benchmark_id": "b1"})
    assert (ran["calls"], len(ran["sent"]), ran["remaining"]) == (3, 5, 0)


def _small_budget(run_bench):
    def run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return run_bench(*args, budget=2, **kwargs)

    return run


async def test_an_idempotency_key_continues_the_same_pass(server, updraft):
    await build(server)
    arguments = {"benchmark_id": "b1", "idempotency_key": "retry-me-0001"}
    first = await call(server, "dispatch_bench", arguments)
    second = await call(server, "dispatch_bench", arguments)
    assert first["pass"] == second["pass"] and len(first["sent"]) == 1
    assert second["sent"] == [] and len(runs_sent(updraft)) == 1


async def test_updraft_refusing_a_cell_is_listed_and_retried_by_a_new_pass(server, updraft):
    await build(server)
    updraft.answers.append(httpx.Response(409, json={"disposition": "issue_needs_team_run_label"}))
    first = await call(server, "dispatch_bench", {"benchmark_id": "b1"})
    assert first["refused"][0]["status"] == 409
    assert first["refused"][0]["disposition"] == "issue_needs_team_run_label"
    assert "without pass_id" in first["next"]
    assert "without idempotency_key or with a new one" in first["next"]
    same_pass = await call(
        server, "dispatch_bench", {"benchmark_id": "b1", "pass_id": first["pass"]}
    )
    assert same_pass["sent"] == [] and len(runs_sent(updraft)) == 1
    retried = await call(server, "dispatch_bench", {"benchmark_id": "b1"})
    assert len(retried["sent"]) == 1 and len(runs_sent(updraft)) == 2


async def test_cells_waiting_for_room_are_sent_by_calling_again_with_the_pass(server, updraft):
    await build(server, tasks=3)
    updraft.room = 1
    first = await call(server, "dispatch_bench", {"benchmark_id": "b1"})
    assert len(first["sent"]) == 1 and first["refused"] == [] and not first["done"]
    assert first["capacity"] == {"reason": "concurrent_jobs", "jobs": 2}
    # It answers rather than asking Updraft again at once.
    assert first["calls"] == 1
    assert "Wait about 5 minutes" in first["next"] and first["pass"] in first["next"]
    updraft.room = None
    second = await call(server, "dispatch_bench", {"benchmark_id": "b1", "pass_id": first["pass"]})
    assert len(second["sent"]) == 2 and second["done"] and "capacity" not in second


async def test_retrying_refused_cells_follows_the_next_instructions_with_a_key(server, updraft):
    """The trap the instructions steer around: the same idempotency_key names the finished
    pass, so reusing it sends nothing; a new pass (a new key) retries the refused cell."""
    await build(server)
    updraft.answers.append(httpx.Response(409, json={"disposition": "issue_needs_team_run_label"}))
    arguments = {"benchmark_id": "b1"}
    first = await call(server, "dispatch_bench", {**arguments, "idempotency_key": "attempt-0001"})
    assert len(first["refused"]) == 1 and first["done"]
    assert "Do not reuse this call's idempotency_key" in first["next"]

    reused = await call(server, "dispatch_bench", {**arguments, "idempotency_key": "attempt-0001"})
    assert reused["pass"] == first["pass"] and reused["sent"] == []
    assert len(runs_sent(updraft)) == 1

    rotated = await call(server, "dispatch_bench", {**arguments, "idempotency_key": "attempt-0002"})
    assert rotated["pass"] != first["pass"] and len(rotated["sent"]) == 1
    assert len(runs_sent(updraft)) == 2


def test_the_dispatch_tool_names_the_arguments_its_answers_ask_for():
    tools = {
        t.name: t
        for t in build_server(
            local_grant(), ServerDeps(Settings(), FakeBackend(), "cid")
        ).list_tools()
    }
    tool = tools["dispatch_bench"]
    assert "pass_id" in tool.inputSchema["properties"]
    assert "pass_id set to the" in tool.description
    assert "retry refused cells" in tool.description
    assert "preflight_bench" in tool.description


@pytest.mark.parametrize(
    ("answer", "says"),
    [
        (httpx.Response(401, json={}), "rejected the API key"),
        (httpx.Response(403, json={}), "lacks the"),
    ],
)
async def test_updraft_rejecting_the_key_is_a_readable_error(server, updraft, answer, says):
    await build(server)
    updraft.answers.append(answer)
    message = await refused(server, "dispatch_bench", {"benchmark_id": "b1"})
    assert says in message and "Try again later" not in message


def test_only_the_key_errors_are_relayed_from_a_5xx():
    def answer(status: int, code: str, message: Any = "msg") -> httpx.Response:
        return httpx.Response(status, json={"error": {"code": code, "message": message}})

    assert error_message(answer(502, "updraft_key_rejected"), "POST", "/x") == "msg"
    assert error_message(answer(502, "updraft_scope_missing"), "POST", "/x") == "msg"
    generic = "POST /x failed (502). Try again later."
    assert error_message(answer(502, "updraft_error"), "POST", "/x") == generic
    assert error_message(answer(502, "updraft_key_rejected", ""), "POST", "/x") == generic
    assert error_message(httpx.Response(502, text="x"), "POST", "/x") == generic


# --------------------------------------------------------------------------- #
# Partial work, with a fake backend
# --------------------------------------------------------------------------- #


def fake_server(backend: FakeBackend):
    return build_server(local_grant(), ServerDeps(Settings(), backend, "cid"))


async def test_a_later_batch_refused_says_what_was_already_sent(clock):
    answers = [
        {"benchmark_id": "b1", "sent": [{"task_id": "t"}], "refused": [], "remaining": 3,
         "total": 4},
        ToolError("Updraft could not be reached"),
    ]  # fmt: skip

    def route(call):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    backend = FakeBackend().on("POST", "/api/v1/benches/b1/dispatch", route)
    message = await refused(fake_server(backend), "dispatch_bench", {"benchmark_id": "b1"})
    assert "could not be reached" in message
    assert "1 cells were sent and 0 refused in pass mcp-" in message


async def test_a_call_that_makes_no_progress_is_not_repeated(clock):
    stuck = {"benchmark_id": "b1", "sent": [], "refused": [], "remaining": 4, "total": 4}
    backend = FakeBackend().on("POST", "/api/v1/benches/b1/dispatch", stuck)
    ran = await call(
        fake_server(backend), "dispatch_bench", {"benchmark_id": "b1", "pass_id": "p-1"}
    )
    assert ran["calls"] == 1 and ran["pass"] == "p-1" and "4 cells remain" in ran["next"]
    assert backend.calls[0].json == {"pass": "p-1", "until_full": True}


async def test_ids_never_leave_their_path_segment(clock):
    backend = FakeBackend().on("POST", "/api/v1/benches/..%2Fsuites/preflight", {"ok": True})
    assert await call(fake_server(backend), "preflight_bench", {"benchmark_id": "../suites"}) == {
        "ok": True
    }


async def test_a_refused_task_keeps_the_ones_before_it(server):
    await call(server, "create_bench", {"benchmark_id": "b1", "workflow": "build"})
    tasks = [{"id": "ok", "issue": 17}, {"id": "bad id", "issue": 17}]
    message = await refused(server, "add_bench_tasks", {"benchmark_id": "b1", "tasks": tasks})
    assert message.startswith("Task bad id was refused: task id must be")
    assert "Added ok; fix that task" in message
    first = await refused(server, "add_bench_tasks", {"benchmark_id": "b1", "tasks": tasks[1:]})
    assert "Nothing was added; " in first


async def test_a_task_carries_refs_and_shas_never_test_content(server):
    await call(server, "create_bench", {"benchmark_id": "b1", "workflow": "build"})
    # Hidden tests are named by ref and commit; a mapping of anything else is refused.
    with pytest.raises(SdkToolError, match="hidden_tests"):
        await server.call_tool(
            "add_bench_tasks",
            {"benchmark_id": "b1", "tasks": [{"id": "t", "issue": 17, "hidden_tests": {}}]},
        )
    with pytest.raises(SdkToolError, match="content"):
        await server.call_tool(
            "add_bench_tasks",
            {
                "benchmark_id": "b1",
                "tasks": [
                    {
                        "id": "t",
                        "issue": 17,
                        "hidden_tests": {**evidence_mod.HIDDEN, "content": "def test(): ..."},
                    }
                ],
            },
        )


async def test_a_partial_fixture_is_refused_naming_what_is_missing(server):
    await call(
        server,
        "create_bench",
        {"benchmark_id": "b1", "workflow": "build", "grading": evidence_mod.GRADING},
    )
    task = evidence_mod.graded_task(reference=None)
    text = await refused(server, "add_bench_tasks", {"benchmark_id": "b1", "tasks": [task]})
    assert "missing: reference" in text and "Nothing was added" in text


# --------------------------------------------------------------------------- #
# Grading evidence
# --------------------------------------------------------------------------- #


async def test_a_freeze_commit_task_is_added_validated_and_invalidated_by_its_commit(server):
    """The whole recording path of a ``fixture_source`` task, over the tools alone."""
    spec = {"workflow": "build", "grading": evidence_mod.GRADING}
    record = {"task_id": "retry", "evidence": evidence_mod.sourced_evidence()}
    await call(server, "create_bench", {"benchmark_id": "b1", **spec})
    await call(
        server, "add_bench_tasks", {"benchmark_id": "b1", "tasks": [evidence_mod.sourced_task()]}
    )
    recorded = await call(server, "record_bench_validation", {"benchmark_id": "b1", **record})
    assert recorded["validation"]["validated"] is True

    # The same case at another freeze commit has no validation, and takes none of the old one.
    moved = evidence_mod.sourced_task(fixture_source={**evidence_mod.SOURCE, "commit": "8" * 40})
    await call(server, "create_bench", {"benchmark_id": "b2", **spec})
    added = await call(server, "add_bench_tasks", {"benchmark_id": "b2", "tasks": [moved]})
    assert added["bench"]["tasks"][0]["validation"]["validated"] is False
    text = await refused(server, "record_bench_validation", {"benchmark_id": "b2", **record})
    assert "identity.fixture_source.commit" in text


async def build_graded(server) -> None:
    await call(
        server,
        "create_bench",
        {"benchmark_id": "b1", "workflow": "build", "grading": evidence_mod.GRADING},
    )
    await call(server, "add_bench_team", {"benchmark_id": "b1", "name": "flash"})
    await call(
        server,
        "add_bench_tasks",
        {"benchmark_id": "b1", "tasks": [evidence_mod.graded_task(), {"id": "d", "issue": 17}]},
    )


async def test_an_unvalidated_task_is_blocked_until_its_validation_is_recorded(server, updraft):
    await build_graded(server)
    checked = await call(server, "preflight_bench", {"benchmark_id": "b1"})
    assert "hidden_tests_not_validated" in {b["code"] for b in checked["blockers"]}
    ran = await call(server, "dispatch_bench", {"benchmark_id": "b1"})
    assert ran["done"] is False and "no override" in ran["next"].lower()
    assert [c["task_id"] for c in ran["blocked"]] == ["retry"]
    assert cells_sent(updraft) == [("d", "flash")]

    recorded = await call(
        server,
        "record_bench_validation",
        {"benchmark_id": "b1", "task_id": "retry", "evidence": evidence_mod.evidence()},
    )
    assert recorded["outcome"] == "recorded" and recorded["validation"]["validated"] is True
    again = await call(
        server,
        "record_bench_validation",
        {"benchmark_id": "b1", "task_id": "retry", "evidence": evidence_mod.evidence()},
    )
    assert again["outcome"] == "unchanged"
    ran = await call(server, "dispatch_bench", {"benchmark_id": "b1"})
    assert ran["done"] is True and "blocked" not in ran
    assert [b["baseSha"] for b in runs_sent(updraft) if b["tags"]["taskId"] == "retry"] == [
        evidence_mod.BASE
    ]


async def test_mismatched_evidence_is_refused_naming_the_field(server):
    await build_graded(server)
    body = evidence_mod.evidence(expected_total=5)
    text = await refused(
        server,
        "record_bench_validation",
        {"benchmark_id": "b1", "task_id": "retry", "evidence": body},
    )
    assert "expected_total" in text
    text = await refused(
        server,
        "record_bench_validation",
        {"task_id": "retry", "evidence": evidence_mod.evidence()},
    )
    assert "exactly one of benchmark_id or suite_id" in text


async def test_grades_are_recorded_through_the_tool(server, table):
    await build_graded(server)
    await call(
        server,
        "record_bench_validation",
        {"benchmark_id": "b1", "task_id": "retry", "evidence": evidence_mod.evidence()},
    )
    job = evidence_mod.put_job(table, "flash", benchmark="b1")
    grade = evidence_mod.grade_of(job, "flash")
    done = await call(server, "record_bench_grades", {"benchmark_id": "b1", "grades": [grade]})
    assert done["counts"] == {"recorded": 1}
    again = await call(server, "record_bench_grades", {"benchmark_id": "b1", "grades": [grade]})
    assert again["counts"] == {"unchanged": 1}
    text = await refused(
        server,
        "record_bench_grades",
        {
            "benchmark_id": "b1",
            "grades": [evidence_mod.grade_of(job, "flash", "failed")],
            "regrade": True,
        },
    )
    assert "justification" in text


# --------------------------------------------------------------------------- #
# Suite versions
# --------------------------------------------------------------------------- #


async def test_a_suite_version_is_launched_preflighted_and_dispatched(server, app, updraft):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        made = await client.post("/api/v1/suites", json={"suite_id": "core", "bench": "pilot"})
        assert made.status_code == 201
    launched = await call(
        server,
        "launch_bench_suite",
        {"suite_id": "core", "workflow": "build", "teams": ["a", "routed"]},
    )
    benchmark_id = launched["benchmark_id"]
    assert launched["suite"]["revision"] == 1 and "preflight_bench" in launched["next"]
    assert launched["teams"] == ["a", "routed"] and launched["actor"] == "allen"
    assert runs_sent(updraft) == []

    checked = await call(server, "preflight_bench", {"benchmark_id": benchmark_id})
    assert checked["cells"]["to_send"] == 4
    ran = await call(server, "dispatch_bench", {"benchmark_id": benchmark_id})
    assert (len(ran["sent"]), ran["remaining"]) == (4, 0)
    assert len(runs_sent(updraft)) == 2 and len(cells_sent(updraft)) == 4

    named = await call(
        server,
        "launch_bench_suite",
        {
            "suite_id": "core",
            "revision": 1,
            "workflow": "build",
            "teams": ["a"],
            "actor": "allen",
            "benchmark_id": "run-d",
            "trials": 2,
        },
    )
    assert named["benchmark_id"] == "run-d" and named["trials"] == 2
