"""May a key's user still use the stack? The user pool says, on every request (#130).

A real ``cognito-idp`` client with botocore's ``Stubber``: each call is checked
against the service model (operation, parameters) and answered from the queue, so
nothing reaches AWS.
"""

from __future__ import annotations

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

from nimbus.config import Settings
from nimbus.mcpserver import directory
from nimbus.mcpserver.directory import CognitoUserDirectory, cognito_client, user_directory
from nimbus.mcpserver.grant import KeyUser

POOL = "us-east-1_AbCdEf123"
USERNAME = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"


@pytest.fixture
def cognito():
    client = boto3.client(
        "cognito-idp",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    with Stubber(client) as stubber:
        yield client, stubber
        stubber.assert_no_pending_responses()


def _user(stubber: Stubber, *, enabled: bool = True) -> None:
    stubber.add_response(
        "admin_get_user",
        {
            "Username": USERNAME,
            "Enabled": enabled,
            "UserAttributes": [{"Name": "email", "Value": "ada@example.com"}],
        },
        {"UserPoolId": POOL, "Username": USERNAME},
    )


def _groups(stubber: Stubber, names: list[str], *, token: str | None = None, after=None) -> None:
    response: dict = {"Groups": [{"GroupName": n} for n in names]}
    if token:
        response["NextToken"] = token
    expected = {"UserPoolId": POOL, "Username": USERNAME}
    if after:
        expected["NextToken"] = after
    stubber.add_response("admin_list_groups_for_user", response, expected)


def test_an_enabled_member_of_the_group_may_use_the_stack(cognito) -> None:
    client, stubber = cognito
    _user(stubber)
    _groups(stubber, ["rsc-free"], token="page-2")
    _groups(stubber, ["nimbus-prod"], after="page-2")
    assert CognitoUserDirectory(POOL, "nimbus-prod", client).may_use_stack(USERNAME) is True


def test_a_user_removed_from_the_group_is_refused(cognito) -> None:
    client, stubber = cognito
    _user(stubber)
    _groups(stubber, ["rsc-free", "Nimbus-Prod"])  # names are case-sensitive
    assert CognitoUserDirectory(POOL, "nimbus-prod", client).may_use_stack(USERNAME) is False


def test_a_disabled_user_is_refused_without_asking_about_groups(cognito) -> None:
    client, stubber = cognito
    _user(stubber, enabled=False)
    assert CognitoUserDirectory(POOL, "nimbus-prod", client).may_use_stack(USERNAME) is False


def test_without_a_required_group_any_enabled_user_may(cognito) -> None:
    client, stubber = cognito
    _user(stubber)
    assert CognitoUserDirectory(POOL, None, client).may_use_stack(USERNAME) is True


def test_a_user_the_pool_no_longer_has_is_refused(cognito) -> None:
    client, stubber = cognito
    stubber.add_client_error("admin_get_user", "UserNotFoundException")
    assert CognitoUserDirectory(POOL, "nimbus-prod", client).may_use_stack(USERNAME) is False


@pytest.mark.parametrize("operation", ["admin_get_user", "admin_list_groups_for_user"])
def test_a_pool_that_cannot_answer_fails_closed(cognito, operation) -> None:
    client, stubber = cognito
    if operation == "admin_list_groups_for_user":
        _user(stubber)
    stubber.add_client_error(operation, "TooManyRequestsException")
    with pytest.raises(ClientError):
        CognitoUserDirectory(POOL, "nimbus-prod", client).may_use_stack(USERNAME)


def test_find_by_email_returns_exactly_one_user(cognito) -> None:
    client, stubber = cognito
    stubber.add_response(
        "list_users",
        {
            "Users": [
                {
                    "Username": USERNAME,
                    "Attributes": [
                        {"Name": "sub", "Value": USERNAME},
                        {"Name": "email", "Value": "ada@example.com"},
                    ],
                }
            ]
        },
        {"UserPoolId": POOL, "Filter": 'email = "ada@example.com"', "Limit": 2},
    )
    found = CognitoUserDirectory(POOL, None, client).find_by_email('ada@exa"mple.com\\')
    assert found == KeyUser(sub=USERNAME, username=USERNAME, email="ada@example.com")


@pytest.mark.parametrize(
    "users",
    [
        [],
        [{"Username": "a", "Attributes": []}, {"Username": "b", "Attributes": []}],
        [{"Username": "a", "Attributes": [{"Name": "email", "Value": "x@y.z"}]}],
    ],
    ids=["none", "several", "no sub"],
)
def test_find_by_email_is_none_unless_one_user_matches(cognito, users) -> None:
    client, stubber = cognito
    stubber.add_response("list_users", {"Users": users})
    assert CognitoUserDirectory(POOL, None, client).find_by_email("x@y.z") is None


def test_email_of_reads_the_users_attributes(cognito) -> None:
    client, stubber = cognito
    _user(stubber)
    stubber.add_client_error("admin_get_user", "UserNotFoundException")
    users = CognitoUserDirectory(POOL, None, client)
    assert users.email_of(USERNAME) == "ada@example.com"
    assert users.email_of(USERNAME) is None


def test_the_provider_needs_a_table_and_a_pool(monkeypatch) -> None:
    for name in ("NIMBUS_EVAL_TABLE", "NIMBUS_AUTH_USER_POOL_ID", "NIMBUS_AUTH_REQUIRED_GROUP"):
        monkeypatch.delenv(name, raising=False)
    assert user_directory(Settings()) is None
    assert user_directory(Settings(eval_table="t")) is None
    assert user_directory(Settings(auth_user_pool_id=POOL)) is None
    monkeypatch.setattr(directory, "cognito_client", lambda region: ("client", region))
    users = user_directory(
        Settings(
            eval_table="t", auth_user_pool_id=POOL, auth_required_group="g", aws_region="eu-west-1"
        )
    )
    assert isinstance(users, CognitoUserDirectory)
    assert (users.user_pool_id, users.required_group, users._client) == (
        POOL,
        "g",
        ("client", "eu-west-1"),
    )


def test_one_client_per_region() -> None:
    cognito_client.cache_clear()
    try:
        assert cognito_client("us-east-1") is cognito_client("us-east-1")
        assert cognito_client("us-east-1").meta.region_name == "us-east-1"
    finally:
        cognito_client.cache_clear()
