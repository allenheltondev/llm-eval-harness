"""Immutable benchmark suite versions, and the benchmarks launched from them (#96).

A *bench* (:mod:`nimbus.agentjobs.benches`) is one benchmark: its tasks, arms and dispatched
cells together. A *suite version* is a saved, content-hashed set of tasks that any number
of benchmarks are launched from::

    pk  BENCHSUITE#{suite_id}   sk  REV#{revision:06d}   one version, GSI1 BENCHSUITE

**What a version holds** (:func:`suite_content`, what its ``hash`` covers): the repository
and, per task, its id, issue (with the title the catalog showed, for people), tags and a
difficulty from :data:`DIFFICULTIES`. Tasks are kept in id order, so the same tasks are the
same hash wherever they came from. A graded task also holds its grading fixture
(:mod:`nimbus.agentjobs.fixtures`: base, hidden tests by ref and commit, reference, faults,
its own grading), and the version may hold a default ``grading`` (remote and image) for
its tasks: both are covered by the hash, so changing any fixture field is a new version. A
version with no fixture hashes exactly as it always has.

**Never mutated.** A version is written once, conditionally on its key not existing. Any
change is a new revision (``parent`` names the one it came from); saving content identical
to the latest revision returns it. An exported version carries its hash, and importing it
checks the hash, so an edited file is refused rather than taken as the original.

A version says what to run, not what ran: whether two benchmarks of it compare is decided
from their jobs (:func:`nimbus.agentjobs.benchmark.comparability`).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from nimbus.agentjobs import fixtures
from nimbus.agentjobs.benches import (
    ID,
    MAX_TASK_TAGS,
    BenchStore,
    add_task,
    add_team,
    new_bench,
)
from nimbus.agentjobs.benchmark import MAX_TASKS
from nimbus.agentjobs.teams import require_runnable
from nimbus.errors import BadRequestError, ConflictError, NotFoundError
from nimbus.store import ddb_items
from nimbus.store.ddb_items import GSI1_PK, GSI1_SK
from nimbus.tenants import DEFAULT_TENANT, listing, scoped

SUITE_PARTITION = "BENCHSUITE"
REVISION_PREFIX = "REV#"
SUITE_FORMAT = "nimbus.suite/v2"
#: How hard a task is; ``None`` when nobody has said.
DIFFICULTIES = ("easy", "medium", "hard")
#: Where a version came from.
SOURCES = ("bench", "import", "clone")
MAX_ISSUE_TITLE = 300
MAX_DESCRIPTION = 500
#: The most suite versions one listing reads.
MAX_LISTED = 1000
#: How often saving a revision that lost a race to another is tried again.
SAVE_ATTEMPTS = 4
_REPOSITORY = re.compile(r"^[\w.-]{1,100}/[\w.-]{1,100}$")
_TASK_KEYS = {"id", "issue", "issue_title", "tags", "difficulty", *fixtures.FIXTURE_KEYS}
#: What a version's hash covers, when present.
_HASHED = ("format", "repository", "grading", "tasks")


def suite_key(suite_id: str, tenant: str = DEFAULT_TENANT) -> str:
    return scoped(SUITE_PARTITION, tenant, suite_id)


def revision_key(revision: int) -> str:
    return f"{REVISION_PREFIX}{revision:06d}"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def content_hash(value: Any) -> str:
    """``sha256:`` of the canonical JSON of ``value`` (sorted keys, no whitespace)."""
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()


def suite_id_ok(value: Any) -> str:
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise BadRequestError(
            "suite_id must be 1-64 letters, digits, '_', '.' or '-', "
            "starting with a letter or digit",
            detail={"field": "suite_id"},
        )
    return value


# --------------------------------------------------------------------------- #
# A version's content
# --------------------------------------------------------------------------- #


def _problem(task_id: Any, message: str) -> BadRequestError:
    return BadRequestError(f"tasks[{task_id}]: {message}", detail={"task": task_id})


def suite_task(raw: Any, grading: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """One task of a version, checked; its grading fixture with ``grading`` the version's
    default."""
    if not isinstance(raw, Mapping):
        raise BadRequestError("Each task must be an object")
    task_id = raw.get("id")
    if not isinstance(task_id, str) or not ID.fullmatch(task_id):
        raise _problem(task_id, "id must be an id (letters, digits, '_', '.', '-')")
    unknown = sorted(set(raw) - _TASK_KEYS)
    if unknown:
        raise _problem(task_id, f"unknown keys {', '.join(unknown)}")
    issue = raw.get("issue")
    if type(issue) is not int or issue < 1:
        raise _problem(task_id, "issue must be the number of an issue in the repository")
    title = raw.get("issue_title")
    if title is not None and (not isinstance(title, str) or len(title) > MAX_ISSUE_TITLE):
        raise _problem(task_id, f"issue_title must be at most {MAX_ISSUE_TITLE} characters")
    tags = raw.get("tags") or []
    if (
        not isinstance(tags, list)
        or len(tags) > MAX_TASK_TAGS
        or not all(isinstance(t, str) and ID.fullmatch(t) for t in tags)
    ):
        raise _problem(task_id, f"tags must be at most {MAX_TASK_TAGS} ids")
    difficulty = raw.get("difficulty")
    if difficulty is not None and difficulty not in DIFFICULTIES:
        raise _problem(task_id, f"difficulty must be one of {', '.join(DIFFICULTIES)}")
    try:
        fixture = fixtures.task_fixture(raw, f"tasks[{task_id}]")
    except fixtures.FixtureError as exc:
        raise BadRequestError(str(exc), detail={"task": task_id, "problems": exc.problems}) from exc
    if fixtures.missing_grading(fixture, grading):
        raise _problem(
            task_id,
            "a task with a grading fixture needs grading (an image and, unless its "
            "fixture is stored in Nimbus, a remote), its own or the "
            "suite's; missing: grading",
        )
    return {
        "id": task_id,
        "issue": issue,
        "issue_title": title,
        "tags": sorted(dict.fromkeys(tags)),
        "difficulty": difficulty,
        # Only when the task has one: a version without fixtures hashes as before.
        **fixture,
    }


def suite_content(repository: Any, tasks: Iterable[Any], grading: Any = None) -> dict[str, Any]:
    """What a version's hash covers, checked: the repository, the default ``grading`` its
    graded tasks run under (when it has one) and its tasks in id order."""
    if not isinstance(repository, str) or not _REPOSITORY.fullmatch(repository):
        raise BadRequestError("repository must be owner/name")
    default: dict[str, Any] | None = None
    if grading is not None:
        default, problems = fixtures.grading_problems(grading, "grading")
        if problems:
            raise BadRequestError("; ".join(problems), detail={"problems": problems})
    checked = [suite_task(task, default) for task in tasks]
    if not checked:
        raise BadRequestError("A suite needs at least one task")
    if len(checked) > MAX_TASKS:
        raise BadRequestError(f"A suite holds at most {MAX_TASKS} tasks")
    ids = [task["id"] for task in checked]
    if len(set(ids)) != len(ids):
        raise BadRequestError("Each task id may appear once")
    return {
        "format": SUITE_FORMAT,
        "repository": repository,
        **({"grading": default} if default is not None else {}),
        "tasks": sorted(checked, key=lambda task: task["id"]),
    }


def content_of(version: Mapping[str, Any]) -> dict[str, Any]:
    """A version's (or a document's) content alone: what its hash covers."""
    return {key: version[key] for key in _HASHED if key in version}


def version_hash(content: Mapping[str, Any]) -> str:
    return content_hash(content_of(content))


def parse_document(raw: Any) -> dict[str, Any]:
    """The content of an exported version (or a hand-written one). A document that names
    a ``hash`` must still have it: an edited export is refused, not taken as the original."""
    if not isinstance(raw, Mapping):
        raise BadRequestError("A suite document must be an object")
    if raw.get("format", SUITE_FORMAT) != SUITE_FORMAT:
        raise BadRequestError(f"Only {SUITE_FORMAT} documents can be imported")
    tasks = raw.get("tasks")
    if not isinstance(tasks, list):
        raise BadRequestError("A suite document needs a list of tasks")
    content = suite_content(raw.get("repository"), tasks, raw.get("grading"))
    given = raw.get("hash")
    if given is not None and given != version_hash(content):
        raise BadRequestError(
            "The document's tasks no longer match its hash: it was changed after export. "
            "Remove `hash` to import the changes as a new revision",
            detail={"hash": given, "content": version_hash(content)},
        )
    return content


def from_bench(
    bench: Mapping[str, Any], catalog: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """The content of a version snapshotting a bench's tasks, with each issue's title from
    the catalog when it lists the issue."""
    titles = {
        issue.get("number"): issue.get("title")
        for issue in (catalog or {}).get("issues") or []
        if isinstance(issue.get("title"), str)
    }
    return suite_content(
        bench["repository"],
        [
            {
                "id": task["id"],
                "issue": task["issue"],
                "issue_title": titles.get(task["issue"]),
                "tags": task.get("tags") or [],
                "difficulty": task.get("difficulty"),
                **fixtures.fixture_view(task),
            }
            for task in bench["tasks"]
        ],
        bench.get("grading"),
    )


def revise(
    content: Mapping[str, Any],
    *,
    difficulty: Mapping[str, Any] | None = None,
    tags: Mapping[str, Any] | None = None,
    drop: Iterable[str] = (),
) -> dict[str, Any]:
    """``content`` with some tasks' difficulty or tags changed, or tasks dropped. Naming a
    task not there is refused."""
    ids = {task["id"] for task in content["tasks"]}
    named = {*(difficulty or {}), *(tags or {}), *drop}
    missing = sorted(named - ids)
    if missing:
        raise BadRequestError(
            f"No task {', '.join(missing)} in that suite version", detail={"tasks": missing}
        )
    dropped = set(drop)
    levels, labels = dict(difficulty or {}), dict(tags or {})
    tasks = [
        {
            **task,
            **({"difficulty": levels[task["id"]]} if task["id"] in levels else {}),
            **({"tags": labels[task["id"]]} if task["id"] in labels else {}),
        }
        for task in content["tasks"]
        if task["id"] not in dropped
    ]
    return suite_content(content["repository"], tasks, content.get("grading"))


def summary(version: Mapping[str, Any]) -> dict[str, Any]:
    """A version without its tasks, for listings."""
    return {
        **{key: value for key, value in version.items() if key != "tasks"},
        "task_count": len(version.get("tasks") or []),
    }


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #


class SuiteStore:
    """One tenant's suite versions on the shared table: written once, never changed."""

    def __init__(self, table: Any, *, tenant: str = DEFAULT_TENANT) -> None:
        self._table = table
        self.tenant = tenant

    def revisions(self, suite_id: str) -> list[dict[str, Any]]:
        """Every version of the suite, oldest first."""
        found: list[dict[str, Any]] = []
        start: dict[str, Any] | None = None
        while True:
            kwargs: dict[str, Any] = {
                "KeyConditionExpression": Key("pk").eq(suite_key(suite_id, self.tenant))
                & Key("sk").begins_with(REVISION_PREFIX)
            }
            if start is not None:
                kwargs["ExclusiveStartKey"] = start
            response = self._table.query(**kwargs)
            found += [
                ddb_items.parse_json(item.get("suite"), default={})
                for item in response.get("Items") or []
            ]
            start = response.get("LastEvaluatedKey")
            if not start:
                return found

    def get(self, suite_id: str, revision: int | None = None) -> dict[str, Any] | None:
        """One version, or the latest with ``revision`` ``None``."""
        if revision is None:
            listed = self.revisions(suite_id)
            return listed[-1] if listed else None
        item = self._table.get_item(
            Key={"pk": suite_key(suite_id, self.tenant), "sk": revision_key(revision)},
            ConsistentRead=True,
        ).get("Item")
        return ddb_items.parse_json(item.get("suite"), default=None) if item else None

    def require(self, suite_id: str, revision: int | None = None) -> dict[str, Any]:
        version = self.get(suite_id, revision)
        if version is None:
            raise NotFoundError(
                "No such suite version", detail={"suite_id": suite_id, "revision": revision}
            )
        return version

    def list(self) -> list[dict[str, Any]]:
        """Each suite's latest version (without its tasks), most recently revised first,
        with how many revisions it has."""
        response = self._table.query(
            IndexName=ddb_items.GSI1_INDEX_NAME,
            KeyConditionExpression=Key(GSI1_PK).eq(listing(SUITE_PARTITION, self.tenant)),
            ScanIndexForward=False,
            Limit=MAX_LISTED,
        )
        latest: dict[str, dict[str, Any]] = {}
        counts: dict[str, int] = {}
        for item in response.get("Items") or []:
            version = ddb_items.parse_json(item.get("suite"), default=None)
            if not version:
                continue
            suite_id = version["suite_id"]
            counts[suite_id] = counts.get(suite_id, 0) + 1
            if version["revision"] > latest.get(suite_id, {}).get("revision", 0):
                latest[suite_id] = version
        listed = [{**summary(v), "revisions": counts[k]} for k, v in latest.items()]
        return sorted(listed, key=lambda v: v["created_at"], reverse=True)

    def put(self, version: dict[str, Any]) -> dict[str, Any]:
        """Write a version once; a revision already written is a conflict."""
        try:
            self._table.put_item(
                Item={
                    "pk": suite_key(version["suite_id"], self.tenant),
                    "sk": revision_key(version["revision"]),
                    GSI1_PK: listing(SUITE_PARTITION, self.tenant),
                    GSI1_SK: version["created_at"],
                    "hash": version["hash"],
                    "suite": ddb_items.dump_json(version),
                },
                ConditionExpression=Attr("pk").not_exists(),
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                raise ConflictError(
                    "That suite revision already exists; a version is never changed",
                    detail={"suite_id": version["suite_id"], "revision": version["revision"]},
                ) from exc
            raise
        return version

    def save(
        self,
        suite_id: str,
        content: Mapping[str, Any],
        *,
        source: str,
        source_ref: str | None = None,
        description: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Store ``content`` as the suite's next revision; ``(version, created)``. Content
        identical to the latest revision is that revision (``created`` false), never a
        copy. A suite stays on one repository."""
        if description is not None and (
            not isinstance(description, str) or len(description) > MAX_DESCRIPTION
        ):
            raise BadRequestError(f"description must be at most {MAX_DESCRIPTION} characters")
        digest = version_hash(content)
        for _ in range(SAVE_ATTEMPTS):
            latest = self.get(suite_id)
            if latest is not None and latest["hash"] == digest:
                return latest, False
            if latest is not None and latest["repository"] != content["repository"]:
                raise ConflictError(
                    "That suite is on another repository; save these tasks as a new suite",
                    detail={"suite": latest["repository"], "tasks": content["repository"]},
                )
            version = {
                **content,
                "suite_id": suite_id,
                "revision": (latest or {}).get("revision", 0) + 1,
                "hash": digest,
                "parent": None
                if latest is None
                else {
                    "suite_id": suite_id,
                    "revision": latest["revision"],
                    "hash": latest["hash"],
                },
                "source": source,
                "source_ref": source_ref,
                "description": description,
                "created_at": _now(),
            }
            try:
                return self.put(version), True
            except ConflictError:
                continue
        raise ConflictError(
            "The suite kept getting new revisions while this one was saved; try again",
            detail={"suite_id": suite_id},
        )


# --------------------------------------------------------------------------- #
# Benchmarks launched from a version
# --------------------------------------------------------------------------- #


def launch_bench(
    version: Mapping[str, Any], spec: Mapping[str, Any], catalog: Mapping[str, Any]
) -> dict[str, Any]:
    """A new bench running ``version``'s tasks with the teams ``spec`` names (Updraft
    pools), each of which Updraft must be able to run."""
    if catalog.get("repository") != version["repository"]:
        raise ConflictError(
            "Updraft's catalog is for another repository than this suite version is on",
            detail={"suite": version["repository"], "updraft": catalog.get("repository")},
        )
    teams = spec.get("teams")
    if not isinstance(teams, list) or not teams:
        raise BadRequestError("Name at least one team: a list of Updraft pools")
    bench = new_bench(
        {
            **spec,
            # The version's default grading travels with its tasks; a spec cannot change it.
            "grading": version.get("grading"),
        },
        catalog,
    )
    for team in teams:
        bench = add_team(bench, team)
    require_runnable(bench["teams"], catalog)
    for task in version["tasks"]:
        bench = add_task(bench, task)
    bench["tasks"] = [
        {**task, "difficulty": source.get("difficulty")}
        for task, source in zip(bench["tasks"], version["tasks"], strict=True)
    ]
    bench["suite"] = {
        "suite_id": version["suite_id"],
        "revision": version["revision"],
        "hash": version["hash"],
    }
    return bench


def runs_of(store: BenchStore, digest: str) -> list[dict[str, Any]]:
    """The stored benchmarks launched from a version with this hash, under any suite id."""
    return [
        {
            "benchmark_id": bench["benchmark_id"],
            "suite": bench["suite"],
            "workflow": bench["workflow"],
            "teams": bench["teams"],
            "trials": bench["trials"],
            "created_at": bench["created_at"],
        }
        for bench in store.list()
        if (bench.get("suite") or {}).get("hash") == digest
    ]
