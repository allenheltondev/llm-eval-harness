"""Updraft by URL and API key instead of SigV4 (#105): the contract, where the key is kept,
how the client sends it, which connection a server uses, and the Settings routes."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from botocore.exceptions import ClientError
from fastapi import FastAPI
from pydantic import ValidationError

from nimbus.agentjobs import updraft as contract
from nimbus.agentjobs import updraft_key
from nimbus.agentjobs.benches import (
    UpdraftClient,
    UpdraftRefusedError,
    UpdraftUnavailableError,
)
from nimbus.agentjobs.updraft import UpdraftKeyRejectedError, UpdraftScopeMissingError
from nimbus.agentjobs.updraft_key import SecretsManagerKeyStore, StoredKey
from nimbus.config import Settings
from nimbus.errors import UpstreamError, register_exception_handlers
from nimbus.routers import benches, suites
from nimbus.routers import settings as settings_router

KEY = "upd_live_0123456789abcdef"
URL = "https://updraft.example.com"
SECRET = "arn:aws:secretsmanager:us-east-1:111122223333:secret:/nimbus/s/updraft-api-key"


# --------------------------------------------------------------------------- #
# The contract
# --------------------------------------------------------------------------- #


def test_the_base_url_comes_from_either_form():
    assert contract.base_url("https://updraft.example.com/") == URL
    assert contract.base_url(f"{URL}/api/benchmark/jobs") == URL
    assert contract.base_url(f"{URL}/api/benchmark/catalog/") == URL
    assert contract.base_url("https://abc.execute-api.us-east-1.amazonaws.com/prod") == (
        "https://abc.execute-api.us-east-1.amazonaws.com/prod"
    )


def test_each_route_names_its_scope():
    assert contract.scope_for(contract.CATALOG_PATH) == "benchmark:read"
    assert contract.scope_for(contract.JOBS_PATH) == "benchmark:dispatch"
    assert contract.scope_for(contract.VALIDATIONS_PATH) == "benchmark:validate"
    assert contract.scope_for(contract.validation_path("val_x")) == "benchmark:validate"
    assert contract.scope_for("/api/other") is None


@pytest.mark.parametrize(
    ("key", "ok"),
    [(KEY, True), ("", False), ("a b", False), ("a\nb", False), (5, False), ("x" * 513, False)],
)
def test_what_can_be_a_key(key, ok):
    assert contract.key_ok(key) is ok


def test_only_a_prefix_is_shown():
    assert contract.key_prefix(KEY) == "upd_live"
    assert contract.key_prefix(None) is None and contract.key_prefix("") is None


def test_headers_carry_the_key():
    assert contract.headers(KEY) == {"x-api-key": KEY}
    assert contract.headers(KEY, json_body=True)["Content-Type"] == "application/json"


def test_auth_errors_are_the_keys_and_never_name_it():
    rejected = contract.auth_error(401, contract.CATALOG_PATH)
    assert isinstance(rejected, UpdraftKeyRejectedError)
    assert rejected.status_code == 502 and rejected.code == "updraft_key_rejected"
    scope = contract.auth_error(403, contract.JOBS_PATH, {"message": "Forbidden"})
    assert isinstance(scope, UpdraftScopeMissingError)
    assert scope.detail == {"status": 403, "scope": "benchmark:dispatch"}
    assert "benchmark:dispatch" in scope.message
    assert isinstance(
        contract.auth_error(403, "/x", {"disposition": "missing_scope"}), UpdraftScopeMissingError
    )
    assert "required scope" in contract.auth_error(403, "/x", None).message
    # Another 403 is Updraft refusing the request, as before.
    refused = {"disposition": "actor_not_allowed"}
    assert contract.auth_error(403, contract.JOBS_PATH, refused) is None
    assert contract.auth_error(409, contract.JOBS_PATH) is None


def test_updraft_242_error_bodies_map_to_key_errors():
    """The bodies software-factory-cli #242 answers with."""
    scope = contract.auth_error(
        403,
        contract.VALIDATIONS_PATH + "/v-1",
        {"disposition": "scope_missing", "scope": "benchmark:validate"},
    )
    assert isinstance(scope, UpdraftScopeMissingError)
    assert scope.detail == {"status": 403, "scope": "benchmark:validate"}
    other = contract.auth_error(
        403, contract.CATALOG_PATH, {"disposition": "installation_not_enabled"}
    )
    assert isinstance(other, UpdraftKeyRejectedError)
    assert "benchmark installation" in other.message
    assert isinstance(
        contract.auth_error(401, contract.JOBS_PATH, {"disposition": "unauthorized"}),
        UpdraftKeyRejectedError,
    )
    key = "updraft_bk_12345678_" + "a" * 16 + "_" + "b" * 64
    assert contract.key_ok(key)


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #


def test_updrafts_url_is_its_https_base():
    assert Settings(updraft_url=f"{URL}/").updraft_url == URL
    assert Settings(updraft_url=f"{URL}/api/benchmark/jobs").updraft_url == URL
    assert Settings(updraft_url="  ").updraft_url is None
    assert Settings(updraft_url="http://localhost:3000").updraft_url == "http://localhost:3000"
    with pytest.raises(ValidationError, match="https://"):
        Settings(updraft_url="http://updraft.example.com")
    assert Settings(updraft_api_key=" ").updraft_api_key is None
    assert KEY not in repr(Settings(updraft_api_key=KEY))


# --------------------------------------------------------------------------- #
# The key's secret
# --------------------------------------------------------------------------- #


class FakeSecrets:
    """Secrets Manager's GetSecretValue / PutSecretValue, from memory."""

    def __init__(self, value: str | None = None, error: str | None = None) -> None:
        self.value = value
        self.error = error
        self.reads = 0
        self.puts: list[dict[str, Any]] = []

    def _raise(self, code: str, operation: str) -> None:
        raise ClientError({"Error": {"Code": code, "Message": "nope"}}, operation)

    def get_secret_value(self, SecretId: str) -> dict[str, Any]:
        self.reads += 1
        if self.error:
            self._raise(self.error, "GetSecretValue")
        if self.value is None:
            self._raise("ResourceNotFoundException", "GetSecretValue")
        return {"SecretString": self.value, "CreatedDate": datetime(2026, 12, 1, 9, 30)}

    def put_secret_value(self, SecretId: str, SecretString: str) -> dict[str, Any]:
        if self.error:
            self._raise(self.error, "PutSecretValue")
        self.puts.append({"SecretId": SecretId, "SecretString": SecretString})
        self.value = SecretString
        return {"VersionId": "v2"}


def store(fake: FakeSecrets, clock: Any = None) -> SecretsManagerKeyStore:
    return SecretsManagerKeyStore(
        SECRET, "us-east-1", client=fake, **({"clock": clock} if clock else {})
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (json.dumps({"apiKey": KEY}), KEY),
        (KEY, KEY),  # set by hand, bare
        (json.dumps({"apiKey": "  "}), None),
        (json.dumps({"other": 1}), None),
        (json.dumps(["x"]), None),
        ("", None),
        (None, None),  # created empty: no version yet
    ],
)
def test_the_secret_is_read(value, expected):
    found = store(FakeSecrets(value)).get()
    assert (found.api_key if found else None) == expected
    if found:
        assert found.source == "secret" and found.set_at == "2026-12-01T09:30:00+00:00"


def test_a_read_is_reused_for_a_while():
    fake = FakeSecrets(json.dumps({"apiKey": KEY}))
    now = {"t": 0.0}
    keys = store(fake, clock=lambda: now["t"])
    keys.get()
    keys.get()
    assert fake.reads == 1
    now["t"] += updraft_key.CACHE_SECONDS + 1
    keys.get()
    assert fake.reads == 2


def test_an_unreadable_secret_is_an_upstream_error_that_names_no_key(caplog):
    caplog.set_level(logging.DEBUG)
    with pytest.raises(UpstreamError) as raised:
        store(FakeSecrets(error="AccessDeniedException")).get()
    assert raised.value.detail == {"code": "AccessDeniedException"}
    with pytest.raises(UpstreamError, match="could not be saved"):
        store(FakeSecrets(error="AccessDeniedException")).put(KEY)
    assert KEY not in caplog.text


def test_putting_a_key_makes_a_new_version_and_is_read_back_at_once():
    fake = FakeSecrets()
    keys = store(fake)
    assert keys.get() is None
    stored = keys.put(KEY)
    assert json.loads(fake.puts[0]["SecretString"]) == {"apiKey": KEY}
    assert stored.api_key == KEY and stored.set_at
    assert keys.get() == stored and fake.reads == 1
    assert KEY not in repr(stored)


def test_the_environments_key_wins_over_the_secret(monkeypatch):
    assert updraft_key.current_key(Settings()) is None
    assert updraft_key.key_store(Settings()) is None
    env = updraft_key.current_key(Settings(updraft_api_key=KEY, updraft_api_key_secret=SECRET))
    assert env == StoredKey(KEY, "environment")
    fake = FakeSecrets(json.dumps({"apiKey": "from-secret"}))
    monkeypatch.setattr(updraft_key, "key_store", lambda settings: store(fake))
    assert updraft_key.current_key(Settings(updraft_api_key_secret=SECRET)).api_key == (
        "from-secret"
    )


def test_the_real_store_builds_a_client(monkeypatch):
    import boto3

    made: list[tuple[str, str]] = []
    fake = FakeSecrets()
    monkeypatch.setattr(
        boto3, "client", lambda service, region_name: made.append((service, region_name)) or fake
    )
    keys = updraft_key.key_store(Settings(updraft_api_key_secret=SECRET, aws_region="eu-west-1"))
    assert keys is not None and keys.get() is None
    assert made == [("secretsmanager", "eu-west-1")]


# --------------------------------------------------------------------------- #
# The client
# --------------------------------------------------------------------------- #


class Recorder:
    def __init__(self, *answers: httpx.Response) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.answers:
            return self.answers.pop(0)
        if request.url.path.endswith("/catalog"):
            return httpx.Response(200, json={"repository": "acme/sandbox"})
        return httpx.Response(202, json={"disposition": "launched", "jobId": "j"})


def keyed(recorder: Recorder, base: str = URL) -> UpdraftClient:
    return UpdraftClient(
        base,
        "us-east-1",
        api_key=KEY,
        credentials=lambda: pytest.fail("a keyed client never signs"),
        http=httpx.Client(transport=httpx.MockTransport(recorder)),
        sleep=lambda _: None,
    )


def test_a_keyed_client_sends_the_key_to_updrafts_url():
    recorder = Recorder()
    client = keyed(recorder, f"{URL}/")
    assert client.auth_mode == "api_key"
    assert client.catalog() == {"repository": "acme/sandbox"}
    assert client.dispatch({"benchmark": {}})["status"] == 202
    get, post = recorder.requests
    assert str(get.url) == f"{URL}/api/benchmark/catalog"
    assert str(post.url) == f"{URL}/api/benchmark/jobs"
    for request in recorder.requests:
        assert request.headers["x-api-key"] == KEY
        assert "authorization" not in request.headers
    assert post.headers["content-type"] == "application/json"
    assert "content-type" not in get.headers


@pytest.mark.parametrize(
    ("call", "status", "error", "scope"),
    [
        ("catalog", 401, UpdraftKeyRejectedError, None),
        ("catalog", 403, UpdraftScopeMissingError, "benchmark:read"),
        ("validate", 401, UpdraftKeyRejectedError, None),
        ("validate", 403, UpdraftScopeMissingError, "benchmark:validate"),
        ("validation", 403, UpdraftScopeMissingError, "benchmark:validate"),
        ("dispatch", 401, UpdraftKeyRejectedError, None),
        ("dispatch", 403, UpdraftScopeMissingError, "benchmark:dispatch"),
    ],
)
def test_a_refused_key_is_said_as_such(call, status, error, scope):
    recorder = Recorder(httpx.Response(status, json={"message": "no"}))
    client = keyed(recorder)
    args = {"catalog": (), "validate": ({},), "validation": ("val_x",), "dispatch": ({},)}[call]
    with pytest.raises(error) as raised:
        getattr(client, call)(*args)
    assert raised.value.detail.get("scope") == scope
    assert KEY not in raised.value.message and KEY not in json.dumps(raised.value.detail)
    assert len(recorder.requests) == 1  # never retried


def test_another_403_to_a_keyed_call_is_still_a_refusal():
    recorder = Recorder(
        httpx.Response(403, text="not json"),
        httpx.Response(403, json={"disposition": "actor_not_allowed"}),
    )
    client = keyed(recorder)
    with pytest.raises(UpdraftScopeMissingError):
        client.validate({})
    with pytest.raises(UpdraftRefusedError):
        client.validate({})


def test_without_a_key_a_401_is_a_refusal_as_before():
    from botocore.credentials import Credentials

    client = UpdraftClient(
        "https://abc.execute-api.us-east-1.amazonaws.com/prod",
        "us-east-1",
        credentials=lambda: Credentials("AKID", "SECRET"),
        http=httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(401, json={"message": "x"}))
        ),
    )
    assert client.auth_mode == "sigv4"
    with pytest.raises(UpdraftRefusedError):
        client.validate({})
    assert client.dispatch({})["status"] == 401


# --------------------------------------------------------------------------- #
# Which connection a server uses
# --------------------------------------------------------------------------- #


def test_the_key_wins_and_sigv4_is_the_fallback():
    keyed_client = benches.get_updraft(Settings(updraft_url=URL, updraft_api_key=KEY))
    assert keyed_client.auth_mode == "api_key"
    both = benches.get_updraft(
        Settings(updraft_url=URL, updraft_api_key=KEY, updraft_api_url="https://x/prod")
    )
    assert both.auth_mode == "api_key"
    fallback = benches.get_updraft(Settings(updraft_url=URL, updraft_api_url="https://x/prod"))
    assert fallback.auth_mode == "sigv4"
    # A key without Updraft's URL cannot be used: the fallback still can.
    assert (
        benches.get_updraft(Settings(updraft_api_key=KEY, updraft_api_url="https://x/prod"))
    ).auth_mode == "sigv4"


def test_without_a_key_or_url_the_stack_is_not_connected():
    with pytest.raises(UpdraftUnavailableError) as no_key:
        benches.get_updraft(Settings(updraft_url=URL))
    assert no_key.value.detail == {"missing": "api_key"} and "Settings" in no_key.value.message
    with pytest.raises(UpdraftUnavailableError) as no_url:
        benches.get_updraft(Settings())
    assert no_url.value.detail == {"missing": "url"}
    assert suites.get_optional_updraft(Settings(updraft_url=URL)) is None
    assert suites.get_optional_updraft(Settings(updraft_url=URL, updraft_api_key=KEY)) is not None


async def test_the_api_says_a_refused_key_is_a_bad_gateway_never_a_401():
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(benches.router, prefix="/api/v1")
    recorder = Recorder(
        httpx.Response(401, json={"message": "Unauthorized"}),
        httpx.Response(403, json={"message": "Forbidden"}),
    )
    application.dependency_overrides[benches.get_updraft] = lambda: keyed(recorder)
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        rejected = await ac.get("/api/v1/benchmark-catalog")
        scoped = await ac.get("/api/v1/benchmark-catalog")
    assert rejected.status_code == 502
    assert rejected.json()["error"]["code"] == "updraft_key_rejected"
    assert scoped.status_code == 502
    assert scoped.json()["error"]["code"] == "updraft_scope_missing"
    assert scoped.json()["error"]["detail"]["scope"] == "benchmark:read"


# --------------------------------------------------------------------------- #
# /settings/updraft
# --------------------------------------------------------------------------- #


@pytest.fixture
def secrets(monkeypatch) -> FakeSecrets:
    fake = FakeSecrets()
    real = updraft_key.key_store

    def fake_store(settings: Settings) -> SecretsManagerKeyStore | None:
        return store(fake) if real(settings) is not None else None

    monkeypatch.setattr(updraft_key, "key_store", fake_store)
    monkeypatch.setattr(settings_router, "key_store", fake_store)
    return fake


def settings_client(settings: Settings) -> httpx.AsyncClient:
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(settings_router.router, prefix="/api/v1")
    from nimbus.config import get_settings

    application.dependency_overrides[get_settings] = lambda: settings
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://testserver"
    )


@pytest.fixture
async def deployed(secrets) -> AsyncIterator[httpx.AsyncClient]:
    async with settings_client(
        Settings(updraft_url=URL, updraft_api_key_secret=SECRET, updraft_api_url="https://x/prod")
    ) as ac:
        yield ac


async def test_a_deployed_stack_shows_and_sets_its_key_write_only(deployed, secrets, caplog):
    caplog.set_level(logging.DEBUG)
    before = (await deployed.get("/api/v1/settings/updraft")).json()
    assert before == {
        "url": URL,
        "auth": "sigv4",
        "sigv4_fallback": True,
        "api_key": {
            "configured": False,
            "valid": None,
            "prefix": None,
            "set_at": None,
            "source": None,
        },
        "can_set_key": True,
        "scopes": ["benchmark:dispatch", "benchmark:read", "benchmark:validate"],
    }
    answer = await deployed.put("/api/v1/settings/updraft/api-key", json={"api_key": f" {KEY} "})
    assert answer.status_code == 200
    body = answer.json()
    assert body["auth"] == "api_key"
    assert body["api_key"]["configured"] is True
    assert body["api_key"]["prefix"] == "upd_live" and body["api_key"]["source"] == "secret"
    assert datetime.fromisoformat(body["api_key"]["set_at"]).tzinfo == UTC
    assert KEY not in answer.text
    assert json.loads(secrets.puts[0]["SecretString"]) == {"apiKey": KEY}
    after = await deployed.get("/api/v1/settings/updraft")
    assert after.json()["api_key"]["prefix"] == "upd_live" and KEY not in after.text
    assert KEY not in caplog.text


@pytest.mark.parametrize("body", [{}, {"api_key": ""}, {"api_key": "two words"}, {"api_key": 7}])
async def test_a_key_that_cannot_be_one_is_refused(deployed, secrets, body):
    answer = await deployed.put("/api/v1/settings/updraft/api-key", json=body)
    assert answer.status_code == 400
    assert answer.json()["error"]["detail"] == {"field": "api_key"}
    assert "two words" not in answer.text
    assert secrets.puts == []


async def test_a_key_from_the_environment_is_changed_there(secrets):
    async with settings_client(
        Settings(updraft_url=URL, updraft_api_key=KEY, updraft_api_key_secret=SECRET)
    ) as ac:
        shown = (await ac.get("/api/v1/settings/updraft")).json()
        refused = await ac.put("/api/v1/settings/updraft/api-key", json={"api_key": "new"})
    assert shown["api_key"] == {
        "configured": True,
        "valid": True,
        "prefix": "upd_live",
        "set_at": None,
        "source": "environment",
    }
    assert shown["can_set_key"] is False and shown["auth"] == "api_key"
    assert refused.status_code == 409
    assert refused.json()["error"]["detail"] == {"source": "environment"}


async def test_a_server_with_no_secret_cannot_keep_a_key(secrets):
    async with settings_client(Settings()) as ac:
        shown = (await ac.get("/api/v1/settings/updraft")).json()
        refused = await ac.put("/api/v1/settings/updraft/api-key", json={"api_key": KEY})
    assert shown["auth"] == "none" and shown["can_set_key"] is False
    assert refused.status_code == 400
    assert refused.json()["error"]["code"] == "updraft_key_store_unavailable"


async def test_the_settings_routes_are_mounted(client):
    answer = await client.get("/api/v1/settings/updraft")
    assert answer.status_code == 200 and answer.json()["auth"] == "none"


def test_a_secret_without_a_creation_date_still_reads():
    fake = FakeSecrets(json.dumps({"apiKey": KEY}))
    fake.get_secret_value = lambda SecretId: {"SecretString": fake.value}  # type: ignore[method-assign]
    assert store(fake).get() == StoredKey(KEY, "secret", None)


# --------------------------------------------------------------------------- #
# Review fixes: where a key may go, and what can be one
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost.example.com",
        "http://127.0.0.1.example.com",
        "http://updraft.example.com",
        "https://user:pw@updraft.example.com",
        "https://updraft.example.com@evil.example",
        "https://updraft.example.com/?next=x",
        "https://updraft.example.com/#frag",
        "https://",
        "ftp://updraft.example.com",
        "https://updraft.example.com:notaport",
    ],
)
def test_a_deceptive_or_unsafe_url_is_refused(url):
    with pytest.raises(ValueError):
        contract.checked_base_url(url)
    with pytest.raises(ValidationError):
        Settings(updraft_url=url)


@pytest.mark.parametrize(
    "url",
    [
        "https://updraft.example.com",
        "http://localhost:3000",
        "http://127.0.0.1:8080",
        "http://[::1]:9",
    ],
)
def test_https_or_exact_loopback_is_accepted(url):
    assert contract.checked_base_url(url) == url


def test_same_updraft_compares_origin_and_base_not_prefixes():
    assert contract.same_updraft(f"{URL}/api/benchmark/jobs", f"{URL}/")
    assert contract.same_updraft("https://UPDRAFT.example.com:443", URL)
    assert not contract.same_updraft("https://updraft.example.com.evil.example", URL)
    assert not contract.same_updraft("http://updraft.example.com", URL)
    assert not contract.same_updraft(f"{URL}:8443", URL)
    assert not contract.same_updraft(f"{URL}/other", URL)
    assert not contract.same_updraft("https://u:p@updraft.example.com", URL)
    assert not contract.same_updraft("https://x:bad", URL)


@pytest.mark.parametrize(
    "key", ["kéy_0123456789abcdef", "upd_live_0123456\u00a0", "short_key", "a" * 513]
)
def test_a_key_must_be_an_ascii_token(key):
    assert not contract.key_ok(key)
    assert contract.key_prefix(key) is None  # no part of an invalid value is shown
    with pytest.raises(contract.UpdraftKeyInvalidError) as raised:
        contract.headers(key)
    assert key not in raised.value.message and key[:4] not in raised.value.message


def test_an_invalid_key_is_never_handed_to_the_http_client():
    recorder = Recorder()
    with pytest.raises(contract.UpdraftKeyInvalidError):
        UpdraftClient(
            URL,
            "us-east-1",
            api_key="kéy_0123456789abcdef",
            http=httpx.Client(transport=httpx.MockTransport(recorder)),
        )
    assert recorder.requests == []


def test_every_key_source_is_checked_before_use(secrets):
    with pytest.raises(contract.UpdraftKeyInvalidError) as env:
        benches.get_updraft(Settings(updraft_url=URL, updraft_api_key="kéy_0123456789abcdef"))
    assert env.value.detail == {"source": "NIMBUS_UPDRAFT_API_KEY"}
    secrets.value = json.dumps({"apiKey": "tiny"})
    with pytest.raises(contract.UpdraftKeyInvalidError) as stored:
        benches.get_updraft(Settings(updraft_url=URL, updraft_api_key_secret=SECRET))
    assert "Settings" in stored.value.detail["source"]
    with pytest.raises(contract.UpdraftKeyInvalidError):
        store(FakeSecrets()).put("tiny")


async def test_an_invalid_stored_key_is_shown_as_such_and_not_at_all(deployed, secrets):
    secrets.value = json.dumps({"apiKey": "tiny"})
    shown = (await deployed.get("/api/v1/settings/updraft")).json()["api_key"]
    assert shown["configured"] is True and shown["valid"] is False
    assert shown["prefix"] is None
