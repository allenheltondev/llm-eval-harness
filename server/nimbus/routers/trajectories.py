"""``/trajectories``: compare two attempts side by side (:issue:`#122`).

Wraps :func:`nimbus.trajectories.compare_attempts` for the web UI: the caller
names two attempts by reference — a native run id or an Updraft job ref — and
the server loads the stored documents, so the client never handles raw
transcripts and the access check runs against what the store actually recorded,
not against a document the client could have forged.

The viewer is the verified token's subject (:func:`nimbus.auth.require_auth`
leaves the claims on ``request.state.user``); a native run whose recorded
``config.user`` names someone else is refused with ``trajectory_restricted``.
A run that records no owner -- every run created before owners were recorded --
stays comparable, as ``GET /runs/{id}`` allows it: the route checks ownership
itself and hands the pure function no viewer, whose own check stays fail-closed
for direct callers. This server has no directory mapping a viewer to Updraft
tenants, so the HTTP lane passes no ``viewer_tenants``; the pure function
supports it for callers that have one.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from nimbus.agentjobs.store import AgentJobStore
from nimbus.errors import NotFoundError
from nimbus.routers.agent_jobs import AgentJobsUnavailableError, get_agent_job_store
from nimbus.store.history import RunRecord
from nimbus.store.repo import HistoryRepo, get_repo
from nimbus.trajectories import NATIVE_RUN, TrajectoryRestricted, compare_attempts

router = APIRouter(tags=["trajectories"])

#: The sources an attempt reference can name.
AttemptSource = Literal["native_run", "updraft_job"]


class AttemptRef(BaseModel):
    """One attempt, by the id its store serves it under."""

    source: AttemptSource
    id: str


class CompareRequest(BaseModel):
    """The two attempts to compare."""

    left: AttemptRef
    right: AttemptRef


def _viewer_user(request: Request) -> str | None:
    """The verified caller's subject, when this server authenticated the request."""
    claims = getattr(request.state, "user", None)
    if not isinstance(claims, dict):
        return None
    subject = claims.get("sub") or claims.get("cognito:username")
    return subject if isinstance(subject, str) and subject else None


def _check_recorded_owner(side: str, document: Any, viewer: str | None) -> None:
    """Refuse a native run whose recorded owner is someone else.

    A run that records no owner -- every run created before owners were
    recorded -- stays comparable, like ``GET /runs/{id}`` allows it. The
    message names only the side, so a refusal leaks nothing about the attempt
    it protects.
    """
    if viewer is None:
        return
    config = document.get("config") if isinstance(document, Mapping) else None
    owner = config.get("user") if isinstance(config, Mapping) else None
    if isinstance(owner, str) and owner and owner != viewer:
        raise TrajectoryRestricted(f"The {side} attempt is not available to you")


def _native_document(record: RunRecord) -> dict[str, Any]:
    """A stored run as the native-run contract :func:`compare_attempts` reads."""
    return {
        "id": record.id,
        "status": record.status,
        "config": record.config,
        "model_id": record.model_id,
        "system_prompt": record.system_prompt,
        "user_prompt": record.user_prompt,
        "tool_transcript": record.tool_transcript,
        "metrics": record.metrics,
        "error": record.error,
    }


def _load(ref: AttemptRef, repo: HistoryRepo, jobs: AgentJobStore | None) -> dict[str, Any]:
    if ref.source == NATIVE_RUN:
        return _native_document(repo.get_run(ref.id))
    # The only other source the schema accepts is an Updraft job.
    if jobs is None:
        raise AgentJobsUnavailableError(
            "Agent jobs are stored in the deployed table; this server has none configured"
        )
    record = jobs.get(ref.id)
    if record is None:
        raise NotFoundError("Agent job not found", detail={"id": ref.id})
    return record


@router.post("/trajectories/compare")
def compare(
    payload: CompareRequest,
    request: Request,
    repo: HistoryRepo = Depends(get_repo),
    jobs: AgentJobStore | None = Depends(get_agent_job_store),
) -> dict[str, Any]:
    """Compare two attempts and report what the pair can honestly support."""
    left = _load(payload.left, repo, jobs)
    right = _load(payload.right, repo, jobs)
    # The route enforces ownership itself -- refusing a run whose recorded
    # owner is someone else, allowing one that records none -- so it hands the
    # pure function no viewer; that function's own check stays fail-closed for
    # direct callers.
    viewer = _viewer_user(request)
    for side, ref, document in (
        ("left", payload.left, left),
        ("right", payload.right, right),
    ):
        if ref.source == NATIVE_RUN:
            _check_recorded_owner(side, document, viewer)
    return compare_attempts(
        left,
        right,
        left_source=payload.left.source,
        right_source=payload.right.source,
    )
