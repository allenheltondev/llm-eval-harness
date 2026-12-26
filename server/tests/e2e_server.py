"""The API the Playwright suite runs against: ``python -m tests.e2e_server``.

The ordinary app with two things a local server has no other way to hold: an
agent-job table (:class:`tests.fake_table.FakeTable`, in memory) with synthetic
finished jobs, and two synthetic native runs with recorded tool calls
(:mod:`nimbus.agentjobs.trajectory_verification`). Nothing leaves the machine.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import uvicorn
from fastapi import FastAPI

from nimbus.agentjobs.schemas import SYNTHETIC_STACK_PREFIX
from nimbus.agentjobs.store import AgentJobStore
from nimbus.agentjobs.trajectory_verification import (
    NATIVE_LEFT_ID,
    NATIVE_RIGHT_ID,
    job_event,
    native_record,
)
from nimbus.config import get_settings
from nimbus.main import create_app
from nimbus.routers import agent_jobs
from nimbus.store.db import init_db
from nimbus.store.repo import get_history_repo
from tests.fake_table import FakeTable


def seeded_app() -> FastAPI:
    """The app over a freshly seeded history file and in-memory job table."""
    settings = get_settings()
    init_db(settings.db_path)
    repo = get_history_repo(settings)
    for run_id, recovers in ((NATIVE_LEFT_ID, True), (NATIVE_RIGHT_ID, False)):
        record = native_record(run_id, recovers=recovers)
        del record["output"]
        repo.create_run(**record)

    store = AgentJobStore(FakeTable())
    finished = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    for event in (
        job_event(finished_at=finished),
        job_event("other-job", arm="other-team", finished_at=finished),
        # A smoke test's job: the comparison refuses it, which is the access denial
        # a server without sign-in can show.
        job_event(
            "restricted-job",
            stack=f"{SYNTHETIC_STACK_PREFIX}e2e",
            arm="restricted-team",
            finished_at=finished,
        ),
    ):
        store.put(event)

    app = create_app()
    app.dependency_overrides[agent_jobs.get_agent_job_store] = lambda: store
    return app


if __name__ == "__main__":
    uvicorn.run(seeded_app(), port=8000)
