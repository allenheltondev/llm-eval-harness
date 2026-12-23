"""Asking Updraft how a bench's dispatched jobs went, for those no event has told of.

A ``Job Finished`` event is how a job normally gets here, and Updraft may never send it: an
installation's events are off by default, and one can be lost. :func:`sync_jobs` asks Updraft
for each dispatched job this stack has no result of, with the installation's own team run key,
and stores the finished ones exactly as their event would have been: the answer's ``job`` *is*
the event's detail. An event that comes later overwrites the same item.

Nothing here starts a job, and nothing is taken from the caller: only from Updraft, and only for
the job a cell of the bench was dispatched as. What each question found is kept with the bench
(:meth:`.benches.BenchStore.put_sync`), so that its report can say so
(:mod:`nimbus.agentjobs.ingestion`).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from pydantic import ValidationError

from nimbus.agentjobs.benches import (
    BenchStore,
    UpdraftClient,
    UpdraftJobError,
    cell_key,
    cells,
    dispatched,
)
from nimbus.agentjobs.schemas import JobFinished, is_synthetic
from nimbus.agentjobs.store import AgentJobStore
from nimbus.errors import AppError

#: How long one sync asks for, and how long ``grade_bench`` does before it grades: each inside
#: what one request may take. The jobs not reached are the first of the next sync.
SYNC_BUDGET_SECONDS = 18.0
GRADE_SYNC_BUDGET_SECONDS = 6.0

#: What asking for a job found. ``failed``: its answer could not be used, or none came.
STORED = "stored"
RUNNING = "running"
NOT_FOUND = "not_found"
FAILED = "failed"

GONE = (
    "Updraft has no such team run job for this key: the key is for another installation, or "
    "the job finished more than 30 days ago"
)


def sync_jobs(
    bench: Mapping[str, Any],
    benches: BenchStore,
    jobs: Iterable[Mapping[str, Any]],
    store: AgentJobStore,
    updraft: UpdraftClient,
    *,
    task_id: str | None = None,
    budget: float = SYNC_BUDGET_SECONDS,
) -> dict[str, Any]:
    """Ask Updraft about the bench's dispatched jobs (or ``task_id``'s) that are not among
    ``jobs``, its stored ones, and store those that have finished.

    A failure about one job is that job's; one about every job (the key, no answer, an Updraft
    without the route) ends the sync, and is the answer's ``error``."""
    benchmark_id = bench["benchmark_id"]
    done, before = benches.cells(benchmark_id), benches.syncs(benchmark_id)
    here = {job.get("job_id") for job in jobs}
    waiting = [
        (task["id"], team, trial, result["job_id"])
        for task, team, trial in cells(bench)
        if task_id in (None, task["id"])
        and dispatched(result := done.get(cell_key(task["id"], team, trial)) or {})
        and result.get("job_id")
        and result["job_id"] not in here
    ]
    # The longest unasked first, so that a bench too large for one sync is covered by several.
    waiting.sort(key=lambda each: (before.get(each[3]) or {}).get("at") or "")
    counts = dict.fromkeys((STORED, RUNNING, NOT_FOUND, FAILED), 0)
    answer: dict[str, Any] = {"asked": 0, **counts, "not_asked": 0, "error": None}
    deadline = updraft.clock() + budget
    for task, team, trial, job_id in waiting:
        if updraft.clock() >= deadline:
            break
        failure: AppError | None = None
        try:
            state, error = _sync_one(
                store, updraft.job(job_id, deadline=deadline), benchmark_id, task, team, trial
            )
        except UpdraftJobError as exc:
            state, error = FAILED, exc.message
        except AppError as exc:
            state, error, failure = FAILED, exc.message, exc
        answer["asked"] += 1
        answer[state] += 1
        benches.put_sync(benchmark_id, job_id, {"state": state, "error": error})
        if failure is not None:
            answer["error"] = failure.message
            break
    answer["not_asked"] = len(waiting) - answer["asked"]
    return answer


def _sync_one(
    store: AgentJobStore,
    found: Mapping[str, Any] | None,
    benchmark_id: str,
    task: str,
    team: str,
    trial: int,
) -> tuple[str, str | None]:
    """Store the job when it has finished: its state, and what is wrong with it."""
    if found is None:
        return NOT_FOUND, GONE
    if found["state"] == RUNNING:
        return RUNNING, None
    try:
        event = JobFinished.model_validate(found["job"])
    except ValidationError as exc:
        # Field locations and error types only, as a rejected event's.
        problems = [f"{'.'.join(map(str, e['loc']))}: {e['type']}" for e in exc.errors()]
        return FAILED, f"unreadable job: {problems}"[:1000]
    tags = event.tags
    if (
        event.job_id != found["jobId"]
        or is_synthetic(event.stack)
        or tags is None
        or (tags.benchmark_id, tags.task_id, tags.team, tags.trial)
        != (benchmark_id, task, team, trial)
    ):
        return FAILED, "Updraft answered with a job that is not this cell's"
    if not store.owns(event):
        return FAILED, "the job is of an Updraft installation that is not yours"
    store.put(event)
    return STORED, None
