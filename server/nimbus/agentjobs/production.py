"""Compare a benchmark's difficulty-tier routes with production outcomes (#98).

Pure functions over a benchmark report (:func:`nimbus.agentjobs.benchmark.benchmark_report`)
and stored jobs: no reads, no writes, and nothing here changes a routing config. The
router reads the jobs and hands them here.

**Two populations, never pooled.** The *benchmark* population is its own jobs:
curated tasks, every arm on every task, each task at the tier its jobs report. The
*production* population is real Updraft work finished in a window: jobs no benchmark
dispatched and no smoke test sent, of one job kind (Updraft's event carries no workflow
id, so the kind the run's jobs ran as stands in for it). Each is summarized on its own
and the two are set side by side, joined on **difficulty tier x model**: a benchmark arm
is the model its jobs' credited step ran as; a production job is its credited step's
model at its ``routing.assessedTier``.

**Same measure on both sides.** Success is :func:`nimbus.agentjobs.compare.outcome_class`
on both: only decided jobs (a success or the agent's failure) count, each rate with a 95%
Wilson interval, and the difference with a Newcombe interval. Cost is the whole job's
(``telemetry.costUsd``) and latency the job's duration, both over the jobs that reported
them, with how many did. Benchmark jobs are never merged (auto-merge is off in the sandbox),
so the benchmark's quality signal is its headline (merge readiness) and production's is
its merges, each reported on its own side, never differenced.

**What this can claim.** Production is observational: the router chose each job's model,
production issues are not the benchmark's, and the people who merge are not its reviewer.
A gap between the populations may be the work, the selection or the model, and nothing
here says which (``caveat``). Each row says why its numbers may not transfer:

* ``sparse`` -- fewer than :data:`MIN_SAMPLE` decided jobs on either side;
* ``config_drift`` -- production jobs ran under a config version the benchmark did not;
* ``selection_bias`` -- most of the row's production jobs were tier-routed, so the model
  was picked *because of* the issue;
* ``workload_mismatch`` -- production jobs from repositories the benchmark never ran on;
* ``trend_shift`` -- the row's production success rate in the window's later half is
  distinguishable from its earlier half (drift over time);
* ``inconsistent`` -- production and benchmark success rates are distinguishable;
* ``ambiguous_join`` -- two benchmark arms ran the same model, so production cannot tell
  them apart: the row's benchmark side is the recommended arm's (else the first's) and no
  difference is drawn.

**Proposals, never changes.** For each tier the benchmark routes, ``proposals`` sets its
route beside what production runs that tier on now (the most common model among the
tier's decided production jobs). A proposal is only ever a suggestion for a person to
approve (``requires_human_approval``) and is never applied (``applied: false``). It is
``none`` when the benchmark could not rank the tier, and ``hold`` when the config drifted
anywhere in the tier (the incumbent route's jobs included), the benchmark arm is a small
sample, another arm ran the same model, or production contradicts the benchmark for that
model. Each carries
rollback criteria fixed before the change: the success-rate floor, the most a job may
cost, and the config version the evidence holds for.
"""

from __future__ import annotations

import statistics
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from nimbus.agentjobs.benchmark import DECIDED, NONINFERIORITY_MARGIN, TIERS
from nimbus.agentjobs.compare import (
    BIASED_ROUTING,
    DEFAULT_KIND,
    MIN_SAMPLE,
    newcombe,
    outcome_class,
    wilson,
)
from nimbus.agentjobs.schemas import is_synthetic
from nimbus.agentjobs.store import primary_step

#: What every comparison says before any number.
CAVEAT = (
    "Observational, not causal: production jobs were routed by Updraft, on different "
    "issues from the benchmark's, and merged by people rather than graded by a reviewer. A "
    "difference between the populations may be the work, the selection or the model."
)
#: A row's production jobs are a biased sample when more than this share were tier-routed.
ROUTED_SHARE = 0.5
#: Roll a route back when its mean cost per job exceeds the reference by this factor.
COST_TOLERANCE = 1.5
#: The flags a row may carry, in the order they are listed.
FLAGS = (
    "sparse",
    "config_drift",
    "selection_bias",
    "workload_mismatch",
    "trend_shift",
    "inconsistent",
    "ambiguous_join",
)


def _rate(successes: int, trials: int) -> dict[str, Any] | None:
    """A proportion with its 95% Wilson interval, or ``None`` with no trials."""
    interval = wilson(successes, trials)
    if interval is None:
        return None
    return {
        "rate": successes / trials,
        "interval": list(interval),
        "successes": successes,
        "trials": trials,
    }


def _difference(a: Mapping[str, Any] | None, b: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """``rate(a) - rate(b)`` with Newcombe's interval, and whether it excludes zero."""
    if not a or not b:
        return None
    interval = newcombe(a["successes"], a["trials"], b["successes"], b["trials"])
    if interval is None:  # pragma: no cover - both rates have trials
        return None
    return {
        "difference": a["rate"] - b["rate"],
        "interval": list(interval),
        "distinguishable": interval[0] > 0 or interval[1] < 0,
    }


def _measured(values: list[float], n: int) -> dict[str, Any]:
    """The mean and median of what was reported, and how many of ``n`` reported it."""
    return {
        "mean": statistics.fmean(values) if values else None,
        "median": statistics.median(values) if values else None,
        "reported": len(values),
        "of": n,
    }


def _finished(job: Mapping[str, Any]) -> datetime | None:
    value = job.get("finished_at")
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
    except ValueError:
        return None


def _tier(job: Mapping[str, Any]) -> str | None:
    tier = (job.get("routing") or {}).get("assessed_tier")
    return tier if tier in TIERS else None


def _duration_seconds(job: Mapping[str, Any]) -> float | None:
    millis = (job.get("telemetry") or {}).get("duration_ms")
    if millis is not None:
        return float(millis) / 1000
    seconds = job.get("duration_seconds")
    return float(seconds) if seconds is not None else None


# --------------------------------------------------------------------------- #
# The benchmark population
# --------------------------------------------------------------------------- #


def benchmark_context(
    report: Mapping[str, Any],
    jobs: Iterable[Mapping[str, Any]],
    bench: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """What the run ran under: its config versions, repositories and job kind.

    The config versions are what each job ran (``ran.configVersion``, else the job's own);
    a stored bench adds its repository.
    """
    run_jobs = [
        job
        for job in jobs
        if (job.get("tags") or {}).get("benchmark_id") == report.get("benchmark_id")
        and not is_synthetic(job.get("stack"))
    ]
    configs = {
        version
        for j in run_jobs
        if (version := (j.get("ran") or {}).get("config_version", j.get("config_version")))
        is not None
    }
    repositories = {j["repository"] for j in run_jobs if j.get("repository")}
    if bench is not None and bench.get("repository"):
        repositories.add(bench["repository"])
    kinds = Counter(j["kind"] for j in run_jobs if j.get("kind"))
    return {
        "benchmark_id": report.get("benchmark_id"),
        "jobs": len(run_jobs),
        "config_versions": sorted(configs),
        "repositories": sorted(repositories),
        "workflow": (bench or {}).get("workflow"),
        "kind": kinds.most_common(1)[0][0] if kinds else DEFAULT_KIND,
    }


def _benchmark_side(report: Mapping[str, Any], tier: str, arm: str) -> dict[str, Any]:
    """One arm over one tier's tasks: every decided trial counts once."""
    trials = [
        trial
        for task in report.get("tasks") or []
        if task.get("tier") == tier
        for trial in ((task.get("results") or {}).get(arm) or {}).get("trials") or []
    ]
    decided = [t for t in trials if t.get("outcome") in DECIDED]
    successes = sum(1 for t in decided if t["outcome"] == "success")
    tier_arm = (((report.get("tiers") or {}).get(tier) or {}).get("arms") or {}).get(arm) or {}
    headline = report.get("primary_metric") or "success_rate"
    return {
        "arm": arm,
        "tasks": sum(1 for task in report.get("tasks") or [] if task.get("tier") == tier),
        "decided": len(decided),
        "pending": sum(1 for t in trials if t.get("outcome") == "pending"),
        "success_rate": _rate(successes, len(decided)),
        # The benchmark's own quality signal (merge readiness where it is known).
        "quality": {"metric": headline, "rate": tier_arm.get(headline)},
        "cost_usd": _measured(
            [float(t["cost_usd"]) for t in decided if t.get("cost_usd") is not None], len(decided)
        ),
        "duration_seconds": _measured(
            [t["duration_ms"] / 1000 for t in decided if t.get("duration_ms") is not None],
            len(decided),
        ),
        "small_sample": len(decided) < MIN_SAMPLE,
    }


# --------------------------------------------------------------------------- #
# The production population
# --------------------------------------------------------------------------- #


def _production_pool(
    jobs: Iterable[Mapping[str, Any]],
    *,
    kind: str | None,
    stack: str | None,
    repository: str | None,
) -> tuple[list[Mapping[str, Any]], dict[str, int], int]:
    """Production jobs that can be joined (decided, tiered, with a model), and why the
    rest were left out."""
    excluded = {
        "synthetic": 0,
        "benchmark": 0,
        "filtered": 0,
        "not_attributable": 0,
        "unresolved_outcome": 0,
        "untiered": 0,
        "unknown_model": 0,
    }
    pool: list[Mapping[str, Any]] = []
    read = 0
    for job in jobs:
        read += 1
        if is_synthetic(job.get("stack")):
            excluded["synthetic"] += 1
        elif (job.get("tags") or {}).get("benchmark_id"):
            excluded["benchmark"] += 1
        elif (
            (kind is not None and job.get("kind") != kind)
            or (stack and job.get("stack") != stack)
            or (repository and job.get("repository") != repository)
        ):
            excluded["filtered"] += 1
        elif (verdict := outcome_class(job)) not in DECIDED:
            excluded[
                "not_attributable" if verdict == "not_attributable" else "unresolved_outcome"
            ] += 1
        elif _tier(job) is None:
            excluded["untiered"] += 1
        elif not (primary_step(job) or {}).get("model"):
            excluded["unknown_model"] += 1
        else:
            pool.append(job)
    return pool, excluded, read


def _halves(jobs: list[Mapping[str, Any]]) -> dict[str, Any] | None:
    """The success rate over the earlier and later half of the jobs, by finish time."""
    # By time, then id: never by the job itself (two jobs can finish at the same instant).
    timed = sorted(
        ((t, j) for j in jobs if (t := _finished(j)) is not None),
        key=lambda pair: (pair[0], str(pair[1].get("id") or "")),
    )
    if len(timed) < 2:
        return None
    middle = len(timed) // 2
    early = [j for _, j in timed[:middle]]
    late = [j for _, j in timed[middle:]]

    def rate(group: list[Mapping[str, Any]]) -> dict[str, Any] | None:
        return _rate(sum(1 for j in group if outcome_class(j) == "success"), len(group))

    before, after = rate(early), rate(late)
    return {
        "split_at": timed[middle][0].isoformat(),
        "early": before,
        "late": after,
        "change": _difference(after, before),
    }


def _production_side(jobs: list[Mapping[str, Any]], context: Mapping[str, Any]) -> dict[str, Any]:
    successes = sum(1 for j in jobs if outcome_class(j) == "success")
    merged = [m for j in jobs if (m := (j.get("loop") or {}).get("merged")) is not None]
    sources = Counter(str((j.get("routing") or {}).get("source") or "unreported") for j in jobs)
    configs = Counter(j.get("config_version") for j in jobs)
    repositories = Counter(str(j.get("repository") or "unreported") for j in jobs)
    agents = Counter(str((primary_step(j) or {}).get("agent") or "unreported") for j in jobs)
    known = set(context["config_versions"])
    return {
        "decided": len(jobs),
        "success_rate": _rate(successes, len(jobs)),
        # Production's own quality signal: a person merged the pull request.
        "approval_rate": _rate(sum(1 for m in merged if m), len(merged)),
        "cost_usd": _measured(
            [
                float(cost)
                for j in jobs
                if (cost := (j.get("telemetry") or {}).get("cost_usd")) is not None
            ],
            len(jobs),
        ),
        "duration_seconds": _measured(
            [d for j in jobs if (d := _duration_seconds(j)) is not None], len(jobs)
        ),
        "routing_sources": dict(sorted(sources.items())),
        "config_versions": {
            ("unreported" if v is None else str(v)): n
            for v, n in sorted(configs.items(), key=lambda item: str(item[0]))
        },
        "off_config": sum(n for v, n in configs.items() if v is not None and v not in known),
        "repositories": dict(sorted(repositories.items())),
        "agents": dict(sorted(agents.items())),
        "trend": _halves(jobs),
        "small_sample": len(jobs) < MIN_SAMPLE,
    }


# --------------------------------------------------------------------------- #
# Rows, proposals, the comparison
# --------------------------------------------------------------------------- #


def _flags(
    benchmark: Mapping[str, Any] | None,
    production: Mapping[str, Any] | None,
    context: Mapping[str, Any],
    difference: Mapping[str, Any] | None,
    shared_model: bool,
) -> list[str]:
    flags: set[str] = set()
    if (
        benchmark is None
        or production is None
        or benchmark["small_sample"]
        or production["small_sample"]
    ):
        flags.add("sparse")
    if production is not None:
        if production["off_config"] or not context["config_versions"]:
            flags.add("config_drift")
        routed = sum(n for s, n in production["routing_sources"].items() if s in BIASED_ROUTING)
        if production["decided"] and routed / production["decided"] > ROUTED_SHARE:
            flags.add("selection_bias")
        known = set(context["repositories"])
        if any(repo not in known for repo in production["repositories"]):
            flags.add("workload_mismatch")
        trend = production["trend"]
        if trend and trend["change"] and trend["change"]["distinguishable"]:
            flags.add("trend_shift")
    if difference and difference["distinguishable"]:
        flags.add("inconsistent")
    if shared_model:
        flags.add("ambiguous_join")
    return [flag for flag in FLAGS if flag in flags]


def _current_route(pool: list[Mapping[str, Any]], tier: str) -> dict[str, Any] | None:
    """What production runs ``tier`` on now: its most common model (of equal counts, the
    one seen last)."""
    jobs = [j for j in pool if _tier(j) == tier]
    if not jobs:
        return None
    counts = Counter(str((primary_step(j) or {}).get("model")) for j in jobs)
    last = {str((primary_step(j) or {}).get("model")): i for i, j in enumerate(jobs)}
    model = max(counts, key=lambda m: (counts[m], last[m]))
    return {
        "model": model,
        "jobs": counts[model],
        "of": len(jobs),
        "share": counts[model] / len(jobs),
    }


def _rollback(
    tier: str,
    recommended: Mapping[str, Any],
    current: Mapping[str, Any] | None,
    rows: Mapping[tuple[str, str], Mapping[str, Any]],
    context: Mapping[str, Any],
) -> dict[str, Any]:
    """When to undo the route, fixed before it is made."""
    current_row = rows.get((tier, current["model"])) if current else None
    current_prod = (current_row or {}).get("production") or {}
    reference = None
    if current_prod and not current_prod["small_sample"] and current_prod["success_rate"]:
        reference, basis = current_prod["success_rate"]["rate"], "current_production"
    else:
        bench_rate = ((rows.get((tier, recommended["model"])) or {}).get("benchmark") or {}).get(
            "success_rate"
        )
        reference, basis = (bench_rate["rate"], "benchmark") if bench_rate else (None, "none")
    cost_reference = (current_prod.get("cost_usd") or {}).get("mean")
    if cost_reference is None:
        bench = (rows.get((tier, recommended["model"])) or {}).get("benchmark") or {}
        cost_reference = (bench.get("cost_usd") or {}).get("mean")
    floor = max(0.0, reference - NONINFERIORITY_MARGIN) if reference is not None else None
    max_cost = cost_reference * COST_TOLERANCE if cost_reference is not None else None
    criteria = [
        f"Watch the first {MIN_SAMPLE} decided {tier} jobs on the new route before judging it."
    ]
    if floor is not None:
        criteria.append(
            f"Roll back if the 95% upper bound of their success rate falls below {floor:.0%} "
            f"({basis.replace('_', ' ')} {reference:.0%} less {NONINFERIORITY_MARGIN:.0%})."
        )
    if max_cost is not None:
        criteria.append(
            f"Roll back if their mean cost per job exceeds ${max_cost:.2f} "
            f"({COST_TOLERANCE:g}x ${cost_reference:.2f})."
        )
    versions = ", ".join(str(v) for v in context["config_versions"]) or "unknown"
    criteria.append(
        f"Re-run the benchmark before keeping the route past a config version other than "
        f"{versions}."
    )
    return {
        "min_jobs": MIN_SAMPLE,
        "success_rate_floor": floor,
        "floor_basis": basis,
        "max_cost_per_job_usd": max_cost,
        "config_versions": context["config_versions"],
        "criteria": criteria,
    }


def _proposal(
    tier: str,
    entry: Mapping[str, Any],
    pool: list[Mapping[str, Any]],
    rows: Mapping[tuple[str, str], Mapping[str, Any]],
    context: Mapping[str, Any],
) -> dict[str, Any]:
    rec = entry.get("recommendation") or {}
    current = _current_route(pool, tier)
    out: dict[str, Any] = {
        "tier": tier,
        "recommended": {
            key: rec.get(key) for key in ("arm", "agent", "model", "basis", "advisory")
        },
        "current": current,
        "status": "none",
        "reasons": [],
        # Shown for a person to decide on; nothing here ever changes a routing config.
        "requires_human_approval": True,
        "applied": False,
        "rollback": None,
    }
    if not rec.get("arm"):
        reasons = list(rec.get("issues") or []) or ["The benchmark names no arm for this tier."]
        return out | {"reasons": reasons}
    if not rec.get("model"):
        return out | {
            "status": "hold",
            "reasons": ["The recommended arm's model is unknown, so production cannot be joined."],
        }
    row = rows.get((tier, rec["model"])) or {}
    reasons: list[str] = []
    # Drift anywhere in the tier, the incumbent route's included: a route with no
    # production history of its own would otherwise replace one seen only under a newer config.
    if any(
        "config_drift" in other.get("flags", [])
        for (other_tier, _), other in rows.items()
        if other_tier == tier
    ):
        reasons.append(
            "Production in this tier ran under a config version the benchmark did not; "
            "re-run it first."
        )
    if "ambiguous_join" in row.get("flags", []):
        reasons.append(
            "Another benchmark arm ran this model too, so production evidence cannot be "
            "credited to the recommended arm."
        )
    if (row.get("benchmark") or {}).get("small_sample", True):
        reasons.append(f"Fewer than {MIN_SAMPLE} decided benchmark jobs for this arm and tier.")
    difference = row.get("difference")
    if difference and difference["distinguishable"] and difference["interval"][1] < 0:
        reasons.append(
            "Production does distinguishably worse with this model in this tier than the "
            "benchmark did."
        )
    if current and current["model"] == rec["model"]:
        status = "no_change"
    else:
        status = "hold" if reasons else "proposed"
    if rec.get("advisory"):
        reasons.append(
            "Advisory: the reviewer behind the benchmark's quality calls is not yet shown to "
            "agree with people (nimbus bench calibrate)."
        )
    return out | {
        "status": status,
        "reasons": reasons,
        "rollback": _rollback(tier, rec, current, rows, context) if status != "no_change" else None,
    }


def production_comparison(
    report: Mapping[str, Any],
    production_jobs: Iterable[Mapping[str, Any]],
    context: Mapping[str, Any],
    *,
    kind: str | None = None,
    stack: str | None = None,
    repository: str | None = None,
) -> dict[str, Any]:
    """Set a benchmark run's tier routes beside production outcomes.

    Args:
        report: The run's :func:`~nimbus.agentjobs.benchmark.benchmark_report`.
        production_jobs: Stored jobs finished in the production window; benchmark and
            synthetic jobs among them are left out and counted.
        context: :func:`benchmark_context` for the run.
        kind: The job kind compared (default: the kind the run's jobs ran as).
        stack, repository: Keep only production jobs that match.
    """
    kind = kind or context["kind"]
    pool, excluded, read = _production_pool(
        production_jobs, kind=kind, stack=stack, repository=repository
    )
    by_row: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for job in pool:
        by_row.setdefault((_tier(job), str(primary_step(job)["model"])), []).append(job)  # type: ignore[arg-type]

    summary = report.get("summary") or {}
    arm_models = {arm: (summary.get(arm) or {}).get("model") for arm in report.get("arms") or []}
    model_counts = Counter(m for m in arm_models.values() if m)
    unjoinable = sorted(arm for arm, model in arm_models.items() if not model)

    rows: dict[tuple[str, str], dict[str, Any]] = {}
    for tier in TIERS:
        if tier not in (report.get("tiers") or {}):
            continue
        recommended = (report["tiers"][tier].get("recommendation") or {}).get("arm")
        for arm, model in arm_models.items():
            if not model:
                continue
            bench_side = _benchmark_side(report, tier, arm)
            key = (tier, model)
            if key in rows:
                # A second arm on the same model: production cannot tell the two apart
                # (flagged ``ambiguous_join``), but the row's benchmark side is always the
                # recommended arm's own, never another arm's.
                rows[key]["benchmark_arms"].append(arm)
                if arm == recommended:
                    rows[key] |= {"recommended": True, "benchmark": bench_side}
                continue
            rows[key] = {
                "tier": tier,
                "model": model,
                "population": "both",
                "benchmark_arms": [arm],
                "recommended": arm == recommended,
                "benchmark": bench_side,
            }
    for (tier, model), jobs in by_row.items():
        row = rows.setdefault(
            (tier, model),
            {
                "tier": tier,
                "model": model,
                "population": "production_only",
                "benchmark_arms": [],
                "recommended": False,
                "benchmark": None,
            },
        )
        row["production"] = _production_side(jobs, context)
    for (_tier_name, model), row in rows.items():
        row.setdefault("production", None)
        if row["production"] is None:
            row["population"] = "benchmark_only"
        bench_rate = (row["benchmark"] or {}).get("success_rate")
        prod_rate = (row["production"] or {}).get("success_rate")
        ambiguous = model_counts[model] > 1
        # Production on a model two arms ran is neither arm's: no difference is drawn.
        row["difference"] = None if ambiguous else _difference(prod_rate, bench_rate)
        row["flags"] = _flags(
            row["benchmark"],
            row["production"],
            context,
            row["difference"],
            ambiguous,
        )

    ordered = sorted(
        rows.values(), key=lambda r: (TIERS.index(r["tier"]), not r["recommended"], r["model"])
    )
    proposals = [
        _proposal(tier, entry, pool, rows, context)
        for tier, entry in (report.get("tiers") or {}).items()
        if tier in TIERS
    ]
    tiered = len(pool) + excluded["unknown_model"]
    covered = sum(len(jobs) for key, jobs in by_row.items() if rows[key]["benchmark"] is not None)
    coverage = {
        # Decided production jobs of the kind compared, and how many carry a tier and a
        # model, and of those how many ran a model the benchmark tested at that tier.
        "decided": tiered + excluded["untiered"],
        "tiered": tiered,
        "joinable": len(pool),
        "benchmarked": covered,
        "rate": covered / len(pool) if pool else None,
    }
    return {
        "basis": "observational",
        "caveat": CAVEAT,
        "benchmark_id": report.get("benchmark_id"),
        "kind": kind,
        "benchmark": dict(context),
        "production": {"jobs_read": read, "excluded": excluded},
        "coverage": coverage,
        "rows": ordered,
        "proposals": proposals,
        "warnings": _warnings(report, context, excluded, coverage, ordered, unjoinable),
    }


def _warnings(
    report: Mapping[str, Any],
    context: Mapping[str, Any],
    excluded: Mapping[str, int],
    coverage: Mapping[str, Any],
    rows: list[Mapping[str, Any]],
    unjoinable: list[str],
) -> list[str]:
    warnings: list[str] = []
    if not report.get("tiers"):
        warnings.append(
            "The benchmark reports no difficulty tiers (routing.assessedTier), so there is "
            "nothing to compare production with."
        )
    if not context["config_versions"]:
        warnings.append(
            "The benchmark's config version is unknown, so config drift cannot be ruled out."
        )
    if not coverage["joinable"]:
        warnings.append("No decided production jobs with a tier and a model in this window.")
    if excluded["untiered"]:
        warnings.append(
            f"{excluded['untiered']} production job(s) report no difficulty tier and were left out."
        )
    if excluded["unknown_model"]:
        warnings.append(
            f"{excluded['unknown_model']} production job(s) report no model and were left out."
        )
    if excluded["unresolved_outcome"]:
        warnings.append(
            f"{excluded['unresolved_outcome']} production job(s) had a missing or "
            "unrecognized outcome and were left out rather than counted as failures."
        )
    if unjoinable:
        warnings.append(
            f"Arms with no single model cannot be joined to production: {', '.join(unjoinable)}."
        )
    drifted = sorted({r["tier"] for r in rows if "config_drift" in r["flags"]})
    if drifted:
        warnings.append(
            f"Config drift in {', '.join(drifted)}: production ran under a config version "
            "the benchmark did not."
        )
    sparse = [f"{r['tier']}/{r['model']}" for r in rows if "sparse" in r["flags"]]
    if sparse:
        warnings.append(
            f"Fewer than {MIN_SAMPLE} decided jobs on a side: {', '.join(sparse)}. "
            "Treat those rows as anecdotes."
        )
    if any("selection_bias" in r["flags"] for r in rows):
        warnings.append(
            "Most production jobs in some rows were tier-routed: the model was chosen for "
            "the issue, so those rates partly describe the work."
        )
    return warnings
