"""``/trajectories``: two attempts compared on the evidence each one recorded (#122).

Read-only. Each record comes from the route that already serves it (``/runs/{id}``,
``/agent-jobs/{id}``) and :func:`nimbus.trajectory.compare_attempts` does the rest. The response
is its result as it stands, which is also the document the app exports.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query

from nimbus.agentjobs.store import AgentJobStore
from nimbus.evals.cloud import get_eval_table
from nimbus.evals.ddb_reader import EvalTable
from nimbus.routers.agent_jobs import get_agent_job, get_agent_job_store
from nimbus.routers.runs import get_claims, get_run
from nimbus.schemas.runs import RunDetail
from nimbus.spend import principal_from_claims
from nimbus.store.repo import HistoryRepo, get_repo
from nimbus.trajectory import NATIVE_RUN, compare_attempts

router = APIRouter(tags=["trajectories"])

AttemptId = Annotated[
    str,
    Query(
        min_length=1,
        max_length=300,
        description="A run's id, or an Updraft job's `{stack}#{jobId}` (`#` encoded as `%23`).",
    ),
]
Source = Annotated[
    Literal["native_run", "updraft_job"],
    Query(description="What the id is of: a run Nimbus executed, or a job Updraft reported."),
]


@router.get("/trajectories/compare")
def compare_trajectories(
    left: AttemptId,
    left_source: Source,
    right: AttemptId,
    right_source: Source,
    claims: dict | None = Depends(get_claims),
    repo: HistoryRepo = Depends(get_repo),
    table: EvalTable | None = Depends(get_eval_table),
    jobs: AgentJobStore | None = Depends(get_agent_job_store),
) -> dict[str, Any]:
    """Two attempts side by side: what each recorded, what does not match between them
    (``flags``) and how far they compare (``paired_conclusion``).

    A pair that does not match is an answer, not an error. Errors are for an attempt that is
    not there (404) or that the caller may not see (403 ``trajectory_restricted``).
    """
    principal = principal_from_claims(claims)
    viewer = principal.user if principal is not None else None

    def load(source: str, attempt_id: str) -> dict[str, Any]:
        if source == NATIVE_RUN:
            return _run(get_run(attempt_id, repo=repo, table=table), viewer)
        return _job(get_agent_job(attempt_id, store=jobs))

    # No ``viewer_tenants``: Nimbus does not know which Updraft tenants a person belongs to, and
    # ``/agent-jobs`` serves every stored job to everyone granted the stack.
    return compare_attempts(
        load(left_source, left),
        load(right_source, right),
        left_source=left_source,
        right_source=right_source,
        viewer_user=viewer,
    )


def _run(run: RunDetail, viewer: str | None) -> dict[str, Any]:
    """A run to compare. One that names no owner is the stack's, as ``/runs`` serves it, so it
    is the viewer's to compare; one that names somebody else is not."""
    record = run.model_dump()
    return {**record, "config": {"user": viewer, **record["config"]}}


def _job(job: dict[str, Any]) -> dict[str, Any]:
    """A job to compare. Stored jobs drop their nulls, so one that lost Updraft's own outcome
    has no such field; naming it keeps the job as undecided here as in every report."""
    return {"updraft_outcome": None, **job}
