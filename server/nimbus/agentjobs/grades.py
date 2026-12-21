"""Grades: what Nimbus itself measured of a benchmark job, stored beside the bench.

A job's item holds Updraft's ``Job Finished`` event and is rewritten whenever the event
is redelivered, so a grade is never kept on it. Each grade is its own item::

    pk  BENCHMARK#{benchmark_id}   sk  GRADE#{stack}#{jobId}

One query reads a benchmark's grades; :func:`attach` puts each on its job (``grade``) for
the report to read. Only ``nimbus bench grade`` writes them
(``PUT /agent-jobs/benchmarks/{id}/grades``).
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

    def of(self, benchmark_id: str) -> dict[str, dict[str, Any]]:
        """The benchmark's grades, by job id."""
        found: dict[str, dict[str, Any]] = {}
        condition = Key("pk").eq(bench_key(benchmark_id)) & Key("sk").begins_with(GRADE_PREFIX)
        start: dict[str, Any] | None = None
        while True:
            query: dict[str, Any] = {"KeyConditionExpression": condition}
            if start is not None:
                query["ExclusiveStartKey"] = start
            response = self._table.query(**query)
            for item in response.get("Items") or []:
                grade = ddb_items.parse_json(item.get("grade"), default=None)
                if isinstance(grade, dict):
                    found[str(item["sk"])[len(GRADE_PREFIX) :]] = grade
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
