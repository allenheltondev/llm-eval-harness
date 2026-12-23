"""Retrying a cell of a bench in place: ``retry_bench_cell``.

A job can end without saying anything of its agent (the provider's plan was used up, so it
stopped after seconds with nothing spent and nothing submitted). A retry *supersedes* that
job: it stays stored, and is listed in the report with why and when, but it is no result of
the cell, neither a failure nor a missing submission. The cell reads as never dispatched, so
the next dispatch sends exactly it, under a run key of its own
(:func:`nimbus.agentjobs.updraft.run_key`): Updraft starts one job per run key and team, so
the old key would only answer with the old job. Nothing is dispatched here.

What may be retried is a job that has finished, and that failed or left no submission. One
that was graded, or that succeeded with a submission, is a result: replacing it takes
``force``, which the report then shows. A cell is retried at most ``limit`` times, forced or
not.

Asking again is safe: while a cell's retry is still to be sent, or its job has not finished,
another request changes nothing (``already_requested``). Once that job has finished too, a
request is a new retry, unless it carries the ``Idempotency-Key`` of one already made.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from nimbus.agentjobs import updraft as contract
from nimbus.agentjobs.benches import (
    BenchStore,
    cell_key,
    cells,
    dispatched,
    require_team_runs,
    retry_key,
    superseded,
)
from nimbus.agentjobs.benchmark import arm_of, task_result
from nimbus.agentjobs.dispatches import Dispatches

#: The most cells one request names.
MAX_CELLS_PER_RETRY = 100

#: What became of each cell asked for.
SUPERSEDED = "superseded"
ALREADY_REQUESTED = "already_requested"
REFUSED = "refused"

#: What the superseded job was when it was retried.
GRADED = "graded"
SUCCEEDED = "succeeded"
NO_SUBMISSION = "no_submission"
FAILED = "failed"

Cell = tuple[str, str, int]


def job_state(job: Mapping[str, Any]) -> str:
    """How a finished job stands, for whether it may be retried."""
    grade = (job.get("grade") or {}).get("hidden_tests") or {}
    if grade.get("status") in ("passed", "failed"):
        return GRADED
    pr = job.get("pr") or {}
    if not (pr.get("number") or pr.get("head_sha")):
        return NO_SUBMISSION
    return SUCCEEDED if task_result(job)["outcome"] == "success" else FAILED


def request_retries(
    bench: Mapping[str, Any],
    asked: Iterable[Cell],
    *,
    reason: str,
    force: bool,
    benches: BenchStore,
    jobs: Iterable[Mapping[str, Any]],
    limit: int,
    requested_by: str,
    idempotency_key: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Supersede the job of each cell ``asked`` for, where the rules above allow it. Each cell
    stands alone: one refused holds back no other. ``jobs`` are the bench's stored ones, each
    with its grade, oldest first."""
    at = (now or datetime.now(UTC)).isoformat()
    benchmark_id = bench["benchmark_id"]
    done = benches.records(benchmark_id)
    require_team_runs(bench, done)
    known = Dispatches(bench, done, benches.syncs(benchmark_id), benches.source(benchmark_id))
    finished: dict[Cell, list[dict[str, Any]]] = {}
    for job in known.verified(jobs):
        tags = job.get("tags") or {}
        cell = (tags.get("task_id"), arm_of(job), tags.get("trial") or 1)
        finished.setdefault(cell, []).append(job)
    grid = {(task["id"], team, trial) for task, team, trial in cells(bench)}

    def one(cell: Cell) -> dict[str, Any]:
        before = superseded(done, *cell)

        def answer(state: str, attempt: int, **more: Any) -> dict[str, Any]:
            task_id, team, trial = cell
            return {
                "task_id": task_id,
                "team": team,
                "trial": trial,
                "state": state,
                "retries": attempt,
                **more,
            }

        def refuse(code: str, message: str) -> dict[str, Any]:
            return answer(REFUSED, len(before), code=code, message=message)

        def standing(attempt: int) -> dict[str, Any]:
            key = contract.run_key(benchmark_id, cell[0], cell[2], attempt)
            return answer(ALREADY_REQUESTED, attempt, run_key=key)

        if cell not in grid:
            return refuse("unknown_cell", "The bench has no such task, team and trial")
        if idempotency_key and any(e.get("idempotency_key") == idempotency_key for e in before):
            return standing(len(before))
        sent = done.get(cell_key(*cell)) or {}
        found = finished.get(cell, [])
        # A job Updraft itself retried is that retry's to answer for.
        current = [job for job in found if not job.get("retried_as")]
        over = bool(current) and sent.get("job_id") in {job.get("job_id") for job in found}
        if not dispatched(sent) or not over:
            if before:
                return standing(len(before))
            if not dispatched(sent):
                return refuse(
                    "not_dispatched", "It has no job to retry: dispatch_bench sends it as it is"
                )
            return refuse(
                "not_finished",
                "Its job is still running, or its result is not on record here (or not known to "
                "be this bench's): sync_bench asks Updraft for it",
            )
        if len(before) >= limit:
            return refuse("retry_limit", f"It was retried {len(before)} times; the most is {limit}")
        job = current[-1]
        state = job_state(job)
        if state in (GRADED, SUCCEEDED) and not force:
            return refuse(
                state,
                "Its submission was graded: replacing that result takes force"
                if state == GRADED
                else "Its job succeeded and left a submission: replacing that takes force",
            )
        result = task_result(job)
        entry = {
            "attempt": len(before),
            "job_id": job["job_id"],
            "id": job.get("id"),
            # With the ones Updraft retried it from: none of them is a result any more.
            "job_ids": [each["job_id"] for each in found],
            "reason": reason,
            "superseded_at": at,
            "superseded_by": requested_by,
            "forced": state in (GRADED, SUCCEEDED),
            "state": state,
            "outcome": result["outcome"],
            "excluded_reason": result["excluded_reason"],
            "hidden_tests": result["hidden_tests"],
            "pull_request": result["pull_request"],
            "cost_usd": result["cost_usd"],
            "duration_ms": result["duration_ms"],
            "finished_at": job.get("finished_at"),
            "base_sha": sent.get("base_sha") or result["base_sha"],
            "idempotency_key": idempotency_key,
        }
        attempt = len(before) + 1
        if not benches.supersede(benchmark_id, retry_key(*cell), before, entry):
            # Another request retried it since it was read: that one stands.
            return standing(attempt)
        return answer(
            SUPERSEDED,
            attempt,
            run_key=contract.run_key(benchmark_id, cell[0], cell[2], attempt),
            superseded_job={k: v for k, v in entry.items() if k != "idempotency_key"},
        )

    results = [one(cell) for cell in dict.fromkeys(asked)]
    return {
        "benchmark_id": benchmark_id,
        "max_retries": limit,
        "counts": {
            state: sum(1 for each in results if each["state"] == state)
            for state in (SUPERSEDED, ALREADY_REQUESTED, REFUSED)
        },
        "cells": results,
    }
