"""Which stored jobs are a bench's own dispatches.

Updraft names a team run's job from the installation, the run key and the team, not from its
stack, so two Updraft stacks that ran the same bench made jobs with the same ids, and the events
of both can be stored here (under ``{stack}#{jobId}``). A dispatch is answered with the id
alone. So a bench has one *source*, the stack its jobs are on: the one the configured Updraft
first answered a finished job of it from (:mod:`nimbus.agentjobs.sync`), recorded once and for
all (:meth:`.benches.BenchStore.claim_source`). Only that stack's jobs are the bench's.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from nimbus.agentjobs.benches import BenchStore, cell_key, cells, dispatched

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

    @classmethod
    def load(cls, bench: Mapping[str, Any], benches: BenchStore) -> Dispatches:
        """The bench's, as they are on record now."""
        id_ = bench["benchmark_id"]
        return cls(bench, benches.cells(id_), benches.syncs(id_), benches.source(id_))

    def own(self, jobs: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """``jobs`` without those that have a dispatched job's id and are another stack's.

        While the source is unknown a job is taken for the dispatched one, which is good
        enough to show and not to grade (:meth:`verified`), unless several stacks have the
        id, or Updraft said the dispatched one was still running after this one had
        finished."""
        jobs = [dict(job) for job in jobs]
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
