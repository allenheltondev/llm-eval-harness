"""Tenants: whose benches, suites, grades and validation evidence an item is (#150).

A tenant is a team using this stack. It comes from who the caller is -- the verified
token's subject, or the user an MCP key acts as -- and never from anything a request
says. A user nobody has assigned is in the ``default`` tenant.

Keys. The default tenant's items keep the keys every item had before there were tenants,
so none is rewritten. Any other tenant's id is part of the partition key::

    BENCHMARK#{id}              the default tenant's
    BENCHMARK#T#{tenant}#{id}   another tenant's

``T#{tenant}#`` comes after the partition's name so that an IAM ``dynamodb:LeadingKeys``
condition can name one tenant (``VALIDATION#T#acme#*``) or a whole partition
(``VALIDATION#*``). An id holding a ``#`` is refused by :func:`scoped`: as a default
tenant's id it could otherwise spell another tenant's key.

Two items say who is where, both written by ``nimbus tenants`` with AWS credentials and
only read by the server::

    pk TENANTS                sk META   every tenant, and the Updraft installations it owns
    pk TENANTMEMBER#{sub}     sk META   the tenant of one user

Updraft's jobs arrive naming the installation that ran them, not a Nimbus tenant. A tenant
sees the jobs of the installations it owns; the default tenant sees those nobody owns. By
the same rule a tenant may only start jobs with the key of an installation it owns
(:func:`nimbus.agentjobs.updraft_key.require_owned`): another's would be reported to someone
else. An installation is its id alone: Updraft's are GitHub App installations, whose ids
no two share, whichever Updraft they are on.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError
from fastapi import Depends, Request

from nimbus.config import Settings, get_settings
from nimbus.errors import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from nimbus.store import ddb_items

DEFAULT_TENANT = "default"
TENANT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
#: An Updraft installation's id, as its keys and its jobs spell it.
INSTALLATION = re.compile(r"[1-9][0-9]{0,15}")
REGISTRY_PK = "TENANTS"
MEMBER_PREFIX = "TENANTMEMBER#"
META_SK = "META"
ATTEMPTS = 4


def tenant_ok(tenant: str) -> str:
    """``tenant`` when it can be a tenant's id."""
    if not TENANT_ID.fullmatch(tenant):
        raise BadRequestError(
            "A tenant id is 1-32 lowercase letters, digits or '-', starting with a letter or digit",
            detail={"tenant": tenant},
        )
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
    #: The Updraft installations it owns; of the default tenant, those others own.
    installations: frozenset[str] = field(default_factory=frozenset)

    @property
    def is_default(self) -> bool:
        return self.id == DEFAULT_TENANT

    def owns(self, installation: str | None) -> bool:
        """Whether an Updraft installation is this tenant's. One that cannot be told
        (``None``) is the default tenant's while no other tenant owns any."""
        if installation is None:
            return self.is_default and not self.installations
        return (installation in self.installations) != self.is_default

    def sees_job(self, job: Mapping[str, Any]) -> bool:
        """Whether a stored job (by Updraft's ``tenant_id``) is this tenant's."""
        return self.owns(str(job.get("tenant_id")))


class TenantStore:
    """The tenants of a stack and who is in them, on its table."""

    def __init__(self, table: Any) -> None:
        self._table = table

    def _registry(self) -> tuple[dict[str, dict[str, Any]], int]:
        item = self._table.get_item(
            Key={"pk": REGISTRY_PK, "sk": META_SK}, ConsistentRead=True
        ).get("Item")
        if not item:
            return {}, 0
        return ddb_items.parse_json(item.get("tenants"), default={}) or {}, int(item["version"])

    def tenants(self) -> dict[str, dict[str, Any]]:
        """Every tenant but the default one, by id: ``{name, installations}``."""
        return self._registry()[0]

    def _change(self, change: Callable[[dict[str, dict[str, Any]]], None]) -> None:
        for _ in range(ATTEMPTS):
            tenants, version = self._registry()
            change(tenants)
            try:
                self._table.put_item(
                    Item={
                        "pk": REGISTRY_PK,
                        "sk": META_SK,
                        "version": version + 1,
                        "tenants": ddb_items.dump_json(tenants),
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
        raise ConflictError("The tenants kept changing at the same time; try again")

    def create(self, tenant: str, name: str | None = None) -> None:
        tenant_ok(tenant)

        def add(tenants: dict[str, dict[str, Any]]) -> None:
            if tenant == DEFAULT_TENANT or tenant in tenants:
                raise ConflictError("That tenant already exists", detail={"tenant": tenant})
            tenants[tenant] = {"name": name or tenant, "installations": []}

        self._change(add)

    def connect(self, tenant: str, installation: str) -> None:
        """Make an Updraft installation's jobs the tenant's; the default tenant's again when
        ``tenant`` is that. An installation is one tenant's at a time."""
        if not INSTALLATION.fullmatch(installation):
            raise BadRequestError(
                "An Updraft installation id is a number", detail={"installation": installation}
            )

        def claim(tenants: dict[str, dict[str, Any]]) -> None:
            if tenant != DEFAULT_TENANT:
                self._known(tenants, tenant)
            for entry in tenants.values():
                entry["installations"] = [i for i in entry["installations"] if i != installation]
            if tenant != DEFAULT_TENANT:
                tenants[tenant]["installations"].append(installation)

        self._change(claim)

    def assign(self, sub: str, tenant: str) -> None:
        """Put a user in a tenant: out of the one they were in."""
        key = {"pk": MEMBER_PREFIX + sub.lower(), "sk": META_SK}
        if tenant == DEFAULT_TENANT:
            self._table.delete_item(Key=key)
            return
        self._known(self.tenants(), tenant)
        self._table.put_item(Item={**key, "tenant": tenant})

    @staticmethod
    def _known(tenants: Mapping[str, Any], tenant: str) -> None:
        if tenant not in tenants:
            raise NotFoundError("No tenant with that id", detail={"tenant": tenant})

    def of(self, sub: str) -> Tenant:
        """The tenant of a user. One assigned to a tenant that is not there gets nothing."""
        item = self._table.get_item(
            Key={"pk": MEMBER_PREFIX + sub.lower(), "sk": META_SK}, ConsistentRead=True
        ).get("Item")
        tenants = self.tenants()
        if not item:
            owned = {i for entry in tenants.values() for i in entry["installations"]}
            return Tenant(DEFAULT_TENANT, frozenset(owned))
        tenant = str(item.get("tenant"))
        if tenant not in tenants:
            raise ForbiddenError(
                "This account is assigned to a tenant this stack does not have",
                detail={"tenant": tenant},
            )
        return Tenant(tenant, frozenset(tenants[tenant]["installations"]))


def tenant_of(settings: Settings, sub: str | None) -> Tenant:
    """The tenant of the user ``sub``; the default one where there is no sign-in or no table
    (a local server), so nobody to tell apart."""
    if not settings.eval_table or sub is None:
        return Tenant()
    from nimbus.evals.ddb_reader import build_table

    return TenantStore(build_table(settings.eval_table, settings.aws_region)).of(sub)


def get_tenant(request: Request, settings: Settings = Depends(get_settings)) -> Tenant:
    """The caller's tenant. ``request.state.user`` is what ``require_auth`` verified: absent
    only when this server asks nobody to sign in."""
    claims = getattr(request.state, "user", None)
    if claims is None:
        return Tenant()
    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub:
        raise ForbiddenError("This sign-in names no user, so it has no tenant")
    return tenant_of(settings, sub)
