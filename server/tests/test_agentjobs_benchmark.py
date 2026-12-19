"""Paired benchmark reports, and the quality fields they read (#76)."""

from __future__ import annotations

import math
from collections.abc import AsyncIterator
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
    "hiddenTests": {"status": "passed", "passed": 10, "failed": 0, "total": 10, "durationMs": 41},
}


#: The commit every case of these runs is pinned to start from (software-factory-cli #239).
BASE_SHA = "b" * 40


def bench_detail(
    case: str,
    arm: str,
    *,
    run: str = "run-1",
    ok: bool = True,
    pinned: bool = True,
    **overrides: Any,
) -> dict[str, Any]:
    """A benchmark job's ``detail``: one case, one arm, started from its pinned base
    (``pinned=False``: a legacy job, with neither)."""
    body = {
        "jobId": f"{run}-{case}-{arm}",
        "benchmark": {"runId": run, "caseId": case, "arm": arm},
        "outcome": "succeeded" if ok else "failed",
        "updraftOutcome": "succeeded" if ok else "failed",
    }
    body.update(overrides)
    if pinned and isinstance(body.get("benchmark"), dict):
        body["benchmark"] = {"baseSha": BASE_SHA, "startingSha": BASE_SHA, **body["benchmark"]}
    return detail(**body)


def job(case: str, arm: str, **kwargs: Any) -> dict[str, Any]:
    """A benchmark job as the store serves it."""
    event = JobFinished.model_validate(bench_detail(case, arm, **kwargs))
    return record_of(build_item(event, received_at=RECEIVED))


def hidden(status: str) -> dict[str, Any]:
    return {"hiddenTests": {"status": status}}


# --------------------------------------------------------------------------- #
# Ingesting quality
# --------------------------------------------------------------------------- #


def test_quality_is_stored_snake_case_and_unknown_quality_fields_are_ignored():
    stored = JobFinished.model_validate(
        detail(quality={**QUALITY, "somethingNew": 1, "checks": {"errors": 0, "x": 2}})
    ).stored()
    assert stored["quality"]["acceptance"]["needs_clarification"] == 0
    assert stored["quality"]["hidden_tests"] == {
        "status": "passed",
        "passed": 10,
        "failed": 0,
        "total": 10,
        "duration_ms": 41,
    }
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
    plain = [job("c1", "a", benchmark=None, jobId="x")]
    with_quality = [job("c1", "a", benchmark=None, jobId="x", quality=QUALITY)]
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
    assert len(report["cases"]) == 28
    counts = pair(report)
    assert (counts["a"], counts["b"]) == ("baseline", "flash")
    assert {k: counts[k] for k in ("a_only", "b_only", "both", "neither", "cases")} == {
        "a_only": 1,
        "b_only": 3,
        "both": 20,
        "neither": 4,
        "cases": 28,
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
        jobs, "run-1", arms=["flash", "nano", "baseline"], cases=["c1", "c2", "c3"]
    )
    assert report["arms"] == ["flash", "nano", "baseline"]
    assert [c["case_id"] for c in report["cases"]] == ["c1", "c2", "c3"]
    results = {c["case_id"]: c["results"] for c in report["cases"]}
    assert results["c1"]["flash"]["outcome"] == "success"
    assert results["c1"]["baseline"]["outcome"] == "failure"
    assert results["c1"]["nano"]["outcome"] == "pending"
    assert results["c2"]["baseline"] == {
        **bench.case_result(None),
        "trials": [{**bench.case_result(None), "trial": 1}],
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
    assert pair(report)["cases"] == 0 and pair(report)["mcnemar_p"] is None
    flash_baseline = next(p for p in report["pairs"] if (p["a"], p["b"]) == ("flash", "baseline"))
    assert flash_baseline["a_only"] == 1 and flash_baseline["cases"] == 1
    assert any("6 case/arm result(s) are still pending" in w for w in report["warnings"])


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
    results = {c["case_id"]: c["results"]["flash"] for c in report["cases"]}
    assert results["c1"]["outcome"] == "excluded"
    assert results["c1"]["excluded_reason"] == "not_attributable"
    assert results["c2"]["excluded_reason"] == "unresolved_outcome"
    assert results["c3"]["excluded_reason"] is None
    assert pair(report)["cases"] == 1 and pair(report)["a_only"] == 1
    assert report["summary"]["flash"]["excluded"] == 2
    assert report["summary"]["flash"]["success_rate"]["trials"] == 1
    assert report["complete"] is True


def test_a_retried_job_is_pending_until_its_retry_finishes():
    first = job("c1", "flash", outcome="runner_error", retriedAs="run-1-c1-flash-2")
    report = bench.benchmark_report([first], "run-1")
    assert report["cases"][0]["results"]["flash"]["outcome"] == "pending"

    retry = job("c1", "flash", jobId="run-1-c1-flash-2")
    report = bench.benchmark_report([first, retry], "run-1")
    assert report["cases"][0]["results"]["flash"]["job_id"] == "run-1-c1-flash-2"
    assert report["cases"][0]["results"]["flash"]["outcome"] == "success"


def test_other_runs_stacks_and_smoke_tests_are_left_out():
    jobs = [
        job("c1", "flash"),
        job("c1", "flash", run="run-2"),
        job("c2", "flash", stack="updraft-staging"),
        job("c3", "flash", stack="nimbus-smoke-x"),
        job("c4", "flash", benchmark=None, jobId="real-work"),
    ]
    report = bench.benchmark_report(jobs, "run-1", stack="updraft-prod")
    assert [c["case_id"] for c in report["cases"]] == ["c1"]


def test_hidden_tests_are_the_headline_and_are_paired_too():
    jobs = [
        job("c1", "flash", quality=hidden("passed")),
        job("c1", "baseline", quality=hidden("failed")),
        job("c2", "flash", quality=hidden("passed")),
        job("c2", "baseline", ok=False, quality=hidden("not-run")),
        job("c3", "flash", quality=hidden("error")),
        job("c3", "baseline", quality=hidden("passed")),
        job("c4", "flash", outcome="throttled", quality=hidden("passed")),
        job("c4", "baseline", quality=hidden("passed")),
    ]
    report = bench.benchmark_report(jobs, "run-1")
    flash, baseline = report["summary"]["flash"], report["summary"]["baseline"]
    assert flash["headline"] == "hidden_test_pass_rate"
    # c3's harness error and c4's excluded outcome are not counted.
    assert (
        flash["hidden_test_pass_rate"]["successes"],
        flash["hidden_test_pass_rate"]["trials"],
    ) == (
        2,
        2,
    )
    assert baseline["hidden_test_pass_rate"]["successes"] == 2
    assert baseline["hidden_test_pass_rate"]["trials"] == 4
    hidden_pair = pair(report, "hidden_tests")
    assert (hidden_pair["a"], hidden_pair["b"]) == ("baseline", "flash")
    assert (hidden_pair["b_only"], hidden_pair["cases"]) == (2, 2)
    assert report["cases"][0]["results"]["flash"]["hidden_tests"]["status"] == "passed"


def test_without_hidden_tests_success_is_the_headline_and_no_hidden_pair_is_made():
    report = bench.benchmark_report(run_of([True], [True]), "run-1")
    assert report["summary"]["flash"]["headline"] == "success_rate"
    assert report["summary"]["flash"]["hidden_test_pass_rate"] is None
    assert [p["metric"] for p in report["pairs"]] == ["success"]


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
    c1 = report["cases"][0]["results"]["flash"]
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
    assert success["cost_per_success"] == {"a": 1.0, "b": 1.0, "cases": 1}


def test_paired_cost_is_null_with_no_common_costed_case():
    jobs = [job("c1", "flash", telemetry={}), job("c1", "baseline", telemetry={"costUsd": 1})]
    assert pair(bench.benchmark_report(jobs, "run-1"))["cost_per_success"] is None


@pytest.mark.parametrize("bad", ["", "-lead", "has space", "x" * 65, "a/b"])
def test_an_arm_or_case_that_is_not_a_dispatch_id_is_refused(bad):
    with pytest.raises(bench.InvalidBenchmarkIdError):
        bench.benchmark_report([], "run-1", arms=[bad], cases=["c1"])
    with pytest.raises(bench.InvalidBenchmarkIdError):
        bench.benchmark_report([], "run-1", arms=["a"], cases=[bad])


def test_too_many_arms_or_cases_are_refused_before_the_grid_is_built():
    too_many_arms = [f"a{i}" for i in range(bench.MAX_ARMS + 1)]
    with pytest.raises(bench.BenchmarkTooLargeError):
        bench.benchmark_report([], "run-1", arms=too_many_arms, cases=["c1"])
    too_many_cases = [f"c{i}" for i in range(bench.MAX_CASES + 1)]
    with pytest.raises(bench.BenchmarkTooLargeError):
        bench.benchmark_report([], "run-1", arms=["a"], cases=too_many_cases)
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
        benchmark={"runId": "run-1", "caseId": case, "arm": arm, "trial": trial},
        **kwargs,
    )


def trials_of(case: str, arm: str, outcomes: list[bool], **kwargs: Any) -> list[dict[str, Any]]:
    return [trial_job(case, arm, n, ok=ok, **kwargs) for n, ok in enumerate(outcomes, 1)]


def test_trial_is_ingested_and_an_event_without_one_is_stored_as_before():
    with_trial = bench_detail("c1", "flash")
    with_trial["benchmark"]["trial"] = 3
    assert JobFinished.model_validate(with_trial).stored()["benchmark"]["trial"] == 3
    assert (
        "trial" not in JobFinished.model_validate(bench_detail("c1", "flash")).stored()["benchmark"]
    )
    with_trial["benchmark"]["trial"] = 0
    with pytest.raises(ValueError):
        JobFinished.model_validate(with_trial)


def test_one_trial_keeps_the_single_result_fields_and_adds_the_trial_ones():
    report = bench.benchmark_report([job("c1", "flash", telemetry={"costUsd": 0.3})], "run-1")
    cell = report["cases"][0]["results"]["flash"]
    single = bench.case_result(job("c1", "flash", telemetry={"costUsd": 0.3}))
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
    results = {c["case_id"]: c["results"] for c in report["cases"]}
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
    assert any("Trials of one case are not independent" in w for w in report["warnings"])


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
    assert {k: counts[k] for k in ("a_only", "b_only", "both", "neither", "cases", "ties")} == {
        "a_only": 1,
        "b_only": 0,
        "both": 1,
        "neither": 0,
        "cases": 2,
        "ties": 1,
    }
    assert counts["mcnemar_p"] == pytest.approx(1.0)
    # (2/3 - 1/3), (1/2 - 1), (1 - 2/3): the tied case still counts here.
    difference = counts["pass_rate_difference"]
    assert difference["cases"] == 3
    assert difference["mean"] == pytest.approx((1 / 3 - 1 / 2 + 1 / 3) / 3)
    low, high = difference["interval"]
    assert -0.5 <= low <= difference["mean"] <= high <= 1 / 3
    tied = report["cases"][1]["results"]["a"]
    assert (tied["outcome"], tied["excluded_reason"]) == ("excluded", "tied_trials")


def test_a_case_is_paired_only_when_every_trial_of_both_arms_has_finished():
    """Trial 1 alone is not the case's majority: trials 2 and 3 can reverse it."""
    whole = trials_of("c1", "a", [True, True, False], telemetry={"costUsd": 1.0})
    whole += trials_of("c1", "b", [False, False, True], telemetry={"costUsd": 2.0})
    costed = {"telemetry": {"costUsd": 1.0}}

    def report_of(extra: list[dict[str, Any]]) -> dict[str, Any]:
        return bench.benchmark_report(
            whole + extra, "run-1", arms=["a", "b"], cases=["c1", "c2"], trials=3
        )

    complete = {"a_only": 1, "b_only": 0, "both": 0, "neither": 0, "cases": 1, "ties": 0}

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
        assert pair(partial)["pending_cases"] == 1
        assert pair(partial)["pass_rate_difference"]["cases"] == 1
        assert pair(partial)["pass_rate_difference"]["mean"] == pytest.approx(1 / 3)
        assert pair(partial)["cost_per_success"] == {"a": 1.5, "b": 6.0, "cases": 1}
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
    assert counts(done) == {**complete, "neither": 1, "cases": 2}
    assert pair(done)["pending_cases"] == 0
    assert pair(done)["pass_rate_difference"]["cases"] == 2
    assert pair(done)["cost_per_success"]["cases"] == 2
    assert not any("left out of that pair" in w for w in done["warnings"])


def test_a_partial_case_is_left_out_of_the_hidden_test_pair_too():
    def graded(case, arm, statuses):
        return [
            trial_job(case, arm, n, quality=hidden(status)) for n, status in enumerate(statuses, 1)
        ]

    jobs = graded("c1", "a", ["passed", "passed"]) + graded("c1", "b", ["failed", "failed"])
    jobs += graded("c2", "a", ["passed"]) + graded("c2", "b", ["failed", "failed"])
    report = bench.benchmark_report(jobs, "run-1")
    hidden_pair = pair(report, "hidden_tests")
    assert (hidden_pair["a_only"], hidden_pair["cases"], hidden_pair["pending_cases"]) == (1, 1, 1)
    assert hidden_pair["pass_rate_difference"]["cases"] == 1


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
    assert counts["pass_rate_difference"]["cases"] == counts["cases"] == 4
    assert counts["pass_rate_difference"]["mean"] == pytest.approx(
        (counts["a_only"] - counts["b_only"]) / 4
    )


def test_hidden_tests_are_paired_by_majority_and_paired_cost_counts_every_trial():
    def graded(case, arm, statuses):
        return [
            trial_job(case, arm, n, quality=hidden(status), telemetry={"costUsd": 1.0})
            for n, status in enumerate(statuses, 1)
        ]

    jobs = graded("c1", "a", ["passed", "passed", "failed"])
    jobs += graded("c1", "b", ["failed", "error", "failed"])  # `error` is not a vote
    report = bench.benchmark_report(jobs, "run-1")
    hidden_pair = pair(report, "hidden_tests")
    assert (hidden_pair["a_only"], hidden_pair["cases"], hidden_pair["ties"]) == (1, 1, 0)
    assert hidden_pair["pass_rate_difference"]["mean"] == pytest.approx(2 / 3)
    assert hidden_pair["pass_rate_difference"]["interval"] is None  # one case
    # Three $1 trials each, all successes.
    assert pair(report)["cost_per_success"] == {"a": 1.0, "b": 1.0, "cases": 1}


def test_a_trial_is_retried_and_duplicated_on_its_own():
    jobs = [
        trial_job("c1", "a", 1, retriedAs="other"),
        trial_job("c1", "a", 2),
        trial_job("c1", "a", 2, ok=False),
    ]
    report = bench.benchmark_report(jobs, "run-1")
    cell = report["cases"][0]["results"]["a"]
    assert [t["outcome"] for t in cell["trials"]] == ["pending", "failure"]
    assert any("more than one current job" in w for w in report["warnings"])


def test_trials_count_toward_the_cell_cap_before_the_grid_is_built():
    arms = [f"a{i}" for i in range(bench.MAX_ARMS)]
    cases = [f"c{i}" for i in range(bench.MAX_CASES)]
    assert len(arms) * len(cases) == bench.MAX_CELLS
    with pytest.raises(bench.BenchmarkTooLargeError) as refused:
        bench.benchmark_report([], "run-1", arms=arms, cases=cases, trials=2)
    assert refused.value.detail["cells"] == 2 * bench.MAX_CELLS
    with pytest.raises(bench.BenchmarkTooLargeError):
        bench.benchmark_report([], "run-1", arms=["a"], cases=["c"], trials=bench.MAX_TRIALS + 1)
    # A trial number seen on a stored job counts, as arms and cases seen do.
    with pytest.raises(bench.BenchmarkTooLargeError):
        bench.benchmark_report([trial_job("c1", "a", bench.MAX_TRIALS + 1)], "run-1")
    assert bench.benchmark_report([], "run-1", arms=arms[:8], cases=cases, trials=2)["trials"] == 2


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
    assert a["tool_error_rate"] == {"rate": None, "tool_errors": 0, "tool_calls": 0, "jobs": 0}
    for key in ("mean_input_tokens", "mean_cached_input_tokens", "mean_cost_usd"):
        assert a[key] is None
    assert a["duration_ms_p50"] is None and a["duration_ms_p90"] is None
    assert bench._percentile([7.0], 0.9) == 7.0


def test_success_and_hidden_tests_by_input_size():
    def sized(case, tokens, ok, status=None):
        return ran(
            case,
            "a",
            "model-a",
            "claude",
            usage=None if tokens is None else {"inputTokens": tokens},
            ok=ok,
            quality=hidden(status) if status else {},
        )

    jobs = [
        sized("c1", 49_999, True, "passed"),
        sized("c2", 50_000, True, "failed"),
        sized("c3", 200_000, False, "not-run"),
        sized("c4", 200_001, False),
        sized("c5", 900_000, True, "passed"),
        sized("c6", None, True),
    ]
    size = bench.benchmark_report(jobs, "run-1")["summary"]["a"]["input_size"]
    assert size["unreported"] == 1
    assert [b["bucket"] for b in size["buckets"]] == ["<50k", "50-200k", ">200k"]
    small, middle, large = size["buckets"]
    assert small["jobs"] == 1 and small["success_rate"]["rate"] == 1.0
    assert (middle["jobs"], middle["success_rate"]["successes"]) == (2, 1)
    assert (
        middle["hidden_test_pass_rate"]["successes"],
        middle["hidden_test_pass_rate"]["trials"],
    ) == (0, 2)
    assert (large["jobs"], large["success_rate"]["successes"]) == (2, 1)
    assert large["hidden_test_pass_rate"]["trials"] == 1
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
# The judge (#81)
# --------------------------------------------------------------------------- #

MET = {"acceptance": {"total": 3, "met": 3}}
UNMET = {"acceptance": {"total": 3, "met": 2}}


def judged(
    case: str,
    arm: str,
    model: str,
    judge: str | None,
    *,
    quality: dict[str, Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """A job by ``model``, reviewed once by ``judge`` (software-factory-cli #228)."""
    steps = [{"kind": "implement", "agent": arm, "adapter": "vibe", "model": model}]
    if judge is not None:
        steps.append(
            {
                "kind": "review",
                "agent": "the-judge",
                "adapter": "codex",
                "model": judge,
                "effort": "high",
            }
        )
    return job(case, arm, steps=steps, quality=quality or {}, **kwargs)


def test_each_arm_reports_who_judged_it():
    jobs = [
        judged("c1", "flash", "mistral-medium", "gpt-5", quality=MET),
        judged("c2", "flash", "mistral-medium", "gpt-5", quality=UNMET),
        judged("c1", "small", "mistral-small", "gpt-5", quality=MET),
    ]
    report = bench.benchmark_report(jobs, "run-1", arms=["flash", "small"], cases=["c1", "c2"])
    assert report["summary"]["flash"]["judge"] == {
        "agent": "the-judge",
        "adapter": "codex",
        "model": "gpt-5",
        "effort": "high",
        "models": ["gpt-5"],
        "model_family": "gpt",
        "judged": 2,
        "failed": 0,
        "decided": 2,
    }
    assert report["summary"]["small"]["judge"]["judged"] == 1
    assert report["cases"][0]["results"]["flash"]["judge_model"] == "gpt-5"
    assert report["cases"][1]["results"]["small"]["judge_model"] is None  # pending
    assert report["families"]["mistral"]["judge"]["judged"] == 3
    assert not any("judge" in w.lower() for w in report["warnings"])


def test_acceptance_counts_only_judged_jobs_and_says_how_many_were_not():
    jobs = [
        judged("c1", "flash", "mistral-medium", "gpt-5", quality=MET),
        judged("c2", "flash", "mistral-medium", "gpt-5", quality=UNMET),
        # Acceptance with no review behind it is nobody's verdict.
        judged("c3", "flash", "mistral-medium", None, quality=MET),
        judged("c4", "flash", "mistral-medium", None),
    ]
    report = bench.benchmark_report(jobs, "run-1")
    flash = report["summary"]["flash"]
    rate = flash["acceptance_met_rate"]
    assert (rate["successes"], rate["trials"]) == (1, 2)
    assert (flash["judge"]["judged"], flash["judge"]["decided"]) == (2, 4)
    assert report["cases"][2]["results"]["flash"]["judge_model"] is None
    assert any(
        "2 decided job(s) have no judge review (flash: 2)" in w and "only over" in w
        for w in report["warnings"]
    )


def test_a_run_with_no_judge_reports_no_acceptance_and_no_judge_warnings():
    jobs = [judged("c1", "flash", "mistral-medium", None, quality=MET)]
    report = bench.benchmark_report(jobs, "run-1")
    flash = report["summary"]["flash"]
    assert flash["acceptance_met_rate"] is None
    assert flash["judge"] == {
        "agent": None,
        "adapter": None,
        "model": None,
        "effort": None,
        "models": [],
        "model_family": None,
        "judged": 0,
        "failed": 0,
        "decided": 1,
    }
    assert not any("judge" in w.lower() for w in report["warnings"])


def test_a_judge_of_an_arms_own_family_is_warned_about():
    jobs = [
        judged("c1", "opus", "us.anthropic.claude-opus-4", "claude-sonnet-4"),
        judged("c1", "flash", "mistral-medium", "claude-sonnet-4"),
        # Two models of one family: no single model, the family still counts.
        judged("c1", "mixed", "claude-haiku-4", "claude-sonnet-4"),
        judged("c2", "mixed", "claude-opus-4", "claude-sonnet-4"),
    ]
    report = bench.benchmark_report(jobs, "run-1", arms=["opus", "flash", "mixed"])
    warning = next(w for w in report["warnings"] if "model family" in w)
    assert "(claude) is also that of opus, mixed:" in warning
    assert "flash" not in warning
    assert not any("different models" in w for w in report["warnings"])


def test_arms_judged_by_different_models_are_warned_about():
    jobs = [
        judged("c1", "a", "mistral-medium", "gpt-5"),
        judged("c1", "b", "mistral-small", "gpt-5"),
        judged("c2", "b", "mistral-small", "gemini-pro"),
    ]
    report = bench.benchmark_report(jobs, "run-1")
    assert any(
        "judged by different models (a: gpt-5; b: gemini-pro, gpt-5)" in w
        for w in report["warnings"]
    )
    b = report["summary"]["b"]["judge"]
    assert b["model"] is None and b["model_family"] is None
    assert b["models"] == ["gemini-pro", "gpt-5"]


def test_the_judge_is_the_last_review_and_never_the_credited_step():
    steps = [
        {"kind": "implement", "agent": "a", "adapter": "vibe", "model": "mistral-medium"},
        {"kind": "review", "model": "early"},
        {"kind": "review", "model": "gpt-5"},
    ]
    report = bench.benchmark_report([job("c1", "a", steps=steps)], "run-1")
    assert report["summary"]["a"]["judge"]["models"] == ["gpt-5"]
    assert report["summary"]["a"]["model"] == "mistral-medium"


def reviewed(
    case: str,
    arm: str,
    *,
    implement: str,
    review: str | None,
    job_outcome: tuple[str, str],
    verified: bool | None = True,
    **kwargs: Any,
) -> dict[str, Any]:
    """A judged job as Updraft reports it: each step's own outcome, then the event's."""
    step = {"kind": "implement", "agent": arm, "adapter": "vibe", "model": "mistral-medium"}
    step |= {"outcome": implement}
    step |= {} if verified is None else {"verificationPassed": verified}
    steps = [step]
    if review is not None:
        steps.append({"kind": "review", "agent": "the-judge", "model": "gpt-5", "outcome": review})
    runner, updraft = job_outcome
    return job(case, arm, steps=steps, outcome=runner, updraftOutcome=updraft, **kwargs)


JUDGE_DOWN = {"review": "failed", "job_outcome": ("failed", "failed")}
JUDGED_OK = {"implement": "succeeded", "review": "succeeded", "job_outcome": ("succeeded",) * 2}


def test_a_failed_judge_run_costs_only_the_judges_own_outputs():
    # Updraft reports the event's worst outcome on the job and, for a job of one arm,
    # on the implement step as well: both read `failed` when only the judge's run did.
    spent = {"telemetry": {"costUsd": 2.0, "durationMs": 1000}}
    jobs = [
        # The arm's verification passed and it published (a review was queued): a success.
        reviewed(
            "c1",
            "a",
            implement="failed",
            **JUDGE_DOWN,
            **spent,
            quality={**MET, **hidden("passed")},
        ),
        # A review that ran and could not be posted is the judge's failure too.
        reviewed(
            "c2",
            "a",
            implement="publish-failed",
            review="publish-failed",
            job_outcome=("failed", "publish-failed"),
            **spent,
            quality=hidden("failed"),
        ),
        # The arm's own verification failed: the arm's failure, whatever the judge did.
        reviewed(
            "c3",
            "a",
            implement="failed",
            **JUDGE_DOWN,
            verified=False,
            **spent,
            quality=hidden("failed"),
        ),
        # No verification reported: the arm's outcome is not known. Only that is lost.
        reviewed(
            "c4",
            "a",
            implement="failed",
            **JUDGE_DOWN,
            verified=None,
            **spent,
            quality=hidden("passed"),
        ),
        reviewed("c5", "a", **JUDGED_OK, **spent, quality={**MET, **hidden("passed")}),
    ]
    jobs += [
        reviewed(f"c{i}", "b", **JUDGED_OK, **spent, quality=hidden("failed")) for i in range(1, 6)
    ]
    report = bench.benchmark_report(jobs, "run-1", arms=["a", "b"])
    results = [case["results"]["a"] for case in report["cases"]]
    assert [(r["outcome"], r["excluded_reason"], r["judge_failed"]) for r in results] == [
        ("success", None, True),
        ("success", None, True),
        ("failure", None, True),
        ("excluded", "judge_failed", True),
        ("success", None, False),
    ]
    assert results[0]["judge_model"] == "gpt-5" and results[0]["judge_verdict"] is None
    a = report["summary"]["a"]
    assert (a["decided"], a["excluded"]) == (4, 1)
    assert (a["judge_failed"], a["judge_failed_undecided"]) == (4, 1)
    # Success: the four whose arm outcome is known.
    assert (a["success_rate"]["successes"], a["success_rate"]["trials"]) == (3, 4)
    # Hidden tests ran apart from the judge: all five count, passed and failed alike.
    hidden_rate = a["hidden_test_pass_rate"]
    assert (hidden_rate["successes"], hidden_rate["trials"]) == (3, 5)
    # Acceptance is the judge's: c1 carried counts, but its judge failed.
    assert (a["acceptance_met_rate"]["successes"], a["acceptance_met_rate"]["trials"]) == (1, 1)
    judge = a["judge"]
    assert (judge["judged"], judge["failed"], judge["decided"]) == (1, 3, 4)
    # Cost and time: every observed job, the undecided one included.
    assert a["mean_cost_usd"] == pytest.approx(2.0)
    assert a["duration_ms_p50"] == pytest.approx(1000)
    assert a["cost_coverage"] == {"costed": 4, "decided": 4}
    assert a["cost_per_success"] == pytest.approx(8.0 / 3)

    # Pairs: the hidden-test pair has all five cases, the success pair the four decided.
    hidden_pair = pair(report, "hidden_tests")
    assert (hidden_pair["a_only"], hidden_pair["neither"], hidden_pair["cases"]) == (3, 2, 5)
    success_pair = pair(report)
    assert (success_pair["both"], success_pair["b_only"], success_pair["cases"]) == (3, 1, 4)

    warning = next(w for w in report["warnings"] if "judge's run failed" in w)
    assert "Acceptance is missing for 4 job(s)" in warning and "(a: 4)" in warning
    assert "1 reported none and are left out of the success rate only" in warning
    assert "new trial" in warning
    assert not any("was not the agent's or was not known" in w for w in report["warnings"])
    assert not any("have no judge review" in w for w in report["warnings"])
    assert report["summary"]["b"]["judge_failed"] == 0


def test_a_judge_failed_job_keeps_its_place_in_the_input_size_buckets():
    step = {"kind": "implement", "model": "mistral-medium", "usage": {"inputTokens": 10}}
    review = {"kind": "review", "model": "gpt-5", "outcome": "failed"}
    undecided = job("c1", "a", ok=False, steps=[step, review], quality=hidden("passed"))
    size = bench.benchmark_report([undecided], "run-1")["summary"]["a"]["input_size"]
    small = size["buckets"][0]
    assert small["jobs"] == 1 and small["success_rate"] is None
    assert small["hidden_test_pass_rate"]["successes"] == 1
    assert bench.benchmark_report([undecided], "run-1")["summary"]["a"]["mean_input_tokens"] == 10


def test_a_changes_requested_verdict_does_not_change_the_arms_outcome():
    # A completed review is a succeeded reviewer run whatever it concluded.
    asked = reviewed(
        "c1",
        "a",
        implement="succeeded",
        review="succeeded",
        job_outcome=("succeeded", "succeeded"),
        loop={"reviews": 1, "verdict": "changes-requested"},
        quality={**UNMET, "findings": {"blocker": 2, "suggestion": 0}},
    )
    ready = reviewed(
        "c2",
        "a",
        implement="succeeded",
        review="succeeded",
        job_outcome=("succeeded", "succeeded"),
        loop={"reviews": 1, "verdict": "ready-to-merge"},
        quality=MET,
    )
    report = bench.benchmark_report([asked, ready], "run-1")
    first, second = (case["results"]["a"] for case in report["cases"])
    assert (first["outcome"], first["judge_verdict"]) == ("success", "changes-requested")
    assert (second["outcome"], second["judge_verdict"]) == ("success", "ready-to-merge")
    a = report["summary"]["a"]
    assert (a["success_rate"]["successes"], a["success_rate"]["trials"]) == (2, 2)
    # What the judge found is reported apart from the outcome.
    assert (a["acceptance_met_rate"]["successes"], a["acceptance_met_rate"]["trials"]) == (1, 2)
    assert a["judge_failed"] == 0


def test_an_arms_own_failure_stays_a_failure_judged_or_not():
    lost = {"job_outcome": ("failed", "failed")}
    jobs = [
        # The arm failed: no pull request, so no review was ever queued.
        reviewed("c1", "a", implement="failed", review=None, verified=False, **lost),
        # A review that completed while the job failed did not cause the failure.
        reviewed("c2", "a", implement="failed", review="succeeded", **lost),
        # The runner's deadline, with the arm's work unfinished.
        reviewed(
            "c3",
            "a",
            implement="failed",
            review=None,
            verified=None,
            job_outcome=("timed_out", "failed"),
        ),
    ]
    report = bench.benchmark_report(jobs, "run-1")
    results = [c["results"]["a"] for c in report["cases"]]
    assert [(r["outcome"], r["judge_failed"]) for r in results] == [("failure", False)] * 3
    assert report["summary"]["a"]["judge_failed"] == 0
    assert not any("judge's run failed" in w for w in report["warnings"])


def test_unjudged_jobs_and_reviews_without_an_outcome_are_judged_as_before():
    # The default job's review step names no outcome (an older event): nothing is inferred.
    failed = job("c1", "a", ok=False)
    assert bench.case_result(failed)["outcome"] == "failure"
    throttled = job("c2", "a", outcome="throttled")
    assert bench.case_result(throttled)["excluded_reason"] == "not_attributable"
    unjudged = bench.case_result(job("c3", "a", ok=False, steps=[{"kind": "implement"}]))
    assert (unjudged["outcome"], unjudged["judge_verdict"]) == ("failure", None)
    # A verdict on a job with no judge step is a reviewer loop's, not a judge's.
    assert bench.case_result(job("c4", "a", steps=[{"kind": "implement"}]))["judge_verdict"] is None


def test_runs_list_their_trials():
    runs = bench.list_runs(trials_of("c1", "flash", [True, False, True]))
    assert runs[0]["trials"] == 3 and runs[0]["jobs"] == 3


def test_runs_are_listed_newest_first():
    jobs = [
        job("c1", "flash", finishedAt="2026-11-20T00:00:00Z"),
        job("c2", "baseline", finishedAt="2026-11-21T00:00:00Z"),
        job("c1", "flash", run="run-2", finishedAt="2026-11-22T00:00:00Z"),
        job("c1", "flash", benchmark=None, jobId="real-work"),
    ]
    runs = bench.list_runs(jobs)
    assert [r["run_id"] for r in runs] == ["run-2", "run-1"]
    assert runs[1] == {
        "run_id": "run-1",
        "arms": ["baseline", "flash"],
        "case_count": 2,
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
    seed(table, "c1", "flash", quality=hidden("passed"))
    seed(table, "c1", "baseline", ok=False)
    seed(table, "c2", "flash")

    response = await client.get(
        "/api/v1/agent-jobs/benchmarks/run-1",
        params={**WINDOW, "arm": ["flash", "baseline"], "case": ["c1", "c2", "c3"]},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["run_id"] == "run-1" and body["basis"] == "paired"
    assert body["arms"] == ["flash", "baseline"]
    assert body["pending"] == 3 and body["complete"] is False
    results = {c["case_id"]: c["results"] for c in body["cases"]}
    assert results["c2"]["baseline"]["outcome"] == "pending"
    assert results["c1"]["flash"]["hidden_tests"]["status"] == "passed"
    assert body["window"]["since"] == "2026-11-01T00:00:00+00:00"
    assert body["truncated"] is False

    # Once every case/arm has finished, the run is complete.
    seed(table, "c2", "baseline")
    seed(table, "c3", "flash")
    seed(table, "c3", "baseline")
    done = (
        await client.get(
            "/api/v1/agent-jobs/benchmarks/run-1",
            params={**WINDOW, "arm": ["flash", "baseline"], "case": ["c1", "c2", "c3"]},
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
            benchmark={"runId": "run-1", "caseId": "c1", "arm": "flash", "trial": trial},
        )
    path = "/api/v1/agent-jobs/benchmarks/run-1"
    body = (await client.get(path, params={**WINDOW, "trials": 3})).json()
    assert body["trials"] == 3 and body["pending"] == 1 and body["complete"] is False
    cell = body["cases"][0]["results"]["flash"]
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
    assert [r["run_id"] for r in listing["items"]] == ["run-1"]
    assert listing["items"][0]["arms"] == ["baseline", "flash"]
    staged = await client.get(
        "/api/v1/agent-jobs/benchmarks", params={**WINDOW, "stack": "updraft-prod"}
    )
    assert staged.json()["items"][0]["arms"] == ["flash"]

    missing = await client.get("/api/v1/agent-jobs/benchmarks/nope", params=WINDOW)
    assert missing.status_code == 404
    # A run the caller describes is all pending before any job lands, not a 404.
    described = await client.get(
        "/api/v1/agent-jobs/benchmarks/nope", params={**WINDOW, "arm": "a", "case": "c1"}
    )
    assert described.status_code == 200 and described.json()["pending"] == 1
    backwards = await client.get(
        "/api/v1/agent-jobs/benchmarks/run-1",
        params={"since": WINDOW["until"], "until": WINDOW["since"]},
    )
    assert backwards.status_code == 400
    bad_id = await client.get(
        "/api/v1/agent-jobs/benchmarks/run-1", params={**WINDOW, "arm": "../x", "case": "c1"}
    )
    assert bad_id.status_code == 400
    assert bad_id.json()["error"]["code"] == "invalid_benchmark_id"
    too_big = await client.get(
        "/api/v1/agent-jobs/benchmarks/run-1",
        params={**WINDOW, "arm": "a", "case": [f"c{i}" for i in range(bench.MAX_CASES + 1)]},
    )
    assert too_big.status_code == 400
    assert too_big.json()["error"]["code"] == "benchmark_too_large"
    # The benchmark routes do not shadow, and are not shadowed by, a job's own route.
    assert (await client.get("/api/v1/agent-jobs/updraft-prod%23run-1-c1-flash")).status_code == 200


def graded(arm="a", **quality):
    return job(
        "case",
        arm,
        quality={
            **QUALITY,
            "caseFingerprint": "a" * 64,
            "hiddenTests": {**QUALITY["hiddenTests"], "expectedTotal": 10},
            "acceptance": {"met": 5, "total": 5},
            "rubric": {"implementation": 4, "tests": 4, "security": 4, "conventions": 4},
            **quality,
        },
        loop={"verdict": "ready-to-merge", "reviews": 1},
    )


def test_grade_v1_preserves_partial_credit_and_hard_gates():
    perfect = graded()
    partial = graded("b", acceptance={"met": 4, "total": 5, "unverified": 1})
    report = bench.benchmark_report([perfect, partial], "run-1")
    assert not report["grading_issues"]
    a, b = report["summary"]["a"], report["summary"]["b"]
    assert a["quality_score"] == 100 and a["cost_per_merge_ready"] == 1.5
    assert b["quality_score"] == 96 and b["requirements_coverage"] == 0.8
    assert b["merge_ready_rate"]["rate"] == 0
    assert b["cost_per_merge_ready"] is None
    assert bench.case_result(graded(findings={"blocker": 1}))["merge_ready"] is False
    assert bench.case_result(graded(rubric=None))["quality_score"] is None
    assert bench.case_result(graded(hiddenTests={"status": "passed"}))["merge_ready"] is None
    failed = bench.case_result(graded(hiddenTests={"status": "failed", "expectedTotal": 10}))
    assert failed["quality_score"] == 60 and failed["merge_ready"] is False


def test_incomparable_cases_never_rank_and_share_a_headline():
    for other in (
        graded("b", caseFingerprint="b" * 64),
        graded("b", hiddenTests=None),
        graded("b", hiddenTests={"status": "passed", "passed": 1, "failed": 0, "total": 1}),
    ):
        report = bench.benchmark_report([graded(), other], "run-1")
        assert report["grading_issues"] and not report["ranking_eligible"]
        assert {s["headline"] for s in report["summary"].values()} == {"hidden_test_pass_rate"}
        assert all(not p["ranking_eligible"] for p in report["pairs"])


def test_cost_includes_unsuccessful_attempts():
    blocked = graded(findings={"blocker": 1})
    blocked["benchmark"]["case_id"] = "other"
    report = bench.benchmark_report([graded(), blocked], "run-1")
    assert report["summary"]["a"]["cost_per_merge_ready"] == 3


def test_calibration_uses_identical_patches():
    from nimbus.agentjobs.calibration import agreement

    labels = {"one": True, "two": False}
    result = agreement(labels, {"one": False, "two": True})
    assert result["cohens_kappa"] == -1 and result["false_approvals"] == 1
    with pytest.raises(ValueError):
        agreement(labels, {"two": True})


def test_complete_matched_cases_enable_hidden_ranking_only():
    jobs = []
    for i in range(bench.MIN_SAMPLE):
        for arm in ("a", "b", "c"):
            item = (
                graded(arm)
                if arm == "a"
                else graded(
                    arm,
                    hiddenTests={
                        "status": "failed",
                        "expectedTotal": 10,
                        "total": 10,
                        "failed": 1,
                        "passed": 9,
                    },
                )
            )
            item["benchmark"]["case_id"] = str(i)
            jobs.append(item)
    report = bench.benchmark_report(jobs, "run-1")
    assert report["ranking_eligible"]
    for pair_result in report["pairs"]:
        assert pair_result["ranking_eligible"] == (pair_result["metric"] == "hidden_tests")
        assert pair_result["adjusted_p"] == min(1, 3 * pair_result["mcnemar_p"])
    jobs[0]["steps"][0]["model"] = "different"
    assert not bench.benchmark_report(jobs, "run-1")["ranking_eligible"]
    jobs[0]["steps"][0]["model"] = "model-a"
    jobs[0]["config_version"] = 8
    assert not bench.benchmark_report(jobs, "run-1")["ranking_eligible"]


@pytest.mark.parametrize("pin", [None, 100])
def test_equally_filtered_suites_never_rank(pin):
    jobs = []
    for i in range(bench.MIN_SAMPLE):
        for arm in ("a", "b"):
            suite = {"status": "passed", "passed": 1, "failed": 0, "total": 1}
            if pin is not None:
                suite["expectedTotal"] = pin
            item = graded(arm, hiddenTests=suite)
            item["benchmark"]["case_id"] = str(i)
            jobs.append(item)
    report = bench.benchmark_report(jobs, "run-1")
    assert not report["ranking_eligible"]
    assert any("expectedTotal" in issue for issue in report["grading_issues"])
    assert report["summary"]["a"]["quality_score"] is None
    assert not pair(report, "hidden_tests")["ranking_eligible"]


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
    hidden: bool = True,
) -> dict[str, Any]:
    """A benchmark job graded by a pinned hidden suite, at an assessed tier.

    ``cost`` is the arm's own (implement) step's; ``None`` leaves it unreported.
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
        {"kind": "review", "agent": "judge", "adapter": "codex", "model": "judge-x"},
    ]
    extra: dict[str, Any] = {}
    if hidden:
        extra["quality"] = {
            "caseFingerprint": "a" * 64,
            "hiddenTests": {
                "status": "passed" if ok else "failed",
                "expectedTotal": 10,
                "total": 10,
                "passed": 10 if ok else 9,
                "failed": 0 if ok else 1,
            },
        }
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

    tiers = {case["case_id"]: case["tier"] for case in report["cases"]}
    assert tiers["r0"] == "routine" and tiers["x0"] == "complex"
    assert list(report["tiers"]) == ["routine", "complex"]
    routine, complex_ = report["tiers"]["routine"], report["tiers"]["complex"]
    assert routine["cases"] == complex_["cases"] == 20
    assert routine["arms"]["cheap"]["hidden_test_pass_rate"]["rate"] == 1.0
    assert complex_["arms"]["cheap"]["hidden_test_pass_rate"]["rate"] == 0.25
    assert complex_["arms"]["dear"]["hidden_test_pass_rate"]["rate"] == 1.0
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
                item["benchmark"]["trial"] = trial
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
        return [({"outcome": "success"}, tiered("c", "x", None, ok=ok, cost=1)) for ok in passes]

    rows = [{"best": cell(True, True), "arm": cell(True, False)}] + [
        {"best": cell(True, True), "arm": cell(True, True)} for _ in range(99)
    ]
    found = bench.shortfall_bound("best", "arm", "hidden_tests", rows, 0.05)
    assert found is not None
    bound, n = found
    assert n == 100
    assert bound == pytest.approx(0.005 + (math.log(20) / 200) ** 0.5)
    # The arm's own better cases are not netted off.
    rows[1] = {"best": cell(False, False), "arm": cell(True, True)}
    assert bench.shortfall_bound("best", "arm", "hidden_tests", rows, 0.05)[0] == bound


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


def test_too_few_cases_in_a_tier_never_route_a_cheaper_arm():
    routine = recommendation(tier_run(n=5), "routine", arms=["dear", "cheap"])
    assert routine["arm"] == routine["best"] == "dear"
    assert routine["basis"] == "best_too_few_cases"
    assert routine["candidates"] == ["dear"]


def test_a_partly_priced_arm_is_not_priced_on_the_steps_that_reported():
    jobs = tier_run(n=72)
    # The cheap arm reports its step cost on one routine job of 72.
    for item in jobs:
        if item["benchmark"]["arm"] == "cheap" and item["benchmark"]["case_id"] != "r0":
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
        "no_hidden_tests",
        "unpinned_suite",
        "mixed_judges",
        "pending",
        "duplicate",
    ],
)
def test_a_tier_without_grading_integrity_is_descriptive_only(spoil):
    jobs = tier_run(hidden=spoil != "no_hidden_tests")
    trials = None
    if spoil == "unpinned_suite":
        jobs[0]["quality"]["hidden_tests"].pop("expected_total")
    elif spoil == "mixed_judges":
        jobs[0]["steps"][1]["model"] = "another-judge"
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
    assert report["cases"][0]["tier"] is None
    assert any("difficulty tier" in w for w in report["warnings"])

    jobs.append(tiered("b", "cheap", "routine", ok=True, cost=0.1))
    report = bench.benchmark_report(jobs, "run-1")
    assert any("1 case(s) have no difficulty tier" in w for w in report["warnings"])


def test_jobs_of_one_case_that_disagree_take_the_most_common_tier_and_are_warned_of():
    jobs = [
        tiered("a", "cheap", "routine", ok=True, cost=0.1),
        tiered("a", "dear", "complex", ok=True, cost=1),
        tiered("a", "mid", "complex", ok=True, cost=0.5),
    ]
    report = bench.benchmark_report(jobs, "run-1")
    assert report["cases"][0]["tier"] == "complex"
    assert any("different tiers" in w for w in report["warnings"])
    # Of two as common, the harder.
    assert bench.case_tier({"p": [({}, jobs[0])], "q": [({}, jobs[1])]}) == ("complex", True)


# --------------------------------------------------------------------------- #
# What the app's Benchmarks tab reads
# --------------------------------------------------------------------------- #


def test_each_result_carries_the_hidden_test_result_the_report_counts():
    passed = tiered("a", "x", None, ok=True, cost=1)
    failed = tiered("a", "y", None, ok=False, cost=1)
    # A fingerprinted "passed" whose counts are not a clean, complete pass is ungraded.
    malformed = tiered("a", "z", None, ok=True, cost=1)
    malformed["quality"]["hidden_tests"]["passed"] = 9

    assert bench.case_result(passed)["hidden_test_passed"] is True
    assert bench.case_result(failed)["hidden_test_passed"] is False
    assert bench.case_result(malformed)["hidden_tests"]["status"] == "passed"
    assert bench.case_result(malformed)["hidden_test_passed"] is None
    assert bench.case_result(None)["hidden_test_passed"] is None
    no_suite = tiered("a", "x", None, ok=True, cost=1, hidden=False)
    assert bench.case_result(no_suite)["hidden_test_passed"] is None


def test_an_arm_reports_how_many_jobs_priced_its_own_step():
    jobs = [tiered(f"c{i}", "x", None, ok=True, cost=1.0 if i else None) for i in range(4)]
    summary = bench.benchmark_report(jobs, "run-1")["summary"]["x"]
    assert summary["step_cost_coverage"] == {"costed": 3, "jobs": 4}
    assert summary["mean_step_cost_usd"] == pytest.approx(1.0)


# --------------------------------------------------------------------------- #
# The starting commit (#94, software-factory-cli #239)
# --------------------------------------------------------------------------- #

OTHER_SHA = "c" * 40


def test_a_clean_pinned_run_has_no_base_issues_and_lists_each_case_base():
    report = bench.benchmark_report([graded(), graded("b")], "run-1")
    assert not report["grading_issues"]
    assert report["cases"][0]["base"] == {
        "planned": BASE_SHA,
        "observed": [BASE_SHA],
        "status": "pinned",
    }
    assert report["cases"][0]["results"]["a"]["base_check"] == "match"


def test_a_legacy_unpinned_run_is_descriptive_only():
    jobs = [job("c1", "a", pinned=False), job("c1", "b", pinned=False)]
    report = bench.benchmark_report(jobs, "run-1")
    assert report["cases"][0]["base"] == {"planned": None, "observed": [], "status": "unpinned"}
    assert report["cases"][0]["results"]["a"]["outcome"] == "success"
    assert any("without a pinned starting commit" in i for i in report["grading_issues"])
    assert report["ranking_eligible"] is False


def test_a_job_that_started_elsewhere_is_excluded_and_blocks_ranking():
    # The default branch moved between the arms: b started from a newer commit.
    moved = job(
        "c1",
        "b",
        benchmark={
            "runId": "run-1",
            "caseId": "c1",
            "arm": "b",
            "baseSha": BASE_SHA,
            "startingSha": OTHER_SHA,
        },
    )
    report = bench.benchmark_report([job("c1", "a"), moved], "run-1")
    b = report["cases"][0]["results"]["b"]
    assert (b["outcome"], b["excluded_reason"], b["base_check"]) == (
        "excluded",
        "base_mismatch",
        "mismatch",
    )
    assert b["starting_sha"] == OTHER_SHA
    assert report["cases"][0]["base"] == {
        "planned": BASE_SHA,
        "observed": [BASE_SHA, OTHER_SHA],
        "status": "mismatch",
    }
    assert report["summary"]["b"]["decided"] == 0 and report["summary"]["b"]["excluded"] == 1
    assert any("did not start from their case's pinned base" in i for i in report["grading_issues"])
    assert report["ranking_eligible"] is False


def test_a_job_that_does_not_say_where_it_started_is_unverified():
    silent = job(
        "c1",
        "a",
        pinned=False,
        benchmark={"runId": "run-1", "caseId": "c1", "arm": "a", "baseSha": BASE_SHA},
    )
    result = bench.benchmark_report([silent], "run-1")["cases"][0]["results"]["a"]
    assert result["excluded_reason"] == "base_unverified"
    assert result["hidden_test_passed"] is None


def test_the_recorded_base_overrides_what_jobs_echo_and_a_differing_echo_mismatches():
    # The stored bench pinned OTHER_SHA; the job was dispatched (and started) elsewhere.
    report = bench.benchmark_report([job("c1", "a")], "run-1", bases={"c1": OTHER_SHA})
    assert report["cases"][0]["base"]["planned"] == OTHER_SHA
    assert report["cases"][0]["results"]["a"]["excluded_reason"] == "base_mismatch"
    # Pinned in the record, a job that echoes nothing but started there matches.
    echoless = job(
        "c1",
        "a",
        pinned=False,
        benchmark={"runId": "run-1", "caseId": "c1", "arm": "a", "startingSha": OTHER_SHA},
    )
    fine = bench.benchmark_report([echoless], "run-1", bases={"c1": OTHER_SHA})
    assert fine["cases"][0]["results"]["a"]["base_check"] == "match"
    # A pending case still names its planned base.
    pending = bench.benchmark_report([], "run-1", arms=["a"], cases=["c2"], bases={"c2": OTHER_SHA})
    assert pending["cases"][0]["base"] == {"planned": OTHER_SHA, "observed": [], "status": "pinned"}


def test_repeated_trials_must_all_start_from_the_base():
    trial = lambda n, started: job(  # noqa: E731
        "c1",
        "a",
        jobId=f"t{n}",
        benchmark={
            "runId": "run-1",
            "caseId": "c1",
            "arm": "a",
            "trial": n,
            "baseSha": BASE_SHA,
            "startingSha": started,
        },
    )
    report = bench.benchmark_report([trial(1, BASE_SHA), trial(2, OTHER_SHA)], "run-1", trials=2)
    trials = report["cases"][0]["results"]["a"]["trials"]
    assert [t["base_check"] for t in trials] == ["match", "mismatch"]
    assert report["summary"]["a"]["decided"] == 1


def test_a_tier_with_a_mismatched_job_is_not_recommended():
    routed = {"routing": {"assessedTier": "routine", "source": "fixed"}}
    moved = job(
        "c1",
        "b",
        **routed,
        benchmark={
            "runId": "run-1",
            "caseId": "c1",
            "arm": "b",
            "baseSha": BASE_SHA,
            "startingSha": OTHER_SHA,
        },
    )
    report = bench.benchmark_report([job("c1", "a", **routed), moved], "run-1")
    recommendation = report["tiers"]["routine"]["recommendation"]
    assert recommendation["basis"] == "descriptive_only"
    assert any("pinned base" in i for i in recommendation["issues"])


def test_the_starting_commit_is_ingested_and_a_malformed_one_ignored():
    stored = JobFinished.model_validate(bench_detail("c1", "a")).stored()
    assert stored["benchmark"]["base_sha"] == BASE_SHA
    assert stored["benchmark"]["starting_sha"] == BASE_SHA
    with pytest.raises(ValueError):
        JobFinished.model_validate(
            bench_detail(
                "c1",
                "a",
                benchmark={"runId": "r", "caseId": "c", "arm": "a", "startingSha": "main"},
            )
        )


# What Updraft sends since software-factory-cli #239/#240 (cloud/server/src/jobs/
# job-finished-event.ts, as its job-finished-lambda tests build it): the pin and its
# verdict under ``benchmarkBase``, the observed start under ``quality.startingSha``, and
# no ``caseFingerprint`` on an incomparable job.
UPDRAFT_PIN = "a" * 40
UPDRAFT_START = "b" * 40
UPDRAFT_FINGERPRINT = "c" * 64


def updraft_detail(case: str, arm: str, status: str, **quality: Any) -> dict[str, Any]:
    """A benchmark job's Job Finished ``detail`` in Updraft's #240 shape."""
    pin = {"sha": UPDRAFT_PIN} if status != "legacy_unpinned" else {}
    return detail(
        tenantId="42",
        jobId=f"job_{case}_{arm}",
        repository="example/repo",
        issue=17,
        retriedAs=None,
        benchmark={"runId": "pilot", "caseId": case, "arm": arm},
        benchmarkBase={"status": status, **pin},
        **({"quality": quality} if quality else {}),
    )


def updraft_job(case: str, arm: str, status: str, **quality: Any) -> dict[str, Any]:
    event = JobFinished.model_validate(updraft_detail(case, arm, status, **quality))
    return record_of(build_item(event, received_at=RECEIVED))


def test_updraft_benchmark_base_and_quality_starting_sha_are_ingested():
    stored = JobFinished.model_validate(
        updraft_detail(
            "issue-17",
            "fast",
            "verified",
            startingSha=UPDRAFT_PIN,
            caseFingerprint=UPDRAFT_FINGERPRINT,
        )
    ).stored()
    assert stored["benchmark_base"] == {"sha": UPDRAFT_PIN, "status": "verified"}
    assert stored["quality"]["starting_sha"] == UPDRAFT_PIN
    assert "base_sha" not in stored["benchmark"]
    with pytest.raises(ValueError):
        JobFinished.model_validate(detail(benchmarkBase={"sha": "main", "status": "verified"}))


def test_updraft_base_verdicts_decide_exclusion_in_the_report():
    verified = updraft_job(
        "issue-17", "fast", "verified", startingSha=UPDRAFT_PIN, caseFingerprint=UPDRAFT_FINGERPRINT
    )
    incomparable = updraft_job("issue-17", "slow", "incomparable", startingSha=UPDRAFT_START)
    legacy = [updraft_job("issue-18", arm, "legacy_unpinned") for arm in ("fast", "slow")]
    report = bench.benchmark_report([verified, incomparable, *legacy], "pilot")
    pinned, unpinned = report["cases"]
    fast, slow = pinned["results"]["fast"], pinned["results"]["slow"]
    assert (fast["outcome"], fast["base_check"], fast["starting_sha"]) == (
        "success",
        "match",
        UPDRAFT_PIN,
    )
    assert (slow["outcome"], slow["excluded_reason"], slow["starting_sha"]) == (
        "excluded",
        "base_mismatch",
        UPDRAFT_START,
    )
    assert pinned["base"] == {
        "planned": UPDRAFT_PIN,
        "observed": [UPDRAFT_PIN, UPDRAFT_START],
        "status": "mismatch",
    }
    assert unpinned["base"] == {"planned": None, "observed": [], "status": "unpinned"}
    assert {arm: unpinned["results"][arm]["base_check"] for arm in ("fast", "slow")} == {
        "fast": "unpinned",
        "slow": "unpinned",
    }
    # Only the incomparable trial is excluded; the legacy case is counted, descriptively.
    assert {arm: (s["decided"], s["excluded"]) for arm, s in report["summary"].items()} == {
        "fast": (2, 0),
        "slow": (1, 1),
    }
    assert any("did not start from their case's pinned base" in i for i in report["grading_issues"])
    assert any("without a pinned starting commit" in i for i in report["grading_issues"])


def test_updraft_status_is_preferred_to_comparing_shas():
    # A pinned job that never reported where it started: Updraft calls it incomparable,
    # so it is a mismatch, not merely unverified.
    silent = updraft_job("issue-17", "fast", "incomparable")
    assert bench.case_result(silent)["excluded_reason"] == "base_mismatch"
    # A verified pinned job matches, all three verdicts on their own.
    verified = updraft_job("issue-17", "fast", "verified", startingSha=UPDRAFT_PIN)
    assert bench.case_result(verified)["base_check"] == "match"
    assert bench.case_result(updraft_job("c", "a", "legacy_unpinned"))["base_check"] == "unpinned"
    # Nimbus's own recorded base still wins over a verdict on a different pin.
    assert bench.case_result(verified, OTHER_SHA)["excluded_reason"] == "base_mismatch"
    # A status this Nimbus does not know falls back to the SHAs.
    unknown = updraft_job("issue-17", "fast", "something_new", startingSha=UPDRAFT_START)
    assert bench.case_result(unknown)["excluded_reason"] == "base_mismatch"
