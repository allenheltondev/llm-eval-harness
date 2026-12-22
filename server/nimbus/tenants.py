"""Tenants: whose benches, suites, grades and validation evidence an item is (#150).

A tenant is one user, and its id is their Cognito ``sub``, as in the other apps on the
shared pool. It comes from the verified token, or the user an MCP key acts as, and never
from anything a request says.

The owner. What a stack stored before it had tenants belongs to no ``sub``, and keeps the
keys it had. ``NIMBUS_OWNER_SUB`` names the user it is all for: they are the ``default``
tenant. Until it is set everyone is, sharing one set of benches as they did before.

Keys. The default tenant's have no tenant in them; any other's do::

    BENCHMARK#{id}            the default tenant's
    BENCHMARK#T#{sub}#{id}    another user's

``T#{sub}#`` comes after the partition's name so that an IAM ``dynamodb:LeadingKeys``
condition can name one tenant (``VALIDATION#T#{sub}#*``) or a whole partition
(``VALIDATION#*``). An id holding a ``#`` is refused by :func:`scoped`: as a default
tenant's id it could otherwise spell another tenant's key.

Updraft's jobs arrive naming the installation that ran them, not a user. One item,
``pk TENANTS, sk META``, says whose each installation is: a user's from when they save a key
of it that Updraft accepts (:func:`nimbus.agentjobs.updraft_key.claim`). They see its jobs,
and the default tenant sees those of the installations nobody has claimed. By the same rule
a key only starts jobs while its installation is the caller's: another's would be reported
to someone else. An installation is its id alone: Updraft's are GitHub App installations,
whose ids no two share.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError
from fastapi import Depends, Request

from nimbus.config import Settings, get_settings
from nimbus.errors import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from nimbus.store import ddb_items

DEFAULT_TENANT = "default"
TENANT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
CLAIMS_KEY = {"pk": "TENANTS", "sk": "META"}
ATTEMPTS = 4


def tenant_ok(tenant: str) -> str:
    """``tenant`` when it can be part of a key."""
    if not TENANT_ID.fullmatch(tenant):
        raise BadRequestError("That is not a tenant's id", detail={"tenant": tenant})
    return tenant


def listing(partition: str, tenant: str) -> str:
    """The index partition listing the tenant's items of one kind."""
    return partition if tenant == DEFAULT_TENANT else f"{partition}#T#{tenant_ok(tenant)}"


def scoped(partition: str, tenant: str, item_id: str) -> str:
    """The ``pk`` of the tenant's item ``item_id``."""
    if "#" in item_id:
        raise NotFoundError("No item with that id", detail={"id": item_id})
    return f"{listing(partition, tenant)}#{item_id}"


@dataclass(frozen=True)
class Tenant:
    """The tenant a request is for."""

    id: str = DEFAULT_TENANT
    #: The Updraft installations it claimed; of the default tenant, those others did.
    installations: frozenset[str] = field(default_factory=frozenset)

    @property
    def is_default(self) -> bool:
        return self.id == DEFAULT_TENANT

    def owns(self, installation: str | None) -> bool:
        """Whether an Updraft installation is this tenant's. One that cannot be told
        (``None``) is the default tenant's while nobody has claimed any."""
        if installation is None:
            return self.is_default and not self.installations
        return (installation in self.installations) != self.is_default

    def sees_job(self, job: Mapping[str, Any]) -> bool:
        """Whether a stored job (by Updraft's ``tenant_id``) is this tenant's."""
        return self.owns(str(job.get("tenant_id")))


class InstallationClaims:
    """Which user claimed which Updraft installation, in one item of the stack's table."""

    def __init__(self, table: Any) -> None:
        self._table = table

    def _read(self) -> tuple[dict[str, str], int]:
        item = self._table.get_item(Key=CLAIMS_KEY, ConsistentRead=True).get("Item")
        if not item:
            return {}, 0
        claims = ddb_items.parse_json(item.get("installations"), default={}) or {}
        return claims, int(item["version"])

    def tenant(self, tenant_id: str) -> Tenant:
        claims, _ = self._read()
        if tenant_id == DEFAULT_TENANT:
            return Tenant(DEFAULT_TENANT, frozenset(claims))
        return Tenant(tenant_id, frozenset(i for i, sub in claims.items() if sub == tenant_id))

    def claim(self, installation: str, tenant_id: str) -> None:
        """Make an installation a user's, for good: it is never taken from who has it."""
        for _ in range(ATTEMPTS):
            claims, version = self._read()
            if claims.setdefault(installation, tenant_id) != tenant_id:
                raise ConflictError(
                    "Another account on this stack already uses that Updraft installation",
                    detail={"installation": installation},
                )
            try:
                self._table.put_item(
                    Item={
                        **CLAIMS_KEY,
                        "version": version + 1,
                        "installations": ddb_items.dump_json(claims),
                    },
                    ConditionExpression=Attr("version").eq(version)
                    if version
                    else Attr("pk").not_exists(),
                )
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
                continue
            return
        raise ConflictError("Others were connecting Updraft at the same time; try again")


def installation_claims(settings: Settings) -> InstallationClaims:
    from nimbus.evals.ddb_reader import build_table

    return InstallationClaims(build_table(str(settings.eval_table), settings.aws_region))


def tenant_of(settings: Settings, sub: str | None) -> Tenant:
    """The tenant of the user ``sub``; the default one where there is nobody to tell apart:
    no owner named, no sign-in, or no table (a local server)."""
    if not settings.eval_table or not settings.owner_sub or sub is None:
        return Tenant()
    sub = sub.lower()
    if sub == settings.owner_sub.lower():
        return installation_claims(settings).tenant(DEFAULT_TENANT)
    if sub == DEFAULT_TENANT or not TENANT_ID.fullmatch(sub):
        raise ForbiddenError("This sign-in names no user, so it has no tenant")
    return installation_claims(settings).tenant(sub)


def get_tenant(request: Request, settings: Settings = Depends(get_settings)) -> Tenant:
    """The caller's tenant. ``request.state.user`` is what ``require_auth`` verified: absent
    only when this server asks nobody to sign in."""
    claims = getattr(request.state, "user", None)
    if claims is None:
        return Tenant()
    return tenant_of(settings, str(claims.get("sub") or ""))
