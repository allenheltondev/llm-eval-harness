"""Before a benchmark is dispatched: what will run, what it rests on, and what it may cost.

``preflight`` is pure: it is handed the bench (or, for ``nimbus bench run``, the suite as
a bench), the cells already dispatched, Updraft's catalog and the stored jobs, and reads
or writes nothing itself. Its answer::

    cells        how many case x arm x trial cells there are, how many are already
                 dispatched (a resumed run) and how many this dispatch would send, per arm
    sample       cases, arms and trials: the paired comparison's sample size
    validation   each case's hidden-test validation, and how many cases each status covers
    availability the pinned config version against Updraft's active one, and whether each
                 arm's agent and the judge can still run there
    estimates    each arm's and the total cost of the cells to send, from the stored jobs
                 of the same agents, with their coverage and a 95% interval
    blockers     what makes the dispatch wrong: it is refused
    warnings     what makes its results weaker or its cost unknown: the dispatch must
                 name ``acknowledge`` (their fingerprint) to go ahead

**Blockers** are an invalid spec (no arms or cases, too many cells, a workflow, agent or
judge Updraft no longer has on the pinned config, a repository Updraft no longer
benchmarks, hidden tests without a pinned commit or on a public repository) and an
incompatible pinned base: a finished validation, at the case's pinned base and hidden
suite, whose hidden tests *pass* there -- every arm would start from a commit the tests
already accept, so they grade nothing.

**Warnings** are unvalidated, pending, stale or failed validations, an unpinned case, a
hidden ref that moved or vanished since it was pinned, a config version the catalog can
no longer vouch for, a catalog that could not be read, a small sample, and unknown or
partial cost history. Only cells still to send are checked: a case whose cells were all
dispatched already raises nothing.

**Cost** is the whole job's ``telemetry.cost_usd`` (the arm's steps and its judge's), of
the same agent's finished implement jobs -- benchmark jobs only, when the agent has any.
A job that reported no cost is *missing*, never zero: the mean is over the jobs that
reported one, the coverage says how many that was, and an arm none of whose jobs did has
no estimate -- nor then does the total, which says instead what is known and which arms
are not.
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from collections.abc import Iterable, Mapping
from typing import Any

from nimbus.agentjobs.benches import cell_key, dispatched
from nimbus.agentjobs.benchmark import _duration_ms, _percentile
from nimbus.agentjobs.schemas import is_synthetic
from nimbus.agentjobs.store import primary_step
from nimbus.errors import ConflictError

#: How far back the stored jobs are read for cost and duration.
HISTORY_DAYS = 90
#: Fewer cases than this and a paired comparison can only find a large difference.
SMALL_SAMPLE_CASES = 20
#: With fewer cases, no exact McNemar test reaches p < 0.05 (2 * 0.5**5 > 0.05).
MIN_SIGNIFICANT_CASES = 6
#: The z of a two-sided 95% interval.
Z95 = 1.96

#: A case's validation, as the preflight reads it.
NO_HIDDEN_TESTS = "no_hidden_tests"
VALID = "valid"
UNVALIDATED = "unvalidated"
PENDING = "pending"
STALE = "stale"
FAILED = "failed"
INCOMPATIBLE_BASE = "incompatible_base"
VALIDATION_STATUSES = (VALID, UNVALIDATED, PENDING, STALE, FAILED, INCOMPATIBLE_BASE)


class PreflightBlockedError(ConflictError):
    """The preflight found a blocker: nothing is dispatched."""

    code = "preflight_blocked"


class PreflightUnacknowledgedError(ConflictError):
    """The preflight found warnings the dispatch did not acknowledge."""

    code = "preflight_unacknowledged"


class PlanChangedError(ConflictError):
    """The bench is no longer the plan the dispatch was cleared for."""

    code = "preflight_plan_changed"


def plan_hash(bench: Mapping[str, Any]) -> str:
    """A fingerprint of what a dispatch would send: the bench's repository, workflow, config
    version, judge, trials, arms and agents, and each case's issue, hidden tests and pinned
    base. Tags and validations never reach Updraft, so they are not part of it."""
    plan = {
        "repository": bench.get("repository"),
        "workflow": bench.get("workflow"),
        "config_version": bench.get("config_version"),
        "judge": bench.get("judge"),
        "trials": bench.get("trials"),
        "arms": dict(sorted(dict(bench.get("arms") or {}).items())),
        "cases": [
            {
                "id": case["id"],
                "issue": case.get("issue"),
                "hidden_tests": case.get("hidden_tests"),
                "base_sha": case.get("base_sha"),
            }
            for case in bench.get("cases") or []
        ],
    }
    return hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()[:16]


def require_plan(bench: Mapping[str, Any], plan: Any) -> None:
    """Refuse a dispatch whose bench is not the plan (:func:`plan_hash`) it was cleared for."""
    current = plan_hash(bench)
    if plan != current:
        raise PlanChangedError(
            "The benchmark changed since its preflight was confirmed; check it again",
            detail={"plan": current},
        )


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #


def case_validation(case: Mapping[str, Any]) -> str:
    """How far a stored case's last validation (software-factory-cli #236) holds for the
    case as it will run: for its hidden suite, and at its pinned base."""
    hidden = case.get("hidden_tests")
    if not hidden:
        return NO_HIDDEN_TESTS
    validation = case.get("validation") or {}
    if not validation:
        return UNVALIDATED
    if validation.get("state") != "finished":
        return PENDING
    pinned = case.get("base_sha")
    ran_on = validation.get("hidden_sha")
    if (ran_on and ran_on != hidden.get("sha")) or (pinned and validation.get("base") != pinned):
        return STALE
    status = (validation.get("result") or {}).get("status")
    if status == "valid":
        return VALID
    if status == "passes_on_base" and pinned:
        return INCOMPATIBLE_BASE
    return FAILED


# --------------------------------------------------------------------------- #
# History
# --------------------------------------------------------------------------- #


def agent_history(jobs: Iterable[Mapping[str, Any]], agents: Iterable[str]) -> dict[str, Any]:
    """Each agent's cost and duration per job, from stored jobs (``record_of`` shape).

    A job counts for the agent its primary step names; synthetic and non-implement jobs
    never count. Benchmark jobs are what a benchmark cell is most like (one arm, perhaps
    a judge), so when an agent has any, only they count (``source``: ``benchmark``)."""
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
    benchmark = [job for job in jobs if job.get("benchmark")]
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
    to_send: Mapping[str, int], arms: Mapping[str, str], history: Mapping[str, Any]
) -> dict[str, Any]:
    """Each arm's and the total cost and job time of ``to_send`` cells per arm."""
    per_arm: dict[str, Any] = {}
    for arm, n in to_send.items():
        stats = history.get(arms[arm]) or _stats([])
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


def _trials(bench: Mapping[str, Any]) -> list[int | None]:
    return [None] if bench["trials"] == 1 else list(range(1, bench["trials"] + 1))


def _availability(
    bench: Mapping[str, Any],
    catalog: Mapping[str, Any] | None,
    blockers: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
) -> dict[str, Any]:
    pinned = bench.get("config_version")
    arms = dict(bench["arms"])
    judge = bench.get("judge")
    unknown = {
        "config_version": {"pinned": pinned, "active": None},
        "arms": dict.fromkeys(arms, "unknown"),
        "judge": "unknown" if judge else None,
    }
    if catalog is None:
        warnings.append(
            _issue(
                "catalog_unavailable",
                "Updraft's catalog could not be read: agent availability and hidden refs "
                "are unchecked",
            )
        )
        return unknown
    active = catalog.get("configVersion")
    unknown["config_version"]["active"] = active
    if catalog.get("repository") != bench["repository"]:
        blockers.append(
            _issue(
                "repository_changed",
                f"Updraft now benchmarks {catalog.get('repository')}, not "
                f"{bench['repository']}: create a new benchmark",
            )
        )
        return unknown
    workflow = next(
        (w for w in catalog.get("workflows") or [] if w.get("id") == bench["workflow"]), None
    )
    if pinned is not None and pinned != active:
        # The catalog describes the active config only: it cannot vouch for the pinned one.
        warnings.append(
            _issue(
                "config_changed",
                f"The bench runs config version {pinned}; Updraft is on {active}, so whether "
                "its agents are still there is not known until Updraft answers each job",
            )
        )
        return unknown
    if workflow is None:
        blockers.append(
            _issue(
                "workflow_missing",
                f"{bench['workflow']} is no longer a benchmark workflow",
                [bench["workflow"]],
            )
        )
        return unknown
    builders = {str(a.get("name")) for a in workflow.get("builders") or []}
    judges = {str(a.get("name")) for a in workflow.get("judges") or []}
    state = {arm: "available" if agent in builders else "missing" for arm, agent in arms.items()}
    missing = [arm for arm, s in state.items() if s == "missing"]
    if missing:
        blockers.append(
            _issue(
                "agent_missing",
                "These arms' agents can no longer build for this workflow: "
                + ", ".join(f"{arm} ({arms[arm]})" for arm in sorted(missing)),
                missing,
            )
        )
    judge_state = None
    if judge:
        judge_state = "available" if judge in judges else "missing"
        if judge_state == "missing":
            blockers.append(
                _issue("judge_missing", f"{judge} can no longer judge this workflow", [judge])
            )
    return {
        "config_version": {"pinned": pinned, "active": active},
        "arms": state,
        "judge": judge_state,
    }


def _hidden_refs(
    cases: list[Mapping[str, Any]],
    catalog: Mapping[str, Any] | None,
    warnings: list[dict[str, Any]],
) -> None:
    if catalog is None or catalog.get("repository") is None:
        return
    current = {r.get("ref"): r.get("sha") for r in catalog.get("hiddenRefs") or []}
    moved, gone = [], []
    for case in cases:
        hidden = case.get("hidden_tests") or {}
        ref = hidden.get("ref")
        if not ref:
            continue
        if ref not in current:
            if not catalog.get("hiddenRefsTruncated"):
                gone.append(case["id"])
        elif hidden.get("sha") and current[ref] != hidden["sha"]:
            moved.append(case["id"])
    if moved:
        warnings.append(
            _issue(
                "hidden_ref_moved",
                f"The hidden-test ref of {len(moved)} case(s) has moved since it was pinned; "
                "they still run the pinned commit",
                moved,
            )
        )
    if gone:
        warnings.append(
            _issue(
                "hidden_ref_gone",
                f"Updraft no longer sees the hidden-test ref of {len(gone)} case(s)",
                gone,
            )
        )


VALIDATION_WARNINGS = {
    UNVALIDATED: "have no validation: nothing shows their hidden tests fail before the fix",
    PENDING: "still being validated",
    STALE: "validated for another base or hidden suite than they will run: validate again",
    FAILED: "failed validation: their hidden tests may grade noise",
}


def preflight(
    bench: Mapping[str, Any],
    done: Mapping[str, Mapping[str, Any]],
    *,
    catalog: Mapping[str, Any] | None,
    history: Mapping[str, Any],
    validation: Mapping[str, str] | None = None,
    max_cells: int | None = None,
) -> dict[str, Any]:
    """What dispatching ``bench`` now would do (module docstring).

    Args:
        bench: A stored bench, or a suite in its shape.
        done: Each dispatched cell's last result, by cell key (``BenchStore.cells``).
        catalog: Updraft's catalog, or ``None`` when it could not be read.
        history: :func:`agent_history` of the arms' agents.
        validation: Each case's validation status; else read from the cases.
        max_cells: The most cells one benchmark holds, when checked here.
    """
    blockers: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    arms: dict[str, str] = dict(bench["arms"])
    cases: list[Mapping[str, Any]] = list(bench["cases"])
    trials = _trials(bench)

    if not arms:
        blockers.append(_issue("no_arms", "Add at least one arm"))
    if not cases:
        blockers.append(_issue("no_cases", "Add at least one case"))
    total = len(arms) * len(cases) * len(trials)
    if max_cells is not None and total > max_cells:
        blockers.append(
            _issue("too_many_cells", f"{total} jobs; one benchmark holds at most {max_cells}")
        )
    judge = bench.get("judge")
    if judge and judge in arms.values():
        blockers.append(_issue("judge_is_arm", "The judge cannot also be an arm's agent", [judge]))

    # The cells: what is dispatched already, and what would be sent now.
    per_arm = {arm: {"agent": agent, "total": 0, "to_send": 0} for arm, agent in arms.items()}
    sending: set[str] = set()
    counts = {"dispatched": 0, "refused": 0, "unsent": 0}
    for case in cases:
        for arm in arms:
            for trial in trials:
                result = done.get(cell_key(case["id"], arm, trial))
                per_arm[arm]["total"] += 1
                if result is not None and dispatched(result):
                    counts["dispatched"] += 1
                    continue
                counts["refused" if result is not None else "unsent"] += 1
                per_arm[arm]["to_send"] += 1
                sending.add(case["id"])
    to_send = counts["refused"] + counts["unsent"]
    live = [case for case in cases if case["id"] in sending]

    # Hidden tests and bases.
    unpinned_hidden = [
        c["id"] for c in live if c.get("hidden_tests") and not c["hidden_tests"].get("sha")
    ]
    if unpinned_hidden:
        blockers.append(
            _issue(
                "hidden_tests_unpinned",
                "Hidden tests without a pinned commit cannot be dispatched",
                unpinned_hidden,
            )
        )
    if (
        catalog is not None
        and not catalog.get("private")
        and any(c.get("hidden_tests") for c in live)
    ):
        blockers.append(
            _issue(
                "hidden_tests_need_private_repo",
                "Hidden tests need a private benchmark repository: Updraft refuses them otherwise",
            )
        )
    statuses = {
        case["id"]: (validation or {}).get(case["id"]) or case_validation(case) for case in cases
    }
    incompatible = [c["id"] for c in live if statuses[c["id"]] == INCOMPATIBLE_BASE]
    if incompatible:
        blockers.append(
            _issue(
                "incompatible_base",
                "Hidden tests already pass at the pinned base of "
                + ", ".join(incompatible)
                + ": every arm would start from a commit they accept, so they grade nothing",
                incompatible,
            )
        )
    for status, text in VALIDATION_WARNINGS.items():
        found = [c["id"] for c in live if statuses[c["id"]] == status]
        if found:
            warnings.append(_issue(f"validation_{status}", f"{len(found)} case(s) {text}", found))
    unpinned = [c["id"] for c in live if not c.get("base_sha")]
    if unpinned:
        warnings.append(
            _issue(
                "unpinned_base",
                f"{len(unpinned)} case(s) have no pinned base: their arms may start from "
                "different commits, so their results are descriptive only",
                unpinned,
            )
        )

    availability = _availability(bench, catalog, blockers, warnings)
    _hidden_refs(live, catalog, warnings)

    # The sample: what the report can conclude from.
    if cases and len(cases) < SMALL_SAMPLE_CASES:
        detail = (
            f"; with fewer than {MIN_SIGNIFICANT_CASES} no difference between arms can be "
            "significant"
            if len(cases) < MIN_SIGNIFICANT_CASES
            else ": only a large difference between arms can be significant"
        )
        warnings.append(_issue("small_sample", f"{len(cases)} case(s){detail}"))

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

    coverage = {status: 0 for status in VALIDATION_STATUSES}
    coverage[NO_HIDDEN_TESTS] = 0
    for status in statuses.values():
        coverage[status] += 1
    return {
        "run_id": bench.get("run_id"),
        "ready": not blockers,
        "cells": {"total": total, **counts, "to_send": to_send, "per_arm": per_arm},
        "sample": {
            "cases": len(cases),
            "arms": len(arms),
            "trials": len(trials),
            "trials_per_arm": len(cases) * len(trials),
        },
        "validation": {"coverage": coverage, "cases": statuses},
        "availability": availability,
        "estimates": estimates,
        "blockers": blockers,
        "warnings": warnings,
        "plan": plan_hash(bench),
        "acknowledge": acknowledgement(warnings, plan_hash(bench)),
    }


def acknowledgement(warnings: list[Mapping[str, Any]], plan: str = "") -> str | None:
    """The fingerprint a dispatch names to say these warnings were seen, for this plan: their
    codes and subjects, so a new warning (or one about another case or arm), or another plan,
    needs seeing again."""
    if not warnings:
        return None
    seen = sorted((w["code"], list(w.get("subjects") or [])) for w in warnings)
    return hashlib.sha256(json.dumps([plan, seen]).encode()).hexdigest()[:16]


def require_clearance(result: Mapping[str, Any], acknowledge: Any, plan: Any) -> None:
    """Refuse a dispatch the preflight blocks, that names another ``plan`` than the one it
    checked, or whose warnings ``acknowledge`` does not name as they are now."""
    if plan != result["plan"]:
        raise PlanChangedError(
            "The benchmark changed since its preflight was confirmed; check it again",
            detail={"plan": result["plan"]},
        )
    if result["blockers"]:
        raise PreflightBlockedError(
            "The preflight found what makes this dispatch wrong: "
            + "; ".join(b["message"] for b in result["blockers"]),
            detail={"blockers": result["blockers"]},
        )
    if result["acknowledge"] is not None and acknowledge != result["acknowledge"]:
        raise PreflightUnacknowledgedError(
            "Review the preflight's warnings and confirm them to dispatch",
            detail={"warnings": result["warnings"], "acknowledge": result["acknowledge"]},
        )
