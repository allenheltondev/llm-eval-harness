"""``/settings``: installation settings set from the app's Settings screen.

Today that is the Updraft connection (#105): which URL the Benchmarks tab reaches Updraft
at, how it authenticates, and the API key -- set and rotated here, write-only. The key is
never returned, logged or put in an error; the most of it shown is its prefix
(:func:`nimbus.agentjobs.updraft.key_prefix`) and when it was set.

Like every route but ``/health`` this is behind the stack's sign-in and access group. The
stack's own key is its owner's; anyone else sets their own (:mod:`nimbus.tenants`).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends

from nimbus.agentjobs import updraft as contract
from nimbus.agentjobs.benches import UpdraftClient
from nimbus.agentjobs.updraft_key import StoredKey, claim, current_key, key_store
from nimbus.config import Settings, get_settings
from nimbus.errors import AppError, BadRequestError, ConflictError
from nimbus.tenants import Tenant, get_tenant, tenant_of

router = APIRouter(tags=["settings"])


class KeyStoreUnavailableError(AppError):
    """This server has nowhere to keep a key set from the app."""

    status_code = 400
    code = "updraft_key_store_unavailable"


def _auth(settings: Settings, stored: StoredKey | None, tenant: Tenant) -> str:
    """How the Benchmarks tab reaches Updraft now: as :func:`nimbus.routers.benches.get_updraft`
    decides."""
    if settings.updraft_url and stored is not None and _owned(stored, tenant):
        return "api_key"
    return "none"


def _owned(stored: StoredKey, tenant: Tenant) -> bool:
    return tenant.owns(contract.installation_of(stored.api_key))


def _from_environment(settings: Settings, tenant: Tenant) -> bool:
    """Whether the tenant's key is the environment's, which only the default one's can be."""
    return bool(settings.updraft_api_key) and tenant.is_default


def _view(settings: Settings, stored: StoredKey | None, tenant: Tenant) -> dict[str, Any]:
    return {
        "url": settings.updraft_url,
        "auth": _auth(settings, stored, tenant),
        "api_key": {
            "configured": stored is not None,
            # A stored value that cannot be a key is never sent, and no part of it is shown.
            "valid": stored.valid if stored else None,
            "prefix": contract.key_prefix(stored.api_key) if stored else None,
            "set_at": stored.set_at if stored else None,
            "source": stored.source if stored else None,
        },
        # Only a key kept in the stack's secret can be set here; one from the environment
        # is changed where it is set.
        "can_set_key": key_store(settings, tenant.id) is not None
        and not _from_environment(settings, tenant),
        "scopes": sorted(set(contract.SCOPES.values())),
    }


@router.get("/settings/updraft")
def get_updraft_settings(
    settings: Settings = Depends(get_settings), tenant: Tenant = Depends(get_tenant)
) -> dict[str, Any]:
    """The Updraft connection: URL, how it authenticates, and the key's prefix and age."""
    return _view(settings, current_key(settings, tenant.id), tenant)


@router.put("/settings/updraft/api-key")
def set_updraft_key(
    spec: dict[str, Any] = Body(...),
    settings: Settings = Depends(get_settings),
    tenant: Tenant = Depends(get_tenant),
) -> dict[str, Any]:
    """Set or rotate the installation's Updraft API key. Write-only: the answer shows its
    prefix and when it was set, never the key."""
    if _from_environment(settings, tenant):
        raise ConflictError(
            "This server's Updraft API key is set by NIMBUS_UPDRAFT_API_KEY; change it there",
            detail={"source": "environment"},
        )
    store = key_store(settings, tenant.id)
    if store is None:
        raise KeyStoreUnavailableError(
            "This server has no secret to keep an Updraft API key in: deploy the stack, or "
            "set NIMBUS_UPDRAFT_API_KEY on a local server"
        )
    key = spec.get("api_key")
    if isinstance(key, str):
        key = key.strip()
    if not contract.key_ok(key):
        raise BadRequestError(
            f"api_key must be one Updraft API key: {contract.MIN_KEY_LENGTH}-"
            f"{contract.MAX_KEY_LENGTH} letters, digits or _.~+/=-",
            detail={"field": "api_key"},
        )

    def verify() -> None:
        if not settings.updraft_url:
            raise ConflictError("This server has no Updraft URL to check that key with")
        UpdraftClient(settings.updraft_url, api_key=key).catalog()

    claim(settings, tenant, key, verify)
    stored = store.put(key)
    if not tenant.is_default:
        tenant = tenant_of(settings, tenant.id)
    return _view(settings, stored, tenant)
