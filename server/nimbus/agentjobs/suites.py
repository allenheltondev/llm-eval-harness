"""Immutable benchmark suite versions and the experiments launched from them (#96).

A *bench* (:mod:`nimbus.agentjobs.benches`) is one run: its cases, arms and dispatched
cells together. A *suite version* separates what is measured from the run that measures
it: a content-hashed, immutable snapshot of a set of cases, which any number of runs are
launched from::

    pk  SUITE#{suite_id}   sk  REV#{revision:06d}   one version (JSON in ``suite``), GSI1 SUITE

**What a version holds** (:func:`suite_content`, the part its ``hash`` covers): the
repository and, per case, the issue with a fingerprint of its title as the catalog showed
it, the pinned base SHA every arm starts from, the hidden tests (ref, pinned SHA, paths,
command, expected count), the reference validation evidence that holds for exactly that
base and hidden-test SHA, the tags, and a difficulty from :data:`DIFFICULTIES`. Cases are
kept in id order, so the same cases are the same hash wherever they came from.

**Never mutated.** A version is written once, conditionally on its key not existing. Any
change -- a new case, a dropped one, other tags or difficulty -- is a new revision of the
suite (``parent`` names the one it came from); saving content identical to the latest
revision returns that revision instead of making another. A clone is the same content
under another suite id: same hash, so runs of either compare. An exported version
carries its hash, and importing it checks the hash, so an edited file is refused rather
than silently taken as the original.

**Experiment manifests.** A run launched from a version (:func:`launch_bench`) is a bench
whose cases are the version's, frozen from the start, with a ``manifest``: the suite
version, repository, workflow, actor, config version, the judge and every arm with the
agent, adapter, model and effort the catalog said at launch, the rubric version, and the
trial plan (cases x arms x trials). Its ``hash`` covers all of it. Arms and cases cannot be
added to such a bench afterwards (:func:`ensure_open`), and every dispatch checks the
bench still matches its manifest (:func:`check_manifest`) -- so resuming a run sends
exactly what was planned.

**Comparable runs.** Two runs compare only when their suite hash and their *grading
identity* (:func:`grading_identity`: suite hash, workflow, judge agent and model, rubric
version) match. The arms may differ -- comparing model releases is the point -- and so
may the config version that brought them; a run not launched from a suite version is
never comparable (:func:`comparability`).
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

from nimbus.agentjobs.benches import (
    ID,
    SHA,
    VALIDATION_ID,
    BenchStore,
    add_arm,
    cells,
    new_bench,
)
from nimbus.cli.bench import (
    _REPOSITORY,
    MAX_CASE_TAGS,
    MAX_CASES,
    MAX_CELLS,
    MAX_HIDDEN_COMMAND_LENGTH,
    MAX_HIDDEN_PATHS,
    hidden_path_ok,
    hidden_ref_ok,
)
from nimbus.errors import BadRequestError, ConflictError, NotFoundError
from nimbus.store import ddb_items
from nimbus.store.ddb_items import GSI1_PK, GSI1_SK

SUITE_PARTITION = "SUITE"
REVISION_PREFIX = "REV#"
SUITE_FORMAT = "nimbus.suite/v1"
MANIFEST_FORMAT = "nimbus.experiment/v1"
#: The benchmark rubric the judge scores with (:func:`nimbus.agentjobs.benchmark._grade`).
RUBRIC_VERSION = 1
#: How hard a case is; ``None`` when nobody has said.
DIFFICULTIES = ("easy", "medium", "hard")
#: Where a version came from.
SOURCES = ("bench", "import", "clone")
MAX_ISSUE_TITLE = 300
MAX_DESCRIPTION = 500
#: The most suite versions one listing reads.
MAX_LISTED = 1000
#: How often saving a revision that lost a race to another is tried again.
SAVE_ATTEMPTS = 4

_CASE_KEYS = {
    "id",
    "issue",
    "issue_title",
    "issue_fingerprint",
    "issue_body_sha256",
    "base_sha",
    "hidden_tests",
    "validation",
    "tags",
    "difficulty",
}
_HIDDEN_KEYS = {"ref", "sha", "paths", "command", "expectedTotal"}
_VALIDATION_KEYS = {"id", "base", "reference", "hidden_sha", "result", "checked_at"}


def suite_key(suite_id: str) -> str:
    return f"{SUITE_PARTITION}#{suite_id}"


def revision_key(revision: int) -> str:
    return f"{REVISION_PREFIX}{revision:06d}"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def content_hash(value: Any) -> str:
    """``sha256:`` of the canonical JSON of ``value`` (sorted keys, no whitespace)."""
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()


def issue_fingerprint(
    repository: str, issue: int, title: str | None, body_sha256: str | None = None
) -> str:
    """What the issue -- the task an arm is given -- was when the case was captured: its
    repository, number, title and, when the catalog showed it, a digest of its body."""
    task = {"repository": repository, "issue": issue, "title": title}
    return content_hash(task if body_sha256 is None else {**task, "body_sha256": body_sha256})


_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def catalog_issue(entry: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """An issue as Updraft's catalog lists it: its title, and a digest of its body when the
    catalog gives the body (``body``) or its digest (``bodySha256``)."""
    title = entry.get("title")
    digest = entry.get("bodySha256")
    if not (isinstance(digest, str) and _HEX64.fullmatch(digest)):
        body = entry.get("body")
        digest = hashlib.sha256(body.encode()).hexdigest() if isinstance(body, str) else None
    return (title if isinstance(title, str) else None), digest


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


def _problem(case_id: Any, message: str) -> BadRequestError:
    return BadRequestError(f"cases[{case_id}]: {message}", detail={"case": case_id})


def _hidden(case_id: str, raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping) or set(raw) - _HIDDEN_KEYS:
        raise _problem(case_id, "hidden_tests must have a ref, sha, paths and a command")
    if not hidden_ref_ok(raw.get("ref")):
        raise _problem(case_id, "hidden_tests.ref must be a full ref outside heads/tags/pull")
    if not isinstance(raw.get("sha"), str) or not SHA.fullmatch(raw["sha"]):
        raise _problem(case_id, "hidden_tests.sha must be the full commit the tests are pinned at")
    paths = raw.get("paths")
    if (
        not isinstance(paths, list)
        or not 1 <= len(paths) <= MAX_HIDDEN_PATHS
        or not all(hidden_path_ok(path) for path in paths)
    ):
        raise _problem(case_id, f"hidden_tests.paths must be 1-{MAX_HIDDEN_PATHS} relative paths")
    command = raw.get("command")
    if not (
        isinstance(command, str)
        and command.strip()
        and len(command) <= MAX_HIDDEN_COMMAND_LENGTH
        and "\n" not in command
    ):
        raise _problem(case_id, "hidden_tests.command must be one line")
    expected = raw.get("expectedTotal")
    if expected is not None and (type(expected) is not int or expected < 1):
        raise _problem(case_id, "hidden_tests.expectedTotal must be a whole number from 1")
    return {
        "ref": raw["ref"],
        "sha": raw["sha"],
        "paths": list(paths),
        "command": command,
        **({"expectedTotal": expected} if expected is not None else {}),
    }


def _evidence(
    case_id: str, raw: Any, base_sha: str, hidden: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """A finished validation, kept only when it ran at exactly the case's base and hidden
    tests: evidence for another commit says nothing about this case."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping) or set(raw) - _VALIDATION_KEYS:
        raise _problem(case_id, "validation must be a finished validation's id, commits, result")
    if not isinstance(raw.get("id"), str) or not VALIDATION_ID.fullmatch(raw["id"]):
        raise _problem(case_id, "validation.id must be an Updraft validation id")
    if raw.get("base") != base_sha:
        raise _problem(case_id, "validation.base must be the case's base_sha")
    if hidden is not None and raw.get("hidden_sha") != hidden["sha"]:
        raise _problem(case_id, "validation.hidden_sha must be the hidden tests' sha")
    result = raw.get("result")
    if not isinstance(result, Mapping) or not isinstance(result.get("status"), str):
        raise _problem(case_id, "validation.result must say the validation's status")
    return {
        "id": raw["id"],
        "base": base_sha,
        "reference": raw.get("reference"),
        **({"hidden_sha": raw["hidden_sha"]} if raw.get("hidden_sha") else {}),
        "result": dict(result),
        "checked_at": raw.get("checked_at"),
    }


def suite_case(repository: str, raw: Any) -> dict[str, Any]:
    """One case of a version, checked; its issue fingerprint worked out (a fingerprint
    given that does not match the issue and title given is refused)."""
    if not isinstance(raw, Mapping):
        raise BadRequestError("Each case must be an object")
    case_id = raw.get("id")
    if not isinstance(case_id, str) or not ID.fullmatch(case_id):
        raise _problem(case_id, "id must be an id (letters, digits, '_', '.', '-')")
    unknown = sorted(set(raw) - _CASE_KEYS)
    if unknown:
        raise _problem(case_id, f"unknown keys {', '.join(unknown)}")
    issue = raw.get("issue")
    if type(issue) is not int or issue < 1:
        raise _problem(case_id, "issue must be the number of an issue in the repository")
    title = raw.get("issue_title")
    if title is not None and (not isinstance(title, str) or len(title) > MAX_ISSUE_TITLE):
        raise _problem(case_id, f"issue_title must be at most {MAX_ISSUE_TITLE} characters")
    base_sha = raw.get("base_sha")
    if not isinstance(base_sha, str) or not SHA.fullmatch(base_sha):
        raise _problem(
            case_id,
            "base_sha must be the full commit every arm starts from: pin or validate the "
            "case first (an unpinned case is descriptive only and cannot be in a suite)",
        )
    hidden = _hidden(case_id, raw.get("hidden_tests"))
    tags = raw.get("tags") or []
    if (
        not isinstance(tags, list)
        or len(tags) > MAX_CASE_TAGS
        or not all(isinstance(t, str) and ID.fullmatch(t) for t in tags)
    ):
        raise _problem(case_id, f"tags must be at most {MAX_CASE_TAGS} ids")
    difficulty = raw.get("difficulty")
    if difficulty is not None and difficulty not in DIFFICULTIES:
        raise _problem(case_id, f"difficulty must be one of {', '.join(DIFFICULTIES)}")
    body_sha = raw.get("issue_body_sha256")
    if body_sha is not None and (not isinstance(body_sha, str) or not _HEX64.fullmatch(body_sha)):
        raise _problem(case_id, "issue_body_sha256 must be a sha256 hex digest")
    fingerprint = issue_fingerprint(repository, issue, title, body_sha)
    if raw.get("issue_fingerprint") not in (None, fingerprint):
        raise _problem(case_id, "issue_fingerprint does not match its issue and title")
    return {
        "id": case_id,
        "issue": issue,
        "issue_title": title,
        "issue_fingerprint": fingerprint,
        "issue_body_sha256": body_sha,
        "base_sha": base_sha,
        "hidden_tests": hidden,
        "validation": _evidence(case_id, raw.get("validation"), base_sha, hidden),
        "tags": sorted(dict.fromkeys(tags)),
        "difficulty": difficulty,
    }


def suite_content(repository: Any, cases: Iterable[Any]) -> dict[str, Any]:
    """What a version's hash covers, checked: the repository and its cases in id order."""
    if not isinstance(repository, str) or not _REPOSITORY.fullmatch(repository):
        raise BadRequestError("repository must be owner/name")
    checked = [suite_case(repository, case) for case in cases]
    if not checked:
        raise BadRequestError("A suite needs at least one case")
    if len(checked) > MAX_CASES:
        raise BadRequestError(f"A suite holds at most {MAX_CASES} cases")
    ids = [case["id"] for case in checked]
    if len(set(ids)) != len(ids):
        raise BadRequestError("Each case id may appear once")
    return {
        "format": SUITE_FORMAT,
        "repository": repository,
        "cases": sorted(checked, key=lambda case: case["id"]),
    }


def version_hash(content: Mapping[str, Any]) -> str:
    return content_hash(
        {key: content[key] for key in ("format", "repository", "cases") if key in content}
    )


def parse_document(raw: Any) -> dict[str, Any]:
    """The content of an exported version (or a hand-written one). A document that names
    a ``hash`` must still have it: an edited export is refused, not taken as the original."""
    if not isinstance(raw, Mapping):
        raise BadRequestError("A suite document must be an object")
    if raw.get("format", SUITE_FORMAT) != SUITE_FORMAT:
        raise BadRequestError(f"Only {SUITE_FORMAT} documents can be imported")
    cases = raw.get("cases")
    if not isinstance(cases, list):
        raise BadRequestError("A suite document needs a list of cases")
    content = suite_content(raw.get("repository"), cases)
    given = raw.get("hash")
    if given is not None and given != version_hash(content):
        raise BadRequestError(
            "The document's cases no longer match its hash: it was changed after export. "
            "Remove `hash` to import the changes as a new revision",
            detail={"hash": given, "content": version_hash(content)},
        )
    return content


def from_bench(
    bench: Mapping[str, Any], catalog: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """The content of a version snapshotting a bench's cases: each case's validation kept
    as evidence only when it finished at the case's pinned base and hidden tests; the
    issue title from the catalog when it lists the issue."""
    issues = {
        issue.get("number"): catalog_issue(issue) for issue in (catalog or {}).get("issues") or []
    }
    cases = []
    for case in bench["cases"]:
        hidden = case.get("hidden_tests")
        done = case.get("validation") or {}
        holds = (
            done.get("state") == "finished"
            and isinstance(done.get("result"), Mapping)
            and isinstance(done["result"].get("status"), str)
            and done.get("base") == case.get("base_sha")
            and (hidden is None or done.get("hidden_sha") == hidden.get("sha"))
        )
        cases.append(
            {
                "id": case["id"],
                "issue": case["issue"],
                "issue_title": issues.get(case["issue"], (None, None))[0],
                "issue_body_sha256": issues.get(case["issue"], (None, None))[1],
                "base_sha": case.get("base_sha"),
                "hidden_tests": hidden,
                "validation": {k: done.get(k) for k in _VALIDATION_KEYS if k in done}
                if holds
                else None,
                "tags": case.get("tags") or [],
                "difficulty": case.get("difficulty"),
            }
        )
    return suite_content(bench["repository"], cases)


def revise(
    content: Mapping[str, Any],
    *,
    difficulty: Mapping[str, Any] | None = None,
    tags: Mapping[str, Any] | None = None,
    drop: Iterable[str] = (),
) -> dict[str, Any]:
    """``content`` with some cases' difficulty or tags changed, or cases dropped: what a
    new revision built from an earlier one holds. Naming a case not there is refused."""
    ids = {case["id"] for case in content["cases"]}
    named = {*(difficulty or {}), *(tags or {}), *drop}
    missing = sorted(named - ids)
    if missing:
        raise BadRequestError(
            f"No case {', '.join(missing)} in that suite version", detail={"cases": missing}
        )
    dropped = set(drop)
    levels, labels = dict(difficulty or {}), dict(tags or {})
    cases = [
        {
            **case,
            **({"difficulty": levels[case["id"]]} if case["id"] in levels else {}),
            **({"tags": labels[case["id"]]} if case["id"] in labels else {}),
        }
        for case in content["cases"]
        if case["id"] not in dropped
    ]
    return suite_content(content["repository"], cases)


def summary(version: Mapping[str, Any]) -> dict[str, Any]:
    """A version without its cases, for listings."""
    return {
        **{key: value for key, value in version.items() if key != "cases"},
        "case_count": len(version.get("cases") or []),
    }


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #


class SuiteStore:
    """Suite versions on the shared table: written once, never changed."""

    def __init__(self, table: Any) -> None:
        self._table = table

    def revisions(self, suite_id: str) -> list[dict[str, Any]]:
        """Every version of the suite, oldest first."""
        found: list[dict[str, Any]] = []
        start: dict[str, Any] | None = None
        while True:
            kwargs: dict[str, Any] = {
                "KeyConditionExpression": Key("pk").eq(suite_key(suite_id))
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
            Key={"pk": suite_key(suite_id), "sk": revision_key(revision)}, ConsistentRead=True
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
        """Each suite's latest version (without its cases), most recently revised first,
        with how many revisions it has."""
        response = self._table.query(
            IndexName=ddb_items.GSI1_INDEX_NAME,
            KeyConditionExpression=Key(GSI1_PK).eq(SUITE_PARTITION),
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
                    "pk": suite_key(version["suite_id"]),
                    "sk": revision_key(version["revision"]),
                    GSI1_PK: SUITE_PARTITION,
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
                    "That suite is on another repository; save these cases as a new suite",
                    detail={"suite": latest["repository"], "cases": content["repository"]},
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
# Experiments launched from a version
# --------------------------------------------------------------------------- #


def _agent(catalog: Mapping[str, Any], workflow: str, name: str | None, pool: str) -> Any:
    """The catalog's description of an agent: what makes an arm or the judge identifiable
    across config versions (the same name may run another model later)."""
    if name is None:
        return None
    for entry in catalog.get("workflows") or []:
        if entry.get("id") == workflow:
            for agent in entry.get(pool) or []:
                if agent.get("name") == name:
                    return {
                        key: agent.get(key)
                        for key in ("name", "adapter", "model", "effort")
                        if agent.get(key) is not None
                    }
    return {"name": name}


def case_inputs(case: Mapping[str, Any]) -> dict[str, Any]:
    """What a case is dispatched and graded with (:func:`nimbus.agentjobs.benches.dispatch_body`):
    its issue, the commit every arm starts from and its pinned hidden tests."""
    return {
        "issue": case.get("issue"),
        "issue_fingerprint": case.get("issue_fingerprint"),
        "base_sha": case.get("base_sha"),
        "hidden_tests": case.get("hidden_tests"),
    }


def _manifest_body(bench: Mapping[str, Any], agents: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "format": MANIFEST_FORMAT,
        "run_id": bench["run_id"],
        "suite": bench["suite"],
        "repository": bench["repository"],
        "workflow": bench["workflow"],
        "actor": bench["actor"],
        "config_version": bench["config_version"],
        "rubric_version": RUBRIC_VERSION,
        "judge": agents.get("judge"),
        "arms": {arm: agents["arms"][arm] for arm in sorted(bench["arms"])},
        "plan": {
            "cases": [case["id"] for case in bench["cases"]],
            "arms": sorted(bench["arms"]),
            "trials": bench["trials"],
            "cells": len(cells(bench)),
            # What each case is dispatched with: a case changed under the same id is
            # another experiment, and fails the manifest check.
            "case_inputs": {case["id"]: content_hash(case_inputs(case)) for case in bench["cases"]},
        },
    }


def experiment_manifest(bench: Mapping[str, Any], catalog: Mapping[str, Any]) -> dict[str, Any]:
    """The frozen plan of a run launched from a suite version, and its hash."""
    workflow = bench["workflow"]
    agents = {
        "judge": _agent(catalog, workflow, bench.get("judge"), "judges"),
        "arms": {
            arm: _agent(catalog, workflow, agent, "builders")
            for arm, agent in bench["arms"].items()
        },
    }
    body = _manifest_body(bench, agents)
    return {**body, "hash": content_hash(body)}


def launch_bench(
    version: Mapping[str, Any], spec: Mapping[str, Any], catalog: Mapping[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """A new bench running ``version``'s cases with the arms ``spec`` names, its cases
    frozen and its manifest recorded; and warnings (an issue whose title has changed since
    the case was captured is the same issue number asking for something else)."""
    if catalog.get("repository") != version["repository"]:
        raise ConflictError(
            "Updraft benchmarks another repository than this suite version was captured on",
            detail={"suite": version["repository"], "updraft": catalog.get("repository")},
        )
    arms = spec.get("arms")
    if not isinstance(arms, Mapping) or not arms:
        raise BadRequestError("Name at least one arm: {name: agent}")
    bench = new_bench(spec, catalog)
    for name, agent in arms.items():
        bench = add_arm(bench, name, agent, catalog)
    cases = version["cases"]
    if len(bench["arms"]) * len(cases) * bench["trials"] > MAX_CELLS:
        raise BadRequestError(f"That would be more than {MAX_CELLS} jobs in one run")
    if any(case.get("hidden_tests") for case in cases) and not catalog.get("private"):
        raise BadRequestError(
            "Hidden tests need a private benchmark repository: Updraft refuses them otherwise"
        )
    bench["cases"] = [
        {
            "id": case["id"],
            "issue": case["issue"],
            "issue_title": case.get("issue_title"),
            "issue_fingerprint": case.get("issue_fingerprint"),
            "issue_body_sha256": case.get("issue_body_sha256"),
            "hidden_tests": case.get("hidden_tests"),
            "base_sha": case["base_sha"],
            "tags": list(case.get("tags") or []),
            "difficulty": case.get("difficulty"),
            **(
                {"validation": {**case["validation"], "state": "finished"}}
                if case.get("validation")
                else {}
            ),
        }
        for case in cases
    ]
    # Frozen from the start: nothing about how a case starts or is graded can change.
    bench["frozen_cases"] = sorted(case["id"] for case in cases)
    bench["suite"] = {
        "suite_id": version["suite_id"],
        "revision": version["revision"],
        "hash": version["hash"],
    }
    bench["manifest"] = experiment_manifest(bench, catalog)
    checked = task_check(bench, catalog)
    drift = checked["drift"]
    if drift:
        if spec.get("accept_issue_drift") is not True:
            raise _drift_error(drift, "launched")
        # Run anyway, on record: a run on other task text is never comparable.
        bench["issue_drift"] = drift
    # Task text that cannot be verified does not stop the run, but is kept on it: the run
    # is descriptive only (every dispatch adds what it could not verify).
    bench["task_unverified"] = checked["unchecked"]
    warnings = [_drift_text(d) for d in drift]
    if checked["unchecked"]:
        warnings.append(unverified_text(checked["unchecked"]))
    return bench, warnings


def task_check(bench: Mapping[str, Any], catalog: Mapping[str, Any]) -> dict[str, Any]:
    """Each case's issue -- the task Updraft gives an arm, live -- against what its case
    captured. ``drift``: the title, or a body digest both sides have, differs: another
    task under the same number. ``unchecked``: the task text cannot be verified (the
    catalog does not list the issue, does not show its body, or the case captured no
    body), with why. Only a case whose title and body digest both match is verified: a
    missing digest is never taken as matching."""
    listed = {issue.get("number"): issue for issue in catalog.get("issues") or []}
    drift: list[dict[str, Any]] = []
    unchecked: dict[str, str] = {}
    for case in bench["cases"]:
        entry = listed.get(case["issue"])
        captured_body = case.get("issue_body_sha256")
        if not case.get("issue_fingerprint"):
            unchecked[case["id"]] = "no issue fingerprint was captured"
            continue
        if entry is None:
            truncated = " (its issue list is truncated)" if catalog.get("issuesTruncated") else ""
            unchecked[case["id"]] = f"the catalog does not list issue #{case['issue']}{truncated}"
            continue
        title, body = catalog_issue(entry)
        if title != case.get("issue_title") or (body and captured_body and body != captured_body):
            drift.append(
                {
                    "case": case["id"],
                    "issue": case["issue"],
                    "captured_title": case.get("issue_title"),
                    "title": title,
                    "body_changed": title == case.get("issue_title"),
                    "fingerprint": issue_fingerprint(
                        bench["repository"], case["issue"], title, body
                    ),
                }
            )
        elif body is None:
            unchecked[case["id"]] = "the catalog does not show the issue's body"
        elif captured_body is None:
            unchecked[case["id"]] = "the case captured no body to compare"
    return {"drift": drift, "unchecked": unchecked}


def unverified_text(unverified: Mapping[str, str]) -> str:
    return (
        f"task text unverified for {len(unverified)} case(s) "
        f"({', '.join(sorted(unverified))}): the run is descriptive only and compares with "
        "no other run"
    )


def _drift_text(drift: Mapping[str, Any]) -> str:
    what = "its body was edited" if drift["body_changed"] else f"it is now {drift['title']!r}"
    return (
        f"{drift['case']}: issue #{drift['issue']} is not the task captured "
        f"({drift['captured_title']!r}): {what}"
    )


def _drift_error(drift: list[dict[str, Any]], verb: str) -> ConflictError:
    return ConflictError(
        "; ".join(_drift_text(d) for d in drift)
        + f". The run would not be {verb} on the tasks the suite version captured: make a new "
        "suite revision, or accept the drift (accept_issue_drift) to run it marked not "
        "comparable",
        detail={"issue_drift": drift},
    )


def check_issues(
    bench: dict[str, Any], catalog: Mapping[str, Any], *, accept: bool = False
) -> dict[str, Any]:
    """Before a run launched from a suite version is dispatched (or resumed): refuse when
    an issue has drifted since the drift already accepted, unless ``accept``; then the
    bench returned records it (save it), and the run is not comparable. A case whose task
    text this dispatch cannot verify is added to ``task_unverified`` (kept: a run once sent
    unverified text stays descriptive only). Returns ``bench`` itself when nothing is new."""
    if not bench.get("suite"):
        return bench
    checked = task_check(bench, catalog)
    known = {(d["case"], d["fingerprint"]) for d in bench.get("issue_drift") or []}
    new = [d for d in checked["drift"] if (d["case"], d["fingerprint"]) not in known]
    if new and not accept:
        raise _drift_error(new, "dispatched")
    recorded = dict(bench.get("task_unverified") or {})
    unverified = {**checked["unchecked"], **recorded}
    if not new and unverified == recorded:
        return bench
    return {
        **bench,
        "issue_drift": [*(bench.get("issue_drift") or []), *new],
        "task_unverified": unverified,
    }


def ensure_open(bench: Mapping[str, Any]) -> None:
    """Refuse to add to a run launched from a suite version: its plan is frozen."""
    suite = bench.get("suite")
    if suite:
        raise ConflictError(
            f"This run was launched from suite {suite['suite_id']}@{suite['revision']}; its "
            "experiment plan is frozen. Make a new suite revision and launch a new run",
            detail={"suite": suite},
        )


def check_manifest(bench: Mapping[str, Any]) -> None:
    """Refuse to dispatch a run launched from a suite version that no longer matches its
    manifest: what a resumed run sends must be what was planned."""
    manifest = bench.get("manifest")
    if not manifest:
        return
    body = {key: value for key, value in manifest.items() if key != "hash"}
    agents = {"judge": manifest.get("judge"), "arms": manifest.get("arms") or {}}
    same_arms = set(agents["arms"]) == set(bench["arms"]) and all(
        (agents["arms"][arm] or {}).get("name") == agent for arm, agent in bench["arms"].items()
    )
    same_judge = (manifest.get("judge") or {}).get("name") == bench.get("judge")
    if (
        content_hash(body) != manifest.get("hash")
        or not same_arms
        or not same_judge
        or body != _manifest_body(bench, agents)
    ):
        raise ConflictError(
            "This run no longer matches its frozen experiment manifest; it will not be "
            "dispatched. Launch a new run from the suite version",
            detail={"run_id": bench["run_id"], "manifest": manifest.get("hash")},
        )


def grading_identity(bench: Mapping[str, Any]) -> dict[str, Any] | None:
    """What decides how a run's results are graded, and its hash; ``None`` for a run not
    launched from a suite version."""
    manifest = bench.get("manifest")
    if not manifest:
        return None
    judge = manifest.get("judge")
    body = {
        "suite_hash": manifest["suite"]["hash"],
        "workflow": manifest["workflow"],
        "judge": None
        if judge is None
        else {key: judge.get(key) for key in ("name", "adapter", "model", "effort")},
        "rubric_version": manifest["rubric_version"],
    }
    return {**body, "hash": content_hash(body)}


def run_identity(bench: Mapping[str, Any]) -> dict[str, Any]:
    """A run as comparisons see it."""
    manifest = bench.get("manifest") or {}
    return {
        "run_id": bench["run_id"],
        "created_at": bench.get("created_at"),
        "suite": bench.get("suite"),
        "manifest_hash": manifest.get("hash"),
        "grading": grading_identity(bench),
        "arms": manifest.get("arms") or {arm: {"name": a} for arm, a in bench["arms"].items()},
        "config_version": bench.get("config_version"),
        "trials": bench.get("trials"),
        "issue_drift": list(bench.get("issue_drift") or []),
        "task_unverified": dict(bench.get("task_unverified") or {}),
    }


def comparability(benches: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Whether the runs can be compared: every one launched from a suite version, all with
    the first one's suite hash and grading identity. ``reasons`` says what differs."""
    runs = [run_identity(bench) for bench in benches]
    reasons: list[str] = []
    for run in runs:
        if run["grading"] is None:
            reasons.append(
                f"{run['run_id']} was not launched from a suite version: its cases and "
                "grading are not pinned, so it is descriptive only"
            )
        else:
            if run["issue_drift"]:
                cases = ", ".join(sorted({d["case"] for d in run["issue_drift"]}))
                reasons.append(
                    f"{run['run_id']} ran issues that changed since their cases were captured "
                    f"({cases}): its tasks are not the suite's"
                )
            if run["task_unverified"]:
                reasons.append(f"{run['run_id']}: {unverified_text(run['task_unverified'])}")
    pinned = [run for run in runs if run["grading"] is not None]
    if pinned:
        first = pinned[0]
        for run in pinned[1:]:
            if run["suite"]["hash"] != first["suite"]["hash"]:
                reasons.append(
                    f"{run['run_id']} ran other cases than {first['run_id']} "
                    f"(suite {run['suite']['suite_id']}@{run['suite']['revision']} vs "
                    f"{first['suite']['suite_id']}@{first['suite']['revision']})"
                )
                continue
            for key in ("workflow", "judge", "rubric_version"):
                if run["grading"][key] != first["grading"][key]:
                    reasons.append(
                        f"{run['run_id']} is graded with another {key.replace('_', ' ')} "
                        f"than {first['run_id']}"
                    )
    return {"comparable": not reasons and len(runs) >= 2, "reasons": reasons, "runs": runs}


def runs_of(store: BenchStore, digest: str) -> list[dict[str, Any]]:
    """The stored runs launched from a version with this hash (any suite id), newest first."""
    return [
        run_identity(bench)
        for bench in store.list()
        if (bench.get("suite") or {}).get("hash") == digest
    ]
