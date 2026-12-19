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
  (``met == total``, ``total > 0``); ``unverified`` is not met. It is counted
  only on jobs a judge reviewed (below).

**The judge.** A benchmark job is not reviewed unless its run names a judge
(software-factory-cli #228): one agent, never the arm's own, that reviews the
arm's final head once. That review is the job's ``review`` step -- a benchmark
job has no other -- and it is where ``quality.acceptance`` comes from. Each arm
reports who judged it. Acceptance graded by the arm's own model family, by
different judges for different arms, or for only some of the jobs is not one
independent verdict, and the report warns of each.

A judged job's outcome is still the arm's own. Updraft reports the *event's*
outcome -- the worst of the arm's job and the judge's -- at the job level, and
(for a job of one arm) on the implement step too. Two things follow:

* A judge's *verdict* never changes it: a review that completes, asking for
  changes or not, is a succeeded reviewer run, so the job is a ``success``
  exactly when the arm's own work was. The verdict is in ``judge_verdict``
  and the criteria in ``acceptance``, apart from the outcome.
* A judge's *run* that fails fails the whole job, so the job's outcome no longer
  says how the arm did. Only what the judge alone produces is lost with it:
  ``acceptance``, ``findings`` and ``judge_verdict`` are not counted. What was
  observed apart from the judge is kept -- the hidden tests' result, and the
  job's cost, tokens, tool counts and duration -- and the arm's outcome is
  decided from the arm's own step: a review is only queued once the arm
  published a head, so a passed verification (``verificationPassed``) is a
  ``success`` and a failed one a ``failure``. With neither reported the outcome
  is not known: ``excluded`` as ``judge_failed``, out of the success rate and
  the ``success`` pairs only. Each result says ``judge_failed``; each arm counts
  them, and how many had no outcome (``judge_failed_undecided``).

**Trials.** A run may repeat every case/arm (software-factory-cli #227:
``benchmark.trial``, 1-based; a job without one is trial 1). Each trial is its
own job and is judged like any other. An arm's rates count *trials*. Two arms
are still compared *case by case*: McNemar on each case's majority outcome (a
case where either arm's decided trials split evenly is a tie, left out and
counted), and the mean per-case difference in pass rate, with a bootstrap 95%
interval that resamples cases -- trials of one case are not independent, cases
are. A case is paired only once *every* trial of it has finished on both arms:
a majority over the trials in so far can reverse, so a case with a trial still
pending on either arm is left out of the pair (counted in ``pending_cases``)
until it is whole. An arm's own rates count the trials finished so far, and
are provisional while any is pending.

**What an arm is.** Each arm's summary names what ran it -- agent, adapter,
model, effort, as :func:`nimbus.agentjobs.compare` describes an arm, from the
step each job is credited to -- and its model family. Usage (tool errors,
tokens, the input-size buckets) is that credited step's own; cost per job and
duration are the whole job's. ``families`` is the same summary over every arm
of one model family. Arms on different adapters differ in model *and* harness,
and the report says so.

**The starting commit.** Every arm and trial of a case must start from the same
commit, or the arms did not get the same work (software-factory-cli #239). A case
is *pinned* to a base commit: the stored bench's or the run's (``bases``), else the
one its jobs were dispatched with (``benchmarkBase.sha``; ``benchmark.baseSha`` on
older events). Each job reports the commit its workspace started from
(``quality.startingSha``; ``benchmark.startingSha`` on older events), and Updraft
its verdict on it (``benchmarkBase.status``), which is taken where it applies:
``verified`` matches, ``incomparable`` mismatches. A job that started anywhere else,
or that does not say where it started, is ``excluded`` (``base_mismatch``,
``base_unverified``) and counted nowhere. A case with no pinned
base is a legacy run: its results are shown but the report is descriptive only.
Each case lists its planned base and the commits its jobs started from.

**Difficulty tiers.** Updraft records on every job the tier its router gives the
issue -- ``routing.assessedTier``: ``routine``, ``standard``, ``complex`` or
``high-risk`` -- even on a benchmark job, whose agent is fixed by its arm
(software-factory-cli tier routing). Each case takes the tier its jobs report
(the most common one, should they differ; ``None`` when none reports one), and
``tiers`` gives each tier's arm rates over its cases, counted as ``summary``
counts them.

Each tier also names an arm to route it to, but only on the evidence a quality
ranking needs: the tier's own jobs must pass the report's grading-integrity
checks (``grading_issues``: hidden tests on every job, pinned suites, case
fingerprints, one judge, no excluded trials), with no trial pending and no
duplicate or unlabelled job in the run. Otherwise the tier is descriptive only.
The route is the tier's best arm on the headline metric unless a cheaper arm is
*noninferior* to it: over at least ``MIN_SAMPLE`` paired cases, a conservative
finite-sample one-sided upper bound (:func:`shortfall_bound`: exact binomial with
one trial a case, Hoeffding's with more) on how far its per-case pass rate falls
below the best's is within ``NONINFERIORITY_MARGIN``, Bonferroni-adjusted over
every ordered pair of arms (the best is chosen from the same data). Failing to
tell two arms apart is not evidence a cheaper one is good enough, so a McNemar
p-value plays no part, and neither does the bootstrap, which reads identical
cases as certainty: with two arms, one trial a case and no shortfall at all, 72
cases are needed to bound it within 5 points. Arms are priced by their own
step's cost (not a judge's), and only when every decided job of every arm
compared reported it.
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
from nimbus.agentjobs.store import primary_step
from nimbus.errors import BadRequestError
from nimbus.evals.compare import model_family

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
#: The most trials of one case/arm (Updraft's own bound on ``benchmark.trial``),
#: and the most case x arm x trial cells one report covers: what one trial of the
#: largest grid already is, so repeats cannot multiply it.
MAX_TRIALS = 20
MAX_CELLS = MAX_ARMS * MAX_CASES
#: The bootstrap behind a pair's pass-rate difference interval. The seed is fixed
#: so the same jobs always report the same interval.
BOOTSTRAP_RESAMPLES = 1000
BOOTSTRAP_SEED = 81
DECIDED = ("success", "failure")
#: The input-size buckets, by the credited step's input tokens: each label with
#: its inclusive upper bound (``None``: no bound).
INPUT_BUCKETS: tuple[tuple[str, int | None], ...] = (
    ("<50k", 49_999),
    ("50-200k", 200_000),
    (">200k", None),
)

#: How far (in per-case pass rate) a cheaper arm may fall below a tier's best and
#: still route that tier, fixed before any run is read.
NONINFERIORITY_MARGIN = 0.05
#: Updraft's difficulty tiers (``routing.assessedTier``), easiest first.
TIERS = ("routine", "standard", "complex", "high-risk")
#: What a tier's arms report: the fields of an arm's ``summary`` that say how
#: well and how cheaply it did, without its full profile.
TIER_FIELDS = (
    "success_rate",
    "hidden_test_pass_rate",
    "acceptance_met_rate",
    "cost_per_success",
    "cost_coverage",
    "mean_cost_usd",
    "mean_step_cost_usd",
    "decided",
    "pending",
    "small_sample",
)

#: One trial of a case/arm: its result and the job behind it (``None`` pending).
Trial = tuple[dict[str, Any], Mapping[str, Any] | None]
#: A case/arm: its trials, in order.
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


def _check_size(arm_names: list[str], case_ids: list[str], trials: int = 1) -> None:
    cells = len(arm_names) * len(case_ids) * trials
    if (
        len(arm_names) > MAX_ARMS
        or len(case_ids) > MAX_CASES
        or trials > MAX_TRIALS
        or cells > MAX_CELLS
    ):
        raise BenchmarkTooLargeError(
            f"A report covers at most {MAX_ARMS} arms, {MAX_CASES} cases, {MAX_TRIALS} trials "
            f"and {MAX_CELLS} case x arm x trial cells; this one has {len(arm_names)}, "
            f"{len(case_ids)}, {trials} and {cells}",
            detail={
                "arms": len(arm_names),
                "cases": len(case_ids),
                "trials": trials,
                "cells": cells,
                "max_arms": MAX_ARMS,
                "max_cases": MAX_CASES,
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


def _benchmark(job: Mapping[str, Any]) -> Mapping[str, Any]:
    return job.get("benchmark") or {}


def _sent_base(job: Mapping[str, Any]) -> str | None:
    """The base the job was dispatched with: ``benchmarkBase.sha``, else the older
    ``benchmark.baseSha``."""
    return (job.get("benchmark_base") or {}).get("sha") or _benchmark(job).get("base_sha")


def _starting_sha(job: Mapping[str, Any]) -> str | None:
    """The commit the job started from: ``quality.startingSha``, else the older
    ``benchmark.startingSha``."""
    return (job.get("quality") or {}).get("starting_sha") or _benchmark(job).get("starting_sha")


#: Updraft's verdict on a pinned job's start (``benchmarkBase.status``) as a base check.
_UPDRAFT_BASE_CHECKS = {"verified": "match", "incomparable": "mismatch"}


def _in_scope(job: Mapping[str, Any], stack: str | None) -> bool:
    """A real (non-synthetic) benchmark job on the stack asked for."""
    if is_synthetic(job.get("stack")) or (stack and job.get("stack") != stack):
        return False
    return bool(_benchmark(job).get("run_id"))


def _pinned_suite(job: Mapping[str, Any]) -> bool:
    suite = (job.get("quality") or {}).get("hidden_tests") or {}
    expected = suite.get("expected_total")
    if type(expected) is not int or not 1 <= expected <= 10_000_000:
        return False
    # A build failure or no PR may have no observed count. A pass must have one.
    return suite.get("total") == expected or (
        suite.get("total") is None and suite.get("status") in {"failed", "not-run"}
    )


def _hidden_pass(job: Mapping[str, Any]) -> bool | None:
    status = ((job.get("quality") or {}).get("hidden_tests") or {}).get("status")
    quality = job.get("quality") or {}
    if status == "passed" and quality.get("case_fingerprint"):
        suite = quality["hidden_tests"]
        if (
            not suite.get("passed")
            or suite.get("failed") != 0
            or suite["passed"] != suite.get("total")
        ):
            return None
    return HIDDEN_TEST_PASSES.get(status) if isinstance(status, str) else None


def _acceptance_met(job: Mapping[str, Any]) -> bool | None:
    acceptance = (job.get("quality") or {}).get("acceptance") or {}
    total, met = acceptance.get("total"), acceptance.get("met")
    if not total or met is None:
        return None
    return met == total


def _judge_step(job: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    """The judge's review of a job: its last ``review`` step, or ``None`` unjudged."""
    steps = (job or {}).get("steps") or []
    reviews = [s for s in steps if isinstance(s, Mapping) and s.get("kind") == "review"]
    return reviews[-1] if reviews else None


#: A step outcome under which the step's own run did what it was asked.
STEP_SUCCEEDED = "succeeded"


def _judge_failed(job: Mapping[str, Any]) -> bool:
    """Whether the judge's own run of a job did not succeed.

    The review step says how that run went. One without an outcome (an event
    from before steps carried them) says nothing, and the job keeps the outcome
    it has.
    """
    review = _judge_step(job)
    return review is not None and review.get("outcome") not in (None, STEP_SUCCEEDED)


def _observed(result: Mapping[str, Any]) -> bool:
    """Whether the arm's job ran to a result worth counting: its outcome is decided,
    or only its judge failed and what the arm itself produced was still observed."""
    return result["outcome"] in DECIDED or bool(result.get("judge_failed"))


def _families_of(models: Iterable[Any]) -> set[str]:
    return {model_family(str(model)) for model in models if model}


def _judge(decided: list[Trial]) -> dict[str, Any]:
    """Who judged an arm's decided jobs.

    ``agent``, ``adapter``, ``model`` and ``effort`` are the judge's, each
    ``None`` unless every judged job agrees; ``models`` lists every model that
    judged. ``judged`` of ``decided`` jobs carried a completed review; ``failed``
    of them had a judge whose run failed, and so no verdict.
    """
    reviews = [
        step
        for r, job in decided
        if not r["judge_failed"] and (step := _judge_step(job)) is not None
    ]
    described: dict[str, Any] = {}
    for attribute in ("agent", "adapter", "model", "effort"):
        values = {step.get(attribute) for step in reviews}
        described[attribute] = values.pop() if len(values) == 1 else None
    models = sorted({str(step["model"]) for step in reviews if step.get("model")})
    families = _families_of(models)
    return {
        **described,
        "models": models,
        "model_family": families.pop()
        if len(families) == 1 and all(step.get("model") for step in reviews)
        else None,
        "judged": len(reviews),
        "failed": sum(1 for r, _ in decided if r["judge_failed"]),
        "decided": len(decided),
    }


def _duration_ms(job: Mapping[str, Any]) -> int | None:
    duration = (job.get("telemetry") or {}).get("duration_ms")
    if duration is not None:
        return int(duration)
    seconds = job.get("duration_seconds")
    return round(seconds * 1000) if seconds is not None else None


def _pending() -> dict[str, Any]:
    return {
        "base_check": None,
        "starting_sha": None,
        "job_id": None,
        "id": None,
        "outcome": "pending",
        "excluded_reason": None,
        "hidden_tests": None,
        "hidden_test_passed": None,
        "acceptance": None,
        "judge_model": None,
        "judge_verdict": None,
        "judge_failed": False,
        "rounds": None,
        "merged": None,
        "cost_usd": None,
        "duration_ms": None,
    }


def _grade(job: Mapping[str, Any], outcome: str, reviewed: bool) -> dict[str, Any]:
    """Rubric v1. Never reweight a submission around missing evidence."""
    q = job.get("quality") or {}
    ac = q.get("acceptance") or {}
    rubric = q.get("rubric") or {}
    total, met = ac.get("total"), ac.get("met")
    coverage = met / total if reviewed and total and met is not None and 0 <= met <= total else None
    verified = job.get("verification_passed")
    blockers = (q.get("findings") or {}).get("blocker")
    verdict = (job.get("loop") or {}).get("verdict")
    passed = _hidden_pass(job)
    weights = {"implementation": 10, "tests": 10, "security": 5, "conventions": 5}
    score = ready = None
    if outcome == "failure" or passed is False or verified is False:
        ready = False
    if reviewed and (
        blockers or verdict == "changes-requested" or (coverage is not None and coverage < 1)
    ):
        ready = False
    if (
        q.get("case_fingerprint")
        and outcome in DECIDED
        and coverage is not None
        and verified is not None
        and passed is not None
        and _pinned_suite(job)
        and blockers is not None
        and verdict in ("ready-to-merge", "changes-requested")
        and rubric.keys() == weights.keys()
    ):
        score = round(
            40 * passed
            + 20 * coverage
            + 10 * verified
            + sum(weight * rubric[key] / 4 for key, weight in weights.items()),
            2,
        )
        if ready is None:
            ready = outcome == "success" and verdict == "ready-to-merge" and blockers == 0
    return {
        "requirements_coverage": coverage,
        "quality_score": score,
        "merge_ready": ready,
        "rubric": rubric if reviewed and rubric else None,
    }


def base_check(job: Mapping[str, Any], planned: str | None) -> str:
    """How a job's start compares with its case's pinned base (module docstring):
    ``unpinned``, ``match``, ``mismatch`` or ``unverified``."""
    sent = _sent_base(job)
    planned = planned or sent
    if planned is None:
        return "unpinned"
    if sent is not None and sent != planned:
        return "mismatch"
    # Updraft's own verdict on the pin it dispatched; an unpinned (``legacy_unpinned``)
    # or unknown status leaves it to the SHAs.
    status = (job.get("benchmark_base") or {}).get("status")
    if sent is not None and status in _UPDRAFT_BASE_CHECKS:
        return _UPDRAFT_BASE_CHECKS[status]
    started = _starting_sha(job)
    if started is None:
        return "unverified"
    return "match" if started == planned else "mismatch"


def case_result(job: Mapping[str, Any] | None, planned: str | None = None) -> dict[str, Any]:
    """One case/arm's result from its job, or ``pending`` with none. ``planned`` is the
    case's pinned base commit, when the caller knows it."""
    if job is None:
        return _pending()
    result = _case_result(job)
    result["base_check"] = base_check(job, planned)
    result["starting_sha"] = _starting_sha(job)
    if result["base_check"] in ("mismatch", "unverified"):
        # Not the same work as the other arms': counted nowhere, the judge's included.
        result |= {
            "outcome": "excluded",
            "excluded_reason": f"base_{result['base_check']}",
            "judge_failed": False,
            "hidden_test_passed": None,
        }
    return result


def _case_result(job: Mapping[str, Any]) -> dict[str, Any]:
    verdict = outcome_class(job)
    decided = verdict in DECIDED
    quality = job.get("quality") or {}
    loop = job.get("loop") or {}
    judge = _judge_step(job)
    # A failed judge run fails the whole job, so the job's outcome is not the arm's:
    # the arm's own verification says how it did, or nothing does (module docstring).
    judge_failed = verdict != "success" and _judge_failed(job)
    if judge_failed:
        verified = (primary_step(job) or {}).get("verification_passed")
        decided = verified is not None
        verdict = "success" if verified else "failure"
    result = {
        **_grade(job, verdict if decided else "excluded", judge is not None and not judge_failed),
        "job_id": job.get("job_id"),
        # The id ``GET /agent-jobs/{id}`` serves the whole job under.
        "id": job.get("id"),
        "outcome": verdict if decided else "excluded",
        "excluded_reason": None
        if decided
        else "judge_failed"
        if judge_failed
        else ("not_attributable" if verdict == "not_attributable" else "unresolved_outcome"),
        "hidden_tests": quality.get("hidden_tests"),
        "acceptance": quality.get("acceptance"),
        # The model whose review ``acceptance`` is, when a judge reviewed the job.
        "judge_model": (judge or {}).get("model"),
        # What the judge concluded, when its review completed. Never part of ``outcome``.
        "judge_verdict": loop.get("verdict") if judge is not None and not judge_failed else None,
        # The judge's run failed: no acceptance, findings or verdict from this job.
        "judge_failed": judge_failed,
        "rounds": loop.get("rounds"),
        "merged": loop.get("merged"),
        "cost_usd": (job.get("telemetry") or {}).get("cost_usd"),
        "duration_ms": _duration_ms(job),
    }
    # The hidden-test result as the report counts it -- a passed status with a
    # fingerprint must also carry a complete, failure-free count -- or ``None``
    # when the job was not observed or its suite did not grade.
    result["hidden_test_passed"] = _hidden_pass(job) if _observed(result) else None
    return result


def cell_result(trials: Cell) -> dict[str, Any]:
    """One case/arm across its trials.

    The single-result fields stay: with one trial they are that trial's, exactly
    as before. With several they describe the cell -- ``pending`` until every
    trial has a result, then the majority outcome of the decided trials
    (``excluded`` when none was decided, or, as ``tied_trials``, when they split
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
        "passes": passes,
        "decided": len(decided),
        "pass_rate": passes / len(decided) if decided else None,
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
    """Success and hidden-test rates by how much input the credited step read."""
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
                "hidden_test_pass_rate": _rate(
                    sum(hidden := [p for _, j in members if (p := _hidden_pass(j)) is not None]),
                    len(hidden),
                ),
            }
            for label, members in buckets.items()
        ],
        "unreported": unreported,
    }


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
    # Only jobs that reported both: errors over calls from different jobs is no rate.
    tools = [
        (u["tool_errors"], u["tool_calls"])
        for _, u in usage
        if u.get("tool_errors") is not None and u.get("tool_calls") is not None
    ]
    errors, calls = sum(e for e, _ in tools), sum(c for _, c in tools)
    durations = [float(r["duration_ms"]) for r, _ in decided if r["duration_ms"] is not None]
    return {
        **identity,
        "model_family": _family(jobs),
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
    """One arm across its cases: every trial of every case counts once."""
    results = [trial for cell in cells for trial in cell]
    decided = [(r, job) for r, job in results if job is not None and r["outcome"] != "excluded"]
    cases_decided = sum(1 for cell in cells if any(r["outcome"] in DECIDED for r, _ in cell))
    # Decided, plus the jobs whose judge failed with the arm's outcome unknown: what
    # was observed of them apart from the judge (hidden tests, usage, time) counts.
    observed = [(r, job) for r, job in results if job is not None and _observed(r)]
    succeeded = sum(1 for r, _ in decided if r["outcome"] == "success")
    hidden = [p for _, job in observed if (p := _hidden_pass(job)) is not None]
    # Acceptance is a judge's verdict: without a completed review nobody gave one.
    accepted = [
        m
        for r, job in decided
        if _judge_step(job) is not None
        and not r["judge_failed"]
        and (m := _acceptance_met(job)) is not None
    ]
    rounds = [float(r["rounds"]) for r, _ in decided if r["rounds"] is not None]
    durations = [r["duration_ms"] for r, _ in observed if r["duration_ms"] is not None]
    # Cost per success only when every decided job reported its cost: an arm
    # whose unpriced jobs are its failures would otherwise look cheap. Coverage
    # says how far off a null one is; pairs compare cost on a common case set.
    costed = [r for r, _ in decided if r["cost_usd"] is not None]
    costed_successes = sum(1 for r in costed if r["outcome"] == "success")
    fully_costed = len(costed) == len(decided)
    pending = sum(1 for r, _ in results if r["outcome"] == "pending")
    ready = [r["merge_ready"] for r, _ in decided if r["merge_ready"] is not None]
    scores = [r["quality_score"] for r, _ in decided if r["quality_score"] is not None]
    coverage = [
        r["requirements_coverage"] for r, _ in decided if r["requirements_coverage"] is not None
    ]
    return {
        "quality_score": statistics.fmean(scores) if scores else None,
        "scored_trials": len(scores),
        "requirements_coverage": statistics.fmean(coverage) if coverage else None,
        "coverage_trials": len(coverage),
        "merge_ready_rate": _rate(sum(ready), len(ready)),
        "cost_per_merge_ready": sum(r["cost_usd"] for r in costed) / sum(ready)
        if fully_costed and len(ready) == len(decided) and sum(ready)
        else None,
        "success_rate": _rate(succeeded, len(decided)),
        "hidden_test_pass_rate": _rate(sum(hidden), len(hidden)),
        "acceptance_met_rate": _rate(sum(accepted), len(accepted)),
        "mean_rounds": statistics.fmean(rounds) if rounds else None,
        "cost_per_success": _cost_per_success(costed)
        if fully_costed and costed_successes
        else None,
        "cost_coverage": {"costed": len(costed), "decided": len(decided)},
        "median_duration_ms": statistics.median(durations) if durations else None,
        "decided": len(decided),
        "excluded": sum(1 for r, _ in results if r["outcome"] == "excluded"),
        # Jobs whose judge's run failed: no acceptance from them, the rest counted. And
        # those of them whose own outcome is not known (they are in ``excluded`` too).
        "judge_failed": sum(1 for r, _ in results if r["judge_failed"]),
        "judge_failed_undecided": sum(
            1 for r, _ in results if r["excluded_reason"] == "judge_failed"
        ),
        "completed": len(results) - pending,
        "pending": pending,
        # Cases, not trials: repeating three cases ten times is still three cases.
        "small_sample": cases_decided < MIN_SAMPLE,
        **_profile(observed),
        "judge": _judge(decided),
    }


def _assessed_tier(job: Mapping[str, Any] | None) -> str | None:
    tier = ((job or {}).get("routing") or {}).get("assessed_tier")
    return tier if tier in TIERS else None


def case_tier(row: Mapping[str, Cell]) -> tuple[str | None, bool]:
    """The tier a case's jobs report, and whether they disagree.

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
    metric = "hidden_tests" if primary == "hidden_test_pass_rate" else "success"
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
        # Never applied automatically: a route to suggest, until the judge behind the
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
    primary: str,
    hidden: bool,
    run_issues: list[str],
) -> dict[str, Any]:
    """Each difficulty tier's arm rates over its cases, and the arm to route it to."""
    out: dict[str, Any] = {}
    for tier in TIERS:
        rows = [row for row, assessed in zip(table, tiers, strict=True) if assessed == tier]
        if not rows:
            continue
        full = {arm: _summarize([row[arm] for row in rows]) for arm in arm_names}
        arms = {arm: {key: full[arm].get(key) for key in TIER_FIELDS} for arm in arm_names}
        jobs = [job for row in rows for cell in row.values() for _, job in cell if job]
        issues = list(run_issues) + _grading_issues(rows, jobs, hidden)
        if any(arms[arm]["pending"] for arm in arm_names):
            issues.append("Trials are still pending in this tier.")
        recommendation = _recommend(arm_names, rows, full, primary, issues)
        out[tier] = {"cases": len(rows), "arms": arms, "recommendation": recommendation}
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
        "cases": len(common),
    }


def _passed(result: Mapping[str, Any], job: Mapping[str, Any] | None, metric: str) -> bool | None:
    """Whether a case/arm passed on ``metric``; ``None`` when it was not decided.

    Hidden tests are graded apart from the judge, so they count on a job whose
    judge failed even when the arm's own outcome is not known.
    """
    if job is None:
        return None
    if metric == "hidden_tests":
        return _hidden_pass(job) if _observed(result) else None
    return result["outcome"] == "success" if result["outcome"] in DECIDED else None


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
        "cases": paired,
        # Cases both arms decided where either's trials split evenly: no majority
        # to pair, so McNemar leaves them out. The difference below keeps them.
        "ties": ties,
        # Cases with a trial still pending on either arm: in no count, test,
        # difference or cost here until every trial of both has finished.
        "pending_cases": pending_cases,
        "mcnemar_p": p,
        "small_sample": paired < MIN_SAMPLE,
        # rate(a) - rate(b) per case, averaged over the cases both decided.
        "pass_rate_difference": {
            "mean": statistics.fmean(differences),
            "interval": list(interval) if interval else None,
            "cases": len(differences),
        }
        if differences
        else None,
        **({"cost_per_success": _paired_cost(a, b, cases)} if metric == "success" else {}),
    }


def _grading_issues(
    table: list[dict[str, Cell]], jobs: list[Mapping[str, Any]], hidden: bool
) -> list[str]:
    issues = []
    if not hidden or any(_hidden_pass(job) is None for job in jobs):
        issues.append("Incomplete hidden-test coverage. No quality ranking.")
    if hidden and any(not _pinned_suite(job) for job in jobs):
        issues.append("Missing or mismatched expectedTotal. Hidden results are descriptive only.")
    if any(not (j.get("quality") or {}).get("case_fingerprint") for j in jobs):
        issues.append("Missing case fingerprints. Re-run with a grading-capable runner.")
    judges = {
        tuple((_judge_step(j) or {}).get(k) for k in ("agent", "adapter", "model", "effort"))
        for j in jobs
    }
    if any(
        j.get("config_version") is None or not j.get("repository") or not j.get("issue")
        for j in jobs
    ):
        issues.append("Missing published configuration or issue identity.")
    builders: dict[str, set[tuple]] = {}
    for job in jobs:
        builder = primary_step(job) or {}
        identity = tuple(builder.get(key) for key in ("agent", "model", "adapter", "effort"))
        builders.setdefault(_benchmark(job)["arm"], set()).add(identity)
    if any(len(ids) != 1 or not all(identity[1] for identity in ids) for ids in builders.values()):
        issues.append("Builder configuration varies or its model is unknown within an arm.")
    if len(judges) > 1:
        issues.append("Judge configuration varies within the run.")
    for row in table:
        totals = {
            s.get("expected_total", s.get("total"))
            for cell in row.values()
            for _, j in cell
            if j
            if (s := (j.get("quality") or {}).get("hidden_tests") or {})
        }
        if len(totals) > 1:
            issues.append("Hidden suite sizes differ within a case.")
            break
        signatures = {
            (
                j.get("stack"),
                j.get("tenant_id"),
                j.get("repository"),
                j.get("issue"),
                j.get("config_version"),
                (j.get("quality") or {}).get("case_fingerprint"),
            )
            for cell in row.values()
            for _, j in cell
            if j
        }
        if len(signatures) > 1:
            issues.append("Case inputs or grader configuration differ across arms or trials.")
            break
    checks = {r["base_check"] for row in table for cell in row.values() for r, _ in cell}
    if "unpinned" in checks:
        issues.append(
            "Cases without a pinned starting commit (a legacy run). Results are descriptive only."
        )
    if checks & {"mismatch", "unverified"}:
        issues.append(
            "Jobs that did not start from their case's pinned base commit were excluded. "
            "No quality ranking."
        )
    if any(r["outcome"] == "excluded" for row in table for cell in row.values() for r, _ in cell):
        issues.append("Excluded trials prevent a complete comparison.")
    return issues


def benchmark_report(
    jobs: Iterable[Mapping[str, Any]],
    run_id: str,
    *,
    stack: str | None = None,
    arms: Iterable[str] | None = None,
    cases: Iterable[str] | None = None,
    trials: int | None = None,
    bases: Mapping[str, str | None] | None = None,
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
        trials: How many times the run dispatched each case/arm. Every cell
            has that many trials -- or as many as some job has reported, if
            more -- each ``pending`` until its job finishes. Default: 1.
        bases: Each case's pinned base commit, when the caller recorded it; else
            the one its jobs were dispatched with (module docstring).

    Every arm is paired with every later arm, on the job's outcome and, where
    both ran them, on hidden tests.

    Raises:
        InvalidBenchmarkIdError: An ``arms``/``cases`` entry is not an id
            Updraft's dispatch would accept.
        BenchmarkTooLargeError: More than :data:`MAX_ARMS` arms,
            :data:`MAX_CASES` cases, :data:`MAX_TRIALS` trials or
            :data:`MAX_CELLS` cells in all, counting those asked for and seen.
    """
    _check_ids("arm", arms)
    _check_ids("case", cases)
    grouped: dict[tuple[str, str, int], list[Mapping[str, Any]]] = {}
    unlabelled = 0
    for job in jobs:
        if not _in_scope(job, stack) or _benchmark(job).get("run_id") != run_id:
            continue
        case_id, arm = _benchmark(job).get("case_id"), _benchmark(job).get("arm")
        if not case_id or not arm:
            unlabelled += 1
            continue
        # A job dispatched without a trial (a run of one) is trial 1.
        grouped.setdefault((case_id, arm, _benchmark(job).get("trial") or 1), []).append(job)

    arm_names = _ordered(arms, (arm for _, arm, _ in grouped))
    case_ids = _ordered(cases, (case_id for case_id, _, _ in grouped))
    trial_count = max([trials or 1, *(trial for _, _, trial in grouped)])
    _check_size(arm_names, case_ids, trial_count)
    duplicates = 0
    table: list[dict[str, Cell]] = []
    planned_bases: dict[str, str | None] = {}
    for case_id in case_ids:
        row: dict[str, Cell] = {}
        planned = (bases or {}).get(case_id) or next(
            (
                sent
                for (c, _, _), found in grouped.items()
                if c == case_id
                for job in found
                if (sent := _sent_base(job))
            ),
            None,
        )
        planned_bases[case_id] = planned
        for arm in arm_names:
            cell: Cell = []
            for trial in range(1, trial_count + 1):
                # A job that was retried is superseded by its retry; until the retry
                # finishes, the trial is pending. Of several current jobs (a
                # re-dispatch), the latest finished counts.
                current = [
                    j for j in grouped.get((case_id, arm, trial), []) if not j.get("retried_as")
                ]
                duplicates += max(0, len(current) - 1)
                job = current[-1] if current else None
                cell.append((case_result(job, planned), job))
            row[arm] = cell
        table.append(row)

    summary = {arm: _summarize([row[arm] for row in table]) for arm in arm_names}
    pairs = [
        pair
        for metric in PAIR_METRICS
        for a, b in itertools.combinations(arm_names, 2)
        if (pair := _pair(a, b, metric, table)) is not None
    ]
    pending = sum(s["pending"] for s in summary.values())
    current_jobs = [job for row in table for cell in row.values() for _, job in cell if job]
    has_hidden = any((j.get("quality") or {}).get("hidden_tests") for j in current_jobs)
    primary = "hidden_test_pass_rate" if has_hidden else "success_rate"
    for arm_summary in summary.values():
        arm_summary["headline"] = primary
    assessed = [case_tier(row) for row in table]
    case_tiers = [tier for tier, _ in assessed]
    issues = _grading_issues(table, current_jobs, has_hidden)
    eligible = (
        bool(table)
        and len(arm_names) > 1
        and not pending
        and not issues
        and not duplicates
        and not unlabelled
    )
    comparisons = math.comb(len(arm_names), 2)
    for pair in pairs:
        p = pair["mcnemar_p"]
        pair["adjusted_p"] = min(1.0, p * comparisons) if p is not None else None
        pair["distinguishable"] = p is not None and p * comparisons < ALPHA
        pair["ranking_eligible"] = (
            eligible and not pair["small_sample"] and pair["metric"] == "hidden_tests"
        )
    return {
        "run_id": run_id,
        "basis": "paired",
        "primary_metric": primary,
        "grading_issues": issues,
        "ranking_eligible": any(pair["ranking_eligible"] for pair in pairs),
        "arms": arm_names,
        "trials": trial_count,
        "cases": [
            {
                "case_id": case_id,
                "tier": tier,
                "base": _case_base(planned_bases[case_id], row),
                "results": {arm: cell_result(row[arm]) for arm in arm_names},
            }
            for case_id, row, tier in zip(case_ids, table, case_tiers, strict=True)
        ],
        "summary": summary,
        "families": _families(arm_names, summary, table),
        "tiers": _tiers(
            arm_names,
            table,
            case_tiers,
            primary,
            has_hidden,
            (["Duplicate jobs in the run."] if duplicates else [])
            + (["Jobs without a case or arm label in the run."] if unlabelled else []),
        ),
        "pairs": pairs,
        "pending": pending,
        "complete": bool(table) and pending == 0,
        "warnings": issues
        + _warnings(summary, pairs, pending, duplicates, unlabelled, bool(table), trial_count)
        + _tier_warnings(case_ids, assessed, current_jobs),
    }


def _case_base(planned: str | None, row: Mapping[str, Cell]) -> dict[str, Any]:
    """A case's planned base, the commits its jobs started from, and how they compare:
    ``unpinned``, ``mismatch`` (a job started elsewhere or did not say), or ``pinned``."""
    results = [r for cell in row.values() for r, _ in cell if r["base_check"] is not None]
    observed = sorted({r["starting_sha"] for r in results if r["starting_sha"]})
    checks = {r["base_check"] for r in results}
    status = (
        "unpinned"
        if planned is None
        else "mismatch"
        if checks & {"mismatch", "unverified"}
        else "pinned"
    )
    return {"planned": planned, "observed": observed, "status": status}


def _tier_warnings(
    case_ids: list[str],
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
    unassessed = [case for case, (tier, _) in zip(case_ids, assessed, strict=True) if not tier]
    if jobs and unassessed:
        warnings.append(
            f"{len(unassessed)} case(s) have no difficulty tier and are in no tier: "
            + ", ".join(unassessed[:5])
            + ("..." if len(unassessed) > 5 else "")
        )
    split = [case for case, (_, disagree) in zip(case_ids, assessed, strict=True) if disagree]
    if split:
        warnings.append(
            f"{len(split)} case(s) were assessed at different tiers by different jobs (did the "
            "issue change between dispatches?); each counts at its most common tier: "
            + ", ".join(split[:5])
            + ("..." if len(split) > 5 else "")
        )
    return warnings


def _warnings(
    summary: Mapping[str, Mapping[str, Any]],
    pairs: list[Mapping[str, Any]],
    pending: int,
    duplicates: int,
    unlabelled: int,
    any_cases: bool,
    trial_count: int = 1,
) -> list[str]:
    warnings: list[str] = []
    if not any_cases:
        warnings.append("No jobs for this run yet.")
        return warnings
    if pending:
        warnings.append(
            f"{pending} case/arm result(s) are still pending: every rate counts only what has "
            "finished and is provisional until they do."
        )
        waiting = [p for p in pairs if p["metric"] == "success" and p["pending_cases"]]
        if waiting:
            warnings.append(
                "Cases with a trial still pending on either arm are left out of that pair ("
                + "; ".join(f"{p['a']} vs {p['b']}: {p['pending_cases']}" for p in waiting)
                + "): a case is compared only once every trial of it has finished on both arms."
            )
    judge_failed = {arm: s["judge_failed"] for arm, s in summary.items() if s["judge_failed"]}
    if judge_failed:
        undecided = sum(s["judge_failed_undecided"] for s in summary.values())
        warnings.append(
            f"Acceptance is missing for {sum(judge_failed.values())} job(s) whose judge's run "
            "failed ("
            + ", ".join(f"{arm}: {count}" for arm, count in judge_failed.items())
            + "). Their hidden tests, cost and usage are counted, and their outcome is the "
            "arm's own verification"
            + (
                f"; {undecided} reported none and are left out of the success rate only"
                if undecided
                else ""
            )
            + ". Re-run them under a new trial or run id to have them judged."
        )
    excluded = sum(s["excluded"] - s["judge_failed_undecided"] for s in summary.values())
    if excluded:
        warnings.append(
            f"{excluded} result(s) had an outcome that was not the agent's or was not known, "
            "and are left out of every rate and pair."
        )
    if trial_count > 1:
        warnings.append(
            f"Each case ran up to {trial_count} times and every rate counts trials. Trials of "
            "one case are not independent, so an arm's interval is narrower than its cases "
            "support; compare arms on the pairs, which count cases."
        )
    small = [arm for arm, s in summary.items() if s["small_sample"]]
    if small:
        warnings.append(
            f"Fewer than {MIN_SAMPLE} decided cases: {', '.join(small)}. "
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
    warnings.extend(_judge_warnings(summary))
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


def _judge_warnings(summary: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """What keeps the run's acceptance from being one independent judge's verdict."""
    judges = {arm: s["judge"] for arm, s in summary.items()}
    if not any(judge["judged"] for judge in judges.values()):
        return []
    warnings: list[str] = []
    unjudged = {
        arm: judge["decided"] - judge["judged"] - judge["failed"]
        for arm, judge in judges.items()
        if judge["decided"] > judge["judged"] + judge["failed"]
    }
    if unjudged:
        warnings.append(
            f"{sum(unjudged.values())} decided job(s) have no judge review ("
            + ", ".join(f"{arm}: {count}" for arm, count in unjudged.items())
            + "); acceptance is reported only over the jobs that were judged."
        )
    if len({model for judge in judges.values() for model in judge["models"]}) > 1:
        warnings.append(
            "Arms were judged by different models ("
            + "; ".join(
                f"{arm}: {', '.join(judge['models'])}"
                for arm, judge in judges.items()
                if judge["models"]
            )
            + "): their acceptance rates are not one judge's verdict."
        )
    judge_families = _families_of(model for judge in judges.values() for model in judge["models"])
    related = [
        arm
        for arm, s in summary.items()
        if judge_families
        & (
            {s["model_family"]}
            if s["model_family"]
            else _families_of(s["mixed"].get("model") or [])
        )
    ]
    if related:
        warnings.append(
            f"The judge's model family ({', '.join(sorted(judge_families))}) is also that of "
            f"{', '.join(related)}: a judge may favour its own family's work. "
            "Judge with a model from a family no arm is in."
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
            {"arms": set(), "cases": set(), "trials": 1, "jobs": 0, "finished": []},
        )
        run["trials"] = max(run["trials"], bench.get("trial") or 1)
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
            "trials": run["trials"],
            "jobs": run["jobs"],
            "first_finished_at": min(run["finished"], default=None),
            "last_finished_at": max(run["finished"], default=None),
        }
        for run_id, run in runs.items()
    ]
    return sorted(listed, key=lambda r: r["last_finished_at"] or "", reverse=True)
