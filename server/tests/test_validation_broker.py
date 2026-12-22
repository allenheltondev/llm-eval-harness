"""The broker between a validation's microVM and everything else: who is answered, what one
run's machine may have, and what it may say."""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest

from nimbus.agentjobs import validation_broker, validation_runs
from nimbus.agentjobs.validation_broker import Broker
from nimbus.agentjobs.validation_runs import RunStore, request_validations
from nimbus.agentjobs.validations import ValidationStore, is_ok
from tests.fake_table import FakeTable
from tests.test_grading_evidence import evidence
from tests.test_validate_bench import NOW, TOKEN, Machines, Secrets, graded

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
        self.machines.host = validation_runs.MICROVM
        self.microvms = Microvms()
        self.broker = Broker(
            self.table,
            secret_id="grading",
            region="us-east-1",
            secrets=secret or Secrets({"token": TOKEN}),
            microvms=self.microvms,
        )

    def start(self, tenant: str = ADA, rerun: bool = False) -> dict[str, str]:
        """Queue the bench's one task for a user; what its microVM is told."""
        request_validations(
            graded(),
            task_id=None,
            rerun=rerun,
            validations=ValidationStore(self.table, tenant=tenant),
            runs=RunStore(self.table, tenant=tenant),
            starter=self.machines,
            requested_by="allen",
            now=NOW,
        )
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


def ok_report(ref: dict[str, str], **changes: Any) -> dict[str, Any]:
    entry = {
        k: v
        for k, v in evidence().items()
        if k not in ("started_at", "validated_at", "validated_by")
    }
    assert entry["key"] == ref["key"]
    return {"result": {**entry, **changes}, "failure": {}}


REFUSED = {"ok": False, "error": "refused"}


def test_a_token_buys_its_runs_fixture_and_the_credential_once(stack):
    ref = stack.start()
    given = stack.ask(ref, "start")
    assert given["credential"] == TOKEN
    assert set(given["run"]) == {"run_id", "key", "repository", "task", "grading"}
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
    ("changes", "error"),
    [
        ({"key": "1" * 64}, "bad_request"),
        ({"identity": {"repository": "acme/other"}}, "bad_request"),
        ({"expected_total": 99}, "bad_request"),
        ({"base_runs": []}, "bad_request"),
        ({"status": "flaky"}, "report_invalid"),
        ({"ok": False}, "report_invalid"),
        ({"base_runs": "none"}, "report_invalid"),
        ({"more": 1}, "report_invalid"),
    ],
)
def test_a_result_that_does_not_hold_together_records_nothing(stack, changes, error):
    ref = stack.start()
    stack.ask(ref, "start")
    assert stack.ask(ref, "finish", report=ok_report(ref, **changes)) == {"ok": True}
    assert ValidationStore(stack.table, tenant=ADA).current(ref["key"]) is None
    outcome = stack.run(ref)["outcome"]
    assert (outcome["ok"], outcome["failing_gate"], outcome["error"]) == (False, "runner", error)


def test_a_failure_is_stored_as_names_and_counts_whatever_the_machine_says(stack):
    ref = stack.start()
    stack.ask(ref, "start")
    report = ok_report(
        ref,
        status="error",
        ok=False,
        error="tests/secret_test.py: boom",
        identity={"tests/secret_test.py": "boom"},
    )
    report["failure"] = {"gate": "base", "error": "Tests/secret_test.py boom"}
    stack.ask(ref, "finish", report=report)
    outcome = stack.run(ref)["outcome"]
    assert (outcome["failing_gate"], outcome["error"]) == ("base", "error")
    assert outcome["identity"]["repository"] == graded()["repository"]
    assert "secret_test" not in json.dumps(stack.table.items)


@pytest.mark.parametrize(
    ("said", "stored"),
    [
        ("image_pull_failed", "image_pull_failed"),
        ("a sentence", "runner_failed"),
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
    stack = Stack(Secrets(None, "ResourceNotFoundException"))
    ref = stack.start()
    assert stack.ask(ref, "start") == REFUSED
    assert stack.run(ref)["outcome"]["error"] == "grading_credential_missing"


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
    monkeypatch.setattr("boto3.client", lambda name, **_: Secrets({"token": TOKEN}))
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
