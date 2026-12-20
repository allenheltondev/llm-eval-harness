"""``nimbus keys`` (#130): mint, list and revoke MCP keys with AWS credentials.

The table is :class:`tests.fake_table.FakeTable`; Cognito and CloudFormation are real
clients under botocore's ``Stubber``. The key must reach stdout exactly once, at mint,
and nowhere else -- not stderr, not the log, not ``list``.
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import boto3
import pytest
from botocore.stub import Stubber

from nimbus.cli import keys_commands
from nimbus.cli.main import main
from nimbus.mcpserver.grant import KeyUser
from nimbus.mcpserver.key_store import DynamoKeyStore
from nimbus.mcpserver.keys import mint_key, verify_key
from tests.fake_table import FakeTable

POOL = "eu-west-2_AbCdEf123"
SUB = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
EMAIL = "ada@example.com"
TABLE_FLAGS = ["--table", "nimbus-table", "--user-pool-id", POOL, "--group", "nimbus-prod"]


@dataclass
class Result:
    code: int
    out: str
    err: str


@dataclass
class Aws:
    table: FakeTable
    cognito: Stubber
    cloudformation: Stubber
    tables: list[tuple[str, str]]
    regions: list[str | None]


def _client(service: str):
    return boto3.client(
        service, region_name="us-east-1", aws_access_key_id="t", aws_secret_access_key="t"
    )


@pytest.fixture
def aws(monkeypatch):
    for name in (
        "NIMBUS_EVAL_TABLE",
        "NIMBUS_AUTH_USER_POOL_ID",
        "NIMBUS_AUTH_REQUIRED_GROUP",
        "NIMBUS_AWS_REGION",
    ):
        monkeypatch.delenv(name, raising=False)
    table = FakeTable()
    cognito, cloudformation = _client("cognito-idp"), _client("cloudformation")
    state = Aws(table, Stubber(cognito), Stubber(cloudformation), [], [])

    def dynamodb_table(name: str, region: str):
        state.tables.append((name, region))
        return table

    def cognito_for(region: str):
        state.regions.append(region)
        return cognito

    monkeypatch.setattr(keys_commands, "dynamodb_table", dynamodb_table)
    monkeypatch.setattr(keys_commands, "cognito", cognito_for)
    monkeypatch.setattr(keys_commands, "cloudformation", lambda region: cloudformation)
    with state.cognito, state.cloudformation:
        yield state
        state.cognito.assert_no_pending_responses()
        state.cloudformation.assert_no_pending_responses()


def run(*argv: str) -> Result:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err)
    return Result(code, out.getvalue(), err.getvalue())


def _found(aws: Aws, email: str = EMAIL) -> None:
    aws.cognito.add_response(
        "list_users",
        {
            "Users": [
                {
                    "Username": SUB,
                    "Attributes": [
                        {"Name": "sub", "Value": SUB},
                        {"Name": "email", "Value": email},
                    ],
                }
            ]
        },
        {"UserPoolId": POOL, "Filter": f'email = "{email}"', "Limit": 2},
    )


def _member(aws: Aws, groups: list[str], *, enabled: bool = True) -> None:
    aws.cognito.add_response(
        "admin_get_user",
        {"Username": SUB, "Enabled": enabled},
        {"UserPoolId": POOL, "Username": SUB},
    )
    if enabled:
        aws.cognito.add_response(
            "admin_list_groups_for_user",
            {"Groups": [{"GroupName": g} for g in groups]},
            {"UserPoolId": POOL, "Username": SUB},
        )


def _store(aws: Aws) -> DynamoKeyStore:
    return DynamoKeyStore(aws.table)


# --------------------------------------------------------------------------- #
# create
# --------------------------------------------------------------------------- #


def test_create_prints_the_key_once_alone_on_stdout(aws) -> None:
    _found(aws)
    _member(aws, ["rsc-free", "nimbus-prod"])
    result = run(
        "keys", "create", "--label", "laptop claude", "--user", EMAIL,
        "--scope", "bench:write", "--scope", "all:read", "--days", "30", "-v", *TABLE_FLAGS,
    )  # fmt: skip
    assert result.code == 0, result.err
    key = result.out.strip()
    assert result.out == key + "\n" and key.startswith("nimbusmcp_")
    secret = key.split(".")[1]
    assert secret not in result.err and key not in result.err
    key_id = key.removeprefix("nimbusmcp_").split(".")[0]
    assert f"minted {key_id} (laptop claude) acting as {EMAIL}" in result.err
    assert "nimbus keys revoke " + key_id in result.err
    # The region came from the pool id.
    assert aws.tables == [("nimbus-table", "eu-west-2")] and aws.regions == ["eu-west-2"]
    grant = verify_key(_store(aws), key)
    assert grant.user == KeyUser(sub=SUB, username=SUB, email=EMAIL)
    assert "bench:write" in grant.scopes and "runs:read" in grant.scopes
    expires = datetime.fromisoformat(grant.expires_at) - datetime.fromisoformat(
        _store(aws).get(key_id).created_at
    )
    assert expires == timedelta(days=30)


def test_create_json_carries_the_key_once_with_its_record(aws) -> None:
    _found(aws)
    _member(aws, ["nimbus-prod"])
    result = run(
        "keys", "create", "--json", "--label", "ci", "--user", EMAIL, "--scope", "runs:read",
        *TABLE_FLAGS,
    )  # fmt: skip
    assert result.code == 0, result.err
    body = json.loads(result.out)
    assert result.out.count(body["key"]) == 1
    assert body["label"] == "ci" and body["scopes"] == ["runs:read"]
    assert "secret_hash" not in body
    assert body["key"].split(".")[1] not in result.err


def test_create_refuses_a_user_not_in_the_group(aws) -> None:
    _found(aws)
    _member(aws, ["rsc-free"])
    result = run(
        "keys", "create", "--label", "x", "--user", EMAIL, "--scope", "runs:read", *TABLE_FLAGS
    )
    assert result.code == 1
    assert result.out == ""
    assert "is not in group nimbus-prod" in result.err
    assert aws.table.items == []


def test_create_refuses_a_disabled_user_when_no_group_is_required(aws) -> None:
    _found(aws)
    _member(aws, [], enabled=False)
    result = run(
        "keys", "create", "--label", "x", "--user", EMAIL, "--scope", "runs:read",
        "--table", "t", "--user-pool-id", POOL,
    )  # fmt: skip
    assert result.code == 1 and "is disabled" in result.err
    assert aws.table.items == []


def test_create_refuses_an_email_that_is_not_one_user(aws) -> None:
    aws.cognito.add_response("list_users", {"Users": []})
    result = run(
        "keys", "create", "--label", "x", "--user", EMAIL, "--scope", "runs:read", *TABLE_FLAGS
    )
    assert result.code == 1 and f"no single user with email {EMAIL}" in result.err


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["--scope", "admin:write"], "Unknown scope admin:write"),
        (["--scope", "runs:read", "--days", "400"], "1 to 366 days"),
        (["--scope", "runs:read", "--label", "a;b"], "plain words"),
    ],
)
def test_create_with_a_bad_request_is_a_usage_error(aws, flags, message) -> None:
    _found(aws)
    _member(aws, ["nimbus-prod"])
    result = run("keys", "create", "--label", "x", "--user", EMAIL, *flags, *TABLE_FLAGS)
    assert result.code == 2 and message in result.err
    assert result.out == "" and aws.table.items == []


def test_create_needs_a_user_pool(aws) -> None:
    result = run(
        "keys", "create", "--label", "x", "--user", EMAIL, "--scope", "runs:read", "--table", "t"
    )
    assert result.code == 2 and "--user-pool-id" in result.err


def test_create_at_the_limit_fails(aws) -> None:
    user = KeyUser(sub=SUB, username=SUB, email=EMAIL)
    for n in range(5):
        mint_key(_store(aws), label=f"k{n}", scopes=["runs:read"], user=user)
    _found(aws)
    _member(aws, ["nimbus-prod"])
    result = run(
        "keys", "create", "--label", "x", "--user", EMAIL, "--scope", "runs:read", *TABLE_FLAGS
    )
    assert result.code == 1 and "5 live MCP keys" in result.err and result.out == ""


# --------------------------------------------------------------------------- #
# Where the stack is
# --------------------------------------------------------------------------- #


def test_the_stack_outputs_name_the_table_pool_and_group(aws) -> None:
    aws.cloudformation.add_response(
        "describe_stacks",
        {
            "Stacks": [
                {
                    "StackName": "nimbus-prod",
                    "CreationTime": datetime(2026, 1, 1, tzinfo=UTC),
                    "StackStatus": "UPDATE_COMPLETE",
                    "Outputs": [
                        {"OutputKey": "TableName", "OutputValue": "stack-table"},
                        {"OutputKey": "UserPoolId", "OutputValue": POOL},
                        {"OutputKey": "AccessGroupName", "OutputValue": "stack-group"},
                    ],
                }
            ]
        },
        {"StackName": "nimbus-prod"},
    )
    _found(aws)
    _member(aws, ["nimbus-prod"])  # not stack-group
    result = run(
        "keys", "create", "--stack", "nimbus-prod", "--label", "x", "--user", EMAIL,
        "--scope", "runs:read",
    )  # fmt: skip
    assert result.code == 1 and "is not in group stack-group" in result.err


def test_the_settings_name_the_stack_when_no_flag_does(aws, monkeypatch) -> None:
    monkeypatch.setenv("NIMBUS_EVAL_TABLE", "env-table")
    monkeypatch.setenv("NIMBUS_AWS_REGION", "ap-south-1")
    assert run("keys", "list").code == 0
    assert aws.tables == [("env-table", "ap-south-1")]
    assert run("keys", "list", "--region", "us-west-2").code == 0
    assert aws.tables[-1] == ("env-table", "us-west-2")


def test_without_a_table_it_is_a_usage_error(aws) -> None:
    result = run("keys", "list")
    assert result.code == 2 and "NIMBUS_EVAL_TABLE" in result.err


def test_an_aws_failure_is_reported_not_raised(aws) -> None:
    aws.cognito.add_client_error("list_users", "AccessDeniedException", "not allowed")
    result = run(
        "keys", "create", "--label", "x", "--user", EMAIL, "--scope", "runs:read", *TABLE_FLAGS
    )
    assert result.code == 1 and "AWS refused" in result.err and "not allowed" in result.err


# --------------------------------------------------------------------------- #
# list and revoke
# --------------------------------------------------------------------------- #


def test_list_shows_keys_but_never_a_key_or_hash(aws) -> None:
    user = KeyUser(sub=SUB, username=SUB, email=EMAIL)
    old = mint_key(
        _store(aws), label="old one", scopes=["runs:read"], user=user, days=1,
        now=datetime(2026, 1, 1, tzinfo=UTC),
    )  # fmt: skip
    live = mint_key(_store(aws), label="laptop", scopes=["bench:write"], user=user)
    verify_key(_store(aws), live.key)
    result = run("keys", "list", "--table", "t")
    assert result.code == 0
    lines = result.out.splitlines()
    assert lines[0].split() == ["ID", "LABEL", "USER", "SCOPES", "EXPIRES", "LAST", "USED"]
    assert old.record.id in lines[1] and "2026-01-02 (expired)" in lines[1] and "never" in lines[1]
    assert live.record.id in lines[2] and EMAIL in lines[2] and "never" not in lines[2]
    for minted in (old, live):
        assert minted.key.split(".")[1] not in result.out + result.err
        assert minted.record.secret_hash not in result.out

    as_json = run("keys", "list", "--table", "t", "--json")
    keys = json.loads(as_json.out)["keys"]
    assert [k["id"] for k in keys] == [old.record.id, live.record.id]
    assert all("secret_hash" not in k for k in keys)


def test_list_with_no_keys_says_so_on_stderr(aws) -> None:
    result = run("keys", "list", "--table", "t")
    assert result.code == 0 and result.out == "" and "no MCP keys in t" in result.err


def test_revoke_switches_the_key_off(aws) -> None:
    user = KeyUser(sub=SUB, username=SUB, email=EMAIL)
    minted = mint_key(_store(aws), label="x", scopes=["runs:read"], user=user)
    result = run("keys", "revoke", minted.record.id, "--table", "t")
    assert result.code == 0 and result.out == ""
    assert f"revoked {minted.record.id}" in result.err
    assert verify_key(_store(aws), minted.key) is None

    again = run("keys", "revoke", minted.record.id, "--table", "t", "--json")
    assert again.code == 1 and "No MCP key" in again.err


def test_revoke_json(aws) -> None:
    user = KeyUser(sub=SUB, username=SUB, email=EMAIL)
    minted = mint_key(_store(aws), label="x", scopes=["runs:read"], user=user)
    result = run("keys", "revoke", minted.record.id, "--table", "t", "--json")
    assert json.loads(result.out) == {"id": minted.record.id, "revoked": True}


def test_the_aws_clients_are_built_for_the_stacks_region() -> None:
    assert keys_commands.dynamodb_table("t", "eu-west-2").name == "t"
    assert keys_commands.cognito("eu-west-2").meta.region_name == "eu-west-2"
    assert keys_commands.cloudformation("eu-west-2").meta.region_name == "eu-west-2"
