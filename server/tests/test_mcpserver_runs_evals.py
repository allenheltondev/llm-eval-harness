"""Run and evaluation tools (#135), end to end against the real app.

The tools call the API's own routes in-process, so these tests run the whole app
with ``NIMBUS_FAKE_MODEL`` (a fake model and a fake judge, no network, no spend) and a
SQLite history in the test's directory. Arguments the tools only pass through are
checked against :class:`tests.fake_mcp_backend.FakeBackend`.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from mcp.server.fastmcp.exceptions import ToolError as SdkToolError

from nimbus.config import Settings
from nimbus.engine.fake_model import FakeModel, Text
from nimbus.evals import engine as evals_engine
from nimbus.evals import jobs as evals_jobs
from nimbus.main import MCP_PATH, create_app
from nimbus.mcpserver.backend import InProcessBackend
from nimbus.mcpserver.grant import local_grant
from nimbus.mcpserver.server import NimbusServer, ServerDeps, build_server
from nimbus.mcpserver.tools import runs as runs_tools
from nimbus.routers import runs as runs_router
from nimbus.store import db
from tests.fake_mcp_backend import FakeBackend

MODEL = "amazon.nova-lite-v1:0"
HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}

#: How long a test waits for a background evaluation, in wall-clock seconds.
TERMINAL_TIMEOUT_SECONDS = 10.0


@pytest.fixture(autouse=True)
def fake_models(monkeypatch, tmp_path):
    """Fake model and judge, SQLite history here, the local lane on."""
    monkeypatch.setenv("NIMBUS_FAKE_MODEL", "1")
    monkeypatch.setenv("NIMBUS_DB_PATH", str(tmp_path / "mcp.db"))
    monkeypatch.setenv("NIMBUS_HISTORY_BACKEND", "sqlite")
    monkeypatch.setenv("NIMBUS_LOCAL_EVALS", "on")
    monkeypatch.setattr(evals_engine, "RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    db.init_db(str(tmp_path / "mcp.db"))
    evals_jobs.clear()
    yield
    evals_jobs.clear()


@pytest.fixture
def app() -> FastAPI:
    return create_app()


@pytest.fixture
def server(app: FastAPI) -> NimbusServer:
    grant = local_grant()
    return build_server(grant, ServerDeps(Settings(), InProcessBackend(app, grant, "cid"), "cid"))


async def call(server: NimbusServer, name: str, arguments: dict[str, Any] | None = None) -> Any:
    result = await server.call_tool(name, arguments or {})
    assert not result.isError, result.content[0].text
    return result.structuredContent


async def call_error(server: NimbusServer, name: str, arguments: dict[str, Any]) -> str:
    result = await server.call_tool(name, arguments)
    assert result.isError
    return result.content[0].text


async def poll(server: NimbusServer, evaluation_id: str, **gate: Any) -> dict[str, Any]:
    """get_evaluation until it says finished, as an assistant would."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TERMINAL_TIMEOUT_SECONDS
    while True:
        answer = await call(server, "get_evaluation", {"evaluation_id": evaluation_id, **gate})
        if answer["finished"]:
            return answer
        assert "call get_evaluation again" in answer["next"]
        assert "gate" not in answer
        if loop.time() > deadline:
            raise AssertionError("evaluation never finished")
        await asyncio.sleep(0.01)


def suite_case(case_id: str, **extra: Any) -> dict[str, Any]:
    return {"id": case_id, "input": f"Question {case_id}?", **extra}


# -- models, toolsets, runs ------------------------------------------------------ #


async def test_list_toolsets_is_get_tools(server):
    body = await call(server, "list_toolsets")
    names = [toolset["name"] for toolset in body["toolsets"]]
    assert "fraud-detection" in names


async def test_list_models_is_get_models():
    backend = FakeBackend().on("GET", "/api/v1/models", {"models": [], "providers": {}})
    grant = local_grant()
    server = build_server(grant, ServerDeps(Settings(), backend, "cid"))
    assert await call(server, "list_models") == {"models": [], "providers": {}}


async def test_start_run_returns_the_finished_run(server):
    run = await call(
        server,
        "start_run",
        {"model_id": MODEL, "user_prompt": "Hello there", "system_prompt": "Be brief."},
    )
    assert run["status"] == "completed"
    assert run["model_id"] == MODEL
    assert run["output"].startswith("[fake-model]")
    assert run["config"]["stream"] is False


async def test_start_run_sends_only_what_was_given():
    backend = FakeBackend().on("POST", "/api/v1/runs", lambda call: {"id": "r1"})
    grant = local_grant()
    server = build_server(grant, ServerDeps(Settings(), backend, "cid"))
    await call(
        server,
        "start_run",
        {
            "model_id": "gpt-4o",
            "user_prompt": "hi",
            "provider": "openai",
            "max_tokens": 200,
            "temperature": 0.2,
            "toolset": "fraud-detection",
            "mcp_servers": ["m1"],
            "max_tool_iterations": 3,
        },
    )
    assert backend.calls[0].json == {
        "model_id": "gpt-4o",
        "user_prompt": "hi",
        "provider": "openai",
        "inference": {"max_tokens": 200, "temperature": 0.2},
        "toolset": "fraud-detection",
        "mcp_servers": ["m1"],
        "max_tool_iterations": 3,
        "stream": False,
    }


async def test_start_run_shows_the_routes_refusal(server):
    message = await call_error(
        server, "start_run", {"model_id": MODEL, "user_prompt": "hi", "toolset": "nope"}
    )
    assert "Unknown toolset 'nope'" in message


async def test_a_run_past_the_budget_is_stopped_and_recorded_as_cancelled(app, server, monkeypatch):
    never = asyncio.Event()

    def slow_model(_request):
        model = FakeModel(script=[Text("partial")])
        inner = model.stream

        def stream(*args, **kwargs):
            async def stalled():
                await never.wait()
                async for event in inner(*args, **kwargs):  # pragma: no cover - never reached
                    yield event

            return stalled()

        model.stream = stream  # type: ignore[method-assign]
        return model

    app.dependency_overrides[runs_router.get_model_factory] = lambda: slow_model
    monkeypatch.setattr(runs_tools, "RUN_BUDGET_SECONDS", 0.2)

    message = await call_error(server, "start_run", {"model_id": MODEL, "user_prompt": "hi"})

    assert "did not finish within 0.2 seconds" in message
    assert "start_evaluation" in message
    backend = InProcessBackend(app, local_grant(), "cid")
    listed = await backend.request("GET", "/api/v1/runs")
    assert [run["status"] for run in listed["items"]] == ["cancelled"]


# -- evaluations ----------------------------------------------------------------- #


async def test_a_suite_is_started_then_polled_to_completion(server):
    suite = {
        "name": "support-basics",
        "run_config": {"model_id": MODEL, "system_prompt": "Be helpful."},
        "cases": [suite_case("one"), suite_case("two", criteria="Must answer.")],
        "rubric": "Answers the question.",
        "readiness": {"max_regression_rate": 0.1},
        "arms": [{"name": "other", "model_id": "amazon.nova-pro-v1:0"}],
    }
    started = await call(server, "start_evaluation", {"suite": suite})

    assert started["status"] == "pending"
    assert started["kind"] == "suite"
    assert started["execution"] == "local"
    assert "get_evaluation" in started["next"]

    finished = await poll(server, started["evaluation_id"])
    assert finished["status"] == "completed"
    assert finished["result"]["metrics"]["pass_rate"] == 1.0
    assert [case["id"] for case in finished["result"]["cases"]] == ["one", "two"]
    assert finished["config"]["rubric"] == "Answers the question."
    assert finished["config"]["readiness"] == {"max_regression_rate": 0.1}
    assert "arms" not in finished["config"]["suite"]
    assert "gate" not in finished


async def test_a_suite_given_as_yaml_text(server):
    text = f"""
name: yaml-suite
run_config:
  model_id: {MODEL}
cases:
  - id: only
    input: Say hi
"""
    started = await call(server, "start_evaluation", {"suite": text})
    finished = await poll(server, started["evaluation_id"], gate=True)
    assert finished["status"] == "completed"
    assert finished["gate"] == {"passed": True, "reasons": [], "failed_cases": []}


async def test_inline_cases_and_a_gate_that_fails(server):
    started = await call(
        server,
        "start_evaluation",
        {
            "name": "inline",
            "run_config": {"model_id": MODEL},
            "cases": [
                suite_case("echoes", judge=False, **{"assert": [{"contains": "fake-model"}]}),
                suite_case("never", judge=False, **{"assert": [{"contains": "not in it"}]}),
            ],
            "repeats": 1,
            "pass_threshold": 0.5,
            "max_cost_usd": None,
        },
    )
    finished = await poll(
        server,
        started["evaluation_id"],
        gate=True,
        fail_on_case_failure=True,
        fail_under=90,
    )

    assert finished["status"] == "completed"
    gate = finished["gate"]
    assert gate["passed"] is False
    assert gate["failed_cases"] == ["never"]
    assert gate["reasons"] == [
        "score 50 is under --fail-under 90",
        "pass rate 50% is under the suite's bar of 100%",
        "1 case(s) did not pass: never",
    ]


async def test_grading_existing_runs(server):
    first = await call(server, "start_run", {"model_id": MODEL, "user_prompt": "One"})
    second = await call(server, "start_run", {"model_id": MODEL, "user_prompt": "Two"})

    started = await call(
        server,
        "start_evaluation",
        {
            "run_ids": [first["id"], second["id"]],
            "rubric": "Same answer both times.",
            "grader": {"model_id": "amazon.nova-pro-v1:0"},
        },
    )
    assert started["kind"] == "grade"
    assert started["run_ids"] == [first["id"], second["id"]]

    finished = await poll(server, started["evaluation_id"], fail_under=50)
    assert finished["status"] == "completed"
    assert finished["result"]["score"] == 95
    assert finished["gate"]["passed"] is True


async def test_grading_an_unknown_run_is_the_routes_404(server):
    message = await call_error(server, "start_evaluation", {"run_ids": ["missing"]})
    assert "missing" in message


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({}, "exactly one of"),
        ({"run_ids": ["r1"], "cases": [suite_case("a")]}, "exactly one of"),
        ({"run_ids": ["r1"], "run_config": {"model_id": MODEL}}, "run_config goes with cases"),
        ({"suite": "cases: [unclosed"}, "not valid YAML"),
        ({"suite": "- a list"}, "suite file's mapping"),
    ],
)
async def test_start_evaluation_refuses_what_it_cannot_send(server, arguments, expected):
    assert expected in await call_error(server, "start_evaluation", arguments)


async def test_the_lane_defaults_to_the_one_this_server_offers(monkeypatch):
    monkeypatch.setenv("NIMBUS_LOCAL_EVALS", "off")
    backend = FakeBackend().on(
        "POST",
        "/api/v1/evaluations",
        lambda call: {"id": "e1", "kind": "grade", "status": "pending"},
    )
    grant = local_grant()
    server = build_server(grant, ServerDeps(Settings(), backend, "cid"))

    started = await call(server, "start_evaluation", {"run_ids": ["r1"], "max_cost_usd": 2})

    assert backend.calls[0].json == {
        "kind": "grade",
        "run_ids": ["r1"],
        "max_cost_usd": 2,
        "execution": "cloud",
    }
    assert started["execution"] == "cloud"
    assert started["run_ids"] == []

    await call(server, "start_evaluation", {"run_ids": ["r1"], "execution": "local"})
    assert backend.calls[1].json["execution"] == "local"


async def test_a_gate_on_an_evaluation_that_did_not_complete_fails():
    backend = FakeBackend().on(
        "GET",
        "/api/v1/evaluations/e1",
        {"id": "e1", "status": "error", "config": {"suite": {"min_pass_rate": 0.5}}},
    )
    grant = local_grant()
    server = build_server(grant, ServerDeps(Settings(), backend, "cid"))

    answer = await call(server, "get_evaluation", {"evaluation_id": "e1", "gate": True})

    assert answer["finished"] is True
    assert answer["gate"] == {
        "passed": False,
        "reasons": ["the evaluation ended error: there is no result to hold to the bar"],
        "failed_cases": [],
    }


async def test_the_suites_own_min_pass_rate_is_the_gate():
    backend = FakeBackend().on(
        "GET",
        "/api/v1/evaluations/e1",
        {
            "id": "e1",
            "status": "completed",
            "config": {"suite": {"min_pass_rate": 0.5}},
            "result": {"metrics": {"pass_rate": 0.5}, "cases": []},
        },
    )
    grant = local_grant()
    server = build_server(grant, ServerDeps(Settings(), backend, "cid"))
    answer = await call(server, "get_evaluation", {"evaluation_id": "e1", "gate": True})
    assert answer["gate"]["passed"] is True


async def test_get_evaluation_refuses_an_id_that_is_not_one(server):
    with pytest.raises(SdkToolError, match="evaluation_id"):
        await server.call_tool("get_evaluation", {"evaluation_id": "../runs"})


async def test_list_and_compare_evaluations(server):
    ids = []
    for model in (MODEL, "amazon.nova-pro-v1:0"):
        suite = {"run_config": {"model_id": model}, "cases": [suite_case("one")]}
        started = await call(server, "start_evaluation", {"suite": suite})
        await poll(server, started["evaluation_id"])
        ids.append(started["evaluation_id"])

    listed = await call(server, "list_evaluations", {"kind": "suite", "limit": 5})
    assert [item["id"] for item in listed["items"]] == list(reversed(ids))

    comparison = await call(server, "compare_evaluations", {"evaluation_ids": ids})
    assert len(comparison["arms"]) == 2

    message = await call_error(
        server, "compare_evaluations", {"evaluation_ids": ids, "baseline": "nobody"}
    )
    assert "nobody" in message


async def test_list_evaluations_passes_its_filters():
    backend = FakeBackend().on("GET", "/api/v1/evaluations", {"items": [], "next_cursor": None})
    grant = local_grant()
    server = build_server(grant, ServerDeps(Settings(), backend, "cid"))
    await call(
        server,
        "list_evaluations",
        {"status": "running", "execution": "cloud", "cursor": "c1"},
    )
    assert backend.calls[0].query == {
        "kind": None,
        "status": "running",
        "tag": None,
        "execution": "cloud",
        "cursor": "c1",
        "limit": 25,
    }


async def test_evaluations_are_started_with_tags_and_listed_by_them(server):
    suite = {
        "name": "tagged",
        "tags": ["nightly"],
        "run_config": {"model_id": MODEL},
        "cases": [suite_case("only")],
    }
    started = await call(
        server, "start_evaluation", {"suite": suite, "tags": ["repo:acme/app", "nightly"]}
    )
    untagged = await call(server, "start_evaluation", {"suite": {**suite, "tags": []}})

    assert started["tags"] == ["repo:acme/app", "nightly"]
    assert untagged["tags"] == []
    await poll(server, started["evaluation_id"])
    await poll(server, untagged["evaluation_id"])
    listed = await call(server, "list_evaluations", {"tags": ["nightly", "repo:acme/app"]})
    assert [item["id"] for item in listed["items"]] == [started["evaluation_id"]]
    assert listed["items"][0]["tags"] == ["repo:acme/app", "nightly"]


# -- through the endpoint -------------------------------------------------------- #


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


async def tools_call(client: httpx.AsyncClient, name: str, arguments: dict) -> dict:
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    response = await client.post(MCP_PATH, json=message, headers=HEADERS)
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["isError"] is False, result
    return result["structuredContent"]


async def test_an_evaluation_started_over_mcp_outlives_the_request(client):
    """The local lane's background task is not tied to the MCP request that started it."""
    suite = {"run_config": {"model_id": MODEL}, "cases": [suite_case("one")]}
    started = await tools_call(client, "start_evaluation", {"suite": suite})

    loop = asyncio.get_running_loop()
    deadline = loop.time() + TERMINAL_TIMEOUT_SECONDS
    while True:
        answer = await tools_call(
            client, "get_evaluation", {"evaluation_id": started["evaluation_id"]}
        )
        if answer["finished"]:
            break
        assert loop.time() < deadline, "evaluation never finished"
        await asyncio.sleep(0.01)
    assert answer["status"] == "completed"


def test_start_run_budget_is_under_the_request_limit():
    assert 0 < runs_tools.RUN_BUDGET_SECONDS < 30
