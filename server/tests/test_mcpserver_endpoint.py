"""The MCP endpoint (nimbus.mcpserver.endpoint, #129): stateless Streamable HTTP at
``/api/v1/mcp``, keys checked on every request, browser origins refused."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from nimbus.main import MCP_PATH
from nimbus.mcpserver import providers
from nimbus.mcpserver import server as server_module
from nimbus.mcpserver.grant import Grant, KeyUser
from nimbus.mcpserver.shared import READ, ToolError
from tests.test_auth import CLIENT_ID, POOL_ID, REGION

HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
USER = KeyUser(sub="sub-1", username="ada", email="ada@example.com")
KEY = "nimbusmcp_k1.secret"
GRANT = Grant(
    key_id="k1",
    label="laptop",
    scopes=("runs:read",),
    user=USER,
    expires_at="2027-01-01T00:00:00Z",
)


def rpc(method: str, params: dict | None = None, id: int | None = 1) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        message["params"] = params
    if id is not None:
        message["id"] = id
    return message


def initialize(version: str) -> dict[str, Any]:
    return rpc(
        "initialize",
        {
            "protocolVersion": version,
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "1"},
        },
    )


async def post(client: httpx.AsyncClient, message: dict, **headers: str) -> httpx.Response:
    return await client.post(MCP_PATH, json=message, headers={**HEADERS, **headers})


async def call_tool(client, name: str, arguments: dict | None = None, **headers: str) -> dict:
    response = await post(
        client, rpc("tools/call", {"name": name, "arguments": arguments or {}}), **headers
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]


# -- auth off: local ------------------------------------------------------------- #


@pytest.mark.parametrize("version", ["2024-11-05", "2025-06-18", "2025-11-25"])
async def test_initialize_answers_with_the_instructions(client, version):
    response = await post(client, initialize(version))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    result = response.json()["result"]
    assert result["protocolVersion"] == version
    assert result["serverInfo"]["name"] == "nimbus"
    assert "whats_running" in result["instructions"]
    assert "tools" in result["capabilities"]


async def test_a_client_may_skip_initialize(client):
    """Stateless: every request is a fresh server already initialized."""
    response = await post(client, rpc("tools/list"))
    assert response.status_code == 200
    names = [tool["name"] for tool in response.json()["result"]["tools"]]
    assert "whoami" in names


async def test_a_notification_is_accepted_without_an_answer(client):
    response = await post(client, rpc("notifications/initialized", id=None))
    assert response.status_code == 202


async def test_whoami_locally(client):
    result = await call_tool(client, "whoami")
    assert result["isError"] is False
    assert result["structuredContent"]["label"] == "local"
    assert "local, unauthenticated" in result["content"][0]["text"]


async def test_the_sdk_client_connects_and_calls_whoami(app: FastAPI):
    """What `claude mcp add --transport http` does, through the official client."""

    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")
    async with (
        http,
        streamable_http_client(f"http://testserver{MCP_PATH}", http_client=http) as (
            read,
            write,
            _,
        ),
        ClientSession(read, write) as session,
    ):
        init = await session.initialize()
        assert init.serverInfo.name == "nimbus"
        tools = await session.list_tools()
        assert "whoami" in [tool.name for tool in tools.tools]
        result = await session.call_tool("whoami", {})
        assert result.structuredContent["label"] == "local"


@pytest.fixture
def failing_tools(monkeypatch):
    """An area whose tools fail: one as expected, one as a bug, one through a route."""

    def register(registrar, ctx):
        def refuse() -> dict:
            raise ToolError("Bench b-1 is already running; call whats_running.")

        def crash() -> dict:
            raise RuntimeError("Traceback material: /var/task/nimbus/secret.py")

        async def via_route() -> Any:
            return await ctx.backend.request("GET", "/api/v1/_test/boom")

        registrar.register("refuse", refuse, description="Refuses.", annotations=READ)
        registrar.register("crash", crash, description="Crashes.", annotations=READ)
        registrar.register("via_route", via_route, description="Calls a route.", annotations=READ)

    monkeypatch.setattr(
        server_module, "TOOL_MODULES", [("bench", SimpleNamespace(register=register))]
    )


@pytest.mark.usefixtures("failing_tools")
async def test_a_tool_error_is_an_error_result_with_its_message(client):
    result = await call_tool(client, "refuse")
    assert result["isError"] is True
    assert result["content"][0]["text"] == "Bench b-1 is already running; call whats_running."


@pytest.mark.usefixtures("failing_tools")
async def test_an_unexpected_failure_shows_no_stack_trace(client, caplog):
    with caplog.at_level(logging.ERROR):
        result = await call_tool(client, "crash", **{"x-correlation-id": "trace-me-1"})
    assert result["isError"] is True
    assert result["content"][0]["text"] == "Internal error. Try again later."
    assert "Traceback" not in str(result) and "secret.py" not in str(result)
    logged = [r for r in caplog.records if "trace-me-1" in r.getMessage()]
    assert logged and logged[0].exc_info is not None


@pytest.mark.usefixtures("failing_tools")
async def test_a_route_refusal_reaches_the_model_as_the_routes_message(client):
    result = await call_tool(client, "via_route")
    assert result["isError"] is True
    assert result["content"][0]["text"] == "deliberate test error"


async def test_an_unknown_tool_is_an_error(client):
    result = await call_tool(client, "dispatch_everything")
    assert result["isError"] is True
    assert "Unknown tool" in result["content"][0]["text"]


# -- correlation id, origin, method ---------------------------------------------- #


async def test_a_correlation_id_is_echoed(client):
    response = await post(client, rpc("tools/list"), **{"x-correlation-id": "abc-123"})
    assert response.headers["x-correlation-id"] == "abc-123"


@pytest.mark.parametrize("presented", [None, "has spaces", "x" * 200])
async def test_a_correlation_id_is_made_when_missing_or_unusable(client, presented):
    headers = {"x-correlation-id": presented} if presented else {}
    response = await post(client, rpc("tools/list"), **headers)
    assert response.headers["x-correlation-id"] not in ("", presented)
    assert len(response.headers.get_list("x-correlation-id")) == 1


async def test_a_browser_origin_is_refused(client):
    response = await post(client, rpc("tools/list"), origin="https://evil.example.com")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == -32000
    assert response.headers["x-correlation-id"]


async def test_an_allowed_origin_is_served(client, monkeypatch):
    monkeypatch.setenv("NIMBUS_MCP_ALLOWED_ORIGINS", '["https://app.example.com/"]')
    response = await post(client, rpc("tools/list"), origin="https://app.example.com")
    assert response.status_code == 200


@pytest.mark.parametrize("method", ["GET", "DELETE"])
async def test_only_post_is_served(client, method):
    response = await client.request(method, MCP_PATH, headers=HEADERS)
    assert response.status_code == 405
    assert response.headers["allow"] == "POST"
    assert response.json()["error"]["code"] == -32000


# -- auth on: keys ---------------------------------------------------------------- #


class FakeVerifier:
    def __init__(self, grant: Grant | None = GRANT, error: Exception | None = None) -> None:
        self.grant, self.error, self.seen = grant, error, []

    def verify(self, presented: str) -> Grant | None:
        self.seen.append(presented)
        if self.error:
            raise self.error
        return self.grant if presented == KEY else None


class FakeDirectory:
    def __init__(self, allowed: bool = True, error: Exception | None = None) -> None:
        self.allowed, self.error, self.seen = allowed, error, []

    def may_use_stack(self, username: str) -> bool:
        self.seen.append(username)
        if self.error:
            raise self.error
        return self.allowed


@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setenv("NIMBUS_AWS_REGION", REGION)
    monkeypatch.setenv("NIMBUS_AUTH_USER_POOL_ID", POOL_ID)
    monkeypatch.setenv("NIMBUS_AUTH_CLIENT_ID", CLIENT_ID)


@pytest.fixture
def keys(monkeypatch, auth_on):
    keys = SimpleNamespace(verifier=FakeVerifier(), directory=FakeDirectory())
    monkeypatch.setattr(providers, "get_key_verifier", lambda settings: keys.verifier)
    monkeypatch.setattr(providers, "get_user_directory", lambda settings: keys.directory)
    return keys


def bearer(key: str = KEY) -> dict[str, str]:
    return {"authorization": f"Bearer {key}"}


async def test_the_providers_are_the_stacks_keys_and_user_pool():
    from nimbus.config import Settings
    from nimbus.mcpserver.directory import CognitoUserDirectory
    from nimbus.mcpserver.keys import StoreKeyVerifier

    assert providers.get_key_verifier(Settings()) is None
    assert providers.get_user_directory(Settings()) is None
    deployed = Settings(eval_table="nimbus-table", auth_user_pool_id=POOL_ID, aws_region=REGION)
    assert isinstance(providers.get_key_verifier(deployed), StoreKeyVerifier)
    assert isinstance(providers.get_user_directory(deployed), CognitoUserDirectory)


@pytest.mark.usefixtures("auth_on")
async def test_a_minted_key_works_until_it_is_revoked(client, monkeypatch):
    """The keys (#130) and the endpoint (#129) together: a real key, store and verifier."""
    from nimbus.mcpserver.key_store import MemoryKeyStore
    from nimbus.mcpserver.keys import StoreKeyVerifier, mint_key, revoke_key

    store = MemoryKeyStore()
    user = KeyUser(sub="8c1f4e2a-0b7d-4e55-9a31-2f6d0c9b7e14", username="ada", email=USER.email)
    minted = mint_key(store, label="laptop claude", scopes=["all:read"], user=user)
    directory = FakeDirectory()
    monkeypatch.setattr(providers, "get_key_verifier", lambda settings: StoreKeyVerifier(store))
    monkeypatch.setattr(providers, "get_user_directory", lambda settings: directory)

    result = await call_tool(client, "whoami", **bearer(minted.key))
    assert result["structuredContent"]["label"] == "laptop claude"
    assert "runs:read" in result["structuredContent"]["scopes"]
    assert directory.seen == ["ada"]

    revoke_key(store, minted.record.id)
    response = await post(client, rpc("tools/list"), **bearer(minted.key))
    assert response.status_code == 401


@pytest.mark.usefixtures("auth_on")
async def test_a_stack_without_keys_refuses_every_request(client):
    response = await post(client, rpc("tools/list"), **bearer())
    assert response.status_code == 503
    assert response.json() == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32000, "message": "MCP keys are not configured on this stack"},
    }


async def test_a_live_key_is_served_as_its_user(client, keys):
    result = await call_tool(client, "whoami", **bearer())
    body = result["structuredContent"]
    assert set(body.pop("stack")) == {"deployed_table", "updraft_connected", "not_offered"}
    assert body == {
        "label": "laptop",
        "scopes": ["runs:read"],
        "expires_at": "2027-01-01T00:00:00Z",
        "user": {"email": "ada@example.com"},
    }
    assert keys.directory.seen == ["ada"]


@pytest.mark.parametrize("headers", [{}, {"authorization": "Basic abc"}, bearer("nimbusmcp_x.y")])
async def test_no_live_key_is_401(client, keys, headers):
    response = await post(client, rpc("tools/list"), **headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json()["error"]["code"] == -32000
    assert response.headers["x-correlation-id"]


async def test_a_cognito_token_is_not_a_key(client, keys):
    keys.verifier.grant = None
    response = await post(client, rpc("tools/list"), **bearer("eyJhbGciOi.jwt.sig"))
    assert response.status_code == 401


async def test_a_grant_without_a_user_is_401(client, keys):
    keys.verifier.grant = Grant(key_id="k1", label="x", scopes=(), user=None)
    response = await post(client, rpc("tools/list"), **bearer())
    assert response.status_code == 401
    assert keys.directory.seen == []


async def test_a_key_check_that_fails_is_503(client, keys, caplog):
    keys.verifier.error = RuntimeError("DynamoDB throttled")
    response = await post(client, rpc("tools/list"), **bearer())
    assert response.status_code == 503
    assert "DynamoDB" not in response.text
    assert "MCP key check failed" in caplog.text


async def test_a_user_no_longer_allowed_is_403(client, keys):
    keys.directory.allowed = False
    response = await post(client, rpc("tools/list"), **bearer())
    assert response.status_code == 403
    assert "no longer use" in response.json()["error"]["message"]


async def test_a_directory_that_cannot_answer_fails_closed(client, keys, caplog):
    keys.directory.error = RuntimeError("Cognito unreachable")
    response = await post(client, rpc("tools/list"), **bearer())
    assert response.status_code == 503
    assert "Cognito" not in response.text
    assert "MCP user check failed for key k1" in caplog.text


async def test_the_origin_is_checked_after_the_key(client, keys):
    unkeyed = await post(client, rpc("tools/list"), origin="https://evil.example.com")
    assert unkeyed.status_code == 401
    keyed = await post(client, rpc("tools/list"), origin="https://evil.example.com", **bearer())
    assert keyed.status_code == 403
    assert keyed.json()["error"]["message"] == "Browser origin not allowed."


async def test_a_cognito_signed_in_route_still_needs_its_token(client, keys):
    """A key opens the MCP endpoint only, never the API itself."""
    response = await client.get("/api/v1/models", headers=bearer())
    assert response.status_code == 401
