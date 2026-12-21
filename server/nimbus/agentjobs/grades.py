"""Grades: what Nimbus itself measured of a benchmark job, stored beside the bench.

A job's item holds Updraft's ``Job Finished`` event and is rewritten whenever the event
is redelivered, so a grade is never kept on it. Each grade is its own item::

    pk  BENCHMARK#{benchmark_id}   sk  GRADE#{stack}#{jobId}

One query reads a benchmark's grades; :func:`attach` puts each on its job (``grade``) for
the report to read. Only ``nimbus bench grade`` writes them
(``PUT /agent-jobs/benchmarks/{id}/grades``).

A grade is only comparable with another made under the same grading definition. So the
benchmark also records, per task, that its jobs need a hidden-test grade and the
validation they are all held to (``sk GRADING#{task_id}``, one item a task; ``PUT
.../grading``, written when the benchmark is dispatched and whenever it is graded). The
report reads it to make the hidden tests the metric from the first job on, and to leave
out a grade made under any other definition. It holds no part of the hidden tests.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from boto3.dynamodb.conditions import Key
from pydantic import BaseModel, ConfigDict, Field

from nimbus.agentjobs.benches import bench_key
from nimbus.agentjobs.hidden_tests import HiddenTestsGrade
from nimbus.store import ddb_items

GRADE_PREFIX = "GRADE#"
#: One item per graded task: ``GRADING#{task_id}``.
GRADING_PREFIX = "GRADING#"
TASK_ID = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"
#: The most tasks one benchmark holds.
MAX_GRADED_TASKS = 500
#: The most grades one request records: a benchmark's cells.
MAX_GRADES = 8000


class JobGrade(BaseModel):
    """One job's grade: its ``{stack}#{jobId}`` id and its hidden-test result."""

    model_config = ConfigDict(extra="forbid")

    job: str = Field(min_length=3, max_length=512, pattern=r"^[^#]+#.+$")
    hidden_tests: HiddenTestsGrade


class GradesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    grades: list[JobGrade] = Field(min_length=1, max_length=MAX_GRADES)


class TaskGrading(BaseModel):
    """One task's grading: the validation every job of it is held to."""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(pattern=TASK_ID)
    validation: str = Field(pattern=r"^[0-9a-f]{64}$")
    #: The hidden tests' frozen commit, for the record.
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")


class GradingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tasks: list[TaskGrading] = Field(min_length=1, max_length=MAX_GRADED_TASKS)


class GradeStore:
    """A benchmark's grades on the shared table."""

    def __init__(self, table: Any) -> None:
        self._table = table

    def put(self, benchmark_id: str, grades: Iterable[JobGrade]) -> int:
        """Record (or replace) each job's grade. Returns how many."""
        count = 0
        for grade in grades:
            self._table.put_item(
                Item={
                    "pk": bench_key(benchmark_id),
                    "sk": GRADE_PREFIX + grade.job,
                    "grade": ddb_items.dump_json(
                        {"hidden_tests": grade.hidden_tests.model_dump(exclude_none=True)}
                    ),
                }
            )
            count += 1
        return count

    def expect(self, benchmark_id: str, tasks: Iterable[TaskGrading]) -> dict[str, dict[str, Any]]:
        """Record each named task's grading, replacing an earlier one of that task: its
        grades made under another validation then count as stale. Returns every task's.

        One item per task, so two gradings of different tasks at once (``bench grade
        --task a`` beside ``--task b``) cannot overwrite each other."""
        for task in tasks:
            self._table.put_item(
                Item={
                    "pk": bench_key(benchmark_id),
                    "sk": GRADING_PREFIX + task.task_id,
                    "grading": ddb_items.dump_json(
                        {"validation": task.validation, "sha": task.sha}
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
        condition = Key("pk").eq(bench_key(benchmark_id)) & Key("sk").begins_with(prefix)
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
