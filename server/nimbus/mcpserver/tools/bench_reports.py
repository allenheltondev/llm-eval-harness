"""Bench report tools (area ``bench``): benchmark runs, their paired reports, and the
benches stored on this stack.

Read-only: ``/agent-jobs/benchmarks`` (runs and reports), ``/benches`` (stored benches)
and ``/benchmark-catalog`` (what Updraft can benchmark). Runs, reports and benches live
in the deployed table; the catalog is Updraft's, so each tool is offered only where its
dependency is.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import Field

from nimbus.agentjobs.benchmark import MAX_TRIALS
from nimbus.cli.bench import run_since
from nimbus.mcpserver.shared import READ, ToolContext, deployed_table, updraft_connected
from nimbus.mcpserver.tools._reads import API, RecordId, Since, Stack, Until, segment

if TYPE_CHECKING:
    from nimbus.mcpserver.server import ScopedRegistrar

#: Said of a report on a run that was not built in the app and was given no grid: it
#: holds only the cells with finished jobs (``nimbus bench report`` without its manifest).
OBSERVATION_ONLY_WARNING = (
    "This run was not built in the app and no arms or cases were named: the report shows "
    "only the cells with finished jobs, so it cannot say whether the run is complete. "
    "Pass arms and cases (and trials) to see the rest as pending."
)

#: The keys of a stored bench in a listing row; ``cases`` becomes ``case_count``.
BENCH_ROW_KEYS = (
    "run_id",
    "repository",
    "workflow",
    "trials",
    "judge",
    "arms",
    "suite",
    "created_at",
    "updated_at",
)


def bench_row(bench: dict[str, Any]) -> dict[str, Any]:
    """A stored bench as a listing row: everything but its cases, which are counted."""
    row = {key: bench[key] for key in BENCH_ROW_KEYS if key in bench}
    row["case_count"] = len(bench.get("cases") or [])
    return row


def report_query(
    run_id: str,
    *,
    since: str | None,
    until: str | None,
    stack: str | None,
    arms: list[str] | None,
    cases: list[str] | None,
    trials: int | None,
    now: datetime,
) -> dict[str, Any]:
    """The report route's query, as ``nimbus bench report`` sends it (``fetch_report``):
    a run id with a creation time reads from then; trials only when they repeat."""
    return {
        "since": since or run_since(run_id, now),
        "until": until,
        "stack": stack,
        "trials": trials if trials and trials > 1 else None,
        "arm": arms or None,
        "case": cases or None,
    }


def register(registrar: ScopedRegistrar, ctx: ToolContext) -> None:
    backend = ctx.backend

    async def list_bench_runs(since: Since = None, until: Until = None, stack: Stack = None) -> Any:
        return await backend.request(
            "GET",
            f"{API}/agent-jobs/benchmarks",
            query={"since": since, "until": until, "stack": stack},
        )

    async def get_bench_report(
        run_id: RecordId,
        since: Since = None,
        until: Until = None,
        stack: Stack = None,
        arms: Annotated[
            list[str] | None,
            Field(
                default=None,
                description="Optional. Arms the run dispatched; unfinished ones show pending.",
            ),
        ] = None,
        cases: Annotated[
            list[str] | None,
            Field(
                default=None,
                description="Optional. Cases the run dispatched; unfinished ones show pending.",
            ),
        ] = None,
        trials: Annotated[
            int | None,
            Field(default=None, ge=1, le=MAX_TRIALS, description="Optional. Trials per cell."),
        ] = None,
    ) -> Any:
        query = report_query(
            run_id,
            since=since,
            until=until,
            stack=stack,
            arms=arms,
            cases=cases,
            trials=trials,
            now=datetime.now(UTC),
        )
        report = await backend.request(
            "GET", f"{API}/agent-jobs/benchmarks/{segment(run_id)}", query=query
        )
        # As `nimbus bench report --json`: a report with no grid behind it is never complete.
        observation_only = not report.get("stored") and not (arms or cases)
        report = {"type": "benchmark_report", **report, "observation_only": observation_only}
        if observation_only:
            report["complete"] = False
            report["warnings"] = [*(report.get("warnings") or []), OBSERVATION_ONLY_WARNING]
        return report

    async def get_bench_production(
        run_id: RecordId,
        since: Since = None,
        until: Until = None,
        stack: Stack = None,
        repository: Annotated[
            str | None,
            Field(default=None, description="Optional. Only production jobs on this repo."),
        ] = None,
        kind: Annotated[
            Literal["implement", "revision", "review"] | None,
            Field(default=None, description="Optional. Production job kind (default: the run's)."),
        ] = None,
    ) -> Any:
        return await backend.request(
            "GET",
            f"{API}/agent-jobs/benchmarks/{segment(run_id)}/production",
            query={
                "since": since,
                "until": until,
                "stack": stack,
                "repository": repository,
                "kind": kind,
            },
        )

    async def list_benches() -> Any:
        listed = await backend.request("GET", f"{API}/benches")
        items = [bench_row(bench) for bench in listed.get("items") or []]
        return {"items": items, "count": len(items)}

    async def get_bench(run_id: RecordId) -> Any:
        return await backend.request("GET", f"{API}/benches/{segment(run_id)}")

    async def get_benchmark_catalog() -> Any:
        return await backend.request("GET", f"{API}/benchmark-catalog")

    registrar.register(
        "list_bench_runs",
        list_bench_runs,
        title="List benchmark runs",
        description=(
            "Benchmark runs with jobs finished in a window (default the last 30 days), plus "
            "every bench built in the app: run id, arms, case count, trials, job count. Not "
            "paged; narrow with since/until. Use get_bench_report for one run."
        ),
        annotations=READ,
        requires=deployed_table,
    )
    registrar.register(
        "get_bench_report",
        get_bench_report,
        title="Get a benchmark report",
        description=(
            "One benchmark run's paired report, as `nimbus bench report --json` gives it: "
            "arms compared case by case, summaries, pairs, pending cells and warnings. A "
            "bench built in the app knows its whole grid; for another run name arms/cases."
        ),
        annotations=READ,
        requires=deployed_table,
    )
    registrar.register(
        "get_bench_production",
        get_bench_production,
        title="Compare a benchmark with production",
        description=(
            "A benchmark run's difficulty-tier routes beside production outcomes in a window "
            "(default the last 30 days), with suggested routing changes for a person to "
            "approve. Reads only."
        ),
        annotations=READ,
        requires=deployed_table,
    )
    registrar.register(
        "list_benches",
        list_benches,
        title="List stored benches",
        description=(
            "The benches built in the app on this stack, newest first: run id, workflow, "
            "arms, case count, trials, suite. Use get_bench for one bench's cases and "
            "dispatch progress."
        ),
        annotations=READ,
        requires=deployed_table,
    )
    registrar.register(
        "get_bench",
        get_bench,
        title="Get a stored bench",
        description=(
            "One stored bench in full: arms, cases with their validations, and progress "
            "(cells dispatched, refused, not yet sent). Its results are get_bench_report."
        ),
        annotations=READ,
        requires=deployed_table,
    )
    registrar.register(
        "get_benchmark_catalog",
        get_benchmark_catalog,
        title="Get Updraft's benchmark catalog",
        description=(
            "What Updraft can benchmark on this stack: the repository, workflows with their "
            "agents, judges and actors, labelled issues and hidden-test refs."
        ),
        annotations=READ,
        requires=updraft_connected,
    )
