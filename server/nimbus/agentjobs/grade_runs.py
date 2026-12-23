"""Grades the stack makes itself: ``grade_bench``, without a CLI or docker of one's own.

Each finished job of a stored bench whose task has a validated grading fixture is graded on a
MicroVM of its own, as a validation is run (:mod:`.validation_runs`): the same run item, the
same broker, the same sandbox, with :func:`nimbus.cli.bench_grading.grade_head` in it, which is
what the gates run.

A run is of one job's head under one validation, so its key is a digest of those, and the same
job is never graded twice at once. What its machine found waits in the run's outcome until a
call here records it, by the one way grades are recorded
(:func:`nimbus.agentjobs.evidence.record_grades`): the broker has no access to grades.

A job that left no pull request has nothing to run, and is graded ``not-run`` at once.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from nimbus.agentjobs import fixtures
from nimbus.agentjobs.evidence import VALIDATION_CHANGED
from nimbus.agentjobs.grades import stale_pass
from nimbus.agentjobs.hidden_tests import HiddenTestsGrade
from nimbus.agentjobs.validation_runs import (
    ACTIVE,
    MAX_STARTS,
    RUNNER,
    RunStore,
    Starter,
    ValidatorUnavailableError,
    failed_outcome,
    hand_over,
    new_run,
    sandbox_problem,
    settled,
)
from nimbus.agentjobs.validations import ValidationStore
from nimbus.errors import BadRequestError, NotFoundError

GRADED_BY = "nimbus grade_bench"
#: Why a ``not-run`` grade is one: the job is done and left nothing to grade. It counts as
#: hidden tests not passed.
NO_SUBMISSION = "no_submission"
GRADED = ("passed", "failed", "not-run")
#: How many jobs without a grade one call looks into, and how many jobs it lists.
MAX_LOOKED_INTO = 500
#: Records checked grades, ``[{"job", "hidden_tests"}]``, each to its result; with why, when
#: each replaces the one on record it names (``replaces``).
Record = Callable[[list[dict[str, Any]], str | None], list[dict[str, Any]]]


def run_key(benchmark_id: str, job: str, head_sha: str, definition: Mapping[str, Any]) -> str:
    """The key of a job's grading run: another head, validation or set of test cases is
    another run."""
    named = {
        "grade": job,
        "benchmark_id": benchmark_id,
        "head_sha": head_sha,
        "validation": definition["validation"],
        "tests_digest": definition["tests_digest"],
    }
    return hashlib.sha256(json.dumps(named, sort_keys=True).encode()).hexdigest()


def _current(grade: Mapping[str, Any] | None, head: str | None, validation: str) -> bool:
    return (
        grade is not None
        and grade.get("validation") == validation
        and grade.get("head_sha") == head
        and grade.get("status") in GRADED
    )


def request_grades(
    bench: Mapping[str, Any],
    *,
    task_id: str | None,
    rerun: bool,
    regrade_reason: str | None = None,
    after: str | None = None,
    jobs: Iterable[Mapping[str, Any]],
    grades: Mapping[str, Mapping[str, Any]],
    definitions: Mapping[str, Mapping[str, Any]],
    validations: ValidationStore,
    runs: RunStore,
    starter: Starter | None,
    record: Record,
    requested_by: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Each finished job's grade, its grading started where there is none.

    ``jobs`` are all of the benchmark's, oldest first. A job with a grade of its head under its
    task's current validation is answered from it. One whose grading ended is recorded now; one
    whose grading failed is answered with that failure until ``rerun`` starts it over.

    A grade on record is replaced only when it is stale (:func:`.grades.stale_pass`), still so
    when the new one is written, and ``regrade_reason`` says why; the reason is kept by the run,
    and stored with the new grade.

    One call looks into :data:`MAX_LOOKED_INTO` jobs with no grade, from the one that follows
    ``after``. The others are counted ``not_looked_into`` and ``next_after`` is where to go on;
    graded ones take no room, so the same call again gets further by itself unless failures
    fill it. ``counts`` and ``all_graded`` are of every job, always."""
    now = now or datetime.now(UTC)
    tasks = {
        task["id"]: task
        for task in bench["tasks"]
        if fixtures.graded(task) and task_id in (None, task["id"])
    }
    if task_id is not None and not any(task["id"] == task_id for task in bench["tasks"]):
        raise NotFoundError("No task with that id", detail={"task_id": task_id})
    if not tasks:
        raise BadRequestError("There is no task with hidden tests here: nothing to grade by")
    benchmark_id = bench["benchmark_id"]
    views: dict[str, dict[str, Any]] = {}
    to_record: list[dict[str, Any]] = []
    #: Of a stale grade, by why it is replaced.
    to_replace: dict[str, list[dict[str, Any]]] = {}
    waiting: list[tuple[str, Mapping[str, Any], str, dict[str, Any] | None]] = []
    mine_of = [job for job in jobs if (job.get("tags") or {}).get("task_id") in tasks]
    places = {job["id"]: place for place, job in enumerate(mine_of)}
    if after is not None and after not in places:
        raise BadRequestError("after is not a job of these tasks", detail={"after": after})
    start = places[after] + 1 if after is not None else 0
    looked, last, left = 0, None, 0
    for place, job in enumerate(mine_of):
        tags = job["tags"]
        name = tags["task_id"]
        ref, definition, pr = job["id"], definitions[name], job.get("pr") or {}
        head = pr.get("head_sha")
        view = views[ref] = {
            "job": ref,
            "task_id": name,
            "trial": tags.get("trial") or 1,
            **({"head_sha": head} if head else {}),
        }
        stored = (grades.get(ref) or {}).get("hidden_tests")
        if definition["validated"] and _current(stored, head, definition["validation"]):
            assert stored is not None
            view["grade"] = dict(stored)
            if not stale_pass(stored, definition["tests_digest"]):
                view["state"] = "graded"
                continue
            view["stale_because"] = "tests_digest"
        if place < start or looked == MAX_LOOKED_INTO:
            view["state"] = "not_looked_into"
            left += place >= start
            continue
        looked, last = looked + 1, ref
        # Before anything that could record a grade: what it has is kept, and nothing is added.
        if fixtures.retired(tasks[name]):
            view.update(state="failed", error=fixtures.FIXTURE_RETIRED)
            continue
        if not definition["validated"]:
            view["state"] = "not_validated"
            continue
        if not head:
            if pr.get("number"):
                # Its final commit is not known, and the branch may have moved since.
                view.update(state="failed", error="head_unknown")
            else:
                grade = _grade(
                    {"status": "not-run", "reason": NO_SUBMISSION}, None, definition, now
                )
                to_record.append({"job": ref, "hidden_tests": grade})
            continue
        key = run_key(benchmark_id, ref, head, definition)
        run = settled(runs.get(key), runs, starter, now, rerun)
        waiting.append((key, job, name, run))

    started = 0
    for key, job, name, run in sorted(
        waiting, key=lambda each: (each[3] or {}).get("requested_at", "")
    ):
        ref, task, definition, view = job["id"], tasks[name], definitions[name], views[job["id"]]
        outcome = (run or {}).get("outcome") or {}
        stale = "stale_because" in view
        reason = ((run or {}).get("regrade_reason") or regrade_reason) if stale else None
        if run is not None and run["state"] in ACTIVE:
            _show(view, run)
            continue
        if stale and not reason:
            view["state"] = "stale"
            continue
        if outcome.get("ok"):
            entry = {"job": ref, "hidden_tests": outcome["grade"]}
            if stale:
                entry["replaces"] = view["grade"]
            (to_replace.setdefault(reason, []) if reason else to_record).append(entry)
            continue
        if run is not None and not rerun:
            _show(view, run)
            continue
        grading = fixtures.effective_grading(task, bench.get("grading"))
        refused = sandbox_problem(fixtures.sandbox_of(grading))
        if refused:
            view.update(state="failed", error=refused)
            continue
        if starter is None:
            raise ValidatorUnavailableError(
                "This server has no machine to grade jobs on. A stack deployed with make "
                "deploy-backend has one"
            )
        if started == MAX_STARTS:
            view["state"] = "not_started"
            continue
        token = secrets.token_urlsafe(32)
        evidence = validations.current(definition["validation"]) or {}
        mine = {
            **new_run(bench, task, key, requested_by, now, starter.host, token),
            "kind": "grade",
            "job": ref,
            "validation": definition["validation"],
            "expected_total": definition["expected_total"],
            "tests_digest": definition["tests_digest"],
            "files": (evidence.get("identity") or {}).get("files"),
            "head_sha": view["head_sha"],
            "pull_request": (job.get("pr") or {}).get("number"),
            **({"regrade_reason": reason} if reason else {}),
        }
        seen = run["run_id"] if run else None

        def claim(
            current: dict[str, Any] | None,
            mine: dict[str, Any] = mine,
            seen: str | None = seen,
        ) -> dict[str, Any] | None:
            # Another call that got here first is the one whose run stands.
            return mine if (current or {}).get("run_id") == seen else None

        stored_run, claimed = runs.change(key, claim)
        if claimed:
            started += 1
            stored_run = hand_over(mine, runs, starter, now, token)
        assert stored_run is not None
        _show(view, stored_run)

    results = record(to_record, None) if to_record else []
    for reason, entries in to_replace.items():
        results += record(entries, reason)
    for result in results:
        view = views[result["job"]]
        if result["outcome"] == "refused":
            changed = result.get("reason") == VALIDATION_CHANGED
            view.update(
                state="failed", error=VALIDATION_CHANGED if changed else "grade_not_recorded"
            )
        else:
            view.update(state="graded", grade=result["hidden_tests"])
            view.pop("stale_because", None)
    counts: dict[str, int] = {}
    for view in views.values():
        counts[view["state"]] = counts.get(view["state"], 0) + 1
    # What this call looked into comes first; every job is in the counts.
    listed = sorted(
        (view for view in views.values() if view["state"] != "not_looked_into"),
        key=lambda view: view["state"] == "graded",
    )[:MAX_LOOKED_INTO]
    return {
        "benchmark_id": benchmark_id,
        "all_graded": bool(views) and counts.get("graded", 0) == len(views),
        "counts": counts,
        "jobs": listed,
        **({"jobs_not_listed": len(views) - len(listed)} if len(views) > len(listed) else {}),
        **({"next_after": last} if left else {}),
    }


def _show(view: dict[str, Any], run: Mapping[str, Any]) -> None:
    outcome = run.get("outcome") or {}
    if run["state"] in ACTIVE or outcome.get("ok"):
        # A grade that landed while this call was at work is recorded by the next.
        view["state"] = run["state"] if run["state"] in ACTIVE else "running"
    else:
        view.update(state="failed", error=outcome.get("error"))
    for field in ("run_id", "requested_at", "started_at", "finished_at"):
        if run.get(field):
            view[field] = run[field]


# --------------------------------------------------------------------------- #
# What a machine reported
# --------------------------------------------------------------------------- #


def _grade(
    found: Mapping[str, Any], head: str | None, definition: Mapping[str, Any], now: datetime
) -> dict[str, Any]:
    fields = ("status", "reason", "passed", "failed", "errored", "total", "duration_ms")
    return {
        **{field: found[field] for field in fields if found.get(field) is not None},
        "sha": definition["sha"],
        "validation": definition["validation"],
        **({"head_sha": head} if head else {}),
        **({"tests_digest": definition["tests_digest"]} if definition["tests_digest"] else {}),
        "graded_at": now.isoformat(),
        "graded_by": GRADED_BY,
    }


def graded_outcome(
    run: Mapping[str, Any],
    found: Mapping[str, Any],
    now: datetime,
    *,
    reasons: frozenset[str],
    max_count: int,
    max_duration_ms: int,
) -> dict[str, Any]:
    """The outcome of a grading run, from what its machine said of the tests: a status, a
    reason known here and counts. All else in the grade is the run's own."""

    definition = {
        "sha": fixtures.hidden_sha(run["task"]),
        "validation": run["validation"],
        "tests_digest": run.get("tests_digest"),
    }
    grade = _grade(found, run["head_sha"], definition, now)
    try:
        checked = HiddenTestsGrade.model_validate(grade).model_dump(exclude_none=True)
    except ValidationError:
        return failed_outcome(RUNNER, "report_invalid")
    counts = [checked.get(name) or 0 for name in ("passed", "failed", "errored", "total")]
    if (
        checked["status"] not in ("passed", "failed")
        or checked.get("reason") not in (None, *reasons)
        or max(counts) > max_count
        or (checked.get("duration_ms") or 0) > max_duration_ms
        or fixtures.grade_problems(
            checked,
            expected_total=run["expected_total"],
            validation=run["validation"],
            sha=definition["sha"],
            head_sha=run["head_sha"],
            pull_request=run.get("pull_request"),
            tests_digest=run.get("tests_digest"),
        )
    ):
        return failed_outcome(RUNNER, "report_invalid")
    return {"status": checked["status"], "ok": True, "grade": checked}
