"""``/benches``: benchmarks built, appended to and run from the app.

The report of a bench's results stays where every benchmark run's is,
``GET /agent-jobs/benchmarks/{run_id}``; it reads the stored bench, so it knows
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
    add_case,
    freeze_cases,
    new_bench,
    progress,
    run_bench,
    save_validation,
    validation_body,
)
from nimbus.agentjobs.preflight import (
    HISTORY_DAYS,
    agent_history,
    preflight,
    require_clearance,
    require_plan,
)
from nimbus.agentjobs.store import AgentJobStore
from nimbus.agentjobs.suites import check_issues, check_manifest, ensure_open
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
    """Updraft at its URL with this installation's API key; with no key, for one release,
    SigV4-signed on its execute-api URL (``UpdraftApiId``)."""
    stored = current_key(settings) if settings.updraft_url else None
    if settings.updraft_url and stored is not None:
        return UpdraftClient(settings.updraft_url, settings.aws_region, api_key=stored.checked())
    if settings.updraft_api_url:
        return UpdraftClient(settings.updraft_api_url, settings.aws_region)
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
    """What Updraft can benchmark: workflows, agents, issues and hidden-test refs."""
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


@router.get("/benches/{run_id}")
def get_bench(run_id: str, store: BenchStore = Depends(get_bench_store)) -> dict[str, Any]:
    return _view(store.require(run_id), store)


@router.post("/benches/{run_id}/arms")
def post_arm(
    run_id: str,
    spec: dict[str, Any] = Body(...),
    store: BenchStore = Depends(get_bench_store),
    updraft: UpdraftClient = Depends(get_updraft),
) -> dict[str, Any]:
    """Add an arm. It runs every case already there on the next dispatch."""
    bench = store.require(run_id)
    ensure_open(bench)
    changed = add_arm(bench, spec.get("name"), spec.get("agent"), updraft.catalog())
    if changed is bench:
        return _view(bench, store)
    return _view(store.save(changed, expected_version=bench["version"]), store)


@router.post("/benches/{run_id}/cases")
def post_case(
    run_id: str,
    spec: dict[str, Any] = Body(...),
    store: BenchStore = Depends(get_bench_store),
    updraft: UpdraftClient = Depends(get_updraft),
) -> dict[str, Any]:
    """Add a case (every arm runs it on the next dispatch), or change a case's tags."""
    bench = store.require(run_id)
    ensure_open(bench)
    changed = add_case(bench, spec, updraft.catalog())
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
        store.cells(bench["run_id"]) if done is None else done,
        catalog=catalog,
        history=_history(jobs, list(bench["arms"].values())),
        max_cells=MAX_CELLS,
    )


@router.post("/benches/{run_id}/preflight")
def preflight_bench(
    run_id: str,
    store: BenchStore = Depends(get_bench_store),
    updraft: UpdraftClient = Depends(get_updraft),
    jobs: AgentJobStore | None = Depends(get_agent_job_store),
) -> dict[str, Any]:
    """What a dispatch now would send, what it rests on and what it may cost; its blockers
    and the warnings a dispatch must acknowledge. Writes nothing and dispatches nothing."""
    return _preflight(store.require(run_id), store, updraft, jobs)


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


@router.post("/benches/{run_id}/dispatch")
def dispatch_bench(
    run_id: str,
    spec: dict[str, Any] | None = Body(None),
    store: BenchStore = Depends(get_bench_store),
    updraft: UpdraftClient = Depends(get_updraft),
    jobs: AgentJobStore | None = Depends(get_agent_job_store),
) -> dict[str, Any]:
    """Send the cells not yet dispatched, a batch at a time: call again with the same
    ``pass`` while ``remaining``; each cell is tried at most once in a pass.

    Every call names the ``plan`` its preflight checked, and is refused (409
    ``preflight_plan_changed``) once the bench is another plan -- an arm or case appended, a
    base pinned -- whether that is seen before the freeze, on a freeze that lost a race, or
    between batches. A pass starts only if its preflight finds no blocker and
    ``acknowledge`` names its warnings as they are now (the preflight's ``acknowledge``);
    a later batch of a pass started under the same plan goes on."""
    pass_id = (spec or {}).get("pass")
    if pass_id is not None and (not isinstance(pass_id, str) or not ID.fullmatch(pass_id)):
        raise BadRequestError("pass must be an id (letters, digits, '_', '.', '-')")
    plan = (spec or {}).get("plan")
    bench = store.require(run_id)
    # A run launched from a suite version sends exactly what its manifest planned, on the
    # issues it captured: a drifted issue is refused, or accepted and recorded, and task
    # text that cannot be verified is recorded (#96). Neither recording changes the plan
    # (plan_hash covers what Updraft is sent, not these), so the preflight's still holds.
    check_manifest(bench)
    if bench.get("suite"):
        accept = (spec or {}).get("accept_issue_drift") is True
        checked = check_issues(bench, updraft.catalog(), accept=accept)
        if checked is not bench:
            bench = store.save(checked, expected_version=bench["version"])
    done = store.cells(run_id)
    started = pass_id is not None and any(
        r.get("pass") == pass_id and r.get("plan") == plan for r in done.values()
    )
    if started:
        require_plan(bench, plan)
    else:
        result = _preflight(bench, store, updraft, jobs, done)
        require_clearance(result, (spec or {}).get("acknowledge"), plan)
    # Frozen first, so no case's start can change once any attempt to start it is made; the
    # bench frozen (read again after a lost race) must still be the plan cleared.
    bench = freeze_cases(bench, store, lambda current: require_plan(current, plan))
    result = run_bench(bench, store, updraft, pass_id=pass_id, plan=plan)
    if bench.get("suite"):
        result["task_unverified"] = bench.get("task_unverified") or {}
    return result


@router.post("/benches/{run_id}/cases/{case_id}/validate")
def validate_case(
    run_id: str,
    case_id: str,
    spec: dict[str, Any] = Body(...),
    store: BenchStore = Depends(get_bench_store),
    updraft: UpdraftClient = Depends(get_updraft),
) -> dict[str, Any]:
    """Ask Updraft to run a case's hidden tests at ``base`` (they must fail) and at
    ``reference`` (they must pass every expected test), with no agent; kept on the case."""
    bench = store.require(run_id)
    body = validation_body(bench, case_id, spec.get("base"), spec.get("reference"))
    answer = updraft.validate(body)
    # Updraft may answer with a finished result at once (the same suite and commits were
    # validated before): it pins the case just as a refresh would.
    prior = next((c.get("validation") or {} for c in bench["cases"] if c["id"] == case_id), {})
    return _view(
        save_validation(store, run_id, case_id, answer, body, prior=prior.get("id")), store
    )


@router.post("/benches/{run_id}/cases/{case_id}/validation/refresh")
def refresh_validation(
    run_id: str,
    case_id: str,
    store: BenchStore = Depends(get_bench_store),
    updraft: UpdraftClient = Depends(get_updraft),
) -> dict[str, Any]:
    """Read a case's validation from Updraft again, and keep what it says now."""
    bench = store.require(run_id)
    case = next((c for c in bench["cases"] if c["id"] == case_id), None)
    validation = (case or {}).get("validation")
    if not validation:
        raise BadRequestError("That case has not been validated")
    if validation.get("state") == "finished":
        return _view(bench, store)
    answer = updraft.validation(validation["id"])
    return _view(
        save_validation(store, run_id, case_id, answer, refreshing=validation["id"]), store
    )
