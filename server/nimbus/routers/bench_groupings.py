"""``/bench-groupings`` and ``/bench-arm-comparison``: benchmarks read together.

The groupings (:mod:`nimbus.agentjobs.groupings`) are the only thing written here. The
comparison (:mod:`nimbus.agentjobs.arm_compare`) reads each benchmark's own report, so a
cell means here exactly what it means there.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Body, Depends, Query

from nimbus.agentjobs.arm_compare import compare_arms
from nimbus.agentjobs.benches import BenchStore, cell_key, cells, dispatched, superseded
from nimbus.agentjobs.dispatches import RUNNING
from nimbus.agentjobs.grades import GradeStore
from nimbus.agentjobs.groupings import (
    ISSUE_TYPES,
    TIERS,
    ArmGroup,
    BenchSet,
    GroupingStore,
    TagBatch,
)
from nimbus.agentjobs.store import AgentJobStore
from nimbus.errors import BadRequestError
from nimbus.routers.agent_jobs import (
    DEFAULT_WINDOW_DAYS,
    MAX_WINDOW_DAYS,
    AgentJobsUnavailableError,
    get_agent_job_store,
    get_benchmark_report,
    get_grade_store,
    get_optional_bench_store,
)
from nimbus.tenants import Tenant, get_tenant

router = APIRouter(tags=["bench-groupings"])

#: The most benchmarks one comparison reads.
MAX_COMPARED = 50


def get_grouping_store(
    store: AgentJobStore | None = Depends(get_agent_job_store),
    tenant: Tenant = Depends(get_tenant),
) -> GroupingStore:
    if store is None:
        raise AgentJobsUnavailableError(
            "Benchmark groupings are stored in the deployed table; this server has none configured"
        )
    return GroupingStore(store.table, tenant=tenant.id)


@router.get("/bench-groupings")
def get_groupings(groups: GroupingStore = Depends(get_grouping_store)) -> dict[str, Any]:
    """Every grouping: the canonical sets, the arms and the tagged tasks."""
    return {
        "sets": groups.sets(),
        "arms": groups.arms().view(),
        "tasks": list(groups.tags().values()),
        "tiers": list(TIERS),
        "issue_types": ISSUE_TYPES,
    }


@router.put("/bench-groupings/set")
def save_set(
    bench_set: BenchSet,
    groups: GroupingStore = Depends(get_grouping_store),
    benches: BenchStore | None = Depends(get_optional_bench_store),
) -> dict[str, Any]:
    """Store a canonical set, replacing the one with its id. ``not_stored`` names members
    that are no bench built in the app: a benchmark the CLI ran, or a misspelled id."""
    saved = groups.save_set(bench_set)
    known = {bench["benchmark_id"] for bench in benches.list()} if benches is not None else set()
    return {**saved, "not_stored": [id_ for id_ in bench_set.benchmark_ids if id_ not in known]}


@router.put("/bench-groupings/arms")
def save_arms(
    arms: list[ArmGroup] = Body(embed=True, min_length=1, max_length=50),
    groups: GroupingStore = Depends(get_grouping_store),
) -> dict[str, Any]:
    """Add arms, each replacing the one with its id."""
    return {"arms": groups.save_arms(arms).view()}


@router.post("/bench-groupings/tasks")
def save_tags(
    batch: TagBatch, groups: GroupingStore = Depends(get_grouping_store)
) -> dict[str, Any]:
    """Tag tasks. A ``backfill`` leaves a person's corrections alone (``kept_manual``)."""
    return groups.save_tags(batch)


class _SharedReads:
    """The job store, reading the table once for several reports.

    Each report reads every job of its window. The widest window is read once and the
    others are taken from it, unless it held more jobs than one read takes: then each report
    reads its own, as it does alone."""

    def __init__(self, store: AgentJobStore, since: datetime, until: datetime) -> None:
        self._store = store
        self._since, self._until = since, until
        self._jobs, self._partial = store.between(since, until)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    def between(self, since: datetime, until: datetime) -> tuple[list[dict[str, Any]], bool]:
        # A report's window ends when it is read, a moment after ours did.
        if self._partial or since < self._since:
            return self._store.between(since, until)
        return [
            dict(job)
            for job in self._jobs
            if not job.get("finished_at") or datetime.fromisoformat(job["finished_at"]) >= since
        ], False


def _undelivered(
    bench: Mapping[str, Any], benches: BenchStore, report: Mapping[str, Any]
) -> dict[tuple[str, str, int], str]:
    """Why each cell of a stored bench may have no job: what its ingestion says of a
    dispatched one, or that it was refused or never sent."""
    done = benches.records(bench["benchmark_id"])
    asked = benches.syncs(bench["benchmark_id"])
    found: dict[tuple[str, str, int], str] = {}
    for task, team, trial in cells(bench):
        result = done.get(cell_key(task["id"], team, trial))
        if result is None:
            retried = superseded(done, task["id"], team, trial)
            reason = "retry_not_dispatched" if retried else "not_dispatched"
        elif not dispatched(result):
            reason = "dispatch_refused"
        else:
            # Ingestion names only the first hundred it waits for.
            state = (asked.get(str(result.get("job_id"))) or {}).get("state")
            reason = RUNNING if state == RUNNING else "no_event"
        found[(task["id"], team, trial)] = reason
    for entry in report["ingestion"]["waiting"]:
        found[(entry["task_id"], entry["team"], entry["trial"])] = entry["reason"]
    return found


@router.get("/bench-arm-comparison")
def compare_bench_arms(
    set_id: str | None = Query(default=None, alias="set", description="A canonical set's id."),
    benchmark: list[str] = Query(
        default=[], description="A benchmark id (repeat for each), in place of a set."
    ),
    stack: str | None = None,
    include_cells: bool = Query(default=False, description="Also list every counted cell."),
    store: AgentJobStore | None = Depends(get_agent_job_store),
    groups: GroupingStore = Depends(get_grouping_store),
    benches: BenchStore | None = Depends(get_optional_bench_store),
    grades: GradeStore | None = Depends(get_grade_store),
    tenant: Tenant = Depends(get_tenant),
) -> dict[str, Any]:
    """Every arm over a canonical set, or over named benchmarks, as one result."""
    if (set_id is None) == (not benchmark):
        raise BadRequestError("Name a set or at least one benchmark, not both")
    assert store is not None  # get_grouping_store refused already
    bench_set = groups.require_set(set_id) if set_id is not None else None
    ids = list(dict.fromkeys(bench_set["benchmark_ids"] if bench_set else benchmark))
    if len(ids) > MAX_COMPARED:
        raise BadRequestError(f"At most {MAX_COMPARED} benchmarks are compared at once")
    stored = {id_: benches.get(id_) if benches is not None else None for id_ in ids}
    now = datetime.now(UTC)
    starts = [
        datetime.fromisoformat(bench["created_at"]) - timedelta(days=1)
        if bench
        else now - timedelta(days=DEFAULT_WINDOW_DAYS, minutes=1)
        for bench in stored.values()
    ]
    since = max(min(starts), now - timedelta(days=MAX_WINDOW_DAYS))
    shared: Any = _SharedReads(store, since, now)
    sources, truncated = [], []
    decided: dict[str, dict[str, Any]] = {}
    for id_ in ids:
        report = get_benchmark_report(
            id_,
            since=None,
            until=None,
            stack=stack,
            arm=[],
            task=[],
            trials=None,
            store=shared,
            benches=benches,
            grades=grades,
            tenant=tenant,
        )
        start, end = (datetime.fromisoformat(report["window"][key]) for key in ("since", "until"))
        jobs, _ = shared.between(start, end)
        bench = stored[id_]
        if report["truncated"]:
            truncated.append(id_)
        for row in report["merges"]["issues"]:
            decided[row["task_id"]] = row
        sources.append(
            {
                "report": report,
                "bench": bench,
                "jobs": {str(job.get("id")): job for job in jobs},
                "undelivered": _undelivered(bench, benches, report) if bench and benches else {},
                "at": (bench or {}).get("created_at")
                or min((str(job.get("created_at") or "") for job in jobs
                        if (job.get("tags") or {}).get("benchmark_id") == id_), default=""),
            }
        )  # fmt: skip
    # The oldest first: of two that share a task, the last created counts (arm_compare).
    sources.sort(key=lambda source: source["at"])
    result = compare_arms(
        sources,
        arms=groups.arms(),
        tags=groups.tags(),
        decisions=decided.values(),
        supersedes=bench_set["supersedes"] if bench_set else (),
        include_cells=include_cells,
    )
    result["set"] = (
        {key: bench_set[key] for key in ("set_id", "label", "description", "excluded")}
        if bench_set
        else None
    )
    if truncated:
        result["warnings"].insert(
            0,
            "These benchmarks' windows held more jobs than one read takes, so some of their "
            "cells may show as not run: " + ", ".join(truncated),
        )
    return result
