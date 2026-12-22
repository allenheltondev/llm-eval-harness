"""``scripts/move_benches_to_user.py``: what a stack stored before its users had their own
benches becomes one user's, read back through the server's own stores."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError

from nimbus.agentjobs import updraft as contract
from nimbus.agentjobs.benches import BenchStore
from nimbus.agentjobs.grades import GradeStore, TaskGrading
from nimbus.agentjobs.store import AgentJobStore
from nimbus.agentjobs.suites import SUITE_PARTITION, SuiteStore, suite_key
from nimbus.agentjobs.validation_runs import RUN_SK, RunStore
from nimbus.agentjobs.validations import ValidationStore, validation_pk
from nimbus.tenants import CLAIMS_KEY, InstallationClaims
from tests.fake_table import FakeTable
from tests.test_benches import full
from tests.test_tenants import Secrets, finished, issued

SUB, STACK_SECRET = "ada-1111", "/nimbus/s/updraft-api-key"
OWN_SECRET = f"/nimbus/s/tenant/{SUB}/updraft-api-key"


def load() -> ModuleType:
    for parent in Path(__file__).resolve().parents:
        path = parent / "scripts" / "move_benches_to_user.py"
        if path.is_file():
            spec = importlib.util.spec_from_file_location("move_benches_to_user", path)
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise AssertionError("could not find scripts/move_benches_to_user.py")


move = load()


class Table(FakeTable):
    """With ``scan``, two items a page."""

    def scan(self, FilterExpression: Any, ConsistentRead: bool, **page: Any) -> dict[str, Any]:  # noqa: N803
        start = page.get("ExclusiveStartKey", {"at": 0})["at"]
        asked = FilterExpression.get_expression()
        assert asked["operator"] == "begins_with" and asked["values"][0].name == "pk"
        page_of = self.items[start : start + 2]
        items = [dict(i) for i in page_of if i["pk"].startswith(asked["values"][1])]
        more = start + 2 < len(self.items)
        return {"Items": items, **({"LastEvaluatedKey": {"at": start + 2}} if more else {})}


@pytest.fixture
def table() -> Table:
    table = Table()
    BenchStore(table).create(full(benchmark_id="pilot"))
    graded = TaskGrading.model_validate({"task_id": "t0", "validation": "a" * 64, "sha": "b" * 40})
    GradeStore(table).expect("pilot", [graded])
    table.add(
        {"pk": suite_key("core"), "sk": "REV#1", "GSI1PK": SUITE_PARTITION, "suite": "{}"},
        {
            "pk": validation_pk("k"),
            "sk": "CURRENT",
            "digest": "d",
            "record": json.dumps({"status": "ok", "ok": True}),
        },
        {"pk": "RUN#elsewhere", "sk": "META"},
    )
    RunStore(table).change("k", lambda run: {"run_id": "r"})
    AgentJobStore(table).put(finished("1", "job"))
    return table


@pytest.fixture
def secrets() -> Secrets:
    secrets = Secrets()
    secrets.values[STACK_SECRET] = json.dumps({"apiKey": issued("1")})
    return secrets


def run(table: Table, secrets: Secrets, *, apply: bool = True, delete_old: bool = False) -> None:
    move.move(table, secrets, "s", SUB, apply=apply, delete_old=delete_old)


def test_it_spells_what_the_server_does():
    assert CLAIMS_KEY == move.CLAIMS_KEY and RUN_SK == move.RUN_SK
    assert contract.ISSUED_KEY.pattern == move.ISSUED_KEY.pattern


def test_nothing_changes_until_told_to(table, secrets, capsys):
    before, kept = list(table.items), dict(secrets.values)
    run(table, secrets, apply=False)
    assert table.items == before and secrets.values == kept
    said = capsys.readouterr().out
    assert "benches: pilot" in said and "Nothing was changed" in said
    assert issued("1") not in said


def test_everything_becomes_the_users_and_reads_the_same(table, secrets, capsys):
    old = [dict(i) for i in table.items]
    run(table, secrets)
    assert [i for i in table.items if i in old] == old
    mine = BenchStore(table, tenant=SUB)
    assert mine.get("pilot") == BenchStore(table).get("pilot")
    assert [b["benchmark_id"] for b in mine.list()] == ["pilot"]
    assert GradeStore(table, tenant=SUB).expected("pilot") == GradeStore(table).expected("pilot")
    assert GradeStore(table, tenant=SUB).expected("pilot")
    assert ValidationStore(table, tenant=SUB).current("k") is not None
    # A run's progress is not evidence, and its machine still writes to the old key.
    assert RunStore(table, tenant=SUB).get("k") is None
    suites = {i["GSI1PK"] for i in table.items if i["pk"] == suite_key("core", SUB)}
    assert suites == {f"BENCHSUITE#T#{SUB}"}
    assert SuiteStore(table, tenant="other").list() == []
    assert InstallationClaims(table).tenant(SUB).installations == {"1"}
    assert json.loads(secrets.values[OWN_SECRET]) == {"apiKey": issued("1")}
    assert STACK_SECRET in secrets.values and issued("1") not in capsys.readouterr().out


def test_again_it_overwrites_nothing_and_can_remove_the_old(table, secrets):
    run(table, secrets)
    copy = next(i for i in table.items if i["pk"] == f"BENCHMARK#T#{SUB}#pilot")
    table.add({**copy, "version": 99})
    secrets.values[OWN_SECRET] = json.dumps({"apiKey": issued("1", "c")})
    run(table, secrets, delete_old=True)
    now = {i["pk"]: i for i in table.items}
    assert now[f"BENCHMARK#T#{SUB}#pilot"]["version"] == 99
    assert json.loads(secrets.values[OWN_SECRET]) == {"apiKey": issued("1", "c")}
    assert "BENCHMARK#pilot" not in now and suite_key("core") not in now
    assert "RUN#elsewhere" in now and "AGENTJOB#updraft#job" in now


def test_another_users_installation_is_left_theirs(table, secrets, capsys):
    InstallationClaims(table).claim("1", "eve")
    AgentJobStore(table).put(finished("4", "job-4"))
    run(table, secrets)
    assert InstallationClaims(table).tenant("eve").installations == {"1"}
    assert InstallationClaims(table).tenant(SUB).installations == {"4"}
    assert OWN_SECRET not in secrets.values
    assert "left alone: 1" in capsys.readouterr().out


@pytest.mark.parametrize("value", [None, "", "upd_live_0123456789abcdef", '{"apiKey": null}'])
def test_a_key_that_cannot_be_moved_is_said_and_the_rest_is(table, secrets, capsys, value):
    secrets.values.pop(STACK_SECRET)
    if value is not None:
        secrets.values[STACK_SECRET] = value
    run(table, secrets)
    said = capsys.readouterr().out
    assert ("set a new one" if value and value.startswith("upd") else "none to copy") in said
    assert OWN_SECRET not in secrets.values
    assert BenchStore(table, tenant=SUB).get("pilot")


@pytest.fixture
def aws(monkeypatch, table, secrets) -> SimpleNamespace:
    user = {"Attributes": [{"Name": "email", "Value": "a@b.c"}, {"Name": "sub", "Value": SUB}]}
    aws = SimpleNamespace(users=[user], outputs={"TableName": "t", "UserPoolId": "p"}, denied=False)

    def describe_stacks(StackName: str) -> dict[str, Any]:  # noqa: N803
        if aws.denied:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "DescribeStacks")
        outputs = [{"OutputKey": k, "OutputValue": v} for k, v in aws.outputs.items()]
        return {"Stacks": [{"Outputs": outputs}]}

    clients = {
        "cloudformation": SimpleNamespace(describe_stacks=describe_stacks),
        "cognito-idp": SimpleNamespace(list_users=lambda **_: {"Users": aws.users}),
        "secretsmanager": secrets,
    }
    monkeypatch.setattr(move.boto3, "client", lambda name, region_name: clients[name])
    monkeypatch.setattr(
        move.boto3, "resource", lambda *_, **__: SimpleNamespace(Table=lambda name: table)
    )
    return aws


def test_the_command_finds_the_user_and_the_stack(aws, table, capsys):
    argv = ["--stack", "s", "--email", "a@b.c"]
    assert move.main(argv) == 0
    assert f"to a@b.c ({SUB})" in capsys.readouterr().out
    assert BenchStore(table, tenant=SUB).list() == []
    assert move.main([*argv, "--apply"]) == 0
    assert len(BenchStore(table, tenant=SUB).list()) == 1
    with pytest.raises(SystemExit):
        move.main([*argv, "--delete-old"])

    assert move.main(["--stack", "s", "--email", 'a"b']) == 1
    for users in ([], aws.users * 2):
        aws.users = users
        assert move.main(argv) == 1
    aws.outputs = {}
    assert move.main(argv) == 1
    aws.denied = True
    assert move.main(argv) == 1
    assert "AWS refused" in capsys.readouterr().err
