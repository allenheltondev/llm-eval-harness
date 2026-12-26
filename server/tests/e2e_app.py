"""The server the Playwright suite boots (app/playwright.config.ts).

The real app, plus what trajectory comparison needs without AWS: an in-memory
agent-job table and the synthetic attempts of
:mod:`nimbus.agentjobs.trajectory_verification`, two of them native runs.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from nimbus.agentjobs import trajectory_verification as synthetic
from nimbus.agentjobs.store import AGENTJOB_PARTITION, AgentJobStore
from nimbus.config import get_settings
from nimbus.main import create_app
from nimbus.routers.agent_jobs import get_agent_job_store
from nimbus.store import ddb_items
from nimbus.store.repo import get_history_repo
from tests.fake_table import FakeTable

#: A smoke test's job, which no comparison may show: the access-denial journey.
RESTRICTED_JOB_ID = "nimbus-smoke-example#restricted-job"


def _job_item(ref: str, job: dict) -> dict:
    finished = "2026-01-01T00:00:00+00:00"
    return {
        "pk": f"{AGENTJOB_PARTITION}#{ref}",
        "sk": ddb_items.META_SK,
        ddb_items.GSI1_PK: AGENTJOB_PARTITION,
        ddb_items.GSI1_SK: finished,
        "id": ref,
        "ts": finished,
        "job": ddb_items.dump_json(job),
    }


def _jobs() -> AgentJobStore:
    table = FakeTable()
    job = synthetic.updraft_job_record()
    table.put_item(Item=_job_item(synthetic.JOB_ID, job))
    restricted = {**job, "stack": "nimbus-smoke-example"}
    table.put_item(Item=_job_item(RESTRICTED_JOB_ID, restricted))
    return AgentJobStore(table)


def _seed_runs() -> None:
    repo = get_history_repo(get_settings())
    for run_id in (synthetic.NATIVE_RUN_ID, synthetic.NATIVE_RETRY_RUN_ID):
        record = synthetic.native_run_record(run_id)
        del record["error"]
        repo.create_run(**record)


app = create_app()
_store = _jobs()
app.dependency_overrides[get_agent_job_store] = lambda: _store
_lifespan = app.router.lifespan_context


@asynccontextmanager
async def _seeded_lifespan(application):
    async with _lifespan(application) as state:
        _seed_runs()
        yield state


app.router.lifespan_context = _seeded_lifespan
