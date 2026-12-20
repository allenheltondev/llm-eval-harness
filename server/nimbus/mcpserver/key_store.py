"""Where MCP keys are kept: a row per key, and a slot per live key a user holds.

A row is a :class:`KeyRecord` -- the SHA-256 of the key's secret, never the key. The
per-user limit (:data:`MAX_LIVE_KEYS_PER_USER`) is not a count taken before writing,
which two concurrent mints would both pass: each user has that many *slots*, and a key
is written in the same transaction that takes a slot that is free or held by an expired
key. So the limit holds however many mints race, an expired key's slot is reused
without anyone cleaning up, and revoking a key frees its slot in the same transaction
that deletes it.

Two stores speak this: :class:`MemoryKeyStore` for tests, and :class:`DynamoKeyStore`
on the stack's one table (``NIMBUS_EVAL_TABLE``), alongside the runs, evaluations and
benches the server already keeps there::

    pk  MCPKEY#{id}          sk  META      the key (GSI1 MCPKEY, by created_at)
    pk  MCPKEYSLOT#{sub}     sk  SLOT#{n}  a slot the user's key {key_id} holds

``MCPKEY`` is a prefix no other item uses (saved MCP servers, which a *run* connects
to, are ``MCP#``), so a key is never read back as anything else, nor anything else as
a key. Both items carry ``expiresAt`` in epoch seconds -- the attribute the table's TTL
is set to, so DynamoDB sweeps expired keys away on its own -- and the slot's is what
the take-a-slot condition compares, so the two can never disagree about when a slot
frees up.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Protocol

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from nimbus.errors import ConflictError
from nimbus.mcpserver.grant import KeyUser
from nimbus.store.ddb_items import GSI1_INDEX_NAME, GSI1_PK, GSI1_SK, META_SK

#: Live keys one user may hold at once.
MAX_LIVE_KEYS_PER_USER = 5

KEY_PARTITION = "MCPKEY"
SLOT_PARTITION = "MCPKEYSLOT"
SLOT_SK_PREFIX = "SLOT#"
#: The table's TTL attribute (:data:`nimbus.store.ddb_items.TTL_ATTRIBUTE`).
TTL_ATTRIBUTE = "expiresAt"

# How many times one slot is tried again when DynamoDB cancels the transaction because
# another one touched the same item at that moment (``TransactionConflict``).
_CONFLICT_RETRIES = 3


class KeyLimitError(ConflictError):
    """Minting would give a user more live keys than :data:`MAX_LIVE_KEYS_PER_USER`."""

    code = "key_limit_reached"


@dataclass(frozen=True)
class KeyRecord:
    """One key as stored: everything about it except the key itself."""

    id: str
    label: str
    scopes: tuple[str, ...]
    user: KeyUser
    #: Hex SHA-256 of the secret half. The secret is 32 random bytes, so a plain hash
    #: (no salt, no stretching) is the right tool: there is nothing to guess.
    secret_hash: str
    created_at: str
    expires_at: str
    last_used_at: str | None = None

    def expired(self, now: datetime) -> bool:
        return datetime.fromisoformat(self.expires_at) <= now

    def public(self) -> dict[str, Any]:
        """What ``list`` and ``create`` show: never the hash."""
        return {
            "id": self.id,
            "label": self.label,
            "scopes": list(self.scopes),
            "user": {
                "sub": self.user.sub,
                "username": self.user.username,
                "email": self.user.email,
            },
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "last_used_at": self.last_used_at,
        }


class KeyStore(Protocol):
    def create_within_limit(self, record: KeyRecord, *, limit: int, now: datetime) -> None:
        """Write the key in one of its user's ``limit`` slots, or raise :class:`KeyLimitError`."""
        ...

    def get(self, key_id: str) -> KeyRecord | None: ...

    def list(self) -> list[KeyRecord]: ...

    def delete(self, key_id: str) -> bool:
        """Delete the key and free its slot. ``False`` when there was no such key."""
        ...

    def touch(self, key_id: str, at: str) -> None:
        """Record a use. A key revoked meanwhile is left gone, not recreated."""
        ...


def _epoch(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp())


def _limit_error(limit: int) -> KeyLimitError:
    return KeyLimitError(
        f"This user already holds {limit} live MCP keys, the most one user may hold. "
        "Revoke one (`nimbus keys list`, `nimbus keys revoke ID`) first."
    )


# --------------------------------------------------------------------------- #
# In memory
# --------------------------------------------------------------------------- #


class MemoryKeyStore:
    """The same rules as :class:`DynamoKeyStore`, in a dict, under a lock."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rows: dict[str, KeyRecord] = {}
        #: ``(sub, n) -> (key_id, expires_at)``, as the ``SLOT#`` items.
        self._slots: dict[tuple[str, int], tuple[str, datetime]] = {}
        self._slot_of: dict[str, int] = {}

    def create_within_limit(self, record: KeyRecord, *, limit: int, now: datetime) -> None:
        with self._lock:
            for n in range(limit):
                held = self._slots.get((record.user.sub, n))
                if held is None or held[1] <= now:
                    expires = datetime.fromisoformat(record.expires_at)
                    self._slots[(record.user.sub, n)] = (record.id, expires)
                    self._slot_of[record.id] = n
                    self._rows[record.id] = record
                    return
        raise _limit_error(limit)

    def get(self, key_id: str) -> KeyRecord | None:
        return self._rows.get(key_id)

    def list(self) -> list[KeyRecord]:
        return list(self._rows.values())

    def delete(self, key_id: str) -> bool:
        with self._lock:
            record = self._rows.pop(key_id, None)
            if record is None:
                return False
            slot = (record.user.sub, self._slot_of.pop(key_id))
            # An expired key's slot may since have been taken by a new key.
            if self._slots.get(slot, ("",))[0] == key_id:
                del self._slots[slot]
            return True

    def touch(self, key_id: str, at: str) -> None:
        with self._lock:
            if key_id in self._rows:
                self._rows[key_id] = replace(self._rows[key_id], last_used_at=at)


# --------------------------------------------------------------------------- #
# DynamoDB
# --------------------------------------------------------------------------- #


def key_pk(key_id: str) -> str:
    return f"{KEY_PARTITION}#{key_id}"


def slot_pk(sub: str) -> str:
    return f"{SLOT_PARTITION}#{sub}"


def slot_sk(n: int) -> str:
    return f"{SLOT_SK_PREFIX}{n}"


def _cancellation_code(error: ClientError, index: int) -> str | None:
    """Why item ``index`` of a cancelled transaction failed, or ``None``."""
    if error.response.get("Error", {}).get("Code") != "TransactionCanceledException":
        return None
    reasons = error.response.get("CancellationReasons") or []
    return reasons[index].get("Code") if index < len(reasons) else None


def _record(item: dict[str, Any]) -> KeyRecord:
    return KeyRecord(
        id=str(item["id"]),
        label=str(item["label"]),
        scopes=tuple(str(scope) for scope in item.get("scopes") or []),
        user=KeyUser(
            sub=str(item["user_sub"]),
            username=str(item["user_username"]),
            email=item.get("user_email"),
        ),
        secret_hash=str(item["secret_hash"]),
        created_at=str(item["created_at"]),
        expires_at=str(item["expires_at"]),
        last_used_at=item.get("last_used_at"),
    )


class DynamoKeyStore:
    """Keys and slots on the shared table (a ``boto3`` resource ``Table``).

    Transactions go through ``table.meta.client``: a resource's client still takes
    plain Python values, but its condition helpers place placeholders at the top of
    the request, where ``TransactWriteItems`` has none, so every expression here is a
    string with its own names and values.
    """

    def __init__(self, table: Any) -> None:
        self._table = table

    def _transact(self, *items: dict[str, Any]) -> None:
        named = [
            {operation: {**body, "TableName": self._table.name}}
            for item in items
            for operation, body in item.items()
        ]
        self._table.meta.client.transact_write_items(TransactItems=named)

    def _item(self, record: KeyRecord, slot: int) -> dict[str, Any]:
        return {
            "pk": key_pk(record.id),
            "sk": META_SK,
            GSI1_PK: KEY_PARTITION,
            GSI1_SK: record.created_at,
            "id": record.id,
            "label": record.label,
            "scopes": list(record.scopes),
            "user_sub": record.user.sub,
            "user_username": record.user.username,
            "user_email": record.user.email,
            "secret_hash": record.secret_hash,
            "created_at": record.created_at,
            "expires_at": record.expires_at,
            "last_used_at": record.last_used_at,
            "slot": slot,
            TTL_ATTRIBUTE: _epoch(record.expires_at),
        }

    def _claim(self, record: KeyRecord, n: int, now: datetime) -> bool:
        """Take slot ``n`` and write the key, in one transaction. ``False``: slot held."""
        take_slot = {
            "Put": {
                "Item": {
                    "pk": slot_pk(record.user.sub),
                    "sk": slot_sk(n),
                    "key_id": record.id,
                    TTL_ATTRIBUTE: _epoch(record.expires_at),
                },
                "ConditionExpression": "attribute_not_exists(#pk) OR #exp <= :now",
                "ExpressionAttributeNames": {"#pk": "pk", "#exp": TTL_ATTRIBUTE},
                "ExpressionAttributeValues": {":now": int(now.timestamp())},
            }
        }
        put_key = {
            "Put": {
                "Item": self._item(record, n),
                "ConditionExpression": "attribute_not_exists(#pk)",
                "ExpressionAttributeNames": {"#pk": "pk"},
            }
        }
        attempts = 0
        while True:
            try:
                self._transact(take_slot, put_key)
                return True
            except ClientError as error:
                code = _cancellation_code(error, 0)
                if code == "ConditionalCheckFailed":
                    return False
                attempts += 1
                if code != "TransactionConflict" or attempts >= _CONFLICT_RETRIES:
                    raise

    def create_within_limit(self, record: KeyRecord, *, limit: int, now: datetime) -> None:
        for n in range(limit):
            if self._claim(record, n, now):
                return
        raise _limit_error(limit)

    def _raw(self, key_id: str) -> dict[str, Any] | None:
        return self._table.get_item(
            Key={"pk": key_pk(key_id), "sk": META_SK}, ConsistentRead=True
        ).get("Item")

    def get(self, key_id: str) -> KeyRecord | None:
        item = self._raw(key_id)
        return _record(item) if item else None

    def list(self) -> list[KeyRecord]:
        records: list[KeyRecord] = []
        start: dict[str, Any] | None = None
        while True:
            kwargs: dict[str, Any] = {
                "IndexName": GSI1_INDEX_NAME,
                "KeyConditionExpression": Key(GSI1_PK).eq(KEY_PARTITION),
            }
            if start is not None:
                kwargs["ExclusiveStartKey"] = start
            response = self._table.query(**kwargs)
            records.extend(_record(item) for item in response.get("Items") or [])
            start = response.get("LastEvaluatedKey")
            if not start:
                return records

    def delete(self, key_id: str) -> bool:
        item = self._raw(key_id)
        if item is None:
            return False
        delete_key: dict[str, Any] = {
            "Delete": {
                "Key": {"pk": key_pk(key_id), "sk": META_SK},
                "ConditionExpression": "attribute_exists(#pk)",
                "ExpressionAttributeNames": {"#pk": "pk"},
            }
        }
        free_slot = {
            "Delete": {
                "Key": {"pk": slot_pk(str(item["user_sub"])), "sk": slot_sk(int(item["slot"]))},
                "ConditionExpression": "#key = :id",
                "ExpressionAttributeNames": {"#key": "key_id"},
                "ExpressionAttributeValues": {":id": key_id},
            }
        }
        try:
            self._transact(delete_key, free_slot)
            return True
        except ClientError as error:
            if _cancellation_code(error, 0) == "ConditionalCheckFailed":
                return False  # revoked by someone else since the read
            if _cancellation_code(error, 1) != "ConditionalCheckFailed":
                raise
        # The slot was taken by a new key after this one expired (or swept away by
        # TTL): it holds nothing of ours, so delete the key alone.
        try:
            self._transact(delete_key)
            return True
        except ClientError as error:
            if _cancellation_code(error, 0) == "ConditionalCheckFailed":
                return False
            raise

    def touch(self, key_id: str, at: str) -> None:
        try:
            self._table.update_item(
                Key={"pk": key_pk(key_id), "sk": META_SK},
                UpdateExpression="SET #used = :at",
                ConditionExpression="attribute_exists(#pk)",
                ExpressionAttributeNames={"#used": "last_used_at", "#pk": "pk"},
                ExpressionAttributeValues={":at": at},
            )
        except ClientError as error:
            # Revoked between the read and this write: nothing to record.
            if error.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise


def now_utc() -> datetime:
    """Now, to the second: keys are minted on whole seconds so ``expiresAt`` is exact."""
    return datetime.now(UTC).replace(microsecond=0)
