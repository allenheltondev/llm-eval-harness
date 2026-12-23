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
)
from nimbus.agentjobs.dispatches import RUNNING, Dispatches
from nimbus.agentjobs.schemas import JobFinished, is_synthetic
from nimbus.agentjobs.store import AgentJobStore, job_ref, record_of
from nimbus.errors import AppError

#: How long one sync asks for, and how long ``grade_bench`` does before it grades: each inside
#: what one request may take. The jobs not reached are the first of the next sync.
SYNC_BUDGET_SECONDS = 18.0
GRADE_SYNC_BUDGET_SECONDS = 6.0

#: What asking for a job found. ``failed``: its answer could not be used, or none came.
STORED = "stored"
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
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Ask Updraft about the bench's dispatched jobs (or ``task_id``'s) that are not among
    ``jobs``, its stored ones, and store those that have finished. One that is among them,
    but might be another Updraft stack's job with the same id, is asked about after those.

    Returns the answer and the jobs just stored, as the store serves them: its listing is
    eventually consistent, so a caller that goes on reading adds them to what it has
    (:func:`with_stored`).

    A failure about one job is that job's; one about every job (the key, no answer, an Updraft
    without the route) ends the sync, and is the answer's ``error``."""
    benchmark_id = bench["benchmark_id"]
    known = Dispatches(bench, benches.cells(benchmark_id), benches.syncs(benchmark_id))
    refs = {job_ref(str(job.get("stack")), str(job.get("job_id"))) for job in jobs}
    ids = {ref.partition("#")[2] for ref in refs}

    def confirmed(job_id: str) -> bool:
        stack = known.stack(job_id)
        return stack is not None and job_ref(stack, job_id) in refs

    def unsettled(job_id: str) -> bool:
        """Whether its job is not here, or not known to be the dispatched one. One Updraft no
        longer has can never be, and is not asked about twice."""
        if confirmed(job_id):
            return False
        return job_id not in ids or (known.syncs.get(job_id) or {}).get("state") != NOT_FOUND

    waiting = [
        (task, team, trial, result["job_id"])
        for task, team, trial, result in known.sent
        if task_id in (None, task) and result.get("job_id") and unsettled(result["job_id"])
    ]
    # Those with no job here first, then the longest unasked, so that a bench too large for
    # one sync is covered by several.
    waiting.sort(
        key=lambda each: (each[3] in ids, (known.syncs.get(each[3]) or {}).get("at") or "")
    )
    counts = dict.fromkeys((STORED, RUNNING, NOT_FOUND, FAILED), 0)
    answer: dict[str, Any] = {"asked": 0, **counts, "not_asked": 0, "error": None}
    stored: list[dict[str, Any]] = []
    deadline = updraft.clock() + budget
    for at, (task, team, trial, job_id) in enumerate(waiting):
        if confirmed(job_id):
            # An earlier answer told which stack the bench is on.
            continue
        if updraft.clock() >= deadline:
            answer["not_asked"] = sum(not confirmed(each[3]) for each in waiting[at:])
            break
        failure: AppError | None = None
        job: JobFinished | None = None
        try:
            state, error, job = _read(
                store, updraft.job(job_id, deadline=deadline), benchmark_id, task, team, trial
            )
        except UpdraftJobError as exc:
            state, error = FAILED, exc.message
        except AppError as exc:
            state, error, failure = FAILED, exc.message, exc
        pin = (known.syncs.get(job_id) or {}).get("stack")
        if job is not None and pin not in (None, job.stack):
            state, job = FAILED, None
            error = "this stack's Updraft is not the one the job was dispatched to"
        if job is not None:
            stored.append(record_of(store.put(job)))
            pin = job.stack
        answer["asked"] += 1
        answer[state] += 1
        found = {"state": state, "error": error, "stack": pin}
        known.learned(job_id, benches.put_sync(benchmark_id, job_id, found))
        if failure is not None:
            answer["error"] = failure.message
            answer["not_asked"] = sum(not confirmed(each[3]) for each in waiting[at + 1 :])
            break
    return answer, stored


def with_stored(
    jobs: Iterable[Mapping[str, Any]], stored: Iterable[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """``jobs`` with those just stored, each once, oldest first as the store lists them."""
    merged = {job["id"]: dict(job) for job in (*jobs, *stored)}
    return sorted(merged.values(), key=lambda job: (job["finished_at"], job["id"]))


def _read(
    store: AgentJobStore,
    found: Mapping[str, Any] | None,
    benchmark_id: str,
    task: str,
    team: str,
    trial: int,
) -> tuple[str, str | None, JobFinished | None]:
    """The cell's job in Updraft's answer: its state, what is wrong, and the job if it has
    finished and can be stored."""
    if found is None:
        return NOT_FOUND, GONE, None
    if found["state"] == RUNNING:
        return RUNNING, None, None
    try:
        event = JobFinished.model_validate(found["job"])
    except ValidationError as exc:
        # Field locations and error types only, as a rejected event's.
        problems = [f"{'.'.join(map(str, e['loc']))}: {e['type']}" for e in exc.errors()]
        return FAILED, f"unreadable job: {problems}"[:1000], None
    tags = event.tags
    if (
        event.job_id != found["jobId"]
        or is_synthetic(event.stack)
        or tags is None
        or (tags.benchmark_id, tags.task_id, tags.team, tags.trial)
        != (benchmark_id, task, team, trial)
    ):
        return FAILED, "Updraft answered with a job that is not this cell's", None
    if not store.owns(event):
        return FAILED, "the job is of an Updraft installation that is not yours", None
    return STORED, None, event
