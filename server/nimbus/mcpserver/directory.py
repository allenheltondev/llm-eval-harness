"""May a key's user still use this stack? Asked of the Cognito user pool, every time.

The web app learns this from the ``cognito:groups`` claim in a one-hour token
(:func:`nimbus.auth.require_auth`). A key lives for months, so the claim it was minted
with proves nothing today: the endpoint asks the pool on every request instead, and
removing someone from ``NIMBUS_AUTH_REQUIRED_GROUP`` (``make revoke-access``) or
disabling their account switches off every key they hold at once.

Fails closed: when the pool cannot answer, the error propagates and the request is
refused (503), never waved through. A user the pool no longer has is an answer, not an
outage: they may not.
"""

from __future__ import annotations

import functools
from typing import Any

import boto3
from botocore.exceptions import ClientError

from nimbus.config import Settings
from nimbus.mcpserver.grant import KeyUser, UserDirectory


def _attribute(attributes: list[dict[str, str]] | None, name: str) -> str | None:
    return next((a.get("Value") for a in attributes or [] if a.get("Name") == name), None)


class CognitoUserDirectory:
    """:class:`~nimbus.mcpserver.grant.UserDirectory` over a ``cognito-idp`` client."""

    def __init__(self, user_pool_id: str, required_group: str | None, client: Any) -> None:
        self.user_pool_id = user_pool_id
        #: ``None``: any enabled user of the pool, as the web app with no group set.
        self.required_group = required_group
        self._client = client

    def _get_user(self, username: str) -> dict[str, Any] | None:
        try:
            return self._client.admin_get_user(UserPoolId=self.user_pool_id, Username=username)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") == "UserNotFoundException":
                return None
            raise

    def may_use_stack(self, username: str) -> bool:
        user = self._get_user(username)
        if user is None or user.get("Enabled") is False:
            return False
        if self.required_group is None:
            return True
        kwargs: dict[str, Any] = {"UserPoolId": self.user_pool_id, "Username": username}
        while True:
            page = self._client.admin_list_groups_for_user(**kwargs)
            # Exactly as nimbus.auth matches the claim: group names are case-sensitive.
            if any(g.get("GroupName") == self.required_group for g in page.get("Groups") or []):
                return True
            if not page.get("NextToken"):
                return False
            kwargs["NextToken"] = page["NextToken"]

    def find_by_email(self, email: str) -> KeyUser | None:
        """The one user with this email, to mint a key for; ``None`` for none or several."""
        # Quotes and backslashes cannot be in an email Cognito would match anyway, and
        # dropping them keeps the value inside its quotes in the filter.
        safe = email.replace('"', "").replace("\\", "")
        users = self._client.list_users(
            UserPoolId=self.user_pool_id, Filter=f'email = "{safe}"', Limit=2
        ).get("Users", [])
        if len(users) != 1:
            return None
        sub = _attribute(users[0].get("Attributes"), "sub")
        if not sub:
            return None
        return KeyUser(
            sub=sub,
            username=users[0]["Username"],
            email=_attribute(users[0].get("Attributes"), "email"),
        )

    def email_of(self, username: str) -> str | None:
        """The user's email (an access token carries none), or ``None``."""
        user = self._get_user(username)
        return _attribute(user.get("UserAttributes"), "email") if user else None


@functools.cache
def cognito_client(region: str) -> Any:
    """One ``cognito-idp`` client per region, built once per process."""
    return boto3.client("cognito-idp", region_name=region)


def user_directory(settings: Settings) -> UserDirectory | None:
    """The deployed stack's directory: its user pool and required group.

    ``None`` without a table and a pool, the same condition as
    :func:`nimbus.mcpserver.keys.key_verifier`: no keys, nobody to ask about.
    """
    if not settings.eval_table or not settings.auth_user_pool_id:
        return None
    return CognitoUserDirectory(
        settings.auth_user_pool_id,
        settings.auth_required_group,
        cognito_client(settings.aws_region),
    )
