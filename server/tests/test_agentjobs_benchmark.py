"""Paired benchmark reports, and the quality fields they read (#76)."""

from __future__ import annotations

import math
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.agentjobs import benchmark as bench
from nimbus.agentjobs.compare import compare_jobs
from nimbus.agentjobs.schemas import MAX_FINDING_SEVERITIES, JobFinished
from nimbus.agentjobs.store import AgentJobStore, build_item, record_of
from nimbus.errors import register_exception_handlers
from nimbus.routers import agent_jobs
from tests.fake_table import FakeTable
from tests.test_agentjobs import RECEIVED, detail

QUALITY = {
    "acceptance": {"total": 5, "met": 4, "unmet": 0, "unverified": 1, "needsClarification": 0},
    "findings": {"blocker": 0, "suggestion": 2},
    "tests": {"passed": 120, "failed": 0, "skipped": 3, "total": 123},
    "checks": {"errors": 0, "warnings": 4},
}


#: What every job of these benchmarks ran: one base commit and one issue text, reviewed by
#: the default job's review step.
BASE_SHA = "b" * 40
ISSUE = "d" * 16
REVIEWER = "rev (reviewer-x)"
REVIEW_STEP = {"kind": "review", "agent": "rev", "adapter": "codex", "model": "reviewer-x"}


def bench_detail(
    case: str,
    arm: str,
    *,
    run: str = "run-1",
    ok: bool = True,
    ran: dict[str, Any] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """A benchmark job's ``detail``: one task, one team, tagged as a team run is and
    reporting what it ran (``ran``: overrides of the default base and issue)."""
    body = {
        "jobId": f"{run}-{case}-{arm}",
        "tags": {"benchmarkId": run, "taskId": case, "team": arm},
        "outcome": "succeeded" if ok else "failed",
        "updraftOutcome": "succeeded" if ok else "failed",
        "ran": {
            "baseSha": BASE_SHA,
            "issueFingerprint": ISSUE,
            **(ran or {}),
        },
    }
    body.update(overrides)
    return detail(**body)


def job(case: str, arm: str, **kwargs: Any) -> dict[str, Any]:
    """A benchmark job as the store serves it."""
    event = JobFinished.model_validate(bench_detail(case, arm, **kwargs))
    return record_of(build_item(event, received_at=RECEIVED))


# --------------------------------------------------------------------------- #
# Ingesting quality
# --------------------------------------------------------------------------- #


def test_quality_is_stored_snake_case_and_unknown_quality_fields_are_ignored():
    stored = JobFinished.model_validate(
        detail(quality={**QUALITY, "somethingNew": 1, "checks": {"errors": 0, "x": 2}})
    ).stored()
    assert stored["quality"]["acceptance"]["needs_clarification"] == 0
    assert stored["quality"]["findings"] == {"blocker": 0, "suggestion": 2}
    assert stored["quality"]["checks"] == {"errors": 0}
    assert "somethingNew" not in stored["quality"]


def test_an_event_without_quality_is_stored_exactly_as_before():
    assert "quality" not in JobFinished.model_validate(detail()).stored()
    partial = JobFinished.model_validate(detail(quality={"tests": {"passed": 1}})).stored()
    assert partial["quality"] == {"tests": {"passed": 1}}


@pytest.mark.parametrize(
    "quality",
    [
        {"tests": {"passed": -1}},
        {"findings": {"blocker": -1}},
        {"findings": {f"s{i}": 1 for i in range(MAX_FINDING_SEVERITIES + 1)}},
    ],
)
def test_malformed_quality_counts_are_rejected(quality):
    with pytest.raises(ValueError):
        JobFinished.model_validate(detail(quality=quality))


def test_quality_does_not_change_compare_which_still_leaves_benchmarks_out():
    plain = [job("c1", "a", tags=None, jobId="x")]
    with_quality = [job("c1", "a", tags=None, jobId="x", quality=QUALITY)]
    assert compare_jobs(plain) == compare_jobs(with_quality)
    assert compare_jobs([job("c1", "a")])["excluded"]["benchmark"] == 1


# --------------------------------------------------------------------------- #
# McNemar
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("a_only", "b_only", "p"),
    [
        (0, 0, 1.0),
        (3, 1, 0.625),
        (1, 3, 0.625),
        (10, 0, 0.001953125),
        (6, 0, 0.03125),
        (5, 0, 0.0625),
        (2, 2, 1.0),
    ],
)
def test_mcnemar_exact_matches_the_binomial_test(a_only, b_only, p):
    assert bench.mcnemar_exact(a_only, b_only) == pytest.approx(p)


# --------------------------------------------------------------------------- #
# The report
# --------------------------------------------------------------------------- #


def run_of(flash: list[bool], baseline: list[bool]) -> list[dict[str, Any]]:
    """Both arms over the same cases, ``c0..cN``."""
    return [job(f"c{i}", "flash", ok=ok) for i, ok in enumerate(flash)] + [
        job(f"c{i}", "baseline", ok=ok) for i, ok in enumerate(baseline)
    ]


def pair(report: dict[str, Any], metric: str = "success") -> dict[str, Any]:
    return next(p for p in report["pairs"] if p["metric"] == metric)


def test_arms_are_paired_case_by_case():
    flash = [True] * 20 + [True] * 3 + [False] * 1 + [False] * 4
    baseline = [True] * 20 + [False] * 3 + [True] * 1 + [False] * 4
    report = bench.benchmark_report(run_of(flash, baseline), "run-1")

    assert report["basis"] == "paired"
    assert report["arms"] == ["baseline", "flash"]
    assert len(report["tasks"]) == 28
    counts = pair(report)
    assert (counts["a"], counts["b"]) == ("baseline", "flash")
    assert {k: counts[k] for k in ("a_only", "b_only", "both", "neither", "tasks")} == {
        "a_only": 1,
        "b_only": 3,
        "both": 20,
        "neither": 4,
        "tasks": 28,
    }
    assert counts["mcnemar_p"] == pytest.approx(0.625)
    assert counts["distinguishable"] is False
    assert counts["small_sample"] is False
    assert report["summary"]["flash"]["success_rate"]["successes"] == 23
    assert report["summary"]["flash"]["success_rate"]["trials"] == 28
    assert report["complete"] is True and report["pending"] == 0


def test_a_lopsided_run_is_distinguishable():
    report = bench.benchmark_report(run_of([True] * 10, [False] * 10), "run-1")
    assert pair(report)["mcnemar_p"] == pytest.approx(0.001953125)
    assert pair(report)["distinguishable"] is True
    # Ten cases is still a small sample, and says so.
    assert pair(report)["small_sample"] is True
    assert any("Fewer than" in w for w in report["warnings"])


def test_expected_arms_and_cases_with_no_job_are_pending():
    jobs = [job("c1", "flash"), job("c1", "baseline", ok=False), job("c2", "flash")]
    report = bench.benchmark_report(
        jobs, "run-1", arms=["flash", "nano", "baseline"], tasks=["c1", "c2", "c3"]
    )
    assert report["arms"] == ["flash", "nano", "baseline"]
    assert [c["task_id"] for c in report["tasks"]] == ["c1", "c2", "c3"]
    results = {c["task_id"]: c["results"] for c in report["tasks"]}
    assert results["c1"]["flash"]["outcome"] == "success"
    assert results["c1"]["baseline"]["outcome"] == "failure"
    assert results["c1"]["nano"]["outcome"] == "pending"
    assert results["c2"]["baseline"] == {
        **bench.task_result(None),
        "trials": [{**bench.task_result(None), "trial": 1}],
        "passes": 0,
        "decided": 0,
        "pass_rate": None,
    }
    assert results["c3"]["flash"]["job_id"] is None
    assert report["pending"] == 6 and report["complete"] is False
    assert report["summary"]["nano"]["success_rate"] is None
    assert report["summary"]["flash"]["completed"] == 2
    assert report["summary"]["flash"]["pending"] == 1
    # Pairs count only cases both arms decided.
    assert pair(report)["a"] == "flash" and pair(report)["b"] == "nano"
    assert pair(report)["tasks"] == 0 and pair(report)["mcnemar_p"] is None
    flash_baseline = next(p for p in report["pairs"] if (p["a"], p["b"]) == ("flash", "baseline"))
    assert flash_baseline["a_only"] == 1 and flash_baseline["tasks"] == 1
    assert any("6 task/arm result(s) are still pending" in w for w in report["warnings"])


def test_excluded_outcomes_follow_compare_and_are_never_paired():
    jobs = [
        job("c1", "flash", outcome="throttled"),
        job("c1", "baseline"),
        job("c2", "flash", updraftOutcome=None),
        job("c2", "baseline"),
        job("c3", "flash", ok=False),
        job("c3", "baseline"),
    ]
    report = bench.benchmark_report(jobs, "run-1")
    results = {c["task_id"]: c["results"]["flash"] for c in report["tasks"]}
    assert results["c1"]["outcome"] == "excluded"
    assert results["c1"]["excluded_reason"] == "not_attributable"
    assert results["c2"]["excluded_reason"] == "unresolved_outcome"
    assert results["c3"]["excluded_reason"] is None
    assert pair(report)["tasks"] == 1 and pair(report)["a_only"] == 1
    assert report["summary"]["flash"]["excluded"] == 2
    assert report["summary"]["flash"]["success_rate"]["trials"] == 1
    assert report["complete"] is True


def test_a_retried_job_is_pending_until_its_retry_finishes():
    first = job("c1", "flash", outcome="runner_error", retriedAs="run-1-c1-flash-2")
    report = bench.benchmark_report([first], "run-1")
    assert report["tasks"][0]["results"]["flash"]["outcome"] == "pending"

    retry = job("c1", "flash", jobId="run-1-c1-flash-2")
    report = bench.benchmark_report([first, retry], "run-1")
    assert report["tasks"][0]["results"]["flash"]["job_id"] == "run-1-c1-flash-2"
    assert report["tasks"][0]["results"]["flash"]["outcome"] == "success"


def test_other_runs_stacks_and_smoke_tests_are_left_out():
    jobs = [
        job("c1", "flash"),
        job("c1", "flash", run="run-2"),
        job("c2", "flash", stack="updraft-staging"),
        job("c3", "flash", stack="nimbus-smoke-x"),
        job("c4", "flash", tags=None, jobId="real-work"),
    ]
    report = bench.benchmark_report(jobs, "run-1", stack="updraft-prod")
    assert [c["task_id"] for c in report["tasks"]] == ["c1"]


def test_acceptance_rounds_cost_and_duration_are_summarized():
    jobs = [
        job(
            "c1",
            "flash",
            quality={"acceptance": {"total": 3, "met": 3}},
            telemetry={"costUsd": 0.3, "durationMs": 1000},
            loop={"rounds": 1, "merged": True},
        ),
        job(
            "c2",
            "flash",
            ok=False,
            quality={"acceptance": {"total": 3, "met": 2, "unverified": 1}},
            telemetry={"costUsd": 0.1},
            durationSeconds=3,
            loop={"rounds": 3},
        ),
        job(
            "c3", "flash", quality={"acceptance": {"total": 0}}, telemetry={}, durationSeconds=None
        ),
    ]
    report = bench.benchmark_report(jobs, "run-1")
    flash = report["summary"]["flash"]
    assert flash["acceptance_met_rate"]["successes"] == 1
    assert flash["acceptance_met_rate"]["trials"] == 2
    assert flash["mean_rounds"] == pytest.approx(2.0)
    # c3 reported no cost, so cost per success is unknown rather than (0.3 + 0.1) / 1.
    assert flash["cost_per_success"] is None
    assert flash["cost_coverage"] == {"costed": 2, "decided": 3}
    assert flash["median_duration_ms"] == pytest.approx(2000)
    c1 = report["tasks"][0]["results"]["flash"]
    assert c1["merged"] is True and c1["rounds"] == 1 and c1["cost_usd"] == 0.3
    assert c1["id"] == "updraft-prod#run-1-c1-flash"


def test_an_arm_whose_failures_are_unpriced_does_not_look_cheap():
    """One $1 success and nine unpriced failures is not $1 per success."""
    jobs = [job("c0", "partial", telemetry={"costUsd": 1.0})]
    jobs += [job(f"c{i}", "partial", ok=False, telemetry={}) for i in range(1, 10)]
    jobs += [job(f"c{i}", "full", ok=i == 0, telemetry={"costUsd": 1.0}) for i in range(10)]

    report = bench.benchmark_report(jobs, "run-1")

    partial, full = report["summary"]["partial"], report["summary"]["full"]
    assert partial["cost_per_success"] is None
    assert partial["cost_coverage"] == {"costed": 1, "decided": 10}
    assert full["cost_per_success"] == pytest.approx(10.0)
    assert full["cost_coverage"] == {"costed": 10, "decided": 10}
    # Compared on the one case both arms decided and costed: $1 each.
    success = pair(report)
    assert {success["a"], success["b"]} == {"partial", "full"}
    assert success["cost_per_success"] == {"a": 1.0, "b": 1.0, "tasks": 1}


def test_paired_cost_is_null_with_no_common_costed_case():
    jobs = [job("c1", "flash", telemetry={}), job("c1", "baseline", telemetry={"costUsd": 1})]
    assert pair(bench.benchmark_report(jobs, "run-1"))["cost_per_success"] is None


@pytest.mark.parametrize("bad", ["", "-lead", "has space", "x" * 65, "a/b"])
def test_an_arm_or_case_that_is_not_a_dispatch_id_is_refused(bad):
    with pytest.raises(bench.InvalidBenchmarkIdError):
        bench.benchmark_report([], "run-1", arms=[bad], tasks=["c1"])
    with pytest.raises(bench.InvalidBenchmarkIdError):
        bench.benchmark_report([], "run-1", arms=["a"], tasks=[bad])


def test_too_many_arms_or_cases_are_refused_before_the_grid_is_built():
    too_many_arms = [f"a{i}" for i in range(bench.MAX_ARMS + 1)]
    with pytest.raises(bench.BenchmarkTooLargeError):
        bench.benchmark_report([], "run-1", arms=too_many_arms, tasks=["c1"])
    too_many_cases = [f"c{i}" for i in range(bench.MAX_TASKS + 1)]
    with pytest.raises(bench.BenchmarkTooLargeError):
        bench.benchmark_report([], "run-1", arms=["a"], tasks=too_many_cases)
    # Labels seen on stored jobs count toward the cap too, not just those asked for.
    seen = [job("c1", f"a{i}") for i in range(bench.MAX_ARMS)]
    with pytest.raises(bench.BenchmarkTooLargeError):
        bench.benchmark_report(seen, "run-1", arms=["extra"])
    at_cap = bench.benchmark_report(seen, "run-1")
    assert len(at_cap["arms"]) == bench.MAX_ARMS


# --------------------------------------------------------------------------- #
# Trials (#81)
# --------------------------------------------------------------------------- #


def trial_job(case: str, arm: str, trial: int, **kwargs: Any) -> dict[str, Any]:
    """One trial of a case/arm, as Updraft labels it (software-factory-cli #227)."""
    return job(
        case,
        arm,
        jobId=f"run-1-{case}-{arm}-t{trial}",
        tags={"benchmarkId": "run-1", "taskId": case, "team": arm, "trial": trial},
        **kwargs,
    )


def trials_of(case: str, arm: str, outcomes: list[bool], **kwargs: Any) -> list[dict[str, Any]]:
    return [trial_job(case, arm, n, ok=ok, **kwargs) for n, ok in enumerate(outcomes, 1)]


def test_trial_is_ingested_and_an_event_without_one_is_stored_as_before():
    with_trial = bench_detail("c1", "flash")
    with_trial["tags"]["trial"] = 3
    assert JobFinished.model_validate(with_trial).stored()["tags"]["trial"] == 3
    assert "trial" not in JobFinished.model_validate(bench_detail("c1", "flash")).stored()["tags"]
    with_trial["tags"]["trial"] = 0
    with pytest.raises(ValueError):
        JobFinished.model_validate(with_trial)


def test_one_trial_keeps_the_single_result_fields_and_adds_the_trial_ones():
    report = bench.benchmark_report([job("c1", "flash", telemetry={"costUsd": 0.3})], "run-1")
    cell = report["tasks"][0]["results"]["flash"]
    single = bench.task_result(job("c1", "flash", telemetry={"costUsd": 0.3}))
    assert {key: cell[key] for key in single} == single
    assert cell["trials"] == [{**single, "trial": 1}]
    assert (cell["passes"], cell["decided"], cell["pass_rate"]) == (1, 1, 1.0)
    assert report["trials"] == 1
    assert pair_free(report)


def pair_free(report: dict[str, Any]) -> bool:
    return report["pairs"] == []


def test_each_cell_lists_its_trials_and_arm_rates_count_trials():
    jobs = (
        trials_of("c1", "flash", [True, True, False])
        + trials_of("c2", "flash", [False, False, True])
        + trials_of("c1", "baseline", [True, True, True])
        + trials_of("c2", "baseline", [True, False])  # the third has not finished
    )
    report = bench.benchmark_report(jobs, "run-1", arms=["flash", "baseline"], trials=3)

    assert report["trials"] == 3
    results = {c["task_id"]: c["results"] for c in report["tasks"]}
    c1 = results["c1"]["flash"]
    assert [t["trial"] for t in c1["trials"]] == [1, 2, 3]
    assert [t["outcome"] for t in c1["trials"]] == ["success", "success", "failure"]
    assert c1["trials"][2]["job_id"] == "run-1-c1-flash-t3"
    assert (c1["passes"], c1["decided"]) == (2, 3)
    assert c1["pass_rate"] == pytest.approx(2 / 3)
    # The cell's own outcome is the majority; its per-job fields are in `trials`.
    assert c1["outcome"] == "success" and c1["job_id"] is None
    assert results["c2"]["flash"]["outcome"] == "failure"
    # A cell with a trial still to finish is pending, and says what it has.
    waiting = results["c2"]["baseline"]
    assert waiting["outcome"] == "pending"
    assert waiting["trials"][2]["outcome"] == "pending"
    assert (waiting["passes"], waiting["decided"], waiting["pass_rate"]) == (1, 2, 0.5)

    flash, baseline = report["summary"]["flash"], report["summary"]["baseline"]
    assert (flash["success_rate"]["successes"], flash["success_rate"]["trials"]) == (3, 6)
    assert (baseline["success_rate"]["successes"], baseline["success_rate"]["trials"]) == (4, 5)
    assert (baseline["completed"], baseline["pending"], baseline["decided"]) == (5, 1, 5)
    assert report["pending"] == 1 and report["complete"] is False
    # Two cases, however often repeated, are a small sample.
    assert flash["small_sample"] is True
    assert any("Trials of one task are not independent" in w for w in report["warnings"])


def test_pairs_use_each_cases_majority_and_count_ties():
    jobs = (
        trials_of("c1", "a", [True, True, False])  # majority pass
        + trials_of("c1", "b", [False, False, True])  # majority fail
        + trials_of("c2", "a", [True, False])  # tie (third trial excluded below)
        + [trial_job("c2", "a", 3, outcome="throttled")]
        + trials_of("c2", "b", [True, True, True])
        + trials_of("c3", "a", [True, True, True])
        + trials_of("c3", "b", [True, True, False])
    )
    report = bench.benchmark_report(jobs, "run-1", trials=3)
    counts = pair(report)
    assert {k: counts[k] for k in ("a_only", "b_only", "both", "neither", "tasks", "ties")} == {
        "a_only": 1,
        "b_only": 0,
        "both": 1,
        "neither": 0,
        "tasks": 2,
        "ties": 1,
    }
    assert counts["mcnemar_p"] == pytest.approx(1.0)
    # (2/3 - 1/3), (1/2 - 1), (1 - 2/3): the tied case still counts here.
    difference = counts["pass_rate_difference"]
    assert difference["tasks"] == 3
    assert difference["mean"] == pytest.approx((1 / 3 - 1 / 2 + 1 / 3) / 3)
    low, high = difference["interval"]
    assert -0.5 <= low <= difference["mean"] <= high <= 1 / 3
    tied = report["tasks"][1]["results"]["a"]
    assert (tied["outcome"], tied["excluded_reason"]) == ("excluded", "tied_trials")


def test_a_case_is_paired_only_when_every_trial_of_both_arms_has_finished():
    """Trial 1 alone is not the case's majority: trials 2 and 3 can reverse it."""
    whole = trials_of("c1", "a", [True, True, False], telemetry={"costUsd": 1.0})
    whole += trials_of("c1", "b", [False, False, True], telemetry={"costUsd": 2.0})
    costed = {"telemetry": {"costUsd": 1.0}}

    def report_of(extra: list[dict[str, Any]]) -> dict[str, Any]:
        return bench.benchmark_report(
            whole + extra, "run-1", arms=["a", "b"], tasks=["c1", "c2"], trials=3
        )

    complete = {"a_only": 1, "b_only": 0, "both": 0, "neither": 0, "tasks": 1, "ties": 0}

    def counts(report: dict[str, Any]) -> dict[str, int]:
        return {key: pair(report)[key] for key in complete}

    # One arm partial: a leads c2 on the only trial in, and b has finished it.
    one_partial = report_of(
        [trial_job("c2", "a", 1, **costed)] + trials_of("c2", "b", [False] * 3, **costed)
    )
    # Both partial: a won trial 1 and b lost it, with two trials each to come.
    both_partial = report_of(
        [trial_job("c2", "a", 1, **costed), trial_job("c2", "b", 1, ok=False, **costed)]
    )
    for partial in (one_partial, both_partial):
        assert counts(partial) == complete  # c2 is in none of the counts
        assert pair(partial)["pending_tasks"] == 1
        assert pair(partial)["pass_rate_difference"]["tasks"] == 1
        assert pair(partial)["pass_rate_difference"]["mean"] == pytest.approx(1 / 3)
        assert pair(partial)["cost_per_success"] == {"a": 1.5, "b": 6.0, "tasks": 1}
        assert any(
            "left out of that pair (a vs b: 1)" in w and "every trial" in w
            for w in partial["warnings"]
        )
        assert any("are still pending" in w and "provisional" in w for w in partial["warnings"])
    # The arm's own rate still counts the trial that finished.
    assert one_partial["summary"]["a"]["success_rate"]["trials"] == 4

    # All complete: c2 is paired, by its majority, as before.
    done = report_of(
        trials_of("c2", "a", [True, False, False], **costed)
        + trials_of("c2", "b", [False] * 3, **costed)
    )
    assert counts(done) == {**complete, "neither": 1, "tasks": 2}
    assert pair(done)["pending_tasks"] == 0
    assert pair(done)["pass_rate_difference"]["tasks"] == 2
    assert pair(done)["cost_per_success"]["tasks"] == 2
    assert not any("left out of that pair" in w for w in done["warnings"])


def test_the_bootstrap_interval_is_deterministic_and_needs_two_cases():
    values = [0.5, -0.25, 1.0, 0.0, 0.25, -0.5, 0.75]
    first = bench.bootstrap_mean_interval(values)
    assert first == bench.bootstrap_mean_interval(list(values))
    assert first[0] < sum(values) / len(values) < first[1]
    assert bench.bootstrap_mean_interval([]) is None
    assert bench.bootstrap_mean_interval([0.5]) is None
    assert bench.bootstrap_mean_interval([0.5, 0.5, 0.5]) == (0.5, 0.5)
    jobs = trials_of("c1", "a", [True, False, True]) + trials_of("c1", "b", [False] * 3)
    jobs += trials_of("c2", "a", [True] * 3) + trials_of("c2", "b", [True, False, False])
    one, two = (bench.benchmark_report(jobs, "run-1") for _ in range(2))
    assert pair(one)["pass_rate_difference"] == pair(two)["pass_rate_difference"]
    assert pair(one)["pass_rate_difference"]["interval"] is not None


def test_with_one_trial_the_difference_agrees_with_the_discordant_counts():
    report = bench.benchmark_report(run_of([True, True, False, False], [True, False] * 2), "run-1")
    counts = pair(report)  # a = baseline, b = flash
    assert counts["ties"] == 0
    assert counts["pass_rate_difference"]["tasks"] == counts["tasks"] == 4
    assert counts["pass_rate_difference"]["mean"] == pytest.approx(
        (counts["a_only"] - counts["b_only"]) / 4
    )


def test_a_trial_is_retried_and_duplicated_on_its_own():
    jobs = [
        trial_job("c1", "a", 1, retriedAs="other"),
        trial_job("c1", "a", 2),
        trial_job("c1", "a", 2, ok=False),
    ]
    report = bench.benchmark_report(jobs, "run-1")
    cell = report["tasks"][0]["results"]["a"]
    assert [t["outcome"] for t in cell["trials"]] == ["pending", "failure"]
    assert any("more than one current job" in w for w in report["warnings"])


def test_trials_count_toward_the_cell_cap_before_the_grid_is_built():
    arms = [f"a{i}" for i in range(bench.MAX_ARMS)]
    cases = [f"c{i}" for i in range(bench.MAX_TASKS)]
    assert len(arms) * len(cases) == bench.MAX_CELLS
    with pytest.raises(bench.BenchmarkTooLargeError) as refused:
        bench.benchmark_report([], "run-1", arms=arms, tasks=cases, trials=2)
    assert refused.value.detail["cells"] == 2 * bench.MAX_CELLS
    with pytest.raises(bench.BenchmarkTooLargeError):
        bench.benchmark_report([], "run-1", arms=["a"], tasks=["c"], trials=bench.MAX_TRIALS + 1)
    # A trial number seen on a stored job counts, as arms and cases seen do.
    with pytest.raises(bench.BenchmarkTooLargeError):
        bench.benchmark_report([trial_job("c1", "a", bench.MAX_TRIALS + 1)], "run-1")
    assert bench.benchmark_report([], "run-1", arms=arms[:8], tasks=cases, trials=2)["trials"] == 2


# --------------------------------------------------------------------------- #
# What ran each arm, and what it used (#81)
# --------------------------------------------------------------------------- #


def ran(
    case: str,
    arm: str,
    model: str,
    adapter: str,
    *,
    usage: dict[str, Any] | None = None,
    effort: str | None = "high",
    **kwargs: Any,
) -> dict[str, Any]:
    """A job whose credited step ran ``model`` on ``adapter`` and used ``usage``."""
    step = {"kind": "implement", "agent": arm, "adapter": adapter, "model": model}
    step |= {"effort": effort} if effort else {}
    step |= {"usage": usage} if usage is not None else {}
    return job(case, arm, steps=[step], **kwargs)


def test_cached_input_tokens_are_ingested_under_either_name():
    for name in ("cachedInputTokens", "cacheReadTokens"):
        event = bench_detail("c1", "a", steps=[{"kind": "implement", "usage": {name: 7}}])
        stored = JobFinished.model_validate(event).stored()
        assert stored["steps"][0]["usage"] == {"cached_input_tokens": 7}
    assert "cached_input_tokens" not in JobFinished.model_validate(detail()).stored()["telemetry"]


def test_each_arm_names_what_ran_it_and_its_model_family():
    jobs = [
        ran("c1", "flash", "mistral-medium-2508", "vibe"),
        ran("c2", "flash", "mistral-medium-2508", "vibe"),
        ran("c1", "baseline", "us.anthropic.claude-opus-4", "claude", effort=None),
        ran("c2", "baseline", "claude-sonnet-4", "claude", effort=None),
    ]
    report = bench.benchmark_report(jobs, "run-1", arms=["flash", "baseline", "later"])
    flash, baseline = report["summary"]["flash"], report["summary"]["baseline"]
    assert {k: flash[k] for k in ("agent", "adapter", "model", "effort", "model_family")} == {
        "agent": "flash",
        "adapter": "vibe",
        "model": "mistral-medium-2508",
        "effort": "high",
        "model_family": "mistral",
    }
    # Two models of one family: no single model, still one family.
    assert baseline["model"] is None and baseline["model_family"] == "claude"
    assert baseline["mixed"]["model"] == ["claude-sonnet-4", "us.anthropic.claude-opus-4"]
    assert baseline["effort"] is None and baseline["unreported"] == {"effort": 2}
    later = report["summary"]["later"]
    assert later["model"] is None and later["model_family"] is None
    assert any(
        "different adapters (flash: vibe; baseline: claude)" in w and "harness" in w
        for w in report["warnings"]
    )


def test_one_adapter_is_not_warned_about_and_a_silent_job_has_no_family():
    jobs = [ran("c1", "a", "gpt-5", "codex"), ran("c1", "b", "gpt-5-mini", "codex")]
    jobs.append(job("c2", "b", steps=[]))
    report = bench.benchmark_report(jobs, "run-1")
    assert not any("different adapters" in w for w in report["warnings"])
    assert report["summary"]["a"]["model_family"] == "gpt"
    # One of b's jobs named no model: it is not assumed to be its arm-mate's.
    assert report["summary"]["b"]["model_family"] is None
    assert set(report["families"]) == {"gpt", "unknown"}


def test_tool_errors_tokens_cost_and_duration_percentiles():
    def used(case, calls, errors, tokens, cost, ms, **kwargs):
        usage = {
            "toolCalls": calls,
            "toolErrors": errors,
            "inputTokens": tokens,
            "outputTokens": 100,
            "costUsd": cost / 2,
        }
        usage |= kwargs
        telemetry = {"costUsd": cost, "durationMs": ms}
        return ran("c" + case, "a", "model-a", "claude", usage=usage, telemetry=telemetry)

    jobs = [
        used("1", 40, 2, 1000, 1.0, 1000, cachedInputTokens=600),
        used("2", 60, 8, 3000, 3.0, 2000),
        ran(
            "c3",
            "a",
            "model-a",
            "claude",
            usage={"toolCalls": 5},
            telemetry={},
            durationSeconds=None,
        ),
        # Not decided: none of its usage counts.
        ran(
            "c4",
            "a",
            "model-a",
            "claude",
            usage={"toolCalls": 1, "toolErrors": 1},
            outcome="throttled",
        ),
    ]
    for ms in (3000, 4000, 5000):
        jobs.append(ran(f"d{ms}", "a", "model-a", "claude", telemetry={"durationMs": ms}))
    a = bench.benchmark_report(jobs, "run-1")["summary"]["a"]
    assert a["tool_call_count"] == 105 and a["tool_error_count"] == 10
    # c3 reported calls but no error count: it is in neither side of the rate.
    assert a["tool_error_rate"] == {"rate": 0.1, "tool_errors": 10, "tool_calls": 100, "jobs": 2}
    assert a["mean_input_tokens"] == pytest.approx(2000)
    assert a["mean_output_tokens"] == pytest.approx(100)
    assert a["mean_cached_input_tokens"] == pytest.approx(600)
    assert a["mean_cost_usd"] == pytest.approx(2.0)  # the whole job
    assert a["mean_step_cost_usd"] == pytest.approx(1.0)  # the credited step
    assert a["duration_ms_p50"] == pytest.approx(3000)
    assert a["duration_ms_p90"] == pytest.approx(4600)
    assert a["median_duration_ms"] == pytest.approx(3000)


def test_an_arm_that_reported_no_usage_has_nulls_not_zeros():
    a = bench.benchmark_report([job("c1", "a", telemetry={}, durationSeconds=None)], "run-1")[
        "summary"
    ]["a"]
    assert a["tool_call_count"] is None and a["tool_error_count"] is None
    assert a["tool_error_rate"] == {"rate": None, "tool_errors": 0, "tool_calls": 0, "jobs": 0}
    for key in ("mean_input_tokens", "mean_cached_input_tokens", "mean_cost_usd"):
        assert a[key] is None
    assert a["duration_ms_p50"] is None and a["duration_ms_p90"] is None
    assert bench._percentile([7.0], 0.9) == 7.0


def test_success_and_merge_readiness_by_input_size():
    def sized(case, tokens, ok, verdict=None):
        return ran(
            case,
            "a",
            "model-a",
            "claude",
            usage=None if tokens is None else {"inputTokens": tokens},
            ok=ok,
            loop={"verdict": verdict} if verdict else {},
        )

    jobs = [
        sized("c1", 49_999, True, "ready-to-merge"),
        sized("c2", 50_000, True, "changes-requested"),
        sized("c3", 200_000, False),
        sized("c4", 200_001, False),
        sized("c5", 900_000, True, "ready-to-merge"),
        sized("c6", None, True),
    ]
    size = bench.benchmark_report(jobs, "run-1")["summary"]["a"]["input_size"]
    assert size["unreported"] == 1
    assert [b["bucket"] for b in size["buckets"]] == ["<50k", "50-200k", ">200k"]
    small, middle, large = size["buckets"]
    assert small["jobs"] == 1 and small["success_rate"]["rate"] == 1.0
    assert (middle["jobs"], middle["success_rate"]["successes"]) == (2, 1)
    assert (
        middle["merge_ready_rate"]["successes"],
        middle["merge_ready_rate"]["trials"],
    ) == (0, 2)
    assert (large["jobs"], large["success_rate"]["successes"]) == (2, 1)
    assert (large["merge_ready_rate"]["successes"], large["merge_ready_rate"]["trials"]) == (1, 2)
    empty = bench.benchmark_report([job("c1", "b", steps=[])], "run-1")["summary"]["b"]
    assert [b["success_rate"] for b in empty["input_size"]["buckets"]] == [None] * 3


def test_families_roll_arms_up_and_count_a_case_once():
    jobs = []
    for i in range(12):
        jobs.append(ran(f"c{i}", "small", "mistral-small", "vibe", ok=i < 6))
        jobs.append(ran(f"c{i}", "large", "mistral-large", "vibe", ok=True))
        jobs.append(ran(f"c{i}", "opus", "claude-opus-4", "claude", ok=i < 9))
    report = bench.benchmark_report(jobs, "run-1", arms=["small", "large", "opus", "later"])
    families = report["families"]
    assert list(families) == ["mistral", "claude", "unknown"]
    mistral = families["mistral"]
    assert mistral["arms"] == ["small", "large"]
    assert (mistral["success_rate"]["successes"], mistral["success_rate"]["trials"]) == (18, 24)
    assert mistral["model_family"] == "mistral" and mistral["model"] is None
    assert mistral["adapter"] == "vibe"
    # 24 jobs over 12 cases: still a small sample.
    assert mistral["decided"] == 24 and mistral["small_sample"] is True
    assert families["claude"]["success_rate"]["successes"] == 9
    assert families["unknown"]["arms"] == ["later"] and families["unknown"]["pending"] == 12
    assert families["claude"]["success_rate"] == report["summary"]["opus"]["success_rate"]


# --------------------------------------------------------------------------- #
# Listing benchmarks
# --------------------------------------------------------------------------- #

MET = {"acceptance": {"total": 3, "met": 3}}
UNMET = {"acceptance": {"total": 3, "met": 2}}


def test_runs_list_their_trials():
    runs = bench.list_runs(trials_of("c1", "flash", [True, False, True]))
    assert runs[0]["trials"] == 3 and runs[0]["jobs"] == 3


def test_runs_are_listed_newest_first():
    jobs = [
        job("c1", "flash", finishedAt="2026-11-20T00:00:00Z"),
        job("c2", "baseline", finishedAt="2026-11-21T00:00:00Z"),
        job("c1", "flash", run="run-2", finishedAt="2026-11-22T00:00:00Z"),
        job("c1", "flash", tags=None, jobId="real-work"),
    ]
    runs = bench.list_runs(jobs)
    assert [r["benchmark_id"] for r in runs] == ["run-2", "run-1"]
    assert runs[1] == {
        "benchmark_id": "run-1",
        "arms": ["baseline", "flash"],
        "task_count": 2,
        "trials": 1,
        "jobs": 2,
        "first_finished_at": "2026-11-20T00:00:00+00:00",
        "last_finished_at": "2026-11-21T00:00:00+00:00",
    }


# --------------------------------------------------------------------------- #
# The API
# --------------------------------------------------------------------------- #

WINDOW = {"since": "2026-11-01T00:00:00Z", "until": "2026-11-30T00:00:00Z"}


@pytest.fixture
def table() -> FakeTable:
    return FakeTable()


@pytest.fixture
async def client(table) -> AsyncIterator[httpx.AsyncClient]:
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(agent_jobs.router, prefix="/api/v1")
    application.dependency_overrides[agent_jobs.get_agent_job_store] = lambda: AgentJobStore(table)
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


def seed(table: FakeTable, case: str, arm: str, **kwargs: Any) -> None:
    event = JobFinished.model_validate(bench_detail(case, arm, **kwargs))
    AgentJobStore(table).put(event, received_at=RECEIVED)


async def test_the_api_reports_a_run_with_some_cases_still_pending(client, table):
    seed(table, "c1", "flash", loop={"verdict": "ready-to-merge"})
    seed(table, "c1", "baseline", ok=False)
    seed(table, "c2", "flash")

    response = await client.get(
        "/api/v1/agent-jobs/benchmarks/run-1",
        params={**WINDOW, "arm": ["flash", "baseline"], "task": ["c1", "c2", "c3"]},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["benchmark_id"] == "run-1" and body["basis"] == "paired"
    assert body["arms"] == ["flash", "baseline"]
    assert body["pending"] == 3 and body["complete"] is False
    results = {c["task_id"]: c["results"] for c in body["tasks"]}
    assert results["c2"]["baseline"]["outcome"] == "pending"
    assert results["c1"]["flash"]["verdict"] == "ready-to-merge"
    assert body["window"]["since"] == "2026-11-01T00:00:00+00:00"
    assert body["truncated"] is False

    # Once every case/arm has finished, the run is complete.
    seed(table, "c2", "baseline")
    seed(table, "c3", "flash")
    seed(table, "c3", "baseline")
    done = (
        await client.get(
            "/api/v1/agent-jobs/benchmarks/run-1",
            params={**WINDOW, "arm": ["flash", "baseline"], "task": ["c1", "c2", "c3"]},
        )
    ).json()
    assert done["complete"] is True and done["pending"] == 0


async def test_the_api_takes_the_trials_the_run_dispatched(client, table):
    for trial in (1, 2):
        seed(
            table,
            "c1",
            "flash",
            jobId=f"run-1-c1-flash-t{trial}",
            tags={"benchmarkId": "run-1", "taskId": "c1", "team": "flash", "trial": trial},
        )
    path = "/api/v1/agent-jobs/benchmarks/run-1"
    body = (await client.get(path, params={**WINDOW, "trials": 3})).json()
    assert body["trials"] == 3 and body["pending"] == 1 and body["complete"] is False
    cell = body["tasks"][0]["results"]["flash"]
    assert [t["outcome"] for t in cell["trials"]] == ["success", "success", "pending"]
    assert cell["outcome"] == "pending" and cell["passes"] == 2
    # Without it, the report knows the trials some job has reported.
    seen = (await client.get(path, params=WINDOW)).json()
    assert seen["trials"] == 2 and seen["complete"] is True
    for bad in (0, bench.MAX_TRIALS + 1):
        assert (await client.get(path, params={**WINDOW, "trials": bad})).status_code == 422


async def test_the_api_lists_runs_and_404s_an_unknown_one(client, table):
    seed(table, "c1", "flash")
    seed(table, "c1", "baseline", stack="updraft-staging")

    listing = (await client.get("/api/v1/agent-jobs/benchmarks", params=WINDOW)).json()
    assert [r["benchmark_id"] for r in listing["items"]] == ["run-1"]
    assert listing["items"][0]["arms"] == ["baseline", "flash"]
    staged = await client.get(
        "/api/v1/agent-jobs/benchmarks", params={**WINDOW, "stack": "updraft-prod"}
    )
    assert staged.json()["items"][0]["arms"] == ["flash"]

    missing = await client.get("/api/v1/agent-jobs/benchmarks/nope", params=WINDOW)
    assert missing.status_code == 404
    # A run the caller describes is all pending before any job lands, not a 404.
    described = await client.get(
        "/api/v1/agent-jobs/benchmarks/nope", params={**WINDOW, "arm": "a", "task": "c1"}
    )
    assert described.status_code == 200 and described.json()["pending"] == 1
    backwards = await client.get(
        "/api/v1/agent-jobs/benchmarks/run-1",
        params={"since": WINDOW["until"], "until": WINDOW["since"]},
    )
    assert backwards.status_code == 400
    bad_id = await client.get(
        "/api/v1/agent-jobs/benchmarks/run-1", params={**WINDOW, "arm": "../x", "task": "c1"}
    )
    assert bad_id.status_code == 400
    assert bad_id.json()["error"]["code"] == "invalid_benchmark_id"
    too_big = await client.get(
        "/api/v1/agent-jobs/benchmarks/run-1",
        params={**WINDOW, "arm": "a", "task": [f"c{i}" for i in range(bench.MAX_TASKS + 1)]},
    )
    assert too_big.status_code == 400
    assert too_big.json()["error"]["code"] == "benchmark_too_large"
    # The benchmark routes do not shadow, and are not shadowed by, a job's own route.
    assert (await client.get("/api/v1/agent-jobs/updraft-prod%23run-1-c1-flash")).status_code == 200


# --------------------------------------------------------------------------- #
# Difficulty tiers
# --------------------------------------------------------------------------- #


def tiered(
    case: str,
    arm: str,
    tier: str | None,
    *,
    ok: bool,
    cost: float | None,
    graded: bool = True,
) -> dict[str, Any]:
    """A benchmark job at an assessed tier, graded by its review verdict and CI.

    ``cost`` is the arm's own (implement) step's; ``None`` leaves it unreported.
    ``graded=False`` leaves out the verdict, so merge readiness is unknown.
    """
    routing: dict[str, Any] = {"source": "fixed", "pool": "benchmark"}
    if tier:
        routing |= {"assessedTier": tier, "assessedBy": "heuristic"}
    usage = {"costUsd": cost} if cost is not None else {}
    steps = [
        {
            "kind": "implement",
            "agent": arm,
            "adapter": "claude",
            "model": f"m-{arm}",
            "usage": usage,
        },
        REVIEW_STEP,
    ]
    extra: dict[str, Any] = {}
    if graded:
        extra["loop"] = {"rounds": 1, "verdict": "ready-to-merge" if ok else "changes-requested"}
        extra["quality"] = {"tests": {"passed": 10, "failed": 0 if ok else 1, "total": 10}}
    return job(
        case,
        arm,
        ok=ok,
        routing=routing,
        steps=steps,
        telemetry={"costUsd": (cost or 0) + 0.05},
        **extra,
    )


def tier_run(n: int = 20, **kwargs: Any) -> list[dict[str, Any]]:
    """``routine`` cases both arms pass; ``complex`` ones only the dear arm does.

    ``cheap``'s own step costs 0.10 a job and ``dear``'s 1.00.
    """
    jobs = []
    for i in range(n):
        jobs += [
            tiered(f"r{i}", "cheap", "routine", ok=True, cost=0.1, **kwargs),
            tiered(f"r{i}", "dear", "routine", ok=True, cost=1.0, **kwargs),
            tiered(f"x{i}", "cheap", "complex", ok=i % 4 == 0, cost=0.1, **kwargs),
            tiered(f"x{i}", "dear", "complex", ok=True, cost=1.0, **kwargs),
        ]
    return jobs


def recommendation(jobs, tier, **kwargs):
    return bench.benchmark_report(jobs, "run-1", **kwargs)["tiers"][tier]["recommendation"]


def test_the_assessed_tier_is_stored():
    stored = JobFinished.model_validate(
        detail(routing={"source": "fixed", "assessedTier": "complex", "assessedBy": "label"})
    ).stored()
    assert stored["routing"]["assessed_tier"] == "complex"
    assert stored["routing"]["assessed_by"] == "label"


def test_each_case_takes_its_jobs_tier_and_each_tier_reports_its_arms():
    report = bench.benchmark_report(tier_run(), "run-1")

    tiers = {case["task_id"]: case["tier"] for case in report["tasks"]}
    assert tiers["r0"] == "routine" and tiers["x0"] == "complex"
    assert list(report["tiers"]) == ["routine", "complex"]
    routine, complex_ = report["tiers"]["routine"], report["tiers"]["complex"]
    assert routine["tasks"] == complex_["tasks"] == 20
    assert routine["arms"]["cheap"]["merge_ready_rate"]["rate"] == 1.0
    assert complex_["arms"]["cheap"]["merge_ready_rate"]["rate"] == 0.25
    assert complex_["arms"]["dear"]["merge_ready_rate"]["rate"] == 1.0
    # The whole-run summary is unchanged by the breakdown.
    assert report["summary"]["cheap"]["success_rate"]["trials"] == 40


def test_a_tier_routes_to_the_cheapest_noninferior_arm():
    # Two arms: both ordered pairs, so .025 one-sided; 0 of 72 is the least under 5 points.
    routine = recommendation(tier_run(n=72), "routine", arms=["dear", "cheap"])
    assert routine["best"] == "dear"  # tied rates: the first listed
    assert routine["arm"] == "cheap"
    assert routine["basis"] == "cheapest_noninferior"
    assert routine["candidates"] == ["dear", "cheap"]
    assert routine["cost_usd"] == pytest.approx(0.1)  # its own step, not the job
    assert routine["model"] == "m-cheap"
    assert routine["shortfall_bounds"]["cheap"] <= bench.NONINFERIORITY_MARGIN
    assert routine["issues"] == []

    complex_ = recommendation(tier_run(n=72), "complex")
    assert complex_["best"] == "dear"
    assert complex_["arm"] == "dear"
    assert complex_["basis"] == "best_none_noninferior"
    assert complex_["candidates"] == ["dear"]


def test_twenty_identical_cases_cannot_certify_a_five_point_margin():
    # Never failing where the best passed, in 20 cases, still leaves a 10% shortfall
    # 12% likely (.9 ** 20): the exact bound is far from zero (16.8 points at .025).
    routine = recommendation(tier_run(), "routine", arms=["dear", "cheap"])
    assert routine["arm"] == "dear"
    assert routine["basis"] == "best_none_noninferior"
    assert routine["shortfall_bounds"]["cheap"] == pytest.approx(0.1684, abs=1e-4)
    # 71 cases are one too few.
    short = recommendation(tier_run(n=71), "routine", arms=["dear", "cheap"])
    assert short["basis"] == "best_none_noninferior"


def test_repeated_trials_take_hoeffding_even_when_every_shortfall_is_whole():
    jobs = []
    for i in range(72):
        for trial in (1, 2):
            for arm, cost in (("dear", 1.0), ("cheap", 0.1)):
                item = tiered(f"r{i}", arm, "routine", ok=True, cost=cost)
                item["tags"]["trial"] = trial
                item["job_id"] += f"-t{trial}"
                jobs.append(item)
    routine = recommendation(jobs, "routine", arms=["dear", "cheap"], trials=2)
    # All shortfalls are 0, but two trials a case could split: no exact binomial bound.
    assert routine["shortfall_bounds"]["cheap"] == pytest.approx((math.log(40) / 144) ** 0.5)
    assert routine["basis"] == "best_none_noninferior"


@pytest.mark.parametrize(
    ("successes", "n", "alpha", "bound"),
    [
        (0, 20, 0.05, 0.13911),
        (0, 59, 0.05, 0.04951),
        (0, 58, 0.05, 0.05034),
        (4, 20, 0.05, 0.40103),
    ],
)
def test_the_binomial_upper_bound_is_clopper_pearson(successes, n, alpha, bound):
    assert bench.binomial_upper_bound(successes, n, alpha) == pytest.approx(bound, abs=1e-4)
    assert bench.binomial_upper_bound(n, n, alpha) == 1.0


def test_split_trials_take_the_hoeffding_bound():
    def cell(*passes):
        jobs = [tiered("c", "x", None, ok=ok, cost=1) for ok in passes]
        return [(bench.task_result(item), item) for item in jobs]

    rows = [{"best": cell(True, True), "arm": cell(True, False)}] + [
        {"best": cell(True, True), "arm": cell(True, True)} for _ in range(99)
    ]
    found = bench.shortfall_bound("best", "arm", "merge_ready", rows, 0.05)
    assert found is not None
    bound, n = found
    assert n == 100
    assert bound == pytest.approx(0.005 + (math.log(20) / 200) ** 0.5)
    # The arm's own better cases are not netted off.
    rows[1] = {"best": cell(False, False), "arm": cell(True, True)}
    assert bench.shortfall_bound("best", "arm", "merge_ready", rows, 0.05)[0] == bound


def test_an_arm_twenty_points_worse_never_routes_however_cheap():
    # 20 cases, 4 the best alone passes: exact McNemar p = .125, so equality is
    # not rejected -- but that is no evidence the loss is acceptable.
    jobs = []
    for i in range(20):
        jobs += [
            tiered(f"r{i}", "dear", "routine", ok=True, cost=1.0),
            tiered(f"r{i}", "cheap", "routine", ok=i >= 4, cost=0.01),
        ]
    routine = recommendation(jobs, "routine")
    assert bench.mcnemar_exact(4, 0) == pytest.approx(0.125)
    assert routine["arm"] == "dear"
    assert routine["basis"] == "best_none_noninferior"
    assert routine["shortfall_bounds"]["cheap"] > bench.NONINFERIORITY_MARGIN


def test_a_tier_routes_on_merge_readiness_not_success():
    # The cheap arm succeeds on every task but leaves a quarter of them not merge-ready.
    jobs = tier_run(n=72)
    for item in jobs:
        tags = item["tags"]
        task = tags["task_id"]
        if tags["team"] == "cheap" and task.startswith("r") and int(task[1:]) % 4 == 0:
            item["loop"]["verdict"] = "changes-requested"
    routine = recommendation(jobs, "routine", arms=["dear", "cheap"])
    assert routine["arm"] == "dear" and routine["basis"] == "best_none_noninferior"
    assert routine["shortfall_bounds"]["cheap"] > bench.NONINFERIORITY_MARGIN


def test_too_few_cases_in_a_tier_never_route_a_cheaper_arm():
    routine = recommendation(tier_run(n=5), "routine", arms=["dear", "cheap"])
    assert routine["arm"] == routine["best"] == "dear"
    assert routine["basis"] == "best_too_few_cases"
    assert routine["candidates"] == ["dear"]


def test_a_partly_priced_arm_is_not_priced_on_the_steps_that_reported():
    jobs = tier_run(n=72)
    # The cheap arm reports its step cost on one routine job of 72.
    for item in jobs:
        if item["tags"]["team"] == "cheap" and item["tags"]["task_id"] != "r0":
            item["steps"][0]["usage"] = {}
    routine = recommendation(jobs, "routine", arms=["dear", "cheap"])
    assert routine["candidates"] == ["dear", "cheap"]
    assert routine["arm"] == "dear"
    assert routine["basis"] == "best_unpriced"
    assert (
        bench._step_cost([[({"outcome": "success"}, jobs[0])], [({"outcome": "success"}, jobs[4])]])
        is None
    )


@pytest.mark.parametrize(
    "spoil",
    [
        "no_review",
        "unknown_readiness",
        "no_reviewer",
        "mixed_reviewers",
        "pending",
        "duplicate",
    ],
)
def test_a_tier_without_grading_integrity_is_descriptive_only(spoil):
    jobs = tier_run(graded=spoil != "no_review")
    trials = None
    if spoil == "unknown_readiness":
        jobs[0]["loop"]["verdict"] = None
    elif spoil == "no_reviewer":
        jobs[0]["steps"].pop()
    elif spoil == "mixed_reviewers":
        jobs[0]["steps"][-1] = {**REVIEW_STEP, "model": "another-reviewer"}
    elif spoil == "pending":
        trials = 2  # a second trial of every case was never dispatched
    elif spoil == "duplicate":
        twin = dict(jobs[0], job_id="twin")
        jobs.append(twin)

    routine = recommendation(jobs, "routine", trials=trials)
    assert routine["basis"] == "descriptive_only"
    assert routine["arm"] is None
    assert routine["issues"]
    # The rates are still reported.
    report = bench.benchmark_report(jobs, "run-1", trials=trials)
    assert report["tiers"]["routine"]["arms"]["cheap"]["success_rate"]["trials"] == 20


def test_cases_without_a_tier_are_in_none_and_warned_of():
    jobs = [
        tiered("a", "cheap", None, ok=True, cost=0.1),
        tiered("a", "dear", None, ok=True, cost=1),
    ]
    report = bench.benchmark_report(jobs, "run-1")
    assert report["tiers"] == {}
    assert report["tasks"][0]["tier"] is None
    assert any("difficulty tier" in w for w in report["warnings"])

    jobs.append(tiered("b", "cheap", "routine", ok=True, cost=0.1))
    report = bench.benchmark_report(jobs, "run-1")
    assert any("1 task(s) have no difficulty tier" in w for w in report["warnings"])


def test_jobs_of_one_case_that_disagree_take_the_most_common_tier_and_are_warned_of():
    jobs = [
        tiered("a", "cheap", "routine", ok=True, cost=0.1),
        tiered("a", "dear", "complex", ok=True, cost=1),
        tiered("a", "mid", "complex", ok=True, cost=0.5),
    ]
    report = bench.benchmark_report(jobs, "run-1")
    assert report["tasks"][0]["tier"] == "complex"
    assert any("different tiers" in w for w in report["warnings"])
    # Of two as common, the harder.
    assert bench.task_tier({"p": [({}, jobs[0])], "q": [({}, jobs[1])]}) == ("complex", True)


# --------------------------------------------------------------------------- #
# What the app's Benchmarks tab reads
# --------------------------------------------------------------------------- #


def test_an_arm_reports_how_many_jobs_priced_its_own_step():
    jobs = [tiered(f"c{i}", "x", None, ok=True, cost=1.0 if i else None) for i in range(4)]
    summary = bench.benchmark_report(jobs, "run-1")["summary"]["x"]
    assert summary["step_cost_coverage"] == {"costed": 3, "jobs": 4}
    assert summary["mean_step_cost_usd"] == pytest.approx(1.0)


# --------------------------------------------------------------------------- #
# What ran: comparability after the run
# --------------------------------------------------------------------------- #


def test_arms_of_a_task_are_comparable_when_base_and_issue_match():
    other_base = {"baseSha": "c" * 40}
    jobs = [
        job("t1", "a"),
        job("t1", "b"),
        job("t2", "a"),
        job("t2", "b", ok=False, ran=other_base),
        job("t3", "a", ran={"baseSha": None}),
        job("t3", "b"),
    ]
    report = bench.benchmark_report(jobs, "run-1", tasks=["t1", "t2", "t3", "t4"])
    ran_of = {t["task_id"]: t["ran"] for t in report["tasks"]}
    assert ran_of["t1"]["status"] == "comparable"
    assert ran_of["t1"]["base_sha"] == BASE_SHA and ran_of["t1"]["issue_fingerprint"] == ISSUE
    assert ran_of["t2"]["status"] == "differs"
    assert ran_of["t2"]["base_shas"] == sorted([BASE_SHA, "c" * 40])
    assert ran_of["t3"]["status"] == "unreported"
    assert ran_of["t4"]["status"] == "pending"
    assert report["comparable_tasks"] == 1
    # Only the comparable task is paired: t2's discordant pair is left out.
    success = pair(report)
    assert (success["a_only"], success["b_only"], success["tasks"]) == (0, 0, 1)
    assert any("t2" in w for w in report["warnings"])


def test_a_job_of_the_older_per_agent_dispatch_is_read_by_its_arm():
    old = job("t1", "a", tags={"benchmarkId": "run-1", "taskId": "t1", "arm": "a"})
    new = job("t1", "b")
    report = bench.benchmark_report([old, new], "run-1")
    assert report["arms"] == ["a", "b"]
    assert bench.arm_of(old) == "a" and bench.arm_of(new) == "b"


def test_ci_and_merge_readiness_come_from_the_event():
    tests_failed = {"tests": {"passed": 9, "failed": 1}}
    ready = {"verdict": "ready-to-merge"}
    assert bench.ci_passed(job("t", "a", quality=tests_failed)) is False
    assert bench.ci_passed(job("t", "a", quality={"checks": {"errors": 2}})) is False
    assert bench.ci_passed(job("t", "a", verificationPassed=False, quality={})) is False
    assert bench.ci_passed(job("t", "a", quality=QUALITY)) is True

    def readiness(**kwargs):
        return bench.task_result(job("t", "a", **kwargs))["merge_ready"]

    assert readiness(quality=QUALITY, loop=ready) is False  # 4 of 5 acceptance criteria met
    met = {**QUALITY, "acceptance": {"total": 5, "met": 5}}
    assert readiness(quality=met, loop=ready) is True
    assert readiness(quality=met, loop={"verdict": "changes-requested"}) is False
    assert readiness(quality={**met, "findings": {"blocker": 1}}, loop=ready) is False
    assert readiness(quality=tests_failed, loop=ready) is False
    assert readiness(ok=False, quality=met, loop=ready) is False
    assert readiness(quality=met, loop={}) is None  # no verdict: unknown


def test_the_headline_is_merge_readiness_once_any_job_reports_it():
    plain = bench.benchmark_report([job("t1", "a"), job("t1", "b")], "run-1")
    assert plain["primary_metric"] == "success_rate"
    assert plain["ranking_eligible"] is False
    assert any("review verdict" in issue for issue in plain["grading_issues"])
    graded = bench.benchmark_report(tier_run(), "run-1")
    assert graded["primary_metric"] == "merge_ready_rate"
    assert graded["grading_issues"] == []
    assert {p["metric"] for p in graded["pairs"]} == {"success", "merge_ready"}


def test_each_arm_names_its_reviewer_and_a_second_reviewer_is_an_issue():
    jobs = tier_run(n=2)
    jobs[0]["steps"][-1] = {**REVIEW_STEP, "model": "gpt-x"}
    report = bench.benchmark_report(jobs, "run-1")
    assert "Reviewer varies within the benchmark." in report["grading_issues"]
    assert bench.reviewer_label({"agent": "rev", "model": "gpt-x"}) == "rev (gpt-x)"
    assert bench.reviewer_label("rev") == "rev"
    assert bench.reviewer_label(None) is None
    # A job reviewed in two rounds by two reviewers names both.
    twice = job("t", "a", steps=[REVIEW_STEP, {**REVIEW_STEP, "agent": "other", "model": "m"}])
    assert bench.job_reviewer(twice) == "other (m) + rev (reviewer-x)"
    assert bench.job_reviewer(job("t", "a", steps=[])) is None


def test_two_benchmarks_compare_when_tasks_bases_issues_and_reviewer_match():
    first = bench.benchmark_report(
        [job(t, arm, run="one") for t in ("t1", "t2") for arm in ("a", "b")], "one"
    )
    second = bench.benchmark_report([job("t1", "a", run="two"), job("t2", "a", run="two")], "two")
    assert first["tasks"][0]["ran"]["status"] == "comparable"
    verdict = bench.comparability([first, second])
    assert verdict["comparable"] is True and verdict["reasons"] == []
    assert verdict["benchmarks"][0]["tasks"]["t1"] == [BASE_SHA, ISSUE]
    assert verdict["benchmarks"][0]["reviewer"] == REVIEWER

    moved = bench.benchmark_report(
        [
            job("t1", "a", run="three", ran={"issueFingerprint": "e" * 16}),
            job("t2", "a", run="three"),
        ],
        "three",
    )
    assert any("t1" in r for r in bench.comparability([first, moved])["reasons"])
    reviewed = bench.benchmark_report(
        [job(t, "a", run="four", steps=[{**REVIEW_STEP, "agent": "other"}]) for t in ("t1", "t2")],
        "four",
    )
    assert any(
        "different reviewers" in r for r in bench.comparability([first, reviewed])["reasons"]
    )
    fewer = bench.benchmark_report([job("t1", "a", run="five")], "five")
    assert (
        "The benchmarks do not cover the same tasks."
        in bench.comparability([first, fewer])["reasons"]
    )
    assert bench.comparability([first])["comparable"] is False


async def test_the_api_compares_benchmarks(client, table):
    recent = datetime.now(UTC).isoformat()
    for run in ("one", "two"):
        seed(table, "t1", "a", run=run, finishedAt=recent)
    body = (
        await client.get(
            "/api/v1/agent-jobs/benchmark-comparison", params={"benchmark": ["one", "two"]}
        )
    ).json()
    assert body["comparable"] is True
    assert [b["benchmark_id"] for b in body["benchmarks"]] == ["one", "two"]
    one = await client.get("/api/v1/agent-jobs/benchmark-comparison", params={"benchmark": "one"})
    assert one.status_code == 400


def test_cell_measurements_and_hidden_outcome():
    j = job(
        "task",
        "arm",
        ok=False,
        steps=[
            {"kind": "implement", "adapter": "claude", "usage": {"toolCalls": 0, "toolErrors": 0}}
        ],
        loop={"reviews": 2, "rounds": 3},
        pr={"headSha": BASE_SHA, "filesChanged": 4, "additions": 5, "deletions": 0},
        queueWaitSeconds=2,
        runSeconds=10,
        quality=QUALITY,
    )
    j["grade"] = {"hidden_tests": {"status": "passed", "head_sha": BASE_SHA}}
    result = bench.task_result(j)
    assert result["outcome"] == "success"
    values = {
        "tool_call_count": 0,
        "tool_error_count": 0,
        "review_cycles": 2,
        "loop_rounds": 3,
        "files_changed": 4,
        "additions": 5,
        "deletions": 0,
        "queue_wait_seconds": 2,
        "run_seconds": 10,
    }
    for key, value in values.items():
        assert result[key] == value
        assert bench.task_result({})[key] is None
        assert bench.task_result(None)[key] is None
    assert result["acceptance_met"] is False
    assert bench.task_result(j, "different")["outcome"] == "failure"
    j["grade"]["hidden_tests"]["status"] = "failed"
    assert (
        bench.task_result({**job("task", "arm"), "pr": j["pr"], "grade": j["grade"]})["outcome"]
        == "failure"
    )


def test_three_trial_outcome_and_stale_pass():
    jobs = trials_of("task", "arm", [False, False, True], pr={"headSha": BASE_SHA})
    for j, status in zip(jobs, ("passed", "passed", "failed"), strict=True):
        j["grade"] = {"hidden_tests": {"status": status, "head_sha": BASE_SHA, "validation": "v5"}}
    report = bench.benchmark_report(jobs, "run-1", trials=3)
    cell = report["tasks"][0]["results"]["arm"]
    assert cell["outcome"] == "success"
    assert [r["outcome"] for r in cell["trials"]] == ["success", "success", "failure"]
    assert report["summary"]["arm"]["success_rate"]["rate"] == pytest.approx(2 / 3)
    for definition in ({"validated": False}, {"tests_digest": "changed"}):
        result = bench.task_result(jobs[0], "v5", definition=definition)
        assert result["outcome"] == "failure" and result["hidden_tests_passed"] is None


def test_updraft_job_finished_contract():
    # JSON.stringify(jobFinishedDetail(...)) from software-factory-cli #270,
    # a2802c489ffd, cloud/server/src/jobs/job-finished-event.ts. Both publication
    # and team-runs/job-status.ts use this builder.
    fixture = Path(__file__).parent / "fixtures" / "updraft-job-finished.json"
    event = JobFinished.model_validate_json(fixture.read_bytes())
    stored = record_of(build_item(event, received_at=RECEIVED))
    report = bench.benchmark_report([stored], "run-1")
    result = report["tasks"][0]["results"]["kiro"]
    summary = report["summary"]["kiro"]
    assert stored["telemetry"]["tool_calls"] == 4
    for row in (result, summary):
        assert row["tool_call_count"] is None and row["tool_error_count"] is None
    assert summary["tool_error_rate"]["jobs"] == 0
    assert (result["files_changed"], result["additions"], result["deletions"]) == (2, 8, 0)
    assert (result["queue_wait_seconds"], result["run_seconds"]) == (3600, 120)
    event.steps[-1].change = None
    event.finished_at = None
    missing = bench.task_result(record_of(build_item(event, received_at=RECEIVED)))
    assert missing["files_changed"] is None and missing["queue_wait_seconds"] is None


@pytest.mark.parametrize(
    ("step", "calls", "errors"),
    [
        ({"adapter": "vibe", "usage": {"toolCalls": 0, "toolErrors": 0}}, None, None),
        (
            {"adapter": "kiro", "measuredTools": True, "usage": {"toolCalls": 0, "toolErrors": 0}},
            0,
            0,
        ),
        ({"adapter": "codex", "usage": {"toolCalls": 3}}, 3, None),
        ({"adapter": "claude", "usage": {"toolErrors": 0}}, None, 0),
    ],
)
def test_only_measured_primary_tool_counts(step, calls, errors):
    stored = job(
        "task",
        "arm",
        steps=[{"kind": "implement", **step}],
        telemetry={"toolCalls": 4, "toolErrors": 1},
    )
    report = bench.benchmark_report([stored], "run-1")
    for row in (report["tasks"][0]["results"]["arm"], report["summary"]["arm"]):
        assert (row["tool_call_count"], row["tool_error_count"]) == (calls, errors)
