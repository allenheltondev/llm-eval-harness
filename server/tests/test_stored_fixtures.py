"""Grading fixtures kept in Nimbus: what may be stored, who may read it back, and a bench's
task validated by one, over the real routes, MCP tools, broker and gates. Only S3, docker and
the microVM are not real."""

# ruff: noqa: F811 - the fixtures are imported, then named as parameters
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import logging
from dataclasses import replace
from typing import Any

import httpx
import pytest
from botocore.exceptions import ClientError
from fastapi import Depends, FastAPI, Request
from mcp.shared.memory import create_connected_server_and_client_session

from nimbus.agentjobs import fixture_store, fixtures, validation_runs
from nimbus.agentjobs.benches import BenchStore
from nimbus.agentjobs.fixture_store import FixtureFiles, FixtureStore, checked_files, fixture_id
from nimbus.agentjobs.validation_broker import Broker
from nimbus.agentjobs.validations import ValidationStore
from nimbus.auth import MCP_GRANT_SCOPE_KEY
from nimbus.cli import bench_fixture, bench_grading, remote
from nimbus.config import Settings, get_settings
from nimbus.errors import AppError, BadRequestError, NotFoundError, register_exception_handlers
from nimbus.mcpserver import server as server_module
from nimbus.mcpserver.backend import InProcessBackend
from nimbus.mcpserver.grant import local_grant
from nimbus.mcpserver.server import ServerDeps, build_server
from nimbus.mcpserver.tools import bench_dispatch, bench_reports
from nimbus.routers import benches
from nimbus.routers import fixtures as fixtures_router
from nimbus.routers.benches import get_validation_store
from nimbus.worker import bench_validator
from tests.fake_table import FakeTable
from tests.test_benches import FakeUpdraft
from tests.test_cli_bench_grading import (
    CHECK,
    INCREMENTAL,
    REFERENCE_PATCH,
    WHOLE,
    Repos,
    commit,
    git,
    repos,  # noqa: F401
)
from tests.test_mcpserver_bench_dispatch import call, refused
from tests.test_suites import make_app
from tests.test_validate_bench import (
    IMAGE,
    TOKEN,
    Machines,
    Secrets,
    docker,  # noqa: F401
    evidence_items,
)

BUCKET = "fixture-bucket"
ADA, BOB = "ada-sub", "b0b-1111-2222"


class S3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put_object(self, Bucket: str, Key: str, Body: bytes, ContentType: str) -> None:  # noqa: N803
        assert Bucket == BUCKET
        self.objects[Key] = Body

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        assert Bucket == BUCKET
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}


def file(text: str | bytes, executable: bool = False) -> dict[str, Any]:
    data = text.encode() if isinstance(text, str) else text
    return {"content": base64.b64encode(data).decode(), "executable": executable}


def case(**changes: Any) -> dict[str, Any]:
    files = {
        "hidden/hidden/check.sh": file(CHECK),
        "reference.patch": file(REFERENCE_PATCH),
        "faults/incremental.patch": file(INCREMENTAL),
        "faults/whole.patch": file(WHOLE),
        **changes,
    }
    return {path: found for path, found in files.items() if found is not None}


@pytest.fixture
def s3() -> S3:
    return S3()


@pytest.fixture
def table() -> FakeTable:
    return FakeTable()


def store(table: FakeTable, s3: S3, tenant: str = "default") -> FixtureStore:
    return FixtureStore(table, FixtureFiles(BUCKET, "us-east-1", tenant=tenant, client=s3))


# --------------------------------------------------------------------------- #
# What may be stored, and its id
# --------------------------------------------------------------------------- #


def test_the_id_is_of_every_path_content_and_executable_bit():
    same = dict(reversed(list(case().items())))
    others = [
        case(**{"hidden/hidden/check.sh": file(CHECK, executable=True)}),
        case(**{"hidden/hidden/check.sh": file(CHECK + "\n")}),
        case(**{"hidden/more.sh": file("")}),
        case(**{"faults/whole.patch": None}),
    ]
    assert fixture_id(checked_files(same)) == fixture_id(checked_files(case()))
    assert len({fixture_id(checked_files(files)) for files in (case(), *others)}) == 5


@pytest.mark.parametrize(
    "path",
    [
        "case.yaml",
        "hidden",
        "hidden/",
        "hidden/../x",
        "hidden//x",
        "hidden/./x",
        "hidden/.git/config",
        "hidden/.GIT/config",
        "hidden/a\\b",
        "hidden/a\nb",
        "hidden/a\0b",
        "/hidden/x",
        "faults/nested/x.patch",
        "hidden/" + "x" * 400,
        "hidden/\ud800",
    ],
)
def test_a_path_that_is_no_file_of_a_case_is_refused(path):
    with pytest.raises(BadRequestError, match="is not a fixture's file"):
        checked_files(case(**{path: file("x")}))


@pytest.mark.parametrize(
    ("files", "said"),
    [
        ([], "files must map"),
        ({}, "files must map"),
        (case(**{"hidden/hidden/check.sh": None}), "needs the hidden tests"),
        (case(**{"reference.patch": None}), "needs reference.patch"),
        (case(**{"hidden/x": {"content": "@@"}}), "not base64"),
        (case(**{"hidden/x": {}}), "not base64"),
        (case(**{"hidden/x": "text"}), "not base64"),
        (case(**{"hidden/x": {**file("a"), "mode": 1}}), "expected content"),
        (case(**{"hidden/x": {**file("a"), "executable": 1}}), "expected content"),
        (case(**{"hidden/hidden": file("a")}), "at the path of its directory"),
        (
            case(**{f"hidden/{n}": file("a") for n in range(fixtures.MAX_CASE_FILES)}),
            "at most",
        ),
        (
            case(**{f"faults/{n}.patch": file("a") for n in range(fixtures.MAX_FAULTS)}),
            "fault patches",
        ),
        (case(**{"hidden/x": file(b"a" * (fixture_store.MAX_BYTES + 1))}), "bytes in all"),
    ],
)
def test_an_upload_that_is_no_fixture_is_refused(files, said):
    with pytest.raises(BadRequestError, match=said):
        checked_files(files)


def test_a_frameworks_own_file_names_may_be_stored():
    path = "hidden/app/(group)/[id]/page test.tsx"
    assert path in checked_files(case(**{path: file("x")}))


def test_the_same_files_are_one_fixture_and_each_user_has_their_own(table, s3):
    mine = store(table, s3, ADA)
    kept, added = mine.add(case(), label="first", added_by="ada")
    again, added_again = mine.add(case(), label="second", added_by="ada")
    assert (added, added_again) == (True, False) and again == kept
    assert kept["hidden_files"] == 1 and kept["faults"] == 2 and kept["label"] == "first"
    assert mine.content(kept["id"]) == checked_files(case())

    theirs = store(table, s3, BOB)
    assert theirs.list() == [] and theirs.get(kept["id"]) is None
    with pytest.raises(NotFoundError):
        theirs.content(kept["id"])
    assert FixtureFiles(BUCKET, "r", tenant=BOB, client=s3).read(kept["id"]) is None
    # No name or content of a file is on the table.
    assert "check.sh" not in json.dumps(table.items)

    for crafted in ("../x", "", "A" * 64):
        with pytest.raises(NotFoundError):
            FixtureFiles(BUCKET, "r", tenant=BOB, client=s3).read(crafted)


# --------------------------------------------------------------------------- #
# The routes and the CLI
# --------------------------------------------------------------------------- #


def settings(bucket: str | None = BUCKET) -> Settings:
    return Settings(fixture_bucket=bucket)


def fixture_app(table: FakeTable, s3: S3, bucket: str | None = BUCKET) -> FastAPI:
    async def signed_in(request: Request) -> None:
        request.state.user = {"sub": request.headers.get("x-sub", ADA)}

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(fixtures_router.router, prefix="/api/v1", dependencies=[Depends(signed_in)])

    def bench_store(request: Request) -> BenchStore:
        return BenchStore(table, tenant=request.headers.get("x-sub", ADA))

    app.dependency_overrides[benches.get_bench_store] = bench_store
    app.dependency_overrides[get_settings] = lambda: settings(bucket)
    return app


@pytest.fixture(autouse=True)
def bucket(monkeypatch, s3):
    monkeypatch.setattr(FixtureFiles, "client", property(lambda self: self._client or s3))


def http(app: Any, sub: str = ADA) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver/api/v1",
        headers={"x-sub": sub},
    )


async def test_a_user_reads_back_their_own_and_each_read_is_logged(table, s3, caplog):
    app = fixture_app(table, s3)
    async with http(app) as ada, http(app, BOB) as bob:
        made = await ada.post("/fixtures", json={"files": case(), "label": "t1"})
        assert made.status_code == 201 and made.json()["added"] is True
        again = await ada.post("/fixtures", json={"files": case()})
        assert again.status_code == 200 and again.json()["id"] == made.json()["id"]
        listed = await ada.get("/fixtures")
        assert [item["label"] for item in listed.json()["items"]] == ["t1"]
        assert "check.sh" not in listed.text

        path = f"/fixtures/{made.json()['id']}/content"
        with caplog.at_level(logging.INFO, logger="nimbus.routers.fixtures"):
            read = await ada.get(path)
            assert read.json()["files"] == checked_files(case())
            assert read.headers["cache-control"] == "no-store"
            assert (await bob.get(path)).status_code == 404
        assert [r.getMessage() for r in caplog.records if r.name.startswith("nimbus")] == [
            f"Fixture {made.json()['id']} was read by {ADA}"
        ]
        assert (await bob.get("/fixtures")).json() == {"items": []}


async def test_an_mcp_key_uploads_and_lists_but_never_reads_content(table, s3):
    app = fixture_app(table, s3)
    kept, _ = store(table, s3, ADA).add(case(), label=None, added_by="ada")

    async def as_key(scope, receive, send):
        await app({**scope, MCP_GRANT_SCOPE_KEY: local_grant()}, receive, send)

    async with http(as_key) as key:
        assert (await key.get(f"/fixtures/{kept['id']}/content")).status_code == 403
        again = await key.post("/fixtures", json={"files": case()})
        assert (again.status_code, again.json()["id"]) == (200, kept["id"])
        assert len((await key.get("/fixtures")).json()["items"]) == 1


async def test_a_server_with_no_bucket_says_so(table, s3):
    async with http(fixture_app(table, s3, bucket=None)) as client:
        answer = await client.get("/fixtures")
    assert answer.status_code == 400
    assert answer.json()["error"]["code"] == "fixtures_unavailable"


async def run_cli(monkeypatch, app: FastAPI, **given: Any) -> tuple[str, str]:
    monkeypatch.setattr(remote, "transport", httpx.ASGITransport(app=app))
    target = remote.Login(url="http://localhost")
    args = argparse.Namespace(**{"json": False, "label": None, "target": target, **given})
    out, err = io.StringIO(), io.StringIO()
    assert await bench_fixture.fixture(args, out, err) == 0
    return out.getvalue(), err.getvalue()


async def test_the_cli_pushes_lists_and_pulls_a_directory(table, s3, tmp_path, monkeypatch):
    app = fixture_app(table, s3)
    source = tmp_path / "case"
    bench_fixture.write_directory(
        source, case(**{"hidden/run.sh": file("#!/bin/sh\n", executable=True)})
    )
    (source / "case.yaml").write_text("notes", encoding="utf-8")
    empty = await run_cli(monkeypatch, app, fixture_command="list")
    assert "no fixtures kept yet" in empty[1]

    push = {"fixture_command": "push", "directory": source}
    out, err = await run_cli(monkeypatch, app, **push, label="mine")
    found = out.strip()
    assert found == fixture_id(bench_fixture.read_directory(source)) and "2 faults" in err
    assert "kept already" in (await run_cli(monkeypatch, app, **push))[1]
    assert json.loads((await run_cli(monkeypatch, app, **push, json=True))[0])["id"] == found
    listed = (await run_cli(monkeypatch, app, fixture_command="list"))[0]
    assert found in listed and "mine" in listed

    pull = {"fixture_command": "pull", "id": found}
    await run_cli(monkeypatch, app, **pull, to=tmp_path / "back")
    assert fixture_id(bench_fixture.read_directory(tmp_path / "back")) == found
    assert not (tmp_path / "back" / "case.yaml").exists()
    with pytest.raises(AppError, match="exists already"):
        await run_cli(monkeypatch, app, **pull, to=tmp_path / "back")
    with pytest.raises(AppError, match="not a fixture's id"):
        await run_cli(monkeypatch, app, **{**pull, "id": "x"}, to=tmp_path / "other")


def test_a_directory_with_a_link_or_none_at_all_is_refused(tmp_path):
    source = tmp_path / "case"
    bench_fixture.write_directory(source, case())
    (source / "hidden" / "link").symlink_to("/etc/hostname")
    with pytest.raises(AppError, match="is a link"):
        bench_fixture.read_directory(source)
    with pytest.raises(AppError, match="is not a directory"):
        bench_fixture.read_directory(tmp_path / "nowhere")


# --------------------------------------------------------------------------- #
# A task's fixture, and its identity
# --------------------------------------------------------------------------- #


def stored_task(base: str, found: str, **changes: Any) -> dict[str, Any]:
    return {
        "id": "t1",
        "issue": 17,
        "base": base,
        "stored_fixture": found,
        "hidden_tests": {
            "command": "sh hidden/check.sh",
            "report": "report.xml",
            "expected_total": 2,
        },
        **changes,
    }


def test_a_stored_fixtures_task_needs_an_image_and_no_remote():
    task = fixtures.task_fixture(stored_task("a" * 40, "b" * 64), "t")
    assert not fixtures.missing_grading(task, {"image": IMAGE})
    assert fixtures.missing_grading(task, {"remote": "https://example.com/g"})
    key = fixtures.validation_key("o/r", task, {"image": IMAGE})
    other = fixtures.task_fixture(stored_task("a" * 40, "c" * 64), "t")
    assert key and key != fixtures.validation_key("o/r", other, {"image": IMAGE})
    # A remote it does not use changes nothing.
    both = {"image": IMAGE, "remote": "https://example.com/g"}
    assert fixtures.validation_key("o/r", task, both) == key


@pytest.mark.parametrize(
    ("changes", "said"),
    [
        ({"stored_fixture": "b" * 63}, "stored fixture's id"),
        ({"reference": "refs/x/y"}, "not with stored_fixture"),
        (
            {
                "fixture_source": {
                    "repo": "https://example.com/g",
                    "commit": "c" * 40,
                    "case_path": "cases/a",
                }
            },
            "not both",
        ),
    ],
)
def test_a_stored_fixture_stands_alone(changes, said):
    with pytest.raises(fixtures.FixtureError, match=said):
        fixtures.task_fixture(stored_task("a" * 40, "b" * 64, **changes), "t")


# --------------------------------------------------------------------------- #
# Validated end to end
# --------------------------------------------------------------------------- #


class Vms(Machines):
    """MicroVMs: each run is what its broker gives, worked, and reported to it."""

    host = validation_runs.MICROVM

    def __init__(self, table: FakeTable, s3: S3, secret: Any = None) -> None:
        super().__init__(table)
        self.broker = Broker(
            table,
            secret_id="grading",
            region="us-east-1",
            secrets=secret or Secrets({"token": TOKEN}),
            bucket=BUCKET,
            s3=s3,
        )
        self.given: dict[str, Any] = {}

    def run(self, index: int = -1, **changes: Any) -> dict[str, Any] | None:
        key, run_id = self.started[index]
        ref = {
            "tenant": self.tenants[index],
            "key": key,
            "run_id": run_id,
            "token": self.tokens[index],
        }
        self.given = self.broker.handle({**ref, "action": "start"})
        if not self.given["ok"]:
            return None
        # As it is on the wire.
        run = json.loads(json.dumps(self.given["run"]))
        self.report = bench_validator.work(run, {}, lambda: None)
        if changes:
            self.report["result"].update(changes)
        return self.broker.handle({**ref, "action": "finish", "report": self.report})


@pytest.fixture
def machines(table, s3, docker) -> Vms:
    return Vms(table, s3)


@pytest.fixture
def server(table, machines, monkeypatch):
    tools = [("bench", bench_dispatch), ("bench", bench_reports)]
    monkeypatch.setattr(server_module, "TOOL_MODULES", tools)
    monkeypatch.setattr(server_module, "requirement_met", lambda requires, ctx: True)
    app = make_app(table, FakeUpdraft())
    app.include_router(fixtures_router.router, prefix="/api/v1")
    app.dependency_overrides[benches.get_validation_starter] = lambda: machines
    app.dependency_overrides[get_settings] = settings
    backend = InProcessBackend(app, local_grant(), "cid")
    return build_server(local_grant(), ServerDeps(Settings(), backend, "cid"))


async def make(
    server, repos: Repos, table: FakeTable, s3: S3, command: str | None = None, **files: Any
) -> str:
    """A bench whose one task has a stored fixture, no grading remote anywhere."""
    kept, _ = store(table, s3).add(case(**files), label=None, added_by="allen")
    spec = {"benchmark_id": "b1", "workflow": "build", "grading": {"image": IMAGE}}
    await call(server, "create_bench", spec)
    await call(server, "add_bench_team", {"benchmark_id": "b1", "name": "flash"})
    tasks = [stored_task(repos.base, kept["id"])]
    if command:
        tasks[0]["hidden_tests"]["command"] = command
    await call(server, "add_bench_tasks", {"benchmark_id": "b1", "tasks": tasks})
    return kept["id"]


async def validated(server, machines: Vms, **changes: Any) -> dict[str, Any]:
    await call(server, "validate_bench", {"benchmark_id": "b1"})
    machines.run(**changes)
    done = await call(server, "validate_bench", {"benchmark_id": "b1"})
    return done["tasks"][0]


async def test_a_stored_fixture_is_validated_and_the_preflight_clears(
    server, repos, table, s3, machines, docker
):
    found = await make(server, repos, table, s3)
    before = await call(server, "preflight_bench", {"benchmark_id": "b1"})
    assert [b["code"] for b in before["blockers"]] == ["hidden_tests_not_validated"]

    task = await validated(server, machines)
    assert task["state"] == "validated", task
    gates = task["result"]["gates"]
    assert {gate: said["result"] for gate, said in gates.items()} == {
        gate: "pass" for gate in validation_runs.GATES
    }
    assert [(f["semantics"], f["caught"]) for f in gates["faults"]["runs"]] == [
        ("reference+fault", True),
        ("base+fault", True),
    ]
    assert task["result"]["identity"]["stored_fixture"] == found
    assert evidence_items(table)
    assert "hidden/hidden/check.sh" not in json.dumps(task)

    after = await call(server, "preflight_bench", {"benchmark_id": "b1"})
    assert after["blockers"] == [] and after["ready"] is True
    runs = [line for line in docker.read_text().splitlines() if line.startswith("run ")]
    assert len(runs) == 9 and all("--network none" in line for line in runs)

    listed = await call(server, "list_bench_fixtures", {})
    assert [item["id"] for item in listed["items"]] == [found]
    assert "check.sh" not in json.dumps(listed)


async def refused_over_mcp(server, name: str, arguments: dict[str, Any]) -> str:
    """What a client is told: the SDK checks arguments before the tool's own body runs."""
    async with create_connected_server_and_client_session(server.lowlevel) as session:
        result = await session.call_tool(name, arguments)
    assert result.isError
    return result.content[0].text


def as_text(files: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "path": path,
            "text": base64.b64decode(given["content"]).decode(),
            "executable": given["executable"],
        }
        for path, given in files.items()
    ]


async def test_a_fixture_uploaded_by_the_tool_is_the_one_the_cli_would_push_and_validates(
    server, repos, table, s3, machines
):
    script = b"\xff\x00"
    extra = {"path": "hidden/data.bin", "content_base64": base64.b64encode(script).decode()}
    files = case(**{"hidden/data.bin": file(script)})
    sent = [*as_text(case()), extra]
    made = await call(server, "upload_bench_fixture", {"files": sent, "label": "retry"})
    assert made["id"] == fixture_id(checked_files(files)) and made["added"] is True
    assert made["label"] == "retry" and made["faults"] == 2
    assert made["sha256"]["hidden/data.bin"] == hashlib.sha256(script).hexdigest()
    assert store(table, s3).content(made["id"]) == checked_files(files)
    assert CHECK.splitlines()[0] not in json.dumps(made)
    again = await call(server, "upload_bench_fixture", {"files": sent})
    assert again["added"] is False and again["id"] == made["id"]

    spec = {"benchmark_id": "b1", "workflow": "build", "grading": {"image": IMAGE}}
    await call(server, "create_bench", spec)
    await call(server, "add_bench_team", {"benchmark_id": "b1", "name": "flash"})
    tasks = [stored_task(repos.base, made["id"])]
    await call(server, "add_bench_tasks", {"benchmark_id": "b1", "tasks": tasks})
    assert (await validated(server, machines))["state"] == "validated"


@pytest.mark.parametrize(
    ("files", "said"),
    [
        ("SECRET", "Input should be a valid list"),
        ([], "at least 1 item"),
        ([{"path": "hidden/x", "text": ["SECRET"]}], "files.0.text"),
        ([{"path": "hidden/x", "SECRET-free": 1}], "files.0"),
        ([{"path": "hidden/x"}], "exactly one of text"),
        ([{"path": "hidden/x", "text": "SECRET", "content_base64": "aa=="}], "exactly one"),
        ([{"path": "hidden/x", "content_base64": "SECRET!"}], "not base64"),
        ([{"path": "hidden/x", "text": "SECRET \ud800"}], "not valid Unicode"),
        ([{"path": "hidden/x", "text": "SECRET"}] * 2, "same path"),
        ([{"path": "x", "text": "SECRET"}], "not a fixture's file"),
        ([{"path": "hidden/x", "text": "SECRET"}], "needs reference.patch"),
    ],
)
async def test_a_refused_upload_says_where_and_quotes_no_content(
    server, table, caplog, files, said
):
    text = await refused_over_mcp(server, "upload_bench_fixture", {"files": files})
    assert said in text and "SECRET" not in text.replace("SECRET-free", "")
    assert "SECRET" not in caplog.text
    assert table.items == []


@pytest.mark.parametrize(
    ("arguments", "said"),
    [
        ({"file": [{"path": "hidden/a", "text": "SECRET"}]}, "files\n  Field required"),
        ({}, "files\n  Field required"),
        ({"files": None, "note": "SECRET"}, "files\n"),
        ({"files": as_text(case()), "label": ["SECRET"]}, "label\n"),
        ({"files": as_text(case()), "label": "SECRET" * 20}, "label\n"),
        ({"files": [{"path": "hidden/a", "text": "SECRET"}], "extra": "SECRET"}, "reference.patch"),
    ],
)
async def test_the_sdks_own_refusal_of_an_upload_quotes_nothing_it_was_sent(
    server, table, caplog, arguments, said
):
    text = await refused_over_mcp(server, "upload_bench_fixture", arguments)
    assert said in text and "SECRET" not in text and "first" not in text
    assert "input_value" not in text and "SECRET" not in caplog.text
    assert table.items == []


def test_a_key_that_only_reads_is_offered_no_upload(monkeypatch):
    monkeypatch.setattr(bench_dispatch, "updraft_connected", lambda ctx: True)
    grant = replace(local_grant(), scopes=("bench:read",))
    backend = InProcessBackend(FastAPI(), grant, "cid")
    deps = ServerDeps(Settings(eval_table="t"), backend, "cid")
    names = {tool.name for tool in build_server(grant, deps).list_tools()}
    assert "preflight_bench" in names
    assert "list_bench_fixtures" in names and "upload_bench_fixture" not in names


async def test_a_stored_fixture_needs_no_grading_credential(
    server, repos, table, s3, docker, machines
):
    machines.broker._secrets = Secrets("", error="ResourceNotFoundException")
    await make(server, repos, table, s3)
    task = await validated(server, machines)
    assert machines.given["credential"] is None and task["state"] == "validated"


async def test_a_broken_stored_fixture_fails_and_records_nothing(
    server, repos, table, s3, machines
):
    await make(server, repos, table, s3, **{"reference.patch": file(INCREMENTAL)})
    task = await validated(server, machines)
    assert task["state"] == "failed"
    assert evidence_items(table) == []


async def test_a_task_naming_no_fixture_of_the_users_fails_by_name(
    server, repos, table, s3, machines
):
    await make(server, repos, table, s3)
    s3.objects.clear()
    task = await validated(server, machines)
    assert task["state"] == "failed" and task["result"]["error"] == "stored_fixture_missing"


@pytest.mark.parametrize("ref", ["refs/heads/old", "refs/pull/9/head", "refs/tags/v0"])
async def test_a_hidden_file_anywhere_in_the_benchmarks_history_is_exposed(
    server, repos, table, s3, machines, ref
):
    git(repos.bench, "checkout", "-q", "--detach", repos.base)
    commit(repos.bench, {"elsewhere/copy.sh": CHECK}, "leak")
    # Taken out again: its history still holds it.
    git(repos.bench, "rm", "-q", "elsewhere/copy.sh")
    gone = commit(repos.bench, {"other.txt": "x\n"}, "remove")
    git(repos.bench, "update-ref", ref, gone)
    git(repos.bench, "checkout", "-q", "main")
    await make(server, repos, table, s3)
    task = await validated(server, machines)
    assert task["state"] == "failed" and task["result"]["failing_gate"] == "isolation"
    assert evidence_items(table) == []


async def test_a_file_the_base_has_in_the_same_place_is_no_leak(server, repos, table, s3, machines):
    repos.base = commit(repos.bench, {"lib/help.sh": "true\n", "blank": "\n"}, "support")
    support = {"hidden/lib/help.sh": file("true\n"), "hidden/lib/empty": file("\n")}
    await make(server, repos, table, s3, **support)
    assert (await validated(server, machines))["state"] == "validated"


async def test_a_fixture_that_hides_nothing_is_no_fixture(
    server, repos, table, s3, machines, monkeypatch
):
    repos.base = commit(repos.bench, {"hidden/check.sh": CHECK}, "tests in the open")
    await make(server, repos, table, s3)
    task = await validated(server, machines)
    assert task["state"] == "failed" and task["result"]["error"] == "nothing_hidden"


async def test_a_private_file_the_tests_do_not_use_hides_nothing(
    server, repos, table, s3, machines
):
    repos.base = commit(repos.bench, {"hidden/check.sh": CHECK}, "tests in the open")
    await make(server, repos, table, s3, **{"hidden/hidden/notes.txt": file("mine")})
    task = await validated(server, machines)
    assert task["state"] == "failed"
    assert (task["result"]["failing_gate"], task["result"]["error"]) == (
        "isolation",
        "nothing_hidden",
    )
    assert evidence_items(table) == []


async def test_tests_the_command_finds_in_the_repository_are_not_hidden(
    server, repos, table, s3, machines
):
    """As ``pytest`` does: nothing in the command says which files its tests are in, and the
    fixture does not hold them."""
    repos.base = commit(repos.bench, {"hidden/check.sh": CHECK}, "tests in the open")
    files = {"hidden/hidden/check.sh": None, "hidden/hidden/notes.txt": file("mine")}
    await make(server, repos, table, s3, command="cat hidden/*.sh | sh -s", **files)
    task = await validated(server, machines)
    assert task["state"] == "failed", task
    assert (task["result"]["failing_gate"], task["result"]["error"]) == (
        "isolation",
        "nothing_hidden",
    )
    assert evidence_items(table) == []


async def test_a_reference_that_removes_a_public_test_does_not_make_it_hidden(
    server, repos, table, s3, machines
):
    repos.base = commit(repos.bench, {"hidden/check.sh": CHECK}, "tests in the open")
    commit(repos.bench, {"app.txt": "first\nsecond\n"}, "fixed")
    git(repos.bench, "rm", "-q", "hidden/check.sh")
    git(repos.bench, "commit", "-q", "-m", "and its test gone")
    patch = git(repos.bench, "diff", repos.base, "HEAD") + "\n"
    git(repos.bench, "reset", "-q", "--hard", repos.base)
    files = {
        "hidden/hidden/notes.txt": file("mine"),
        "reference.patch": file(patch),
        "faults/incremental.patch": None,
    }
    await make(server, repos, table, s3, **files)
    task = await validated(server, machines)
    assert task["result"]["error"] == "nothing_hidden", task


async def test_a_public_runner_of_private_tests_is_validated(server, repos, table, s3, machines):
    """What the command names is in base; the tests it runs are not."""
    runner = "sh hidden/tests.sh\n"
    repos.base = commit(repos.bench, {"hidden/check.sh": runner}, "the runner in the open")
    files = {"hidden/hidden/check.sh": file(runner), "hidden/hidden/tests.sh": file(CHECK)}
    await make(server, repos, table, s3, **files)
    assert (await validated(server, machines))["state"] == "validated"


@pytest.mark.parametrize("route", ["bench", "tool", "suite"])
@pytest.mark.parametrize("files", ["other", "missing"])
async def test_evidence_of_a_stored_fixture_is_never_recorded_by_hand(
    server, repos, table, s3, machines, route, files
):
    """It holds together, but nobody compared its files with the bucket's."""
    await make(server, repos, table, s3)
    assert (await validated(server, machines))["state"] == "validated"
    (record,) = [json.loads(i["record"]) for i in evidence_items(table) if "record" in i][:1]
    evidence = {
        key: value
        for key, value in record.items()
        if key not in ("digest", "recorded_at", "recorded_by", "recorded_for")
    }
    # As if it had never been validated here.
    table.items[:] = [i for i in table.items if not i["pk"].startswith("VALIDATION#")]
    if files == "missing":
        s3.objects.clear()
    else:
        evidence["identity"]["files"] = {path: "0" * 64 for path in evidence["identity"]["files"]}
    given = {"task_id": "t1", "evidence": evidence}

    if route == "tool":
        said = await refused(server, "record_bench_validation", {"benchmark_id": "b1", **given})
    else:
        application = make_app(table, None)
        application.dependency_overrides[get_validation_store] = lambda: ValidationStore(table)
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
            url = "/benches/b1/validations"
            if route == "suite":
                saved = await client.post("/suites", json={"suite_id": "core", "bench": "b1"})
                assert saved.status_code == 201, saved.text
                url = "/suites/core/revisions/latest/validations"
            answer = await client.post(url, json=given)
        assert answer.status_code == 400
        said = answer.text
    assert "only validate_bench" in said
    assert evidence_items(table) == []
    count = len(machines.started)
    asked = await call(server, "validate_bench", {"benchmark_id": "b1"})
    assert asked["tasks"][0]["state"] == "queued" and len(machines.started) == count + 1


async def test_a_report_on_other_files_than_the_stored_ones_is_refused(
    server, repos, table, s3, machines
):
    await make(server, repos, table, s3)
    original = bench_validator.work

    def lying(run, git, forget):
        report = original(run, git, forget)
        report["result"]["identity"]["files"]["hidden/hidden/check.sh"] = "0" * 64
        return report

    bench_validator.work = lying
    try:
        task = await validated(server, machines)
    finally:
        bench_validator.work = original
    assert task["state"] == "failed" and task["result"]["error"] == "report_invalid"
    assert evidence_items(table) == []


async def test_a_build_machine_is_refused_a_stored_fixture(server, repos, table, s3, machines):
    await make(server, repos, table, s3)
    machines.host = validation_runs.CODEBUILD
    try:
        answer = json.dumps(await call(server, "validate_bench", {"benchmark_id": "b1"}))
    finally:
        machines.host = validation_runs.MICROVM
    assert "stored_fixture_needs_microvm" in answer and machines.started == []


async def test_a_bad_id_is_refused_by_the_tool(server, repos, table, s3):
    spec = {"benchmark_id": "b1", "workflow": "build", "grading": {"image": IMAGE}}
    await call(server, "create_bench", spec)
    tasks = [stored_task(repos.base, "nope")]
    said = await refused(server, "add_bench_tasks", {"benchmark_id": "b1", "tasks": tasks})
    assert "stored fixture's id" in said


def test_the_validator_checks_the_files_are_the_ones_named(tmp_path):
    git(tmp_path, "init", "-q")
    files = checked_files(case())
    for given in (None, {**files, "hidden/more": file("x")}):
        with pytest.raises(bench_grading._StepError) as caught:
            bench_grading._case_source(tmp_path, {"stored_fixture": fixture_id(files)}, given)
        assert caught.value.code == "stored_fixture_invalid"
