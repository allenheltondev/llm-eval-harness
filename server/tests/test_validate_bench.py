"""``validate_bench``: a bench's hidden tests qualified by the stack (validation_runs).

The benchmark repository and the grading remote are real git repositories, the tool is the
real MCP tool over the real routes, and the machine is :func:`bench_validator.execute` itself
on the same table. Only docker (a stand-in that runs the command here) and CodeBuild are not
real.
"""

# ruff: noqa: F811 - the `repos` fixture is imported, then named as a parameter
from __future__ import annotations

import json
import stat
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

from nimbus.agentjobs import fixtures, validation_runs
from nimbus.agentjobs.benches import BenchStore, add_task, add_team, new_bench
from nimbus.agentjobs.validation_runs import (
    CodeBuildStarter,
    MicrovmStarter,
    RunStore,
    ValidatorUnavailableError,
    outcome_of,
    request_validations,
    sandbox_problem,
)
from nimbus.agentjobs.validations import ValidationStore, validation_pk
from nimbus.config import Settings
from nimbus.errors import ConflictError
from nimbus.mcpserver import server as server_module
from nimbus.mcpserver.backend import InProcessBackend
from nimbus.mcpserver.grant import local_grant
from nimbus.mcpserver.server import ServerDeps, build_server
from nimbus.mcpserver.tools import bench_dispatch
from nimbus.routers import benches
from nimbus.worker import bench_validator
from tests.fake_table import FakeTable
from tests.test_benches import FakeUpdraft, catalog
from tests.test_cli_bench_grading import (
    CASE,
    EITHER,
    EMIT,
    FAULT_REF,
    HIDDEN_REF,
    REFERENCE_REF,
    Repos,
    freeze,
    repos,  # noqa: F401
)
from tests.test_grading_evidence import evidence, graded_task
from tests.test_mcpserver_bench_dispatch import call, refused
from tests.test_suites import make_app

IMAGE = "node:22@sha256:" + "0" * 64
TOKEN = "github_pat_" + "a1" * 20
NOW = datetime(2026, 12, 22, tzinfo=UTC)

DOCKER = """\
#!/bin/sh
echo "$@" >> "$FAKE_DOCKER_LOG"
case "$1" in
  info) exit "${FAKE_DOCKER_DOWN:-0}" ;;
  image) exit 1 ;;
  pull) exit "${FAKE_DOCKER_PULL:-0}" ;;
  kill) exit 0 ;;
esac
for last; do :; done
exec /bin/sh -c "$last"
"""


class Machines:
    """CodeBuild: the builds started, run when the test says so."""

    host = validation_runs.CODEBUILD

    def __init__(self, table: FakeTable) -> None:
        self.table = table
        self.started: list[tuple[str, str]] = []
        self.tenants: list[str] = []
        self.tokens: list[str] = []
        self.gone: set[str] = set()
        self.refuse = False

    def start(self, key: str, run_id: str, tenant: str, token: str) -> str:
        if self.refuse:
            raise ClientError({"Error": {"Code": "AccountLimitExceededException"}}, "StartBuild")
        self.started.append((key, run_id))
        self.tenants.append(tenant)
        self.tokens.append(token)
        return f"validator:{run_id}"

    def ended(self, build_id: str) -> bool:
        return build_id in self.gone

    def run(self, index: int = -1) -> dict[str, Any] | None:
        key, run_id = self.started[index]
        return bench_validator.execute(
            self.table,
            key,
            run_id,
            tenant=self.tenants[index],
            secret_id="grading",
            region="us-east-1",
            build_id=f"validator:{run_id}",
            secrets_client=Secrets({"token": TOKEN}),
        )


class Secrets:
    def __init__(self, value: Any, error: str | None = None) -> None:
        self.value, self.error = value, error

    def get_secret_value(self, SecretId: str) -> dict[str, Any]:  # noqa: N803
        if self.error:
            raise ClientError({"Error": {"Code": self.error}}, "GetSecretValue")
        return {
            "SecretString": self.value if isinstance(self.value, str) else json.dumps(self.value)
        }


@pytest.fixture
def docker(tmp_path, monkeypatch) -> Path:
    binary = tmp_path / "bin" / "docker"
    binary.parent.mkdir()
    binary.write_text(DOCKER, encoding="utf-8")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "docker.log"
    log.touch()
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(log))
    monkeypatch.setenv("PATH", str(binary.parent), prepend=":")
    monkeypatch.setattr(bench_validator, "PULL_WAITS", (0.0,))
    return log


@pytest.fixture
def table() -> FakeTable:
    return FakeTable()


@pytest.fixture
def machines(table, docker) -> Machines:
    return Machines(table)


@pytest.fixture
def server(table, machines, monkeypatch):
    monkeypatch.setattr(server_module, "TOOL_MODULES", [("bench", bench_dispatch)])
    monkeypatch.setattr(server_module, "requirement_met", lambda requires, ctx: True)
    app = make_app(table, FakeUpdraft())
    app.dependency_overrides[benches.get_validation_starter] = lambda: machines
    return build_server(
        local_grant(), ServerDeps(Settings(), InProcessBackend(app, local_grant(), "cid"), "cid")
    )


def sourced(repos: Repos, sha: str, **overrides: Any) -> dict[str, Any]:
    return {
        "id": "t1",
        "issue": 17,
        "base": repos.base,
        "fixture_source": {"repo": str(repos.grading), "commit": sha, "case_path": CASE},
        "hidden_tests": {
            "command": "sh hidden/check.sh",
            "report": "report.xml",
            "expected_total": 2,
        },
        **overrides,
    }


def by_ref(repos: Repos, **overrides: Any) -> dict[str, Any]:
    return {
        "id": "t1",
        "issue": 17,
        "base": repos.base,
        "reference": REFERENCE_REF,
        "faults": [FAULT_REF],
        "hidden_tests": {
            "ref": HIDDEN_REF,
            "sha": repos.hidden,
            "paths": ["hidden/"],
            "command": "sh hidden/check.sh",
            "report": "report.xml",
            "expected_total": 2,
        },
        **overrides,
    }


async def make(
    server, repos: Repos, *tasks: dict[str, Any], bench_id: str = "b1", **grading: Any
) -> None:
    grading = {"remote": str(repos.grading), "image": IMAGE, **grading}
    spec = {"benchmark_id": bench_id, "workflow": "build", "grading": grading}
    await call(server, "create_bench", spec)
    await call(server, "add_bench_team", {"benchmark_id": bench_id, "name": "flash"})
    await call(server, "add_bench_tasks", {"benchmark_id": bench_id, "tasks": list(tasks)})


async def validate(server, bench_id: str = "b1", **arguments: Any) -> dict[str, Any]:
    return await call(server, "validate_bench", {"benchmark_id": bench_id, **arguments})


async def preflight(server, bench_id: str = "b1") -> dict[str, Any]:
    return await call(server, "preflight_bench", {"benchmark_id": bench_id})


def evidence_items(table: FakeTable) -> list[dict[str, Any]]:
    return [
        item
        for item in table.items
        if item["pk"].startswith("VALIDATION#") and item["sk"] != validation_runs.RUN_SK
    ]


# --------------------------------------------------------------------------- #
# End to end
# --------------------------------------------------------------------------- #


async def test_a_freeze_commit_task_is_validated_and_the_preflight_clears(
    server, repos, table, machines, docker
):
    commit = freeze(repos)
    await make(server, repos, sourced(repos, commit))
    before = await preflight(server)
    assert [b["code"] for b in before["blockers"]] == ["hidden_tests_not_validated"]
    assert "validate_bench" in before["blockers"][0]["message"]

    asked = await validate(server)
    (task,) = asked["tasks"]
    assert task["state"] == "queued" and task["started"] is True and "again" in asked["next"]
    waiting = await preflight(server)
    assert "A validation of it is queued" in waiting["blockers"][0]["message"]

    assert machines.run()["ok"] is True
    done = await validate(server)
    assert done["all_validated"] is True and "preflight_bench" in done["next"]
    (task,) = done["tasks"]
    result = task["result"]
    assert task["state"] == "validated" and result["failing_gate"] is None
    assert {gate: found["result"] for gate, found in result["gates"].items()} == {
        gate: "pass" for gate in validation_runs.GATES
    }
    assert [r["failed"] for r in result["gates"]["base"]["runs"]] == [2, 2, 2]
    assert [r["passed"] for r in result["gates"]["reference"]["runs"]] == [2, 2, 2]
    assert result["gates"]["reference"]["expected_total"] == 2
    assert [(f["semantics"], f["caught"]) for f in result["gates"]["faults"]["runs"]] == [
        ("reference+fault", True),
        ("base+fault", True),
    ]
    assert result["gates"]["isolation"] == {
        "result": "pass",
        "separate_remote": True,
        "checked": 1,
        "exposed": [],
    }
    assert result["identity"]["fixture_source"]["commit"] == commit
    assert result["identity"]["files"]["count"] == 4

    # The evidence is record_bench_validation's own: the key, the record, the recorder.
    bench = BenchStore(table).require("b1")
    key = fixtures.validation_key(bench["repository"], bench["tasks"][0], bench["grading"])
    record = ValidationStore(table).current(key)
    assert task["key"] == key and record["status"] == "ok" and record["task_id"] == "t1"
    assert record["recorded_for"] == {"benchmark_id": "b1", "task_id": "t1"}
    assert task["evidence"]["digest"] == record["digest"]
    assert set(record["identity"]["files"]) == {
        "hidden/hidden/check.sh",
        "reference.patch",
        "faults/incremental.patch",
        "faults/whole.patch",
    }

    # The blocker is gone and nothing else of the preflight moved.
    after = await preflight(server)
    assert after["blockers"] == [] and after["ready"] is True
    assert after["grading"]["tasks"]["t1"] == {"key": key, "status": "ok", "validated": True}
    for field in ("cells", "sample", "warnings", "config_version"):
        assert after[field] == before[field]

    # Every test command ran in the pinned image, with no network and only the checkout.
    runs = [line.split() for line in docker.read_text().splitlines() if line.startswith("run ")]
    assert len(runs) == 3 + 3 + 2
    for line in runs:
        assert line[line.index("--network") + 1] == "none" and IMAGE in line
        assert line.count("--volume") == 1 and "--env" in line and line.count("--env") == 1
    assert TOKEN not in docker.read_text()


async def test_no_answer_holds_test_content_a_file_name_or_the_credential(
    server, repos, table, machines
):
    await make(server, repos, sourced(repos, freeze(repos)))
    await validate(server)
    machines.run()
    text = json.dumps([await validate(server), await preflight(server)])
    for secret in ("incremental.patch", "whole.patch", "testcase", "hidden::", "grep", TOKEN):
        assert secret not in text, secret
    # Not even on the run stored here.
    stored = [i for i in table.items if i["sk"] == validation_runs.RUN_SK]
    assert "whole.patch" not in json.dumps(stored) and TOKEN not in json.dumps(table.items)


async def test_a_ref_based_task_is_validated_the_same_way(server, repos, table, machines):
    await make(server, repos, by_ref(repos))
    await validate(server, task_id="t1")
    assert machines.run()["ok"] is True
    (task,) = (await validate(server))["tasks"]
    assert task["state"] == "validated" and "patches" not in task["result"]["gates"]
    (fault,) = task["result"]["gates"]["faults"]["runs"]
    assert fault["ref"] == FAULT_REF and fault["sha"] == repos.fault and fault["caught"]
    assert task["result"]["reference_sha"] == repos.reference
    assert (await preflight(server))["blockers"] == []


# --------------------------------------------------------------------------- #
# Failing
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("files", "gate", "error"),
    [
        ({"hidden/hidden/check.sh": EMIT + "emit 2 0\n"}, "base", "passes_on_base"),
        ({"hidden/hidden/check.sh": "exit 1\n"}, "base", "no_report"),
        (
            {"hidden/hidden/check.sh": EMIT + "emit 1 1; exit 1\n"},
            "reference",
            "fails_on_reference",
        ),
        (
            {
                "hidden/hidden/check.sh": EMIT
                + "if grep -q first app.txt; then emit 3 0; else emit 0 3; exit 1; fi\n"
            },
            "reference",
            "tests_missing",
        ),
        (
            {
                "hidden/hidden/check.sh": EMIT
                + "if grep -q second app.txt; then emit 2 0; else emit 0 2; exit 1; fi\n"
            },
            "faults",
            "misses_fault",
        ),
        ({"faults/either.patch": EITHER}, "patches", "ambiguous_fault_patch"),
        ({"faults/whole.patch": "not a patch\n"}, "patches", "fault_applies_to_neither_tree"),
        ({"reference.patch": "not a patch\n"}, "patches", "patch_does_not_apply"),
        ({"reference.patch": None}, "fetch", "reference_patch_missing"),
        ({"hidden/hidden/check.sh": None}, "fetch", "hidden_files_missing"),
    ],
)
async def test_a_broken_fixture_names_its_gate_and_records_nothing(
    server, repos, table, machines, files, gate, error
):
    await make(server, repos, sourced(repos, freeze(repos, **files)))
    await validate(server)
    outcome = machines.run()
    assert (outcome["ok"], outcome["failing_gate"], outcome["error"]) == (False, gate, error)
    assert evidence_items(table) == []

    answer = await validate(server)
    (task,) = answer["tasks"]
    assert task["state"] == "failed" and "rerun" in answer["next"]
    gates = {name: found["result"] for name, found in task["result"]["gates"].items()}
    at = list(gates).index(gate)
    assert set(list(gates.values())[:at]) <= {"pass"} and gates[gate] == "fail"
    assert set(list(gates.values())[at + 1 :]) <= {"not_run"}
    (blocker,) = (await preflight(server))["blockers"]
    assert blocker["code"] == "hidden_tests_not_validated"
    assert f"failed at the {gate} gate ({error})" in blocker["message"]
    # Asking again reads; it does not run the failure over.
    assert len(machines.started) == 1


async def test_a_tenants_validation_is_run_and_recorded_as_its_own(server, repos, table, machines):
    await make(server, repos, sourced(repos, freeze(repos)))
    bench = BenchStore(table).require("b1")
    acme = {
        "validations": ValidationStore(table, tenant="acme"),
        "runs": RunStore(table, tenant="acme"),
    }
    assert ask(table, machines, bench, **acme)["counts"] == {"queued": 1}
    assert machines.tenants == ["acme"]
    assert machines.run()["ok"] is True
    assert ask(table, machines, bench, **acme)["all_validated"] is True
    key = machines.started[0][0]
    written = {i["pk"] for i in table.items if i["pk"].startswith("VALIDATION#")}
    assert written == {f"VALIDATION#T#acme#{key}"}
    # The very same fixture, asked for by the default tenant: not validated, and not told so.
    assert ask(table, machines, bench)["counts"] == {"queued": 1}


async def test_a_fixture_an_entrant_could_fetch_fails_at_isolation(server, repos, table, machines):
    commit = freeze(repos)
    subprocess.run(
        ["git", "-C", str(repos.bench), "fetch", "-q", str(repos.grading), f"{commit}:refs/x/leak"],
        check=True,
    )
    await make(server, repos, sourced(repos, commit))
    await validate(server)
    assert machines.run()["failing_gate"] == "isolation"
    (task,) = (await validate(server))["tasks"]
    assert task["result"]["error"] == "exposed"
    assert task["result"]["gates"]["isolation"]["exposed"] == [commit]
    assert evidence_items(table) == []


async def test_a_hidden_ref_that_moved_and_a_missing_base_are_told_apart(
    server, repos, machines, monkeypatch
):
    moved = by_ref(repos)
    repos.tests("true\n", HIDDEN_REF)
    await make(server, repos, moved, by_ref(repos, id="t2", base="c" * 40))
    await validate(server)
    assert machines.run(0)["error"] == "hidden_ref_moved"
    assert machines.run(1)["error"] == "base_not_fetchable"


async def test_rerun_starts_a_failed_task_over_and_leaves_a_validated_one(
    server, repos, machines, monkeypatch
):
    await make(server, repos, sourced(repos, freeze(repos)))
    await validate(server)
    monkeypatch.setenv("FAKE_DOCKER_PULL", "1")
    assert machines.run()["error"] == "image_pull_failed"
    monkeypatch.delenv("FAKE_DOCKER_PULL")
    (task,) = (await validate(server))["tasks"]
    assert task["state"] == "failed" and task["result"]["failing_gate"] == "runner"

    assert (await validate(server, rerun=True))["tasks"][0]["state"] == "queued"
    assert machines.run()["ok"] is True
    again = await validate(server, rerun=True)
    assert again["all_validated"] is True and len(machines.started) == 2


# --------------------------------------------------------------------------- #
# Identity, idempotence, concurrency
# --------------------------------------------------------------------------- #


async def test_another_freeze_commit_is_another_unvalidated_fixture(server, repos, table, machines):
    await make(server, repos, sourced(repos, freeze(repos)))
    await validate(server)
    machines.run()
    # The same tests frozen again with one more file: another commit, another identity.
    moved = freeze(repos, **{"hidden/hidden/extra.txt": "more\n"})
    await make(server, repos, sourced(repos, moved), bench_id="b2")
    assert [b["code"] for b in (await preflight(server, "b2"))["blockers"]] == [
        "hidden_tests_not_validated"
    ]
    (task,) = (await validate(server, "b2"))["tasks"]
    assert task["state"] == "queued" and len(machines.started) == 2
    assert machines.started[0][0] != machines.started[1][0]
    # The first bench's evidence stands.
    assert (await preflight(server))["blockers"] == []


async def test_validating_an_unchanged_task_again_runs_nothing(server, repos, table, machines):
    await make(server, repos, sourced(repos, freeze(repos)))
    await validate(server)
    machines.run()
    first, items = await validate(server), list(table.items)
    assert await validate(server) == first and table.items == items
    assert len(machines.started) == 1
    # The same fixture on another bench is the same validation.
    task = BenchStore(table).require("b1")["tasks"][0]
    await make(server, repos, {k: v for k, v in task.items() if k != "tags"}, bench_id="b2")
    assert (await validate(server, "b2"))["all_validated"] is True
    # A build delivered twice finds its run done.
    assert machines.run() is None and len(evidence_items(table)) == 2


async def test_evidence_recorded_from_the_cli_needs_no_run(server, repos, machines):
    from tests.test_grading_evidence import GRADING

    await make(server, repos, graded_task(), **GRADING)
    await call(
        server,
        "record_bench_validation",
        {"benchmark_id": "b1", "task_id": "retry", "evidence": evidence()},
    )
    assert (await validate(server))["all_validated"] is True and machines.started == []


def graded(*tasks: dict[str, Any], **grading: Any) -> dict[str, Any]:
    from tests.test_grading_evidence import GRADING

    bench = new_bench(
        {"benchmark_id": "gb", "workflow": "build", "grading": {**GRADING, **grading}}, catalog()
    )
    bench = add_team(bench, "flash")
    for task in tasks or (graded_task(),):
        bench = add_task(bench, task)
    return bench


def ask(table: FakeTable, starter: Any, bench: dict[str, Any] | None = None, **given: Any) -> Any:
    return request_validations(
        bench or graded(),
        **{
            "task_id": None,
            "rerun": False,
            "validations": ValidationStore(table),
            "runs": RunStore(table),
            "starter": starter,
            "requested_by": "allen",
            "now": NOW,
            **given,
        },
    )


class LockedTable(FakeTable):
    """Conditional puts are atomic in DynamoDB; this table's are too, for threads. Every
    read waits for the others first, so all of them decide on the same item."""

    def __init__(self, readers: int) -> None:
        super().__init__()
        self._put = threading.Lock()
        self._together = threading.Barrier(readers)
        self._waited: set[int] = set()

    def get_item(self, Key, ConsistentRead=False):  # noqa: N803
        found = super().get_item(Key, ConsistentRead)
        me = threading.get_ident()
        if Key["sk"] == validation_runs.RUN_SK and me not in self._waited:
            self._waited.add(me)
            self._together.wait(timeout=10)
        return found

    def put_item(self, Item, ConditionExpression=None):  # noqa: N803
        with self._put:
            return super().put_item(Item, ConditionExpression)


def test_concurrent_calls_start_one_run():
    table = LockedTable(readers=6)
    machines = Machines(table)
    answers: list[Any] = []
    threads = [
        threading.Thread(target=lambda: answers.append(ask(table, machines))) for _ in range(6)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(answers) == 6 and len(machines.started) == 1
    assert {a["tasks"][0]["run_id"] for a in answers} == {machines.started[0][1]}
    assert sum(1 for a in answers if a["tasks"][0].get("started")) == 1


def test_a_run_whose_machine_is_gone_is_over_and_can_say_nothing_more(table, machines):
    ask(table, machines)
    key, first = machines.started[0]
    assert ask(table, machines)["tasks"][0]["state"] == "queued"
    machines.gone.add(f"validator:{first}")
    (task,) = ask(table, machines)["tasks"]
    assert task["state"] == "failed" and task["result"]["error"] == "runner_stopped"
    ask(table, machines, rerun=True)
    runs = RunStore(table)
    assert runs.advance(key, first, state="finished") is None
    assert runs.get(key)["run_id"] == machines.started[1][1] != first


@pytest.mark.parametrize(
    ("before", "after"), [("codebuild", "microvm"), ("microvm", "codebuild"), (None, "microvm")]
)
def test_a_run_left_on_the_other_host_is_neither_asked_about_nor_stuck(
    table, machines, monkeypatch, before, after
):
    runs = RunStore(table)
    machines.host = before or "codebuild"
    ask(table, machines)
    key, first = machines.started[0]
    assert runs.get(key)["host"] == machines.host
    if before is None:  # stored before a run said its host
        runs.change(key, lambda run: {k: v for k, v in run.items() if k != "host"})
    machines.host = after
    monkeypatch.setattr(machines, "ended", lambda _: pytest.fail("asked the wrong service"))

    soon, late = NOW + timedelta(minutes=30), NOW + timedelta(minutes=61)
    assert ask(table, machines, now=soon)["tasks"][0]["state"] == "queued"
    # Validation turned off altogether is no different, and starts nothing.
    assert ask(table, None, now=soon, rerun=True)["tasks"][0]["state"] == "queued"
    kept = runs.get(key)
    (task,) = ask(table, machines, now=late)["tasks"]
    assert task["state"] == "failed" and task["result"]["error"] == "runner_host_changed"

    # Asked for again it need not wait, and the old machine has no say in the new run.
    runs.change(key, lambda _: kept)
    assert ask(table, machines, now=soon, rerun=True)["tasks"][0]["state"] == "queued"
    current = runs.get(key)
    assert current["run_id"] == machines.started[1][1] != first and current["host"] == after
    assert runs.advance(key, first, state="running") is None


def test_a_run_claimed_and_never_started_is_abandoned_after_a_while(table, machines):
    ask(table, machines)
    key, run_id = machines.started[0]
    runs = RunStore(table)
    runs.change(key, lambda run: {k: v for k, v in run.items() if k != "build_id"})
    assert ask(table, machines)["tasks"][0]["state"] == "queued"
    (task,) = ask(table, machines, now=NOW + timedelta(minutes=5))["tasks"]
    assert task["result"]["error"] == "runner_never_started"


def test_a_machine_that_cannot_be_started_says_so(table, machines):
    machines.refuse = True
    (task,) = ask(table, machines)["tasks"]
    assert task["state"] == "failed" and task["result"]["error"] == "runner_not_started"
    machines.refuse = False
    assert ask(table, machines, rerun=True)["tasks"][0]["state"] == "queued"


def test_one_call_starts_a_bounded_number_and_says_what_is_left(table, machines, monkeypatch):
    monkeypatch.setattr(validation_runs, "MAX_STARTS", 1)
    bench = graded(graded_task(), graded_task(id="other", base="c" * 40))
    assert ask(table, machines, bench)["counts"] == {"queued": 1, "not_started": 1}
    assert ask(table, machines, bench)["counts"] == {"queued": 2}


def fail_all(table: FakeTable, machines: Machines) -> None:
    """Every run started so far and still going ends as a failure."""
    outcome = validation_runs.failed_outcome("base", "no_report")
    for key, run_id in machines.started:
        RunStore(table).advance(key, run_id, state="finished", outcome=outcome)


def test_retries_past_the_bound_are_started_by_the_next_plain_call(table, machines):
    tasks = [graded_task(id=f"t{n}", base=f"{n:040x}") for n in range(21)]
    bench = graded(*tasks)
    ask(table, machines, bench)
    ask(table, machines, bench)
    fail_all(table, machines)
    assert ask(table, machines, bench)["counts"] == {"failed": 21}

    assert ask(table, machines, bench, rerun=True)["counts"] == {"queued": 20, "not_started": 1}
    fail_all(table, machines)
    # The one left is retried without rerun; the twenty that failed again are only read.
    after = ask(table, machines, bench)
    assert after["counts"] == {"failed": 20, "queued": 1} and len(machines.started) == 42
    assert len({key for key, _ in machines.started[21:]}) == 21
    # Once: its own failure is then an answer like any other.
    fail_all(table, machines)
    assert ask(table, machines, bench)["counts"] == {"failed": 21}


def test_repeating_rerun_reaches_every_task(table, machines, monkeypatch):
    monkeypatch.setattr(validation_runs, "MAX_STARTS", 1)
    bench = graded(*(graded_task(id=f"t{n}", base=f"{n:040x}") for n in range(3)))
    for minute in range(6):
        ask(table, machines, bench, rerun=True, now=NOW + timedelta(minutes=minute))
        fail_all(table, machines)
    keys = [key for key, _ in machines.started]
    assert len(set(keys[:3])) == 3 and keys[3:] == keys[:3]
    # Whatever order they are started in, they are answered in the bench's.
    answer = ask(table, machines, bench)
    assert [task["task_id"] for task in answer["tasks"]] == ["t0", "t1", "t2"]


@pytest.mark.parametrize("status", ["ok", "flaky"])
def test_a_run_another_call_finished_first_is_answered_from_its_evidence(
    table, machines, monkeypatch, status
):
    """Another call starts and finishes the validation between this one's reads and claim."""
    change = RunStore.change

    def overtaken(self: RunStore, key: str, decide: Any) -> Any:
        monkeypatch.setattr(RunStore, "change", change)
        ask(table, machines)
        ((_, run_id),) = machines.started
        entry = evidence(status=status, ok=status == "ok")
        ValidationStore(table).record(
            fixtures.ValidationEvidence.model_validate(entry), recorded_by="b", recorded_for={}
        )
        self.advance(key, run_id, state="finished", outcome={"ok": True, "status": "ok"})
        return change(self, key, decide)

    monkeypatch.setattr(RunStore, "change", overtaken)
    answer = ask(table, machines)
    (task,) = answer["tasks"]
    assert len(machines.started) == 1 and "started" not in task
    if status == "ok":
        assert task["state"] == "validated" and answer["all_validated"] is True
        assert task["evidence"]["digest"] and task["result"]["ok"] is True
    else:
        assert task["state"] == "failed" and task["result"]["failing_gate"] == "repeats"


def test_evidence_that_went_flaky_since_is_not_a_validated_task(table, machines):
    ask(table, machines)
    key, run_id = machines.started[0]
    RunStore(table).advance(key, run_id, state="finished", outcome={"ok": True, "status": "ok"})
    flaky = fixtures.ValidationEvidence.model_validate(evidence(status="flaky", ok=False))
    ValidationStore(table).record(flaky, recorded_by="cli", recorded_for={})
    (task,) = ask(table, machines)["tasks"]
    assert task["state"] == "failed" and task["result"]["failing_gate"] == "repeats"
    assert validation_runs.latest_failure(RunStore(table).get(key)) is None


def test_a_store_that_never_settles_is_a_conflict(table, monkeypatch):
    def refuse(**_: Any) -> None:
        raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem")

    monkeypatch.setattr(table, "put_item", refuse)
    with pytest.raises(ConflictError):
        RunStore(table).change("k", lambda run: {"run_id": "x"})


# --------------------------------------------------------------------------- #
# What is refused
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("grading", "error"),
    [({"network": "bridge"}, "network_not_none"), ({"runtime": "podman"}, "runtime_not_docker")],
)
def test_a_sandbox_that_is_not_the_gradings_own_is_never_started(table, machines, grading, error):
    (task,) = ask(table, machines, graded(**grading))["tasks"]
    assert task["state"] == "failed" and task["result"]["error"] == error
    assert machines.started == [] and table.items == []
    assert sandbox_problem(None) == "image_missing"


async def test_without_a_validator_the_tool_says_what_is_missing(server, repos, table):
    with pytest.raises(ValidatorUnavailableError):
        ask(table, None)
    app = make_app(table, FakeUpdraft())
    app.dependency_overrides[benches.get_validation_starter] = lambda: None
    backend = InProcessBackend(app, local_grant(), "cid")
    bare = build_server(local_grant(), ServerDeps(Settings(), backend, "cid"))
    await make(bare, repos, by_ref(repos), {"id": "docs", "issue": 17})
    assert "no bench validator" in await refused(bare, "validate_bench", {"benchmark_id": "b1"})
    for task_id, said in (("nope", "No task"), ("docs", "no grading fixture")):
        text = await refused(bare, "validate_bench", {"benchmark_id": "b1", "task_id": task_id})
        assert said in text
    await call(bare, "create_bench", {"benchmark_id": "b2", "workflow": "build"})
    assert "nothing to validate" in await refused(bare, "validate_bench", {"benchmark_id": "b2"})


def test_the_tool_takes_no_credential_and_no_evidence(server):
    (tool,) = [t for t in server.list_tools() if t.name == "validate_bench"]
    assert set(tool.inputSchema["properties"]) == {"benchmark_id", "task_id", "rerun"}
    assert tool.inputSchema["required"] == ["benchmark_id"]


# --------------------------------------------------------------------------- #
# The machine
# --------------------------------------------------------------------------- #


def execute(table: FakeTable, machines: Machines, client: Any, **given: Any) -> Any:
    ask(table, machines, rerun=True)
    key, run_id = machines.started[-1]
    return bench_validator.execute(
        table,
        key,
        run_id,
        **{"secret_id": "s", "region": "us-east-1", "secrets_client": client, **given},
    )


@pytest.mark.parametrize(
    ("client", "error"),
    [
        (Secrets(None, "ResourceNotFoundException"), "grading_credential_missing"),
        (Secrets(None, "AccessDeniedException"), "grading_credential_unreadable"),
        (Secrets("plain"), "grading_credential_invalid"),
        (Secrets({"token": "x\nhost=evil.example.com"}), "grading_credential_invalid"),
    ],
)
def test_a_credential_that_cannot_be_used_is_named_not_shown(table, machines, client, error):
    outcome = execute(table, machines, client)
    assert outcome["failing_gate"] == "runner" and outcome["error"] == error
    assert execute(table, machines, client, secret_id=None)["error"] == "grading_credential_missing"


def test_no_container_runtime_is_a_failure_never_a_run_on_the_host(
    table, machines, monkeypatch, tmp_path
):
    ran = monkeypatch.setattr
    ran(bench_validator.bench_grading, "validate_task", lambda *a, **k: pytest.fail("ran"))
    good = Secrets({"token": TOKEN})
    monkeypatch.setenv("FAKE_DOCKER_DOWN", "1")
    assert execute(table, machines, good)["error"] == "container_runtime_unavailable"
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert execute(table, machines, good)["error"] == "container_runtime_missing"


def test_a_fixture_that_is_not_the_keys_is_not_run(table, machines):
    ask(table, machines)
    key, run_id = machines.started[0]
    RunStore(table).change(key, lambda run: {**run, "repository": "acme/other"})
    assert machines.run()["error"] == "identity_mismatch"


def test_an_unexpected_failure_still_finishes_the_run(table, machines, monkeypatch):
    def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("secret detail")

    monkeypatch.setattr(bench_validator.bench_grading, "validate_task", broken)
    assert execute(table, machines, Secrets({"token": TOKEN}))["error"] == "runner_failed"
    assert "secret detail" not in json.dumps(table.items)


@pytest.mark.parametrize("given", [True, False])
def test_the_credential_is_gone_before_the_fixtures_code_runs(
    table, machines, repos, monkeypatch, tmp_path, given
):
    """And if it cannot be taken away, nothing runs."""
    held = [True]

    def forget() -> None:
        if not given:
            raise OSError("no answer")
        held.clear()

    overlay = bench_validator.bench_grading._overlay_and_run
    ran: list[bool] = []

    def watched(*args: Any, **kwargs: Any) -> Any:
        ran.append(bool(held))
        return overlay(*args, **kwargs)

    monkeypatch.setattr(bench_validator.bench_grading, "_overlay_and_run", watched)
    monkeypatch.setattr(bench_validator.bench_grading, "repository_url", lambda _: str(repos.bench))
    task = by_ref(repos)
    grading = {"remote": str(repos.grading), "image": IMAGE}
    key = bench_validator.fixtures.validation_key("acme/sandbox", task, grading)
    run = {"key": key, "repository": "acme/sandbox", "task": task, "grading": grading}
    report = bench_validator.work(run, {}, forget)
    if given:
        assert report["result"]["ok"] is True and ran and not any(ran)
    else:
        assert report == {"error": "runner_failed"} and ran == []


def test_a_microvms_validator_asks_root_for_gits_credential(monkeypatch):
    from nimbus.worker.microvm import sandbox

    seen: list[Any] = []

    def work(run: Any, git: dict[str, str], forget: Any) -> dict[str, Any]:
        seen.extend([Path(git["GIT_CONFIG_GLOBAL"]).read_text(), forget])
        return {"result": run}

    monkeypatch.setattr(bench_validator, "work", work)
    assert bench_validator.given({"key": "k"}) == {"result": {"key": "k"}}
    assert "nimbus.worker.microvm.sandbox credential; }; f" in seen[0]
    assert seen[1] is sandbox.close_credential


def test_the_token_answers_for_github_alone(tmp_path):
    env = bench_validator.git_access(TOKEN, tmp_path)
    assert stat.S_IMODE((tmp_path / "credential").stat().st_mode) == 0o600
    assert TOKEN not in json.dumps(env) + (tmp_path / "gitconfig").read_text()

    def git(*args: str, given: str = "") -> str:
        full = {"PATH": "/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0", **env}
        done = subprocess.run(["git", *args], input=given, env=full, capture_output=True, text=True)
        return done.stdout

    asked = "protocol=https\nhost={}\n\n"
    assert TOKEN in git("credential", "fill", given=asked.format("github.com"))
    assert TOKEN not in git("credential", "fill", given=asked.format("example.com"))
    # A refusal does not make git forget it.
    refusal = asked.format("github.com").rstrip() + f"\nusername=x-access-token\npassword={TOKEN}\n"
    git("credential", "reject", given=refusal)
    assert TOKEN in git("credential", "fill", given=asked.format("github.com"))
    for remote in ("git@github.com:o/g.git", "ssh://git@github.com/o/g.git"):
        assert git("ls-remote", "--get-url", remote).strip() == "https://github.com/o/g.git"


def test_main_runs_the_run_the_build_was_given(table, machines, monkeypatch):
    ask(table, machines)
    key, run_id = machines.started[0]
    monkeypatch.setattr("nimbus.evals.ddb_reader.build_table", lambda name, region: table)
    for name, value in {
        "NIMBUS_AWS_REGION": "us-east-1",
        "NIMBUS_EVAL_TABLE": "t",
        "NIMBUS_VALIDATION_KEY": key,
        "NIMBUS_VALIDATION_RUN": run_id,
        "NIMBUS_VALIDATION_TENANT": "default",
        "CODEBUILD_BUILD_ID": "validator:x",
    }.items():
        monkeypatch.setenv(name, value)
    assert bench_validator.main() == 0
    run = RunStore(table).get(key)
    assert run["state"] == "finished" and run["build_id"] == "validator:x"
    assert run["outcome"]["error"] == "grading_credential_missing"


def test_importing_the_machine_brings_in_no_model_provider():
    code = (
        "import sys, nimbus.worker.bench_validator; "
        "print([m for m in sys.modules if m.split('.')[0] in "
        "('anthropic', 'openai', 'mistralai', 'ollama')])"
    )
    import sys

    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


# --------------------------------------------------------------------------- #
# CodeBuild
# --------------------------------------------------------------------------- #


def test_a_build_is_named_a_key_a_run_and_a_tenant_and_nothing_else():
    class Client:
        builds: list[dict[str, Any]] = [{"buildStatus": "IN_PROGRESS"}]
        calls: list[dict[str, Any]] = []

        def start_build(self, **given: Any) -> dict[str, Any]:
            self.calls.append(given)
            return {"build": {"id": "p:1"}}

        def batch_get_builds(self, ids: list[str]) -> dict[str, Any]:
            return {"builds": self.builds}

    client = Client()
    starter = CodeBuildStarter("p", "us-east-1", client)
    assert starter.start("k", "r", "acme", "secret") == "p:1"
    (given,) = client.calls
    assert "secret" not in json.dumps(given)  # a build's variables are there to read
    assert given["projectName"] == "p" and given["idempotencyToken"] == "r"
    assert {v["name"]: v["value"] for v in given["environmentVariablesOverride"]} == {
        "NIMBUS_VALIDATION_KEY": "k",
        "NIMBUS_VALIDATION_RUN": "r",
        "NIMBUS_VALIDATION_TENANT": "acme",
    }
    assert starter.ended("p:1") is False
    client.builds = [{"buildStatus": "FAILED"}]
    assert starter.ended("p:1") is True
    client.builds = []
    assert starter.ended("p:1") is True
    assert CodeBuildStarter("p", "us-east-1").client.meta.service_model.service_name == "codebuild"


def test_the_starter_is_there_when_the_stack_names_a_project():
    assert benches.get_validation_starter(Settings(bench_validator_project=" ")) is None
    found = benches.get_validation_starter(Settings(bench_validator_project="p"))
    assert isinstance(found, CodeBuildStarter)


def test_a_microvm_is_given_its_run_its_token_and_no_way_in():
    class Client:
        state: Any = "RUNNING"
        calls: list[dict[str, Any]] = []

        def run_microvm(self, **given: Any) -> dict[str, Any]:
            self.calls.append(given)
            return {"microvmId": "mvm-1"}

        def get_microvm(self, microvmIdentifier: str) -> dict[str, Any]:  # noqa: N803
            if isinstance(self.state, Exception):
                raise self.state
            return {"state": self.state}

    client = Client()
    image = "arn:aws:lambda:us-east-1:123456789012:microvm-image:nimbus-bench-validator"
    role = "arn:aws:iam::123456789012:role/validator"
    starter = MicrovmStarter(image, role, "logs", "us-east-1", client)
    assert starter.start("k", "r", "acme", "secret") == "mvm-1"
    (given,) = client.calls
    named = {"key": "k", "run_id": "r", "tenant": "acme", "token": "secret"}
    assert json.loads(given["runHookPayload"]) == named
    assert given["imageIdentifier"] == image and given["executionRoleArn"] == role
    assert given["clientToken"] == "r"
    assert [c.rsplit(":", 1)[1] for c in given["ingressNetworkConnectors"]] == ["NO_INGRESS"]
    # The request is one the service's own model accepts.
    from botocore.validate import validate_parameters

    real = MicrovmStarter(image, role, "logs", "us-east-1").client
    validate_parameters(given, real.meta.service_model.operation_model("RunMicrovm").input_shape)

    assert starter.ended("mvm-1") is False
    client.state = "TERMINATED"
    assert starter.ended("mvm-1") is True
    client.state = ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "GetMicrovm")
    assert starter.ended("mvm-1") is True
    client.state = ClientError({"Error": {"Code": "ThrottlingException"}}, "GetMicrovm")
    with pytest.raises(ClientError):
        starter.ended("mvm-1")


def test_the_starter_is_a_microvm_when_the_stack_names_an_image():
    given = {"bench_validator_microvm_image": "arn:aws:x", "bench_validator_microvm_role": "r"}
    assert benches.get_validation_starter(Settings(**given)) is None  # not all of it
    given["bench_validator_microvm_log_group"] = "g"
    assert isinstance(benches.get_validation_starter(Settings(**given)), MicrovmStarter)


def test_a_build_whose_state_cannot_be_read_is_left_alone(table, machines, monkeypatch):
    ask(table, machines)

    def denied(build_id: str) -> bool:
        raise ClientError({"Error": {"Code": "ThrottlingException"}}, "BatchGetBuilds")

    monkeypatch.setattr(machines, "ended", denied)
    assert ask(table, machines)["tasks"][0]["state"] == "queued"


def test_an_ok_with_no_faults_says_sensitivity_was_not_checked():
    task = graded_task(faults=None)
    found = outcome_of(evidence(task))
    assert found["ok"] is True and found["gates"]["faults"]["result"] == "no_faults"


def test_the_run_sits_beside_its_evidence(table, machines):
    ask(table, machines)
    (item,) = table.items
    assert item["pk"] == validation_pk(machines.started[0][0]) and item["sk"] == "RUN"
    # The history of an identity is its evidence alone.
    assert ValidationStore(table).history(machines.started[0][0]) == []
