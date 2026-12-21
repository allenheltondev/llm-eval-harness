"""Before a benchmark is dispatched: what will run, and what it may cost.

``preflight`` is pure: it is handed the bench (or, for ``nimbus bench run``, the suite file
as a bench), the cells already dispatched, Updraft's catalog and the stored jobs' history,
and reads or writes nothing itself. Its answer::

    cells        how many task x arm x trial cells there are, how many are already
                 dispatched (a resumed run) and how many a dispatch now would send, per arm
    sample       tasks, arms and trials: the paired comparison's sample size
    availability whether the workflow and each arm's agent are in Updraft's catalog
    estimates    each arm's and the total cost and job time of the cells to send, from the
                 stored jobs of the same agents, with their coverage and a 95% interval
    blockers     what Updraft would refuse or the bench cannot run with
    warnings     what makes the results weaker or the cost unknown

It informs; it does not gate. Whether the arms of a task ran the same work is decided after
the run from each job's ``ran`` (:mod:`nimbus.agentjobs.benchmark`), so nothing about the
issue, the base commit or the config is checked here.

**Cost** is the whole job's ``telemetry.cost_usd``, of the same agent's finished implement
jobs -- benchmark jobs only, when the agent has any. A job that reported no cost is
*missing*, never zero: the mean is over the jobs that reported one, the coverage says how
many that was, and an arm none of whose jobs did has no estimate -- nor then does the total.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable, Mapping
from typing import Any

from nimbus.agentjobs.benches import cell_key, dispatched
from nimbus.agentjobs.benchmark import _duration_ms, _percentile
from nimbus.agentjobs.schemas import is_synthetic
from nimbus.agentjobs.store import primary_step

#: How far back the stored jobs are read for cost and duration.
HISTORY_DAYS = 90
#: Fewer tasks than this and a paired comparison can only find a large difference.
SMALL_SAMPLE_TASKS = 20
#: With fewer tasks, no exact McNemar test reaches p < 0.05 (2 * 0.5**5 > 0.05).
MIN_SIGNIFICANT_TASKS = 6
#: The z of a two-sided 95% interval.
Z95 = 1.96


# --------------------------------------------------------------------------- #
# History
# --------------------------------------------------------------------------- #


def agent_history(jobs: Iterable[Mapping[str, Any]], agents: Iterable[str]) -> dict[str, Any]:
    """Each agent's cost and duration per job, from stored jobs (``record_of`` shape).

    A job counts for the agent its primary step names; synthetic and non-implement jobs
    never count. Benchmark jobs are what a benchmark cell is most like, so when an agent
    has any, only they count (``source``: ``benchmark``)."""
    wanted = set(agents)
    found: dict[str, list[Mapping[str, Any]]] = {agent: [] for agent in wanted}
    for job in jobs:
        if is_synthetic(job.get("stack")) or job.get("kind") not in (None, "implement"):
            continue
        agent = (primary_step(job) or {}).get("agent")
        if agent in wanted:
            found[agent].append(job)
    return {agent: _stats(found[agent]) for agent in sorted(wanted)}


def _stats(jobs: list[Mapping[str, Any]]) -> dict[str, Any]:
    benchmark = [job for job in jobs if (job.get("tags") or {}).get("benchmark_id")]
    source = "benchmark" if benchmark else "all" if jobs else None
    jobs = benchmark or jobs
    costs = [
        float(cost)
        for job in jobs
        if (cost := (job.get("telemetry") or {}).get("cost_usd")) is not None
    ]
    durations = [float(d) for job in jobs if (d := _duration_ms(job)) is not None]
    return {
        "source": source,
        "jobs": len(jobs),
        "costed": len(costs),
        "mean_cost_usd": statistics.fmean(costs) if costs else None,
        "sd_cost_usd": statistics.stdev(costs) if len(costs) > 1 else None,
        "timed": len(durations),
        "mean_duration_ms": statistics.fmean(durations) if durations else None,
        "duration_ms_p50": _percentile(durations, 0.5),
        "duration_ms_p90": _percentile(durations, 0.9),
    }


# --------------------------------------------------------------------------- #
# Estimates
# --------------------------------------------------------------------------- #


def _interval(n: int, stats: Mapping[str, Any]) -> tuple[float, float] | None:
    """A 95% interval for the sum of ``n`` more jobs' cost: the jobs' own spread plus the
    uncertainty of the mean, from ``costed`` samples. ``None`` from fewer than two."""
    sd = stats.get("sd_cost_usd")
    if sd is None:
        return None
    mean, k = stats["mean_cost_usd"], stats["costed"]
    half = Z95 * math.sqrt(n * sd**2 * (1 + n / k))
    return max(0.0, n * mean - half), n * mean + half


def estimate(
    to_send: Mapping[str, int], arms: Mapping[str, str | None], history: Mapping[str, Any]
) -> dict[str, Any]:
    """Each arm's and the total cost and job time of ``to_send`` cells per arm."""
    per_arm: dict[str, Any] = {}
    for arm, n in to_send.items():
        stats = (history.get(arms[arm]) if arms[arm] else None) or _stats([])
        known = stats["mean_cost_usd"] is not None
        interval = _interval(n, stats) if known and n else (0.0, 0.0) if known else None
        per_arm[arm] = {
            "agent": arms[arm],
            "cells": n,
            "cost_usd": n * stats["mean_cost_usd"] if known else None,
            "interval": list(interval) if interval else None,
            "coverage": {"jobs": stats["jobs"], "costed": stats["costed"]},
            "source": stats["source"],
            "mean_cost_usd": stats["mean_cost_usd"],
            "job_ms": n * stats["mean_duration_ms"]
            if stats["mean_duration_ms"] is not None
            else None,
            "duration_ms_p50": stats["duration_ms_p50"],
            "duration_ms_p90": stats["duration_ms_p90"],
        }
    known = [a for a in per_arm.values() if a["cost_usd"] is not None]
    unknown = sorted(arm for arm, a in per_arm.items() if a["cost_usd"] is None and a["cells"])
    intervals = [a["interval"] for a in per_arm.values() if a["cells"]]
    total_interval = None
    if not unknown and all(intervals):
        # Arms' costs are independent: the halves add in quadrature around the sum.
        centre = sum(a["cost_usd"] for a in known)
        half = math.sqrt(sum(((hi - lo) / 2) ** 2 for lo, hi in intervals))
        total_interval = [max(0.0, centre - half), centre + half]
    cells = sum(to_send.values())
    return {
        "total": {
            "cost_usd": None if unknown else sum(a["cost_usd"] for a in known),
            "known_cost_usd": sum(a["cost_usd"] for a in known),
            "unknown_arms": unknown,
            "interval": total_interval,
        },
        "per_arm": per_arm,
        "coverage": {
            "cells": cells,
            "cells_estimated": sum(a["cells"] for a in known),
            "jobs": sum(a["coverage"]["jobs"] for a in per_arm.values()),
            "costed": sum(a["coverage"]["costed"] for a in per_arm.values()),
        },
        "job_ms": sum(a["job_ms"] for a in per_arm.values() if a["job_ms"] is not None)
        if all(a["job_ms"] is not None for a in per_arm.values() if a["cells"])
        else None,
        "history_days": HISTORY_DAYS,
    }


# --------------------------------------------------------------------------- #
# The preflight
# --------------------------------------------------------------------------- #


def _issue(code: str, message: str, subjects: Iterable[str] = ()) -> dict[str, Any]:
    return {"code": code, "message": message, "subjects": sorted(set(subjects))}


def _availability(
    bench: Mapping[str, Any],
    catalog: Mapping[str, Any] | None,
    blockers: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
) -> dict[str, Any]:
    arms = dict(bench["arms"])
    state = {arm: "unknown" if agent else "routed" for arm, agent in arms.items()}
    if catalog is None:
        warnings.append(
            _issue(
                "catalog_unavailable",
                "Updraft's catalog could not be read: agent availability is unchecked",
            )
        )
        return {"arms": state}
    if catalog.get("repository") != bench["repository"]:
        blockers.append(
            _issue(
                "repository_changed",
                f"Updraft now benchmarks {catalog.get('repository')}, not "
                f"{bench['repository']}: create a new benchmark",
            )
        )
        return {"arms": state}
    workflow = next(
        (w for w in catalog.get("workflows") or [] if w.get("id") == bench["workflow"]), None
    )
    if workflow is None:
        blockers.append(
            _issue(
                "workflow_missing",
                f"{bench['workflow']} is not a benchmark workflow in Updraft's config",
                [bench["workflow"]],
            )
        )
        return {"arms": state}
    builders = {str(a.get("name")) for a in workflow.get("builders") or []}
    for arm, agent in arms.items():
        if agent:
            state[arm] = "available" if agent in builders else "missing"
    missing = [arm for arm, s in state.items() if s == "missing"]
    if missing:
        blockers.append(
            _issue(
                "agent_missing",
                "These arms' agents cannot build for this workflow: "
                + ", ".join(f"{arm} ({arms[arm]})" for arm in sorted(missing)),
                missing,
            )
        )
    return {"arms": state}


def preflight(
    bench: Mapping[str, Any],
    done: Mapping[str, Mapping[str, Any]],
    *,
    catalog: Mapping[str, Any] | None,
    history: Mapping[str, Any],
    max_cells: int | None = None,
) -> dict[str, Any]:
    """What dispatching ``bench`` now would do (module docstring).

    Args:
        bench: A stored bench, or a suite file in its shape.
        done: Each dispatched cell's last result, by cell key (``BenchStore.cells``).
        catalog: Updraft's catalog, or ``None`` when it could not be read.
        history: :func:`agent_history` of the arms' agents.
        max_cells: The most cells one benchmark holds, when checked here.
    """
    blockers: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    arms: dict[str, str | None] = dict(bench["arms"])
    tasks: list[Mapping[str, Any]] = list(bench["tasks"])
    trials = list(range(1, bench["trials"] + 1))

    if not arms:
        blockers.append(_issue("no_arms", "Add at least one arm"))
    if not tasks:
        blockers.append(_issue("no_tasks", "Add at least one task"))
    total = len(arms) * len(tasks) * len(trials)
    if max_cells is not None and total > max_cells:
        blockers.append(
            _issue("too_many_cells", f"{total} jobs; one benchmark holds at most {max_cells}")
        )

    per_arm = {arm: {"agent": agent, "total": 0, "to_send": 0} for arm, agent in arms.items()}
    counts = {"dispatched": 0, "refused": 0, "unsent": 0}
    for task in tasks:
        for arm in arms:
            for trial in trials:
                result = done.get(cell_key(task["id"], arm, trial))
                per_arm[arm]["total"] += 1
                if result is not None and dispatched(result):
                    counts["dispatched"] += 1
                    continue
                counts["refused" if result is not None else "unsent"] += 1
                per_arm[arm]["to_send"] += 1

    availability = _availability(bench, catalog, blockers, warnings)

    if tasks and len(tasks) < SMALL_SAMPLE_TASKS:
        detail = (
            f"; with fewer than {MIN_SIGNIFICANT_TASKS} no difference between arms can be "
            "significant"
            if len(tasks) < MIN_SIGNIFICANT_TASKS
            else ": only a large difference between arms can be significant"
        )
        warnings.append(_issue("small_sample", f"{len(tasks)} task(s){detail}"))

    estimates = estimate({arm: a["to_send"] for arm, a in per_arm.items()}, arms, history)
    unknown = estimates["total"]["unknown_arms"]
    if unknown:
        warnings.append(
            _issue(
                "unknown_cost",
                "No stored job of these arms' agents reported a cost, so the total is not "
                "known: " + ", ".join(unknown),
                unknown,
            )
        )
    partial = sorted(
        arm
        for arm, a in estimates["per_arm"].items()
        if a["cells"]
        and a["cost_usd"] is not None
        and a["coverage"]["costed"] < a["coverage"]["jobs"]
    )
    if partial:
        warnings.append(
            _issue(
                "partial_cost",
                "Some stored jobs of these arms' agents reported no cost; their estimate is "
                "from the jobs that did: " + ", ".join(partial),
                partial,
            )
        )
    return {
        "benchmark_id": bench.get("benchmark_id"),
        "ready": not blockers,
        "cells": {
            "total": total,
            **counts,
            "to_send": counts["refused"] + counts["unsent"],
            "per_arm": per_arm,
        },
        "sample": {
            "tasks": len(tasks),
            "arms": len(arms),
            "trials": len(trials),
            "trials_per_arm": len(tasks) * len(trials),
        },
        "availability": availability,
        "estimates": estimates,
        "blockers": blockers,
        "warnings": warnings,
    }
