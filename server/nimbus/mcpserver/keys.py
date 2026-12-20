"""Personal keys for the Nimbus MCP server (#130): minted, verified, listed, revoked.

A key is ``nimbusmcp_<id>.<secret>``: 8 random bytes of id in hex (safe to type, never
starts with ``-``) and 32 random bytes of secret in base64url. It is shown once, when it
is minted, and stored nowhere: its row (:class:`~nimbus.mcpserver.key_store.KeyRecord`)
keeps the secret's SHA-256, a label saying who holds it, its scopes, the Cognito user it
acts as, and when it was made, expires and was last used.

A key acts **as a person**. Whatever a tool does with it is done as that user, exactly
as if they had pressed the button in the app, and the endpoint asks the user pool on
every request whether that user may still use this stack
(:class:`~nimbus.mcpserver.directory.CognitoUserDirectory`): taking someone out of the
access group switches off every key they hold, the moment it locks them out of the app.

Keys are minted only with AWS credentials (``nimbus keys create``). No MCP tool can mint,
list or revoke one, so a leaked key cannot make another.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from nimbus.config import Settings
from nimbus.errors import BadRequestError, NotFoundError
from nimbus.evals.ddb_reader import build_table
from nimbus.mcpserver.grant import SCOPES, Grant, KeyUser, KeyVerifier, expand_scopes
from nimbus.mcpserver.key_store import (
    MAX_LIVE_KEYS_PER_USER,
    DynamoKeyStore,
    KeyLimitError,
    KeyRecord,
    KeyStore,
    MemoryKeyStore,
    now_utc,
)

__all__ = [
    "DEFAULT_KEY_DAYS",
    "KEY_PREFIX",
    "MAX_KEY_DAYS",
    "MAX_LIVE_KEYS_PER_USER",
    "DynamoKeyStore",
    "KeyInputError",
    "KeyLimitError",
    "KeyRecord",
    "KeyStore",
    "MemoryKeyStore",
    "MintedKey",
    "StoreKeyVerifier",
    "key_verifier",
    "list_keys",
    "mint_key",
    "revoke_key",
    "verify_key",
]

logger = logging.getLogger(__name__)

KEY_PREFIX = "nimbusmcp_"
_KEY_SHAPE = re.compile(r"nimbusmcp_([0-9a-f]{16})\.([A-Za-z0-9_-]{43})")
_ID_SHAPE = re.compile(r"[0-9a-f]{16}")

DEFAULT_KEY_DAYS = 90
MAX_KEY_DAYS = 366
LABEL_MAX = 60
_LABEL_SHAPE = re.compile(r"[A-Za-z0-9 ._:/-]+")
_UUID_SHAPE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


class KeyInputError(BadRequestError):
    """What was asked for is not a key that can be minted (label, scopes, user, days)."""

    code = "invalid_key_request"


@dataclass(frozen=True)
class MintedKey:
    """A new key and its row. ``key`` is the only copy that will ever exist.

    Kept out of ``repr`` so that logging a :class:`MintedKey` -- or an exception
    traceback that shows one -- never prints it.
    """

    key: str = field(repr=False)
    record: KeyRecord


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _label(value: str) -> str:
    label = value.strip()
    if not label or len(label) > LABEL_MAX:
        raise KeyInputError(f"A label of 1 to {LABEL_MAX} characters says who holds the key.")
    if not _LABEL_SHAPE.fullmatch(label):
        raise KeyInputError("A label is plain words: letters, digits, spaces and . _ : / -")
    return label


def _scopes(values: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    scopes = expand_scopes(list(values))
    named = f"{', '.join(SCOPES)}, all:read, all:write"
    if not scopes:
        raise KeyInputError(f"Name at least one scope: {named}.")
    unknown = sorted({scope for scope in scopes if scope not in SCOPES})
    if unknown:
        raise KeyInputError(f"Unknown scope {', '.join(unknown)}. Scopes: {named}.")
    return tuple(sorted(set(scopes)))


def _user(user: KeyUser) -> KeyUser:
    if not _UUID_SHAPE.fullmatch(user.sub or ""):
        raise KeyInputError("A key acts as a Cognito user: its sub must be a UUID.")
    if not user.username:
        raise KeyInputError("A key acts as a Cognito user: it needs the username.")
    return KeyUser(sub=user.sub.lower(), username=user.username, email=user.email or None)


def _days(days: int) -> int:
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_KEY_DAYS:
        raise KeyInputError(f"A key lives 1 to {MAX_KEY_DAYS} days.")
    return days


def mint_key(
    store: KeyStore,
    *,
    label: str,
    scopes: list[str] | tuple[str, ...],
    user: KeyUser,
    days: int = DEFAULT_KEY_DAYS,
    now: datetime | None = None,
) -> MintedKey:
    """Make a key acting as ``user``, within the per-user limit.

    Whether ``user`` may use the stack is the caller's to check first (the CLI asks the
    user pool); this only makes sure the key is well formed and the limit holds.
    """
    now = (now or now_utc()).replace(microsecond=0)
    secret = secrets.token_urlsafe(32)
    record = KeyRecord(
        id=secrets.token_hex(8),
        label=_label(label),
        scopes=_scopes(scopes),
        user=_user(user),
        secret_hash=_hash(secret),
        created_at=now.isoformat(),
        expires_at=(now + timedelta(days=_days(days))).isoformat(),
    )
    store.create_within_limit(record, limit=MAX_LIVE_KEYS_PER_USER, now=now)
    return MintedKey(key=f"{KEY_PREFIX}{record.id}.{secret}", record=record)


def verify_key(store: KeyStore, presented: object, now: datetime | None = None) -> Grant | None:
    """The grant of a live key; ``None`` for anything else, all alike.

    Malformed, unknown, revoked, expired and wrong-secret keys are indistinguishable to
    the caller, and the hashes are compared in constant time, so probing learns nothing.
    A store that cannot be read raises: the endpoint then refuses rather than guesses.
    Recording the use is best effort and never fails the call.
    """
    match = _KEY_SHAPE.fullmatch(presented) if isinstance(presented, str) else None
    if match is None:
        return None
    key_id, secret = match.groups()
    record = store.get(key_id)
    if record is None or not hmac.compare_digest(record.secret_hash, _hash(secret)):
        return None
    now = now or now_utc()
    if record.expired(now):
        return None
    try:
        store.touch(key_id, now.isoformat())
    except Exception:  # a missed "last used" must never refuse a good key
        logger.warning("Could not record the use of MCP key %s", key_id, exc_info=True)
    return Grant(
        key_id=record.id,
        label=record.label,
        scopes=tuple(scope for scope in record.scopes if scope in SCOPES),
        user=record.user,
        expires_at=record.expires_at,
    )


def list_keys(store: KeyStore) -> list[KeyRecord]:
    """Every key, oldest first. Show them with :meth:`KeyRecord.public`, never whole."""
    return sorted(store.list(), key=lambda record: (record.created_at, record.id))


def revoke_key(store: KeyStore, key_id: str) -> None:
    """Delete the key; its next request is refused."""
    if not (_ID_SHAPE.fullmatch(key_id) and store.delete(key_id)):
        raise NotFoundError(f"No MCP key {key_id}", detail={"id": key_id})


class StoreKeyVerifier:
    """:class:`~nimbus.mcpserver.grant.KeyVerifier` over a :class:`KeyStore`."""

    def __init__(self, store: KeyStore) -> None:
        self.store = store

    def verify(self, presented: str) -> Grant | None:
        return verify_key(self.store, presented)


def key_verifier(settings: Settings) -> KeyVerifier | None:
    """The deployed stack's verifier: keys in its table, for its user pool.

    ``None`` without both (``make dev``, ``nimbus serve``): there are no keys to check
    there, and the endpoint serves the local grant instead.
    """
    if not settings.eval_table or not settings.auth_user_pool_id:
        return None
    return StoreKeyVerifier(DynamoKeyStore(build_table(settings.eval_table, settings.aws_region)))
