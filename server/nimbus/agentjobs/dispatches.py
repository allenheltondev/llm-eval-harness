"""Which stored jobs are a bench's own dispatches.

Updraft names a team run's job from the installation, the run key and the team, not from its
stack, so two Updraft stacks that ran the same bench made jobs with the same ids, and the events
of both can be stored here (under ``{stack}#{jobId}``). A dispatch is answered with the id
alone. So a bench has one *source*, the stack its jobs are on, recorded once and for all
(:meth:`.benches.BenchStore.claim_source`) from the first of: the dispatch's answer, when Updraft
names its stack in it; a finished job the configured Updraft answers with
(:mod:`nimbus.agentjobs.sync`); a user's word, for jobs Updraft no longer has
(:func:`confirm_source`). Only that stack's jobs are the bench's.

Nor is a job a retry superseded (:mod:`nimbus.agentjobs.retries`): the cell is its latest
attempt's. Those are kept in :attr:`Dispatches.superseded`, for the report to show.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from nimbus.agentjobs.benches import BenchStore, cell_key, cells, dispatched, superseded
from nimbus.errors import BadRequestError, ConflictError

#: What asking about a job found while it was still going (:mod:`nimbus.agentjobs.sync`).
RUNNING = "running"


class Dispatches:
    """A bench's dispatched cells, what asking about each last found, and its source."""

    def __init__(
        self,
        bench: Mapping[str, Any],
        done: Mapping[str, Mapping[str, Any]],
        syncs: Mapping[str, Mapping[str, Any]] | None = None,
        source: str | None = None,
    ) -> None:
        #: ``(task id, team, trial, what is on record of its dispatch)``.
        self.sent = [
            (task["id"], team, trial, result)
            for task, team, trial in cells(bench)
            if dispatched(result := done.get(cell_key(task["id"], team, trial)) or {})
        ]
        self.syncs = dict(syncs or {})
        #: The stack the bench's jobs are on; ``None`` until Updraft has answered with one.
        self.source = source
        self._ids = {result.get("job_id") for *_, result in self.sent} - {None}
        #: The jobs each retried cell's retries superseded, by ``(task id, team, trial)``.
        self.superseded = {
            (task["id"], team, trial): entries
            for task, team, trial in cells(bench)
            if (entries := superseded(done, task["id"], team, trial))
        }
        self._superseded_ids = {
            job_id
            for entries in self.superseded.values()
            for entry in entries
            for job_id in entry["job_ids"]
        }

    @classmethod
    def load(cls, bench: Mapping[str, Any], benches: BenchStore) -> Dispatches:
        """The bench's, as they are on record now."""
        id_ = bench["benchmark_id"]
        return cls(bench, benches.records(id_), benches.syncs(id_), benches.source(id_))

    def own(self, jobs: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """``jobs`` without those that have a dispatched job's id and are another stack's, or
        that a retry superseded.

        While the source is unknown a job is taken for the dispatched one, which is good
        enough to show and not to grade (:meth:`verified`), unless several stacks have the
        id, or Updraft said the dispatched one was still running after this one had
        finished."""
        jobs = [dict(job) for job in jobs if job.get("job_id") not in self._superseded_ids]
        if self.source is not None:
            return [
                job
                for job in jobs
                if job.get("job_id") not in self._ids or job.get("stack") == self.source
            ]
        found: dict[str, set[Any]] = {}
        for job in jobs:
            if job.get("job_id") in self._ids:
                found.setdefault(job["job_id"], set()).add(job.get("stack"))
        return [
            job
            for job in jobs
            if (job_id := job.get("job_id")) not in found
            or (len(found[job_id]) == 1 and not self._outran(job))
        ]

    def stacks(self, jobs: Iterable[Mapping[str, Any]]) -> list[str]:
        """The stacks that sent the stored jobs with dispatched ids: what the source can be."""
        return sorted({str(job["stack"]) for job in jobs if job.get("job_id") in self._ids})

    def verified(self, jobs: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """:meth:`own`, without the dispatched jobs whose source is not known: what may be
        graded."""
        return [
            job
            for job in self.own(jobs)
            if self.source is not None or job.get("job_id") not in self._ids
        ]

    def _outran(self, job: Mapping[str, Any]) -> bool:
        asked = self.syncs.get(job["job_id"]) or {}
        if asked.get("state") != RUNNING or not job.get("finished_at"):
            return False
        return datetime.fromisoformat(job["finished_at"]) < datetime.fromisoformat(asked["at"])


def confirm_source(
    bench: Mapping[str, Any],
    benches: BenchStore,
    jobs: Iterable[Mapping[str, Any]],
    stack: str,
    by: str,
) -> dict[str, Any]:
    """Record ``stack`` as the bench's source on a user's word. It takes no result from them:
    the stack must be one that sent stored jobs of the bench's dispatches, and a source on
    record is never replaced."""
    known = Dispatches.load(bench, benches)
    found = known.stacks(jobs := list(jobs))
    source = known.source
    if source is None:
        if stack not in found:
            raise BadRequestError(
                "No stored job of this bench's dispatches is from that Updraft stack",
                detail={"stack": stack, "stacks": found},
            )
        source = benches.claim_source(bench["benchmark_id"], stack, by=by)
    if source != stack:
        raise ConflictError(
            f"This bench's jobs are on the Updraft stack {source}; that is not replaced",
            detail={"source": source},
        )
    known.source = source
    return {"source": source, "gradable": len(known.verified(jobs))}
