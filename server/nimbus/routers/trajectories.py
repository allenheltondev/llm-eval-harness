"""``/trajectories/compare``: two attempts side by side, on the evidence each one left.

Reads two stored records, each by the id its own route serves it under (``/runs/{id}``,
``/agent-jobs/{id}``), and writes nothing. What is compared, and what may not be concluded, is
:mod:`nimbus.trajectory`'s.

**Who may compare what.** Where people sign in, a run is compared only for the person it is
recorded as started by. A run that records no one (one from before runs did) is no one else's,
and ``GET /runs/{id}`` shows it to everyone granted the stack, so it is compared for them too.
A stack serves one Updraft installation and everyone granted it may read all of its jobs, so
no tenant is held back here.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from nimbus import trajectory
from nimbus.agentjobs.store import AgentJobStore
from nimbus.errors import NotFoundError
from nimbus.evals.cloud import get_eval_table
from nimbus.evals.ddb_reader import EvalTable
from nimbus.routers.agent_jobs import get_agent_job, get_agent_job_store
from nimbus.routers.runs import get_claims, get_run
from nimbus.store.repo import HistoryRepo, get_repo

router = APIRouter(tags=["trajectories"])


@router.get("/trajectories/compare")
def get_trajectory_comparison(
    left: str = Query(min_length=1, description="The left attempt's id."),
    right: str = Query(min_length=1, description="The right attempt's id."),
    left_source: str = Query(
        description="What the left attempt is: `native_run` (an id from `/runs`) or "
        "`updraft_job` (one from `/agent-jobs`)."
    ),
    right_source: str = Query(description="What the right attempt is, as `left_source`."),
    repo: HistoryRepo = Depends(get_repo),
    table: EvalTable | None = Depends(get_eval_table),
    jobs: AgentJobStore | None = Depends(get_agent_job_store),
    claims: dict | None = Depends(get_claims),
) -> dict[str, Any]:
    """Two attempts, normalized and compared (``docs/attempt-comparison.md``).

    The response is also the document a comparison is exported as. ``403
    trajectory_restricted`` names the side the caller may not see, and nothing about it.
    """
    sides = (("left", left_source, left), ("right", right_source, right))
    for side, source, _ in sides:
        trajectory.check_source(source, side)
    # No claims is no sign-in, so no one to check for. Claims that name no one own nothing.
    viewer = None if claims is None else str(claims.get("sub") or "")

    def load(side: str, source: str, attempt_id: str) -> dict[str, Any]:
        try:
            if source == trajectory.UPDRAFT_JOB:
                return get_agent_job(attempt_id, jobs)
            run = get_run(attempt_id, repo, table).model_dump()
        except NotFoundError as exc:
            raise NotFoundError(f"The {side} attempt was not found", detail={"side": side}) from exc
        if viewer is not None and run["config"].get("user") is None:
            run["config"] = {**run["config"], "user": viewer}
        return run

    return trajectory.compare_attempts(
        *(load(*side) for side in sides),
        left_source=left_source,
        right_source=right_source,
        viewer_user=viewer,
    )
