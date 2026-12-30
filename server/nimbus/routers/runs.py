"""REST API for the run/evaluation history store, plus run and evaluation execution.

Reads (list/detail/NDJSON export) and deletes serve the history store;
``POST /runs`` executes a run through the engine
(:func:`nimbus.engine.runner.execute_run`) and presents its single event
pipeline either as an NDJSON stream or as the finished ``RunDetail``.

``POST /evaluations`` accepts a determinism experiment or a grading request,
answers ``202`` with the ``pending`` row, and hands the work to a background
task (:mod:`nimbus.evals.engine`). Progress is followed through
``GET /evaluations/{id}/events`` and stopped through ``DELETE /evaluations/{id}``.

Two lanes
---------
``POST /evaluations`` branches on ``execution``: ``"local"`` (the default) is the
in-process background task described above, ``"cloud"`` hands the work to an
worker Lambda with state in DynamoDB (:mod:`nimbus.evals.cloud`,
contract in ``docs/cloud-evals.md``).

**Lane detection on reads is "history store first, then the cloud lane".** A
cloud evaluation has no local row at all -- the id is minted at submit time and
only the worker writes it anywhere -- so a local miss is unambiguous:
``get_evaluation``,
``stream_evaluation_events``, ``cancel_evaluation`` and ``get_run`` fall through
to the cloud reader (and re-raise the local ``404`` when the lane is
unconfigured). No lane hint is carried in the id or the URL, so a stale
bookmark keeps working after the lane is turned on. *Listings* are the one
exception, because there is nothing to miss on: cloud rows appear only under
``?execution=cloud``, which reads the GSI1 partition instead of the history
store.

The history store itself is whichever backend the deployment resolved
(:mod:`nimbus.store.repo`): SQLite locally, DynamoDB in a deployed server.
On the DynamoDB backend the two read paths converge -- the repository reads the
very ``RUN#{id}/META`` item the cloud fallback would have -- which is exactly
the "one code path" ``docs/serverless-deploy.md`` asks for.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing
from datetime import datetime

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi import status as http_status
from fastapi.responses import StreamingResponse

from nimbus import deployment
from nimbus.config import Settings, get_settings
from nimbus.engine.events import ErrorEvent, RunEvent, RunStartEvent
from nimbus.engine.model_factory import ModelFactory, build_model
from nimbus.engine.runner import execute_run
from nimbus.engine.schemas import RunRequest
from nimbus.errors import (
    ConflictError,
    InternalError,
    NotFoundError,
    UpstreamError,
)
from nimbus.evals import admission, optimize_backtest, optimize_history
from nimbus.evals import cloud as evals_cloud
from nimbus.evals import compare as evals_compare
from nimbus.evals import engine as evals_engine
from nimbus.evals import jobs as evals_jobs
from nimbus.evals.cloud import (
    EvalWriterFactory,
    Invoker,
    get_eval_table,
    get_eval_writer_factory,
    get_invoker,
)
from nimbus.evals.ddb_reader import EvalTable
from nimbus.evals.events import EvalCompleteEvent
from nimbus.evals.judge import JudgeFactory, get_judge_factory
from nimbus.evals.schemas import EvaluationRequest
from nimbus.mcp import client as mcp_client
from nimbus.mcp.store import build_mcp_store
from nimbus.schemas.runs import EvaluationDetail, Page, RunDetail, RunSummary
from nimbus.spend import principal_from_claims
from nimbus.store import history
from nimbus.store.repo import HistoryRepo, get_history_repo, get_repo

router = APIRouter(tags=["runs"])

NDJSON_MEDIA_TYPE = "application/x-ndjson"


def _export_ndjson(
    repo: HistoryRepo,
    model_id: str | None,
    status: str | None,
    since: datetime | None,
) -> Iterator[str]:
    """Stream every matching run as one JSON (``RunDetail``) object per line.

    The repository owns whatever connection it needs for the whole iteration --
    which matters here because FastAPI tears down ``yield``-dependencies once
    the endpoint function returns, and for a ``StreamingResponse`` that happens
    *before* the body has actually been sent.
    """
    for record in repo.iter_runs_export(
        model_id=model_id,
        status=status,
        since=since,
    ):
        yield RunDetail.model_validate(record).model_dump_json() + "\n"


def get_claims(request: Request) -> dict | None:
    """The verified token claims :func:`nimbus.auth.require_auth` left on the request, if any."""
    return getattr(request.state, "user", None)


def get_model_factory(settings: Settings = Depends(get_settings)) -> ModelFactory:
    """The model provider builder used by ``POST /runs``.

    A FastAPI dependency purely so tests can override it with a scripted
    ``FakeModel`` without touching settings or the environment.
    """
    return lambda request: build_model(request, settings)


async def _run_ndjson(first: RunEvent, rest: AsyncIterator[RunEvent]) -> AsyncIterator[str]:
    """Serialize the (already primed) engine stream as NDJSON lines.

    ``aclosing`` matters here: when the client disconnects, Starlette closes this
    generator, and only an explicit ``aclose`` propagates that promptly to the
    engine generator (otherwise it waits on async-generator GC finalization) --
    which is what lets the run be persisted as ``cancelled``.
    """
    async with aclosing(rest):
        yield first.to_json_line()
        async for event in rest:
            yield event.to_json_line()


@router.post("/runs", status_code=http_status.HTTP_200_OK)
async def create_run(
    payload: RunRequest,
    settings: Settings = Depends(get_settings),
    model_factory: ModelFactory = Depends(get_model_factory),
    claims: dict | None = Depends(get_claims),
):
    """Execute a run; stream it as NDJSON, or return the finished ``RunDetail``.

    The generator is primed once here so that setup failures (an unknown
    toolset, a provider that is not configured) still surface as ordinary
    HTTP error envelopes. Once ``run_start`` has been produced the run row
    exists, and every later failure travels in-band on a 200 stream.

    The history repository is resolved from ``settings`` here rather than taken
    as a dependency: the run outlives the request (a streaming body is still
    being written after this function returns), so the repository is handed to
    the engine, which owns it for the life of the stream.
    """
    repo = get_history_repo(settings)
    principal = admission.admit_run(payload, claims, settings)
    events = admission.settle_stream(
        execute_run(
            payload,
            settings=settings,
            model_factory=model_factory,
            repo=repo,
        ),
        principal,
        settings,
    )
    first = await anext(events)

    if payload.stream:
        return StreamingResponse(_run_ndjson(first, events), media_type=NDJSON_MEDIA_TYPE)

    assert isinstance(first, RunStartEvent)
    failure: ErrorEvent | None = None
    async for event in events:
        if isinstance(event, ErrorEvent):
            failure = event

    if failure is not None:
        error_cls = UpstreamError if failure.retryable else InternalError
        raise error_cls(
            failure.message,
            detail={"run_id": first.run_id, "code": failure.code, "retryable": failure.retryable},
        )

    return RunDetail.model_validate(repo.get_run(first.run_id))


@router.get("/runs", response_model=Page[RunSummary])
def list_runs(
    request: Request,
    model_id: str | None = None,
    status: str | None = None,
    since: datetime | None = None,
    cursor: str | None = None,
    limit: int = Query(default=25, ge=1, le=100),
    execution: str | None = None,
    repo: HistoryRepo = Depends(get_repo),
    table: EvalTable | None = Depends(get_eval_table),
):
    """List runs newest-first (paginated), or export all matches as NDJSON.

    With ``Accept: application/x-ndjson`` this ignores ``cursor``/``limit``
    and streams every run matching the other filters as NDJSON ``RunDetail``
    lines instead of returning a page envelope.

    ``?execution=cloud`` lists the DynamoDB GSI1 ``RUN`` partition instead of
    SQLite; the other filters do not apply there (the index is keyed on time
    alone) and the NDJSON export stays local-only.
    """
    if execution == "cloud":
        return evals_cloud.list_runs(evals_cloud.require_table(table), cursor=cursor, limit=limit)

    if request.headers.get("accept") == NDJSON_MEDIA_TYPE:
        return StreamingResponse(
            _export_ndjson(repo, model_id, status, since),
            media_type=NDJSON_MEDIA_TYPE,
        )

    items, next_cursor = repo.list_runs(
        model_id=model_id,
        status=status,
        since=since,
        cursor=cursor,
        limit=limit,
    )
    return Page[RunSummary](
        items=[RunSummary.model_validate(record) for record in items],
        next_cursor=next_cursor,
    )


@router.get("/runs/{run_id}", response_model=RunDetail)
def get_run(
    run_id: str,
    repo: HistoryRepo = Depends(get_repo),
    table: EvalTable | None = Depends(get_eval_table),
):
    """A run from the history store, falling back to the cloud lane's ``RUN#{id}/META``."""
    try:
        record = repo.get_run(run_id)
    except NotFoundError:
        if table is None:
            raise
        return evals_cloud.get_run(table, run_id)
    return RunDetail.model_validate(record)


@router.delete("/runs/{run_id}", status_code=http_status.HTTP_204_NO_CONTENT)
def delete_run(run_id: str, repo: HistoryRepo = Depends(get_repo)) -> Response:
    repo.delete_run(run_id)
    return Response(status_code=http_status.HTTP_204_NO_CONTENT)


@router.get("/evaluations", response_model=Page[EvaluationDetail])
def list_evaluations(
    kind: str | None = None,
    status: str | None = None,
    tag: list[str] | None = Query(default=None),
    cursor: str | None = None,
    limit: int = Query(default=25, ge=1, le=100),
    execution: str | None = None,
    repo: HistoryRepo = Depends(get_repo),
    table: EvalTable | None = Depends(get_eval_table),
):
    """List evaluations newest-first.

    The default listing is SQLite (local evaluations only). ``?execution=cloud``
    reads the DynamoDB GSI1 ``EVAL`` partition instead; the two are never mixed.

    ``?tag=`` (repeatable) keeps evaluations that carry every tag named. On
    SQLite that is a full page; on DynamoDB (either lane) it narrows each page
    after it is read, so a page can be short or empty with ``next_cursor`` set.
    """
    if execution == "cloud":
        return evals_cloud.list_evaluations(
            evals_cloud.require_table(table),
            kind=kind,
            status=status,
            tags=tag,
            cursor=cursor,
            limit=limit,
        )

    items, next_cursor = repo.list_evaluations(
        kind=kind, status=status, tags=tag, cursor=cursor, limit=limit
    )
    return Page[EvaluationDetail](
        items=[EvaluationDetail.model_validate(record) for record in items],
        next_cursor=next_cursor,
    )


def _check_mcp_servers(payload: EvaluationRequest, settings: Settings) -> None:
    """An unknown MCP server id is a 400 now, not a failure in every run later."""
    ids = [
        *(payload.run_config.mcp_servers if payload.run_config else []),
        *(payload.suite.run_config.mcp_servers if payload.suite else []),
    ]
    if ids:
        mcp_client.resolve(ids, build_mcp_store(settings))


@router.post(
    "/evaluations",
    status_code=http_status.HTTP_202_ACCEPTED,
    response_model=EvaluationDetail,
)
async def create_evaluation(
    payload: EvaluationRequest,
    settings: Settings = Depends(get_settings),
    model_factory: ModelFactory = Depends(get_model_factory),
    judge_factory: JudgeFactory = Depends(get_judge_factory),
    repo: HistoryRepo = Depends(get_repo),
    invoker: Invoker | None = Depends(get_invoker),
    eval_writer_factory: EvalWriterFactory | None = Depends(get_eval_writer_factory),
    claims: dict | None = Depends(get_claims),
):
    """Accept an evaluation and run it in the background.

    Everything that can be decided synchronously is decided here -- an unknown
    ``run_id`` is a 404 rather than a job that fails a second later -- and the
    row exists as ``pending`` before the response is sent, so the id in the body
    is immediately usable against ``/evaluations/{id}`` and its event stream.

    ``execution="cloud"`` short-circuits all of that: the work goes to the
    worker Lambda and the ``202`` is synthesized from the request, with no
    local row written at all (400 ``cloud_lane_unavailable`` when the lane is
    not configured).

    The mirror case is a deployment with no local lane (``NIMBUS_LOCAL_EVALS``,
    off inside Lambda by default): ``execution="local"`` -- explicit *or*
    defaulted -- is a 400 ``local_lane_unavailable`` rather than a silent
    upgrade to the cloud lane, because where an evaluation runs is the caller's
    decision to make.
    """
    _check_mcp_servers(payload, settings)
    # Identity is the token's, never the body's; spend is reserved before any work.
    payload = admission.admit(payload, claims, settings)

    try:
        return await _start_evaluation(
            payload, settings, model_factory, judge_factory, repo, invoker, eval_writer_factory
        )
    except BaseException:
        admission.release(payload, settings)  # it never started: give the reservation back
        raise


async def _start_evaluation(
    payload: EvaluationRequest,
    settings: Settings,
    model_factory: ModelFactory,
    judge_factory: JudgeFactory,
    repo: HistoryRepo,
    invoker: Invoker | None,
    eval_writer_factory: EvalWriterFactory | None,
):
    """Hand an admitted evaluation to its lane; the lane settles its spend when it ends."""
    if payload.execution == "cloud":
        return await evals_cloud.submit(
            payload, settings=settings, invoker=invoker, store_factory=eval_writer_factory
        )

    deployment.require_local_lane(settings)

    if payload.kind == "grade":
        for run_id in payload.run_ids:
            repo.get_run(run_id)

    record = repo.create_evaluation(
        kind=payload.kind,
        run_ids=payload.run_ids if payload.kind == "grade" else [],
        config=payload.stored_config(),
        status="pending",
    )
    evals_engine.start(
        record.id,
        payload,
        evals_engine.EvalDeps(
            settings=settings,
            model_factory=model_factory,
            judge_factory=judge_factory,
            repo=repo,
        ),
    )
    return EvaluationDetail.model_validate(record)


def _load_evaluation(
    evaluation_id: str, repo: HistoryRepo, table: EvalTable | None
) -> EvaluationDetail:
    """An evaluation from the history store, falling back to the cloud ``META`` item."""
    try:
        record = repo.get_evaluation(evaluation_id)
    except NotFoundError:
        if table is None:
            raise
        return evals_cloud.get_evaluation(table, evaluation_id)
    return EvaluationDetail.model_validate(record)


#: How many arms one comparison may hold: enough for a 3-by-4 models-by-prompts grid.
MAX_COMPARED_EVALUATIONS = 12


# Declared before ``/evaluations/{evaluation_id}``, which would otherwise take "compare" as an id.
@router.get("/evaluations/compare")
def compare_evaluations(
    ids: list[str] = Query(min_length=2, max_length=MAX_COMPARED_EVALUATIONS),
    baseline: str | None = None,
    repo: HistoryRepo = Depends(get_repo),
    table: EvalTable | None = Depends(get_eval_table),
):
    """Compare suite evaluations that ran the same suite as different arms.

    Reads only stored results (:func:`nimbus.evals.compare.build_comparison`), so
    it costs nothing and works for evaluations from either lane. ``baseline``
    (an evaluation id or an arm's label; default: the arm tagged as baseline)
    turns on the fallback analysis: what each other arm breaks, and whether it is
    ready. A ``400`` names why a set cannot be compared: not all suites, not the
    same suite, an arm twice, or an unknown baseline.
    """
    loaded = [_load_evaluation(evaluation_id, repo, table).model_dump() for evaluation_id in ids]
    return evals_compare.build_comparison(loaded, baseline=baseline)


#: How much history one optimize preview reads before it says it truncated.
MAX_OPTIMIZE_HISTORY = 500


def _suite_history(
    repo: HistoryRepo, table: EvalTable | None, execution: str | None
) -> tuple[list[dict], bool]:
    """One lane's stored suite evaluations, newest first, and whether there were more."""
    loaded: list[dict] = []
    cursor: str | None = None
    while True:
        if execution == "cloud":
            page = evals_cloud.list_evaluations(
                evals_cloud.require_table(table), kind="suite", cursor=cursor, limit=100
            )
            items, cursor = page.items, page.next_cursor
            loaded.extend(item.model_dump() for item in items)
        else:
            records, cursor = repo.list_evaluations(kind="suite", cursor=cursor, limit=100)
            loaded.extend(
                EvaluationDetail.model_validate(record).model_dump() for record in records
            )
        if len(loaded) >= MAX_OPTIMIZE_HISTORY:
            # A page can also end past the cap, and what is cut then has no cursor to show for it.
            more = cursor is not None or len(loaded) > MAX_OPTIMIZE_HISTORY
            return loaded[:MAX_OPTIMIZE_HISTORY], more
        if cursor is None:
            return loaded, False


# Declared before ``/evaluations/{evaluation_id}``, like ``compare`` above.
@router.get("/evaluations/optimize-history")
def optimize_history_preview(
    suite_name: str,
    since: datetime | None = None,
    until: datetime | None = None,
    reference_arm: str | None = None,
    candidate_arm: str | None = None,
    execution: str | None = None,
    repo: HistoryRepo = Depends(get_repo),
    table: EvalTable | None = Depends(get_eval_table),
    claims: dict | None = Depends(get_claims),
):
    """Preview the compatible history of one suite for optimization (#115).

    Reads stored suite evaluations in the window (either lane, never mixed)
    and selects those whose case definitions, rubric and pass threshold match
    the suite's latest completed run, with a reason for every exclusion.
    Naming both arms adds their paired per-case outcomes. History recorded by
    another signed-in user is excluded as restricted, without detail.
    """
    loaded, truncated = _suite_history(repo, table, execution)
    principal = principal_from_claims(claims)
    preview = optimize_history.select_compatible_history(
        loaded,
        suite_name=suite_name,
        since=since,
        until=until,
        reference_arm=reference_arm,
        candidate_arm=candidate_arm,
        viewer_user=principal.user if principal else None,
    )
    preview["truncated"] = truncated
    return preview


def _run_metrics(
    run_ids: list[str], repo: HistoryRepo, table: EvalTable | None, execution: str | None
) -> dict[str, dict]:
    """The recorded metrics of each run that can still be read, by id."""
    metrics: dict[str, dict] = {}
    for run_id in run_ids:
        try:
            if execution == "cloud":
                run = evals_cloud.get_run(evals_cloud.require_table(table), run_id)
            else:
                run = repo.get_run(run_id)
        except NotFoundError:
            continue  # deleted or expired since: what it cost is unknown, not nothing
        metrics[run_id] = run.metrics or {}
    return metrics


@router.get("/evaluations/optimize-backtest")
def optimize_backtest_preview(
    suite_name: str,
    reference_arm: str,
    candidate_arm: str,
    split_at: datetime,
    since: datetime | None = None,
    until: datetime | None = None,
    max_cases: int | None = Query(default=None, ge=1),
    max_cost_usd: float | None = Query(default=None, ge=0, allow_inf_nan=False),
    max_runtime_s: float | None = Query(default=None, ge=0, allow_inf_nan=False),
    pinned_ids: list[str] = Query(default=[]),
    required_tags: list[str] = Query(default=[]),
    execution: str | None = None,
    repo: HistoryRepo = Depends(get_repo),
    table: EvalTable | None = Depends(get_eval_table),
    claims: dict | None = Depends(get_claims),
):
    """Choose cases from the history before ``split_at`` and score them on the rest (#118).

    The compatible history of ``suite_name`` (see ``optimize-history``) becomes one
    comparison per candidate evaluation. Those before ``split_at`` choose the cases, within
    the limits, pins (``pinned_ids``, repeatable) and required tags (``required_tags``,
    repeatable; a case's tag is its category). Those at or after it only say which
    regressions the chosen cases would have caught. What a case costs and how long it takes
    is read from the runs behind the training comparisons, never the held-out ones.

    Every figure is an estimate from history. ``exclusions`` lists what was left out, with a
    link to each evaluation that may be shown.
    """
    loaded, truncated = _suite_history(repo, table, execution)
    principal = principal_from_claims(claims)
    viewer = principal.user if principal else None
    history = optimize_history.select_compatible_history(
        loaded,
        suite_name=suite_name,
        since=since,
        until=until,
        reference_arm=reference_arm,
        candidate_arm=candidate_arm,
        viewer_user=viewer,
    )
    comparisons = optimize_backtest.comparisons_from_history(history)
    run_ids = optimize_backtest.training_run_ids(comparisons, split_at)
    metrics = _run_metrics(run_ids, repo, table, execution)
    for comparison in comparisons:
        comparison["usage"] = optimize_backtest.usage_from_runs(comparison["runs"], metrics)

    canonical_id = history["source"]["canonical_evaluation_id"]
    canonical = next(item for item in loaded if item["id"] == canonical_id)
    backtest = optimize_backtest.backtest_selection(
        comparisons,
        cases=[
            {"id": str(case["id"]), "category": case.get("category")}
            for case in canonical["config"]["suite"]["cases"]
        ],
        split_at=split_at,
        max_cases=max_cases,
        max_cost_usd=max_cost_usd,
        max_runtime_s=max_runtime_s,
        pinned_ids=pinned_ids,
        required_tags=required_tags,
        viewer_user=viewer,
    )
    backtest["exclusions"] = [
        *optimize_backtest.history_exclusions(history, loaded, split_at),
        *backtest["exclusions"],
    ]
    return {
        **backtest,
        "source": history["source"],
        "reference_arm": reference_arm,
        "candidate_arm": candidate_arm,
        "truncated": truncated,
    }


@router.get("/evaluations/{evaluation_id}", response_model=EvaluationDetail)
def get_evaluation(
    evaluation_id: str,
    repo: HistoryRepo = Depends(get_repo),
    table: EvalTable | None = Depends(get_eval_table),
):
    """An evaluation from the history store, falling back to the cloud ``META`` item."""
    return _load_evaluation(evaluation_id, repo, table)


def _replay_finished(record: history.EvaluationRecord) -> Iterator[str]:
    """The event stream of an evaluation whose job is gone (e.g. a restart).

    The job registry is in-process, so a row can outlive its event log. One
    synthetic ``eval_complete`` built from the row keeps the stream's contract
    (always terminated by ``eval_complete``) instead of 404-ing a real
    evaluation. A row still marked pending/running here lost its job, which is
    terminal -- it is reported as ``error``.
    """
    status = record.status if record.status in ("completed", "cancelled") else "error"
    yield evals_jobs.to_json_line(
        EvalCompleteEvent(status=status, result=record.result).as_log_entry()
    )


@router.get("/evaluations/{evaluation_id}/events")
def stream_evaluation_events(
    evaluation_id: str,
    repo: HistoryRepo = Depends(get_repo),
    table: EvalTable | None = Depends(get_eval_table),
):
    """Follow an evaluation as NDJSON: replay what happened, then live events.

    A subscriber that connects mid-run gets every event already emitted before
    the live ones; a subscriber that connects after the job finished gets the
    whole log and then EOF.

    A cloud evaluation has neither a job nor a row, so it falls through to the
    DynamoDB event log -- read here rather than inside the generator so an
    unknown id is still a 404 envelope instead of an empty 200 stream.
    """
    job = evals_jobs.get(evaluation_id)
    if job is not None:
        return StreamingResponse(job.follow(), media_type=NDJSON_MEDIA_TYPE)

    try:
        record = repo.get_evaluation(evaluation_id)
    except NotFoundError:
        if table is None:
            raise
        evals_cloud.get_evaluation(table, evaluation_id)  # 404s before streaming
        return StreamingResponse(
            evals_cloud.stream_events(table, evaluation_id), media_type=NDJSON_MEDIA_TYPE
        )
    return StreamingResponse(_replay_finished(record), media_type=NDJSON_MEDIA_TYPE)


@router.delete("/evaluations/{evaluation_id}", status_code=http_status.HTTP_204_NO_CONTENT)
async def cancel_evaluation(
    evaluation_id: str,
    repo: HistoryRepo = Depends(get_repo),
    table: EvalTable | None = Depends(get_eval_table),
) -> Response:
    """Cancel a running evaluation (204); a finished one is a 409.

    The response is sent only once the job has persisted ``cancelled`` and
    emitted its final event, so a client that immediately re-reads the row sees
    the cancellation. Runs that already completed keep their ids on the row.

    A cloud evaluation cannot be waited on that way: the ``CANCEL`` item goes
    into DynamoDB and the 204 is immediate, with the worker noticing between
    runs.
    """
    try:
        record = repo.get_evaluation(evaluation_id)
    except NotFoundError:
        if table is None:
            raise
        evals_cloud.cancel_evaluation(table, evaluation_id)
        return Response(status_code=http_status.HTTP_204_NO_CONTENT)

    job = evals_jobs.get(evaluation_id)

    if job is not None and not job.finished:
        await evals_jobs.cancel(job)
        return Response(status_code=http_status.HTTP_204_NO_CONTENT)

    if record.status in ("pending", "running"):
        # An orphaned row (its job died with the process): settle it as cancelled.
        repo.update_evaluation(evaluation_id, status="cancelled")
        return Response(status_code=http_status.HTTP_204_NO_CONTENT)

    raise ConflictError(
        f"Evaluation {evaluation_id!r} already finished",
        detail={"status": record.status},
    )
