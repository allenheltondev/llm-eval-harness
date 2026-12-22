"""Grades: what Nimbus itself measured of a benchmark job, stored beside the bench.

A job's item holds Updraft's ``Job Finished`` event and is rewritten whenever the event
is redelivered, so a grade is never kept on it. Each grade is its own item::

    pk  BENCHMARK#{benchmark_id}   sk  GRADE#{stack}#{jobId}

One query reads a benchmark's grades; :func:`attach` puts each on its job (``grade``) for
the report to read. They are written one way only, :meth:`GradeStore.record`, whichever
route a grade came by (``nimbus bench grade``'s ``PUT /agent-jobs/benchmarks/{id}/grades``
or ``record_bench_grades``' ``POST /benches/{id}/grades``), behind the same checks
(:func:`nimbus.agentjobs.evidence.record_grades`).

A grade is only comparable with another made under the same grading definition. So the
benchmark also records, per task, that its jobs need a hidden-test grade and the
validation they are all held to (``sk GRADING#{task_id}``, one item a task; ``PUT
.../grading``, written when the benchmark is dispatched and whenever it is graded). The
report reads it to make the hidden tests the metric from the first job on, and to leave
out a grade made under any other definition. It holds no part of the hidden tests.

A grade of the same head under the same validation is recorded once (sending it again
returns it); a *different* grade of them is refused unless it is a regrade with a written
justification; every grade written is also kept in the job's history
(``GRADEHIST#{job}#...``), the justification with the grade it superseded. A grader
``error`` is not a grade: it is kept as an attempt (``GRADEATTEMPT#{job}#...``) and the job
stays ungraded and gradable. Nothing replaces a grade any other way.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError
from pydantic import BaseModel, ConfigDict, Field

from nimbus.agentjobs.benches import bench_key
from nimbus.agentjobs.fixtures import grade_signature
from nimbus.agentjobs.hidden_tests import HiddenTestsGrade
from nimbus.store import ddb_items
from nimbus.tenants import DEFAULT_TENANT

GRADE_PREFIX = "GRADE#"
#: Every grade ``record`` wrote, and every grader error it was sent: never read as grades.
HISTORY_PREFIX = "GRADEHIST#"
ATTEMPT_PREFIX = "GRADEATTEMPT#"
#: One item per graded task: ``GRADING#{task_id}``.
GRADING_PREFIX = "GRADING#"
TASK_ID = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"
#: The most tasks one benchmark holds.
MAX_GRADED_TASKS = 500


class JobGrade(BaseModel):
    """One job's grade: its ``{stack}#{jobId}`` id and its hidden-test result."""

    model_config = ConfigDict(extra="forbid")

    job: str = Field(min_length=3, max_length=512, pattern=r"^[^#]+#.+$")
    hidden_tests: HiddenTestsGrade


class TaskGrading(BaseModel):
    """One task's grading: the validation every job of it is held to."""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(pattern=TASK_ID)
    validation: str = Field(pattern=r"^[0-9a-f]{64}$")
    #: The hidden tests' frozen commit, for the record.
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    #: How many test cases a pass holds: what a grade's counts are checked against.
    expected_total: int | None = Field(default=None, ge=1)
    #: The test cases the validation saw pass on the reference: a pass must run exactly
    #: these, not merely as many.
    tests_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class GradingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tasks: list[TaskGrading] = Field(min_length=1, max_length=MAX_GRADED_TASKS)


def stale_pass(grade: Mapping[str, Any], digest: str | None) -> bool:
    """Whether a grade is a pass of other test cases than ``digest``, those its fixture's
    validation names, which the report does not count either (:mod:`.benchmark`)."""
    return bool(digest) and grade.get("status") == "passed" and grade.get("tests_digest") != digest


class GradeStore:
    """The grades of one tenant's benchmarks on the shared table."""

    def __init__(self, table: Any, *, tenant: str = DEFAULT_TENANT) -> None:
        self._table = table
        self.tenant = tenant

    def current(self, benchmark_id: str, job: str) -> tuple[dict[str, Any] | None, str | None]:
        """A job's stored grade (its ``hidden_tests``) and the raw item value, for a
        conditional write."""
        item = self._table.get_item(
            Key={"pk": bench_key(benchmark_id, self.tenant), "sk": GRADE_PREFIX + job},
            ConsistentRead=True,
        ).get("Item")
        if not item:
            return None, None
        value = ddb_items.parse_json(item.get("grade"), default=None)
        grade = value.get("hidden_tests") if isinstance(value, dict) else None
        return (grade if isinstance(grade, dict) else None), item.get("grade")

    def record(
        self,
        benchmark_id: str,
        grade: JobGrade,
        *,
        recorded_by: str,
        regrade: bool = False,
        justification: str | None = None,
        stale_only: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Record one checked job grade (module docstring). Returns ``{job, outcome,
        hidden_tests}``: ``outcome`` is ``recorded``, ``unchanged``, ``regraded``,
        ``attempt`` (a grader error, kept aside) or ``refused`` (with ``reason``).

        ``stale_only``: a regrade replaces only a :func:`stale_pass` of other test cases than
        the new grade's. Told from the grade the write is conditional on, so one recorded since
        the caller looked is kept, and answered as ``unchanged``."""
        at = (now or datetime.now(UTC)).isoformat()
        new = grade.hidden_tests.model_dump(exclude_none=True)
        signature = hashlib.sha256(
            json.dumps(grade_signature(new), default=str).encode()
        ).hexdigest()[:16]
        if new["status"] == "error":
            self._table.put_item(
                Item={
                    "pk": bench_key(benchmark_id, self.tenant),
                    "sk": f"{ATTEMPT_PREFIX}{grade.job}#{at}#{signature}",
                    "attempt": ddb_items.dump_json(
                        {"hidden_tests": new, "recorded_at": at, "recorded_by": recorded_by}
                    ),
                }
            )
            return {"job": grade.job, "outcome": "attempt", "hidden_tests": new}
        current, raw = self.current(benchmark_id, grade.job)
        same_identity = (
            current is not None
            and current.get("status") != "error"
            and current.get("head_sha") == new.get("head_sha")
            and current.get("validation") == new.get("validation")
        )
        superseded = None
        if same_identity:
            assert current is not None
            if grade_signature(current) == grade_signature(new):
                return {"job": grade.job, "outcome": "unchanged", "hidden_tests": current}
            if not regrade:
                return {
                    "job": grade.job,
                    "outcome": "refused",
                    "reason": "a different grade of this head under this validation is on "
                    "record; to replace it, send regrade: true with a justification",
                    "hidden_tests": current,
                }
            if stale_only and not stale_pass(current, new.get("tests_digest")):
                return {"job": grade.job, "outcome": "unchanged", "hidden_tests": current}
            superseded = current
        entry: dict[str, Any] = {
            "hidden_tests": new,
            "recorded_at": at,
            "recorded_by": recorded_by,
        }
        if superseded is not None:
            entry["regrade"] = {"justification": justification, "supersedes": superseded}
        try:
            self._table.put_item(
                Item={
                    "pk": bench_key(benchmark_id, self.tenant),
                    "sk": GRADE_PREFIX + grade.job,
                    "grade": ddb_items.dump_json({"hidden_tests": new}),
                    "recorded": ddb_items.dump_json(entry),
                },
                ConditionExpression=Attr("grade").eq(raw) if raw else Attr("pk").not_exists(),
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            return {
                "job": grade.job,
                "outcome": "refused",
                "reason": "the job's grade changed while this one was recorded; send it again",
                "hidden_tests": self.current(benchmark_id, grade.job)[0],
            }
        self._table.put_item(
            Item={
                "pk": bench_key(benchmark_id, self.tenant),
                "sk": f"{HISTORY_PREFIX}{grade.job}#{at}#{signature}",
                "entry": ddb_items.dump_json(entry),
            }
        )
        return {
            "job": grade.job,
            "outcome": "regraded" if superseded is not None else "recorded",
            "hidden_tests": new,
        }

    def history(self, benchmark_id: str, job: str) -> list[dict[str, Any]]:
        """Every grade ``record`` wrote for a job, oldest first, and its grader errors."""
        found: list[dict[str, Any]] = []
        for prefix, field, kind in (
            (HISTORY_PREFIX, "entry", "grade"),
            (ATTEMPT_PREFIX, "attempt", "attempt"),
        ):
            condition = Key("pk").eq(bench_key(benchmark_id, self.tenant)) & Key("sk").begins_with(
                f"{prefix}{job}#"
            )
            start: dict[str, Any] | None = None
            while True:
                query: dict[str, Any] = {"KeyConditionExpression": condition}
                if start is not None:
                    query["ExclusiveStartKey"] = start
                response = self._table.query(**query)
                for item in response.get("Items") or []:
                    value = ddb_items.parse_json(item.get(field), default=None)
                    if isinstance(value, dict):
                        found.append({"kind": kind, **value})
                start = response.get("LastEvaluatedKey")
                if not start:
                    break
        return sorted(found, key=lambda e: str(e.get("recorded_at")))

    def expect(self, benchmark_id: str, tasks: Iterable[TaskGrading]) -> dict[str, dict[str, Any]]:
        """Record each named task's grading, replacing an earlier one of that task: its
        grades made under another validation then count as stale. Returns every task's.

        One item per task, so two gradings of different tasks at once (``bench grade
        --task a`` beside ``--task b``) cannot overwrite each other."""
        for task in tasks:
            self._table.put_item(
                Item={
                    "pk": bench_key(benchmark_id, self.tenant),
                    "sk": GRADING_PREFIX + task.task_id,
                    "grading": ddb_items.dump_json(
                        {
                            "validation": task.validation,
                            "sha": task.sha,
                            **task.model_dump(
                                include={"expected_total", "tests_digest"}, exclude_none=True
                            ),
                        }
                    ),
                }
            )
        return self.expected(benchmark_id)

    def expected(self, benchmark_id: str) -> dict[str, dict[str, Any]]:
        """Each graded task's ``{validation, sha}``, by task id; empty for a benchmark
        that recorded none (one with no hidden tests, or from before they were recorded)."""
        return self._read(benchmark_id, GRADING_PREFIX, ConsistentRead=True)

    def of(self, benchmark_id: str) -> dict[str, dict[str, Any]]:
        """The benchmark's grades, by job id."""
        return self._read(benchmark_id, GRADE_PREFIX)

    def _read(self, benchmark_id: str, prefix: str, **options: Any) -> dict[str, dict[str, Any]]:
        """Every item of the benchmark under ``prefix``, by the rest of its sort key."""
        found: dict[str, dict[str, Any]] = {}
        condition = Key("pk").eq(bench_key(benchmark_id, self.tenant)) & Key("sk").begins_with(
            prefix
        )
        start: dict[str, Any] | None = None
        while True:
            query: dict[str, Any] = {"KeyConditionExpression": condition, **options}
            if start is not None:
                query["ExclusiveStartKey"] = start
            response = self._table.query(**query)
            for item in response.get("Items") or []:
                value = ddb_items.parse_json(item.get("grade") or item.get("grading"), default=None)
                if isinstance(value, dict):
                    found[str(item["sk"])[len(prefix) :]] = value
            start = response.get("LastEvaluatedKey")
            if not start:
                return found


def attach(
    jobs: Iterable[Mapping[str, Any]], grades: Mapping[str, Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """The jobs, each with its grade (``grade``) when one is stored."""
    return [
        {**job, "grade": dict(grades[job["id"]])} if job.get("id") in grades else dict(job)
        for job in jobs
    ]
