"""What benchmarks are grouped by, so that several can be read as one.

Editable groupings, one tenant's, beside its benches on the shared table::

    pk  BENCHGROUPS   sk  SET#{set_id}      a canonical set: which benchmarks count together
    pk  BENCHGROUPS   sk  ARMS              which teams are which arm, family and tier
    pk  BENCHGROUPS   sk  TASK#{task_id}    a task's repo, tier and issue type
    pk  BENCHGROUPS   sk  CELL#...          a cell's state as a person gave it (``attributions``)
    pk  BENCHGROUPS   sk  CHANGE#...#{n}    the nth change of that state, never rewritten

**A canonical set** names the benchmarks that are one result, those left out (a pilot) and
why, and which of them supersedes another for the tasks both ran. It is not a suite version
(:mod:`nimbus.agentjobs.suites`), which is one repository's tasks before they run: a set is
several finished benchmarks, of any repositories.

**An arm group** says that teams named differently from bench to bench are one arm, which
model family it belongs to and which difficulty tier it was paired in. A team nobody
mapped is told from its name (:func:`infer_arm`), and says so.

**A task's tags** are stored per field with where each came from. A ``manual`` value is a
person's correction: a later ``backfill`` never replaces it. A field nobody tagged is
inferred where the bench says it, or left untagged, never guessed from the issue's text.

Nothing here changes a bench, a job, a grade or a merge decision.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, Self

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError
from pydantic import BaseModel, ConfigDict, Field, model_validator

from nimbus.agentjobs import attributions
from nimbus.agentjobs.grades import TASK_ID
from nimbus.agentjobs.merges import BenchmarkId
from nimbus.errors import BadRequestError, ConflictError, NotFoundError
from nimbus.store import ddb_items
from nimbus.tenants import DEFAULT_TENANT, listing

PARTITION = "BENCHGROUPS"
SET_PREFIX = "SET#"
ARMS_SK = "ARMS"
TASK_PREFIX = "TASK#"
CELL_PREFIX = "CELL#"
CHANGE_PREFIX = "CHANGE#"

Tier = Literal["easy", "medium", "hard"]
IssueType = Literal["ui", "algorithm", "backend", "integration"]
TagSource = Literal["manual", "backfill"]
TIERS: tuple[Tier, ...] = ("easy", "medium", "hard")
ISSUE_TYPES: dict[str, str] = {
    "ui": "UI",
    "algorithm": "Algorithm / data logic",
    "backend": "Backend / API / persistence",
    "integration": "Integration / E2E / full-stack",
}
TAG_FIELDS = ("repo", "tier", "issue_type")
#: The changes of a task's tags kept with it, newest last.
MAX_TAG_HISTORY = 20
MAX_TAGGED = 500
#: Tries at one record that others keep writing before giving up.
MAX_WRITE_TRIES = 10

GroupId = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")]
Text = Annotated[str, Field(min_length=1, max_length=500)]
TaskId = Annotated[str, Field(pattern=TASK_ID)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# --------------------------------------------------------------------------- #
# Canonical sets
# --------------------------------------------------------------------------- #


class Supersedes(_Model):
    """``by`` replaces ``benchmark_id`` for ``task_ids``, or every task both have."""

    benchmark_id: BenchmarkId
    by: BenchmarkId
    task_ids: list[TaskId] | None = Field(default=None, min_length=1, max_length=500)
    reason: Text | None = None


class Excluded(_Model):
    """A benchmark kept out of the set, on record with why: a pilot."""

    benchmark_id: BenchmarkId
    reason: Text


class BenchSet(_Model):
    set_id: GroupId
    label: Text | None = None
    description: Text | None = None
    benchmark_ids: list[BenchmarkId] = Field(min_length=1, max_length=50)
    supersedes: list[Supersedes] = Field(default_factory=list, max_length=100)
    excluded: list[Excluded] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def check(self) -> Self:
        self.benchmark_ids = list(dict.fromkeys(self.benchmark_ids))
        members = set(self.benchmark_ids)
        both = sorted(members & {entry.benchmark_id for entry in self.excluded})
        if both:
            raise ValueError(f"{', '.join(both)} is both in the set and excluded from it")
        replaced_by: dict[str, set[str]] = {}
        for entry in self.supersedes:
            if entry.benchmark_id == entry.by:
                raise ValueError(f"{entry.by} cannot supersede itself")
            outside = sorted({entry.benchmark_id, entry.by} - members)
            if outside:
                raise ValueError(f"supersedes names {', '.join(outside)}, not in benchmark_ids")
            replaced_by.setdefault(entry.benchmark_id, set()).add(entry.by)
        for start in replaced_by:
            seen, waiting = set(), [start]
            while waiting:
                for after in replaced_by.get(waiting.pop(), ()):
                    if after == start:
                        raise ValueError("supersedes goes round in a circle")
                    if after not in seen:
                        seen.add(after)
                        waiting.append(after)
        return self


# --------------------------------------------------------------------------- #
# Arm groups
# --------------------------------------------------------------------------- #


class ArmGroup(_Model):
    """One arm across benches: the teams that are it, its family, and the tier it was paired
    in (``None``: it ran in every tier, the constant)."""

    id: GroupId
    label: Text
    family: GroupId
    family_label: Text
    tier: Tier | None = None
    teams: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(
        default_factory=list, max_length=100
    )


#: The arms known without being told, in the order they are shown. Each tier pairs one arm
#: of Mistral with one of Claude; Kiro + Ergo ran beside both in all three.
DEFAULT_ARMS: tuple[ArmGroup, ...] = tuple(
    ArmGroup(id=id_, label=label, family=family, family_label=family_label, tier=tier)
    for id_, label, family, family_label, tier in (
        ("mistral-nano", "Mistral Nano", "mistral", "Mistral", "easy"),
        ("mistral-flash", "Mistral Flash", "mistral", "Mistral", "medium"),
        ("mistral-flash-max", "Mistral Flash-max", "mistral", "Mistral", "hard"),
        ("claude-haiku", "Claude Haiku", "claude", "Claude", "easy"),
        ("claude-sonnet", "Claude Sonnet", "claude", "Claude", "medium"),
        ("claude-opus", "Claude Opus", "claude", "Claude", "hard"),
        ("kiro-ergo", "Kiro+Ergo", "kiro", "Kiro+Ergo", None),
    )
)
#: Words a team's name may hold and still be Mistral's without saying so.
_MISTRAL_WORDS = frozenset({"nano", "flash", "max", "high", "low", "team"})


def infer_arm(team: str) -> str | None:
    """The default arm a team's name says it is, or ``None`` when it does not."""
    words = set(re.findall(r"[a-z]+", team.lower()))
    if words & {"kiro", "ergo"}:
        return "kiro-ergo"
    for model in ("haiku", "sonnet", "opus"):
        if model in words:
            return f"claude-{model}"
    if words & {"mistral", "vibe"} or words <= _MISTRAL_WORDS:
        if "nano" in words:
            return "mistral-nano"
        if "flash" in words:
            return "mistral-flash-max" if "max" in words else "mistral-flash"
    return None


class ArmMap:
    """Teams to arms: what is on record first, then what the name says."""

    def __init__(self, arms: Iterable[ArmGroup] = ()) -> None:
        merged = {arm.id: arm for arm in DEFAULT_ARMS}
        for arm in arms:
            merged[arm.id] = arm
        #: Every arm, the defaults first and in their order.
        self.arms = merged
        self._teams: dict[str, str] = {}
        for arm in merged.values():
            for team in arm.teams:
                if self._teams.setdefault(team.casefold(), arm.id) != arm.id:
                    raise BadRequestError(
                        f"Team {team!r} is in two arms: {self._teams[team.casefold()]} and "
                        f"{arm.id}",
                        detail={"team": team},
                    )

    def resolve(self, team: str) -> tuple[ArmGroup | None, str]:
        """The arm ``team`` is and how that is known: ``mapped``, ``inferred`` from its name
        or ``unmapped``. An arm's own id or label (as a merge decision may name it) is it."""
        name = team.casefold()
        if name in self._teams:
            return self.arms[self._teams[name]], "mapped"
        for arm in self.arms.values():
            if name in (arm.id.casefold(), arm.label.casefold()):
                return arm, "mapped"
        found = infer_arm(team)
        return (self.arms[found], "inferred") if found else (None, "unmapped")

    def view(self) -> list[dict[str, Any]]:
        return [arm.model_dump() for arm in self.arms.values()]


# --------------------------------------------------------------------------- #
# Task tags
# --------------------------------------------------------------------------- #


class TaskTags(_Model):
    """What to set on one task: the fields given. ``clear`` says a field has no value, which
    is kept like one: it stands in place of what the bench would have it inferred as."""

    task_id: TaskId
    repo: Annotated[str, Field(pattern=r"^[\w.-]{1,100}(/[\w.-]{1,100})?$")] | None = None
    tier: Tier | None = None
    issue_type: IssueType | None = None
    clear: list[Literal["repo", "tier", "issue_type"]] = Field(default_factory=list)

    @model_validator(mode="after")
    def check(self) -> Self:
        given = {field for field in TAG_FIELDS if getattr(self, field) is not None}
        if not given and not self.clear:
            raise ValueError(f"{self.task_id}: give repo, tier or issue_type, or clear one")
        if given & set(self.clear):
            raise ValueError(f"{self.task_id}: a field is both set and cleared")
        return self


class TagBatch(_Model):
    source: TagSource = "manual"
    tasks: list[TaskTags] = Field(min_length=1, max_length=MAX_TAGGED)

    @model_validator(mode="after")
    def check(self) -> Self:
        ids = [task.task_id for task in self.tasks]
        if len(set(ids)) != len(ids):
            raise ValueError("Each task may appear once")
        return self


def apply_tags(
    current: Mapping[str, Any] | None, change: TaskTags, source: TagSource, at: str
) -> tuple[dict[str, Any], list[str]]:
    """The task's record with ``change`` made, and the fields a backfill left alone because a
    person had set them."""
    fields = dict((current or {}).get("fields") or {})
    history = list((current or {}).get("history") or [])
    kept: list[str] = []
    for field in TAG_FIELDS:
        value = getattr(change, field)
        if value is None and field not in change.clear:
            continue
        before = fields.get(field)
        if source == "backfill" and (before or {}).get("source") == "manual":
            if before["value"] != value:
                kept.append(field)
            continue
        if before and (before["value"], before["source"]) == (value, source):
            continue
        history.append(
            {
                "field": field,
                "from": (before or {}).get("value"),
                "to": value,
                "source": source,
                "at": at,
            }
        )
        fields[field] = {"value": value, "source": source, "at": at}
    record = {"task_id": change.task_id, "fields": fields, "history": history[-MAX_TAG_HISTORY:]}
    return record, kept


#: A bench task's own tags that already are an issue type.
_TYPE_OF_TAG = {key: key for key in ISSUE_TYPES} | {
    "api": "backend",
    "persistence": "backend",
    "data-logic": "algorithm",
    "e2e": "integration",
    "full-stack": "integration",
}


def task_metadata(
    record: Mapping[str, Any] | None,
    *,
    repository: str | None,
    task: Mapping[str, Any] | None,
    arm_tiers: Iterable[str],
) -> dict[str, dict[str, Any]]:
    """Each field's value and source for one task. Untagged fields come from the bench: its
    repository, the task's difficulty or else the one tier its arms were paired in, and an
    issue type when the task's own tags name exactly one. ``value`` is ``None`` when
    nothing says, or when somebody cleared the field (its ``source`` then says who)."""
    fields = (record or {}).get("fields") or {}
    task = task or {}
    tiers = set(arm_tiers)
    difficulty = task.get("difficulty")
    types = {_TYPE_OF_TAG[tag] for tag in task.get("tags") or [] if tag in _TYPE_OF_TAG}
    inferred = {
        "repo": repository,
        "tier": difficulty
        if difficulty in TIERS
        else next(iter(tiers))
        if len(tiers) == 1
        else None,
        "issue_type": next(iter(types)) if len(types) == 1 else None,
    }
    return {
        field: {"value": fields[field]["value"], "source": fields[field]["source"]}
        if field in fields
        else {
            "value": inferred[field],
            "source": "inferred" if inferred[field] is not None else "untagged",
        }
        for field in TAG_FIELDS
    }


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _arms(record: Mapping[str, Any] | None) -> list[ArmGroup]:
    return [ArmGroup.model_validate(arm) for arm in (record or {}).get("arms", [])]


class GroupingStore:
    """One tenant's groupings on the shared table."""

    def __init__(self, table: Any, *, tenant: str = DEFAULT_TENANT) -> None:
        self._table = table
        self._pk = listing(PARTITION, tenant)

    def _item(self, sk: str) -> dict[str, Any]:
        key = {"pk": self._pk, "sk": sk}
        return self._table.get_item(Key=key, ConsistentRead=True).get("Item") or {}

    def _get(self, sk: str) -> dict[str, Any] | None:
        return ddb_items.parse_json(self._item(sk).get("group"), default=None)

    def _put(self, sk: str, value: Mapping[str, Any]) -> None:
        self._table.put_item(
            Item={"pk": self._pk, "sk": sk, "group": ddb_items.dump_json(dict(value))}
        )

    def _update(
        self, sk: str, change: Callable[[dict[str, Any] | None], dict[str, Any]]
    ) -> dict[str, Any]:
        """Store what ``change`` makes of the record, unless another write came between the
        read and this one: then ``change`` is made again, of what that write left."""
        for _ in range(MAX_WRITE_TRIES):
            item = self._item(sk)
            before = ddb_items.parse_json(item.get("group"), default=None)
            after = change(before)
            if after == before:
                return after
            version = item.get("version")
            try:
                self._table.put_item(
                    Item={
                        "pk": self._pk,
                        "sk": sk,
                        "group": ddb_items.dump_json(after),
                        "version": (version or 0) + 1,
                    },
                    ConditionExpression=Attr("version").not_exists()
                    if version is None
                    else Attr("version").eq(version),
                )
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
                continue
            return after
        raise ConflictError("Others kept changing this grouping. Try again.", detail={"key": sk})

    def _all(self, prefix: str) -> list[dict[str, Any]]:
        return [value for value, _ in self._all_versioned(prefix)]

    def _all_versioned(self, prefix: str) -> list[tuple[dict[str, Any], int]]:
        """Each record with the version it was read at (0: written without one)."""
        query: dict[str, Any] = {
            "KeyConditionExpression": Key("pk").eq(self._pk) & Key("sk").begins_with(prefix),
            "ConsistentRead": True,
        }
        found: list[tuple[dict[str, Any], int]] = []
        while True:
            page = self._table.query(**query)
            found += [
                (value, int(item.get("version") or 0))
                for item in page.get("Items") or []
                if (value := ddb_items.parse_json(item.get("group"), default=None))
            ]
            if not page.get("LastEvaluatedKey"):
                return found
            query["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def sets(self) -> list[dict[str, Any]]:
        return self._all(SET_PREFIX)

    def require_set(self, set_id: str) -> dict[str, Any]:
        found = self._get(SET_PREFIX + set_id)
        if found is None:
            raise NotFoundError("No canonical set with that id", detail={"set_id": set_id})
        return found

    def save_set(self, bench_set: BenchSet) -> dict[str, Any]:
        """Store the set, replacing the one with its id."""
        value = {**bench_set.model_dump(), "updated_at": _now()}
        self._put(SET_PREFIX + bench_set.set_id, value)
        return value

    def arms(self) -> ArmMap:
        return ArmMap(_arms(self._get(ARMS_SK)))

    def save_arms(self, arms: Iterable[ArmGroup]) -> ArmMap:
        """Add these arms, each replacing the one with its id; refused when a team would be
        in two."""
        added, at = list(arms), _now()

        def change(before: dict[str, Any] | None) -> dict[str, Any]:
            return {"arms": ArmMap([*_arms(before), *added]).view(), "updated_at": at}

        return ArmMap(_arms(self._update(ARMS_SK, change)))

    def tags(self) -> dict[str, dict[str, Any]]:
        return {record["task_id"]: record for record in self._all(TASK_PREFIX)}

    def save_tags(self, batch: TagBatch) -> dict[str, Any]:
        at = _now()
        records: list[dict[str, Any]] = []
        kept: list[dict[str, str]] = []
        for tags in batch.tasks:
            left: list[str] = []

            def change(
                before: dict[str, Any] | None, tags: TaskTags = tags, left: list[str] = left
            ) -> dict[str, Any]:
                record, left[:] = apply_tags(before, tags, batch.source, at)
                return record

            records.append(self._update(TASK_PREFIX + tags.task_id, change))
            kept += [{"task_id": tags.task_id, "field": field} for field in left]
        return {"tasks": records, "kept_manual": kept}

    def given(self) -> dict[attributions.CellKey, dict[str, Any]]:
        """Every cell somebody reclassified, withdrawn ones too."""
        return {attributions.cell_key(record): record for record in self._all(CELL_PREFIX)}

    def changes(self) -> dict[attributions.CellKey, list[dict[str, Any]]]:
        """Every change ever made to each of those cells, the first one first."""
        found: dict[attributions.CellKey, list[dict[str, Any]]] = {}
        for change in self._all(CHANGE_PREFIX):
            found.setdefault(attributions.cell_key(change), []).append(change)
        return found

    def given_with_history(self) -> list[dict[str, Any]]:
        """Every reclassified cell with the changes that made it what it is. A record's
        version is how many there were, so one made after it was read is left out."""
        records = self._all_versioned(CELL_PREFIX)
        changes = self.changes()  # after the records: each one's own changes are then there
        return [
            {**record, "history": changes.get(attributions.cell_key(record), [])[:version]}
            for record, version in records
        ]

    def reclassify(
        self, cells: Iterable[Mapping[str, Any]], *, state: str, reason: str, by: str | None
    ) -> list[dict[str, Any]]:
        """Record ``state`` for each cell, all of them or none. Each is as its job reports it,
        and checked by the caller (``attributions.refusal``)."""
        cells = list(cells)
        if len(cells) > attributions.MAX_RECLASSIFIED:
            raise BadRequestError(
                f"At most {attributions.MAX_RECLASSIFIED} cells are reclassified at once"
            )
        for _ in range(MAX_WRITE_TRIES):
            # Made again of what is stored on every try: another change may have come between.
            at, records, writes = _now(), [], []
            for cell in cells:
                benchmark, task, team, trial = attributions.cell_key(cell)
                name = f"{benchmark}#{task}#{trial}#{team}"
                item = self._item(CELL_PREFIX + name)
                version = int(item.get("version") or 0)
                record, change = attributions.reclassified(
                    cell,
                    ddb_items.parse_json(item.get("group"), default=None),
                    state=state,
                    reason=reason,
                    by=by,
                    at=at,
                )
                records.append(record)
                writes += [
                    self._versioned(CELL_PREFIX + name, record, version),
                    self._versioned(f"{CHANGE_PREFIX}{name}#{version + 1:08d}", change, 0),
                ]
            try:
                self._table.meta.client.transact_write_items(TransactItems=writes)
            except ClientError as exc:
                if not _lost_a_race(exc):
                    raise
                continue
            return records
        raise ConflictError("Others kept changing these cells. Nothing was changed. Try again.")

    def _versioned(self, sk: str, value: Mapping[str, Any], version: int) -> dict[str, Any]:
        """A transaction's write of ``value``, held to the version it was made from (0: none).
        A string condition: ``Attr`` cannot be used inside a transaction."""
        item = {"pk": self._pk, "sk": sk, "group": ddb_items.dump_json(dict(value))}
        put: dict[str, Any] = {
            "TableName": self._table.name,
            "Item": {**item, "version": version + 1},
            "ConditionExpression": "#version = :version"
            if version
            else "attribute_not_exists(#version)",
            "ExpressionAttributeNames": {"#version": "version"},
        }
        if version:
            put["ExpressionAttributeValues"] = {":version": version}
        return {"Put": put}


def _lost_a_race(error: ClientError) -> bool:
    """Whether a transaction was cancelled only because others wrote the same items."""
    if error.response.get("Error", {}).get("Code") != "TransactionCanceledException":
        return False
    reasons: list[Mapping[str, Any]] = error.response.get("CancellationReasons") or []
    codes = {reason.get("Code") for reason in reasons} - {None, "None"}
    return bool(codes) and codes <= {"ConditionalCheckFailed", "TransactionConflict"}
