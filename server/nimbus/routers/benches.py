"""``/benches``: benchmarks built, appended to and run from the app.

The report of a bench's results stays where every benchmark's is,
``GET /agent-jobs/benchmarks/{benchmark_id}``; it reads the stored bench, so it knows
every cell dispatched. See :mod:`nimbus.agentjobs.benches` for the rules.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Body, Depends, Query

from nimbus.agentjobs.benches import (
    ID,
    MAX_CELLS,
    BenchStore,
    UpdraftClient,
    UpdraftError,
    UpdraftUnavailableError,
    add_arm,
    add_task,
    new_bench,
    progress,
    run_bench,
)
from nimbus.agentjobs.preflight import HISTORY_DAYS, agent_history, preflight
from nimbus.agentjobs.store import AgentJobStore
from nimbus.agentjobs.updraft_key import current_key
from nimbus.config import Settings, get_settings
from nimbus.errors import AppError, BadRequestError
from nimbus.evals.ddb_reader import build_table
from nimbus.routers.agent_jobs import AgentJobsUnavailableError, get_agent_job_store

router = APIRouter(tags=["benches"])


class BenchesUnavailableError(AppError):
    status_code = 400
    code = "agent_jobs_unavailable"


def get_bench_store(settings: Settings = Depends(get_settings)) -> BenchStore:
    if not settings.eval_table:
        raise BenchesUnavailableError(
            "Benchmarks are stored in the deployed table; this server has none configured"
        )
    return BenchStore(build_table(settings.eval_table, settings.aws_region))


def get_updraft(settings: Settings = Depends(get_settings)) -> UpdraftClient:
    """Updraft at its URL with this installation's API key."""
    stored = current_key(settings) if settings.updraft_url else None
    if settings.updraft_url and stored is not None:
        return UpdraftClient(settings.updraft_url, api_key=stored.checked())
    if settings.updraft_url:
        raise UpdraftUnavailableError(
            "This stack knows Updraft's URL but has no API key: set one under Settings",
            detail={"missing": "api_key"},
        )
    raise UpdraftUnavailableError(
        "This stack is not connected to Updraft (deploy it with UpdraftUrl and an API key)",
        detail={"missing": "url"},
    )


def _view(bench: dict[str, Any], store: BenchStore) -> dict[str, Any]:
    return {**bench, "progress": progress(bench, store)}


@router.get("/benchmark-catalog")
def get_catalog(updraft: UpdraftClient = Depends(get_updraft)) -> dict[str, Any]:
    """What Updraft can benchmark: its repository, workflows, agents and issues."""
    return updraft.catalog()


@router.get("/benches")
def list_benches(store: BenchStore = Depends(get_bench_store)) -> dict[str, Any]:
    """The benches stored on this stack, newest first."""
    return {"items": store.list()}


@router.post("/benches", status_code=201)
def create_bench(
    spec: dict[str, Any] = Body(...),
    store: BenchStore = Depends(get_bench_store),
    updraft: UpdraftClient = Depends(get_updraft),
) -> dict[str, Any]:
    """A new, empty bench on one of Updraft's benchmark workflows."""
    return _view(store.create(new_bench(spec, updraft.catalog())), store)


@router.get("/benches/{benchmark_id}")
def get_bench(benchmark_id: str, store: BenchStore = Depends(get_bench_store)) -> dict[str, Any]:
    return _view(store.require(benchmark_id), store)


@router.post("/benches/{benchmark_id}/arms")
def post_arm(
    benchmark_id: str,
    spec: dict[str, Any] = Body(...),
    store: BenchStore = Depends(get_bench_store),
    updraft: UpdraftClient = Depends(get_updraft),
) -> dict[str, Any]:
    """Add an arm (``agent`` null: Updraft's own routing). It runs every task already there
    on the next dispatch."""
    bench = store.require(benchmark_id)
    changed = add_arm(bench, spec.get("name"), spec.get("agent"), updraft.catalog())
    if changed is bench:
        return _view(bench, store)
    return _view(store.save(changed, expected_version=bench["version"]), store)


@router.post("/benches/{benchmark_id}/tasks")
def post_task(
    benchmark_id: str,
    spec: dict[str, Any] = Body(...),
    store: BenchStore = Depends(get_bench_store),
) -> dict[str, Any]:
    """Add a task (every arm runs it on the next dispatch), or change a task's tags."""
    bench = store.require(benchmark_id)
    changed = add_task(bench, spec)
    return _view(store.save(changed, expected_version=bench["version"]), store)


def _history(jobs: AgentJobStore | None, agents: list[str]) -> dict[str, Any]:
    """The agents' cost and duration per job over the last :data:`HISTORY_DAYS` days; none
    known on a server without stored jobs."""
    if jobs is None:
        return agent_history([], agents)
    now = datetime.now(UTC)
    found, _ = jobs.between(now - timedelta(days=HISTORY_DAYS), now)
    return agent_history(found, agents)


def _preflight(
    bench: dict[str, Any],
    store: BenchStore,
    updraft: UpdraftClient,
    jobs: AgentJobStore | None,
    done: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The bench's preflight (:mod:`nimbus.agentjobs.preflight`). Reads only."""
    try:
        catalog: dict[str, Any] | None = updraft.catalog()
    except UpdraftError:
        catalog = None
    return preflight(
        bench,
        store.cells(bench["benchmark_id"]) if done is None else done,
        catalog=catalog,
        history=_history(jobs, [agent for agent in bench["arms"].values() if agent]),
        max_cells=MAX_CELLS,
    )


@router.post("/benches/{benchmark_id}/preflight")
def preflight_bench(
    benchmark_id: str,
    store: BenchStore = Depends(get_bench_store),
    updraft: UpdraftClient = Depends(get_updraft),
    jobs: AgentJobStore | None = Depends(get_agent_job_store),
) -> dict[str, Any]:
    """What a dispatch now would send and may cost, and what Updraft would refuse. Writes
    nothing and dispatches nothing."""
    return _preflight(store.require(benchmark_id), store, updraft, jobs)


@router.get("/benchmark-cost-history")
def cost_history(
    agent: list[str] = Query(default_factory=list),
    jobs: AgentJobStore | None = Depends(get_agent_job_store),
) -> dict[str, Any]:
    """Each agent's cost and duration per job, from the stored jobs of the last
    :data:`HISTORY_DAYS` days (``nimbus bench run``'s preflight)."""
    if jobs is None:
        raise AgentJobsUnavailableError(
            "Agent jobs are stored in the deployed table; this server has none configured"
        )
    return {"history_days": HISTORY_DAYS, "agents": _history(jobs, agent)}


@router.post("/benches/{benchmark_id}/dispatch")
def dispatch_bench(
    benchmark_id: str,
    spec: dict[str, Any] | None = Body(None),
    store: BenchStore = Depends(get_bench_store),
    updraft: UpdraftClient = Depends(get_updraft),
) -> dict[str, Any]:
    """Send the cells not yet dispatched, a batch at a time: call again with the same
    ``pass`` while ``remaining``; each cell is tried at most once in a pass."""
    pass_id = (spec or {}).get("pass")
    if pass_id is not None and (not isinstance(pass_id, str) or not ID.fullmatch(pass_id)):
        raise BadRequestError("pass must be an id (letters, digits, '_', '.', '-')")
    return run_bench(store.require(benchmark_id), store, updraft, pass_id=pass_id)
