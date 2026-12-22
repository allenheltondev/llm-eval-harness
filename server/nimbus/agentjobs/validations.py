"""Validations: the evidence ``validate_bench`` produced, recorded on the stack.

A validation is keyed by its **validation identity** (:func:`nimbus.agentjobs.fixtures.key_of`):
the repository, stored fixture, hidden tests (command, report, count), base and image it covered
(of a fixture that was in a git repository, its remote, refs and commits). Any bench or suite
task whose fixture has that identity is validated by it; change one field and it is another
identity, unvalidated::

    pk  VALIDATION#{key}   sk  CURRENT          the record that decides (not an ``error``)
    pk  VALIDATION#{key}   sk  REC#{digest}     every distinct record, ``error`` ones included

The same evidence is the same record (its ``digest``), so recording it again changes
nothing. A later record of the same identity supersedes the current one (a validation that
went ``flaky`` unvalidates the task); an ``error`` says nothing of the tests and is kept in
the history only, so the last result stands. A
record older than the current one is kept in the history and supersedes nothing.

Nothing here runs a validation: :mod:`nimbus.agentjobs.validation_runs` starts the machine
that does. Recording is a store write of evidence already checked for consistency
(:func:`nimbus.agentjobs.fixtures.validation_problems`).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from nimbus.agentjobs.fixtures import ValidationEvidence, evidence_digest
from nimbus.errors import ConflictError
from nimbus.store import ddb_items
from nimbus.tenants import DEFAULT_TENANT, scoped

PARTITION = "VALIDATION"
CURRENT_SK = "CURRENT"
RECORD_PREFIX = "REC#"
#: How often a record that lost a race for CURRENT is tried again.
ATTEMPTS = 4


def validation_pk(key: str, tenant: str = DEFAULT_TENANT) -> str:
    return scoped(PARTITION, tenant, key)


def parse_time(value: Any) -> datetime | None:
    """An ISO 8601 timestamp, timezone-aware; ``None`` when it is not one."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def is_ok(record: Mapping[str, Any] | None) -> bool:
    return isinstance(record, Mapping) and record.get("status") == "ok" and bool(record.get("ok"))


class ValidationStore:
    """One tenant's validation records on the shared table. The same fixture in two tenants is
    validated in each: neither is told of the other's evidence."""

    def __init__(self, table: Any, *, tenant: str = DEFAULT_TENANT) -> None:
        self._table = table
        self.tenant = tenant

    def current(self, key: str) -> dict[str, Any] | None:
        item = self._table.get_item(
            Key={"pk": validation_pk(key, self.tenant), "sk": CURRENT_SK}, ConsistentRead=True
        ).get("Item")
        return ddb_items.parse_json(item.get("record"), default=None) if item else None

    def current_many(self, keys: Iterable[str]) -> dict[str, dict[str, Any] | None]:
        """Each key's current record (``None`` with none)."""
        return {key: self.current(key) for key in dict.fromkeys(keys)}

    def history(self, key: str) -> list[dict[str, Any]]:
        """Every distinct record of the identity, oldest first."""
        found: list[dict[str, Any]] = []
        start: dict[str, Any] | None = None
        while True:
            query: dict[str, Any] = {
                "KeyConditionExpression": Key("pk").eq(validation_pk(key, self.tenant))
                & Key("sk").begins_with(RECORD_PREFIX)
            }
            if start is not None:
                query["ExclusiveStartKey"] = start
            response = self._table.query(**query)
            for item in response.get("Items") or []:
                record = ddb_items.parse_json(item.get("record"), default=None)
                if isinstance(record, dict):
                    found.append(record)
            start = response.get("LastEvaluatedKey")
            if not start:
                break
        return sorted(found, key=lambda r: (str(r.get("validated_at")), str(r.get("digest"))))

    def _record(self, key: str, digest: str) -> dict[str, Any] | None:
        item = self._table.get_item(
            Key={"pk": validation_pk(key, self.tenant), "sk": RECORD_PREFIX + digest},
            ConsistentRead=True,
        ).get("Item")
        return ddb_items.parse_json(item.get("record"), default=None) if item else None

    def record(
        self,
        evidence: ValidationEvidence,
        *,
        recorded_by: str,
        recorded_for: Mapping[str, Any],
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Store one validation's evidence (already checked). Returns ``{outcome, record,
        current}``: ``outcome`` is ``unchanged`` (this evidence is on record already),
        ``recorded`` (the identity's current validation now, including when an earlier
        call stored this evidence but never finished making it current), ``attempt`` (an
        ``error``, kept in the history only) or ``historical`` (older than the current
        one)."""
        key = evidence.key
        digest = evidence_digest(evidence)
        existing = self._record(key, digest)
        if existing is None:
            record = {
                **evidence.model_dump(exclude_none=True),
                "digest": digest,
                "recorded_at": (now or datetime.now(UTC)).isoformat(),
                "recorded_by": recorded_by,
                "recorded_for": dict(recorded_for),
            }
            try:
                self._table.put_item(
                    Item={
                        "pk": validation_pk(key, self.tenant),
                        "sk": RECORD_PREFIX + digest,
                        "record": ddb_items.dump_json(record),
                    },
                    ConditionExpression=Attr("pk").not_exists(),
                )
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
                # The same evidence, recorded at the same moment by another call.
                existing = self._record(key, digest) or record
        if evidence.status == "error":
            outcome = "unchanged" if existing is not None else "attempt"
            return {"outcome": outcome, "record": existing or record, "current": self.current(key)}
        # The history item and CURRENT are two writes. A call that wrote the first and not
        # the second (it failed, or lost every race) left CURRENT behind: the same evidence
        # again finishes the job instead of answering unchanged forever. Promotion keeps
        # the newest record current, so a retry never brings back an older one.
        promoted = self._promote(key, digest, existing or record)
        if existing is not None and promoted["outcome"] != "recorded":
            return {**promoted, "outcome": "unchanged", "record": existing}
        return promoted

    def _promote(self, key: str, digest: str, record: Mapping[str, Any]) -> dict[str, Any]:
        """Make ``record`` the identity's CURRENT unless it already is or a newer record
        is. ``outcome``: ``recorded`` (now current), ``current`` (it already was) or
        ``historical`` (older than the current one)."""
        for _ in range(ATTEMPTS):
            item = self._table.get_item(
                Key={"pk": validation_pk(key, self.tenant), "sk": CURRENT_SK}, ConsistentRead=True
            ).get("Item")
            current = ddb_items.parse_json(item.get("record"), default=None) if item else None
            if item is not None and item.get("digest") == digest:
                return {"outcome": "current", "record": current, "current": current}
            if current is not None and _order(record) < _order(current):
                return {"outcome": "historical", "record": dict(record), "current": current}
            superseding = {**record, "supersedes": (current or {}).get("digest")}
            condition = Attr("digest").eq(item["digest"]) if item else Attr("pk").not_exists()
            try:
                self._table.put_item(
                    Item={
                        "pk": validation_pk(key, self.tenant),
                        "sk": CURRENT_SK,
                        "digest": digest,
                        "record": ddb_items.dump_json(superseding),
                    },
                    ConditionExpression=condition,
                )
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
                continue
            return {"outcome": "recorded", "record": superseding, "current": superseding}
        raise ConflictError(
            "Other validations of this fixture kept being recorded at the same time; try again",
            detail={"key": key},
        )


def _order(record: Mapping[str, Any]) -> tuple[datetime, str]:
    """Which of two records of one identity is the newer: the later ``validated_at``, and
    of two at the same instant the greater ``digest`` -- a stable tie, so replaying either
    record never flips CURRENT. One with no readable time sorts first."""
    at = parse_time(record.get("validated_at")) or datetime.min.replace(tzinfo=UTC)
    return at, str(record.get("digest") or "")


def status_of(record: Mapping[str, Any] | None, key: str | None) -> dict[str, Any]:
    """A task's validation status for ``get_bench``: ``validated`` only when the current
    record of exactly its identity is ``ok``."""
    if key is None:
        return {"graded": False}
    if record is None:
        return {"graded": True, "key": key, "validated": False, "status": None}
    return {
        "graded": True,
        "key": key,
        "validated": is_ok(record),
        "status": record.get("status"),
        "validated_at": record.get("validated_at"),
        "validated_by": record.get("validated_by"),
        "digest": record.get("digest"),
    }
