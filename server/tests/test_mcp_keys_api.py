"""``/mcp-keys`` (nimbus.routers.mcp_keys, #131): the Settings page's AI assistant keys.

Tokens are minted with a throwaway RSA key and the JWKS endpoint is served by respx, as in
``test_auth.py``, so the real :func:`nimbus.auth.require_auth` verifies every request. The
key store is a :class:`MemoryKeyStore` and the user pool a fake, through the router's own
dependencies.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.config import Settings
from nimbus.mcpserver import directory as directory_module
from nimbus.mcpserver.grant import AREAS, KeyUser
from nimbus.mcpserver.key_store import DynamoKeyStore, MemoryKeyStore
from nimbus.mcpserver.keys import mint_key, verify_key
from nimbus.routers import mcp_keys
from tests import test_auth
from tests.test_auth import CLIENT_ID, _Signer

# The token fixtures of test_auth.py, shared rather than copied.
signer = test_auth.signer
auth_enabled = test_auth.auth_enabled
jwks = test_auth.jwks

SUB = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
OTHER_SUB = "11111111-2222-3333-4444-555555555555"
URL = "/api/v1/mcp-keys"


class FakeDirectory:
    def __init__(self) -> None:
        self.allowed = True
        self.fail = False
        self.email: str | None = "pool@example.com"
        self.email_fails = False
        self.asked: list[str] = []

    def may_use_stack(self, username: str) -> bool:
        self.asked.append(username)
        if self.fail:
            raise RuntimeError("cognito is down")
        return self.allowed

    def email_of(self, username: str) -> str | None:
        if self.email_fails:
            raise RuntimeError("cognito is down")
        return self.email


@pytest.fixture
def store() -> MemoryKeyStore:
    return MemoryKeyStore()


@pytest.fixture
def directory() -> FakeDirectory:
    return FakeDirectory()


@pytest.fixture
def wired(app: FastAPI, store: MemoryKeyStore, directory: FakeDirectory) -> FastAPI:
    app.dependency_overrides[mcp_keys.get_key_store] = lambda: store
    app.dependency_overrides[mcp_keys.get_key_directory] = lambda: directory
    return app


def _headers(signer: _Signer, **claims: Any) -> dict[str, str]:
    base: dict[str, Any] = {
        "sub": SUB,
        "cognito:username": "ada",
        "auth_time": int(time.time()) - 60,
    }
    base.update(claims)
    return {"authorization": f"Bearer {signer.token(**base)}"}


def _body(**overrides: Any) -> dict[str, Any]:
    return {
        "label": "laptop claude",
        "scopes": ["all:read", "bench:write"],
        "days": 30,
        **overrides,
    }


def _error(response: httpx.Response) -> dict[str, Any]:
    return response.json()["error"]


pytestmark = pytest.mark.usefixtures("auth_enabled", "jwks", "wired")


# --------------------------------------------------------------------------- #
# Listing
# --------------------------------------------------------------------------- #


async def test_list_is_empty_and_says_what_the_page_needs(client, signer: _Signer):
    response = await client.get(URL, headers=_headers(signer))
    assert response.status_code == 200
    body = response.json()
    assert body["keys"] == []
    assert body["areas"] == list(AREAS)
    assert body["max_live_keys"] == 5
    assert body["default_days"] == 90
    assert body["max_days"] == 366
    assert body["server_url"] == "http://testserver/api/v1/mcp"
    assert body["mint_allowed_until"] is not None


async def test_list_shows_every_key_newest_first_without_secrets(
    client, signer: _Signer, store: MemoryKeyStore
):
    mine = mint_key(
        store,
        label="mine",
        scopes=["runs:read"],
        user=KeyUser(sub=SUB, username="ada", email="ada@example.com"),
        now=datetime(2026, 1, 1, tzinfo=UTC),
    )
    theirs = mint_key(
        store,
        label="theirs",
        scopes=["all:write"],
        user=KeyUser(sub=OTHER_SUB, username="bo", email=None),
        days=1,
        now=datetime(2026, 2, 1, tzinfo=UTC),
    )
    response = await client.get(URL, headers=_headers(signer))
    keys = response.json()["keys"]
    assert [k["id"] for k in keys] == [theirs.record.id, mine.record.id]
    assert keys[1] == {
        "id": mine.record.id,
        "label": "mine",
        "scopes": ["runs:read"],
        "owner_email": "ada@example.com",
        "mine": True,
        "created_at": "2026-01-01T00:00:00+00:00",
        "expires_at": "2026-04-01T00:00:00+00:00",
        "last_used_at": None,
        "expired": True,
    }
    assert keys[0]["mine"] is False and keys[0]["owner_email"] is None
    assert mine.key not in response.text and theirs.key not in response.text
    assert mine.record.secret_hash not in response.text
    assert SUB not in response.text


async def test_an_old_sign_in_may_list_but_not_mint(client, signer: _Signer):
    response = await client.get(URL, headers=_headers(signer, auth_time=int(time.time()) - 3600))
    assert response.status_code == 200
    assert response.json()["mint_allowed_until"] is None


async def test_a_token_without_auth_time_may_not_mint(client, signer: _Signer):
    response = await client.get(URL, headers=_headers(signer, auth_time=None))
    assert response.json()["mint_allowed_until"] is None
    response = await client.post(URL, json=_body(), headers=_headers(signer, auth_time=None))
    assert response.status_code == 403
    assert _error(response)["code"] == "reauth_required"


# --------------------------------------------------------------------------- #
# Minting
# --------------------------------------------------------------------------- #


async def test_mint_returns_the_key_once_and_it_acts_as_the_caller(
    client, signer: _Signer, store: MemoryKeyStore
):
    response = await client.post(
        URL, json=_body(), headers=_headers(signer, email="ada@example.com")
    )
    assert response.status_code == 201
    body = response.json()
    assert set(body) == {"key", "info"}
    info = body["info"]
    assert info["label"] == "laptop claude"
    assert info["owner_email"] == "ada@example.com"
    assert info["mine"] is True and info["expired"] is False
    assert "bench:write" in info["scopes"] and "runs:read" in info["scopes"]
    grant = verify_key(store, body["key"])
    assert grant is not None
    assert grant.user == KeyUser(sub=SUB, username="ada", email="ada@example.com")
    listed = (await client.get(URL, headers=_headers(signer))).json()
    assert body["key"] not in str(listed)


async def test_mint_with_an_access_token_takes_username_and_email_from_the_pool(
    client, signer: _Signer, store: MemoryKeyStore, directory: FakeDirectory
):
    headers = _headers(
        signer,
        token_use="access",
        aud=None,
        client_id=CLIENT_ID,
        email=None,
        username="ada-access",
        **{"cognito:username": None},
    )
    response = await client.post(URL, json=_body(), headers=headers)
    assert response.status_code == 201
    grant = verify_key(store, response.json()["key"])
    assert grant is not None and grant.user is not None
    assert grant.user.username == "ada-access"
    assert grant.user.email == "pool@example.com"
    assert directory.asked == ["ada-access"]


async def test_mint_defaults_to_ninety_days(client, signer: _Signer):
    body = _body()
    del body["days"]
    response = await client.post(URL, json=body, headers=_headers(signer))
    info = response.json()["info"]
    created = datetime.fromisoformat(info["created_at"])
    expires = datetime.fromisoformat(info["expires_at"])
    assert (expires - created).days == 90


async def test_mint_needs_a_recent_sign_in(client, signer: _Signer, store: MemoryKeyStore):
    stale = _headers(signer, auth_time=int(time.time()) - 16 * 60)
    response = await client.post(URL, json=_body(), headers=stale)
    assert response.status_code == 403
    assert _error(response)["code"] == "reauth_required"
    assert store.list() == []


@pytest.mark.parametrize(
    "body",
    [
        {"label": "x", "scopes": ["all:read"], "user": "someone@example.com"},
        {"label": "x", "scopes": ["all:read"], "sub": OTHER_SUB},
        {"label": "x", "scopes": ["all:read"], "email": "someone@example.com"},
    ],
)
async def test_the_body_cannot_name_anyone(client, signer: _Signer, store, body):
    response = await client.post(URL, json=body, headers=_headers(signer))
    assert response.status_code == 400
    assert _error(response)["code"] == "invalid_key_request"
    assert store.list() == []


@pytest.mark.parametrize(
    "body",
    [
        ["not", "an", "object"],
        None,
        {"scopes": ["all:read"]},
        {"label": 5, "scopes": ["all:read"]},
        {"label": "x", "scopes": "all:read"},
        {"label": "x", "scopes": [1]},
        {"label": "x", "scopes": ["all:read"], "days": "30"},
        {"label": "x", "scopes": ["all:read"], "days": True},
        {"label": "x", "scopes": ["all:read"], "days": 0},
        {"label": "x", "scopes": ["all:read"], "days": 367},
        {"label": "", "scopes": ["all:read"]},
        {"label": "x" * 61, "scopes": ["all:read"]},
        {"label": "rm -rf; $(x)", "scopes": ["all:read"]},
        {"label": "x", "scopes": []},
        {"label": "x", "scopes": ["admin:write"]},
    ],
)
async def test_bad_label_scope_or_days_is_400(client, signer: _Signer, body):
    response = await client.post(URL, json=body, headers=_headers(signer))
    assert response.status_code == 400, response.text
    error = _error(response)
    assert error["code"] == "invalid_key_request"
    assert error["message"]


async def test_the_sixth_live_key_is_409_key_limit(client, signer: _Signer):
    for n in range(5):
        response = await client.post(URL, json=_body(label=f"k{n}"), headers=_headers(signer))
        assert response.status_code == 201
    response = await client.post(URL, json=_body(label="k5"), headers=_headers(signer))
    assert response.status_code == 409
    assert _error(response)["code"] == "key_limit"
    assert _error(response)["detail"] == {"limit": 5}


async def test_mint_is_503_when_the_pool_cannot_give_the_email(
    client, signer: _Signer, directory: FakeDirectory, store: MemoryKeyStore
):
    directory.email_fails = True
    response = await client.post(URL, json=_body(), headers=_headers(signer, email=None))
    assert response.status_code == 503
    assert _error(response)["code"] == "unavailable"
    assert store.list() == []


async def test_mint_without_any_email_still_works(
    client, signer: _Signer, directory: FakeDirectory
):
    directory.email = None
    response = await client.post(URL, json=_body(), headers=_headers(signer, email=None))
    assert response.status_code == 201
    assert response.json()["info"]["owner_email"] is None


# --------------------------------------------------------------------------- #
# Revoking
# --------------------------------------------------------------------------- #


async def test_revoke_any_key_and_again_is_still_204(
    client, signer: _Signer, store: MemoryKeyStore
):
    theirs = mint_key(
        store, label="theirs", scopes=["all:read"], user=KeyUser(sub=OTHER_SUB, username="bo")
    )
    url = f"{URL}/{theirs.record.id}"
    first = await client.delete(url, headers=_headers(signer))
    assert first.status_code == 204 and first.content == b""
    assert verify_key(store, theirs.key) is None
    again = await client.delete(url, headers=_headers(signer))
    assert again.status_code == 204


async def test_revoke_a_malformed_id_is_204(client, signer: _Signer):
    response = await client.delete(f"{URL}/not-an-id", headers=_headers(signer))
    assert response.status_code == 204


async def test_an_old_sign_in_may_revoke(client, signer: _Signer, store: MemoryKeyStore):
    minted = mint_key(store, label="k", scopes=["all:read"], user=KeyUser(sub=SUB, username="a"))
    stale = _headers(signer, auth_time=int(time.time()) - 3600)
    response = await client.delete(f"{URL}/{minted.record.id}", headers=stale)
    assert response.status_code == 204
    assert store.list() == []


# --------------------------------------------------------------------------- #
# Who may call
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
async def test_no_token_is_401(client, method: str):
    url = f"{URL}/0123456789abcdef" if method == "DELETE" else URL
    response = await client.request(method, url, json=_body() if method == "POST" else None)
    assert response.status_code == 401
    assert _error(response)["code"] == "unauthorized"


@pytest.mark.parametrize(
    "claims",
    [{"sub": None}, {"sub": ""}, {"cognito:username": None}, {"cognito:username": 7}],
)
async def test_a_token_without_who_is_401(client, signer: _Signer, claims):
    response = await client.get(URL, headers=_headers(signer, **claims))
    assert response.status_code == 401
    assert _error(response)["code"] == "unauthorized"


async def test_a_token_outside_the_required_group_is_403(client, signer: _Signer, monkeypatch):
    monkeypatch.setenv("NIMBUS_AUTH_REQUIRED_GROUP", "nimbus")
    response = await client.get(URL, headers=_headers(signer, **{"cognito:groups": ["other"]}))
    assert response.status_code == 403
    assert _error(response)["code"] == "forbidden"
    ok = await client.get(URL, headers=_headers(signer, **{"cognito:groups": ["nimbus"]}))
    assert ok.status_code == 200


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
async def test_a_user_the_pool_no_longer_allows_is_403(
    client, signer: _Signer, directory: FakeDirectory, store: MemoryKeyStore, method: str
):
    directory.allowed = False
    url = f"{URL}/0123456789abcdef" if method == "DELETE" else URL
    response = await client.request(
        method, url, json=_body() if method == "POST" else None, headers=_headers(signer)
    )
    assert response.status_code == 403
    assert _error(response)["code"] == "forbidden"
    assert store.list() == []


async def test_a_pool_that_cannot_answer_is_503(client, signer: _Signer, directory: FakeDirectory):
    directory.fail = True
    response = await client.get(URL, headers=_headers(signer))
    assert response.status_code == 503
    assert _error(response)["code"] == "unavailable"


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
async def test_a_request_made_as_an_mcp_key_is_refused(
    wired: FastAPI, signer: _Signer, store: MemoryKeyStore, method: str
):
    """An in-process tool call marked with the MCP grant never reaches a key, even with a
    valid token alongside."""

    async def marked(scope, receive, send):
        scope[mcp_keys.MCP_GRANT_SCOPE_KEY] = object()
        await wired(scope, receive, send)

    transport = httpx.ASGITransport(app=marked)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        url = f"{URL}/0123456789abcdef" if method == "DELETE" else URL
        response = await client.request(
            method, url, json=_body() if method == "POST" else None, headers=_headers(signer)
        )
    assert response.status_code == 403
    assert _error(response)["code"] == "forbidden"
    assert "MCP key" in _error(response)["message"]
    assert store.list() == []


async def test_a_request_without_verified_claims_is_401(wired: FastAPI):
    """Should anything let a request past require_auth without claims, it is refused."""
    from nimbus.auth import require_auth

    async def no_auth() -> None:
        return None

    wired.dependency_overrides[require_auth] = no_auth
    transport = httpx.ASGITransport(app=wired)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(URL)
    assert response.status_code == 401


# --------------------------------------------------------------------------- #
# Where there are no keys
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
async def test_auth_off_answers_keys_unavailable(client, monkeypatch, method: str):
    monkeypatch.delenv("NIMBUS_AUTH_USER_POOL_ID")
    url = f"{URL}/0123456789abcdef" if method == "DELETE" else URL
    response = await client.request(method, url, json=_body() if method == "POST" else None)
    assert response.status_code == 400
    error = _error(response)
    assert error["code"] == "keys_unavailable"
    assert "deployed stack" in error["message"]


async def test_no_table_answers_keys_unavailable(wired: FastAPI, client, signer: _Signer):
    wired.dependency_overrides[mcp_keys.get_key_store] = lambda: None
    response = await client.get(URL, headers=_headers(signer))
    assert response.status_code == 400
    assert _error(response)["code"] == "keys_unavailable"


# --------------------------------------------------------------------------- #
# The dependencies themselves
# --------------------------------------------------------------------------- #


def test_the_store_is_the_stack_table_or_none(monkeypatch):
    built: list[tuple[str, str]] = []
    monkeypatch.setattr(mcp_keys, "build_table", lambda name, region: built.append((name, region)))
    assert mcp_keys.get_key_store(Settings(eval_table=None)) is None
    assert mcp_keys.get_key_store(Settings(eval_table="t", auth_user_pool_id=None)) is None
    settings = Settings(eval_table="t", auth_user_pool_id="us-east-1_X", aws_region="eu-west-1")
    assert isinstance(mcp_keys.get_key_store(settings), DynamoKeyStore)
    assert built == [("t", "eu-west-1")]


def test_the_directory_is_the_stack_pool_or_none(monkeypatch):
    monkeypatch.setattr(directory_module, "cognito_client", lambda region: object())
    assert mcp_keys.get_key_directory(Settings(eval_table=None)) is None
    settings = Settings(eval_table="t", auth_user_pool_id="us-east-1_X")
    assert isinstance(mcp_keys.get_key_directory(settings), directory_module.CognitoUserDirectory)


def test_server_url_hint_without_the_usual_path():
    from starlette.requests import Request

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/elsewhere",
            "headers": [(b"host", b"api.example.com")],
            "scheme": "https",
            "server": ("api.example.com", 443),
            "query_string": b"",
        }
    )
    assert mcp_keys._server_url(request) == "https://api.example.com/mcp"
