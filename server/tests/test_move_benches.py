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
from nimbus.agentjobs.grades import GRADING_PREFIX, GradeStore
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
    graded = json.dumps({"validation": "a" * 64, "sha": "b" * 40})
    table.put_item(Item={"pk": "BENCHMARK#pilot", "sk": f"{GRADING_PREFIX}t0", "grading": graded})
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


def run(table: Table, secrets: Secrets, *, apply: bool = True, delete_old: bool = False) -> bool:
    return move.move(table, secrets, "s", SUB, apply=apply, delete_old=delete_old)


def test_it_spells_what_the_server_does():
    assert CLAIMS_KEY == move.CLAIMS_KEY and RUN_SK == move.RUN_SK
    assert contract.ISSUED_KEY.pattern == move.ISSUED_KEY.pattern


def test_nothing_changes_until_told_to(table, secrets, capsys):
    before, kept = list(table.items), dict(secrets.values)
    run(table, secrets, apply=False)
    assert table.items == before and secrets.values == kept
    said = capsys.readouterr().out
    assert "BENCHMARK#pilot (2 items): to move" in said and "Nothing was changed" in said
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


def rows(table: Table, pk: str) -> list[dict[str, Any]]:
    return [i for i in table.items if i["pk"] == pk]


@pytest.mark.parametrize("when", ["before", "during"])
def test_a_bench_or_suite_of_their_own_with_that_id_is_never_mixed_with_the_old(
    table, secrets, capsys, monkeypatch, when
):
    old = {pk: rows(table, pk) for pk in ("BENCHMARK#pilot", suite_key("core"))}
    own_suite = {"pk": suite_key("core", SUB), "sk": "REV#1", "suite": "theirs"}

    def make_their_own() -> None:
        if rows(table, own_suite["pk"]):
            return
        BenchStore(table, tenant=SUB).create({**full(benchmark_id="pilot"), "created_at": "mine"})
        table.add(own_suite, {**own_suite, "sk": "REV#2"})

    if when == "before":
        make_their_own()
    else:
        claim = move.claim
        monkeypatch.setattr(move, "claim", lambda *a: (make_their_own(), claim(*a))[1])
    for _ in range(2):
        assert run(table, secrets, delete_old=True) is False
        assert [i["sk"] for i in rows(table, f"BENCHMARK#T#{SUB}#pilot")] == ["META"]
        assert BenchStore(table, tenant=SUB).get("pilot")["created_at"] == "mine"
        assert [i.get("suite") for i in rows(table, own_suite["pk"])] == ["theirs", "theirs"]
        assert {pk: rows(table, pk) for pk in old} == old
        assert capsys.readouterr().out.count("LEFT ALONE") == 2
    # What had no such trouble was moved.
    assert ValidationStore(table, tenant=SUB).current("k") is not None
    assert rows(table, validation_pk("k")) == [
        i for i in rows(table, validation_pk("k")) if i["sk"] == RUN_SK
    ]


def test_a_move_cut_short_is_finished_and_never_done_again(table, secrets, monkeypatch):
    put = move.put_new

    def cut(table: Any, item: dict[str, Any]) -> None:
        if item["sk"] != "META":
            raise KeyboardInterrupt
        put(table, item)

    monkeypatch.setattr(move, "put_new", cut)
    with pytest.raises(KeyboardInterrupt):
        run(table, secrets)
    assert len(rows(table, f"BENCHMARK#T#{SUB}#pilot")) == 1
    monkeypatch.setattr(move, "put_new", put)
    assert run(table, secrets) is True
    copies = rows(table, f"BENCHMARK#T#{SUB}#pilot")
    assert len(copies) == 2
    # Something the user removed since stays removed, though the old item is still there.
    gone = next(i for i in copies if i["sk"] != "META")
    table.delete_item(Key={"pk": gone["pk"], "sk": gone["sk"]})
    assert run(table, secrets) is True
    assert len(rows(table, f"BENCHMARK#T#{SUB}#pilot")) == 1


@pytest.mark.parametrize("sk", ["REV#000002", "REV#000003"])
@pytest.mark.parametrize("cut_short", [True, False])
def test_what_they_do_to_part_of_a_suite_does_not_pass_for_the_move(
    table, secrets, monkeypatch, capsys, sk, cut_short
):
    """Only revision 1 was there when they published one of their own."""
    old, new = suite_key("two"), suite_key("two", SUB)
    table.add(*({"pk": old, "sk": f"REV#00000{n}", "suite": f"old {n}"} for n in (1, 2)))
    theirs = {"pk": new, "sk": sk, "suite": "theirs"}
    put = move.put_new

    def publish(table: Any, item: dict[str, Any]) -> None:
        if item["pk"] == new and not table.get_item(Key={"pk": new, "sk": sk}):
            table.add(theirs)
            if cut_short:
                raise KeyboardInterrupt
        put(table, item)

    monkeypatch.setattr(move, "put_new", publish)
    if cut_short:
        with pytest.raises(KeyboardInterrupt):
            run(table, secrets)
    for _ in range(2):
        assert run(table, secrets, delete_old=True) is False
        assert f"{old} (2 items): LEFT ALONE" in (said := capsys.readouterr().out) or (
            f"{old}: LEFT ALONE" in said
        )
        assert [i["suite"] for i in rows(table, old)] == ["old 1", "old 2"]
        assert theirs in rows(table, new)
        assert rows(table, move.marker_key(old)["pk"])[0]["state"] == "started"


def test_what_became_one_users_does_not_become_anothers_too(table, secrets):
    run(table, secrets)
    assert move.move(table, secrets, "s", "eve", apply=True, delete_old=True) is False
    assert rows(table, "BENCHMARK#T#eve#pilot") == [] and len(rows(table, "BENCHMARK#pilot")) == 2


def test_old_items_added_after_the_move_are_not_deleted(table, secrets):
    run(table, secrets)
    table.add({"pk": "BENCHMARK#pilot", "sk": "CELL#late"})
    assert run(table, secrets, delete_old=True) is False
    assert len(rows(table, "BENCHMARK#pilot")) == 3
    assert rows(table, suite_key("core")) == []


def test_a_key_saved_under_settings_meanwhile_is_kept(table, secrets, monkeypatch, capsys):
    theirs = json.dumps({"apiKey": issued("1", "c")})

    def create_secret(**given: Any) -> None:
        secrets.values[given["Name"]] = theirs
        raise ClientError({"Error": {"Code": "ResourceExistsException"}}, "CreateSecret")

    monkeypatch.setattr(secrets, "create_secret", create_secret)
    run(table, secrets)
    assert secrets.values[OWN_SECRET] == theirs
    assert "their own secret is there now" in capsys.readouterr().out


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


def test_the_command_fails_when_something_was_left_alone(aws, table, capsys):
    BenchStore(table, tenant=SUB).create(full(benchmark_id="pilot"))
    assert move.main(["--stack", "s", "--email", "a@b.c", "--apply"]) == 1
    assert "left alone" in capsys.readouterr().err
