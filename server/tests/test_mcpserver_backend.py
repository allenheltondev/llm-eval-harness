"""The in-process backend (nimbus.mcpserver.backend): tools call the API's own routes.

Also the other side of it, in :func:`nimbus.auth.require_auth`: an in-process call
carrying a verified grant is the grant's user, and nothing a request from outside can
send makes it one.
"""

from __future__ import annotations

import httpx
import pytest
from fastapi import Body, Depends, FastAPI, Request, Response

from nimbus.auth import MCP_GRANT_SCOPE_KEY, require_auth
from nimbus.errors import NotFoundError
from nimbus.mcpserver.backend import InProcessBackend, error_message
from nimbus.mcpserver.grant import Grant, KeyUser, local_grant
from nimbus.mcpserver.shared import ToolError
from tests.test_auth import CLIENT_ID, POOL_ID, REGION

USER = KeyUser(sub="sub-1", username="ada", email="ada@example.com")
GRANT = Grant(key_id="k1", label="laptop", scopes=("runs:read",), user=USER)


@pytest.fixture
def app(app: FastAPI) -> FastAPI:
    """The real app, plus routes that show what a tool's call looks like to a route."""

    @app.get("/api/v1/_test/caller", dependencies=[Depends(require_auth)])
    async def _caller(request: Request, page: int | None = None, q: str | None = None):
        return {
            "user": getattr(request.state, "user", None),
            "query": dict(request.query_params),
            "correlation_id": request.headers.get("x-correlation-id"),
            "idempotency_key": request.headers.get("idempotency-key"),
        }

    @app.post("/api/v1/_test/echo")
    async def _echo(body: dict = Body(...)):
        return {"got": body}

    @app.post("/api/v1/_test/typed")
    async def _typed(name: str = Body(..., embed=True), count: int = Body(..., embed=True)):
        return {}

    @app.delete("/api/v1/_test/empty", status_code=204)
    async def _empty():
        return Response(status_code=204)

    @app.get("/api/v1/_test/missing")
    async def _missing():
        raise NotFoundError("Run r-9 not found")

    @app.get("/api/v1/_test/crash")
    async def _crash():
        raise RuntimeError("database on fire")

    @app.get("/api/v1/_test/plain", status_code=418)
    async def _plain():
        return Response("teapot", status_code=418, media_type="text/plain")

    return app


@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setenv("NIMBUS_AWS_REGION", REGION)
    monkeypatch.setenv("NIMBUS_AUTH_USER_POOL_ID", POOL_ID)
    monkeypatch.setenv("NIMBUS_AUTH_CLIENT_ID", CLIENT_ID)


def backend(app: FastAPI, grant: Grant = GRANT) -> InProcessBackend:
    return InProcessBackend(app, grant, "cid-1")


async def test_a_2xx_returns_the_routes_json(app):
    answer = await backend(app).request("POST", "/api/v1/_test/echo", json={"a": 1})
    assert answer == {"got": {"a": 1}}


async def test_query_correlation_id_and_idempotency_key_reach_the_route(app):
    answer = await backend(app).request(
        "GET",
        "/api/v1/_test/caller",
        query={"page": 2, "q": None},
        idempotency_key="retry-0001",
    )
    assert answer["query"] == {"page": "2"}
    assert answer["correlation_id"] == "cid-1"
    assert answer["idempotency_key"] == "retry-0001"


async def test_an_empty_2xx_is_none(app):
    assert await backend(app).request("DELETE", "/api/v1/_test/empty") is None


async def test_a_4xx_is_a_tool_error_with_the_routes_message(app):
    with pytest.raises(ToolError, match="^Run r-9 not found$"):
        await backend(app).request("GET", "/api/v1/_test/missing")


async def test_a_validation_error_names_the_fields(app):
    with pytest.raises(ToolError) as caught:
        await backend(app).request("POST", "/api/v1/_test/typed", json={"count": "many"})
    message = str(caught.value)
    assert message.startswith("Request validation failed: ")
    assert "body.name: Field required" in message
    assert "body.count:" in message


async def test_a_5xx_says_to_try_again_and_keeps_the_detail_in_the_log(app, caplog):
    with pytest.raises(ToolError) as caught:
        await backend(app).request("GET", "/api/v1/_test/crash")
    assert str(caught.value) == "GET /api/v1/_test/crash failed (500). Try again later."
    assert "cid-1" in caplog.text


async def test_a_refusal_without_the_error_envelope_still_says_something(app):
    with pytest.raises(ToolError, match=r"GET /api/v1/_test/plain was refused \(418\)"):
        await backend(app).request("GET", "/api/v1/_test/plain")


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"error": {"message": "", "detail": None}}, "GET /x was refused (409)."),
        ({"error": "conflict"}, "GET /x was refused (409)."),
        ([1, 2], "GET /x was refused (409)."),
        (
            {"error": {"message": "Bad", "detail": [{"msg": "whole body"}, "junk", {"loc": []}]}},
            "Bad: whole body; invalid",
        ),
        ({"error": {"message": "Bad", "detail": [{"loc": ["q"], "msg": "x"}] * 9}}, None),
    ],
)
def test_error_messages_from_odd_bodies(body, expected):
    message = error_message(httpx.Response(409, json=body), "GET", "/x")
    if expected is None:
        assert message.count("q: x") == 5  # the first few problems, not all
    else:
        assert message == expected


# -- require_auth and the grant in the scope ------------------------------------ #


@pytest.mark.usefixtures("auth_on")
async def test_an_in_process_call_is_the_keys_user(app):
    answer = await backend(app).request("GET", "/api/v1/_test/caller")
    assert answer["user"] == {
        "sub": "sub-1",
        "cognito:username": "ada",
        "email": "ada@example.com",
        "token_use": "mcp_key",
        "nimbus:mcp_key_id": "k1",
    }


@pytest.mark.usefixtures("auth_on")
async def test_a_key_user_without_an_email_has_no_email_claim(app):
    grant = Grant(key_id="k2", label="ci", scopes=(), user=KeyUser(sub="s2", username="bot"))
    answer = await backend(app, grant).request("GET", "/api/v1/_test/caller")
    assert "email" not in answer["user"]


@pytest.mark.usefixtures("auth_on")
async def test_a_grant_without_a_user_is_not_authenticated(app):
    with pytest.raises(ToolError, match="A valid bearer token is required"):
        await backend(app, local_grant()).request("GET", "/api/v1/_test/caller")


@pytest.mark.usefixtures("auth_on")
@pytest.mark.parametrize(
    "headers",
    [
        {MCP_GRANT_SCOPE_KEY: "k1"},
        {"nimbus-mcp-grant": "k1", "x-nimbus-mcp-grant": "k1"},
        {"authorization": "Bearer nimbusmcp_k1.secret"},
    ],
)
async def test_a_request_from_outside_cannot_claim_a_grant(client, headers):
    response = await client.get("/api/v1/models", headers=headers)
    assert response.status_code == 401


@pytest.mark.usefixtures("auth_on")
async def test_only_a_grant_object_in_the_scope_counts(app):
    """Even something that got a value under the key, but not a verified Grant, is refused."""

    async def as_impostor(scope, receive, send):
        await app({**scope, MCP_GRANT_SCOPE_KEY: {"user": "ada"}}, receive, send)

    transport = httpx.ASGITransport(app=as_impostor)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        response = await client.get("/api/v1/_test/caller")
    assert response.status_code == 401


async def test_with_auth_off_an_in_process_call_is_anonymous_like_any_local_call(app):
    answer = await backend(app).request("GET", "/api/v1/_test/caller")
    assert answer["user"] is None


@pytest.mark.usefixtures("auth_on")
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/api/v1/mcp-keys", None),
        ("POST", "/api/v1/mcp-keys", {"label": "more", "scopes": ["all:write"]}),
        ("DELETE", "/api/v1/mcp-keys/0123456789abcdef", None),
    ],
)
async def test_a_key_can_never_reach_the_key_endpoints(app, method, path, body):
    """The in-process path (#129) meets the key routes (#131): a tool call made as a
    key's user is refused there, so no MCP key can mint, list or revoke keys."""
    with pytest.raises(ToolError, match="An MCP key cannot list, create or revoke MCP keys"):
        await backend(app, Grant(key_id="k1", label="x", scopes=("all:write",), user=USER)).request(
            method, path, json=body
        )
