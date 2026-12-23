"""Which stored jobs are a bench's own dispatches.

Updraft names a team run's job from the installation, the run key and the team, not from its
stack, so two Updraft stacks that ran the same bench made jobs with the same ids, and the events
of both can be stored here (under ``{stack}#{jobId}``). A dispatch is answered with the id
alone. Which stack it went to is learned by asking the configured Updraft about the job
(:mod:`nimbus.agentjobs.sync`), and kept with what that found; one bench is sent to one
Updraft, so one answer tells for its other jobs until they are asked about themselves.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from nimbus.agentjobs.benches import cell_key, cells, dispatched

#: What asking about a job found while it was still going (:mod:`nimbus.agentjobs.sync`).
RUNNING = "running"


class Dispatches:
    """A bench's dispatched cells, and what is known of the stack each job is on."""

    def __init__(
        self,
        bench: Mapping[str, Any],
        done: Mapping[str, Mapping[str, Any]],
        syncs: Mapping[str, Mapping[str, Any]],
    ) -> None:
        #: ``(task id, team, trial, what is on record of its dispatch)``.
        self.sent = [
            (task["id"], team, trial, result)
            for task, team, trial in cells(bench)
            if dispatched(result := done.get(cell_key(task["id"], team, trial)) or {})
        ]
        self.syncs = dict(syncs)
        self._ids = {result.get("job_id") for *_, result in self.sent} - {None}

    def learned(self, job_id: str, found: Mapping[str, Any]) -> None:
        """Take in what asking about a job just found."""
        self.syncs[job_id] = found

    def stack(self, job_id: str) -> str | None:
        """The stack the job is on: its own answer's, else the only one any job of the bench
        was found on; ``None`` while neither is known."""
        if own := (self.syncs.get(job_id) or {}).get("stack"):
            return own
        known = {s for i in self._ids if (s := (self.syncs.get(i) or {}).get("stack"))}
        return known.pop() if len(known) == 1 else None

    def own(self, jobs: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """``jobs`` without those that share a dispatched job's id and are another stack's.

        While its stack is unknown, a job is taken for the dispatched one unless that cannot
        be told or cannot be: several stacks have the id, or Updraft said the dispatched one
        was still running after this one had finished."""
        jobs = [dict(job) for job in jobs]
        found: dict[str, set[Any]] = {}
        for job in jobs:
            if job.get("job_id") in self._ids:
                found.setdefault(job["job_id"], set()).add(job.get("stack"))
        stacks = {job_id: self.stack(job_id) for job_id in found}
        return [
            job
            for job in jobs
            if (job_id := job.get("job_id")) not in found
            or (
                job.get("stack") == stacks[job_id]
                if stacks[job_id]
                else len(found[job_id]) == 1 and not self._outran(job)
            )
        ]

    def _outran(self, job: Mapping[str, Any]) -> bool:
        asked = self.syncs.get(job["job_id"]) or {}
        if asked.get("state") != RUNNING or not job.get("finished_at"):
            return False
        return datetime.fromisoformat(job["finished_at"]) < datetime.fromisoformat(asked["at"])
