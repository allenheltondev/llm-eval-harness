"""Paired benchmark reports, and the quality fields they read (#76)."""

from __future__ import annotations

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


def bench_detail(
    case: str, arm: str, *, run: str = "run-1", ok: bool = True, **overrides: Any
) -> dict[str, Any]:
    """A benchmark job's ``detail``: one case, one arm."""
    body = {
        "jobId": f"{run}-{case}-{arm}",
        "benchmark": {"runId": run, "caseId": case, "arm": arm},
        "outcome": "succeeded" if ok else "failed",
        "updraftOutcome": "succeeded" if ok else "failed",
    }
    body.update(overrides)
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
    assert results["c2"]["baseline"] == bench.case_result(None)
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
