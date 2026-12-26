"""``/agent-jobs``: finished Updraft jobs, and how their models compare.

Read-only but for a benchmark's grades (``PUT .../grades``), which Nimbus measures itself
(:mod:`nimbus.agentjobs.grades`).

The jobs are written by the ingest Lambda (:mod:`nimbus.agentjobs.lambda_app`)
into the shared table; a server without that table (``NIMBUS_EVAL_TABLE`` unset,
e.g. a laptop on SQLite) has none to serve and answers 400 ``agent_jobs_unavailable``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from nimbus.agentjobs.benches import BenchStore, pinned_base, progress, tag_summary
from nimbus.agentjobs.benchmark import BENCHMARK_ID as BENCHMARK_ID_PATTERN
from nimbus.agentjobs.benchmark import MAX_TRIALS, benchmark_report, comparability, list_runs
from nimbus.agentjobs.compare import DEFAULT_KIND, GroupBy, compare_jobs
from nimbus.agentjobs.evidence import GradesBody, grading_definitions, record_grades, recorder
from nimbus.agentjobs.grades import GradeStore, GradingRequest, attach
from nimbus.agentjobs.production import benchmark_context, production_comparison
from nimbus.agentjobs.store import AgentJobStore
from nimbus.agentjobs.trajectory import compare_attempts, select_benchmark_attempt
from nimbus.agentjobs.trajectory_analysis import analyze, export_analysis
from nimbus.agentjobs.validations import ValidationStore
from nimbus.config import Settings, get_settings
from nimbus.errors import AppError, BadRequestError, NotFoundError
from nimbus.evals.ddb_reader import build_table
from nimbus.schemas.runs import RunDetail
from nimbus.spend import principal_from_claims
from nimbus.store.repo import HistoryRepo, get_repo

router = APIRouter(tags=["agent-jobs"])

#: The comparison's window when none is given, and the longest one allowed.
DEFAULT_WINDOW_DAYS = 30
MAX_WINDOW_DAYS = 366
#: ``?kind=all``: compare every kind mixed together (an explicit opt-in).
ALL_KINDS = "all"
#: The kinds ``?kind=`` accepts: Updraft's job kinds (src/db/stats.ts), or
#: ``all``. Anything else -- a blank ``?kind=`` included -- is a 422, so mixing
#: kinds can only ever be asked for by name.
KindParam = Literal["implement", "revision", "review", "all"]


class AgentJobsUnavailableError(AppError):
    status_code = 400
    code = "agent_jobs_unavailable"


def get_agent_job_store(settings: Settings = Depends(get_settings)) -> AgentJobStore | None:
    """FastAPI dependency: the store, or ``None`` when this server has no table."""
    if not settings.eval_table:
        return None
    return AgentJobStore(
        build_table(settings.eval_table, settings.aws_region),
        retention_days=settings.history_retention_days,
    )


def get_optional_bench_store(settings: Settings = Depends(get_settings)) -> BenchStore | None:
    """The stored benches (nimbus.agentjobs.benches), or ``None`` without a table."""
    if not settings.eval_table:
        return None
    return BenchStore(build_table(settings.eval_table, settings.aws_region))


def get_grade_store(
    store: AgentJobStore | None = Depends(get_agent_job_store),
) -> GradeStore | None:
    """Benchmark grades (nimbus.agentjobs.grades), on the jobs' own table; ``None`` without
    one."""
    return GradeStore(store.table) if store is not None else None


def _require(store: AgentJobStore | None) -> AgentJobStore:
    if store is None:
        raise AgentJobsUnavailableError(
            "Agent jobs are stored in the deployed table; this server has none configured"
        )
    return store


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _window(since: datetime | None, until: datetime | None) -> tuple[datetime, datetime]:
    """The ``[since, until]`` a route reads: default the last 30 days, validated."""
    end = _aware(until) if until else datetime.now(UTC)
    start = _aware(since) if since else end - timedelta(days=DEFAULT_WINDOW_DAYS)
    if start > end:
        raise BadRequestError(
            "`since` is after `until`",
            detail={"since": start.isoformat(), "until": end.isoformat()},
        )
    if end - start > timedelta(days=MAX_WINDOW_DAYS):
        raise BadRequestError(f"The window is at most {MAX_WINDOW_DAYS} days")
    return start, end


@router.get("/agent-jobs")
def list_agent_jobs(
    cursor: str | None = None,
    limit: int = Query(default=25, ge=1, le=100),
    store: AgentJobStore | None = Depends(get_agent_job_store),
) -> dict[str, Any]:
    """Finished agent jobs, newest first."""
    items, next_cursor = _require(store).page(limit=limit, cursor=cursor)
    return {"items": items, "next_cursor": next_cursor}


@router.get("/agent-jobs/compare")
def compare_agent_jobs(
    since: datetime | None = None,
    until: datetime | None = None,
    group_by: GroupBy = "model",
    repository: str | None = None,
    tenant_id: str | None = None,
    stack: str | None = None,
    kind: KindParam = Query(
        default=DEFAULT_KIND,
        description="Job kind to compare (implement, revision, review), or `all` to mix them.",
    ),
    include_routed: bool = False,
    include_benchmarks: bool = False,
    store: AgentJobStore | None = Depends(get_agent_job_store),
) -> dict[str, Any]:
    """Compare the models of jobs finished in a window (default: the last 30 days)."""
    store = _require(store)
    start, end = _window(since, until)
    jobs, truncated = store.between(start, end)
    comparison = compare_jobs(
        jobs,
        group_by=group_by,
        include_routed=include_routed,
        include_benchmarks=include_benchmarks,
        repository=repository,
        tenant_id=tenant_id,
        stack=stack,
        kind=None if kind == ALL_KINDS else kind,
    )
    comparison["window"] = {"since": start.isoformat(), "until": end.isoformat()}
    comparison["truncated"] = truncated
    if truncated:
        comparison["warnings"].append(
            "The window held more jobs than one comparison reads; the newest were left out. "
            "Narrow it with since/until."
        )
    return comparison


@router.get("/agent-jobs/benchmarks")
def list_benchmark_runs(
    since: datetime | None = None,
    until: datetime | None = None,
    stack: str | None = None,
    store: AgentJobStore | None = Depends(get_agent_job_store),
    benches: BenchStore | None = Depends(get_optional_bench_store),
) -> dict[str, Any]:
    """Benchmarks with jobs finished in a window (default: the last 30 days), and the
    benches built in the app, finished jobs or not."""
    store = _require(store)
    start, end = _window(since, until)
    jobs, truncated = store.between(start, end)
    items = list_runs(jobs, stack=stack)
    # Benches built in the app are benchmarks too, before any of their jobs has finished.
    known = {item["benchmark_id"]: item for item in items}
    for bench in benches.list() if benches is not None else []:
        if bench["benchmark_id"] in known:
            known[bench["benchmark_id"]]["stored"] = True
            continue
        items.append(
            {
                "benchmark_id": bench["benchmark_id"],
                "arms": sorted(bench["teams"]),
                "task_count": len(bench["tasks"]),
                "trials": bench["trials"],
                "jobs": 0,
                "first_finished_at": None,
                "last_finished_at": None,
                "created_at": bench["created_at"],
                "stored": True,
            }
        )
    return {
        "items": items,
        "window": {"since": start.isoformat(), "until": end.isoformat()},
        "truncated": truncated,
    }


@router.get("/agent-jobs/benchmark-comparison")
def compare_benchmarks(
    benchmark: list[str] = Query(
        default=[], description="A benchmark id (repeat for each); at least two are compared."
    ),
    stack: str | None = None,
    store: AgentJobStore | None = Depends(get_agent_job_store),
    benches: BenchStore | None = Depends(get_optional_bench_store),
    grades: GradeStore | None = Depends(get_grade_store),
) -> dict[str, Any]:
    """Whether benchmarks compare: the same tasks, each run on the same base commit and
    issue text (``ran``) everywhere, and one reviewer for all of them."""
    if len(dict.fromkeys(benchmark)) < 2:
        raise BadRequestError("Name at least two benchmarks to compare")
    reports = [
        get_benchmark_report(
            benchmark_id,
            since=None,
            until=None,
            stack=stack,
            arm=[],
            task=[],
            trials=None,
            store=store,
            benches=benches,
            grades=grades,
        )
        for benchmark_id in dict.fromkeys(benchmark)
    ]
    return comparability(reports)


@router.get("/agent-jobs/benchmarks/{benchmark_id}")
def get_benchmark_report(
    benchmark_id: str,
    since: datetime | None = None,
    until: datetime | None = None,
    stack: str | None = None,
    arm: list[str] = Query(
        default=[],
        description="An arm the benchmark dispatched (repeat the parameter for each); "
        "reported pending until its job finishes.",
    ),
    task: list[str] = Query(
        default=[],
        description="A task the benchmark dispatched (repeat the parameter for each); "
        "reported pending until its job finishes.",
    ),
    trials: int | None = Query(
        default=None,
        ge=1,
        le=MAX_TRIALS,
        description="How many times each task and arm was dispatched (default 1); "
        "each trial is reported pending until its job finishes.",
    ),
    store: AgentJobStore | None = Depends(get_agent_job_store),
    benches: BenchStore | None = Depends(get_optional_bench_store),
    grades: GradeStore | None = Depends(get_grade_store),
) -> dict[str, Any]:
    """A benchmark's arms, compared task by task (jobs finished in the window).

    Each job carries the grade ``nimbus bench grade`` recorded for it, if any.

    For a bench built in the app the stored bench says what was dispatched -- every arm,
    task and trial, pending until its job finishes -- and its tags group the tasks
    (``tags``), unless the request names arms, tasks or trials itself.
    """
    store = _require(store)
    bench = benches.get(benchmark_id) if benches is not None else None
    if bench is not None and since is None:
        # From the bench's creation (a day of slack), however long ago, up to the longest window.
        created = datetime.fromisoformat(bench["created_at"]) - timedelta(days=1)
        latest_start = _aware(until or datetime.now(UTC)) - timedelta(days=MAX_WINDOW_DAYS)
        since = max(created, latest_start)
    start, end = _window(since, until)
    jobs, truncated = store.between(start, end)
    if grades is not None:
        jobs = attach(jobs, grades.of(benchmark_id))
    described = bench is not None and not (arm or task or trials)
    # What each graded task is held to, read as grades are written (one definition for
    # both): a stored bench's graded task to its fixture, counted only while the current
    # validation of exactly that fixture is ok; any other to the definition the CLI
    # recorded.
    expected = (
        grading_definitions(benchmark_id, bench, grades, ValidationStore(store.table))
        if grades is not None
        else None
    )
    pinned: dict[str, str] = {}
    if bench is not None:
        pinned = {t["id"]: t["base"] for t in bench["tasks"] if pinned_base(t)}
    report = benchmark_report(
        jobs,
        benchmark_id,
        stack=stack,
        grading=expected,
        pinned_bases=pinned,
        arms=list(bench["teams"]) if described else arm,
        tasks=[t["id"] for t in bench["tasks"]] if described else task,
        trials=bench["trials"] if described else trials,
    )
    if bench is not None:
        report["stored"] = True
        report["progress"] = progress(bench, benches)
        report["tags"] = tag_summary(report, {t["id"]: t.get("tags") or [] for t in bench["tasks"]})
    # A benchmark nothing has reported and nobody described is not one this server knows.
    if not report["tasks"]:
        raise NotFoundError(
            "Benchmark not found in the window", detail={"benchmark_id": benchmark_id}
        )
    report["window"] = {"since": start.isoformat(), "until": end.isoformat()}
    report["truncated"] = truncated
    if truncated:
        report["warnings"].append(
            "The window held more jobs than one read takes; the newest were left out, "
            "so some tasks may show as pending. Narrow it with since/until."
        )
    return report


@router.put("/agent-jobs/benchmarks/{benchmark_id}/grades")
def put_benchmark_grades(
    benchmark_id: str,
    body: GradesBody,
    request: Request,
    store: AgentJobStore | None = Depends(get_agent_job_store),
    benches: BenchStore | None = Depends(get_optional_bench_store),
) -> dict[str, Any]:
    """Record the hidden-test grade of each named job of the benchmark (``nimbus bench
    grade``), by the same rules and the same code as ``POST /benches/{id}/grades``
    (:func:`nimbus.agentjobs.evidence.record_grades`): each held to its job and its task's
    grading definition, the same grade again a no-op, a different one only as a justified
    ``regrade``, a grader error kept aside as an attempt."""
    if store is None:
        raise AgentJobsUnavailableError(
            "Grades are stored in the deployed table; this server has none configured"
        )
    if not BENCHMARK_ID_PATTERN.match(benchmark_id):
        raise BadRequestError("Not a benchmark id", detail={"benchmark_id": benchmark_id})
    return record_grades(
        benchmark_id=benchmark_id,
        bench=benches.get(benchmark_id) if benches is not None else None,
        body=body,
        jobs=store,
        grades=GradeStore(store.table),
        validations=ValidationStore(store.table),
        recorded_by=recorder(getattr(request.state, "user", None)),
    )


@router.put("/agent-jobs/benchmarks/{benchmark_id}/grading")
def put_benchmark_grading(
    benchmark_id: str,
    body: GradingRequest,
    grades: GradeStore | None = Depends(get_grade_store),
) -> dict[str, Any]:
    """Record which tasks of the benchmark are graded by hidden tests, and the validation
    each task's jobs are all held to (``nimbus bench run`` and ``bench grade``). From then
    on the report's metric is the hidden tests, and a grade made under another validation
    does not count."""
    if grades is None:
        raise AgentJobsUnavailableError(
            "Grades are stored in the deployed table; this server has none configured"
        )
    if not BENCHMARK_ID_PATTERN.match(benchmark_id):
        raise BadRequestError("Not a benchmark id", detail={"benchmark_id": benchmark_id})
    return {"benchmark_id": benchmark_id, "tasks": grades.expect(benchmark_id, body.tasks)}


@router.get("/agent-jobs/benchmarks/{benchmark_id}/production")
def compare_benchmark_with_production(
    benchmark_id: str,
    since: datetime | None = None,
    until: datetime | None = None,
    stack: str | None = None,
    repository: str | None = None,
    kind: Literal["implement", "revision", "review"] | None = Query(
        default=None,
        description="Production job kind to compare (default: the kind the benchmark's "
        "jobs ran as).",
    ),
    store: AgentJobStore | None = Depends(get_agent_job_store),
    benches: BenchStore | None = Depends(get_optional_bench_store),
    grades: GradeStore | None = Depends(get_grade_store),
) -> dict[str, Any]:
    """A benchmark's difficulty-tier routes beside production outcomes (#98).

    ``since``/``until`` bound the *production* window (default: the last 30 days); the
    benchmark's own jobs are read over its report's window. Read-only: proposals are
    suggestions for a person to approve, never applied.
    """
    store = _require(store)
    report = get_benchmark_report(
        benchmark_id,
        since=None,
        until=None,
        stack=stack,
        arm=[],
        task=[],
        trials=None,
        store=store,
        benches=benches,
        grades=grades,
    )
    start, end = _window(since, until)
    bench_since = datetime.fromisoformat(report["window"]["since"])
    bench_until = datetime.fromisoformat(report["window"]["until"])
    # One read covers both windows; each population is taken from it by its own rule.
    jobs, truncated = store.between(min(start, bench_since), max(end, bench_until))
    production = [
        job
        for job in jobs
        if job.get("finished_at") and start <= datetime.fromisoformat(job["finished_at"]) <= end
    ]
    bench = benches.get(benchmark_id) if benches is not None else None
    comparison = production_comparison(
        report,
        production,
        benchmark_context(report, jobs, bench),
        kind=kind,
        stack=stack,
        repository=repository,
    )
    comparison["window"] = {"since": start.isoformat(), "until": end.isoformat()}
    comparison["benchmark_window"] = report["window"]
    comparison["truncated"] = truncated or report["truncated"]
    if comparison["truncated"]:
        comparison["warnings"].append(
            "The windows held more jobs than one read takes; the newest were left out. "
            "Narrow them with since/until."
        )
    return comparison


def _attempt_record(
    side: str,
    source: str,
    attempt_id: str | None,
    benchmark_id: str | None,
    case_id: str | None,
    arm: str | None,
    trial: int | None,
    since: datetime | None,
    until: datetime | None,
    repo: HistoryRepo,
    store: AgentJobStore | None,
) -> tuple[dict[str, Any], str]:
    """One side of a trajectory comparison, as stored, with its source kind."""
    if source == "run":
        if not attempt_id:
            raise BadRequestError(f"The {side} run needs an id", code="trajectory_id_required")
        record = RunDetail.model_validate(repo.get_run(attempt_id))
        return record.model_dump(mode="json"), "native_run"
    if source == "job":
        if not attempt_id:
            raise BadRequestError(f"The {side} job needs an id", code="trajectory_id_required")
        record = _require(store).get(attempt_id)
        if record is None:
            raise NotFoundError("Agent job not found", detail={"id": attempt_id})
        return record, "updraft_job"
    if source == "benchmark":
        if not (benchmark_id and case_id and arm):
            raise BadRequestError(
                f"The {side} benchmark attempt needs benchmark_id, case_id and arm",
                code="trajectory_selection_incomplete",
            )
        start, end = _window(since, until)
        jobs, truncated = _require(store).between(start, end)
        try:
            job = select_benchmark_attempt(
                jobs, benchmark_id=benchmark_id, case_id=case_id, arm=arm, trial=trial
            )
        except Exception:
            if truncated:
                raise BadRequestError(
                    "The window held more jobs than one read takes; narrow it "
                    "with since/until",
                    code="trajectory_window_truncated",
                ) from None
            raise
        return job, "updraft_job"
    raise BadRequestError(
        f"The {side} source is 'run', 'job' or 'benchmark'",
        detail={"source": source},
        code="trajectory_unknown_source",
    )


def _compare(
    request: Request,
    left_selection: dict[str, Any],
    right_selection: dict[str, Any],
    since: datetime | None,
    until: datetime | None,
    repo: HistoryRepo,
    store: AgentJobStore | None,
) -> dict[str, Any]:
    """Load both selected attempts and compare them as the signed-in viewer."""
    records = [
        _attempt_record(
            side,
            selection["source"],
            selection["id"],
            selection["benchmark_id"],
            selection["case_id"],
            selection["arm"],
            selection["trial"],
            since,
            until,
            repo,
            store,
        )
        for side, selection in (("left", left_selection), ("right", right_selection))
    ]
    (left, left_kind), (right, right_kind) = records
    claims = getattr(request.state, "user", None)
    principal = principal_from_claims(claims)
    tenant = None
    if isinstance(claims, dict):
        tenant = claims.get("custom:tenant_id") or claims.get("tenant_id")
    return compare_attempts(
        left,
        right,
        left_source=left_kind,
        right_source=right_kind,
        viewer_user=principal.user if principal else None,
        viewer_tenants=frozenset({str(tenant)}) if tenant else None,
    )


# Declared before ``/agent-jobs/{job_ref:path}``, which would take it as an id.
@router.get("/agent-jobs/trajectory-compare")
def compare_trajectories(
    request: Request,
    left_source: Literal["run", "job", "benchmark"],
    right_source: Literal["run", "job", "benchmark"],
    left_id: str | None = None,
    right_id: str | None = None,
    left_benchmark_id: str | None = None,
    left_case_id: str | None = None,
    left_arm: str | None = None,
    left_trial: int | None = Query(default=None, ge=1),
    right_benchmark_id: str | None = None,
    right_case_id: str | None = None,
    right_arm: str | None = None,
    right_trial: int | None = Query(default=None, ge=1),
    since: datetime | None = None,
    until: datetime | None = None,
    repo: HistoryRepo = Depends(get_repo),
    store: AgentJobStore | None = Depends(get_agent_job_store),
) -> dict[str, Any]:
    """Compare two attempts side by side (#122).

    Each side is a native run (``source=run``, by id), an Updraft job
    (``source=job``, by ``{stack}#{jobId}``) or a benchmark attempt
    (``source=benchmark``, by case, arm and trial). Native calls and Updraft
    steps are normalized separately, with ordering, source ids, the credited
    step and missing fields preserved; mismatched or unverifiable inputs are
    flagged and no paired conclusion is offered for them. A native-only
    comparison needs no agent-job table.
    """
    return _compare(
        request,
        {
            "source": left_source,
            "id": left_id,
            "benchmark_id": left_benchmark_id,
            "case_id": left_case_id,
            "arm": left_arm,
            "trial": left_trial,
        },
        {
            "source": right_source,
            "id": right_id,
            "benchmark_id": right_benchmark_id,
            "case_id": right_case_id,
            "arm": right_arm,
            "trial": right_trial,
        },
        since,
        until,
        repo,
        store,
    )


class TrajectorySide(BaseModel):
    """One side's selection, as the query parameters of the comparison name it."""

    source: Literal["run", "job", "benchmark"]
    id: str | None = None
    benchmark_id: str | None = None
    case_id: str | None = None
    arm: str | None = None
    trial: int | None = Field(default=None, ge=1)


class TrajectoryAnalysisRequest(BaseModel):
    left: TrajectorySide
    right: TrajectorySide
    since: datetime | None = None
    until: datetime | None = None
    #: A trace file's text, checked for this request only and never stored.
    left_trace: str | None = None
    right_trace: str | None = None
    action_types: list[str] | None = None
    file: str | None = None
    errors_only: bool = False


class TrajectoryExportRequest(TrajectoryAnalysisRequest):
    format: Literal["json", "html"]


def _analysis(
    request: Request,
    body: TrajectoryAnalysisRequest,
    repo: HistoryRepo,
    store: AgentJobStore | None,
) -> dict[str, Any]:
    comparison = _compare(
        request,
        body.left.model_dump(),
        body.right.model_dump(),
        body.since,
        body.until,
        repo,
        store,
    )
    return analyze(
        comparison,
        left_trace=body.left_trace,
        right_trace=body.right_trace,
        action_types=body.action_types,
        file=body.file,
        errors_only=body.errors_only,
    )


@router.post("/agent-jobs/trajectory-analysis")
def analyze_trajectories(
    request: Request,
    body: TrajectoryAnalysisRequest,
    repo: HistoryRepo = Depends(get_repo),
    store: AgentJobStore | None = Depends(get_agent_job_store),
) -> dict[str, Any]:
    """Timeline, metrics and filters for a comparison, with any attached traces.

    Read-only despite the method: a POST only so that a trace can be sent. Access
    is checked again, as for the comparison.
    """
    return _analysis(request, body, repo, store)


@router.post("/agent-jobs/trajectory-export")
def export_trajectories(
    request: Request,
    body: TrajectoryExportRequest,
    repo: HistoryRepo = Depends(get_repo),
    store: AgentJobStore | None = Depends(get_agent_job_store),
) -> dict[str, str]:
    """The same analysis as a redacted JSON or standalone HTML download."""
    return export_analysis(_analysis(request, body, repo, store), body.format)


@router.get("/agent-jobs/{job_ref:path}")
def get_agent_job(
    job_ref: str,
    store: AgentJobStore | None = Depends(get_agent_job_store),
) -> dict[str, Any]:
    """One job by its ``{stack}#{jobId}`` id (URL-encode the ``#`` as ``%23``)."""
    record = _require(store).get(job_ref)
    if record is None:
        raise NotFoundError("Agent job not found", detail={"id": job_ref})
    return record
