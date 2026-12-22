"""Tenants (#150): two teams on one table, each reaching only its own through the routes."""

from __future__ import annotations

import ast
import base64
import io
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
from nimbus.agentjobs.suites import SuiteStore, suite_key
from nimbus.agentjobs.validation_runs import RunStore
from nimbus.agentjobs.validations import ValidationStore, validation_pk
from nimbus.cli import keys_commands, tenants_commands
from nimbus.cli.main import main
from nimbus.config import Settings, get_settings
from nimbus.errors import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    register_exception_handlers,
)
from nimbus.mcpserver import shared
from nimbus.mcpserver.grant import Grant, KeyUser
from nimbus.routers import agent_jobs, benches, suites
from nimbus.routers import settings as settings_router
from nimbus.tenants import Tenant, TenantStore, listing, scoped
from tests.fake_table import FakeTable
from tests.test_agentjobs import detail
from tests.test_benches import FakeUpdraft, full
from tests.test_suites import titled

ADA, BOB = "ada-sub", "bob-sub"  # Ada is assigned to nobody's tenant; Bob is in acme.
KEY = "upd_live_0123456789abcdef"


def issued(installation: str) -> str:
    """A key as Updraft issues one."""
    return f"updraft_tr_{installation}_{'a' * 16}_{'b' * 64}"


@pytest.fixture
def table(monkeypatch) -> FakeTable:
    table = FakeTable()
    for module in ("evals.ddb_reader", "routers.benches", "routers.suites", "routers.agent_jobs"):
        monkeypatch.setattr(f"nimbus.{module}.build_table", lambda name, region: table)
    tenants = TenantStore(table)
    tenants.create("acme", "Acme")
    tenants.assign(BOB, "acme")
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
    return make_app(Settings(eval_table="t"))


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
            "/benches/T%23acme%23pilot",
            "/suites/T%23acme%23core",
            "/suites/T%23acme%23core/revisions/1",
            "/agent-jobs/benchmarks/T%23acme%23pilot",
        ):
            assert (await client.get(path)).status_code == 404, path


async def test_no_request_says_which_tenant_it_is_for(app):
    async with caller(app, BOB) as bob, caller(app, ADA) as ada:
        await build(bob)
        for query in ({"tenant": "acme"}, {"tenant_id": "acme"}):
            assert (await ada.get("/benches", params=query)).json()["items"] == []
        headers = {"x-tenant": "acme", "tenant": "acme"}
        assert (await ada.get("/benches/pilot", headers=headers)).status_code == 404


async def test_jobs_follow_the_updraft_installation_that_ran_them(app, table):
    jobs = AgentJobStore(table)
    jobs.put(finished("1", "ours"))
    jobs.put(finished("2", "acmes"))
    TenantStore(table).connect("acme", "2")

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
    assert {i["pk"] for i in table.items if "grading" in i} == {"BENCHMARK#T#acme#pilot"}


async def test_a_sign_in_that_names_no_user_and_a_lost_tenant_get_nothing(app, table):
    async with caller(app, "") as nobody:
        assert (await nobody.get("/benches")).status_code == 403
    table.put_item(Item={"pk": "TENANTMEMBER#eve", "sk": "META", "tenant": "gone"})
    async with caller(app, "eve") as eve:
        assert (await eve.get("/benches")).status_code == 403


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
    for bad in ("Acme", "a#b", "", "-a", "a" * 33, "acme\n"):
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
    TenantStore(table).connect("acme", "2")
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


# -- the registry -- #


def test_a_tenant_is_made_once_and_an_installation_is_one_tenants():
    store = TenantStore(FakeTable())
    store.create("acme")
    store.create("beta", "Beta")
    for taken in ("acme", "default"):
        with pytest.raises(ConflictError):
            store.create(taken)
    store.connect("acme", "7")
    assert store.of("someone").installations == {"7"}
    store.connect("beta", "7")
    assert store.tenants()["acme"]["installations"] == []
    assert store.tenants()["beta"] == {"name": "Beta", "installations": ["7"]}
    store.connect("default", "7")
    assert store.of("someone") == Tenant()
    for unknown in (lambda: store.connect("no", "1"), lambda: store.assign("u", "no")):
        with pytest.raises(NotFoundError):
            unknown()
    for bad in ("", "0", "updraft/7", "7\n"):
        with pytest.raises(BadRequestError):
            store.connect("acme", bad)
    store.assign("Sub-1", "acme")
    assert store.of("SUB-1").id == "acme"
    store.assign("sub-1", "default")
    assert store.of("sub-1").is_default


def test_a_change_made_beside_another_is_made_again_on_top_of_it(monkeypatch):
    table = FakeTable()
    store = TenantStore(table)
    real, raced = table.put_item, []

    def race(**given: Any) -> Any:
        if not raced:
            raced.append(True)
            TenantStore(table).create("beta")
        return real(**given)

    monkeypatch.setattr(table, "put_item", race)
    store.create("acme")
    assert set(store.tenants()) == {"acme", "beta"}

    def refuse(code: str) -> Any:
        def put(**given: Any) -> None:
            raise ClientError({"Error": {"Code": code}}, "PutItem")

        return put

    monkeypatch.setattr(table, "put_item", refuse("ConditionalCheckFailedException"))
    with pytest.raises(ConflictError):
        store.create("gamma")
    monkeypatch.setattr(table, "put_item", refuse("AccessDeniedException"))
    with pytest.raises(ClientError):
        store.create("gamma")


# -- each tenant's Updraft key -- #


class Secrets:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.made: list[str] = []

    def get_secret_value(self, SecretId: str) -> dict[str, Any]:  # noqa: N803
        if SecretId not in self.values:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "GetSecretValue")
        return {"SecretString": self.values[SecretId]}

    def put_secret_value(self, SecretId: str, SecretString: str) -> None:  # noqa: N803
        self.values[SecretId] = SecretString

    def create_secret(self, Name: str, Description: str) -> None:  # noqa: N803
        if Name in self.made:
            raise ClientError({"Error": {"Code": "ResourceExistsException"}}, "CreateSecret")
        self.made.append(Name)


@pytest.fixture
def secrets(monkeypatch) -> Secrets:
    secrets = Secrets()
    monkeypatch.setattr("boto3.client", lambda service, **_: secrets)
    updraft_key.clear_cache()
    yield secrets
    updraft_key.clear_cache()


@pytest.mark.parametrize("stack_key", ["environment", "secret"])
async def test_a_tenant_never_sends_or_replaces_the_stacks_updraft_key(table, secrets, stack_key):
    kept = {"updraft_api_key": KEY} if stack_key == "environment" else {}
    settings = Settings(
        eval_table="t",
        updraft_url="https://updraft.example",
        updraft_api_key_secret="stack-key",
        tenant_secret_prefix="/nimbus/s/tenant",
        **kept,
    )
    secrets.values["stack-key"] = json.dumps({"apiKey": KEY})
    app = make_app(settings, updraft=False)
    async with caller(app, ADA) as ada, caller(app, BOB) as bob:
        assert (await ada.get("/settings/updraft")).json()["auth"] == "api_key"
        before = (await bob.get("/settings/updraft")).json()
        assert before["auth"] == "none" and before["can_set_key"] is True
        assert before["api_key"]["prefix"] is None
        refused = await bob.get("/benchmark-catalog")
        assert refused.json()["error"]["detail"] == {"missing": "api_key"}

        TenantStore(table).connect("acme", "2")
        own = issued("2")
        put = await bob.put("/settings/updraft/api-key", json={"api_key": own})
        assert put.status_code == 200 and put.json()["auth"] == "api_key"
    assert json.loads(secrets.values["stack-key"]) == {"apiKey": KEY}
    assert json.loads(secrets.values["/nimbus/s/tenant/acme/updraft-api-key"]) == {"apiKey": own}
    assert updraft_key.key_store(Settings(updraft_api_key_secret="stack-key"), "acme") is None


def test_an_mcp_keys_user_is_in_their_tenant(table, secrets):
    settings = Settings(
        eval_table="t", updraft_url="https://u.example", updraft_api_key=KEY,
        tenant_secret_prefix="/nimbus/s/tenant",
    )  # fmt: skip

    def connected(sub: str) -> bool:
        user = KeyUser(sub=sub, username=sub)
        grant = Grant(key_id="k", label="l", scopes=("bench:read",), user=user)
        return shared.updraft_connected(shared.ToolContext(grant, settings, None, "cid"))

    assert connected(ADA) is True
    assert connected(BOB) is False


async def test_a_key_is_used_only_while_its_installation_is_the_tenants(
    table, secrets, monkeypatch
):
    settings = Settings(
        eval_table="t",
        updraft_url="https://updraft.example",
        updraft_api_key_secret="stack-key",
        tenant_secret_prefix="/nimbus/s/tenant",
    )
    updraft = FakeUpdraft()
    updraft.catalog = titled()
    real = benches.UpdraftClient
    http = httpx.Client(transport=httpx.MockTransport(updraft.handler))
    monkeypatch.setattr(
        benches, "UpdraftClient", lambda url, api_key: real(url, api_key=api_key, http=http)
    )
    tenants = TenantStore(table)
    acmes, secret = issued("2"), "/nimbus/s/tenant/acme/updraft-api-key"
    app = make_app(settings, updraft=False)

    def sent() -> int:
        return sum(r.method == "POST" for r in updraft.requests)

    async def refused(client: httpx.AsyncClient) -> None:
        answer = await client.post("/benches/pilot/dispatch", json={})
        assert answer.status_code == 409, answer.text
        assert answer.json()["error"]["code"] == "updraft_installation_not_owned"

    async with caller(app, ADA) as ada, caller(app, BOB) as bob:
        # Not connected yet: the key is not taken, and one already there is not used.
        put = await bob.put("/settings/updraft/api-key", json={"api_key": acmes})
        assert put.status_code == 409 and secret not in secrets.values
        secrets.values[secret] = json.dumps({"apiKey": acmes})
        BenchStore(table, tenant="acme").create(full(benchmark_id="pilot"))
        await refused(bob)
        assert (await bob.get("/settings/updraft")).json()["auth"] == "none"
        # Connected to another installation than the key's.
        tenants.connect("acme", "3")
        await refused(bob)
        assert sent() == 0

        tenants.connect("acme", "2")
        assert (await bob.post("/benches/pilot/dispatch", json={})).status_code == 200
        dispatched = sent()
        assert dispatched > 0

        # Rotating to another's key leaves the one that works.
        put = await bob.put("/settings/updraft/api-key", json={"api_key": issued("4")})
        assert put.status_code == 409
        assert json.loads(secrets.values[secret]) == {"apiKey": acmes}

        # The default tenant may use what nobody owns, and not what acme does.
        BenchStore(table).create(full(benchmark_id="pilot"))
        updraft_key.clear_cache()
        secrets.values["stack-key"] = json.dumps({"apiKey": acmes})
        await refused(ada)
        assert sent() == dispatched
        updraft_key.clear_cache()
        secrets.values["stack-key"] = json.dumps({"apiKey": issued("1")})
        assert (await ada.post("/benches/pilot/dispatch", json={})).status_code == 200


def test_the_installation_a_key_does_not_name():
    assert contract.installation_of(issued("42")) == "42"
    for other in (KEY, issued("0"), issued("4") + "0", "x" + issued("4")):
        assert contract.installation_of(other) is None
    # Nobody has claimed any: there is nobody whose jobs it could start.
    assert Tenant().owns(None) is True
    assert Tenant(installations=frozenset({"2"})).owns(None) is False
    assert Tenant("acme", frozenset({"2"})).owns(None) is False


# -- the command -- #


@pytest.fixture
def cli(table, secrets, monkeypatch):
    class Directory:
        def __init__(self, *_: Any) -> None: ...

        def find_by_email(self, email: str) -> KeyUser | None:
            return KeyUser(sub="eve", username="eve") if email == "eve@example.com" else None

    outputs = {"TableName": "t", "UserPoolId": "us-east-1_abc", "AccessGroupName": "g"}
    monkeypatch.setattr(keys_commands, "_outputs", lambda name, region: outputs)
    monkeypatch.setattr(keys_commands, "dynamodb_table", lambda name, region: table)
    monkeypatch.setattr(tenants_commands, "CognitoUserDirectory", Directory)
    for name in ("NIMBUS_EVAL_TABLE", "NIMBUS_AUTH_USER_POOL_ID"):
        monkeypatch.delenv(name, raising=False)

    def run(*argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        code = main(["tenants", *argv], stdout=out, stderr=err)
        return code, out.getvalue(), err.getvalue()

    return run


def test_the_command_makes_fills_and_lists_tenants(cli, table, secrets):
    on = ("--stack", "s")
    code, out, _ = cli("create", "beta", "--name", "Beta", "--json", *on)
    assert code == 0
    assert json.loads(out) == {"tenant": "beta", "secret": "/nimbus/s/tenant/beta/updraft-api-key"}
    assert secrets.made == ["/nimbus/s/tenant/beta/updraft-api-key"]
    code, _, err = cli("create", "beta", *on)
    assert code == 1 and "already exists" in err

    assert cli("assign", "beta", "--user", "eve@example.com", *on)[0] == 0
    assert TenantStore(table).of("eve").id == "beta"
    code, _, err = cli("assign", "beta", "--user", "no@example.com", *on)
    assert code == 1 and "no single user" in err
    assert cli("assign", "nope", "--user", "eve@example.com", *on)[0] == 1

    connect = ("connect", "beta", "--installation", "9")
    assert cli(*connect, *on)[0] == 0
    code, out, _ = cli("list", *on)
    assert code == 0 and "Beta" in out and "9" in out
    listed = json.loads(cli("list", "--json", *on)[1])["tenants"]
    assert {t["id"]: t["installations"] for t in listed} == {"acme": [], "beta": ["9"]}


def test_the_command_says_what_it_needs(cli, table, secrets, monkeypatch):
    assert cli("list")[0] == 2
    assert cli("create", "beta", "--table", "t")[0] == 2
    assert cli("assign", "acme", "--user", "eve@example.com", "--table", "t")[0] == 2
    assert cli("create", "Not An Id", "--stack", "s")[0] == 1
    assert secrets.made == []
    table.items.clear()
    code, out, err = cli("list", "--stack", "s")
    assert code == 0 and out == "" and "only the default tenant" in err

    def denied(**_: Any) -> None:
        raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "CreateSecret")

    monkeypatch.setattr(secrets, "create_secret", denied)
    code, _, err = cli("create", "beta", "--stack", "s")
    assert code == 1 and "AWS refused" in err
    assert TenantStore(table).tenants() == {}


def test_a_lost_tenant_is_refused_by_name(table):
    table.put_item(Item={"pk": "TENANTMEMBER#eve", "sk": "META", "tenant": "gone"})
    with pytest.raises(ForbiddenError):
        TenantStore(table).of("eve")
    assert BenchStore(table).tenant == SuiteStore(table).tenant == "default"
