"""``/benches``: benchmarks built, appended to and run from the app.

The report of a bench's results stays where every benchmark run's is,
``GET /agent-jobs/benchmarks/{run_id}``; it reads the stored bench, so it knows
every cell dispatched. See :mod:`nimbus.agentjobs.benches` for the rules.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends

from nimbus.agentjobs.benches import (
    ID,
    BenchStore,
    UpdraftClient,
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
from nimbus.agentjobs.suites import check_issues, check_manifest, ensure_open
from nimbus.config import Settings, get_settings
from nimbus.errors import AppError, BadRequestError
from nimbus.evals.ddb_reader import build_table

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
    if not settings.updraft_api_url:
        raise UpdraftUnavailableError(
            "This stack is not connected to Updraft (deploy it with UpdraftApiId)"
        )
    return UpdraftClient(settings.updraft_api_url, settings.aws_region)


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


@router.post("/benches/{run_id}/dispatch")
def dispatch_bench(
    run_id: str,
    spec: dict[str, Any] | None = Body(None),
    store: BenchStore = Depends(get_bench_store),
    updraft: UpdraftClient = Depends(get_updraft),
) -> dict[str, Any]:
    """Send the cells not yet dispatched, a batch at a time: call again with the same
    ``pass`` while ``remaining``; each cell is tried at most once in a pass."""
    pass_id = (spec or {}).get("pass")
    if pass_id is not None and (not isinstance(pass_id, str) or not ID.fullmatch(pass_id)):
        raise BadRequestError("pass must be an id (letters, digits, '_', '.', '-')")
    # Frozen first, so no case's start can change once any attempt to start it is made.
    bench = store.require(run_id)
    # A run launched from a suite version sends exactly what its manifest planned, on the
    # issues it captured: a drifted issue is refused, or accepted and recorded.
    check_manifest(bench)
    if bench.get("suite"):
        accept = (spec or {}).get("accept_issue_drift") is True
        checked = check_issues(bench, updraft.catalog(), accept=accept)
        if checked is not bench:
            bench = store.save(checked, expected_version=bench["version"])
    bench = freeze_cases(bench, store)
    result = run_bench(bench, store, updraft, pass_id=pass_id)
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
