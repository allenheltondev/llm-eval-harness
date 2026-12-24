"""Bench report tools (area ``bench``): benchmarks, their paired reports, and the
benches stored on this stack.

Merge decisions, ``/agent-jobs/benchmarks`` (reports), ``/benches`` (stored benches)
and ``/benchmark-catalog`` (what Updraft can benchmark). Reports and benches live
in the deployed table; the catalog is Updraft's, so each tool is offered only where its
dependency is.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import Field

from nimbus.agentjobs.benchmark import MAX_TRIALS
from nimbus.cli.bench import benchmark_since
from nimbus.mcpserver.shared import READ, WRITE, ToolContext, deployed_table, updraft_connected
from nimbus.mcpserver.tools._reads import API, RecordId, Since, Stack, Until, segment

if TYPE_CHECKING:
    from nimbus.mcpserver.server import ScopedRegistrar

#: Said of a report on a benchmark that was not built in the app and was given no grid: it
#: holds only the cells with finished jobs (``nimbus bench report`` without its record).
OBSERVATION_ONLY_WARNING = (
    "This benchmark was not built in the app and no arms or tasks were named: the report "
    "shows only the cells with finished jobs, so it cannot say whether it is complete. "
    "Pass arms and tasks (and trials) to see the rest as pending."
)

#: The keys of a stored bench in a listing row; ``tasks`` becomes ``task_count``.
BENCH_ROW_KEYS = (
    "benchmark_id",
    "repository",
    "workflow",
    "trials",
    "teams",
    "suite",
    "created_at",
    "updated_at",
)


def bench_row(bench: dict[str, Any]) -> dict[str, Any]:
    """A stored bench as a listing row: everything but its tasks, which are counted."""
    row = {key: bench[key] for key in BENCH_ROW_KEYS if key in bench}
    row["task_count"] = len(bench.get("tasks") or [])
    return row


def report_query(
    benchmark_id: str,
    *,
    since: str | None,
    until: str | None,
    stack: str | None,
    arms: list[str] | None,
    tasks: list[str] | None,
    trials: int | None,
    now: datetime,
) -> dict[str, Any]:
    """The report route's query, as ``nimbus bench report`` sends it (``fetch_report``):
    an id with a creation time reads from then."""
    return {
        "since": since or benchmark_since(benchmark_id, now),
        "until": until,
        "stack": stack,
        "trials": trials,
        "arm": arms or None,
        "task": tasks or None,
    }


def register(registrar: ScopedRegistrar, ctx: ToolContext) -> None:
    backend = ctx.backend

    async def record_bench_merge(
        task_id: str,
        rationale: str,
        benchmark_id: str | None = None,
        benchmark_ids: list[str] | None = None,
        outcome: Literal["merged", "all_failed"] = "merged",
        pr_number: int | None = None,
        pr_url: str | None = None,
        arm: str | None = None,
        team: str | None = None,
        closed_pr_numbers: list[int] | None = None,
        merge_sha: str | None = None,
        decided_at: str | None = None,
    ) -> Any:
        body = {
            "task_id": task_id,
            "benchmark_id": benchmark_id,
            "benchmark_ids": benchmark_ids or [],
            "outcome": outcome,
            "pr_number": pr_number,
            "pr_url": pr_url,
            "arm": arm,
            "team": team,
            "rationale": rationale,
            "closed_pr_numbers": closed_pr_numbers or [],
            "merge_sha": merge_sha,
        }
        if decided_at is not None:
            body["decided_at"] = decided_at
        return await backend.request("POST", f"{API}/agent-jobs/benchmark-merges", json=body)

    registrar.register(
        "record_bench_merge",
        record_bench_merge,
        title="Record a benchmark merge",
        description=(
            "Replace the decision for this task across benchmark_id or benchmark_ids. "
            "Supply PR number or URL and the winning arm or team when known. "
            "Use outcome all_failed for no merge. decided_at takes ISO 8601 with timezone. "
            "Does not change GitHub."
        ),
        annotations=WRITE,
        requires=deployed_table,
    )

    async def list_benchmarks(since: Since = None, until: Until = None, stack: Stack = None) -> Any:
        return await backend.request(
            "GET",
            f"{API}/agent-jobs/benchmarks",
            query={"since": since, "until": until, "stack": stack},
        )

    async def get_bench_report(
        benchmark_id: RecordId,
        since: Since = None,
        until: Until = None,
        stack: Stack = None,
        arms: Annotated[
            list[str] | None,
            Field(
                default=None,
                description="Optional. Arms (Updraft teams) the benchmark dispatched; "
                "unfinished ones show pending.",
            ),
        ] = None,
        tasks: Annotated[
            list[str] | None,
            Field(
                default=None,
                description="Optional. Tasks the benchmark dispatched; unfinished ones show "
                "pending.",
            ),
        ] = None,
        trials: Annotated[
            int | None,
            Field(default=None, ge=1, le=MAX_TRIALS, description="Optional. Trials per cell."),
        ] = None,
    ) -> Any:
        query = report_query(
            benchmark_id,
            since=since,
            until=until,
            stack=stack,
            arms=arms,
            tasks=tasks,
            trials=trials,
            now=datetime.now(UTC),
        )
        report = await backend.request(
            "GET", f"{API}/agent-jobs/benchmarks/{segment(benchmark_id)}", query=query
        )
        # As `nimbus bench report --json`: a report with no grid behind it is never complete.
        observation_only = not report.get("stored") and not (arms or tasks)
        report = {"type": "benchmark_report", **report, "observation_only": observation_only}
        if observation_only:
            report["complete"] = False
            report["warnings"] = [*(report.get("warnings") or []), OBSERVATION_ONLY_WARNING]
        return report

    async def get_bench_production(
        benchmark_id: RecordId,
        since: Since = None,
        until: Until = None,
        stack: Stack = None,
        repository: Annotated[
            str | None,
            Field(default=None, description="Optional. Only production jobs on this repo."),
        ] = None,
        kind: Annotated[
            Literal["implement", "revision", "review"] | None,
            Field(
                default=None,
                description="Optional. Production job kind (default: the benchmark's).",
            ),
        ] = None,
    ) -> Any:
        return await backend.request(
            "GET",
            f"{API}/agent-jobs/benchmarks/{segment(benchmark_id)}/production",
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

    async def get_bench(benchmark_id: RecordId) -> Any:
        return await backend.request("GET", f"{API}/benches/{segment(benchmark_id)}")

    async def get_benchmark_catalog(
        repository: Annotated[
            str | None,
            Field(
                default=None,
                description="owner/name: also list this repository's workflows and issues. "
                "Not needed when Updraft has only one repository.",
            ),
        ] = None,
    ) -> Any:
        return await backend.request(
            "GET", f"{API}/benchmark-catalog", query={"repository": repository}
        )

    async def list_bench_fixtures() -> Any:
        return await backend.request("GET", f"{API}/fixtures")

    registrar.register(
        "list_bench_fixtures",
        list_bench_fixtures,
        title="List stored fixtures",
        description=(
            "The grading fixtures (hidden tests, reference and faults) you keep in Nimbus, "
            "newest first: id, label, counts and size, never a file's name or content. A bench "
            "task names one as stored_fixture. upload_bench_fixture adds one; only "
            "`nimbus bench fixture pull` reads one back."
        ),
        annotations=READ,
        requires=deployed_table,
    )
    registrar.register(
        "list_benchmarks",
        list_benchmarks,
        title="List benchmarks",
        description=(
            "Benchmarks with jobs finished in a window (default the last 30 days), plus "
            "every bench built in the app: benchmark id, arms, task count, trials, job "
            "count. Not paged; narrow with since/until. Use get_bench_report for one."
        ),
        annotations=READ,
        requires=deployed_table,
    )
    registrar.register(
        "get_bench_report",
        get_bench_report,
        title="Get a benchmark report",
        description=(
            "One benchmark's paired report, as `nimbus bench report --json` gives it: arms "
            "compared task by task on merge-readiness and success (review acceptance, "
            "findings and CI from each job), whether each task's arms ran the same base "
            "commit and issue text (a task that pins its base is held to that commit), "
            "summaries, pairs, pending cells and warnings. Includes merges.issues and "
            "merges.wins_by_arm. A benchmark with hidden tests is "
            "ranked on hidden_test_pass_rate from recorded grades (grade_bench), and only "
            "once every decided job of a graded task has a grade under its one current "
            "validation: grading.ungraded_jobs and "
            "grading.stale_jobs name the jobs it waits on. ingestion names each dispatched job "
            "with no result here and why (still running, no Job Finished event came, or one "
            "could not be read) with what asking Updraft last found; sync_bench asks it. "
            "Each result has retries and superseded_jobs: the jobs retry_bench_cell set aside, "
            "with why and when, which count in nothing; the cell is its latest job. "
            "A bench built in the app knows its whole grid; for another benchmark name arms/tasks."
        ),
        annotations=READ,
        requires=deployed_table,
    )
    registrar.register(
        "get_bench_production",
        get_bench_production,
        title="Compare a benchmark with production",
        description=(
            "A benchmark's difficulty-tier routes beside production outcomes in a window "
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
            "The benches built in the app on this stack, newest first: benchmark id, "
            "workflow, teams, task count, trials, suite. Use get_bench for one bench's tasks "
            "and dispatch progress."
        ),
        annotations=READ,
        requires=deployed_table,
    )
    registrar.register(
        "get_bench",
        get_bench,
        title="Get a stored bench",
        description=(
            "One stored bench in full: teams, tasks, and progress "
            "(cells dispatched, refused, not yet sent). Its results are get_bench_report."
        ),
        annotations=READ,
        requires=deployed_table,
    )
    registrar.register(
        "get_benchmark_catalog",
        get_benchmark_catalog,
        title="Get Updraft's catalog",
        description=(
            "What Updraft can run for a benchmark: its teams (the pools it can run, with "
            "their enabled agents and models), its pools (every pool, each agent with "
            "enabled, saying why one is not in teams; absent from an older "
            "Updraft) and repositories and, for one repository, its workflows with the logins "
            "allowed to dispatch them (actors) and its open issues labeled updraft:team-run."
        ),
        annotations=READ,
        requires=updraft_connected,
    )
