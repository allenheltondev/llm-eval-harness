"""The broker between a validation's microVM and everything else: who is answered, what one
run's machine may have, and what it may say."""

from __future__ import annotations

import ast
import copy
import inspect
import json
import logging
import re
from collections.abc import Callable
from typing import Any

import pytest

from nimbus.agentjobs import validation_broker, validation_runs
from nimbus.agentjobs.validation_broker import Broker
from nimbus.agentjobs.validation_runs import RunStore, request_validations
from nimbus.agentjobs.validations import ValidationStore, is_ok
from nimbus.cli import bench_grading
from nimbus.errors import ConflictError
from nimbus.worker import bench_validator
from nimbus.worker.microvm import hooks
from tests.fake_table import FakeTable
from tests.test_grading_evidence import evidence
from tests.test_validate_bench import BUCKET, NOW, TOKEN, Machines, Secrets, graded

ADA, BOB = "ada-sub", "b0b-1111-2222"


class Microvms:
    def __init__(self) -> None:
        self.ended: list[str] = []

    def terminate_microvm(self, microvmIdentifier: str) -> None:  # noqa: N803
        self.ended.append(microvmIdentifier)


class Stack:
    def __init__(self, secret: Any = None) -> None:
        self.table = FakeTable()
        self.machines = Machines(self.table)
        self.microvms = Microvms()
        self.broker = Broker(
            self.table,
            secret_id="grading",
            region="us-east-1",
            secrets=secret or Secrets({"token": TOKEN}),
            microvms=self.microvms,
            bucket=BUCKET,
            s3=self.machines.s3,
        )

    def request(
        self, tenant: str = ADA, rerun: bool = False, bench: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        return request_validations(
            bench or graded(),
            task_id=None,
            rerun=rerun,
            validations=ValidationStore(self.table, tenant=tenant),
            runs=RunStore(self.table, tenant=tenant),
            starter=self.machines,
            requested_by="allen",
            now=NOW,
        )

    def start(self, tenant: str = ADA, **given: Any) -> dict[str, str]:
        """Queue the bench's one task for a user; what its microVM is told."""
        self.request(tenant, **given)
        key, run_id = self.machines.started[-1]
        token = self.machines.tokens[-1]
        return {"tenant": tenant, "key": key, "run_id": run_id, "token": token}

    def ask(self, ref: dict[str, str], action: str, **given: Any) -> dict[str, Any]:
        return self.broker.handle({**ref, "action": action, **given})

    def run(self, ref: dict[str, str]) -> dict[str, Any]:
        run = RunStore(self.table, tenant=ref["tenant"]).get(ref["key"])
        assert run is not None
        return run


@pytest.fixture
def stack() -> Stack:
    return Stack()


def ok_report(
    ref: dict[str, str], found: dict[str, Any] | None = None, **changes: Any
) -> dict[str, Any]:
    entry = {
        k: v
        for k, v in copy.deepcopy(found or evidence()).items()
        if k not in ("started_at", "validated_at", "validated_by")
    }
    assert entry["key"] == ref["key"]
    return {"result": {**entry, **changes}, "failure": {}}


REFUSED = {"ok": False, "error": "refused"}


def test_a_token_buys_its_runs_fixture_and_the_credential_once(stack):
    ref = stack.start()
    given = stack.ask(ref, "start")
    assert given["credential"] == TOKEN
    assert set(given["run"]) == {"run_id", "key", "repository", "task", "grading", "fixture"}
    assert stack.run(ref)["state"] == "running"
    # What escapes a sandbox later, token and all, is served nothing.
    assert stack.ask(ref, "start") == REFUSED


def test_the_token_is_kept_only_as_a_hash_and_never_answered(stack):
    ref = stack.start()
    stack.ask(ref, "start")
    assert ref["token"] not in json.dumps(stack.table.items)
    assert TOKEN not in json.dumps(stack.table.items)


@pytest.mark.parametrize("action", ["start", "finish", "terminate"])
def test_everything_but_a_runs_own_token_is_refused_alike(stack, action):
    mine = stack.start(ADA)
    theirs = stack.start(BOB)
    before = json.dumps(stack.table.items)
    crafted = [
        {**mine, "token": theirs["token"]},
        {**mine, "token": ""},
        {**mine, "token": None},
        {**mine, "tenant": BOB},
        {**mine, "tenant": "ada-sub#x"},
        {**mine, "tenant": None},
        {**mine, "run_id": theirs["run_id"]},
        {**mine, "key": "0" * 64},
        {**mine, "key": mine["key"] + "\n"},
        {},
    ]
    for ref in crafted:
        assert stack.ask(ref, action, report={"error": "x"}) == REFUSED
    assert json.dumps(stack.table.items) == before and stack.microvms.ended == []


def test_a_run_from_before_there_were_tokens_is_refused(stack):
    ref = stack.start()
    runs = RunStore(stack.table, tenant=ADA)
    runs.change(ref["key"], lambda r: {k: v for k, v in r.items() if k != "token_sha256"})
    assert stack.ask({**ref, "token": "None"}, "start") == REFUSED


def test_what_is_not_a_request_is_said_to_be_none(stack):
    ref = stack.start()
    for request in (None, [], {}, {**ref, "action": "read"}):
        assert stack.broker.handle(request) == {"ok": False, "error": "bad_request"}
    stack.ask(ref, "start")
    assert stack.ask(ref, "finish", report="ok")["error"] == "bad_request"


def test_an_ok_is_recorded_for_the_runs_own_user(stack):
    ref = stack.start()
    stack.ask(ref, "start")
    assert stack.ask(ref, "finish", report=ok_report(ref)) == {"ok": True}
    record = ValidationStore(stack.table, tenant=ADA).current(ref["key"])
    assert is_ok(record)
    assert record["validated_by"] == "nimbus validate_bench" and record["recorded_by"] == "allen"
    assert record["started_at"] == stack.run(ref)["started_at"]
    assert ValidationStore(stack.table, tenant=BOB).current(ref["key"]) is None
    assert stack.run(ref)["outcome"]["ok"] is True
    # Said again, because the first answer was lost: the same, and nothing is changed.
    before = json.dumps(stack.table.items)
    assert stack.ask(ref, "finish", report={"error": "runner_failed"}) == {"ok": True}
    assert json.dumps(stack.table.items) == before


@pytest.mark.parametrize(
    "changes",
    [
        {"key": "1" * 64},
        {"identity": {"repository": "acme/other"}},
        {"expected_total": 99},
        {"base_runs": []},
        {"status": "flaky"},
        {"ok": False},
        {"base_runs": "none"},
        {"more": 1},
    ],
)
def test_a_result_that_does_not_hold_together_records_nothing(stack, changes):
    ref = stack.start()
    stack.ask(ref, "start")
    assert stack.ask(ref, "finish", report=ok_report(ref, **changes)) == {"ok": True}
    refused(stack, ref)


def refused(stack: Stack, ref: dict[str, str]) -> None:
    """The run is over, over its report and not its fixture, and nothing of it was kept."""
    assert ValidationStore(stack.table, tenant=ADA).history(ref["key"]) == []
    run = stack.run(ref)
    assert "accepted" not in run
    assert run["outcome"] == {
        "status": "error",
        "ok": False,
        "failing_gate": "runner",
        "error": "report_invalid",
    }


def test_a_failure_is_stored_as_names_and_counts_whatever_the_machine_says(stack):
    ref = stack.start()
    stack.ask(ref, "start")
    report = ok_report(ref, status="error", ok=False, error=f"{SENTINEL}.py: boom")
    # Even one that looks like a name.
    report["failure"] = {"gate": "base", "error": SENTINEL}
    stack.ask(ref, "finish", report=report)
    outcome = stack.run(ref)["outcome"]
    assert (outcome["failing_gate"], outcome["error"]) == ("base", "error")
    assert outcome["identity"]["repository"] == graded()["repository"]
    assert SENTINEL not in json.dumps(stack.table.items)


SENTINEL = "secret_test_content"
#: Where a report can hold a machine's own words, by a path into its result.
NESTED: list[tuple[tuple[Any, ...], Any]] = [
    (("base_runs", 0, "reason"), SENTINEL),
    (("reference_runs", 1, "reason"), SENTINEL),
    (("faults", 0, "reason"), SENTINEL),
    (("faults", 0, "fault"), SENTINEL),
    (("isolation", "exposed"), [SENTINEL]),
    (("isolation", "checked"), [SENTINEL]),
    (("identity", "repository"), SENTINEL),
    (("identity", "sandbox"), {"image": SENTINEL}),
    (("base_runs", 0, "failed"), 10**60),
    (("base_runs", 0, "exit_code"), -(10**60)),
    (("base_runs", 0, "duration_ms"), 10**60),
]
FILED: list[tuple[tuple[Any, ...], Any]] = [
    (("identity", "files", "faults/race.patch"), SENTINEL),
    (("identity", "files", "faults/race.patch"), "3" * 64 + "\n"),
    (("identity", "files", SENTINEL), "3" * 64),
    (("identity", "files", "hidden/" + SENTINEL * 20_000), "3" * 64),
    (("faults", 0, "fault_semantics"), None),
    # Only this fixture's own id and hashes are looked for.
    (("isolation", "checked"), ["f" * 40]),
]


@pytest.mark.parametrize("status", ["ok", "error", "patch_failed", "exposed", "misses_fault"])
@pytest.mark.parametrize(("path", "value"), NESTED + FILED)
def test_no_nested_field_carries_a_machines_own_words(path, value, status):
    stack = Stack()
    ref = stack.start()
    stack.ask(ref, "start")
    report = ok_report(ref)
    result = report["result"]
    result |= {"status": status, "ok": status == "ok"}
    if status == "exposed":
        result["isolation"]["exposed"] = result["isolation"]["checked"][:1]
    if status == "misses_fault":
        result["faults"][0] |= {"status": "passed"}
    at = result
    for name in path[:-1]:
        at = at[name]
    at[path[-1]] = value
    assert stack.ask(ref, "finish", report=report) == {"ok": True}
    refused(stack, ref)
    assert SENTINEL not in json.dumps(stack.table.items)


@pytest.mark.parametrize("status", ["ok", "error", "exposed", "misses_fault"])
def test_what_the_gates_do_say_is_accepted(status):
    """The reports the test above breaks, whole."""
    stack = Stack()
    ref = stack.start()
    stack.ask(ref, "start")
    report = ok_report(ref)
    result = report["result"]
    result |= {"status": status, "ok": status == "ok"}
    if status == "exposed":
        result["isolation"]["exposed"] = result["isolation"]["checked"][:1]
    if status == "misses_fault":
        result["faults"][0] |= {"status": "passed"}
    if status == "error":
        result["base_runs"][0]["reason"] = "no_report"
        result["base_runs"][0]["output_tail"] = "ImportError: conftest"
        report["failure"] = {"gate": "base", "error": "no_report"}
    stack.ask(ref, "finish", report=report)
    outcome = stack.run(ref)["outcome"]
    assert (outcome["status"], outcome["ok"]) == (status, status == "ok")
    assert outcome["failing_gate"] != "runner"
    if status == "error":
        assert outcome["gates"]["base"]["runs"][0]["output_tail"] == "ImportError: conftest"


def test_every_error_the_machine_can_name_is_one_that_is_repeated():
    named = {"git_failed", "patch_does_not_apply"}  # what they are without a code
    for module in (bench_grading, bench_validator, validation_broker):
        for node in ast.walk(ast.parse(inspect.getsource(module))):
            called = getattr(getattr(node, "func", None), "id", None)
            if called in ("_StepError", "_PatchError", "RunnerError"):
                last = node.args[-1]
                if isinstance(last, ast.Constant) and " " not in last.value:
                    named.add(last.value)
    for source in (bench_grading._run_code, validation_runs.sandbox_problem):
        named |= set(re.findall(r'"([a-z]+(?:_[a-z]+)+)"', inspect.getsource(source)))
    named |= set(re.findall(r'"error": "([a-z_]+)"', inspect.getsource(hooks)))
    assert len(named) > 25 and named <= validation_broker.ERRORS


# --------------------------------------------------------------------------- #
# Two finishes of one run
# --------------------------------------------------------------------------- #


def interrupt(monkeypatch, owner: type, method: str, meanwhile: Callable[[], Any]) -> None:
    """Have ``meanwhile`` happen just before the next call of ``method`` does anything."""
    real = getattr(owner, method)

    def interrupted(self: Any, *args: Any, **kwargs: Any) -> Any:
        monkeypatch.setattr(owner, method, real)
        meanwhile()
        return real(self, *args, **kwargs)

    monkeypatch.setattr(owner, method, interrupted)


@pytest.mark.parametrize(
    ("owner", "method"),
    [(RunStore, "advance"), (RunStore, "complete"), (ValidationStore, "record")],
)
@pytest.mark.parametrize("second", ["ok", "error"])
def test_two_finishes_at_once_record_one_evidence(stack, monkeypatch, owner, method, second):
    ref = stack.start()
    stack.ask(ref, "start")
    other = ok_report(ref) if second == "ok" else {"error": "runner_failed"}
    said = []
    interrupt(
        monkeypatch, owner, method, lambda: said.append(stack.ask(ref, "finish", report=other))
    )
    assert stack.ask(ref, "finish", report=ok_report(ref)) == {"ok": True}
    assert said == [{"ok": True}]
    run = stack.run(ref)
    assert run["state"] == "finished" and "accepted" not in run
    history = ValidationStore(stack.table, tenant=ADA).history(ref["key"])
    # Whichever the run accepted first is all there is.
    first = second if method == "advance" else "ok"
    assert (len(history), run["outcome"]["ok"]) == ((1, True) if first == "ok" else (0, False))


def test_a_finish_overtaken_by_a_new_run_records_nothing(stack, monkeypatch):
    first = stack.start()
    stack.ask(first, "start")

    def meanwhile() -> None:
        stack.ask(first, "finish", report={"error": "runner_failed"})
        stack.start(rerun=True)

    interrupt(monkeypatch, RunStore, "advance", meanwhile)
    assert stack.ask(first, "finish", report=ok_report(first)) == REFUSED
    assert ValidationStore(stack.table, tenant=ADA).history(first["key"]) == []
    run = stack.run(first)
    assert run["run_id"] != first["run_id"] and run["state"] == "queued"


def test_a_finish_that_stopped_halfway_is_finished_with_the_same_evidence(stack, monkeypatch):
    ref = stack.start()
    stack.ask(ref, "start")

    def busy() -> None:
        raise ConflictError("busy")

    interrupt(monkeypatch, ValidationStore, "_promote", busy)
    assert stack.ask(ref, "finish", report=ok_report(ref))["error"] == "unavailable"
    accepted = stack.run(ref)["accepted"]
    # Accepted is not over: it can be neither lost, nor started over, nor said otherwise.
    assert RunStore(stack.table, tenant=ADA).advance(ref["key"], ref["run_id"], state="x") is None
    assert stack.ask(ref, "finish", report={"error": "runner_failed"}) == {"ok": True}
    (record,) = ValidationStore(stack.table, tenant=ADA).history(ref["key"])
    assert record["validated_at"] == accepted["evidence"]["validated_at"]
    assert stack.run(ref)["outcome"]["ok"] is True


def test_a_run_whose_machine_died_after_its_report_is_finished_by_the_server(stack, monkeypatch):
    ref = stack.start()
    stack.ask(ref, "start")

    def busy() -> None:
        raise ConflictError("busy")

    interrupt(monkeypatch, ValidationStore, "record", busy)
    stack.ask(ref, "finish", report=ok_report(ref))
    stack.machines.gone.add(f"validator:{ref['run_id']}")
    interrupt(monkeypatch, ValidationStore, "record", busy)
    assert stack.request()["tasks"][0]["state"] == "running"
    (task,) = stack.request(rerun=True)["tasks"]
    assert task["state"] == "validated" and len(stack.machines.started) == 1


@pytest.mark.parametrize(
    ("said", "stored"),
    [
        ("image_pull_failed", "image_pull_failed"),
        ("a sentence", "runner_failed"),
        ("secret_test_content", "runner_failed"),
        (None, "runner_failed"),
        (["x"], "runner_failed"),
    ],
)
def test_a_run_that_reached_no_gate_says_only_a_name(stack, said, stored):
    ref = stack.start()
    # Even one that never got an answer to its start.
    assert stack.ask(ref, "finish", report=ok_report(ref)) == REFUSED
    assert stack.ask(ref, "finish", report={"error": said}) == {"ok": True}
    outcome = stack.run(ref)["outcome"]
    assert (outcome["failing_gate"], outcome["error"]) == ("runner", stored)


def test_a_credential_that_cannot_be_read_ends_the_run():
    stack = Stack(Secrets(None, "AccessDeniedException"))
    ref = stack.start()
    assert stack.ask(ref, "start") == REFUSED
    assert stack.run(ref)["outcome"]["error"] == "grading_credential_unreadable"
    # None at all is no failure: a public benchmark repository needs none.
    bare = Stack(Secrets(None, "ResourceNotFoundException"))
    given = bare.ask(bare.start(), "start")
    assert given["ok"] is True and given["credential"] is None


def test_a_machine_can_end_itself_and_no_other_in_any_state(stack):
    mine, theirs = stack.start(ADA), stack.start(BOB)
    own = f"validator:{mine['run_id']}"
    assert stack.ask(mine, "terminate", microvmId=f"validator:{theirs['run_id']}")["ok"] is True
    stack.ask(mine, "finish", report={"error": "runner_failed"})
    assert stack.ask(mine, "terminate")["ok"] is True
    assert stack.microvms.ended == [own, own]


def test_an_end_asked_for_before_the_server_recorded_the_machine_comes_later(stack, monkeypatch):
    """RunMicrovm has not returned when a run that ends at once is already over."""
    answers: list[dict[str, Any]] = []
    start = stack.machines.start

    def quick(key: str, run_id: str, tenant: str, token: str) -> str:
        ref = {"tenant": tenant, "key": key, "run_id": run_id, "token": token}
        stack.ask(ref, "finish", report={"error": "image_pull_failed"})
        answers.append(stack.ask(ref, "terminate"))
        return start(key, run_id, tenant, token)

    monkeypatch.setattr(stack.machines, "start", quick)
    ref = stack.start()
    assert answers == [{"ok": False, "error": "unavailable"}]
    assert stack.run(ref)["state"] == "finished"
    assert stack.ask(ref, "terminate") == {"ok": True}


def test_a_superseded_run_has_no_say(stack):
    first = stack.start()
    stack.ask(first, "start")
    stack.ask(first, "finish", report={"error": "runner_failed"})
    second = stack.start(rerun=True)
    assert second["run_id"] != first["run_id"]
    for action in ("start", "finish", "terminate"):
        assert stack.ask(first, action, report={"error": "x"}) == REFUSED
    assert stack.ask(second, "start")["ok"] is True


def test_the_function_reads_its_settings_and_logs_no_token(stack, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    ref = stack.start()
    seen: list[tuple[str, str]] = []

    def build_table(name: str, region: str) -> FakeTable:
        seen.append((name, region))
        return stack.table

    monkeypatch.setattr("nimbus.evals.ddb_reader.build_table", build_table)
    clients = {"secretsmanager": Secrets({"token": TOKEN}), "s3": stack.machines.s3}
    monkeypatch.setattr("boto3.client", lambda name, **_: clients[name])
    monkeypatch.setenv("NIMBUS_FIXTURE_BUCKET", BUCKET)
    monkeypatch.setenv("NIMBUS_AWS_REGION", "us-east-1")
    monkeypatch.setenv("NIMBUS_EVAL_TABLE", "t")
    monkeypatch.setenv("NIMBUS_GRADING_CREDENTIAL_SECRET", "grading")
    assert validation_broker.handler({**ref, "action": "start"}, None)["credential"] == TOKEN
    assert validation_broker.handler({**ref, "action": "start"}, None) == REFUSED
    validation_broker.handler({**ref, "action": "finish", "report": {"error": "x_y"}}, None)
    monkeypatch.setattr("boto3.client", lambda name, **_: stack.microvms)
    assert validation_broker.handler({**ref, "action": "terminate"}, None) == {"ok": True}
    assert set(seen) == {("t", "us-east-1")}
    assert TOKEN not in caplog.text and ref["token"] not in caplog.text
