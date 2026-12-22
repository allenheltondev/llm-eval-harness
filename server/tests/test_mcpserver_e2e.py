"""The MCP server end to end (#136): what an assistant does, through the real app.

The official MCP client connects over Streamable HTTP to ``/api/v1/mcp`` on the full
app (``create_app``), with auth on and real keys minted into a key store. Only the
outside world is faked: the deployed table, Updraft and the user pool. A bench is
built, preflighted and dispatched with a ``bench:write`` key, then followed through
``whats_running`` and its report; a read-only key sees the same bench but can neither
see nor call a tool that spends; a revoked key is refused.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from nimbus.agentjobs import updraft_key
from nimbus.agentjobs.benches import BenchStore
from nimbus.agentjobs.store import AgentJobStore
from nimbus.agentjobs.suites import SuiteStore
from nimbus.agentjobs.updraft_key import StoredKey
from nimbus.evals import cloud as evals_cloud
from nimbus.evals.ddb_reader import EvalTable
from nimbus.main import MCP_PATH, create_app
from nimbus.mcpserver import providers
from nimbus.mcpserver.grant import KeyUser
from nimbus.mcpserver.key_store import MemoryKeyStore
from nimbus.mcpserver.keys import StoreKeyVerifier, mint_key, revoke_key
from nimbus.routers import agent_jobs, benches, suites
from nimbus.tenants import InstallationClaims
from tests.fake_table import FakeTable
from tests.test_auth import CLIENT_ID, POOL_ID, REGION
from tests.test_benches import FakeUpdraft
from tests.test_suites import titled
from tests.test_tenants import issued

USER = KeyUser(sub="8c1f4e2a-0b7d-4e55-9a31-2f6d0c9b7e14", username="ada", email="ada@example.com")
SPENDING = {"dispatch_bench"}


class Directory:
    """The user pool: Ada may use this stack until she is removed from its group."""

    def __init__(self) -> None:
        self.members = {"ada"}

    def may_use_stack(self, username: str) -> bool:
        return username in self.members


@pytest.fixture
def stack(monkeypatch) -> dict[str, Any]:
    """A deployed stack's settings, with its table, Updraft and user pool faked."""
    monkeypatch.setenv("NIMBUS_AWS_REGION", REGION)
    monkeypatch.setenv("NIMBUS_AUTH_USER_POOL_ID", POOL_ID)
    monkeypatch.setenv("NIMBUS_AUTH_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("NIMBUS_EVAL_TABLE", "nimbus-table")
    monkeypatch.setenv("NIMBUS_UPDRAFT_URL", "https://updraft.example.com")

    keys, directory = MemoryKeyStore(), Directory()
    monkeypatch.setattr(providers, "get_key_verifier", lambda settings: StoreKeyVerifier(keys))
    monkeypatch.setattr(providers, "get_user_directory", lambda settings: directory)

    table, updraft = FakeTable(), FakeUpdraft()
    # The user's own Updraft key, of an installation that is theirs.
    InstallationClaims(table).claim("1", USER.sub)
    own = StoredKey(issued("1"), "secret")
    monkeypatch.setattr(
        updraft_key, "current_key", lambda _, tenant: own if tenant == USER.sub else None
    )
    updraft.catalog = titled()
    monkeypatch.setattr("nimbus.evals.ddb_reader.build_table", lambda name, region: table)
    yield {"keys": keys, "directory": directory, "table": table, "updraft": updraft}


@pytest.fixture
def app(stack) -> FastAPI:
    """The real app; only its stores and its Updraft client point at the fakes."""
    application = create_app()
    table, updraft = stack["table"], stack["updraft"]
    overrides = application.dependency_overrides
    overrides[benches.get_bench_store] = lambda: BenchStore(table)
    overrides[benches.get_updraft] = updraft.client
    overrides[suites.get_suite_store] = lambda: SuiteStore(table)
    overrides[suites.get_optional_updraft] = updraft.client
    overrides[agent_jobs.get_agent_job_store] = lambda: AgentJobStore(table)
    overrides[agent_jobs.get_optional_bench_store] = lambda: BenchStore(table)
    overrides[evals_cloud.get_eval_table] = lambda: EvalTable(table)
    return application


@asynccontextmanager
async def session(app: FastAPI, key: str) -> AsyncIterator[ClientSession]:
    """What `claude mcp add --transport http ... --header 'Authorization: Bearer ...'` does."""
    http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers={"authorization": f"Bearer {key}"},
    )
    async with (
        http,
        streamable_http_client(f"http://testserver{MCP_PATH}", http_client=http) as (
            read,
            write,
            _,
        ),
        ClientSession(read, write) as client,
    ):
        await client.initialize()
        yield client


async def call(client: ClientSession, name: str, arguments: dict | None = None) -> dict:
    result = await client.call_tool(name, arguments or {})
    assert not result.isError, result.content[0].text
    return result.structuredContent


def jobs_sent(updraft: FakeUpdraft) -> int:
    """Cells sent: each team of each team run."""
    return sum(
        len(json.loads(r.content)["teams"])
        for r in updraft.requests
        if r.method == "POST" and r.url.path.endswith("/api/team-runs")
    )


async def test_an_assistant_builds_preflights_dispatches_and_follows_a_bench(app, stack):
    writer = mint_key(stack["keys"], label="laptop claude", scopes=["all:write"], user=USER)
    reader = mint_key(stack["keys"], label="phone claude", scopes=["all:read"], user=USER)

    async with session(app, writer.key) as client:
        me = await call(client, "whoami")
        assert me["label"] == "laptop claude"
        assert "bench:write" in me["scopes"]
        names = {tool.name for tool in (await client.list_tools()).tools}
        assert names >= SPENDING

        await call(client, "create_bench", {"benchmark_id": "e2e", "workflow": "build"})
        for team in ("flash", "sonnet"):
            await call(client, "add_bench_team", {"benchmark_id": "e2e", "name": team})
        await call(
            client,
            "add_bench_tasks",
            {"benchmark_id": "e2e", "tasks": [{"id": "t0", "issue": 17}]},
        )

        preflight = await call(client, "preflight_bench", {"benchmark_id": "e2e"})
        assert preflight["cells"]["to_send"] == 2
        assert jobs_sent(stack["updraft"]) == 0, "a preflight dispatches nothing"

        sent = await call(client, "dispatch_bench", {"benchmark_id": "e2e"})
        assert sent["remaining"] == 0
        assert jobs_sent(stack["updraft"]) == 2, "one cell per team, each sent once"

        again = await call(
            client, "dispatch_bench", {"benchmark_id": "e2e", "pass_id": sent["pass"]}
        )
        assert again["remaining"] == 0
        assert jobs_sent(stack["updraft"]) == 2, "repeating a finished pass sends nothing"

        running = await call(client, "whats_running")
        assert running["skipped"] == []
        assert [r["benchmark_id"] for r in running["benchmarks"]["in_progress"]] == ["e2e"]
        report = await call(client, "get_bench_report", {"benchmark_id": "e2e"})
        assert report["type"] == "benchmark_report"

    async with session(app, reader.key) as client:
        names = {tool.name for tool in (await client.list_tools()).tools}
        assert not names & SPENDING, "a read key never sees a tool that spends"
        assert {"preflight_bench", "get_bench", "whats_running"} <= names
        bench = await call(client, "get_bench", {"benchmark_id": "e2e"})
        assert bench["benchmark_id"] == "e2e"
        refused = await client.call_tool("dispatch_bench", {"benchmark_id": "e2e"})
        assert refused.isError
    assert jobs_sent(stack["updraft"]) == 2


async def test_revoking_a_key_or_removing_its_user_cuts_the_assistant_off(app, stack):
    minted = mint_key(stack["keys"], label="laptop claude", scopes=["all:read"], user=USER)
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    headers = {
        "authorization": f"Bearer {minted.key}",
        "accept": "application/json, text/event-stream",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        assert (await http.post(MCP_PATH, json=message, headers=headers)).status_code == 200

        stack["directory"].members.clear()
        assert (await http.post(MCP_PATH, json=message, headers=headers)).status_code == 403

        stack["directory"].members.add("ada")
        revoke_key(stack["keys"], minted.record.id)
        refused = await http.post(MCP_PATH, json=message, headers=headers)
        assert refused.status_code == 401
        assert refused.headers["www-authenticate"] == "Bearer"
