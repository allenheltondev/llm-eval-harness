"""MCP keys (#130): minted once, verified on every request, limited per user, revoked.

Every behavior runs against both stores -- :class:`MemoryKeyStore` and
:class:`DynamoKeyStore` on :class:`tests.fake_table.FakeTable`, whose transactions
really check their conditions -- because the per-user limit is a property of the
store, and the two must agree on it.
"""

from __future__ import annotations

import dataclasses
import hashlib
import logging
import re
import threading
from datetime import UTC, datetime, timedelta

import pytest
from botocore.exceptions import ClientError

from nimbus.config import Settings
from nimbus.errors import NotFoundError
from nimbus.mcpserver import key_store, keys
from nimbus.mcpserver.grant import SCOPES, Grant, KeyUser
from nimbus.mcpserver.key_store import DynamoKeyStore, KeyLimitError, MemoryKeyStore
from nimbus.mcpserver.keys import (
    KeyInputError,
    MintedKey,
    StoreKeyVerifier,
    key_verifier,
    list_keys,
    mint_key,
    revoke_key,
    verify_key,
)
from tests.fake_table import FakeTable

SUB = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
USER = KeyUser(sub=SUB, username="u-0f1e", email="ada@example.com")
OTHER = KeyUser(sub="11111111-2222-3333-4444-555555555555", username="u-1111")
NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(params=["memory", "dynamodb"])
def store(request):
    if request.param == "memory":
        return MemoryKeyStore()
    return DynamoKeyStore(FakeTable())


def _mint(store, *, user=USER, scopes=("runs:read",), days=90, now=NOW, label="laptop claude"):
    return mint_key(store, label=label, scopes=list(scopes), user=user, days=days, now=now)


# --------------------------------------------------------------------------- #
# Mint and verify
# --------------------------------------------------------------------------- #


def test_a_key_has_the_documented_shape_and_only_its_hash_is_kept(store) -> None:
    minted = _mint(store)
    match = re.fullmatch(r"nimbusmcp_([0-9a-f]{16})\.([A-Za-z0-9_-]{43})", minted.key)
    assert match
    key_id, secret = match.groups()
    record = store.get(key_id)
    assert record.secret_hash == hashlib.sha256(secret.encode()).hexdigest()
    assert secret not in repr(record)
    assert record.created_at == NOW.isoformat()
    assert record.expires_at == (NOW + timedelta(days=90)).isoformat()
    assert record.last_used_at is None
    # Never printed by accident: not in the MintedKey's repr either.
    assert minted.key not in repr(minted)
    assert "secret_hash" not in minted.record.public()


def test_mint_then_verify_round_trips_to_a_grant_and_records_the_use(store) -> None:
    minted = _mint(store, scopes=["bench:write", "runs:read", "runs:read"])
    later = NOW + timedelta(days=1)
    grant = verify_key(store, minted.key, now=later)
    assert grant == Grant(
        key_id=minted.record.id,
        label="laptop claude",
        scopes=("bench:write", "runs:read"),
        user=USER,
        expires_at=minted.record.expires_at,
    )
    assert store.get(minted.record.id).last_used_at == later.isoformat()


def test_the_verifier_protocol_verifies_against_the_store(store) -> None:
    minted = mint_key(store, label="ci", scopes=["evals:read"], user=USER)
    assert StoreKeyVerifier(store).verify(minted.key).key_id == minted.record.id


def test_all_expands_to_every_area_at_that_level(store) -> None:
    record = _mint(store, scopes=["all:read", "bench:write"]).record
    assert record.scopes == tuple(
        sorted({s for s in SCOPES if s.endswith(":read")} | {"bench:write"})
    )


def test_every_kind_of_bad_key_is_refused_the_same_way(store) -> None:
    good = _mint(store).key
    key_id, secret = good.removeprefix("nimbusmcp_").split(".")
    flipped = secret[:-1] + ("A" if secret[-1] != "A" else "B")
    revoked = _mint(store, label="gone").key
    revoke_key(store, revoked.removeprefix("nimbusmcp_").split(".")[0])
    expired = _mint(store, label="old", days=1, now=NOW - timedelta(days=2)).key
    for bad in [
        None,
        42,
        "",
        "Bearer " + good,
        good + " ",
        good.upper(),
        good.replace("nimbusmcp_", "ogfmcp_"),
        f"nimbusmcp_{key_id}.{secret[:-1]}",
        f"nimbusmcp_{'0' * 16}.{secret}",  # unknown
        f"nimbusmcp_{key_id}.{flipped}",  # wrong secret
        revoked,
        expired,
    ]:
        assert verify_key(store, bad, now=NOW) is None, bad
    assert verify_key(store, good, now=NOW) is not None


def test_a_key_stops_working_the_moment_it_expires(store) -> None:
    minted = _mint(store, days=1)
    expiry = NOW + timedelta(days=1)
    assert verify_key(store, minted.key, now=expiry - timedelta(seconds=1)) is not None
    assert verify_key(store, minted.key, now=expiry) is None


def test_revoking_takes_effect_on_the_next_request(store) -> None:
    minted = _mint(store)
    assert verify_key(store, minted.key, now=NOW) is not None
    revoke_key(store, minted.record.id)
    assert verify_key(store, minted.key, now=NOW) is None
    assert store.get(minted.record.id) is None


def test_revoking_an_unknown_or_malformed_id_is_not_found(store) -> None:
    for key_id in ["0" * 16, "not-an-id", "--help"]:
        with pytest.raises(NotFoundError):
            revoke_key(store, key_id)


def test_scopes_the_endpoint_no_longer_knows_are_dropped_from_the_grant() -> None:
    store = MemoryKeyStore()
    minted = _mint(store, scopes=["runs:read"])
    record = store.get(minted.record.id)
    store._rows[record.id] = dataclasses.replace(record, scopes=("runs:read", "retired:write"))
    assert verify_key(store, minted.key, now=NOW).scopes == ("runs:read",)


def test_listing_shows_every_key_oldest_first_and_never_a_hash(store) -> None:
    second = _mint(store, label="second", now=NOW + timedelta(hours=1)).record
    first = _mint(store, label="first", user=OTHER).record
    listed = list_keys(store)
    assert [r.id for r in listed] == [first.id, second.id]
    public = listed[0].public()
    assert public == {
        "id": first.id,
        "label": "first",
        "scopes": ["runs:read"],
        "user": {"sub": OTHER.sub, "username": "u-1111", "email": None},
        "created_at": NOW.isoformat(),
        "expires_at": first.expires_at,
        "last_used_at": None,
    }


# --------------------------------------------------------------------------- #
# Input checks
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"label": "  "}, "label of 1 to 60"),
        ({"label": "x" * 61}, "label of 1 to 60"),
        ({"label": "rm -rf; $(whoami)"}, "plain words"),
        ({"scopes": []}, "at least one scope"),
        ({"scopes": ["runs:read", "admin:write", "all:delete"]}, "admin:write, all:delete"),
        ({"user": KeyUser(sub="not-a-uuid", username="u")}, "UUID"),
        ({"user": KeyUser(sub=SUB, username="")}, "username"),
        ({"days": 0}, "1 to 366"),
        ({"days": 367}, "1 to 366"),
        ({"days": True}, "1 to 366"),
        ({"days": 1.5}, "1 to 366"),
    ],
)
def test_a_key_that_cannot_be_minted_says_why_and_writes_nothing(change, message) -> None:
    store = MemoryKeyStore()
    with pytest.raises(KeyInputError, match=re.escape(message)):
        mint_key(store, **{"label": "ok", "scopes": ["runs:read"], "user": USER, **change})
    assert store.list() == []


def test_the_label_is_trimmed_and_the_sub_lowercased() -> None:
    upper = KeyUser(sub=SUB.upper(), username="u", email="")
    record = mint_key(MemoryKeyStore(), label="  my laptop ", scopes=["runs:read"], user=upper)
    assert record.record.label == "my laptop"
    assert record.record.user == KeyUser(sub=SUB, username="u", email=None)
    # Minted on a whole second, so the slot's epoch expiry is exact.
    assert datetime.fromisoformat(record.record.created_at).microsecond == 0


# --------------------------------------------------------------------------- #
# The per-user limit
# --------------------------------------------------------------------------- #


def test_a_user_may_hold_at_most_five_live_keys(store) -> None:
    for n in range(5):
        _mint(store, label=f"key {n}")
    with pytest.raises(KeyLimitError, match="5 live MCP keys"):
        _mint(store, label="one too many")
    assert len(store.list()) == 5
    # The limit is per user.
    _mint(store, user=OTHER)


def test_an_expired_keys_slot_is_reused(store) -> None:
    for n in range(4):
        _mint(store, label=f"key {n}")
    stale = _mint(store, label="short", days=1).record
    later = NOW + timedelta(days=1)
    fresh = _mint(store, label="fresh", now=later).record
    with pytest.raises(KeyLimitError):
        _mint(store, label="sixth", now=later)
    # Revoking the expired key leaves the slot its successor now holds alone.
    revoke_key(store, stale.id)
    with pytest.raises(KeyLimitError):
        _mint(store, label="still full", now=later)
    revoke_key(store, fresh.id)
    _mint(store, label="room again", now=later)


def test_revoking_frees_the_slot(store) -> None:
    minted = [_mint(store, label=f"key {n}").record for n in range(5)]
    revoke_key(store, minted[2].id)
    _mint(store, label="replacement")
    with pytest.raises(KeyLimitError):
        _mint(store, label="over")


def test_concurrent_mints_never_overshoot_the_limit(store) -> None:
    barrier = threading.Barrier(12)
    outcomes: list[str] = []

    def mint(n: int) -> None:
        barrier.wait()
        try:
            _mint(store, label=f"racer {n}")
            outcomes.append("minted")
        except KeyLimitError:
            outcomes.append("refused")

    threads = [threading.Thread(target=mint, args=(n,)) for n in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["minted"] * 5 + ["refused"] * 7
    assert len(store.list()) == 5


# --------------------------------------------------------------------------- #
# Recording use, and logs
# --------------------------------------------------------------------------- #


class _Untouchable(MemoryKeyStore):
    def touch(self, key_id: str, at: str) -> None:
        raise RuntimeError("throttled")


def test_failing_to_record_use_never_fails_the_call_or_logs_the_key(caplog) -> None:
    store = _Untouchable()
    minted = _mint(store)
    with caplog.at_level(logging.DEBUG):
        assert verify_key(store, minted.key, now=NOW) is not None
    assert "Could not record the use" in caplog.text
    secret = minted.key.split(".")[1]
    assert secret not in caplog.text and minted.key not in caplog.text


def test_no_key_reaches_the_logs_across_a_whole_lifecycle(caplog) -> None:
    store = DynamoKeyStore(FakeTable())
    with caplog.at_level(logging.DEBUG):
        minted = _mint(store)
        verify_key(store, minted.key, now=NOW)
        verify_key(store, minted.key + "x", now=NOW)
        list_keys(store)
        revoke_key(store, minted.record.id)
    assert minted.key.split(".")[1] not in caplog.text


def test_a_store_that_cannot_be_read_fails_closed() -> None:
    class Down(MemoryKeyStore):
        def get(self, key_id: str):
            raise ConnectionError("dynamodb unreachable")

    store = Down()
    minted = _mint(store)
    with pytest.raises(ConnectionError):
        verify_key(store, minted.key)


# --------------------------------------------------------------------------- #
# DynamoDB layout and races
# --------------------------------------------------------------------------- #


def test_the_dynamodb_items_are_a_key_and_a_slot_under_their_own_prefixes() -> None:
    table = FakeTable()
    record = _mint(DynamoKeyStore(table)).record
    expiry = int((NOW + timedelta(days=90)).timestamp())
    key_item = table.get_item(Key={"pk": f"MCPKEY#{record.id}", "sk": "META"})["Item"]
    assert key_item == {
        "pk": f"MCPKEY#{record.id}",
        "sk": "META",
        "GSI1PK": "MCPKEY",
        "GSI1SK": record.created_at,
        "id": record.id,
        "label": "laptop claude",
        "scopes": ["runs:read"],
        "user_sub": SUB,
        "user_username": "u-0f1e",
        "user_email": "ada@example.com",
        "secret_hash": record.secret_hash,
        "created_at": record.created_at,
        "expires_at": record.expires_at,
        "last_used_at": None,
        "slot": 0,
        "expiresAt": expiry,
    }
    slot = table.get_item(Key={"pk": f"MCPKEYSLOT#{SUB}", "sk": "SLOT#0"})["Item"]
    assert slot == {
        "pk": f"MCPKEYSLOT#{SUB}",
        "sk": "SLOT#0",
        "key_id": record.id,
        "expiresAt": expiry,
    }
    # Both written in one transaction.
    assert len(table.transactions) == 1 and len(table.transactions[0]) == 2


def test_listing_pages_through_the_index() -> None:
    table = FakeTable()
    store = DynamoKeyStore(table)
    users = [
        KeyUser(sub=f"{n:08d}-0000-0000-0000-000000000000", username=f"u{n}") for n in range(3)
    ]
    for n, user in enumerate(users):
        _mint(store, user=user, now=NOW + timedelta(minutes=n))
    original = table.query
    table.query = lambda **kwargs: original(**kwargs, Limit=1)
    assert [r.user.username for r in list_keys(store)] == ["u0", "u1", "u2"]


def test_a_transaction_conflict_is_retried_on_the_same_slot() -> None:
    table = FakeTable()
    store = DynamoKeyStore(table)
    table.cancel_next = [["TransactionConflict", "None"], ["TransactionConflict", "None"]]
    record = _mint(store).record
    assert store.get(record.id) is not None
    assert len(table.transactions) == 3


def test_a_conflict_that_persists_is_raised() -> None:
    table = FakeTable()
    table.cancel_next = [["TransactionConflict", "None"]] * 3
    with pytest.raises(ClientError):
        _mint(DynamoKeyStore(table))


def test_any_other_failure_while_minting_is_raised() -> None:
    table = FakeTable()
    table.cancel_next = [["None", "ConditionalCheckFailed"]]  # an id collision
    with pytest.raises(ClientError):
        _mint(DynamoKeyStore(table))


def test_a_revoke_racing_another_revoke_reports_the_key_gone() -> None:
    table = FakeTable()
    store = DynamoKeyStore(table)
    record = _mint(store).record
    table.cancel_next = [["ConditionalCheckFailed", "None"]]
    assert store.delete(record.id) is False


def test_a_revoke_whose_slot_was_swept_deletes_the_key_alone() -> None:
    table = FakeTable()
    store = DynamoKeyStore(table)
    record = _mint(store).record
    table.delete_item(Key={"pk": f"MCPKEYSLOT#{SUB}", "sk": "SLOT#0"})  # TTL took it
    assert store.delete(record.id) is True
    assert store.get(record.id) is None


def test_a_revoke_that_loses_the_key_after_the_slot_check_reports_it_gone() -> None:
    table = FakeTable()
    store = DynamoKeyStore(table)
    record = _mint(store).record
    table.cancel_next = [["None", "ConditionalCheckFailed"], ["ConditionalCheckFailed"]]
    assert store.delete(record.id) is False


@pytest.mark.parametrize(
    "reasons", [["TransactionConflict", "None"], ["None", "TransactionConflict"]]
)
def test_other_revoke_failures_are_raised(reasons) -> None:
    table = FakeTable()
    store = DynamoKeyStore(table)
    record = _mint(store).record
    table.cancel_next = [reasons]
    with pytest.raises(ClientError):
        store.delete(record.id)


def test_a_revoke_falling_back_to_the_key_alone_raises_other_failures() -> None:
    table = FakeTable()
    store = DynamoKeyStore(table)
    record = _mint(store).record
    table.cancel_next = [["None", "ConditionalCheckFailed"], ["TransactionConflict"]]
    with pytest.raises(ClientError):
        store.delete(record.id)


def test_touching_a_revoked_key_does_not_recreate_it() -> None:
    table = FakeTable()
    store = DynamoKeyStore(table)
    store.touch("0" * 16, NOW.isoformat())
    assert table.items == []
    MemoryKeyStore().touch("0" * 16, NOW.isoformat())


def test_touch_raises_what_is_not_a_missing_key() -> None:
    table = FakeTable()

    def throttled(**kwargs):
        raise ClientError(
            {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow"}},
            "UpdateItem",
        )

    table.update_item = throttled
    with pytest.raises(ClientError):
        DynamoKeyStore(table).touch("0" * 16, NOW.isoformat())


def test_a_cancellation_without_reasons_names_none() -> None:
    error = ClientError({"Error": {"Code": "TransactionCanceledException"}}, "TransactWriteItems")
    assert key_store._cancellation_code(error, 0) is None
    other = ClientError({"Error": {"Code": "ValidationException"}}, "TransactWriteItems")
    assert key_store._cancellation_code(other, 0) is None


# --------------------------------------------------------------------------- #
# The provider
# --------------------------------------------------------------------------- #


def test_the_provider_needs_a_table_and_a_pool(monkeypatch) -> None:
    for name in ("NIMBUS_EVAL_TABLE", "NIMBUS_AUTH_USER_POOL_ID", "NIMBUS_AUTH_REQUIRED_GROUP"):
        monkeypatch.delenv(name, raising=False)
    assert key_verifier(Settings()) is None
    assert key_verifier(Settings(eval_table="t")) is None
    assert key_verifier(Settings(auth_user_pool_id="us-east-1_abc")) is None
    built: list[tuple[str, str]] = []
    table = FakeTable()
    monkeypatch.setattr(
        keys, "build_table", lambda name, region: built.append((name, region)) or table
    )
    verifier = key_verifier(
        Settings(
            eval_table="nimbus-table", auth_user_pool_id="us-east-1_abc", aws_region="eu-west-1"
        )
    )
    assert isinstance(verifier, StoreKeyVerifier)
    assert built == [("nimbus-table", "eu-west-1")]
    minted = mint_key(verifier.store, label="x", scopes=["runs:read"], user=USER)
    assert verifier.verify(minted.key).user == USER
    assert isinstance(minted, MintedKey)


def test_a_keys_grant_reaches_what_its_scopes_say() -> None:
    store = MemoryKeyStore()
    grant = verify_key(store, _mint(store, scopes=["runs:read", "bench:write"]).key, now=NOW)
    assert grant.allows("runs", read_only=True)
    assert not grant.allows("runs", read_only=False)
    assert grant.allows("bench", read_only=False)
    assert not grant.allows("evals", read_only=True)
