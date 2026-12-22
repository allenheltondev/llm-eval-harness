"""Recording grading evidence on the stack: what the ``record_bench_validation`` and
``record_bench_grades`` routes do, between the request and the stores.

Nothing here runs a test, fetches a repository or reads a test file. A validation or grade
arrives as evidence the grader (``nimbus bench validate`` / ``bench grade``, wherever it ran)
produced; it is held to the task's frozen fixture (:mod:`nimbus.agentjobs.fixtures`) and to
itself, and stored only if it holds together. Any mismatch is refused naming the field.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from nimbus.agentjobs import fixtures
from nimbus.agentjobs.benchmark import arm_of
from nimbus.agentjobs.grades import GradeStore, JobGrade
from nimbus.agentjobs.store import AgentJobStore
from nimbus.agentjobs.validations import ValidationStore, is_ok, parse_time, status_of
from nimbus.errors import BadRequestError, NotFoundError

#: The most grades one ``record_bench_grades`` request carries: each is a job read.
MAX_GRADES_PER_REQUEST = fixtures.MAX_GRADES_PER_REQUEST
MAX_JUSTIFICATION = 2000
#: Why a grade the stack made is not recorded: its task was validated anew meanwhile.
VALIDATION_CHANGED = "validation_changed"


def recorder(user: Mapping[str, Any] | None) -> str:
    """Who recorded it: the signed-in user (or MCP key's user), else this local server."""
    if not user:
        return "local"
    return str(user.get("cognito:username") or user.get("email") or user.get("sub") or "local")


def _refuse(message: str, problems: list[str], **detail: Any) -> BadRequestError:
    return BadRequestError(
        f"{message}: " + "; ".join(problems), detail={**detail, "problems": problems}
    )


def _task(tasks: list[Mapping[str, Any]], task_id: Any) -> Mapping[str, Any]:
    task = next((t for t in tasks if t.get("id") == task_id), None)
    if task is None:
        raise NotFoundError("No task with that id", detail={"task_id": task_id})
    return task


# --------------------------------------------------------------------------- #
# Validations
# --------------------------------------------------------------------------- #


def checked_evidence(
    *,
    repository: str,
    default_grading: Mapping[str, Any] | None,
    tasks: list[Mapping[str, Any]],
    body: Mapping[str, Any],
) -> fixtures.ValidationEvidence:
    """One task's validation evidence, refused unless it is of the task's fixture and holds
    together."""
    task_id = body.get("task_id")
    task = _task(tasks, task_id)
    expected = fixtures.identity(repository, task, default_grading)
    if expected is None:
        raise BadRequestError(
            f"Task {task_id} has no grading fixture: there is nothing to validate",
            detail={"task_id": task_id},
        )
    raw = body.get("evidence")
    if not isinstance(raw, Mapping):
        raise BadRequestError("evidence must be one task's `nimbus bench validate --json` entry")
    try:
        evidence = fixtures.ValidationEvidence.model_validate(raw)
    except ValidationError as exc:
        problems = [
            f"{'.'.join(str(p) for p in error['loc'])}: {error['msg']}" for error in exc.errors()
        ]
        raise _refuse("The evidence is not a validation record", problems) from exc
    problems = fixtures.validation_problems(evidence, expected)
    if evidence.task_id is not None and evidence.task_id != task_id:
        problems.append(f"task_id: the evidence is of {evidence.task_id!r}, not {task_id!r}")
    if parse_time(evidence.validated_at) is None:
        problems.append("validated_at: expected an ISO 8601 time")
    if evidence.started_at is not None and parse_time(evidence.started_at) is None:
        problems.append("started_at: expected an ISO 8601 time")
    if problems:
        raise _refuse(
            "The evidence does not match the task's fixture or itself", problems, task_id=task_id
        )
    return evidence


def record_validation(
    store: ValidationStore,
    *,
    repository: str,
    default_grading: Mapping[str, Any] | None,
    tasks: list[Mapping[str, Any]],
    body: Mapping[str, Any],
    recorded_by: str,
    recorded_for: Mapping[str, Any],
) -> dict[str, Any]:
    """Check one task's validation evidence against its fixture and store it.

    Never a stored fixture's: evidence is held to the files in the bucket, which only the
    broker of the run that read them can do (``validate_bench``)."""
    if _task(tasks, body.get("task_id")).get("stored_fixture"):
        raise BadRequestError(
            f"Task {body.get('task_id')} has a stored fixture, which only validate_bench "
            "validates: its evidence cannot be recorded by hand",
            detail={"task_id": body.get("task_id")},
        )
    evidence = checked_evidence(
        repository=repository, default_grading=default_grading, tasks=tasks, body=body
    )
    task_id = body.get("task_id")
    stored = store.record(
        evidence,
        recorded_by=recorded_by,
        recorded_for={**recorded_for, "task_id": task_id},
    )
    return {
        **recorded_for,
        "task_id": task_id,
        "outcome": stored["outcome"],
        "validation": status_of(stored["current"], evidence.key),
        "record": stored["record"],
    }


def task_statuses(
    store: ValidationStore,
    repository: str,
    tasks: list[Mapping[str, Any]],
    default_grading: Mapping[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    """Each graded task's validation status, by task id (ungraded tasks left out)."""
    keys = {
        task["id"]: key
        for task in tasks
        if (key := fixtures.validation_key(repository, task, default_grading)) is not None
    }
    current = store.current_many(keys.values())
    return {task_id: status_of(current.get(key), key) for task_id, key in keys.items()}


# --------------------------------------------------------------------------- #
# Grades
# --------------------------------------------------------------------------- #


class Cell(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(max_length=64)
    team: str = Field(max_length=64)
    trial: int = Field(ge=1)


class GradeEntry(JobGrade):
    """One job's grade in ``nimbus bench grade``'s shape, optionally naming its cell."""

    cell: Cell | None = None


class GradesBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    grades: list[GradeEntry] = Field(min_length=1, max_length=MAX_GRADES_PER_REQUEST)
    regrade: bool = False
    justification: str | None = Field(default=None, max_length=MAX_JUSTIFICATION)


def grading_definitions(
    benchmark_id: str,
    bench: Mapping[str, Any] | None,
    grades: GradeStore,
    validations: ValidationStore,
) -> dict[str, dict[str, Any]]:
    """What each graded task's grades are held to, by task id: ``{validation, sha,
    expected_total, source, validated}``.

    A stored bench's graded task is held to its frozen fixture, and is gradable only with an
    ``ok`` validation of it on record here (``source`` ``fixture``). Any other task -- of a
    benchmark run by ``nimbus bench run`` from a suite file -- is held to the definition the
    CLI recorded for it (``PUT .../grading``, ``source`` ``recorded``): the stack has no
    fixture of it, and its validation evidence stays with the grader.

    ``tests_digest`` is the test cases the validation saw pass on the reference (the
    current ok record's, or the one the CLI recorded): a passing grade must have run
    exactly those. The report reads the same definitions (``validated`` false holds a
    task's grades out of the ranking)."""
    found: dict[str, dict[str, Any]] = {}
    for task_id, recorded in grades.expected(benchmark_id).items():
        found[task_id] = {
            "validation": recorded.get("validation"),
            "sha": recorded.get("sha"),
            "expected_total": recorded.get("expected_total"),
            "tests_digest": recorded.get("tests_digest"),
            "source": "recorded",
            "validated": True,
        }
    if bench is not None:
        keys: dict[str, tuple[str, Mapping[str, Any]]] = {}
        for task in bench["tasks"]:
            key = fixtures.validation_key(bench["repository"], task, bench.get("grading"))
            if key is not None:
                keys[task["id"]] = (key, task)
        current = validations.current_many(key for key, _ in keys.values())
        for task_id, (key, task) in keys.items():
            record = current.get(key)
            found[task_id] = {
                "validation": key,
                "sha": fixtures.hidden_sha(task),
                "expected_total": task["hidden_tests"]["expected_total"],
                "tests_digest": record.get("tests_digest") if is_ok(record) else None,
                "source": "fixture",
                "validated": is_ok(record),
            }
    return found


def record_grades(
    *,
    benchmark_id: str,
    bench: Mapping[str, Any] | None,
    body: GradesBody,
    jobs: AgentJobStore,
    grades: GradeStore,
    validations: ValidationStore,
    recorded_by: str,
    by_stack: bool = False,
    replaces: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """The one way a grade is written, whichever route it came by (``record_bench_grades``
    or ``nimbus bench grade``): check every grade of a batch against its job and the
    definition its task is held to (:func:`grading_definitions`), then record them
    (:meth:`GradeStore.record`: idempotent, a different grade of the same head and
    validation only as a justified regrade, history kept, errors kept aside). A batch with
    any grade that does not hold together is refused whole, each problem named by job and
    field. ``by_stack``: they come from the stack's own runs (``grade_bench``), the only ones
    that read a stored fixture; anyone else's grade by one is refused. A run is of
    one validation and its test cases, so a grade of any status is ``refused`` alone, without
    the rest of the batch, once another has taken its place. ``replaces`` is the grade each
    job's regrade was chosen for, the only one it replaces."""
    if body.regrade and not (body.justification or "").strip():
        raise BadRequestError("regrade needs a written justification, stored with the grade")
    definitions = grading_definitions(benchmark_id, bench, grades, validations)
    stored = {task["id"] for task in (bench or {}).get("tasks", []) if task.get("stored_fixture")}
    problems: list[str] = []
    seen: set[str] = set()
    superseded: set[str] = set()
    for entry in body.grades:
        where = f"grades[{entry.job}]"
        if entry.job in seen:
            problems.append(f"{where}: the job appears twice in one batch")
            continue
        seen.add(entry.job)
        job = jobs.get(entry.job)
        if job is None:
            problems.append(f"{where}.job: no such job on this stack")
            continue
        tags = job.get("tags") or {}
        if tags.get("benchmark_id") != benchmark_id:
            problems.append(
                f"{where}.job: the job belongs to benchmark {tags.get('benchmark_id')!r}, "
                f"not {benchmark_id!r}"
            )
            continue
        task_id, team, trial = tags.get("task_id"), arm_of(job), tags.get("trial") or 1
        if entry.cell is not None:
            for field, given, actual in (
                ("task_id", entry.cell.task_id, task_id),
                ("team", entry.cell.team, team),
                ("trial", entry.cell.trial, trial),
            ):
                if given != actual:
                    problems.append(f"{where}.cell.{field}: {given!r}; the job's is {actual!r}")
        definition = definitions.get(str(task_id))
        if definition is None:
            problems.append(
                f"{where}: task {task_id!r} has no grading fixture on this bench and no "
                "grading definition on record (nimbus bench grade records one first)"
            )
            continue
        if task_id in stored and not by_stack:
            problems.append(
                f"{where}: task {task_id} has a stored fixture, which only grade_bench grades by"
            )
            continue
        if by_stack and not (
            definition["validated"]
            and entry.hidden_tests.validation == definition["validation"]
            and entry.hidden_tests.tests_digest == definition.get("tests_digest")
        ):
            superseded.add(entry.job)
            continue
        if not definition["validated"]:
            problems.append(
                f"{where}.hidden_tests.validation: task {task_id} has no ok validation of its "
                "current fixture on record; record_bench_validation first"
            )
        grade = entry.hidden_tests.model_dump(exclude_none=True)
        if not grade.get("graded_by"):
            problems.append(f"{where}.hidden_tests.graded_by: name who ran the grader")
        if parse_time(grade.get("graded_at")) is None:
            problems.append(f"{where}.hidden_tests.graded_at: expected an ISO 8601 time")
        if grade["status"] == "error":
            continue  # an attempt: kept aside, never a grade
        pr = job.get("pr") or {}
        problems += [
            f"{where}.hidden_tests.{problem}"
            for problem in fixtures.grade_problems(
                grade,
                expected_total=definition["expected_total"],
                tests_digest=definition.get("tests_digest"),
                validation=definition["validation"],
                sha=definition["sha"],
                head_sha=pr.get("head_sha"),
                pull_request=pr.get("number"),
            )
        ]
    if problems:
        raise _refuse("Nothing was recorded", problems, benchmark_id=benchmark_id)
    results = [
        grades.record(
            benchmark_id,
            JobGrade(job=entry.job, hidden_tests=entry.hidden_tests),
            recorded_by=recorded_by,
            regrade=body.regrade,
            justification=body.justification,
            replaces=(replaces or {}).get(entry.job),
        )
        for entry in body.grades
        if entry.job not in superseded
    ]
    results += [
        {"job": job, "outcome": "refused", "reason": VALIDATION_CHANGED}
        for job in sorted(superseded)
    ]
    counts: dict[str, int] = {}
    for result in results:
        counts[result["outcome"]] = counts.get(result["outcome"], 0) + 1
    return {
        "benchmark_id": benchmark_id,
        "recorded": counts.get("recorded", 0) + counts.get("regraded", 0),
        "counts": counts,
        "results": results,
    }
