"""Report a benchmark as a paired comparison of its arms.

Pure functions over stored jobs, like :mod:`nimbus.agentjobs.compare`: the router reads the
jobs and hands them here.

**What a benchmark job is.** An ordinary Updraft job of a team run
(``POST /api/team-runs``), tagged ``benchmarkId``, ``taskId``, ``team`` and ``trial``.
An arm is a team: an Updraft pool. Jobs of Updraft's older per-agent dispatch carry ``arm``
in place of ``team`` and are read the same way. Each job gets the normal review, revisions
and CI. Its Job Finished event echoes the tags and adds ``ran``: the commit it started from
(``baseSha``) and a fingerprint of the issue's title and body as its agent was given them
(``issueFingerprint``). Which agents and models wrote and reviewed the code are in
``steps``. Jobs are grouped benchmark -> task -> arm -> trial by the tags alone.

**Comparability is decided after the run, from ``ran``.** The arms of a task are
comparable when every job of it ran the same ``baseSha`` and ``issueFingerprint``. A task
whose jobs differ, or that has a job that did not report both, is shown but left out of
the pairs and of every tier's recommendation. Two benchmarks compare
(:func:`comparability`) when their tasks' ``(baseSha, issueFingerprint)`` and their
reviewer (the review steps' agent and model) match.

**Outcomes** start with :func:`nimbus.agentjobs.compare.outcome_class`.
A current hidden-test result determines success or failure for a decided job. A
``success`` or ``failure`` is *decided*; a ``not_attributable`` or ``unresolved`` job is
``excluded``, under that reason, and never counted either way. A task/arm with no stored
job yet -- or whose only job was retried and the retry has not finished -- is ``pending``.

**Retries.** A job a retry superseded (:mod:`nimbus.agentjobs.retries`) is no outcome at
all: the caller leaves it out of ``jobs`` and names it in ``superseded``, and it is only
listed, as the trial's ``superseded_jobs``. The trial is its latest attempt's, ``pending``
until that finishes.

**Grading** uses what the event already carries:

* the review: ``quality.acceptance`` (met when every mandatory criterion is),
  ``quality.findings`` (``blocker`` count) and the loop's last ``verdict``;
* CI: the job's ``verificationPassed``, ``quality.tests`` (no failed test) and
  ``quality.checks`` (no error), each where reported;
* ``merge_ready``: an Updraft ``success`` whose CI passed, whose review said ``ready-to-merge``
  with no blocker and every acceptance criterion met. Any one of those known to have
  failed makes it ``False``; otherwise it is unknown (``None``).

**Hidden tests** are Nimbus's own, objective grade. ``grade_bench`` runs a task's
hidden tests (:mod:`nimbus.agentjobs.hidden_tests`) against each job's pull request head
and stores the result beside the bench; the router attaches it to the job as ``grade``.
A trial ``hidden_tests_passed`` when its grade says so for the job's own head; a job that
left no head did not pass; a grader error, or no grade, is unknown (``None``). An excluded
job's is ``None`` too. ``grade_passed`` is the grade of the head a job left whether or not
it is excluded: a job whose review was deferred is, with its agent's work done and graded.

A grade counts only if it was made under the task's grading definition (``validation``):
the one recorded for the task when the benchmark was dispatched or graded, else the one
all the task's grades share. A job graded under another -- other hidden tests, command or
image, or a regrade that reached only some teams -- is unknown, and no ranking rests on a
task so graded.

The headline is ``hidden_test_pass_rate`` for a benchmark recorded as having hidden tests,
from its first job on, and for any other once a job is graded; else
``merge_ready_rate`` when any job's readiness is known, else ``success_rate``. Arms are
paired on ``success``, ``merge_ready`` and ``hidden_tests``.

**Trials.** Each trial is its own job. An arm's rates count *trials*; two arms are still
compared *task by task*: McNemar on each task's majority outcome (a task where either arm's
decided trials split evenly is a tie, left out and counted), and the mean per-task
difference in pass rate, with a bootstrap 95% interval that resamples tasks. A task is
paired only once every trial of it has finished on both arms.

**Difficulty tiers.** Each task takes the tier its jobs report (``routing.assessedTier``),
and ``tiers`` gives each tier's arm rates and, on enough comparable evidence, an arm to
route it to: the tier's best on the headline metric unless a cheaper arm is
*noninferior* to it (:func:`shortfall_bound`, within ``NONINFERIORITY_MARGIN``,
Bonferroni-adjusted over every ordered pair of arms). It is always advisory.
"""

from __future__ import annotations

import itertools
import math
import random
import re
import statistics
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any, Literal

from nimbus.agentjobs import hidden_tests
from nimbus.agentjobs.compare import (
    MIN_SAMPLE,
    UNKNOWN,
    _describe,
    _mean,
    _reported,
    outcome_class,
    wilson,
)
from nimbus.agentjobs.schemas import is_synthetic
from nimbus.agentjobs.store import AUTHOR_STEP_KINDS, primary_step
from nimbus.errors import BadRequestError
from nimbus.evals.compare import model_family

Outcome = Literal["success", "failure", "excluded", "pending"]

#: A difference is ``distinguishable`` when McNemar's p is below this.
ALPHA = 0.05
#: The metrics arms are paired on: the job's outcome, whether it was merge-ready, and
#: whether it passed the task's hidden tests.
PAIR_METRICS = ("success", "merge_ready", "hidden_tests")
#: The summary field each paired metric is the headline of.
HEADLINES = {
    "success": "success_rate",
    "merge_ready": "merge_ready_rate",
    "hidden_tests": "hidden_test_pass_rate",
}
#: The headlines a quality ranking can rest on: a graded quality call, not a bare outcome.
QUALITY_HEADLINES = ("hidden_test_pass_rate", "merge_ready_rate")
#: A benchmark, task or arm id, as Nimbus sends them in a job's tags.
BENCHMARK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
#: The most arms and tasks one report covers -- asked for and seen together.
MAX_ARMS = 16
MAX_TASKS = 500
#: The most trials of one task/arm, and the most task x arm x trial cells one report covers.
MAX_TRIALS = 20
MAX_CELLS = MAX_ARMS * MAX_TASKS
#: The bootstrap behind a pair's pass-rate difference interval (seeded: deterministic).
BOOTSTRAP_RESAMPLES = 1000
BOOTSTRAP_SEED = 81
DECIDED = ("success", "failure")
#: The input-size buckets, by the credited step's input tokens.
INPUT_BUCKETS: tuple[tuple[str, int | None], ...] = (
    ("<50k", 49_999),
    ("50-200k", 200_000),
    (">200k", None),
)
#: How far (in per-task pass rate) a cheaper arm may fall below a tier's best and still
#: route that tier, fixed before any run is read.
NONINFERIORITY_MARGIN = 0.05
#: Updraft's difficulty tiers (``routing.assessedTier``), easiest first.
TIERS = ("routine", "standard", "complex", "high-risk")
#: What a tier's arms report: the fields of an arm's ``summary`` without its profile.
TIER_FIELDS = (
    "success_rate",
    "merge_ready_rate",
    "hidden_test_pass_rate",
    "acceptance_met_rate",
    "ci_pass_rate",
    "cost_per_success",
    "cost_coverage",
    "mean_cost_usd",
    "mean_step_cost_usd",
    "decided",
    "pending",
    "small_sample",
)

#: What a superseded job's record keeps for the retry itself, not for the report.
PRIVATE_RETRY_FIELDS = ("idempotency_key",)

#: One trial of a task/arm: its result and the job behind it (``None`` pending).
Trial = tuple[dict[str, Any], Mapping[str, Any] | None]
#: A task/arm: its trials, in order.
Cell = list[Trial]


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


def _check_size(arm_names: list[str], task_ids: list[str], trials: int = 1) -> None:
    cells = len(arm_names) * len(task_ids) * trials
    if (
        len(arm_names) > MAX_ARMS
        or len(task_ids) > MAX_TASKS
        or trials > MAX_TRIALS
        or cells > MAX_CELLS
    ):
        raise BenchmarkTooLargeError(
            f"A report covers at most {MAX_ARMS} arms, {MAX_TASKS} tasks, {MAX_TRIALS} trials "
            f"and {MAX_CELLS} task x arm x trial cells; this one has {len(arm_names)}, "
            f"{len(task_ids)}, {trials} and {cells}",
            detail={
                "arms": len(arm_names),
                "tasks": len(task_ids),
                "trials": trials,
                "cells": cells,
                "max_arms": MAX_ARMS,
                "max_tasks": MAX_TASKS,
                "max_trials": MAX_TRIALS,
                "max_cells": MAX_CELLS,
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


def bootstrap_mean_interval(
    values: list[float], *, resamples: int = BOOTSTRAP_RESAMPLES, seed: int = BOOTSTRAP_SEED
) -> tuple[float, float] | None:
    """A percentile-bootstrap 95% interval for the mean of ``values``.

    Deterministic: the generator is seeded, so the same values give the same
    interval. ``None`` with fewer than two values -- one case resampled is
    always itself, which would read as certainty.
    """
    n = len(values)
    if n < 2:
        return None
    rng = random.Random(seed)
    means = sorted(statistics.fmean(rng.choices(values, k=n)) for _ in range(resamples))
    return means[math.floor(0.025 * resamples)], means[math.ceil(0.975 * resamples) - 1]


def _tags(job: Mapping[str, Any] | None) -> Mapping[str, Any]:
    return (job or {}).get("tags") or {}


def arm_of(job: Mapping[str, Any] | None) -> str | None:
    """A job's arm: its team, or the ``arm`` of Updraft's older per-agent dispatch."""
    tags = _tags(job)
    return tags.get("team") or tags.get("arm")


def _ran(job: Mapping[str, Any] | None) -> Mapping[str, Any]:
    return (job or {}).get("ran") or {}


def _in_scope(job: Mapping[str, Any], stack: str | None) -> bool:
    """A real (non-synthetic) benchmark job on the stack asked for."""
    if is_synthetic(job.get("stack")) or (stack and job.get("stack") != stack):
        return False
    return bool(_tags(job).get("benchmark_id"))


def reviewer_label(reviewer: Any) -> str | None:
    """A reviewer as one comparable string: its name, or ``agent (model)`` from a review
    step."""
    if isinstance(reviewer, str):
        return reviewer or None
    if isinstance(reviewer, Mapping):
        agent, model = reviewer.get("agent"), reviewer.get("model")
        effort = reviewer.get("effort")
        parts = [str(agent or model or "")]
        if agent and model:
            parts.append(f"({model}{' @ ' + str(effort) if effort else ''})")
        label = " ".join(p for p in parts if p)
        return label or None
    return None


def _review_steps(job: Mapping[str, Any] | None) -> list[Mapping[str, Any]]:
    return [
        s
        for s in (job or {}).get("steps") or []
        if isinstance(s, Mapping) and s.get("kind") == "review"
    ]


def job_reviewer(job: Mapping[str, Any] | None) -> str | None:
    """Who reviewed a job, from its review steps: one ``agent (model)``, or several joined
    by `` + `` when its rounds were reviewed by different ones; ``None`` with no review step
    that names one."""
    labels = sorted({label for s in _review_steps(job) if (label := reviewer_label(s))})
    return " + ".join(labels) or None


def _review_models(job: Mapping[str, Any] | None) -> list[str]:
    """The models that reviewed a job: its review steps'."""
    return [str(s["model"]) for s in _review_steps(job) if s.get("model")]


def _acceptance_met(job: Mapping[str, Any]) -> bool | None:
    acceptance = (job.get("quality") or {}).get("acceptance") or {}
    total, met = acceptance.get("total"), acceptance.get("met")
    if not total or met is None:
        return None
    return met == total


def ci_passed(job: Mapping[str, Any]) -> bool | None:
    """Whether the job's CI passed: its verification, tests and static checks, each where
    the event reports it. ``None`` when it reports none of them."""
    quality = job.get("quality") or {}
    signals: list[bool] = []
    if (verified := job.get("verification_passed")) is not None:
        signals.append(bool(verified))
    if (failed := (quality.get("tests") or {}).get("failed")) is not None:
        signals.append(failed == 0)
    if (errors := (quality.get("checks") or {}).get("errors")) is not None:
        signals.append(errors == 0)
    return all(signals) if signals else None


def _merge_ready(
    outcome: str, ci: bool | None, verdict: Any, blockers: Any, accepted: bool | None
) -> bool | None:
    """Whether a decided job left a change ready to merge (module docstring)."""
    if outcome == "failure" or ci is False or accepted is False:
        return False
    if verdict == "changes-requested" or (blockers or 0) > 0:
        return False
    if outcome == "success" and ci is True and verdict == "ready-to-merge":
        return True
    return None


def _duration_ms(job: Mapping[str, Any]) -> int | None:
    duration = (job.get("telemetry") or {}).get("duration_ms")
    if duration is not None:
        return int(duration)
    seconds = job.get("duration_seconds")
    return round(seconds * 1000) if seconds is not None else None


def _metrics(job: Mapping[str, Any]) -> dict[str, Any]:
    loop = job.get("loop") or {}
    pr = job.get("pr") or {}
    step = primary_step(job) or {}
    usage = step.get("usage") or {}
    # Updraft #270: legacy text adapters emitted placeholder zeros. Job telemetry
    # can include reviewer calls even when the writer was never measured.
    measured = step.get("measured_tools", step.get("adapter") in ("claude", "codex"))
    # Diffs are cumulative against the base. Never sum revisions or carry an
    # earlier diff forward when the last writer didn't report one.
    writer = next(
        (s for s in reversed(job.get("steps") or []) if s.get("kind") in AUTHOR_STEP_KINDS), {}
    )
    change = writer.get("change") or {}
    return {
        "tool_call_count": usage.get("tool_calls") if measured else None,
        "tool_error_count": usage.get("tool_errors") if measured else None,
        "review_cycles": loop.get("reviews"),
        "loop_rounds": loop.get("rounds"),
        "files_changed": pr.get("files_changed", change.get("files")),
        "additions": pr.get("additions", change.get("insertions")),
        "deletions": pr.get("deletions", change.get("deletions")),
        "queue_wait_seconds": job.get("queue_wait_seconds"),
        "run_seconds": job.get("run_seconds", job.get("duration_seconds")),
    }


def _pending() -> dict[str, Any]:
    return {
        **_metrics({}),
        "job_id": None,
        "id": None,
        "outcome": "pending",
        "excluded_reason": None,
        "acceptance": None,
        "acceptance_met": None,
        "requirements_coverage": None,
        "findings": None,
        "verdict": None,
        "ci_passed": None,
        "merge_ready": None,
        "head_sha": None,
        "hidden_tests": None,
        "hidden_tests_passed": None,
        "grade_passed": None,
        "pull_request": None,
        "reviewer": None,
        "base_sha": None,
        "issue_fingerprint": None,
        "merged": None,
        "rounds": None,
        "cost_usd": None,
        "duration_ms": None,
        "retries": 0,
        "superseded_jobs": [],
    }


#: A task whose jobs were graded under more than one grading definition, with none recorded
#: as the task's own: no grade of it is comparable with another.
MIXED_VALIDATION = "mixed"


def task_validation(
    expected: Mapping[str, Any] | None, jobs: Iterable[Mapping[str, Any] | None]
) -> str | None:
    """The grading definition a task's jobs are all held to: the one recorded for the task
    (``expected``), else the one its grades share, else :data:`MIXED_VALIDATION` when they
    do not share one. ``None`` when nothing says (no grade yet, or grades that name none)."""
    if expected and expected.get("validation"):
        return str(expected["validation"])
    seen = {
        grade.get("validation")
        for job in jobs
        if isinstance(grade := ((job or {}).get("grade") or {}).get("hidden_tests"), dict)
    }
    if len(seen) > 1:
        return MIXED_VALIDATION
    return next(iter(seen), None)


def task_result(
    job: Mapping[str, Any] | None,
    validation: str | None = None,
    *,
    definition: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """One task/arm trial's result from its job, or ``pending`` with none. Its hidden-test
    grade counts only if made under ``validation``, when the task has one."""
    if job is None:
        return _pending()
    verdict_class = outcome_class(job)
    decided = verdict_class in DECIDED
    outcome = verdict_class if decided else "excluded"
    quality = job.get("quality") or {}
    loop = job.get("loop") or {}
    acceptance = quality.get("acceptance") or {}
    total, met = acceptance.get("total"), acceptance.get("met")
    findings = quality.get("findings")
    ci = ci_passed(job)
    accepted = _acceptance_met(job)
    ran = _ran(job)
    head_sha = (job.get("pr") or {}).get("head_sha")
    pull_request = (job.get("pr") or {}).get("number")
    grade = (job.get("grade") or {}).get("hidden_tests")
    passed = hidden_tests.passed(
        grade, head_sha, pull_request=pull_request, validation=validation
    )
    definition = definition or {}
    stale = False
    if definition.get("validated") is False:
        passed = None
    elif (
        passed
        and definition.get("tests_digest")
        and grade.get("tests_digest") != definition["tests_digest"]
    ):
        stale = True
        passed = None
    # What the tests said of the head it left, whatever became of the job afterwards.
    grade_passed = passed if head_sha is not None else None
    if not decided:
        passed = None
    if passed is not None:
        outcome = "success" if passed else "failure"
    return {
        "job_id": job.get("job_id"),
        # The id ``GET /agent-jobs/{id}`` serves the whole job under.
        "id": job.get("id"),
        "outcome": outcome,
        "excluded_reason": None
        if decided
        else ("not_attributable" if verdict_class == "not_attributable" else "unresolved_outcome"),
        "acceptance": quality.get("acceptance"),
        "acceptance_met": accepted,
        "requirements_coverage": met / total
        if total and met is not None and 0 <= met <= total
        else None,
        "findings": findings,
        "verdict": loop.get("verdict"),
        "ci_passed": ci,
        "merge_ready": _merge_ready(
            verdict_class, ci, loop.get("verdict"), (findings or {}).get("blocker"), accepted
        )
        if decided
        else None,
        # The head the job left, and Nimbus's own grade of it (module docstring).
        "head_sha": head_sha,
        "pull_request": pull_request,
        "hidden_tests": grade,
        "hidden_tests_passed": passed,
        "grade_passed": grade_passed,
        **({"hidden_tests_stale": "tests_digest"} if stale and decided else {}),
        **_metrics(job),
        "reviewer": job_reviewer(job),
        "base_sha": ran.get("base_sha"),
        "issue_fingerprint": ran.get("issue_fingerprint"),
        "merged": loop.get("merged"),
        "rounds": loop.get("rounds"),
        "cost_usd": (job.get("telemetry") or {}).get("cost_usd"),
        "duration_ms": _duration_ms(job),
        # Set by the report for a trial that was retried.
        "retries": 0,
        "superseded_jobs": [],
    }


def cell_result(trials: Cell) -> dict[str, Any]:
    """One task/arm across its trials.

    With one trial the fields are that trial's. With several they describe the cell --
    ``pending`` until every trial has a result, then the majority outcome of the decided
    trials (``excluded`` when none was decided, or, as ``tied_trials``, when they split
    evenly) -- and the per-job fields are ``None``: each job is in ``trials``.
    """
    results = [{**result, "trial": number} for number, (result, _) in enumerate(trials, 1)]
    decided = [r for r in results if r["outcome"] in DECIDED]
    passes = sum(1 for r in decided if r["outcome"] == "success")
    if len(trials) == 1:
        head = dict(trials[0][0])
    else:
        head = _pending()
        if any(r["outcome"] == "pending" for r in results):
            pass
        elif not decided:
            reasons = {r["excluded_reason"] for r in results}
            head["outcome"] = "excluded"
            head["excluded_reason"] = reasons.pop() if len(reasons) == 1 else "unresolved_outcome"
        elif passes * 2 == len(decided):
            head["outcome"], head["excluded_reason"] = "excluded", "tied_trials"
        else:
            head["outcome"] = "success" if passes * 2 > len(decided) else "failure"
    return {
        **head,
        "trials": results,
        # Every trial's: the jobs retries superseded, which count in nothing above.
        "retries": sum(r["retries"] for r in results),
        "superseded_jobs": [
            {**entry, "trial": r["trial"]} for r in results for entry in r["superseded_jobs"]
        ],
        "passes": passes,
        "decided": len(decided),
        "pass_rate": passes / len(decided) if decided else None,
    }


def task_ran(row: Mapping[str, Cell], pinned: str | None = None) -> dict[str, Any]:
    """What a task's jobs ran with, and whether its arms are comparable.

    ``status``: ``comparable`` (every job reported one ``baseSha`` and ``issueFingerprint``),
    ``differs`` (they did not all run the same), ``unreported`` (some job reported neither or
    one of them), or ``pending`` (no job yet).

    A task that pins its base (``pinned``) is held to that commit: a job that reported
    another one is listed in ``off_base_jobs`` and the task ``differs``, even when every
    job ran the same other commit."""
    jobs = [job for cell in row.values() for _, job in cell if job is not None]
    seen = {(_ran(j).get("base_sha"), _ran(j).get("issue_fingerprint")) for j in jobs}
    bases = sorted({b for b, _ in seen if b})
    issues = sorted({i for _, i in seen if i})
    off_base = sorted(
        str(j.get("id") or j.get("job_id"))
        for j in jobs
        if pinned and _ran(j).get("base_sha") and _ran(j).get("base_sha") != pinned
    )
    if not jobs:
        status = "pending"
    elif off_base:
        status = "differs"
    elif any(b is None or i is None for b, i in seen):
        status = "unreported"
    elif len(seen) > 1:
        status = "differs"
    else:
        status = "comparable"
    single = status == "comparable"
    found = {
        "status": status,
        "base_sha": bases[0] if single else None,
        "issue_fingerprint": issues[0] if single else None,
        "base_shas": bases,
        "issue_fingerprints": issues,
    }
    if pinned:
        found["pinned_base"] = pinned
        found["off_base_jobs"] = off_base
    return found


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


def _percentile(values: list[float], fraction: float) -> float | None:
    """The ``fraction`` quantile, interpolated between the two nearest values."""
    if not values:
        return None
    ordered = sorted(values)
    position = fraction * (len(ordered) - 1)
    low = math.floor(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def _family(jobs: list[Mapping[str, Any]]) -> str | None:
    """The one model family every job's credited step ran as, else ``None``."""
    models = [(primary_step(job) or {}).get("model") for job in jobs]
    families = {model_family(str(model)) for model in models if model}
    return families.pop() if len(families) == 1 and all(models) else None


def _input_size(decided: list[Trial]) -> dict[str, Any]:
    """Success, merge-ready and hidden-test pass rates by how much input the credited
    step read."""
    buckets: dict[str, list[Trial]] = {label: [] for label, _ in INPUT_BUCKETS}
    unreported = 0
    for result, job in decided:
        tokens = ((primary_step(job or {}) or {}).get("usage") or {}).get("input_tokens")
        if tokens is None:
            unreported += 1
            continue
        label = next(label for label, top in INPUT_BUCKETS if top is None or tokens <= top)
        buckets[label].append((result, job))
    return {
        "buckets": [
            {
                "bucket": label,
                "jobs": len(members),
                "success_rate": _rate(
                    sum(1 for r, _ in members if r["outcome"] == "success"),
                    sum(1 for r, _ in members if r["outcome"] in DECIDED),
                ),
                "merge_ready_rate": _rate(
                    sum(
                        ready := [
                            r["merge_ready"] for r, _ in members if r["merge_ready"] is not None
                        ]
                    ),
                    len(ready),
                ),
                "hidden_test_pass_rate": _rate(
                    sum(
                        graded := [
                            r["hidden_tests_passed"]
                            for r, _ in members
                            if r["hidden_tests_passed"] is not None
                        ]
                    ),
                    len(graded),
                ),
            }
            for label, members in buckets.items()
        ],
        "unreported": unreported,
    }


def _reviewers(decided: list[Trial]) -> dict[str, Any]:
    """Who reviewed an arm's decided jobs, as their review steps name them."""
    labels = [r["reviewer"] for r, _ in decided]
    named = sorted({label for label in labels if label})
    models = sorted({m for _, job in decided for m in _review_models(job)})
    families = _families_of(models)
    return {
        "reviewer": named[0] if len(named) == 1 and all(labels) else None,
        "reviewers": named,
        "models": models,
        "model_family": families.pop() if len(families) == 1 else None,
        "reviewed": sum(1 for label in labels if label),
        "decided": len(decided),
    }


def _families_of(models: Iterable[Any]) -> set[str]:
    return {model_family(str(model)) for model in models if model}


def _profile(decided: list[Trial]) -> dict[str, Any]:
    """What ran an arm's decided jobs, and what it used doing so.

    Identity and usage come from the step each job is credited to
    (:func:`nimbus.agentjobs.store.primary_step`): the arm's own model, not a
    reviewer's. An identity attribute is ``None`` unless every job agrees on it
    (``mixed`` and ``unreported`` say why, as in ``compare``).
    """
    jobs = [job for _, job in decided if job is not None]
    identity = _describe("", jobs)
    del identity["arm"]
    usage = [(job, (primary_step(job) or {}).get("usage") or {}) for job in jobs]

    # Independent counts preserve partial telemetry. Keep the older paired-rate
    # denominator separate so existing consumers get the same population.
    def reported_total(field: str) -> int | None:
        values = [result[field] for result, _ in decided if result[field] is not None]
        return sum(values) if values else None

    # Only jobs that reported both: errors over calls from different jobs is no rate.
    tools = [
        (result["tool_error_count"], result["tool_call_count"])
        for result, _ in decided
        if result["tool_error_count"] is not None and result["tool_call_count"] is not None
    ]
    errors, calls = sum(e for e, _ in tools), sum(c for _, c in tools)
    durations = [float(r["duration_ms"]) for r, _ in decided if r["duration_ms"] is not None]
    return {
        **identity,
        "model_family": _family(jobs),
        "tool_call_count": reported_total("tool_call_count"),
        "tool_error_count": reported_total("tool_error_count"),
        "tool_error_rate": {
            "rate": errors / calls if calls else None,
            "tool_errors": errors,
            "tool_calls": calls,
            "jobs": len(tools),
        },
        "mean_input_tokens": _mean(_reported(usage, "input_tokens")),
        "mean_output_tokens": _mean(_reported(usage, "output_tokens")),
        "mean_cached_input_tokens": _mean(_reported(usage, "cached_input_tokens")),
        # The whole job, every step summed; then the credited step alone.
        "mean_cost_usd": _mean(
            [float(r["cost_usd"]) for r, _ in decided if r["cost_usd"] is not None]
        ),
        "mean_step_cost_usd": _mean(_reported(usage, "cost_usd")),
        # How many of those jobs reported their own step's cost: the mean above is
        # over the ``costed`` alone.
        "step_cost_coverage": {
            "costed": len(_reported(usage, "cost_usd")),
            "jobs": len(jobs),
        },
        "duration_ms_p50": _percentile(durations, 0.5),
        "duration_ms_p90": _percentile(durations, 0.9),
        "input_size": _input_size(decided),
    }


def _families(
    arm_names: list[str], summary: Mapping[str, Mapping[str, Any]], table: list[dict[str, Cell]]
) -> dict[str, Any]:
    """The arm summary again, over every arm of one model family.

    An arm whose jobs did not all report one family (or that has none decided
    yet) is grouped as ``unknown``. A case counts once per family however many
    of its arms ran it.
    """
    members: dict[str, list[str]] = {}
    for arm in arm_names:
        members.setdefault(summary[arm]["model_family"] or UNKNOWN, []).append(arm)
    return {
        family: {
            "arms": arms,
            **_summarize([[trial for arm in arms for trial in row[arm]] for row in table]),
            "headline": summary[arms[0]]["headline"],
        }
        for family, arms in members.items()
    }


def _summarize(cells: list[Cell]) -> dict[str, Any]:
    """One arm across its tasks: every trial of every task counts once."""
    results = [trial for cell in cells for trial in cell]
    decided = [(r, job) for r, job in results if job is not None and r["outcome"] in DECIDED]
    tasks_decided = sum(1 for cell in cells if any(r["outcome"] in DECIDED for r, _ in cell))
    succeeded = sum(1 for r, _ in decided if r["outcome"] == "success")
    accepted = [r["acceptance_met"] for r, _ in decided if r["acceptance_met"] is not None]
    ci = [r["ci_passed"] for r, _ in decided if r["ci_passed"] is not None]
    ready = [r["merge_ready"] for r, _ in decided if r["merge_ready"] is not None]
    hidden = [r["hidden_tests_passed"] for r, _ in decided if r["hidden_tests_passed"] is not None]
    coverage = [
        r["requirements_coverage"] for r, _ in decided if r["requirements_coverage"] is not None
    ]
    rounds = [float(r["rounds"]) for r, _ in decided if r["rounds"] is not None]
    durations = [r["duration_ms"] for r, _ in decided if r["duration_ms"] is not None]
    # Cost per success only when every decided job reported its cost: an arm whose
    # unpriced jobs are its failures would otherwise look cheap.
    costed = [r for r, _ in decided if r["cost_usd"] is not None]
    costed_successes = sum(1 for r in costed if r["outcome"] == "success")
    fully_costed = len(costed) == len(decided)
    pending = sum(1 for r, _ in results if r["outcome"] == "pending")
    return {
        "success_rate": _rate(succeeded, len(decided)),
        "merge_ready_rate": _rate(sum(ready), len(ready)),
        "hidden_test_pass_rate": _rate(sum(hidden), len(hidden)),
        "acceptance_met_rate": _rate(sum(accepted), len(accepted)),
        "ci_pass_rate": _rate(sum(ci), len(ci)),
        "requirements_coverage": statistics.fmean(coverage) if coverage else None,
        "coverage_trials": len(coverage),
        "mean_rounds": statistics.fmean(rounds) if rounds else None,
        "cost_per_success": _cost_per_success(costed)
        if fully_costed and costed_successes
        else None,
        "cost_per_merge_ready": sum(r["cost_usd"] for r in costed) / sum(ready)
        if fully_costed and len(ready) == len(decided) and sum(ready)
        else None,
        "cost_coverage": {"costed": len(costed), "decided": len(decided)},
        "median_duration_ms": statistics.median(durations) if durations else None,
        "decided": len(decided),
        "excluded": sum(1 for r, _ in results if r["outcome"] == "excluded"),
        "completed": len(results) - pending,
        "pending": pending,
        # Tasks, not trials: repeating three tasks ten times is still three tasks.
        "small_sample": tasks_decided < MIN_SAMPLE,
        **_profile(decided),
        "review": _reviewers(decided),
    }


def _assessed_tier(job: Mapping[str, Any] | None) -> str | None:
    tier = ((job or {}).get("routing") or {}).get("assessed_tier")
    return tier if tier in TIERS else None


def task_tier(row: Mapping[str, Cell]) -> tuple[str | None, bool]:
    """The tier a task's jobs report, and whether they disagree.

    Updraft assesses the issue the same way for every arm, so its jobs agree
    unless the issue (its labels, say) changed between dispatches. Then the most
    common tier wins, and of two as common, the harder one.
    """
    seen = Counter(
        tier for cell in row.values() for _, job in cell if (tier := _assessed_tier(job))
    )
    if not seen:
        return None, False
    return max(seen, key=lambda tier: (seen[tier], TIERS.index(tier))), len(seen) > 1


def binomial_upper_bound(successes: int, n: int, alpha: float) -> float:
    """The exact (Clopper-Pearson) one-sided upper confidence bound, at ``1 - alpha``,
    on a binomial rate seen ``successes`` times in ``n``: the ``p`` at which seeing so
    few has probability ``alpha``. Zero of twenty at ``alpha = .05`` is about .139."""
    if successes >= n:
        return 1.0

    def at_most(p: float) -> float:
        return sum(math.comb(n, i) * p**i * (1 - p) ** (n - i) for i in range(successes + 1))

    low, high = successes / n, 1.0
    for _ in range(60):
        middle = (low + high) / 2
        if at_most(middle) > alpha:
            low = middle
        else:
            high = middle
    return high


def shortfall_bound(
    best: str, arm: str, metric: str, rows: list[dict[str, Cell]], alpha: float
) -> tuple[float, int] | None:
    """A conservative one-sided upper bound, at ``1 - alpha``, on how far ``arm``'s
    per-case pass rate falls below ``best``'s, and the cases it rests on.

    Only the cases ``best`` did better on count against ``arm`` (its own better
    cases are not netted off), so the bound is on the mean of values in [0, 1].
    The design picks the bound, not the values seen: when every case ran one
    trial of each arm the values can only be 0 or 1 and the bound is the exact
    binomial one; when any ran more, they can be fractional even if none here
    is, and the bound is Hoeffding's. Both hold for any sample size -- no
    resampling, which reads twenty identical cases as certainty.
    """
    single = all(len(case[best]) == 1 and len(case[arm]) == 1 for case in rows)
    shortfalls = []
    for case in rows:
        if _waiting(case[best]) or _waiting(case[arm]):
            return None
        vb, va = _votes(case[best], metric), _votes(case[arm], metric)
        if vb and va:
            shortfalls.append(max(0.0, sum(vb) / len(vb) - sum(va) / len(va)))
    n = len(shortfalls)
    if not n:
        return None
    if single:
        return binomial_upper_bound(int(sum(shortfalls)), n, alpha), n
    return min(1.0, statistics.fmean(shortfalls) + math.sqrt(math.log(1 / alpha) / (2 * n))), n


def _step_cost(cells: list[Cell]) -> float | None:
    """An arm's mean own-step cost over its decided jobs, or ``None`` unless every one
    of them reported it: a mean over the few that did would price the arm on them."""
    costs = []
    for cell in cells:
        for result, job in cell:
            if result["outcome"] not in DECIDED:
                continue
            cost = ((primary_step(job or {}) or {}).get("usage") or {}).get("cost_usd")
            if cost is None:
                return None
            costs.append(float(cost))
    return statistics.fmean(costs) if costs else None


def _recommend(
    arm_names: list[str],
    rows: list[dict[str, Cell]],
    arms: Mapping[str, Mapping[str, Any]],
    primary: str,
    issues: list[str],
) -> dict[str, Any] | None:
    """The arm to route a tier to (module docstring), or ``None`` with under two arms."""
    if len(arm_names) < 2:
        return None
    metric = next(m for m, field in HEADLINES.items() if field == primary)
    rates = {arm: (arms[arm].get(primary) or {}).get("rate") for arm in arm_names}
    rated = [arm for arm in arm_names if rates[arm] is not None]
    # The highest rate; of equal rates, the arm listed first.
    best = max(rated, key=lambda arm: (rates[arm], -arm_names.index(arm))) if rated else None
    out: dict[str, Any] = {
        "metric": metric,
        "margin": NONINFERIORITY_MARGIN,
        "best": best,
        "arm": None,
        "candidates": [],
        "basis": "no_results",
        "issues": issues,
        # Never applied automatically: a route to suggest, until the reviewer behind the
        # quality calls is calibrated against people (#95, nimbus bench calibrate).
        "advisory": True,
    }
    if issues:
        return out | {"basis": "descriptive_only"}
    if best is None:
        return out
    # The best arm is picked from these same data, so the bound must hold for
    # whichever arm turns out best: adjust over every ordered pair of rated arms.
    comparisons = len(rated) * (len(rated) - 1)
    candidates = [best]
    short = False
    bounds: dict[str, float] = {}
    for arm in rated:
        if arm == best:
            continue
        found = shortfall_bound(best, arm, metric, rows, ALPHA / comparisons)
        if found is None or found[1] < MIN_SAMPLE:
            short = True
            continue
        bounds[arm] = found[0]
        if bounds[arm] <= NONINFERIORITY_MARGIN:
            candidates.append(arm)
    costs = {arm: _step_cost([row[arm] for row in rows]) for arm in candidates}
    if len(candidates) > 1 and all(costs[arm] is not None for arm in candidates):
        chosen = min(candidates, key=lambda arm: (costs[arm], candidates.index(arm)))
        basis = "cheapest_noninferior"
    else:
        chosen = best
        basis = (
            "best_unpriced"
            if len(candidates) > 1
            else "best_too_few_cases"
            if short
            else "best_none_noninferior"
        )
    return out | {
        "arm": chosen,
        "candidates": candidates,
        "basis": basis,
        # Per arm compared: the upper bound on how far below the best it is.
        "shortfall_bounds": bounds,
        "cost_usd": costs.get(chosen),
        # What the tier's pool would be: the chosen arm's agent and model.
        "agent": arms[chosen].get("agent"),
        "model": arms[chosen].get("model"),
    }


def _tiers(
    arm_names: list[str],
    table: list[dict[str, Cell]],
    tiers: list[str | None],
    comparable: list[bool],
    primary: str,
    run_issues: list[str],
    validations: list[str | None],
    required: list[bool],
) -> dict[str, Any]:
    """Each difficulty tier's arm rates over its tasks, and the arm to route it to."""
    out: dict[str, Any] = {}
    for tier in TIERS:
        rows = [row for row, assessed in zip(table, tiers, strict=True) if assessed == tier]
        if not rows:
            continue
        full = {arm: _summarize([row[arm] for row in rows]) for arm in arm_names}
        arms = {arm: {key: full[arm].get(key) for key in TIER_FIELDS} for arm in arm_names}
        paired = [
            row
            for row, assessed, ok in zip(table, tiers, comparable, strict=True)
            if assessed == tier and ok
        ]
        jobs = [job for row in rows for cell in row.values() for _, job in cell if job]
        in_tier = [assessed == tier for assessed in tiers]
        issues = list(run_issues) + _grading_issues(
            rows,
            jobs,
            primary,
            [v for v, here in zip(validations, in_tier, strict=True) if here],
            [needs for needs, here in zip(required, in_tier, strict=True) if here],
            recorded=any(required),
        )
        if len(paired) < len(rows):
            issues.append("Some tasks in this tier are not comparable across arms.")
        if any(arms[arm]["pending"] for arm in arm_names):
            issues.append("Trials are still pending in this tier.")
        recommendation = _recommend(arm_names, paired, full, primary, issues)
        out[tier] = {"tasks": len(rows), "arms": arms, "recommendation": recommendation}
    return out


def _cost_per_success(results: Iterable[Mapping[str, Any]]) -> float | None:
    results = list(results)
    successes = sum(1 for r in results if r["outcome"] == "success")
    return sum(r["cost_usd"] for r in results) / successes if successes else None


def _decided_trials(cell: Cell) -> list[dict[str, Any]]:
    return [r for r, _ in cell if r["outcome"] in DECIDED]


def _waiting(cell: Cell) -> bool:
    """Whether a case/arm still has a trial with no result."""
    return any(result["outcome"] == "pending" for result, _ in cell)


def _paired_cost(a: str, b: str, cases: list[dict[str, Cell]]) -> dict[str, Any] | None:
    """Each arm's cost per success over the cases both finished, decided and costed
    (every decided trial of the case, on both arms)."""
    common = [
        (_decided_trials(case[a]), _decided_trials(case[b]))
        for case in cases
        if not _waiting(case[a])
        and not _waiting(case[b])
        and all(
            (decided := _decided_trials(case[arm]))
            and all(r["cost_usd"] is not None for r in decided)
            for arm in (a, b)
        )
    ]
    if not common:
        return None
    return {
        "a": _cost_per_success(r for ra, _ in common for r in ra),
        "b": _cost_per_success(r for _, rb in common for r in rb),
        "tasks": len(common),
    }


def _passed(result: Mapping[str, Any], job: Mapping[str, Any] | None, metric: str) -> bool | None:
    """Whether a task/arm trial passed on ``metric``; ``None`` when it was not decided."""
    if job is None or result["outcome"] not in DECIDED:
        return None
    if metric == "merge_ready":
        return result["merge_ready"]
    if metric == "hidden_tests":
        return result["hidden_tests_passed"]
    return result["outcome"] == "success"


def _votes(cell: Cell, metric: str) -> list[bool]:
    """How each decided trial of a case/arm went on ``metric``."""
    return [p for result, job in cell if (p := _passed(result, job, metric)) is not None]


def _majority(votes: list[bool]) -> bool | None:
    """Whether most trials passed; ``None`` when they split evenly."""
    passes = sum(votes)
    return None if passes * 2 == len(votes) else passes * 2 > len(votes)


def _pair(
    a: str,
    b: str,
    metric: str,
    cases: list[dict[str, Cell]],
) -> dict[str, Any] | None:
    counts = {"a_only": 0, "b_only": 0, "both": 0, "neither": 0}
    ties = 0
    pending_cases = 0
    differences: list[float] = []
    for case in cases:
        # Trials in so far are not the case's result: its majority and its pass
        # rate can both still move, so it is paired only when both arms are done.
        if _waiting(case[a]) or _waiting(case[b]):
            pending_cases += 1
            continue
        va, vb = _votes(case[a], metric), _votes(case[b], metric)
        if not va or not vb:
            continue
        differences.append(sum(va) / len(va) - sum(vb) / len(vb))
        pa, pb = _majority(va), _majority(vb)
        if pa is None or pb is None:
            ties += 1
            continue
        key = "both" if pa and pb else "a_only" if pa else "b_only" if pb else "neither"
        counts[key] += 1
    paired = sum(counts.values())
    if metric != "success" and not differences:
        return None
    p = mcnemar_exact(counts["a_only"], counts["b_only"]) if paired else None
    interval = bootstrap_mean_interval(differences)
    return {
        "a": a,
        "b": b,
        "metric": metric,
        **counts,
        "tasks": paired,
        # Cases both arms decided where either's trials split evenly: no majority
        # to pair, so McNemar leaves them out. The difference below keeps them.
        "ties": ties,
        # Cases with a trial still pending on either arm: in no count, test,
        # difference or cost here until every trial of both has finished.
        "pending_tasks": pending_cases,
        "mcnemar_p": p,
        "small_sample": paired < MIN_SAMPLE,
        # rate(a) - rate(b) per case, averaged over the cases both decided.
        "pass_rate_difference": {
            "mean": statistics.fmean(differences),
            "interval": list(interval) if interval else None,
            "tasks": len(differences),
        }
        if differences
        else None,
        **({"cost_per_success": _paired_cost(a, b, cases)} if metric == "success" else {}),
    }


def _tier_warnings(
    task_ids: list[str],
    assessed: list[tuple[str | None, bool]],
    jobs: list[Mapping[str, Any]],
) -> list[str]:
    warnings = []
    if jobs and not any(tier for tier, _ in assessed):
        warnings.append(
            "No job reports a difficulty tier (routing.assessedTier), so there is no "
            "breakdown by tier: run the benchmark on an Updraft that records it."
        )
        return warnings
    unassessed = [task for task, (tier, _) in zip(task_ids, assessed, strict=True) if not tier]
    if jobs and unassessed:
        warnings.append(
            f"{len(unassessed)} task(s) have no difficulty tier and are in no tier: "
            + ", ".join(unassessed[:5])
            + ("..." if len(unassessed) > 5 else "")
        )
    split = [task for task, (_, disagree) in zip(task_ids, assessed, strict=True) if disagree]
    if split:
        warnings.append(
            f"{len(split)} task(s) were assessed at different tiers by different jobs (did the "
            "issue change between dispatches?); each counts at its most common tier: "
            + ", ".join(split[:5])
            + ("..." if len(split) > 5 else "")
        )
    return warnings


def _stale(result: Mapping[str, Any], validation: str | None) -> bool:
    """A grade made under another grading definition than its task's: another
    validation, or (``hidden_tests_stale``) other test cases than the current validation
    saw pass."""
    grade = result["hidden_tests"]
    if not isinstance(grade, dict):
        return False
    if result.get("hidden_tests_stale"):
        return True
    return validation is not None and grade.get("validation") != validation


def _grading_issues(
    table: list[dict[str, Cell]],
    jobs: list[Mapping[str, Any]],
    primary: str,
    validations: list[str | None],
    required: list[bool],
    *,
    recorded: bool,
) -> list[str]:
    """What keeps a quality ranking from resting on one consistent grading. ``recorded``:
    the benchmark recorded which of its tasks hidden tests grade (``required``)."""
    issues = []
    if primary == "hidden_test_pass_rate":
        # With a record of which tasks are graded, only those need a grade; without one,
        # every decided job does.
        needed = [
            (r, validation)
            for row, validation, needs in zip(table, validations, required, strict=True)
            if needs or not recorded
            for cell in row.values()
            for r, _ in cell
            if r["outcome"] in DECIDED and r["hidden_tests_passed"] is None
        ]
        stale = [r for r, validation in needed if _stale(r, validation)]
        if stale:
            issues.append(
                f"{len(stale)} decided job(s) were graded under another grading definition "
                "than their task's (the hidden tests, their command or their image changed, "
                "or only some were graded again): grade them again with grade_bench or "
                "`nimbus bench grade`. "
                "No quality ranking."
            )
        if len(needed) > len(stale):
            issues.append(
                "Some decided jobs have no hidden-test grade for their head. No quality ranking."
            )
    elif primary != "merge_ready_rate":
        issues.append(
            "No job has a hidden-test grade or a review verdict and CI result. No quality ranking."
        )
    elif any(
        r["merge_ready"] is None
        for row in table
        for cell in row.values()
        for r, _ in cell
        if r["outcome"] in DECIDED
    ):
        issues.append("Merge readiness is unknown for some decided jobs. No quality ranking.")
    builders: dict[str, set[tuple]] = {}
    for job in jobs:
        builder = primary_step(job) or {}
        identity = tuple(builder.get(key) for key in ("agent", "model", "adapter", "effort"))
        builders.setdefault(arm_of(job), set()).add(identity)
    if any(len(ids) != 1 or not all(identity[1] for identity in ids) for ids in builders.values()):
        issues.append("Builder configuration varies or its model is unknown within an arm.")
    reviewers = {job_reviewer(job) for job in jobs}
    if None in reviewers:
        issues.append("Some jobs report no review step naming its reviewer.")
    if len(reviewers - {None}) > 1:
        issues.append("Reviewer varies within the benchmark.")
    if any(r["outcome"] == "excluded" for row in table for cell in row.values() for r, _ in cell):
        issues.append("Excluded trials prevent a complete comparison.")
    return issues


def _ungraded(
    table: list[dict[str, Cell]],
    task_ids: list[str],
    validations: list[str | None],
    required: list[bool],
    primary: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The decided jobs with no hidden-test result (as :func:`_grading_issues` counts
    them), each ``{task_id, arm, trial, job, head_sha}``: those with no usable grade, and
    those graded under another validation than their task's."""
    if primary != "hidden_test_pass_rate":
        return [], []
    recorded = any(required)
    ungraded: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []
    for task_id, row, validation, needs in zip(task_ids, table, validations, required, strict=True):
        if recorded and not needs:
            continue
        for arm, cell in row.items():
            for trial, (r, _) in enumerate(cell, 1):
                if r["outcome"] not in DECIDED or r["hidden_tests_passed"] is not None:
                    continue
                entry = {
                    "task_id": task_id,
                    "arm": arm,
                    "trial": trial,
                    "job": r["id"],
                    "head_sha": r["head_sha"],
                }
                grade = r["hidden_tests"]
                if _stale(r, validation):
                    stale.append(
                        {
                            **entry,
                            "graded_under": grade.get("validation"),
                            **(
                                {"stale_because": r["hidden_tests_stale"]}
                                if r.get("hidden_tests_stale")
                                else {}
                            ),
                        }
                    )
                else:
                    ungraded.append(entry)
    return ungraded, stale


def benchmark_report(
    jobs: Iterable[Mapping[str, Any]],
    benchmark_id: str,
    *,
    stack: str | None = None,
    arms: Iterable[str] | None = None,
    tasks: Iterable[str] | None = None,
    trials: int | None = None,
    grading: Mapping[str, Mapping[str, Any]] | None = None,
    pinned_bases: Mapping[str, str] | None = None,
    superseded: Mapping[tuple[str, str, int], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Group a benchmark's jobs by their tags and compare its arms task by task.

    Args:
        jobs: Stored jobs (:func:`nimbus.agentjobs.store.record_of` shape), oldest first.
        benchmark_id: The benchmark (``tags.benchmarkId``).
        stack: Keep only jobs from this Updraft stack.
        arms, tasks: What was dispatched, when the caller knows. Each with no job yet is
            ``pending``; without them, only what some job reported is known.
        trials: How many times each task/arm was dispatched (default 1), or as many as some
            job reported, if more.
        grading: The tasks graded by hidden tests, each with the ``validation`` its jobs
            are held to (:meth:`nimbus.agentjobs.grades.GradeStore.expected`). With any,
            the hidden tests are the metric before a job is graded, and a grade made under
            another validation is unknown, not a result.
        pinned_bases: The base commit each task pins, by task id: every job of the task
            must have run it (:func:`task_ran`).
        superseded: The jobs retries superseded, none of them in ``jobs``, by
            ``(task id, arm, trial)``: listed with their trial, and counted in nothing.

    Raises:
        InvalidBenchmarkIdError: An ``arms``/``tasks`` entry is not a benchmark id.
        BenchmarkTooLargeError: More than :data:`MAX_ARMS` arms, :data:`MAX_TASKS` tasks,
            :data:`MAX_TRIALS` trials or :data:`MAX_CELLS` cells, asked for and seen.
    """
    _check_ids("arm", arms)
    _check_ids("task", tasks)
    grouped: dict[tuple[str, str, int], list[Mapping[str, Any]]] = {}
    unlabelled = 0
    for job in jobs:
        tags = _tags(job)
        if not _in_scope(job, stack) or tags.get("benchmark_id") != benchmark_id:
            continue
        task_id, arm = tags.get("task_id"), arm_of(job)
        if not task_id or not arm:
            unlabelled += 1
            continue
        grouped.setdefault((task_id, arm, tags.get("trial") or 1), []).append(job)

    arm_names = _ordered(arms, (arm for _, arm, _ in grouped))
    task_ids = _ordered(tasks, (task_id for task_id, _, _ in grouped))
    trial_count = max([trials or 1, *(trial for _, _, trial in grouped)])
    _check_size(arm_names, task_ids, trial_count)
    duplicates = 0
    table: list[dict[str, Cell]] = []
    expected = grading or {}
    validations: list[str | None] = []
    invalidated: list[str] = []
    for task_id in task_ids:
        chosen: dict[str, list[Mapping[str, Any] | None]] = {}
        for arm in arm_names:
            chosen[arm] = []
            for trial in range(1, trial_count + 1):
                # A retried job is superseded by its retry; until the retry finishes, the
                # trial is pending. Of several current jobs, the latest finished counts.
                current = [
                    j for j in grouped.get((task_id, arm, trial), []) if not j.get("retried_as")
                ]
                duplicates += max(0, len(current) - 1)
                chosen[arm].append(current[-1] if current else None)
        # Every arm and trial of a task is held to one grading definition.
        validation = task_validation(
            expected.get(task_id), (job for found in chosen.values() for job in found)
        )
        validations.append(validation)
        row = {
            arm: [
                (task_result(job, validation, definition=expected.get(task_id)), job)
                for job in chosen[arm]
            ]
            for arm in arm_names
        }
        if (expected.get(task_id) or {}).get("validated") is False:
            # The task's fixture has no current ok validation (a later one went flaky, or
            # none was recorded): no grade under it counts until it is validated again.
            invalidated.append(task_id)
        for arm, cell in row.items():
            for trial, (result, _) in enumerate(cell, 1):
                replaced = (superseded or {}).get((task_id, arm, trial)) or []
                result["retries"] = len(replaced)
                result["superseded_jobs"] = [
                    {k: v for k, v in entry.items() if k not in PRIVATE_RETRY_FIELDS}
                    for entry in replaced
                ]
        table.append(row)
    replaced_jobs = [
        entry
        for row in table
        for cell in row.values()
        for result, _ in cell
        for entry in result["superseded_jobs"]
    ]
    required = [task_id in expected for task_id in task_ids]

    pins = pinned_bases or {}
    ran = [task_ran(row, pins.get(task_id)) for task_id, row in zip(task_ids, table, strict=True)]
    comparable = [r["status"] == "comparable" for r in ran]
    paired_rows = [row for row, ok in zip(table, comparable, strict=True) if ok]
    summary = {arm: _summarize([row[arm] for row in table]) for arm in arm_names}
    pairs = [
        pair
        for metric in PAIR_METRICS
        for a, b in itertools.combinations(arm_names, 2)
        if (pair := _pair(a, b, metric, paired_rows)) is not None
    ]
    pending = sum(s["pending"] for s in summary.values())
    current_jobs = [job for row in table for cell in row.values() for _, job in cell if job]
    readiness_known = any(
        r["merge_ready"] is not None for row in table for cell in row.values() for r, _ in cell
    )
    # A benchmark with hidden tests is measured by them from the start: its ranking never
    # falls back on the reviewer's verdict while its jobs wait to be graded.
    graded = any(required) or any(
        r["hidden_tests"] is not None for row in table for cell in row.values() for r, _ in cell
    )
    primary = (
        "hidden_test_pass_rate"
        if graded
        else "merge_ready_rate"
        if readiness_known
        else "success_rate"
    )
    for arm_summary in summary.values():
        arm_summary["headline"] = primary
    assessed = [task_tier(row) for row in table]
    task_tiers = [tier for tier, _ in assessed]
    issues = _grading_issues(
        table, current_jobs, primary, validations, required, recorded=any(required)
    )
    if invalidated:
        issues.insert(
            0,
            "These tasks have no current ok validation of their grading fixture (a later "
            "validation was not ok, or none is on record), so no grade of theirs counts: "
            + ", ".join(invalidated)
            + ". Validate them again. No quality ranking.",
        )
    ungraded, stale = _ungraded(table, task_ids, validations, required, primary)
    eligible = (
        bool(table)
        and len(arm_names) > 1
        and not pending
        and not issues
        and not duplicates
        and not unlabelled
    )
    comparisons = math.comb(len(arm_names), 2)
    headline_metric = next(m for m, field in HEADLINES.items() if field == primary)
    for pair in pairs:
        p = pair["mcnemar_p"]
        pair["adjusted_p"] = min(1.0, p * comparisons) if p is not None else None
        pair["distinguishable"] = p is not None and p * comparisons < ALPHA
        pair["ranking_eligible"] = (
            eligible
            and primary in QUALITY_HEADLINES
            and not pair["small_sample"]
            and pair["metric"] == headline_metric
        )
    return {
        "benchmark_id": benchmark_id,
        "basis": "paired",
        "primary_metric": primary,
        "grading_issues": issues,
        "grading": {
            "required_tasks": [t for t, needs in zip(task_ids, required, strict=True) if needs],
            "mixed_tasks": [
                t
                for t, validation in zip(task_ids, validations, strict=True)
                if validation == MIXED_VALIDATION
            ],
            # The decided jobs the ranking waits on (a benchmark graded by hidden tests):
            # no grade of their head under their task's validation, or one made under
            # another validation.
            **({"invalidated_tasks": invalidated} if invalidated else {}),
            **(
                {"ungraded_jobs": ungraded, "stale_jobs": stale}
                if primary == "hidden_test_pass_rate"
                else {}
            ),
        },
        "ranking_eligible": any(pair["ranking_eligible"] for pair in pairs),
        "arms": arm_names,
        "trials": trial_count,
        "tasks": [
            {
                "task_id": task_id,
                "tier": tier,
                "ran": task_ran_entry,
                "results": {arm: cell_result(row[arm]) for arm in arm_names},
            }
            for task_id, row, tier, task_ran_entry in zip(
                task_ids, table, task_tiers, ran, strict=True
            )
        ],
        "comparable_tasks": sum(comparable),
        "summary": summary,
        "families": _families(arm_names, summary, table),
        "tiers": _tiers(
            arm_names,
            table,
            task_tiers,
            comparable,
            primary,
            (["Duplicate jobs in the benchmark."] if duplicates else [])
            + (["Jobs without a task or arm tag in the benchmark."] if unlabelled else []),
            validations,
            required,
        ),
        "pairs": pairs,
        "pending": pending,
        "superseded_jobs": len(replaced_jobs),
        "complete": bool(table) and pending == 0,
        "warnings": issues
        + _ran_warnings(task_ids, ran)
        + _warnings(summary, pairs, pending, duplicates, unlabelled, bool(table), trial_count)
        + _tier_warnings(task_ids, assessed, current_jobs)
        + _retry_warnings(replaced_jobs),
    }


def _retry_warnings(replaced: list[dict[str, Any]]) -> list[str]:
    if not replaced:
        return []
    forced = sum(1 for entry in replaced if entry.get("forced"))
    return [
        f"{len(replaced)} job(s) were superseded by a retry and count in no rate, pair or "
        "ranking: see each result's superseded_jobs for which, and why."
        + (
            f" {forced} of them had succeeded or been graded and were replaced by force: a "
            "result chosen again after it was seen is not an independent trial."
            if forced
            else ""
        )
    ]


def _ran_warnings(task_ids: list[str], ran: list[Mapping[str, Any]]) -> list[str]:
    warnings = []
    for status, why in (
        ("differs", "their arms did not all run the same base commit and issue text"),
        ("unreported", "some job did not report its base commit or issue text (ran)"),
    ):
        found = [t for t, r in zip(task_ids, ran, strict=True) if r["status"] == status]
        if found:
            warnings.append(
                f"{len(found)} task(s) are left out of the pairs and tier routes because {why}: "
                + ", ".join(found[:5])
                + ("..." if len(found) > 5 else "")
            )
    return warnings


def _warnings(
    summary: Mapping[str, Mapping[str, Any]],
    pairs: list[Mapping[str, Any]],
    pending: int,
    duplicates: int,
    unlabelled: int,
    any_tasks: bool,
    trial_count: int = 1,
) -> list[str]:
    warnings: list[str] = []
    if not any_tasks:
        warnings.append("No jobs for this benchmark yet.")
        return warnings
    if pending:
        warnings.append(
            f"{pending} task/arm result(s) are still pending: every rate counts only what has "
            "finished and is provisional until they do."
        )
        waiting = [p for p in pairs if p["metric"] == "success" and p["pending_tasks"]]
        if waiting:
            warnings.append(
                "Tasks with a trial still pending on either arm are left out of that pair ("
                + "; ".join(f"{p['a']} vs {p['b']}: {p['pending_tasks']}" for p in waiting)
                + "): a task is compared only once every trial of it has finished on both arms."
            )
    excluded = sum(s["excluded"] for s in summary.values())
    if excluded:
        warnings.append(
            f"{excluded} result(s) had an outcome that was not the agent's or was not known, "
            "and are left out of every rate and pair."
        )
    if trial_count > 1:
        warnings.append(
            f"Each task ran up to {trial_count} times and every rate counts trials. Trials of "
            "one task are not independent, so an arm's interval is narrower than its tasks "
            "support; compare arms on the pairs, which count tasks."
        )
    small = [arm for arm, s in summary.items() if s["small_sample"]]
    if small:
        warnings.append(
            f"Fewer than {MIN_SAMPLE} decided tasks: {', '.join(small)}. "
            "Treat those rates as anecdotes, not measurements."
        )
    adapters = {
        arm: found
        for arm, s in summary.items()
        if (found := [s["adapter"]] if s["adapter"] else s["mixed"].get("adapter"))
    }
    if len({adapter for found in adapters.values() for adapter in found}) > 1:
        warnings.append(
            "Arms ran on different adapters ("
            + "; ".join(f"{arm}: {', '.join(found)}" for arm, found in adapters.items())
            + "): a difference between them is the model and its harness together, "
            "not the model alone."
        )
    warnings.extend(_review_warnings(summary))
    if duplicates:
        warnings.append(
            f"{duplicates} task/arm(s) had more than one current job; the latest finished counts."
        )
    if unlabelled:
        warnings.append(
            f"{unlabelled} job(s) in this benchmark named no task or arm and were left out."
        )
    decided_pairs = [p for p in pairs if p["metric"] == "success" and p["tasks"]]
    if decided_pairs and not any(p["distinguishable"] for p in decided_pairs):
        warnings.append(
            "No two arms' outcomes are distinguishable at 95% on the tasks both decided."
        )
    return warnings


def _review_warnings(summary: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """What keeps the reviews from being one independent reviewer's verdict."""
    reviews = {arm: s["review"] for arm, s in summary.items()}
    warnings: list[str] = []
    if len({r for review in reviews.values() for r in review["reviewers"]}) > 1:
        warnings.append(
            "Arms were reviewed by different reviewers ("
            + "; ".join(
                f"{arm}: {', '.join(review['reviewers'])}"
                for arm, review in reviews.items()
                if review["reviewers"]
            )
            + "): their acceptance and readiness are not one reviewer's verdict."
        )
    families = _families_of(m for review in reviews.values() for m in review["models"])
    related = [
        arm
        for arm, s in summary.items()
        if families
        & (
            {s["model_family"]}
            if s["model_family"]
            else _families_of(s["mixed"].get("model") or [])
        )
    ]
    if related:
        warnings.append(
            f"The reviewer's model family ({', '.join(sorted(families))}) is also that of "
            f"{', '.join(related)}: a reviewer may favour its own family's work."
        )
    return warnings


def list_runs(
    jobs: Iterable[Mapping[str, Any]], *, stack: str | None = None
) -> list[dict[str, Any]]:
    """The benchmarks among ``jobs``, most recently finished first."""
    runs: dict[str, dict[str, Any]] = {}
    for job in jobs:
        if not _in_scope(job, stack):
            continue
        tags = _tags(job)
        run = runs.setdefault(
            tags["benchmark_id"],
            {"arms": set(), "tasks": set(), "trials": 1, "jobs": 0, "finished": []},
        )
        run["trials"] = max(run["trials"], tags.get("trial") or 1)
        if arm_of(job):
            run["arms"].add(arm_of(job))
        if tags.get("task_id"):
            run["tasks"].add(tags["task_id"])
        run["jobs"] += 1
        if job.get("finished_at"):
            run["finished"].append(job["finished_at"])
    listed = [
        {
            "benchmark_id": benchmark_id,
            "arms": sorted(run["arms"]),
            "task_count": len(run["tasks"]),
            "trials": run["trials"],
            "jobs": run["jobs"],
            "first_finished_at": min(run["finished"], default=None),
            "last_finished_at": max(run["finished"], default=None),
        }
        for benchmark_id, run in runs.items()
    ]
    return sorted(listed, key=lambda r: r["last_finished_at"] or "", reverse=True)


def run_identity(report: Mapping[str, Any]) -> dict[str, Any]:
    """What a benchmark ran, for comparing it with another: each task's
    ``(baseSha, issueFingerprint)`` (``None`` unless its arms are comparable) and its
    reviewer (``None`` unless one reviewer reviewed every decided job)."""
    reviews = [(s.get("review") or {}) for s in (report.get("summary") or {}).values()]
    named = {r for review in reviews for r in review.get("reviewers") or []}
    unreviewed = any(review.get("reviewed") != review.get("decided") for review in reviews)
    return {
        "benchmark_id": report.get("benchmark_id"),
        "tasks": {
            t["task_id"]: [t["ran"]["base_sha"], t["ran"]["issue_fingerprint"]]
            if t["ran"]["status"] == "comparable"
            else None
            for t in report.get("tasks") or []
        },
        "reviewer": named.pop() if len(named) == 1 and not unreviewed else None,
        "complete": bool(report.get("complete")),
    }


def comparability(reports: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Whether benchmarks compare: the same tasks, each run on the same base commit and
    issue text in every benchmark, and one reviewer for all of them."""
    identities = [run_identity(report) for report in reports]
    reasons: list[str] = []
    for identity in identities:
        name = identity["benchmark_id"]
        open_tasks = sorted(t for t, ran in identity["tasks"].items() if ran is None)
        if open_tasks:
            reasons.append(
                f"{name}: {len(open_tasks)} task(s) without one base commit and issue text "
                f"across their arms: {', '.join(open_tasks[:5])}"
            )
        if identity["reviewer"] is None:
            reasons.append(f"{name}: no single reviewer reviewed every decided job.")
    if len(identities) > 1:
        task_sets = {frozenset(identity["tasks"]) for identity in identities}
        if len(task_sets) > 1:
            reasons.append("The benchmarks do not cover the same tasks.")
        else:
            changed = sorted(
                task
                for task in identities[0]["tasks"]
                if len({tuple(i["tasks"][task] or ()) for i in identities}) > 1
                and all(i["tasks"][task] for i in identities)
            )
            if changed:
                reasons.append(
                    "These tasks ran on another base commit or issue text in one benchmark: "
                    + ", ".join(changed[:10])
                )
        reviewers = {identity["reviewer"] for identity in identities if identity["reviewer"]}
        if len(reviewers) > 1:
            reasons.append(
                f"The benchmarks were reviewed by different reviewers: {sorted(reviewers)}"
            )
    return {
        "comparable": len(identities) > 1 and not reasons,
        "reasons": reasons if len(identities) > 1 else ["Name at least two benchmarks."] + reasons,
        "benchmarks": identities,
    }
