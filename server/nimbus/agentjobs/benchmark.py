"""Report a benchmark run as a paired comparison of its arms.

Pure functions over stored jobs, like :mod:`nimbus.agentjobs.compare`: the
router reads the jobs and hands them here.

**What this can claim.** A benchmark (software-factory-cli #112) dispatches the
same cases once per arm, and each job carries ``benchmark.runId`` / ``caseId``
/ ``arm``. Unlike the observational comparison, every arm got the same work, so
two arms are compared *case by case*: on the cases both decided, how many only
one of them solved. An exact McNemar test on those discordant cases says
whether the difference is more than chance.

**Outcomes** follow :func:`nimbus.agentjobs.compare.outcome_class` exactly. A
``success`` or ``failure`` is *decided*; a ``not_attributable`` or
``unresolved`` job is ``excluded``, under that reason, and never counted either
way. A case/arm with no stored job yet -- or whose only job was retried and the
retry has not finished -- is ``pending``.

**Quality.** Where Updraft reports them (software-factory-cli #223, #224):

* Hidden tests are the headline quality signal: a suite the agent never saw,
  run against its final head. On a decided case, ``passed`` is a pass and
  ``failed`` or ``not-run`` (the agent never produced a head to test) a fail;
  ``error`` is the harness's failure, not the agent's, and is not counted.
* Acceptance is met on a decided case when every mandatory criterion is
  (``met == total``, ``total > 0``); ``unverified`` is not met.
"""

from __future__ import annotations

import itertools
import math
import re
import statistics
from collections.abc import Iterable, Mapping
from typing import Any, Literal

from nimbus.agentjobs.compare import MIN_SAMPLE, outcome_class, wilson
from nimbus.agentjobs.schemas import is_synthetic
from nimbus.errors import BadRequestError

Outcome = Literal["success", "failure", "excluded", "pending"]

#: A difference is ``distinguishable`` when McNemar's p is below this.
ALPHA = 0.05
#: Hidden-test statuses that count, and whether each is a pass. Anything else
#: (``error``, or a status added later) is left out.
HIDDEN_TEST_PASSES = {"passed": True, "failed": False, "not-run": False}
#: The metrics arms are paired on: the job's outcome, and its hidden tests.
PAIR_METRICS = ("success", "hidden_tests")
#: A case or arm id, as Updraft's benchmark dispatch accepts it.
BENCHMARK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
#: The most arms and cases one report covers -- asked for and seen together --
#: so a request cannot make the case x arm grid, and the pairs over it, unbounded.
MAX_ARMS = 16
MAX_CASES = 500


class BenchmarkTooLargeError(BadRequestError):
    code = "benchmark_too_large"


class InvalidBenchmarkIdError(BadRequestError):
    code = "invalid_benchmark_id"


def _check_ids(kind: str, ids: Iterable[str] | None) -> None:
    bad = [value for value in ids or [] if not BENCHMARK_ID.match(value)]
    if bad:
        raise InvalidBenchmarkIdError(
            f"Not a benchmark {kind} id: {bad[0][:80]!r}",
            detail={"kind": kind, "pattern": BENCHMARK_ID.pattern},
        )


def _check_size(arm_names: list[str], case_ids: list[str]) -> None:
    if len(arm_names) > MAX_ARMS or len(case_ids) > MAX_CASES:
        raise BenchmarkTooLargeError(
            f"A report covers at most {MAX_ARMS} arms and {MAX_CASES} cases; "
            f"this one has {len(arm_names)} and {len(case_ids)}",
            detail={
                "arms": len(arm_names),
                "cases": len(case_ids),
                "max_arms": MAX_ARMS,
                "max_cases": MAX_CASES,
            },
        )


def mcnemar_exact(a_only: int, b_only: int) -> float:
    """The two-sided exact McNemar p-value for two discordant counts.

    Under the null each discordant case is a fair coin, so this is a binomial
    test of ``min(a_only, b_only)`` in ``a_only + b_only`` at 1/2. No discordant
    cases is no evidence of a difference: ``1.0``.
    """
    n = a_only + b_only
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(min(a_only, b_only) + 1)) / 2**n
    return min(1.0, 2 * tail)


def _benchmark(job: Mapping[str, Any]) -> Mapping[str, Any]:
    return job.get("benchmark") or {}


def _in_scope(job: Mapping[str, Any], stack: str | None) -> bool:
    """A real (non-synthetic) benchmark job on the stack asked for."""
    if is_synthetic(job.get("stack")) or (stack and job.get("stack") != stack):
        return False
    return bool(_benchmark(job).get("run_id"))


def _hidden_pass(job: Mapping[str, Any]) -> bool | None:
    status = ((job.get("quality") or {}).get("hidden_tests") or {}).get("status")
    return HIDDEN_TEST_PASSES.get(status) if isinstance(status, str) else None


def _acceptance_met(job: Mapping[str, Any]) -> bool | None:
    acceptance = (job.get("quality") or {}).get("acceptance") or {}
    total, met = acceptance.get("total"), acceptance.get("met")
    if not total or met is None:
        return None
    return met >= total


def _duration_ms(job: Mapping[str, Any]) -> int | None:
    duration = (job.get("telemetry") or {}).get("duration_ms")
    if duration is not None:
        return int(duration)
    seconds = job.get("duration_seconds")
    return round(seconds * 1000) if seconds is not None else None


def _pending() -> dict[str, Any]:
    return {
        "job_id": None,
        "id": None,
        "outcome": "pending",
        "excluded_reason": None,
        "hidden_tests": None,
        "acceptance": None,
        "rounds": None,
        "merged": None,
        "cost_usd": None,
        "duration_ms": None,
    }


def case_result(job: Mapping[str, Any] | None) -> dict[str, Any]:
    """One case/arm's result from its job, or ``pending`` with none."""
    if job is None:
        return _pending()
    verdict = outcome_class(job)
    decided = verdict in ("success", "failure")
    quality = job.get("quality") or {}
    loop = job.get("loop") or {}
    return {
        "job_id": job.get("job_id"),
        # The id ``GET /agent-jobs/{id}`` serves the whole job under.
        "id": job.get("id"),
        "outcome": verdict if decided else "excluded",
        "excluded_reason": None
        if decided
        else ("not_attributable" if verdict == "not_attributable" else "unresolved_outcome"),
        "hidden_tests": quality.get("hidden_tests"),
        "acceptance": quality.get("acceptance"),
        "rounds": loop.get("rounds"),
        "merged": loop.get("merged"),
        "cost_usd": (job.get("telemetry") or {}).get("cost_usd"),
        "duration_ms": _duration_ms(job),
    }


def _ordered(expected: Iterable[str] | None, seen: Iterable[str]) -> list[str]:
    """What was asked for, in its order, then anything else seen, sorted."""
    first = list(dict.fromkeys(expected or []))
    return first + sorted(set(seen) - set(first))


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


def _summarize(results: list[tuple[dict[str, Any], Mapping[str, Any] | None]]) -> dict[str, Any]:
    """One arm across its cases. ``results`` pairs each result with its job."""
    decided = [(r, job) for r, job in results if job is not None and r["outcome"] != "excluded"]
    succeeded = sum(1 for r, _ in decided if r["outcome"] == "success")
    hidden = [p for _, job in decided if (p := _hidden_pass(job)) is not None]
    accepted = [m for _, job in decided if (m := _acceptance_met(job)) is not None]
    rounds = [float(r["rounds"]) for r, _ in decided if r["rounds"] is not None]
    durations = [r["duration_ms"] for r, _ in decided if r["duration_ms"] is not None]
    # Cost per success only when every decided job reported its cost: an arm
    # whose unpriced jobs are its failures would otherwise look cheap. Coverage
    # says how far off a null one is; pairs compare cost on a common case set.
    costed = [r for r, _ in decided if r["cost_usd"] is not None]
    costed_successes = sum(1 for r in costed if r["outcome"] == "success")
    fully_costed = len(costed) == len(decided)
    pending = sum(1 for r, _ in results if r["outcome"] == "pending")
    return {
        "success_rate": _rate(succeeded, len(decided)),
        "hidden_test_pass_rate": _rate(sum(hidden), len(hidden)),
        "acceptance_met_rate": _rate(sum(accepted), len(accepted)),
        # Hidden tests, where they ran, are what the arm's quality is judged on.
        "headline": "hidden_test_pass_rate" if hidden else "success_rate",
        "mean_rounds": statistics.fmean(rounds) if rounds else None,
        "cost_per_success": _cost_per_success(costed)
        if fully_costed and costed_successes
        else None,
        "cost_coverage": {"costed": len(costed), "decided": len(decided)},
        "median_duration_ms": statistics.median(durations) if durations else None,
        "decided": len(decided),
        "excluded": sum(1 for r, _ in results if r["outcome"] == "excluded"),
        "completed": len(results) - pending,
        "pending": pending,
        "small_sample": len(decided) < MIN_SAMPLE,
    }


def _cost_per_success(results: Iterable[Mapping[str, Any]]) -> float | None:
    results = list(results)
    successes = sum(1 for r in results if r["outcome"] == "success")
    return sum(r["cost_usd"] for r in results) / successes if successes else None


def _paired_cost(
    a: str, b: str, cases: list[dict[str, tuple[dict[str, Any], Mapping[str, Any] | None]]]
) -> dict[str, Any] | None:
    """Each arm's cost per success over the cases both decided and both costed."""
    common = [
        (case[a][0], case[b][0])
        for case in cases
        if all(
            case[arm][0]["outcome"] in ("success", "failure")
            and case[arm][0]["cost_usd"] is not None
            for arm in (a, b)
        )
    ]
    if not common:
        return None
    return {
        "a": _cost_per_success(ra for ra, _ in common),
        "b": _cost_per_success(rb for _, rb in common),
        "cases": len(common),
    }


def _passed(result: Mapping[str, Any], job: Mapping[str, Any] | None, metric: str) -> bool | None:
    """Whether a case/arm passed on ``metric``; ``None`` when it was not decided."""
    if job is None or result["outcome"] not in ("success", "failure"):
        return None
    if metric == "hidden_tests":
        return _hidden_pass(job)
    return result["outcome"] == "success"


def _pair(
    a: str,
    b: str,
    metric: str,
    cases: list[dict[str, tuple[dict[str, Any], Mapping[str, Any] | None]]],
) -> dict[str, Any] | None:
    counts = {"a_only": 0, "b_only": 0, "both": 0, "neither": 0}
    for case in cases:
        pa, pb = _passed(*case[a], metric), _passed(*case[b], metric)
        if pa is None or pb is None:
            continue
        key = "both" if pa and pb else "a_only" if pa else "b_only" if pb else "neither"
        counts[key] += 1
    paired = sum(counts.values())
    if metric != "success" and paired == 0:
        return None
    p = mcnemar_exact(counts["a_only"], counts["b_only"]) if paired else None
    return {
        "a": a,
        "b": b,
        "metric": metric,
        **counts,
        "cases": paired,
        "mcnemar_p": p,
        "distinguishable": p is not None and p < ALPHA,
        "small_sample": paired < MIN_SAMPLE,
        **({"cost_per_success": _paired_cost(a, b, cases)} if metric == "success" else {}),
    }


def benchmark_report(
    jobs: Iterable[Mapping[str, Any]],
    run_id: str,
    *,
    stack: str | None = None,
    arms: Iterable[str] | None = None,
    cases: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Pair a benchmark run's jobs by case and compare its arms.

    Args:
        jobs: Stored jobs (:func:`nimbus.agentjobs.store.record_of` shape),
            oldest first.
        run_id: The benchmark run (``benchmark.run_id``).
        stack: Keep only jobs from this Updraft stack.
        arms, cases: What the run dispatched, when the caller knows. Each one
            with no job yet is reported ``pending``; without them, only arms
            and cases some job has reported are known.

    Every arm is paired with every later arm, on the job's outcome and, where
    both ran them, on hidden tests.

    Raises:
        InvalidBenchmarkIdError: An ``arms``/``cases`` entry is not an id
            Updraft's dispatch would accept.
        BenchmarkTooLargeError: More than :data:`MAX_ARMS` arms or
            :data:`MAX_CASES` cases, counting those asked for and those seen.
    """
    _check_ids("arm", arms)
    _check_ids("case", cases)
    grouped: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    unlabelled = 0
    for job in jobs:
        if not _in_scope(job, stack) or _benchmark(job).get("run_id") != run_id:
            continue
        case_id, arm = _benchmark(job).get("case_id"), _benchmark(job).get("arm")
        if not case_id or not arm:
            unlabelled += 1
            continue
        grouped.setdefault((case_id, arm), []).append(job)

    arm_names = _ordered(arms, (arm for _, arm in grouped))
    case_ids = _ordered(cases, (case_id for case_id, _ in grouped))
    _check_size(arm_names, case_ids)
    duplicates = 0
    table: list[dict[str, tuple[dict[str, Any], Mapping[str, Any] | None]]] = []
    for case_id in case_ids:
        row: dict[str, tuple[dict[str, Any], Mapping[str, Any] | None]] = {}
        for arm in arm_names:
            # A job that was retried is superseded by its retry; until the retry
            # finishes, the case/arm is pending. Of several current jobs (a
            # re-dispatch), the latest finished counts.
            current = [j for j in grouped.get((case_id, arm), []) if not j.get("retried_as")]
            duplicates += max(0, len(current) - 1)
            job = current[-1] if current else None
            row[arm] = (case_result(job), job)
        table.append(row)

    summary = {arm: _summarize([row[arm] for row in table]) for arm in arm_names}
    pairs = [
        pair
        for metric in PAIR_METRICS
        for a, b in itertools.combinations(arm_names, 2)
        if (pair := _pair(a, b, metric, table)) is not None
    ]
    pending = sum(s["pending"] for s in summary.values())
    return {
        "run_id": run_id,
        "basis": "paired",
        "arms": arm_names,
        "cases": [
            {"case_id": case_id, "results": {arm: row[arm][0] for arm in arm_names}}
            for case_id, row in zip(case_ids, table, strict=True)
        ],
        "summary": summary,
        "pairs": pairs,
        "pending": pending,
        "complete": bool(table) and pending == 0,
        "warnings": _warnings(summary, pairs, pending, duplicates, unlabelled, bool(table)),
    }


def _warnings(
    summary: Mapping[str, Mapping[str, Any]],
    pairs: list[Mapping[str, Any]],
    pending: int,
    duplicates: int,
    unlabelled: int,
    any_cases: bool,
) -> list[str]:
    warnings: list[str] = []
    if not any_cases:
        warnings.append("No jobs for this run yet.")
        return warnings
    if pending:
        warnings.append(f"{pending} case/arm result(s) are still pending.")
    excluded = sum(s["excluded"] for s in summary.values())
    if excluded:
        warnings.append(
            f"{excluded} result(s) had an outcome that was not the agent's or was not known, "
            "and are left out of every rate and pair."
        )
    small = [arm for arm, s in summary.items() if s["small_sample"]]
    if small:
        warnings.append(
            f"Fewer than {MIN_SAMPLE} decided cases: {', '.join(small)}. "
            "Treat those rates as anecdotes, not measurements."
        )
    if duplicates:
        warnings.append(
            f"{duplicates} case/arm(s) had more than one current job; the latest finished counts."
        )
    if unlabelled:
        warnings.append(f"{unlabelled} job(s) in this run named no case or arm and were left out.")
    decided_pairs = [p for p in pairs if p["metric"] == "success" and p["cases"]]
    if decided_pairs and not any(p["distinguishable"] for p in decided_pairs):
        warnings.append(
            "No two arms' outcomes are distinguishable at 95% on the cases both decided."
        )
    return warnings


def list_runs(
    jobs: Iterable[Mapping[str, Any]], *, stack: str | None = None
) -> list[dict[str, Any]]:
    """The benchmark runs among ``jobs``, most recently finished first."""
    runs: dict[str, dict[str, Any]] = {}
    for job in jobs:
        if not _in_scope(job, stack):
            continue
        bench = _benchmark(job)
        run = runs.setdefault(
            bench["run_id"],
            {"arms": set(), "cases": set(), "jobs": 0, "finished": []},
        )
        if bench.get("arm"):
            run["arms"].add(bench["arm"])
        if bench.get("case_id"):
            run["cases"].add(bench["case_id"])
        run["jobs"] += 1
        if job.get("finished_at"):
            run["finished"].append(job["finished_at"])
    listed = [
        {
            "run_id": run_id,
            "arms": sorted(run["arms"]),
            "case_count": len(run["cases"]),
            "jobs": run["jobs"],
            "first_finished_at": min(run["finished"], default=None),
            "last_finished_at": max(run["finished"], default=None),
        }
        for run_id, run in runs.items()
    ]
    return sorted(listed, key=lambda r: r["last_finished_at"] or "", reverse=True)
