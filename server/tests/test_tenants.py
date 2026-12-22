"""Tenants (#150): two users on one table, each reaching only its own through the routes."""

from __future__ import annotations

import ast
import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from botocore.exceptions import ClientError
from fastapi import Depends, FastAPI, Request

import nimbus
from nimbus.agentjobs import updraft as contract
from nimbus.agentjobs import updraft_key
from nimbus.agentjobs.benches import BenchStore, bench_key
from nimbus.agentjobs.schemas import JobFinished
from nimbus.agentjobs.store import AgentJobStore
from nimbus.agentjobs.suites import suite_key
from nimbus.agentjobs.validation_runs import RunStore
from nimbus.agentjobs.validations import ValidationStore, validation_pk
from nimbus.config import Settings, get_settings
from nimbus.errors import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    register_exception_handlers,
)
from nimbus.mcpserver import shared
from nimbus.mcpserver.grant import Grant, KeyUser
from nimbus.routers import agent_jobs, benches, suites
from nimbus.routers import settings as settings_router
from nimbus.tenants import InstallationClaims, Tenant, listing, scoped, tenant_of
from tests.fake_table import FakeTable
from tests.test_agentjobs import detail
from tests.test_benches import FakeUpdraft, full
from tests.test_suites import titled

ADA, BOB = "ada-sub", "b0b-1111-2222"  # Ada is the stack's owner.
KEY = "upd_live_0123456789abcdef"


def issued(installation: str, secret: str = "b") -> str:
    """A key as Updraft issues one."""
    return f"updraft_tr_{installation}_{'a' * 16}_{secret * 64}"


@pytest.fixture
def table(monkeypatch) -> FakeTable:
    table = FakeTable()
    for module in ("evals.ddb_reader", "routers.benches", "routers.suites", "routers.agent_jobs"):
        monkeypatch.setattr(f"nimbus.{module}.build_table", lambda name, region: table)
    return table


def make_app(settings: Settings, *, updraft: bool = True) -> FastAPI:
    """The real routes and stores; ``x-sub`` stands in for the token ``require_auth`` checks."""

    async def signed_in(request: Request) -> None:
        request.state.user = {"sub": request.headers.get("x-sub", "")}

    app = FastAPI()
    register_exception_handlers(app)
    for router in (benches.router, suites.router, agent_jobs.router, settings_router.router):
        app.include_router(router, prefix="/api/v1", dependencies=[Depends(signed_in)])
    app.dependency_overrides[get_settings] = lambda: settings
    if updraft:
        fake = FakeUpdraft()
        fake.catalog = titled()
        app.dependency_overrides[benches.get_updraft] = fake.client
        app.dependency_overrides[suites.get_optional_updraft] = fake.client
    return app


def caller(app: FastAPI, sub: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver/api/v1",
        headers={"x-sub": sub},
    )


@pytest.fixture
def app(table) -> FastAPI:
    return make_app(Settings(eval_table="t", owner_sub=ADA))


async def build(client: httpx.AsyncClient, bench_id: str = "pilot") -> None:
    made = await client.post("/benches", json={"benchmark_id": bench_id, "workflow": "build"})
    assert made.status_code == 201, made.text
    task = {"id": "t0", "issue": 17}
    assert (await client.post(f"/benches/{bench_id}/tasks", json=task)).status_code == 200


def finished(tenant_id: str, job_id: str, **overrides: Any) -> JobFinished:
    return JobFinished.model_validate(
        detail(stack="updraft", tenantId=tenant_id, jobId=job_id, **overrides)
    )


# -- the routes -- #


@pytest.mark.parametrize(("owner", "other"), [(ADA, BOB), (BOB, ADA)])
async def test_one_tenants_benches_and_suites_are_not_there_for_another(app, owner, other):
    async with caller(app, owner) as mine, caller(app, other) as theirs:
        await build(mine)
        saved = await mine.post("/suites", json={"suite_id": "core", "bench": "pilot"})
        assert saved.status_code == 201

        assert (await theirs.get("/benches")).json()["items"] == []
        assert (await theirs.get("/suites")).json()["items"] == []
        assert (await theirs.get("/agent-jobs/benchmarks")).json()["items"] == []
        for method, path, body in (
            ("GET", "/benches/pilot", None),
            ("POST", "/benches/pilot/teams", {"name": "flash"}),
            ("POST", "/benches/pilot/tasks", {"id": "t1", "issue": 17}),
            ("POST", "/benches/pilot/preflight", None),
            ("POST", "/benches/pilot/dispatch", {}),
            ("POST", "/benches/pilot/validate", {}),
            ("POST", "/benches/pilot/validations", {}),
            ("GET", "/suites/core", None),
            ("GET", "/suites/core/revisions/latest", None),
            ("GET", "/suites/core/revisions/1/runs", None),
            ("POST", "/suites/core/revisions/1/launch", {}),
            ("POST", "/suites", {"suite_id": "x", "bench": "pilot"}),
            ("POST", "/suites", {"suite_id": "x", "from": {"suite_id": "core"}}),
            ("GET", "/agent-jobs/benchmarks/pilot", None),
        ):
            answer = await theirs.request(method, path, json=body)
            assert answer.status_code == 404, (method, path, answer.text)
        assert len((await mine.get("/benches")).json()["items"]) == 1
        assert len((await mine.get("/benches/pilot")).json()["tasks"]) == 1

        # The same ids are free to the other tenant, and are another bench.
        await build(theirs)
        await theirs.post("/benches/pilot/teams", json={"name": "flash"})
        assert (await mine.get("/benches/pilot")).json()["teams"] == []


@pytest.mark.parametrize("sub", [ADA, BOB])
async def test_an_id_cannot_spell_another_tenants_key(app, sub):
    async with caller(app, BOB) as bob, caller(app, sub) as client:
        await build(bob)
        await bob.post("/suites", json={"suite_id": "core", "bench": "pilot"})
        for path in (
            "/benches/T%23b0b-1111-2222%23pilot",
            "/suites/T%23b0b-1111-2222%23core",
            "/suites/T%23b0b-1111-2222%23core/revisions/1",
            "/agent-jobs/benchmarks/T%23b0b-1111-2222%23pilot",
        ):
            assert (await client.get(path)).status_code == 404, path


async def test_no_request_says_which_tenant_it_is_for(app):
    async with caller(app, BOB) as bob, caller(app, ADA) as ada:
        await build(bob)
        for query in ({"tenant": BOB}, {"tenant_id": BOB}):
            assert (await ada.get("/benches", params=query)).json()["items"] == []
        headers = {"x-tenant": BOB, "tenant": BOB}
        assert (await ada.get("/benches/pilot", headers=headers)).status_code == 404


async def test_jobs_follow_the_updraft_installation_that_ran_them(app, table):
    jobs = AgentJobStore(table)
    jobs.put(finished("1", "ours"))
    jobs.put(finished("2", "acmes"))
    InstallationClaims(table).claim("2", BOB)

    async with caller(app, ADA) as ada, caller(app, BOB) as bob:

        async def listed(client: httpx.AsyncClient) -> set[str]:
            return {job["id"] for job in (await client.get("/agent-jobs")).json()["items"]}

        assert await listed(ada) == {"updraft#ours"}
        assert await listed(bob) == {"updraft#acmes"}
        assert (await ada.get("/agent-jobs/updraft%23acmes")).status_code == 404
        assert (await bob.get("/agent-jobs/updraft%23acmes")).status_code == 200
        assert (await bob.get("/agent-jobs/updraft%23ours")).status_code == 404


async def test_grading_recorded_in_one_tenant_is_not_in_another(app, table):
    body = {"tasks": [{"task_id": "t0", "validation": "a" * 64, "sha": "b" * 40}]}
    async with caller(app, BOB) as bob:
        answer = await bob.put("/agent-jobs/benchmarks/pilot/grading", json=body)
        assert answer.status_code == 200, answer.text
    assert {i["pk"] for i in table.items if "grading" in i} == {f"BENCHMARK#T#{BOB}#pilot"}


async def test_a_sign_in_that_names_no_user_gets_nothing(app):
    for sub in ("", "default", "a#b"):
        async with caller(app, sub) as nobody:
            assert (await nobody.get("/benches")).status_code == 403, sub


async def test_until_an_owner_is_named_everyone_shares_what_there_is(table):
    before, after = (make_app(Settings(eval_table="t", owner_sub=o)) for o in (None, ADA.upper()))
    async with caller(before, BOB) as bob, caller(before, ADA) as ada:
        await build(bob)
        assert (await ada.get("/benches/pilot")).status_code == 200
    assert "BENCHMARK#pilot" in {i["pk"] for i in table.items}
    async with caller(after, BOB) as bob, caller(after, ADA) as ada:
        assert (await ada.get("/benches/pilot")).status_code == 200
        assert (await bob.get("/benches/pilot")).status_code == 404


# -- stored items -- #


def test_the_default_tenants_keys_are_the_ones_from_before_tenants():
    assert bench_key("pilot") == "BENCHMARK#pilot"
    assert suite_key("core") == "BENCHSUITE#core"
    assert validation_pk("k") == "VALIDATION#k"
    assert listing("BENCHMARK", "default") == "BENCHMARK"
    # IAM names every tenant's evidence by the partition, or one tenant's by its prefix.
    assert validation_pk("k", "acme") == "VALIDATION#T#acme#k"
    with pytest.raises(NotFoundError):
        scoped("BENCHMARK", "acme", "a#b")
    for bad in ("Acme", "a#b", "", "-a", "a" * 65, "acme\n"):
        with pytest.raises(BadRequestError):
            scoped("BENCHMARK", bad, "x")


def test_the_same_fixture_is_validated_in_each_tenant():
    table = FakeTable()
    item = {"sk": "CURRENT", "digest": "d", "record": json.dumps({"status": "ok", "ok": True})}
    table.put_item(Item={**item, "pk": validation_pk("k")})
    assert ValidationStore(table).current("k") is not None
    assert ValidationStore(table, tenant="acme").current("k") is None
    RunStore(table, tenant="acme").change("k", lambda run: {"run_id": "r"})
    assert RunStore(table).get("k") is None


def test_every_store_the_server_makes_is_told_whose_it_is():
    """A store left without a tenant would be the default one's, whoever asked."""
    scoped_stores = {"BenchStore", "SuiteStore", "GradeStore", "ValidationStore"}
    missing = []
    for path in Path(nimbus.__file__).parent.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        names = scoped_stores | ({"RunStore"} if "validation_runs import" in text else set())
        for node in ast.walk(ast.parse(text)):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            told = {keyword.arg for keyword in node.keywords}
            wanted = "sees" if node.func.id == "AgentJobStore" else "tenant"
            if node.func.id in names | {"AgentJobStore"} and wanted not in told:
                missing.append(f"{path.name}:{node.func.id}")
    # The ingest function only writes jobs; it reads none for anyone.
    assert missing == ["lambda_app.py:AgentJobStore"]


def test_a_page_of_other_tenants_jobs_is_not_the_end():
    class Pages:
        asked: list[Any] = []

        def query(self, **query: Any) -> dict[str, Any]:
            self.asked.append(query.get("ExclusiveStartKey"))
            n = len(self.asked)
            item = {"pk": f"AGENTJOB#s#{n}", "GSI1SK": str(n), "id": n, "tenant_id": str(n)}
            return {"Items": [item], **({"LastEvaluatedKey": item} if n < 4 else {})}

    pages = Pages()
    store = AgentJobStore(pages, sees=lambda job: job["tenant_id"] == "3")
    found, cursor = store.page(limit=1)
    assert [job["id"] for job in found] == [3] and cursor
    assert pages.asked[0] is None and len(pages.asked) == 3
    assert store.page(limit=1) == ([], None)


async def test_a_cursor_never_names_a_job_the_caller_may_not_see(app, table):
    """The page is cut on another tenant's job, after one of the caller's."""
    jobs = AgentJobStore(table)
    InstallationClaims(table).claim("2", BOB)
    for minute, (owner, job_id) in enumerate(
        [("1", "ours-1"), ("2", "secret-1"), ("2", "secret-2"), ("1", "ours-2")]
    ):
        at = f"2026-12-01T10:{minute:02d}:00.000Z"
        jobs.put(finished(owner, job_id, finishedAt=at))
    async with caller(app, ADA) as ada:
        found: list[str] = []
        cursor = None
        for _ in range(9):
            query = {"limit": 2, **({"cursor": cursor} if cursor else {})}
            page = (await ada.get("/agent-jobs", params=query)).json()
            found += [job["id"] for job in page["items"]]
            cursor = page["next_cursor"]
            if cursor is None:
                break
            named = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
            assert "secret" not in named and "ours" in named
    assert found == ["updraft#ours-2", "updraft#ours-1"]


# -- whose an installation is -- #


def test_an_installation_is_one_users_for_good(monkeypatch):
    table = FakeTable()
    claims = InstallationClaims(table)
    assert claims.tenant("default") == Tenant()
    claims.claim("7", BOB)
    claims.claim("7", BOB)
    with pytest.raises(ConflictError):
        claims.claim("7", "eve")
    claims.claim("8", "eve")
    assert claims.tenant("default").installations == {"7", "8"}
    assert claims.tenant(BOB) == Tenant(BOB, frozenset({"7"}))
    settings = Settings(owner_sub=ADA)
    assert tenant_of(settings, BOB) == Tenant()  # no table: a local server

    # A claim made beside another is made again on top of it, and never over it.
    real, raced = table.put_item, []

    def race(**given: Any) -> Any:
        if not raced:
            raced.append(True)
            InstallationClaims(table).claim("9", "eve")
        return real(**given)

    monkeypatch.setattr(table, "put_item", race)
    with pytest.raises(ConflictError):
        claims.claim("9", BOB)
    assert claims.tenant("eve").installations == {"8", "9"}

    def refuse(code: str) -> Any:
        def put(**given: Any) -> None:
            raise ClientError({"Error": {"Code": code}}, "PutItem")

        return put

    monkeypatch.setattr(table, "put_item", refuse("ConditionalCheckFailedException"))
    with pytest.raises(ConflictError):
        claims.claim("10", BOB)
    monkeypatch.setattr(table, "put_item", refuse("AccessDeniedException"))
    with pytest.raises(ClientError):
        claims.claim("10", BOB)


# -- each user's Updraft key -- #


class Secrets:
    """Secrets Manager: only the stack's own secret is there from the start."""

    def __init__(self) -> None:
        self.values: dict[str, str | None] = {"stack-key": None}

    def get_secret_value(self, SecretId: str) -> dict[str, Any]:  # noqa: N803
        if self.values.get(SecretId) is None:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "GetSecretValue")
        return {"SecretString": self.values[SecretId]}

    def put_secret_value(self, SecretId: str, SecretString: str) -> None:  # noqa: N803
        if SecretId not in self.values:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "PutSecretValue")
        self.values[SecretId] = SecretString

    def create_secret(self, Name: str, Description: str, SecretString: str) -> None:  # noqa: N803
        assert Name not in self.values
        self.values[Name] = SecretString


BOBS_SECRET = f"/nimbus/s/tenant/{BOB}/updraft-api-key"


@pytest.fixture
def updraft(monkeypatch) -> FakeUpdraft:
    """Updraft at the end of every client the server makes; it refuses ``updraft.unknown``."""
    fake = FakeUpdraft()
    fake.catalog = titled()
    fake.unknown = set()

    def answer(request: httpx.Request) -> httpx.Response:
        if request.headers[contract.API_KEY_HEADER] in fake.unknown:
            return httpx.Response(401, json={})
        return fake.handler(request)

    real = benches.UpdraftClient
    http = httpx.Client(transport=httpx.MockTransport(answer))
    for module in (benches, settings_router):
        monkeypatch.setattr(
            module, "UpdraftClient", lambda url, api_key: real(url, api_key=api_key, http=http)
        )
    return fake


def deployed(**given: Any) -> Settings:
    return Settings(
        **{
            "eval_table": "t",
            "owner_sub": ADA,
            "updraft_url": "https://updraft.example",
            "updraft_api_key_secret": "stack-key",
            "tenant_secret_prefix": "/nimbus/s/tenant",
            **given,
        }
    )


@pytest.fixture
def secrets(monkeypatch) -> Secrets:
    secrets = Secrets()
    monkeypatch.setattr("boto3.client", lambda service, **_: secrets)
    updraft_key.clear_cache()
    yield secrets
    updraft_key.clear_cache()


@pytest.mark.parametrize("stack_key", ["environment", "secret"])
async def test_a_user_never_sends_or_replaces_the_owners_updraft_key(
    table, secrets, updraft, stack_key
):
    owners = issued("1")
    settings = deployed(**({"updraft_api_key": owners} if stack_key == "environment" else {}))
    secrets.values["stack-key"] = json.dumps({"apiKey": owners})
    app = make_app(settings, updraft=False)
    async with caller(app, ADA) as ada, caller(app, BOB) as bob:
        assert (await ada.get("/settings/updraft")).json()["auth"] == "api_key"
        before = (await bob.get("/settings/updraft")).json()
        assert before["auth"] == "none" and before["can_set_key"] is True
        assert before["api_key"]["prefix"] is None
        refused = await bob.get("/benchmark-catalog")
        assert refused.json()["error"]["detail"] == {"missing": "api_key"}

        for own in (issued("2"), issued("2", "c")):  # made, then rotated
            put = await bob.put("/settings/updraft/api-key", json={"api_key": own})
            assert put.status_code == 200 and put.json()["auth"] == "api_key", put.text
            assert json.loads(secrets.values[BOBS_SECRET]) == {"apiKey": own}
    assert json.loads(secrets.values["stack-key"]) == {"apiKey": owners}
    assert updraft_key.key_store(Settings(updraft_api_key_secret="stack-key"), BOB) is None


async def test_a_key_makes_its_installation_the_users_only_when_updraft_accepts_it(
    table, secrets, updraft
):
    app = make_app(deployed(), updraft=False)
    secrets.values["stack-key"] = json.dumps({"apiKey": issued("1")})
    AgentJobStore(table).put(finished("2", "secret"))
    InstallationClaims(table).claim("5", "eve")
    updraft.unknown = {issued("2")}

    async def refused(key: str, status: int) -> None:
        answer = await bob.put("/settings/updraft/api-key", json={"api_key": key})
        assert answer.status_code == status, answer.text
        assert BOBS_SECRET not in secrets.values
        assert (await bob.get("/agent-jobs")).json()["items"] == []
        assert InstallationClaims(table).tenant("default").installations == {"5"}

    async with caller(app, BOB) as bob:
        await refused(issued("2"), 502)  # written by hand: Updraft does not know it
        await refused(issued("1"), 409)  # the owner's installation
        await refused(issued("5"), 409)  # another user's
        await refused(KEY, 409)  # does not say
        updraft.unknown = set()
        put = await bob.put("/settings/updraft/api-key", json={"api_key": issued("2")})
        assert put.status_code == 200
        assert len((await bob.get("/agent-jobs")).json()["items"]) == 1

    # An owner's key that does not say whose it is could be of any installation.
    updraft_key.clear_cache()
    secrets.values["stack-key"] = json.dumps({"apiKey": KEY})
    eve = Tenant("eve", frozenset({"5"}))
    with pytest.raises(contract.UpdraftInstallationError):
        updraft_key.claim(deployed(), eve, issued("6"), lambda: None)


async def test_a_key_cannot_be_checked_without_updrafts_url(table, secrets):
    app = make_app(deployed(updraft_url=None), updraft=False)
    async with caller(app, BOB) as bob:
        put = await bob.put("/settings/updraft/api-key", json={"api_key": issued("2")})
    assert put.status_code == 409 and BOBS_SECRET not in secrets.values


async def test_no_job_is_started_whose_result_would_be_someone_elses(table, secrets, updraft):
    app = make_app(deployed(), updraft=False)
    secrets.values["stack-key"] = json.dumps({"apiKey": issued("2")})
    secrets.values[BOBS_SECRET] = json.dumps({"apiKey": issued("3")})
    BenchStore(table).create(full(benchmark_id="pilot"))
    BenchStore(table, tenant=BOB).create(full(benchmark_id="pilot"))
    InstallationClaims(table).claim("2", BOB)
    async with caller(app, ADA) as ada, caller(app, BOB) as bob:
        for client in (ada, bob):  # Bob's installation; and one Bob never claimed
            answer = await client.post("/benches/pilot/dispatch", json={})
            assert answer.status_code == 409, answer.text
            assert answer.json()["error"]["code"] == "updraft_installation_not_owned"
            assert (await client.get("/settings/updraft")).json()["auth"] == "none"
        put = await ada.put("/settings/updraft/api-key", json={"api_key": issued("2")})
        assert put.status_code == 409
        assert updraft.posts() == []

        updraft_key.clear_cache()
        secrets.values["stack-key"] = json.dumps({"apiKey": issued("1")})
        secrets.values[BOBS_SECRET] = json.dumps({"apiKey": issued("2")})
        for client in (ada, bob):
            assert (await client.post("/benches/pilot/dispatch", json={})).status_code == 200
        assert updraft.posts()


def test_an_mcp_keys_user_is_their_tenant(table, secrets):
    settings = deployed(updraft_api_key=KEY)

    def connected(sub: str) -> bool:
        user = KeyUser(sub=sub, username=sub)
        grant = Grant(key_id="k", label="l", scopes=("bench:read",), user=user)
        return shared.updraft_connected(shared.ToolContext(grant, settings, None, "cid"))

    assert connected(ADA) is True
    assert connected(BOB) is False


def test_the_installation_a_key_does_not_name():
    assert contract.installation_of(issued("42")) == "42"
    for other in (KEY, issued("0"), issued("4") + "0", "x" + issued("4")):
        assert contract.installation_of(other) is None
    # Nobody has claimed any: there is nobody whose jobs it could start.
    assert Tenant().owns(None) is True
    assert Tenant(installations=frozenset({"2"})).owns(None) is False
    assert Tenant(BOB, frozenset({"2"})).owns(None) is False
