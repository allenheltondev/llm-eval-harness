"""``GET /attempts/compare``: two attempts side by side (:mod:`nimbus.trajectory`).

An attempt is a run (``GET /runs/{id}``) or a finished Updraft job (``GET /agent-jobs/{id}``),
and either may be on either side. Each is read by the function that serves it on its own
route, so whatever that route cannot find or serve is not compared here either.

Read-only: nothing is stored, and the answer is the document the app exports.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Query

from nimbus import trajectory
from nimbus.agentjobs.store import AgentJobStore
from nimbus.evals.cloud import get_eval_table
from nimbus.evals.ddb_reader import EvalTable
from nimbus.routers.agent_jobs import get_agent_job, get_agent_job_store
from nimbus.routers.runs import get_claims, get_run
from nimbus.spend import principal_from_claims
from nimbus.store.repo import HistoryRepo, get_repo

router = APIRouter(tags=["attempts"])

Source = Literal["native_run", "updraft_job"]
_ID = "A run's id, or a job's `{stack}#{jobId}` id (URL-encode the `#` as `%23`)."
_SOURCE = "What the id names: `native_run` (a run) or `updraft_job` (an agent job)."


@router.get("/attempts/compare")
def compare_two_attempts(
    left_source: Source = Query(description=_SOURCE),
    left: str = Query(min_length=1, description=_ID),
    right_source: Source = Query(description=_SOURCE),
    right: str = Query(min_length=1, description=_ID),
    claims: dict | None = Depends(get_claims),
    repo: HistoryRepo = Depends(get_repo),
    table: EvalTable | None = Depends(get_eval_table),
    jobs: AgentJobStore | None = Depends(get_agent_job_store),
) -> dict[str, Any]:
    """What two attempts recorded, how far they match, and what the pair can support.

    A mismatched pair is a 200 with its ``flags`` and a refused ``paired_conclusion``. A
    signed-in user may compare their own runs: another user's, on either side, is a
    ``403 trajectory_restricted``. Jobs belong to the stack, not to a user, so everyone
    granted the stack may compare them, as they may read them.
    """
    viewer = principal_from_claims(claims)
    viewer_user = viewer.user if viewer else None

    def attempt(source: str, attempt_id: str) -> dict[str, Any]:
        if source == trajectory.UPDRAFT_JOB:
            # A stored job leaves out what Updraft did not report. Without its own outcome the
            # job is unresolved, as in every report on it, so that has to be said and not left out.
            return {"updraft_outcome": None, **get_agent_job(attempt_id, jobs)}
        run = get_run(attempt_id, repo, table).model_dump(mode="json")
        # A run that names no user was made before runs kept one, or with sign-in off: like
        # the job, it is the stack's.
        run["config"].setdefault("user", viewer_user)
        return run

    return trajectory.compare_attempts(
        attempt(left_source, left),
        attempt(right_source, right),
        left_source=left_source,
        right_source=right_source,
        viewer_user=viewer_user,
    )
