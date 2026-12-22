"""``/suites``: immutable benchmark suite versions, and benchmarks launched from them (#96).

See :mod:`nimbus.agentjobs.suites` for what a version holds and why it never changes.
A launched benchmark is a bench (``/benches/{benchmark_id}``): it is dispatched, resumed
and reported as every bench is.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Request

from nimbus.agentjobs.benches import BenchStore, UpdraftClient, UpdraftUnavailableError, progress
from nimbus.agentjobs.evidence import record_validation, recorder
from nimbus.agentjobs.suites import (
    SuiteStore,
    content_of,
    from_bench,
    launch_bench,
    parse_document,
    revise,
    runs_of,
    suite_id_ok,
)
from nimbus.agentjobs.updraft import UpdraftInstallationError
from nimbus.agentjobs.validations import ValidationStore
from nimbus.config import Settings, get_settings
from nimbus.errors import BadRequestError
from nimbus.evals.ddb_reader import build_table
from nimbus.routers.benches import (
    BenchesUnavailableError,
    get_bench_store,
    get_updraft,
    get_validation_store,
)
from nimbus.tenants import Tenant, get_tenant

router = APIRouter(tags=["suites"])


def get_suite_store(
    settings: Settings = Depends(get_settings), tenant: Tenant = Depends(get_tenant)
) -> SuiteStore:
    if not settings.eval_table:
        raise BenchesUnavailableError(
            "Suites are stored in the deployed table; this server has none configured"
        )
    return SuiteStore(build_table(settings.eval_table, settings.aws_region), tenant=tenant.id)


def get_optional_updraft(
    settings: Settings = Depends(get_settings), tenant: Tenant = Depends(get_tenant)
) -> UpdraftClient | None:
    """Updraft, when this stack is connected to it: a snapshot reads issue titles there."""
    try:
        return get_updraft(settings, tenant)
    except (UpdraftUnavailableError, UpdraftInstallationError):
        return None


def _revision(value: str) -> int | None:
    """A revision number, or ``None`` for ``latest``."""
    if value == "latest":
        return None
    if not value.isdigit() or int(value) < 1:
        raise BadRequestError("revision must be a number from 1, or latest")
    return int(value)


@router.get("/suites")
def list_suites(store: SuiteStore = Depends(get_suite_store)) -> dict[str, Any]:
    """Each suite's latest version (without its tasks), most recently revised first."""
    return {"items": store.list()}


@router.post("/suites", status_code=201)
def save_suite(
    spec: dict[str, Any] = Body(...),
    store: SuiteStore = Depends(get_suite_store),
    benches: BenchStore = Depends(get_bench_store),
    updraft: UpdraftClient | None = Depends(get_optional_updraft),
) -> dict[str, Any]:
    """A new version of ``suite_id`` (its first, or its next revision) from exactly one of:
    ``bench`` (a stored benchmark's tasks), ``from`` (``{suite_id, revision}``: a clone or a new
    revision) or ``document`` (an exported version: import). ``difficulty``, ``tags`` and
    ``drop`` change tasks on the way. Content identical to the latest revision returns it
    (``created`` false)."""
    suite_id = suite_id_ok(spec.get("suite_id"))
    sources = [key for key in ("bench", "from", "document") if spec.get(key) is not None]
    if len(sources) != 1:
        raise BadRequestError("Give exactly one of bench, from or document")
    source = sources[0]
    if source == "bench":
        # Issue titles come from the catalog, when Updraft is connected.
        bench = benches.require(str(spec["bench"]))
        catalog = updraft.catalog(bench["repository"]) if updraft is not None else None
        content = from_bench(bench, catalog)
        kind, ref = "bench", str(spec["bench"])
    elif source == "from":
        origin = spec["from"] if isinstance(spec["from"], dict) else {}
        version = store.require(
            suite_id_ok(origin.get("suite_id")), _revision(str(origin.get("revision", "latest")))
        )
        content = content_of(version)
        kind, ref = "clone", f"{version['suite_id']}@{version['revision']}"
    else:
        content, kind, ref = parse_document(spec["document"]), "import", None
    for key in ("difficulty", "tags"):
        if spec.get(key) is not None and not isinstance(spec[key], dict):
            raise BadRequestError(f"{key} must map task ids to values")
    drop = spec.get("drop") or []
    if not isinstance(drop, list):
        raise BadRequestError("drop must be a list of task ids")
    if spec.get("difficulty") or spec.get("tags") or drop:
        content = revise(
            content, difficulty=spec.get("difficulty"), tags=spec.get("tags"), drop=drop
        )
    version, created = store.save(
        suite_id, content, source=kind, source_ref=ref, description=spec.get("description")
    )
    return {**version, "created": created}


@router.get("/suites/{suite_id}")
def get_suite(suite_id: str, store: SuiteStore = Depends(get_suite_store)) -> dict[str, Any]:
    """Every revision of a suite (without tasks), oldest first."""
    revisions = store.revisions(suite_id)
    if not revisions:
        store.require(suite_id)
    return {
        "suite_id": suite_id,
        "revisions": [
            {**{k: v for k, v in r.items() if k != "tasks"}, "task_count": len(r["tasks"])}
            for r in revisions
        ],
    }


@router.get("/suites/{suite_id}/revisions/{revision}")
def get_version(
    suite_id: str, revision: str, store: SuiteStore = Depends(get_suite_store)
) -> dict[str, Any]:
    """One version, whole: this is the export document (``POST /suites`` imports it)."""
    return store.require(suite_id, _revision(revision))


@router.get("/suites/{suite_id}/revisions/{revision}/runs")
def get_version_runs(
    suite_id: str,
    revision: str,
    store: SuiteStore = Depends(get_suite_store),
    benches: BenchStore = Depends(get_bench_store),
) -> dict[str, Any]:
    """The benchmarks launched from this version's tasks (under any suite id)."""
    version = store.require(suite_id, _revision(revision))
    return {"hash": version["hash"], "items": runs_of(benches, version["hash"])}


@router.post("/suites/{suite_id}/revisions/{revision}/validations")
def post_validation(
    suite_id: str,
    revision: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    store: SuiteStore = Depends(get_suite_store),
    validations: ValidationStore = Depends(get_validation_store),
) -> dict[str, Any]:
    """Record one task's validation evidence, held to the task's fixture in this version.
    A validation is of a fixture, not of a version: every bench or version whose task has
    exactly this fixture is validated by it. Runs nothing."""
    version = store.require(suite_id, _revision(revision))
    return record_validation(
        validations,
        repository=version["repository"],
        default_grading=version.get("grading"),
        tasks=version["tasks"],
        body=body,
        recorded_by=recorder(getattr(request.state, "user", None)),
        recorded_for={
            "suite_id": version["suite_id"],
            "revision": version["revision"],
            "hash": version["hash"],
        },
    )


@router.post("/suites/{suite_id}/revisions/{revision}/launch", status_code=201)
def launch(
    suite_id: str,
    revision: str,
    spec: dict[str, Any] = Body(...),
    store: SuiteStore = Depends(get_suite_store),
    benches: BenchStore = Depends(get_bench_store),
    updraft: UpdraftClient = Depends(get_updraft),
) -> dict[str, Any]:
    """A new benchmark of this version's tasks. Dispatch it with
    ``POST /benches/{benchmark_id}/dispatch``."""
    version = store.require(suite_id, _revision(revision))
    created = benches.create(launch_bench(version, spec, updraft.catalog(version["repository"])))
    return {**created, "progress": progress(created, benches)}
