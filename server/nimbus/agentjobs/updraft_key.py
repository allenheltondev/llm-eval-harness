"""This installation's Updraft API key: where it is kept, and which one is current.

A deployed stack keeps the key in one Secrets Manager secret (the template's
``UpdraftApiKeySecret``, named by ``NIMBUS_UPDRAFT_API_KEY_SECRET``), stored as
``{"apiKey": "..."}``. The deploy may seed it (the ``UpdraftApiKey`` parameter); the app's
Settings screen sets and rotates it (``PUT /settings/updraft/api-key``) as a new version of
the same secret. It is write-only: nothing reads it back but the client that sends it, and
the most of it ever shown is :func:`nimbus.agentjobs.updraft.key_prefix`.

``NIMBUS_UPDRAFT_API_KEY`` set on the server wins over the secret (a local server has no
secret); a key from the environment cannot be changed from the app.

The secret is read at most once per :data:`CACHE_SECONDS` per process: every benchmark
request needs it, and a rotation from another instance is seen within that time.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from nimbus.agentjobs import updraft as contract
from nimbus.config import Settings
from nimbus.errors import UpstreamError
from nimbus.tenants import DEFAULT_TENANT, Tenant, installation_claims, tenant_ok

logger = logging.getLogger(__name__)

#: How long a read of the secret is reused, in seconds.
CACHE_SECONDS = 60.0

KeySource = Literal["secret", "environment"]


@dataclass(frozen=True)
class StoredKey:
    """The current key, and when it was set. ``repr`` never shows the key."""

    api_key: str = field(repr=False)
    source: KeySource
    #: When this key was set (the secret version's creation), ``None`` from the environment.
    set_at: str | None = None

    @property
    def valid(self) -> bool:
        """Whether the value can be an Updraft API key: one that cannot is never sent."""
        return contract.key_ok(self.api_key)

    def checked(self) -> str:
        """The key, or :class:`nimbus.agentjobs.updraft.UpdraftKeyInvalidError` naming where
        it came from (never the value): every source is checked before it is used."""
        return contract.require_key(self.api_key, SOURCE_NAMES[self.source])


SOURCE_NAMES: dict[KeySource, str] = {
    "secret": "the stack's secret (set it again on the Settings screen)",
    "environment": "NIMBUS_UPDRAFT_API_KEY",
}


_cache: dict[str, tuple[float, StoredKey | None]] = {}
_lock = threading.Lock()


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def _parse(value: str | None) -> str | None:
    """The key in a secret's value: ``{"apiKey": ...}``, or (set by hand) the bare key."""
    if not value or not value.strip():
        return None
    try:
        parsed = json.loads(value)
    except ValueError:
        return value.strip()
    if isinstance(parsed, dict):
        key = parsed.get("apiKey")
        return key.strip() or None if isinstance(key, str) else None
    return None


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()
    return None


class SecretsManagerKeyStore:
    """The key in one Secrets Manager secret."""

    def __init__(
        self,
        secret_id: str,
        region: str,
        *,
        create: bool = False,
        client: Any | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.secret_id = secret_id
        self._region = region
        #: Whether a first key makes the secret: the stack's own is the template's.
        self._create = create
        self._client = client
        self._clock = clock

    def _sm(self) -> Any:
        if self._client is None:
            import boto3

            self._client = boto3.client("secretsmanager", region_name=self._region)
        return self._client

    def get(self) -> StoredKey | None:
        """The current key, or ``None`` when none has been set."""
        now = self._clock()
        with _lock:
            cached = _cache.get(self.secret_id)
        if cached is not None and cached[0] > now:
            return cached[1]
        from botocore.exceptions import ClientError

        try:
            response = self._sm().get_secret_value(SecretId=self.secret_id)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code != "ResourceNotFoundException":
                # The code only: the message names the secret, never its value, but keep
                # the log to what an operator needs.
                logger.warning("Reading the Updraft API key secret failed: %s", code)
                raise UpstreamError(
                    "Updraft's API key could not be read from Secrets Manager",
                    detail={"code": code},
                ) from None
            # A secret created empty (no key set yet) has no current version.
            stored = None
        else:
            key = _parse(response.get("SecretString"))
            stored = StoredKey(key, "secret", _iso(response.get("CreatedDate"))) if key else None
        with _lock:
            _cache[self.secret_id] = (now + CACHE_SECONDS, stored)
        return stored

    def put(self, api_key: str) -> StoredKey:
        """Make ``api_key`` the current key: a new version of the secret."""
        from botocore.exceptions import ClientError

        contract.require_key(api_key, "the request")

        value = json.dumps({"apiKey": api_key})
        try:
            try:
                self._sm().put_secret_value(SecretId=self.secret_id, SecretString=value)
            except ClientError as exc:
                missing = exc.response.get("Error", {}).get("Code") == "ResourceNotFoundException"
                if not (self._create and missing):
                    raise
                self._sm().create_secret(
                    Name=self.secret_id,
                    Description="Nimbus -- one user's Updraft API key (write-only from the app)",
                    SecretString=value,
                )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            logger.warning("Saving the Updraft API key secret failed: %s", code)
            raise UpstreamError(
                "Updraft's API key could not be saved to Secrets Manager",
                detail={"code": code},
            ) from None
        stored = StoredKey(api_key, "secret", datetime.now(UTC).isoformat())
        with _lock:
            _cache[self.secret_id] = (self._clock() + CACHE_SECONDS, stored)
        return stored


def key_store(settings: Settings, tenant: str = DEFAULT_TENANT) -> SecretsManagerKeyStore | None:
    """The secret this server keeps the tenant's key in, if it has one. A user's own is made
    when they first save a key."""
    if tenant != DEFAULT_TENANT:
        if not settings.tenant_secret_prefix:
            return None
        return SecretsManagerKeyStore(
            f"{settings.tenant_secret_prefix}/{tenant_ok(tenant)}/updraft-api-key",
            settings.aws_region,
            create=True,
        )
    if not settings.updraft_api_key_secret:
        return None
    return SecretsManagerKeyStore(settings.updraft_api_key_secret, settings.aws_region)


def require_owned(api_key: str, tenant: Tenant) -> str:
    """``api_key``, if the jobs it starts would be this tenant's to see. Asked of a key each
    time it is used, not only when it is set: who owns an installation can change."""
    installation = contract.installation_of(api_key)
    if tenant.owns(installation):
        return api_key
    raise contract.UpdraftInstallationError(
        "This Updraft API key's installation is not yours on this stack, so its jobs would be "
        "reported to someone else: set your own key under Settings",
        detail={"installation": installation},
    )


def claim(settings: Settings, tenant: Tenant, api_key: str, verify: Callable[[], Any]) -> None:
    """Make the installation of a key the tenant is saving theirs, so its jobs are.

    ``verify`` asks Updraft whether it accepts the key, and raises if not: the installation
    is only as good as the key naming it, and anyone can write a key. The default tenant
    claims none: it has those nobody else did, so its own installation is not to be claimed.
    """
    if tenant.is_default:
        require_owned(api_key, tenant)
        return
    installation = contract.installation_of(api_key)
    if installation in tenant.installations:
        return
    if installation is None:
        raise contract.UpdraftInstallationError(
            "This Updraft API key does not say which installation it is for: issue a new one",
            detail={"installation": None},
        )
    owners = current_key(settings)
    if owners and contract.installation_of(owners.api_key) in (installation, None):
        raise contract.UpdraftInstallationError(
            "This stack's owner already uses that Updraft installation",
            detail={"installation": installation},
        )
    verify()
    installation_claims(settings).claim(installation, tenant.id)


def current_key(settings: Settings, tenant: str = DEFAULT_TENANT) -> StoredKey | None:
    """The key this server sends for the tenant: the environment's, else the secret's, else
    none. The environment's and the stack's own secret are the default tenant's: another
    tenant with no key of its own has none, never that one."""
    if settings.updraft_api_key and tenant == DEFAULT_TENANT:
        return StoredKey(settings.updraft_api_key, "environment")
    store = key_store(settings, tenant)
    return store.get() if store is not None else None
