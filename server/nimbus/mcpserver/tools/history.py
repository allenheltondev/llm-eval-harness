"""History tools (area ``history``): what is running now, and past runs.

``whats_running`` is where the server's instructions tell the model to start. It reads
the routes the other areas read (benchmark reports, evaluations) and includes each part
only when this key may read that area and this stack has what the part needs, saying
which parts it skipped and why. ``list_runs`` and ``show`` read the run history
(``/runs``, ``/evaluations``) as ``nimbus runs`` and ``nimbus show`` do.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import Field

from nimbus.mcpserver.shared import READ, ToolContext, ToolError, deployed_table
from nimbus.mcpserver.tools._reads import API, RecordId, segment

if TYPE_CHECKING:
    from nimbus.mcpserver.server import ScopedRegistrar

#: Benchmarks whose report ``whats_running`` reads, most recently active first. Each
#: is one report; the rest are counted, and ``list_benchmarks`` lists them.
MAX_BENCHMARKS_CHECKED = 10
#: Evaluations read per lane and status: one page, the route's largest.
EVALUATION_PAGE = 100
#: Statuses of an evaluation that has not finished, in either lane.
IN_FLIGHT_STATUSES = ("pending", "running")
#: How many of the in-flight items ``waiting_longest`` names.
WAITING_LONGEST = 3

NOT_BUILT_IN_APP_NOTE = (
    "Benchmarks dispatched outside the app (nimbus bench run) show only their finished "
    "jobs here, so they never look in progress; nimbus bench report on the machine that "
    "dispatched one knows its whole grid."
)


def _when(value: Any) -> datetime | None:
    """A route's timestamp, comparable across formats (``Z``, offsets, naive as UTC)."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


#: Sorts before any real time: an item with no time is the least recent.
_NEVER = datetime.min.replace(tzinfo=UTC)


def _latest(*values: Any) -> datetime:
    return max((t for v in values if (t := _when(v)) is not None), default=_NEVER)


def benchmark_row(listed: dict[str, Any], report: dict[str, Any]) -> dict[str, Any]:
    """A benchmark in progress, from its listing row and its report.

    ``pending`` is the report's: cells with no finished job. For a bench built in the
    app the report's ``progress`` splits them: ``unsent`` (not dispatched yet),
    ``refused`` (Updraft refused the dispatch) and the rest ``awaiting`` a job.
    """
    progress = report.get("progress") or {}
    pending = int(report.get("pending") or 0)
    unsent = int(progress.get("unsent") or 0)
    refused = int(progress.get("refused") or 0)
    return {
        "benchmark_id": listed["benchmark_id"],
        "stored": bool(report.get("stored")),
        "arms": len(report.get("arms") or []),
        "tasks": len(report.get("tasks") or []),
        "trials": report.get("trials"),
        "pending": pending,
        "unsent": unsent,
        "refused": refused,
        "awaiting": max(0, pending - unsent - refused),
        "started_at": listed.get("created_at") or listed.get("first_finished_at"),
        "last_finished_at": listed.get("last_finished_at"),
    }


def evaluation_row(evaluation: dict[str, Any]) -> dict[str, Any]:
    """An evaluation in flight, without its config and result (``show`` has them)."""
    return {
        "id": evaluation["id"],
        "kind": evaluation.get("kind"),
        "status": evaluation.get("status"),
        "execution": evaluation.get("execution"),
        "source": evaluation.get("source"),
        "started_at": evaluation.get("ts"),
        "progress": evaluation.get("progress"),
        "run_count": len(evaluation.get("run_ids") or []),
    }


def waiting_longest(
    benchmarks: list[dict[str, Any]], evaluations: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The in-flight items that started longest ago, oldest first."""
    items = [
        {"kind": "benchmark", "id": r["benchmark_id"], "started_at": r["started_at"]}
        for r in benchmarks
    ] + [{"kind": "evaluation", "id": e["id"], "started_at": e["started_at"]} for e in evaluations]
    dated = [item for item in items if _when(item["started_at"]) is not None]
    dated.sort(key=lambda item: _when(item["started_at"]))  # type: ignore[arg-type,return-value]
    return dated[:WAITING_LONGEST]


def register(registrar: ScopedRegistrar, ctx: ToolContext) -> None:
    backend = ctx.backend
    grant = ctx.grant

    async def bench_part(notes: list[str]) -> dict[str, Any]:
        listed = await backend.request("GET", f"{API}/agent-jobs/benchmarks")
        runs = [r for r in listed.get("items") or [] if r.get("task_count")]
        runs.sort(
            key=lambda r: _latest(r.get("created_at"), r.get("last_finished_at")), reverse=True
        )
        checked = runs[:MAX_BENCHMARKS_CHECKED]
        in_progress = []
        for run in checked:
            try:
                report = await backend.request(
                    "GET", f"{API}/agent-jobs/benchmarks/{segment(run['benchmark_id'])}"
                )
            except ToolError as exc:
                notes.append(
                    f"Benchmark {run['benchmark_id']}: its report could not be read: {exc}"
                )
                continue
            if not report.get("complete") and report.get("pending"):
                in_progress.append(benchmark_row(run, report))
        if len(runs) > len(checked):
            notes.append(
                f"Checked the {len(checked)} most recently active of {len(runs)} "
                "benchmarks; list_benchmarks lists the rest and get_bench_report reads one."
            )
        if listed.get("truncated"):
            notes.append("The benchmark listing was truncated; some benchmarks may be missing.")
        notes.append(NOT_BUILT_IN_APP_NOTE)
        return {
            "in_progress": in_progress,
            "checked": len(checked),
            "window": listed.get("window"),
        }

    async def evaluations_part(skipped: list[dict[str, str]], notes: list[str]) -> list[dict]:
        lanes: list[str | None] = [None]
        if deployed_table(ctx):
            lanes.append("cloud")
        else:
            skipped.append(
                {
                    "part": "cloud evaluations",
                    "reason": "This stack has no deployed table, so no cloud evaluation lane.",
                }
            )
        found: list[dict[str, Any]] = []
        for execution in lanes:
            for status in IN_FLIGHT_STATUSES:
                try:
                    page = await backend.request(
                        "GET",
                        f"{API}/evaluations",
                        query={"status": status, "execution": execution, "limit": EVALUATION_PAGE},
                    )
                except ToolError as exc:
                    # The starting point stays usable when one lane cannot be read.
                    lane = execution or "local"
                    skipped.append(
                        {"part": f"{lane} evaluations ({status})", "reason": f"Not read: {exc}"}
                    )
                    continue
                found.extend(evaluation_row(e) for e in page.get("items") or [])
                if page.get("next_cursor"):
                    lane = execution or "local"
                    notes.append(
                        f"More {lane} evaluations than one page of {EVALUATION_PAGE} were "
                        f"read for status {status}; list_evaluations pages through them."
                    )
        found.sort(key=lambda e: _latest(e["started_at"]))
        return found

    async def whats_running() -> dict[str, Any]:
        skipped: list[dict[str, str]] = []
        notes: list[str] = []
        body: dict[str, Any] = {}
        if not grant.allows("bench", read_only=True):
            skipped.append(
                {"part": "benchmarks", "reason": "This key cannot read bench (bench:read)."}
            )
        elif not deployed_table(ctx):
            skipped.append(
                {
                    "part": "benchmarks",
                    "reason": "This stack has no deployed table, where benchmarks are stored.",
                }
            )
        else:
            try:
                body["benchmarks"] = await bench_part(notes)
            except ToolError as exc:
                skipped.append({"part": "benchmarks", "reason": f"Not read: {exc}"})
        if grant.allows("evals", read_only=True):
            body["evaluations"] = {"in_flight": await evaluations_part(skipped, notes)}
        else:
            skipped.append(
                {"part": "evaluations", "reason": "This key cannot read evals (evals:read)."}
            )
        body["waiting_longest"] = waiting_longest(
            (body.get("benchmarks") or {}).get("in_progress") or [],
            (body.get("evaluations") or {}).get("in_flight") or [],
        )
        body["skipped"] = skipped
        body["notes"] = notes
        return body

    async def list_runs(
        model_id: Annotated[
            str | None, Field(default=None, description="Optional. Only runs of this model.")
        ] = None,
        status: Annotated[
            str | None,
            Field(default=None, description="Optional. Only runs with this status."),
        ] = None,
        since: Annotated[
            str | None,
            Field(default=None, description="Optional. Only runs since this ISO 8601 time."),
        ] = None,
        cursor: Annotated[
            str | None,
            Field(default=None, description="Optional. A previous page's next_cursor."),
        ] = None,
        limit: Annotated[int, Field(default=25, ge=1, le=100)] = 25,
        execution: Annotated[
            Literal["local", "cloud"] | None,
            Field(
                default=None,
                description="Optional. 'cloud' lists the cloud lane's runs; other filters "
                "do not apply there.",
            ),
        ] = None,
    ) -> Any:
        return await backend.request(
            "GET",
            f"{API}/runs",
            query={
                "model_id": model_id,
                "status": status,
                "since": since,
                "cursor": cursor,
                "limit": limit,
                "execution": "cloud" if execution == "cloud" else None,
            },
        )

    async def show(id: RecordId) -> Any:
        # As `nimbus show`: runs and evaluations share an id space for whoever holds one.
        try:
            return await backend.request("GET", f"{API}/runs/{segment(id)}")
        except ToolError as as_run:
            try:
                return await backend.request("GET", f"{API}/evaluations/{segment(id)}")
            except ToolError as as_evaluation:
                raise ToolError(
                    f"No run or evaluation with id {id!r} could be read. As a run: {as_run} "
                    f"As an evaluation: {as_evaluation}"
                ) from None

    registrar.register(
        "whats_running",
        whats_running,
        title="What's running",
        description=(
            "Start here. Benchmarks with cells not yet dispatched or not finished, "
            "evaluations in flight, and the few waiting longest; says which parts this key "
            "or stack cannot show. Use get_bench_report or show for one item."
        ),
        annotations=READ,
    )
    registrar.register(
        "list_runs",
        list_runs,
        title="List runs",
        description=(
            "Stored runs, newest first, as compact rows (id, time, model, status, metrics). "
            "Pass next_cursor back as cursor for the next page; show reads one run in full."
        ),
        annotations=READ,
    )
    registrar.register(
        "show",
        show,
        title="Show a run or evaluation",
        description=(
            "One run or evaluation by id, in full, as `nimbus show` gives it: prompts, "
            "output, tool transcript and metrics for a run; config, result and progress "
            "for an evaluation."
        ),
        annotations=READ,
    )
