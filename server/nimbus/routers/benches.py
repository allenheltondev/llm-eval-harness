"""``/benches``: benchmarks built, appended to and run from the app.

The report of a bench's results stays where every benchmark's is,
``GET /agent-jobs/benchmarks/{benchmark_id}``; it reads the stored bench, so it knows
every cell dispatched. See :mod:`nimbus.agentjobs.benches` for the rules.

No route runs a hidden test: ``POST .../validate`` and ``POST .../grade`` start the machines
that do, and record what those found (:mod:`nimbus.agentjobs.validation_runs`,
:mod:`nimbus.agentjobs.grade_runs`). No route takes a validation or a grade from a caller.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from nimbus.agentjobs import fixtures
from nimbus.agentjobs.benches import (
    ID,
    MAX_CELLS,
    BenchStore,
    UpdraftClient,
    UpdraftError,
    UpdraftUnavailableError,
    add_task,
    add_team,
    new_bench,
    progress,
    replace_fixture,
    run_bench,
)
from nimbus.agentjobs.dispatches import Dispatches, confirm_source
from nimbus.agentjobs.evidence import (
    MAX_JUSTIFICATION,
    GradesBody,
    grading_definitions,
    record_grades,
    recorder,
    task_statuses,
)
from nimbus.agentjobs.grade_runs import request_grades
from nimbus.agentjobs.grades import GradeStore, attach
from nimbus.agentjobs.ingestion import ingestion
from nimbus.agentjobs.preflight import (
    HISTORY_DAYS,
    cell_blocks,
    preflight,
    task_validations,
    team_history,
)
from nimbus.agentjobs.retries import MAX_CELLS_PER_RETRY, request_retries
from nimbus.agentjobs.store import AgentJobStore
from nimbus.agentjobs.sync import GRADE_SYNC_BUDGET_SECONDS, sync_jobs, with_stored
from nimbus.agentjobs.teams import require_runnable
from nimbus.agentjobs.updraft_key import current_key, require_owned
from nimbus.agentjobs.validation_runs import (
    MicrovmStarter,
    RunStore,
    Starter,
    latest_failure,
    request_validations,
)
from nimbus.agentjobs.validations import ValidationStore, is_ok
from nimbus.config import Settings, get_settings
from nimbus.errors import AppError, BadRequestError
from nimbus.evals.ddb_reader import build_table
from nimbus.routers.agent_jobs import (
    MAX_WINDOW_DAYS,
    AgentJobsUnavailableError,
    get_agent_job_store,
    get_optional_bench_store,
)
from nimbus.tenants import Tenant, get_tenant

router = APIRouter(tags=["benches"])

#: Updraft as a grading reaches it, or why it cannot be asked.
GradingUpdraft = UpdraftClient | AppError


class BenchesUnavailableError(AppError):
    status_code = 400
    code = "agent_jobs_unavailable"


def get_bench_store(
    settings: Settings = Depends(get_settings), tenant: Tenant = Depends(get_tenant)
) -> BenchStore:
    if not settings.eval_table:
        raise BenchesUnavailableError(
            "Benchmarks are stored in the deployed table; this server has none configured"
        )
    return BenchStore(build_table(settings.eval_table, settings.aws_region), tenant=tenant.id)


def get_updraft(
    settings: Settings = Depends(get_settings), tenant: Tenant = Depends(get_tenant)
) -> UpdraftClient:
    """Updraft at its URL with this installation's API key."""
    stored = current_key(settings, tenant.id) if settings.updraft_url else None
    if settings.updraft_url and stored is not None:
        return UpdraftClient(settings.updraft_url, api_key=require_owned(stored.checked(), tenant))
    if settings.updraft_url:
        raise UpdraftUnavailableError(
            "This stack knows Updraft's URL but has no API key: set one under Settings",
            detail={"missing": "api_key"},
        )
    raise UpdraftUnavailableError(
        "This server is not connected to Updraft (set NIMBUS_UPDRAFT_URL and an API key)",
        detail={"missing": "url"},
    )


def get_grading_updraft(
    settings: Settings = Depends(get_settings), tenant: Tenant = Depends(get_tenant)
) -> GradingUpdraft:
    """Updraft, or why it cannot be asked: grading goes on without it."""
    try:
        return get_updraft(settings, tenant)
    except AppError as exc:
        return exc


def get_validation_store(store: BenchStore = Depends(get_bench_store)) -> ValidationStore:
    """Validation records, on the benches' own table."""
    return ValidationStore(store.table, tenant=store.tenant)


def get_run_store(store: BenchStore = Depends(get_bench_store)) -> RunStore:
    """The validations this stack ran, on the benches' own table."""
    return RunStore(store.table, tenant=store.tenant)


def get_validation_starter(settings: Settings = Depends(get_settings)) -> Starter | None:
    """What starts a validation, when this stack has a machine for it."""
    image = settings.bench_validator_microvm_image
    role = settings.bench_validator_microvm_role
    log_group = settings.bench_validator_microvm_log_group
    if not (image and role and log_group):
        return None
    return MicrovmStarter(image, role, log_group, settings.aws_region)


def _view(
    bench: dict[str, Any], store: BenchStore, validations: ValidationStore | None = None
) -> dict[str, Any]:
    """The bench with its progress and, for each graded task, its validation status (a task
    is validated only by an ``ok`` record of exactly its current fixture)."""
    view = {**bench, "progress": progress(bench, store)}
    if validations is not None and any(t.get("hidden_tests") for t in bench["tasks"]):
        statuses = task_statuses(
            validations, bench["repository"], bench["tasks"], bench.get("grading")
        )
        view["tasks"] = [
            {**task, "validation": statuses[task["id"]]} if task["id"] in statuses else task
            for task in bench["tasks"]
        ]
    return view


def _records(bench: dict[str, Any], validations: ValidationStore, runs: RunStore) -> dict[str, Any]:
    """Each graded task's validation key and whether it is validated; of one that is not,
    how this stack's own run of it stands, if it had one."""
    keys = [
        key
        for task in bench["tasks"]
        if (key := fixtures.validation_key(bench["repository"], task, bench.get("grading")))
    ]
    records = validations.current_many(keys)
    found = task_validations(bench, records)
    waiting = {key: latest_failure(runs.get(key)) for key in records if not is_ok(records[key])}
    return {
        task_id: {**entry, "validate_bench": waiting[entry["key"]]}
        if waiting.get(entry["key"])
        else entry
        for task_id, entry in found.items()
    }


@router.get("/benchmark-catalog")
def get_catalog(
    repository: str | None = Query(default=None, max_length=201),
    updraft: UpdraftClient = Depends(get_updraft),
) -> dict[str, Any]:
    """What Updraft can run: its teams and repositories and, for ``repository`` (or the
    only one it has), that repository's workflows (with their actors) and issues."""
    return updraft.catalog(repository)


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
    """A new, empty bench on one of the workflows of ``repository`` (Updraft's only
    repository when left out)."""
    repository = spec.get("repository")
    catalog = updraft.catalog(repository if isinstance(repository, str) else None)
    return _view(store.create(new_bench(spec, catalog)), store)


@router.get("/benches/{benchmark_id}")
def get_bench(
    benchmark_id: str,
    store: BenchStore = Depends(get_bench_store),
    validations: ValidationStore = Depends(get_validation_store),
) -> dict[str, Any]:
    return _view(store.require(benchmark_id), store, validations)


@router.post("/benches/{benchmark_id}/teams")
def post_team(
    benchmark_id: str,
    spec: dict[str, Any] = Body(...),
    store: BenchStore = Depends(get_bench_store),
    updraft: UpdraftClient = Depends(get_updraft),
) -> dict[str, Any]:
    """Add a team (an Updraft pool) as an arm. It runs every task already there on the next
    dispatch. A team Updraft's catalog says it would not run (no such pool, or none of its
    agents enabled) is refused; with the catalog unreadable it is left to the preflight."""
    bench = store.require(benchmark_id)
    changed = add_team(bench, spec.get("name"))
    if changed is bench:
        return _view(bench, store)
    require_runnable([spec["name"]], _catalog(updraft, bench["repository"]))
    return _view(store.save(changed, expected_version=bench["version"]), store)


@router.post("/benches/{benchmark_id}/tasks")
def post_task(
    benchmark_id: str,
    spec: dict[str, Any] = Body(...),
    store: BenchStore = Depends(get_bench_store),
    validations: ValidationStore = Depends(get_validation_store),
) -> dict[str, Any]:
    """Add a task (every arm runs it on the next dispatch), or change a task's tags. A task
    may carry a grading fixture (base, hidden tests by ref and commit, reference, faults,
    grading), which changes later only as :func:`post_fixture` does."""
    bench = store.require(benchmark_id)
    changed = add_task(bench, spec)
    return _view(store.save(changed, expected_version=bench["version"]), store, validations)


def _history(
    jobs: AgentJobStore | None, teams: list[str], benches: BenchStore | None
) -> dict[str, Any]:
    """The teams' cost and duration per job over the last :data:`HISTORY_DAYS` days, but for
    those a retry superseded in any benchmark (one that never ran would make a team look
    cheap); none known on a server without stored jobs."""
    if jobs is None:
        return team_history([], teams)
    now = datetime.now(UTC)
    found, _ = jobs.between(now - timedelta(days=HISTORY_DAYS), now)
    return team_history(benches.without_superseded(found) if benches else found, teams)


def _catalog(updraft: UpdraftClient, repository: str) -> dict[str, Any] | None:
    try:
        return updraft.catalog(repository)
    except UpdraftError:
        return None


def _preflight(
    bench: dict[str, Any],
    store: BenchStore,
    updraft: UpdraftClient,
    jobs: AgentJobStore | None,
    validations: ValidationStore,
    runs: RunStore,
    done: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The bench's preflight (:mod:`nimbus.agentjobs.preflight`). Reads only."""
    return preflight(
        bench,
        store.records(bench["benchmark_id"]) if done is None else done,
        catalog=_catalog(updraft, bench["repository"]),
        history=_history(jobs, list(bench["teams"]), store),
        max_cells=MAX_CELLS,
        validations=_records(bench, validations, runs),
    )


@router.post("/benches/{benchmark_id}/preflight")
def preflight_bench(
    benchmark_id: str,
    store: BenchStore = Depends(get_bench_store),
    updraft: UpdraftClient = Depends(get_updraft),
    jobs: AgentJobStore | None = Depends(get_agent_job_store),
    validations: ValidationStore = Depends(get_validation_store),
    runs: RunStore = Depends(get_run_store),
) -> dict[str, Any]:
    """What a dispatch now would send and may cost, and what Updraft would refuse. Writes
    nothing and dispatches nothing. A gated bench's blockers (an unvalidated fixture, an
    unusable pinned base, an unlabeled issue, a team that is not one agent when the bench
    requires that) are the cells dispatch will refuse."""
    return _preflight(store.require(benchmark_id), store, updraft, jobs, validations, runs)


@router.get("/benchmark-cost-history")
def cost_history(
    team: list[str] = Query(default_factory=list),
    jobs: AgentJobStore | None = Depends(get_agent_job_store),
    benches: BenchStore | None = Depends(get_optional_bench_store),
) -> dict[str, Any]:
    """Each team's cost and duration per job, from the stored jobs of the last
    :data:`HISTORY_DAYS` days (``nimbus bench run``'s preflight)."""
    if jobs is None:
        raise AgentJobsUnavailableError(
            "Agent jobs are stored in the deployed table; this server has none configured"
        )
    return {"history_days": HISTORY_DAYS, "teams": _history(jobs, team, benches)}


@router.post("/benches/{benchmark_id}/dispatch")
def dispatch_bench(
    benchmark_id: str,
    spec: dict[str, Any] | None = Body(None),
    store: BenchStore = Depends(get_bench_store),
    updraft: UpdraftClient = Depends(get_updraft),
    validations: ValidationStore = Depends(get_validation_store),
    runs: RunStore = Depends(get_run_store),
) -> dict[str, Any]:
    """Send the cells not yet dispatched, a batch at a time: call again with the same
    ``pass`` while ``remaining``; each cell is tried at most once in a pass. The cells the
    preflight blocks are not sent, with no override: in any bench those of a team Updraft
    would not run (it would refuse the other teams of the request too; not in a task and
    trial that may have started, which keep their own config), in a gated one also those its
    gates refuse. The rest go, and ``blocked`` says why these did not.

    With ``until_full``, a cell Updraft had no room for stays in the pass, and ``capacity``
    says to wait before calling again (:func:`run_bench`)."""
    pass_id = (spec or {}).get("pass")
    if pass_id is not None and (not isinstance(pass_id, str) or not ID.fullmatch(pass_id)):
        raise BadRequestError("pass must be an id (letters, digits, '_', '.', '-')")
    until_full = (spec or {}).get("until_full", False)
    if not isinstance(until_full, bool):
        raise BadRequestError("until_full must be true or false")
    bench = store.require(benchmark_id)
    catalog = _catalog(updraft, bench["repository"])
    # Read once: a run another dispatch starts from here on is found as it is recorded.
    done = store.records(benchmark_id)
    blocked = cell_blocks(
        bench,
        done,
        catalog=catalog,
        validations=_records(bench, validations, runs),
    )
    return run_bench(
        bench,
        store,
        updraft,
        pass_id=pass_id,
        blocked=blocked,
        until_full=until_full,
        catalog=catalog,
        done=done,
    )


class RetryCell(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1, max_length=64)
    team: str = Field(min_length=1, max_length=64)
    trial: int = Field(ge=1)


class RetryBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cells: list[RetryCell] = Field(min_length=1, max_length=MAX_CELLS_PER_RETRY)
    reason: str = Field(min_length=1, max_length=MAX_JUSTIFICATION, pattern=r"\S")
    force: bool = False


@router.post("/benches/{benchmark_id}/retry")
def retry_cells(
    benchmark_id: str,
    request: Request,
    body: RetryBody,
    idempotency_key: str | None = Header(default=None, max_length=128),
    store: BenchStore = Depends(get_bench_store),
    jobs: AgentJobStore | None = Depends(get_agent_job_store),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Supersede the finished jobs of some cells, so that the next dispatch sends exactly
    those cells again, each as a new Updraft job (:mod:`nimbus.agentjobs.retries`). Answers
    per cell, and starts nothing itself."""
    jobs = _require_jobs(jobs)
    bench = store.require(benchmark_id)
    grades = GradeStore(jobs.table, tenant=store.tenant).of(benchmark_id)
    return request_retries(
        bench,
        [(cell.task_id, cell.team, cell.trial) for cell in body.cells],
        reason=body.reason.strip(),
        force=body.force,
        benches=store,
        jobs=attach(_stored_jobs(bench, jobs), grades),
        limit=settings.bench_max_cell_retries,
        requested_by=recorder(getattr(request.state, "user", None)),
        idempotency_key=idempotency_key,
    )


class FixtureBody(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    task_id: str = Field(min_length=1, max_length=64)
    stored_fixture: str = Field(pattern=r"^[0-9a-f]{64}$")
    hidden_tests: dict[str, Any] | None = None
    reason: str = Field(min_length=1, max_length=MAX_JUSTIFICATION)


@router.post("/benches/{benchmark_id}/fixture")
def post_fixture(
    benchmark_id: str,
    body: FixtureBody,
    request: Request,
    store: BenchStore = Depends(get_bench_store),
    validations: ValidationStore = Depends(get_validation_store),
) -> dict[str, Any]:
    """Grade a task by a corrected fixture, when its hidden tests were at fault. The new one must
    already be validated for this task: same repository, base and image. The task's earlier
    grades stop counting at once and stay in its jobs' history; ``POST .../grade`` then grades
    the same heads again. Changes no job and no merge decision, and grades nothing itself."""
    bench = store.require(benchmark_id)
    changed, task = replace_fixture(
        bench,
        body.task_id,
        stored_fixture=body.stored_fixture,
        hidden_tests=body.hidden_tests,
        reason=body.reason,
        by=recorder(getattr(request.state, "user", None)),
    )
    key = fixtures.validation_key(bench["repository"], task, bench.get("grading"))
    if key is None or not is_ok(validations.current(key)):
        raise BadRequestError(
            "Nothing was replaced: that fixture has no ok validation on this task's repository, "
            "base commit, image and command. Validate it on another bench first (validate_bench)",
            detail={"task_id": body.task_id, "validation": key},
        )
    saved = store.save(changed, expected_version=bench["version"])
    return {
        "benchmark_id": benchmark_id,
        "task_id": body.task_id,
        "stored_fixture": task["stored_fixture"],
        "validation": key,
        "replaced": saved["tasks"][[t["id"] for t in saved["tasks"]].index(body.task_id)][
            "fixture_history"
        ][-1],
    }


class ValidateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str | None = Field(default=None, min_length=1, max_length=64)
    rerun: bool = False


class SyncBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str | None = Field(default=None, min_length=1, max_length=64)


class SourceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stack: str = Field(min_length=1, max_length=128)


class GradeBody(ValidateBody):
    regrade_reason: str | None = Field(
        default=None, min_length=1, max_length=MAX_JUSTIFICATION, pattern=r"\S"
    )
    after: str | None = Field(default=None, min_length=1, max_length=512)


@router.post("/benches/{benchmark_id}/validate")
def validate_bench(
    benchmark_id: str,
    request: Request,
    body: ValidateBody | None = Body(None),
    store: BenchStore = Depends(get_bench_store),
    validations: ValidationStore = Depends(get_validation_store),
    runs: RunStore = Depends(get_run_store),
    starter: Starter | None = Depends(get_validation_starter),
) -> dict[str, Any]:
    """Validate the bench's hidden tests (or ``task_id``'s) on this stack, on a machine
    started for each fixture that has no ``ok``
    evidence yet. Answers at once with where each task stands; ask again to follow it. A
    validated task runs nothing, one being validated is not started twice, and one that
    failed says at which gate until ``rerun``. An ``ok`` is
    recorded as evidence; a failure records no evidence. Calls no model."""
    body = body or ValidateBody()
    return request_validations(
        store.require(benchmark_id),
        task_id=body.task_id,
        rerun=body.rerun,
        validations=validations,
        runs=runs,
        starter=starter,
        requested_by=recorder(getattr(request.state, "user", None)),
    )


def _stored_jobs(bench: dict[str, Any], jobs: AgentJobStore) -> list[dict[str, Any]]:
    """The bench's jobs as the report reads them: from its creation, with a day of slack."""
    until = datetime.now(UTC)
    created = datetime.fromisoformat(bench["created_at"]) - timedelta(days=1)
    since = max(created, until - timedelta(days=MAX_WINDOW_DAYS))
    return jobs.of_benchmark(bench["benchmark_id"], since, until)


def _require_jobs(jobs: AgentJobStore | None) -> AgentJobStore:
    if jobs is None:
        raise BenchesUnavailableError(
            "Jobs are stored in the deployed table; this server has none configured"
        )
    return jobs


def _require_task(bench: dict[str, Any], task_id: str | None) -> None:
    if task_id is not None and task_id not in {task["id"] for task in bench["tasks"]}:
        raise BadRequestError("The bench has no such task", detail={"task_id": task_id})


@router.post("/benches/{benchmark_id}/sync")
def sync_bench(
    benchmark_id: str,
    body: SyncBody | None = Body(None),
    store: BenchStore = Depends(get_bench_store),
    updraft: UpdraftClient = Depends(get_updraft),
    jobs: AgentJobStore | None = Depends(get_agent_job_store),
    tenant: Tenant = Depends(get_tenant),
) -> dict[str, Any]:
    """Ask Updraft about the bench's dispatched jobs (or ``task_id``'s) that are not on record
    here, and store the finished ones as their ``Job Finished`` event would have been. Starts
    no job. ``not_asked`` counts the jobs there was no time for: call again."""
    task_id = body.task_id if body else None
    jobs = _require_jobs(jobs)
    bench = store.require(benchmark_id)
    _require_task(bench, task_id)
    known = _stored_jobs(bench, jobs)
    answer, fetched = sync_jobs(bench, store, known, jobs, updraft, task_id=task_id)
    answer["ingestion"] = ingestion(
        Dispatches.load(bench, store),
        with_stored(known, fetched),
        jobs,
        installations=tenant.installations,
        task_id=task_id,
    )
    return answer


@router.post("/benches/{benchmark_id}/source")
def confirm_bench_source(
    benchmark_id: str,
    request: Request,
    body: SourceBody,
    store: BenchStore = Depends(get_bench_store),
    jobs: AgentJobStore | None = Depends(get_agent_job_store),
) -> dict[str, Any]:
    """Confirm which Updraft stack the bench was dispatched to, where Updraft cannot say: its
    jobs came as events and Updraft no longer has them. Only a stack that sent stored jobs of
    the bench's dispatches is taken, and a source on record is never replaced. Asks Updraft
    nothing."""
    jobs = _require_jobs(jobs)
    bench = store.require(benchmark_id)
    by = recorder(getattr(request.state, "user", None))
    return confirm_source(bench, store, _stored_jobs(bench, jobs), body.stack, by)


@router.post("/benches/{benchmark_id}/grade")
def grade_bench(
    benchmark_id: str,
    request: Request,
    body: GradeBody | None = Body(None),
    store: BenchStore = Depends(get_bench_store),
    validations: ValidationStore = Depends(get_validation_store),
    runs: RunStore = Depends(get_run_store),
    starter: Starter | None = Depends(get_validation_starter),
    updraft: GradingUpdraft = Depends(get_grading_updraft),
    jobs: AgentJobStore | None = Depends(get_agent_job_store),
    tenant: Tenant = Depends(get_tenant),
) -> dict[str, Any]:
    """Grade the bench's finished jobs (or ``task_id``'s) by their hidden tests on this stack,
    on a MicroVM started for each job with no grade of its
    head under its task's current validation. Answers at once with where each job stands, and
    records the grades that are ready; ask again to follow it. Replaces only a stale grade,
    and only for a ``regrade_reason``. First asks Updraft about the dispatched jobs not on
    record here, as ``POST .../sync`` does: ``sync`` says how that went (it never fails the
    grading), and ``ingestion`` which jobs still cannot be graded. Calls no model."""
    body = body or GradeBody()
    jobs = _require_jobs(jobs)
    bench = store.require(benchmark_id)
    grades = GradeStore(jobs.table, tenant=store.tenant)
    by = recorder(getattr(request.state, "user", None))

    def record(entries: list[dict[str, Any]], reason: str | None) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for at in range(0, len(entries), fixtures.MAX_GRADES_PER_REQUEST):
            batch = entries[at : at + fixtures.MAX_GRADES_PER_REQUEST]
            given = [{k: v for k, v in each.items() if k != "replaces"} for each in batch]
            results += record_grades(
                benchmark_id=benchmark_id,
                bench=bench,
                body=GradesBody.model_validate(
                    {"grades": given, "regrade": reason is not None, "justification": reason}
                ),
                jobs=jobs,
                grades=grades,
                validations=validations,
                recorded_by=by,
                replaces={each["job"]: each["replaces"] for each in batch if "replaces" in each},
            )["results"]
        return results

    finished = _stored_jobs(bench, jobs)
    if isinstance(updraft, AppError):
        synced: dict[str, Any] = {"asked": 0, "stored": 0, "error": updraft.message}
    else:
        synced, fetched = sync_jobs(
            bench,
            store,
            finished,
            jobs,
            updraft,
            task_id=body.task_id,
            budget=GRADE_SYNC_BUDGET_SECONDS,
        )
        finished = with_stored(finished, fetched)
    known = Dispatches.load(bench, store)
    answer = request_grades(
        bench,
        task_id=body.task_id,
        rerun=body.rerun,
        regrade_reason=body.regrade_reason,
        after=body.after,
        # None that may be another Updraft stack's.
        jobs=known.verified(finished),
        grades=grades.of(benchmark_id),
        definitions=grading_definitions(benchmark_id, bench, grades, validations),
        validations=validations,
        runs=runs,
        starter=starter,
        record=record,
        requested_by=by,
    )
    answer["sync"] = synced
    answer["ingestion"] = ingestion(
        known,
        finished,
        jobs,
        installations=tenant.installations,
        task_id=body.task_id,
    )
    return answer
