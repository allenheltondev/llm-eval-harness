"""Bench tools that build, validate, preflight and dispatch benchmarks (#134).

The tools call the real ``/benches`` and ``/suites`` routes in-process, on a fake table
and a fake Updraft: the safety rules under test are the routes' own (the preflight's
``plan`` and ``acknowledge``, passes that never send a cell twice), reached through MCP.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from mcp.server.fastmcp.exceptions import ToolError as SdkToolError

from nimbus.config import Settings
from nimbus.mcpserver import server as server_module
from nimbus.mcpserver.backend import InProcessBackend, error_message
from nimbus.mcpserver.grant import local_grant
from nimbus.mcpserver.server import ServerDeps, build_server
from nimbus.mcpserver.shared import READ, WRITE, ToolError
from nimbus.mcpserver.tools import bench_dispatch
from nimbus.routers import benches
from tests.fake_mcp_backend import FakeBackend
from tests.fake_table import FakeTable
from tests.test_benches import HIDDEN, VAL, FakeUpdraft
from tests.test_suites import make_app, stored_bench, verified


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
    fake.catalog = verified()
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


def jobs_sent(updraft: FakeUpdraft) -> list[dict[str, Any]]:
    return [
        json.loads(r.content)
        for r in updraft.requests
        if r.method == "POST" and r.url.path.endswith("/api/benchmark/jobs")
    ]


async def build(server, cases: int = 1, arms: int = 1) -> None:
    await call(server, "create_bench", {"run_id": "b1", "workflow": "build", "judge": "judge"})
    for agent in ("flash", "sonnet")[:arms]:
        await call(server, "add_bench_arm", {"run_id": "b1", "name": agent, "agent": agent})
    batch = [{"id": f"c{i}", "issue": 17} for i in range(cases)]
    await call(server, "add_bench_cases", {"run_id": "b1", "cases": batch})


# --------------------------------------------------------------------------- #
# The tools and their scopes
# --------------------------------------------------------------------------- #


def test_every_tool_is_bench_write_but_the_preflight():
    catalog = build_server(local_grant(), ServerDeps(Settings(), FakeBackend(), "cid"))
    tools = {t.name: t for t in catalog.list_tools() if t.name != "whoami"}
    assert set(tools) == {
        "create_bench",
        "add_bench_arm",
        "add_bench_cases",
        "validate_bench_case",
        "refresh_bench_case_validation",
        "preflight_bench",
        "dispatch_bench",
        "launch_bench_suite",
        "dispatch_bench_suite",
    }
    assert tools.pop("preflight_bench").annotations == READ
    assert all(tool.annotations == WRITE for tool in tools.values())
    assert {catalog.areas[name] for name in tools} == {"bench"}
    schema = tools["dispatch_bench"].inputSchema
    assert set(schema["required"]) == {"run_id", "plan"}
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
    await build(server, cases=2)
    case = {"id": "hid", "issue": 17, "hidden_tests": HIDDEN, "tags": ["ui"]}
    added = await call(server, "add_bench_cases", {"run_id": "b1", "cases": [case]})
    assert added["added"] == ["hid"]
    assert added["bench"]["cases"][-1]["hidden_tests"]["sha"]

    checked = await call(server, "preflight_bench", {"run_id": "b1"})
    assert checked["cells"]["to_send"] == 3 and checked["warnings"] and checked["acknowledge"]
    assert jobs_sent(updraft) == []

    ran = await call(
        server,
        "dispatch_bench",
        {"run_id": "b1", "plan": checked["plan"], "acknowledge": checked["acknowledge"]},
    )
    assert ran["pass"].startswith("mcp-") and ran["plan"] == checked["plan"]
    assert (len(ran["sent"]), ran["remaining"], ran["total"], ran["done"]) == (3, 0, 3, True)
    assert "next" not in ran and ran["calls"] == 1
    assert len(jobs_sent(updraft)) == 3


async def test_a_dispatch_without_a_plan_is_refused_before_anything_is_sent(server, updraft):
    await build(server)
    with pytest.raises(SdkToolError, match="plan"):
        await server.call_tool("dispatch_bench", {"run_id": "b1"})
    with pytest.raises(SdkToolError, match="plan"):
        await server.call_tool("dispatch_bench", {"run_id": "b1", "plan": ""})
    assert jobs_sent(updraft) == []


async def test_a_stale_plan_is_refused_with_what_to_do(server, updraft):
    await build(server)
    checked = await call(server, "preflight_bench", {"run_id": "b1"})
    await call(server, "add_bench_arm", {"run_id": "b1", "name": "sonnet", "agent": "sonnet"})
    message = await refused(
        server,
        "dispatch_bench",
        {"run_id": "b1", "plan": checked["plan"], "acknowledge": checked["acknowledge"]},
    )
    assert "changed since its preflight" in message
    assert jobs_sent(updraft) == []
    tool = {t.name: t for t in server.list_tools()}["dispatch_bench"]
    assert "call preflight_bench again" in tool.description


async def test_unacknowledged_warnings_are_refused_until_acknowledged(server, updraft):
    await build(server)
    checked = await call(server, "preflight_bench", {"run_id": "b1"})
    plan = checked["plan"]
    for acknowledge in (None, "0" * 16):
        arguments = {"run_id": "b1", "plan": plan}
        if acknowledge:
            arguments["acknowledge"] = acknowledge
        message = await refused(server, "dispatch_bench", arguments)
        assert "Review the preflight's warnings" in message
    assert jobs_sent(updraft) == []
    tool = {t.name: t for t in server.list_tools()}["preflight_bench"]
    assert "acknowledge" in tool.description and "cost" in tool.description
    ran = await call(
        server,
        "dispatch_bench",
        {"run_id": "b1", "plan": plan, "acknowledge": checked["acknowledge"]},
    )
    assert len(ran["sent"]) == 1


async def test_a_budget_spent_mid_run_resumes_with_the_same_pass_and_never_resends(
    server, updraft, clock
):
    await build(server, cases=6, arms=2)
    handler = updraft.handler

    def slow(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            clock.now += 8.0  # each dispatch takes 8 seconds
        return handler(request)

    updraft.handler = slow
    checked = await call(server, "preflight_bench", {"run_id": "b1"})
    first = await call(
        server,
        "dispatch_bench",
        {"run_id": "b1", "plan": checked["plan"], "acknowledge": checked["acknowledge"]},
    )
    assert first["remaining"] > 0 and not first["done"] and first["calls"] == 1
    # The continuation names the argument the tool takes, set to the returned pass.
    assert f"pass_id {first['pass']!r} (this result's pass)" in first["next"]

    results = [first]
    while results[-1]["remaining"]:
        results.append(
            await call(
                server,
                "dispatch_bench",
                {"run_id": "b1", "plan": checked["plan"], "pass_id": first["pass"]},
            )
        )
    assert len(results) > 2
    sent = [(c["case_id"], c["arm"]) for r in results for c in r["sent"]]
    assert len(sent) == len(set(sent)) == 12
    keys = [(j["benchmark"]["caseId"], j["benchmark"]["arm"]) for j in jobs_sent(updraft)]
    assert sorted(keys) == sorted(sent)

    # A finished pass, repeated, sends nothing; so does a fresh pass (cleared by a fresh
    # preflight: with nothing left to send, its warnings are not the first one's).
    fresh = await call(server, "preflight_bench", {"run_id": "b1"})
    assert fresh["cells"]["to_send"] == 0
    for again in ({"pass_id": first["pass"]}, {"acknowledge": fresh["acknowledge"]}):
        repeat = await call(
            server, "dispatch_bench", {"run_id": "b1", "plan": checked["plan"], **again}
        )
        assert (repeat["sent"], repeat["remaining"], repeat["done"]) == ([], 0, True)
    assert len(jobs_sent(updraft)) == 12


async def test_the_tool_keeps_calling_while_it_has_time(server, updraft, monkeypatch):
    monkeypatch.setattr(benches, "run_bench", _small_batches(benches.run_bench))
    await build(server, cases=5)
    checked = await call(server, "preflight_bench", {"run_id": "b1"})
    ran = await call(
        server,
        "dispatch_bench",
        {"run_id": "b1", "plan": checked["plan"], "acknowledge": checked["acknowledge"]},
    )
    assert (ran["calls"], len(ran["sent"]), ran["remaining"]) == (3, 5, 0)


def _small_batches(run_bench):
    def run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return run_bench(*args, batch=2, **kwargs)

    return run


async def test_an_idempotency_key_continues_the_same_pass(server, updraft):
    await build(server)
    checked = await call(server, "preflight_bench", {"run_id": "b1"})
    arguments = {
        "run_id": "b1",
        "plan": checked["plan"],
        "acknowledge": checked["acknowledge"],
        "idempotency_key": "retry-me-0001",
    }
    first = await call(server, "dispatch_bench", arguments)
    second = await call(server, "dispatch_bench", arguments)
    assert first["pass"] == second["pass"] and len(first["sent"]) == 1
    assert second["sent"] == [] and len(jobs_sent(updraft)) == 1


async def test_updraft_refusing_a_cell_is_listed_and_retried_by_a_new_pass(server, updraft):
    await build(server)
    updraft.answers.append(httpx.Response(409, json={"disposition": "issue_not_labeled"}))
    checked = await call(server, "preflight_bench", {"run_id": "b1"})
    arguments = {"run_id": "b1", "plan": checked["plan"], "acknowledge": checked["acknowledge"]}
    first = await call(server, "dispatch_bench", arguments)
    assert first["refused"][0]["status"] == 409
    assert first["refused"][0]["disposition"] == "issue_not_labeled"
    assert "without pass_id" in first["next"]
    assert "without idempotency_key or with a new one" in first["next"]
    same_pass = await call(server, "dispatch_bench", {**arguments, "pass_id": first["pass"]})
    assert same_pass["sent"] == [] and len(jobs_sent(updraft)) == 1
    checked = await call(server, "preflight_bench", {"run_id": "b1"})
    retried = await call(
        server,
        "dispatch_bench",
        {"run_id": "b1", "plan": checked["plan"], "acknowledge": checked["acknowledge"]},
    )
    assert len(retried["sent"]) == 1 and len(jobs_sent(updraft)) == 2


async def test_retrying_refused_cells_follows_the_next_instructions_with_a_key(server, updraft):
    """The trap the instructions steer around: the same idempotency_key names the finished
    pass, so reusing it sends nothing; a new pass (a new key) retries the refused cell."""
    await build(server)
    updraft.answers.append(httpx.Response(409, json={"disposition": "issue_not_labeled"}))
    checked = await call(server, "preflight_bench", {"run_id": "b1"})
    arguments = {"run_id": "b1", "plan": checked["plan"], "acknowledge": checked["acknowledge"]}
    first = await call(server, "dispatch_bench", {**arguments, "idempotency_key": "attempt-0001"})
    assert len(first["refused"]) == 1 and first["done"]
    assert "Do not reuse this call's idempotency_key" in first["next"]

    reused = await call(server, "dispatch_bench", {**arguments, "idempotency_key": "attempt-0001"})
    assert reused["pass"] == first["pass"] and reused["sent"] == []
    assert len(jobs_sent(updraft)) == 1

    checked = await call(server, "preflight_bench", {"run_id": "b1"})
    rotated = await call(
        server,
        "dispatch_bench",
        {
            "run_id": "b1",
            "plan": checked["plan"],
            "acknowledge": checked["acknowledge"],
            "idempotency_key": "attempt-0002",
        },
    )
    assert rotated["pass"] != first["pass"] and len(rotated["sent"]) == 1
    assert len(jobs_sent(updraft)) == 2


def test_both_dispatch_tools_name_the_arguments_their_answers_ask_for():
    tools = {
        t.name: t
        for t in build_server(
            local_grant(), ServerDeps(Settings(), FakeBackend(), "cid")
        ).list_tools()
    }
    for name in ("dispatch_bench", "dispatch_bench_suite"):
        assert "pass_id" in tools[name].inputSchema["properties"]
        assert "pass_id set to the" in tools[name].description, name
        assert "retry refused cells" in tools[name].description, name


@pytest.mark.parametrize(
    ("answer", "says"),
    [
        (httpx.Response(401, json={}), "rejected the API key"),
        (httpx.Response(403, json={}), "lacks the"),
        (
            httpx.Response(403, json={"disposition": "installation_not_enabled"}),
            "not enabled for benchmarks",
        ),
    ],
)
async def test_updraft_rejecting_the_key_is_a_readable_error(server, updraft, answer, says):
    await build(server)
    checked = await call(server, "preflight_bench", {"run_id": "b1"})
    updraft.answers.append(answer)
    message = await refused(
        server,
        "dispatch_bench",
        {"run_id": "b1", "plan": checked["plan"], "acknowledge": checked["acknowledge"]},
    )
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
        {"run_id": "b1", "sent": [{"case_id": "c"}], "refused": [], "remaining": 3, "total": 4},
        ToolError("The benchmark changed since its preflight was confirmed; check it again"),
    ]

    def route(call):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    backend = FakeBackend().on("POST", "/api/v1/benches/b1/dispatch", route)
    message = await refused(fake_server(backend), "dispatch_bench", {"run_id": "b1", "plan": "p"})
    assert "changed since its preflight" in message
    assert "1 cells were sent and 0 refused in pass mcp-" in message


async def test_a_call_that_makes_no_progress_is_not_repeated(clock):
    stuck = {"run_id": "b1", "sent": [], "refused": [], "remaining": 4, "total": 4}
    backend = FakeBackend().on("POST", "/api/v1/benches/b1/dispatch", stuck)
    ran = await call(
        fake_server(backend), "dispatch_bench", {"run_id": "b1", "plan": "p", "pass_id": "p-1"}
    )
    assert ran["calls"] == 1 and ran["pass"] == "p-1" and "4 cells remain" in ran["next"]
    assert backend.calls[0].json == {"plan": "p", "pass": "p-1"}


async def test_ids_never_leave_their_path_segment(clock):
    backend = FakeBackend().on("POST", "/api/v1/benches/..%2Fsuites/preflight", {"ok": True})
    assert await call(fake_server(backend), "preflight_bench", {"run_id": "../suites"}) == {
        "ok": True
    }


async def test_a_refused_case_keeps_the_ones_before_it(server):
    await call(server, "create_bench", {"run_id": "b1", "workflow": "build"})
    cases = [{"id": "ok", "issue": 17}, {"id": "bad", "issue": 17, "base_sha": "nope"}]
    message = await refused(server, "add_bench_cases", {"run_id": "b1", "cases": cases})
    assert message.startswith("Case bad was refused: base_sha must be a full commit SHA")
    assert "Added ok; fix that case" in message
    first = await refused(server, "add_bench_cases", {"run_id": "b1", "cases": cases[1:]})
    assert "Nothing was added; " in first


# --------------------------------------------------------------------------- #
# Validating a case
# --------------------------------------------------------------------------- #


async def test_a_case_is_validated_and_refreshed(server, updraft):
    await call(server, "create_bench", {"run_id": "b1", "workflow": "build"})
    case = {"id": "hid", "issue": 17, "hidden_tests": HIDDEN}
    await call(server, "add_bench_cases", {"run_id": "b1", "cases": [case]})
    asked = await call(
        server,
        "validate_bench_case",
        {"run_id": "b1", "case_id": "hid", "base": "main", "reference": "fix"},
    )
    assert asked["cases"][0]["validation"]["id"] == VAL
    sent = json.loads(updraft.requests[-1].content)
    assert (sent["base"], sent["reference"]) == ("main", "fix")
    updraft.validation = {"state": "pending", "base": "b" * 40, "reference": "c" * 40}
    refreshed = await call(
        server, "refresh_bench_case_validation", {"run_id": "b1", "case_id": "hid"}
    )
    assert refreshed["cases"][0]["validation"]["base"] == "b" * 40

    updraft.answers.append(httpx.Response(409, json={"disposition": "commit_not_found"}))
    message = await refused(
        server,
        "validate_bench_case",
        {"run_id": "b1", "case_id": "hid", "base": "main", "reference": "nope"},
    )
    assert "isn't a branch, tag or commit" in message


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
        {"suite_id": "core", "workflow": "build", "judge": "judge", "arms": {"a": "flash"}},
    )
    run_id = launched["run_id"]
    assert launched["suite"]["revision"] == 1 and "preflight_bench" in launched["next"]
    assert jobs_sent(updraft) == []

    checked = await call(server, "preflight_bench", {"run_id": run_id})
    unacknowledged = await refused(
        server, "dispatch_bench_suite", {"run_id": run_id, "plan": checked["plan"]}
    )
    assert "Review the preflight's warnings" in unacknowledged
    ran = await call(
        server,
        "dispatch_bench_suite",
        {"run_id": run_id, "plan": checked["plan"], "acknowledge": checked["acknowledge"]},
    )
    assert (len(ran["sent"]), ran["remaining"]) == (2, 0)
    assert "task_unverified" in ran

    # An issue retitled since capture: refused, or dispatched on record when accepted.
    retitled = verified()
    retitled["issues"][0]["title"] = "Renamed"
    updraft.catalog = retitled
    drift = await refused(
        server,
        "dispatch_bench_suite",
        {"run_id": run_id, "plan": checked["plan"], "acknowledge": checked["acknowledge"]},
    )
    assert "accept_issue_drift" in drift
    # With every cell sent, the preflight's warnings are another set: acknowledged afresh.
    rechecked = await call(server, "preflight_bench", {"run_id": run_id})
    assert rechecked["plan"] == checked["plan"]
    again = {"run_id": run_id, "plan": rechecked["plan"], "acknowledge": rechecked["acknowledge"]}
    accepted = await call(server, "dispatch_bench_suite", {**again, "accept_issue_drift": True})
    assert accepted["sent"] == [] and accepted["done"]
    assert len(jobs_sent(updraft)) == 2

    drifted = await refused(
        server,
        "launch_bench_suite",
        {"suite_id": "core", "revision": 1, "workflow": "build", "arms": {"a": "flash"}},
    )
    assert "issue" in drifted.lower()
    launched = await call(
        server,
        "launch_bench_suite",
        {
            "suite_id": "core",
            "revision": 1,
            "workflow": "build",
            "arms": {"a": "flash"},
            "run_id": "run-d",
            "trials": 1,
            "accept_issue_drift": True,
        },
    )
    assert launched["run_id"] == "run-d" and launched["issue_drift"]
