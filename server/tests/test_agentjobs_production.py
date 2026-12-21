"""Benchmark tier routes beside production outcomes (#98)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.agentjobs import benchmark as bench
from nimbus.agentjobs import production as prod
from nimbus.agentjobs.compare import MIN_SAMPLE
from nimbus.agentjobs.schemas import JobFinished
from nimbus.agentjobs.store import AgentJobStore
from nimbus.errors import register_exception_handlers
from nimbus.routers import agent_jobs
from tests.fake_table import FakeTable
from tests.test_agentjobs import RECEIVED, detail, stored
from tests.test_agentjobs_benchmark import tier_run, tiered


def production_detail(
    i: int,
    tier: str | None,
    model: str | None,
    *,
    ok: bool | None = True,
    source: str = "tier",
    config: int | None = 7,
    repository: str = "acme/app",
    cost: float | None = 0.5,
    prefix: str = "p",
) -> dict[str, Any]:
    """A production job's ``detail``: ``ok=None`` leaves its outcome unknown."""
    routing: dict[str, Any] = {"source": source}
    if tier:
        routing["assessedTier"] = tier
    step: dict[str, Any] = {"kind": "implement", "agent": "main", "adapter": "claude"}
    if model:
        step["model"] = model
    outcome = None if ok is None else "succeeded" if ok else "failed"
    return detail(
        jobId=f"{prefix}-{tier}-{model}-{i}",
        routing=routing,
        steps=[step],
        configVersion=config,
        repository=repository,
        outcome=outcome,
        updraftOutcome=outcome,
        telemetry={"costUsd": cost, "durationMs": 600_000} if cost is not None else {},
        finishedAt=f"2026-11-21T{i // 60:02d}:{i % 60:02d}:00Z",
        loop={"merged": bool(ok)},
    )


def production(i: int, tier: str | None, model: str | None, **kwargs: Any) -> dict[str, Any]:
    return stored(**production_detail(i, tier, model, **kwargs))


def many(n: int, tier: str, model: str, *, fail_every: int = 0, **kwargs: Any) -> list:
    return [
        production(i, tier, model, ok=not (fail_every and i % fail_every == 0), **kwargs)
        for i in range(n)
    ]


def compare(benchmark_jobs, production_jobs, **kwargs):
    arms = kwargs.pop("arms", ["dear", "cheap"])
    report = bench.benchmark_report(benchmark_jobs, "run-1", arms=arms)
    context = prod.benchmark_context(report, benchmark_jobs, kwargs.pop("bench", None))
    return prod.production_comparison(report, production_jobs, context, **kwargs)


def row(result, tier, model):
    return next(r for r in result["rows"] if r["tier"] == tier and r["model"] == model)


def proposal(result, tier):
    return next(p for p in result["proposals"] if p["tier"] == tier)


def test_rows_join_tier_and_model_and_keep_the_populations_apart():
    production_jobs = many(30, "routine", "m-dear", fail_every=15) + many(25, "complex", "m-dear")
    result = compare(tier_run(n=72), production_jobs)

    assert result["basis"] == "observational"
    assert "not causal" in result["caveat"]
    assert result["kind"] == "implement"
    assert result["benchmark"]["config_versions"] == [7]
    assert result["benchmark"]["repositories"] == ["acme/app"]

    routine_cheap = row(result, "routine", "m-cheap")
    assert routine_cheap["recommended"] is True
    assert routine_cheap["population"] == "benchmark_only"
    assert routine_cheap["benchmark"]["decided"] == 72
    assert routine_cheap["benchmark"]["success_rate"]["rate"] == 1.0
    assert routine_cheap["benchmark"]["quality"]["metric"] == "merge_ready_rate"
    assert routine_cheap["production"] is None
    assert routine_cheap["difference"] is None
    assert "sparse" in routine_cheap["flags"]

    routine_dear = row(result, "routine", "m-dear")
    assert routine_dear["population"] == "both"
    assert routine_dear["benchmark_arms"] == ["dear"]
    side = routine_dear["production"]
    assert side["decided"] == 30
    assert side["success_rate"]["successes"] == 28
    assert side["approval_rate"]["rate"] == pytest.approx(28 / 30)
    assert side["cost_usd"] == {"mean": 0.5, "median": 0.5, "reported": 30, "of": 30}
    assert side["duration_seconds"]["median"] == 600
    assert side["routing_sources"] == {"tier": 30}
    assert side["config_versions"] == {"7": 30}
    lo, hi = routine_dear["difference"]["interval"]
    assert lo < routine_dear["difference"]["difference"] < hi
    # Tier-routed: the model was chosen for the issue.
    assert routine_dear["flags"] == ["selection_bias"]

    assert result["coverage"] == {
        "decided": 55,
        "tiered": 55,
        "joinable": 55,
        "benchmarked": 55,
        "rate": 1.0,
    }
    # Recommended rows lead each tier.
    assert [r["tier"] for r in result["rows"]][:2] == ["routine", "routine"]
    assert result["rows"][0]["recommended"] is True


def test_a_route_that_differs_from_production_is_proposed_for_a_person_never_applied():
    production_jobs = many(30, "routine", "m-dear", fail_every=15) + many(25, "complex", "m-dear")
    result = compare(tier_run(n=72), production_jobs)

    routine = proposal(result, "routine")
    assert routine["status"] == "proposed"
    assert routine["recommended"]["model"] == "m-cheap"
    assert routine["current"] == {"model": "m-dear", "jobs": 30, "of": 30, "share": 1.0}
    assert routine["requires_human_approval"] is True and routine["applied"] is False
    assert any(reason.startswith("Advisory") for reason in routine["reasons"])
    rollback = routine["rollback"]
    assert rollback["floor_basis"] == "current_production"
    assert rollback["success_rate_floor"] == pytest.approx(28 / 30 - bench.NONINFERIORITY_MARGIN)
    assert rollback["max_cost_per_job_usd"] == pytest.approx(0.75)
    assert rollback["min_jobs"] == MIN_SAMPLE
    assert rollback["config_versions"] == [7]
    assert len(rollback["criteria"]) == 4

    # Production already runs the tier on the recommended model.
    complex_ = proposal(result, "complex")
    assert complex_["status"] == "no_change"
    assert complex_["rollback"] is None


def test_a_new_route_with_no_production_history_rolls_back_against_the_benchmark():
    result = compare(tier_run(n=72), [])
    routine = proposal(result, "routine")
    assert routine["status"] == "proposed"
    assert routine["current"] is None
    assert routine["rollback"]["floor_basis"] == "benchmark"
    assert routine["rollback"]["success_rate_floor"] == pytest.approx(0.95)
    # The benchmark's whole-job cost: the arm's own step plus the judge's 0.05.
    assert routine["rollback"]["max_cost_per_job_usd"] == pytest.approx(0.15 * 1.5)
    assert (
        "No decided production jobs with a tier and a model in this window." in (result["warnings"])
    )
    assert result["coverage"]["rate"] is None


def test_legacy_and_tagged_benchmark_jobs_never_count_as_production():
    legacy = stored(**(production_detail(0, "routine", "m-dear") | {"benchmark": {"runId": "old"}}))
    tagged = stored(
        **(production_detail(1, "routine", "m-dear") | {"tags": {"benchmarkId": "other"}})
    )
    real = production(2, "routine", "m-dear")
    result = compare(tier_run(n=72), [legacy, tagged, real])
    assert result["production"]["excluded"]["benchmark"] == 2
    assert result["coverage"]["decided"] == 1


def test_missing_production_data_is_counted_and_never_guessed():
    production_jobs = [
        production(0, None, "m-dear"),  # no tier
        production(1, "routine", None),  # no model
        production(2, "routine", "m-dear", ok=None),  # no outcome
        production(3, "routine", "m-dear", cost=None),
        stored(**(production_detail(5, "routine", "m-dear") | {"kind": "review"})),
        tiered("b1", "dear", "routine", ok=True, cost=1.0),  # a benchmark job
        stored(**(production_detail(6, "routine", "m-dear") | {"stack": "nimbus-smoke-x"})),
        stored(**(production_detail(7, "routine", "m-dear") | {"outcome": "launch_failed"})),
    ]
    result = compare(tier_run(n=72), production_jobs)
    assert result["production"]["excluded"] == {
        "synthetic": 1,
        "benchmark": 1,
        "filtered": 1,
        "not_attributable": 1,
        "unresolved_outcome": 1,
        "untiered": 1,
        "unknown_model": 1,
    }
    assert result["coverage"]["decided"] == 3
    assert result["coverage"]["tiered"] == 2
    assert result["coverage"]["joinable"] == 1
    side = row(result, "routine", "m-dear")["production"]
    # The job that reported no cost is not a free one.
    assert side["cost_usd"]["mean"] is None and side["cost_usd"]["reported"] == 0
    warnings = " ".join(result["warnings"])
    assert "report no difficulty tier" in warnings
    assert "report no model" in warnings
    assert "missing or unrecognized outcome" in warnings


def test_a_production_only_model_is_its_own_row():
    result = compare(tier_run(n=72), many(5, "complex", "m-other"))
    other = row(result, "complex", "m-other")
    assert other["population"] == "production_only"
    assert other["benchmark"] is None and other["benchmark_arms"] == []
    assert other["difference"] is None
    assert result["coverage"]["benchmarked"] == 0 and result["coverage"]["rate"] == 0.0
    # Production runs complex on another model: the benchmark's route is a change.
    assert proposal(result, "complex")["current"]["model"] == "m-other"


def test_sparse_tiers_are_flagged_and_their_route_held():
    result = compare(tier_run(n=5), many(3, "complex", "m-dear"))
    dear = row(result, "complex", "m-dear")
    assert dear["flags"][0] == "sparse"
    assert dear["benchmark"]["small_sample"] and dear["production"]["small_sample"]
    assert any("Fewer than" in w for w in result["warnings"])
    routine = proposal(result, "routine")
    assert routine["status"] == "hold"
    assert any("decided benchmark jobs" in reason for reason in routine["reasons"])


def test_config_drift_is_flagged_and_holds_the_route():
    production_jobs = many(25, "routine", "m-dear", config=8)
    result = compare(tier_run(n=72), production_jobs)
    dear = row(result, "routine", "m-dear")
    assert "config_drift" in dear["flags"]
    assert dear["production"]["off_config"] == 25
    assert any("Config drift in routine" in w for w in result["warnings"])
    # The route is to m-cheap, which production never ran: its row is benchmark-only and
    # carries no flag, but the incumbent (m-dear) was only seen under config 8, so the
    # tier's route is held, not proposed.
    cheap = row(result, "routine", "m-cheap")
    assert cheap["population"] == "benchmark_only"
    assert "config_drift" not in cheap["flags"]
    routine = proposal(result, "routine")
    assert routine["current"]["model"] == "m-dear"
    assert routine["status"] == "hold"
    assert any("in this tier ran under a config version" in r for r in routine["reasons"])
    # Drift in another tier holds nothing here.
    other = compare(tier_run(n=72), many(25, "complex", "m-other", config=8))
    assert proposal(other, "routine")["status"] == "proposed"

    drifted_target = compare(tier_run(n=72), many(25, "routine", "m-cheap", config=8))
    routine = proposal(drifted_target, "routine")
    assert routine["status"] == "no_change"
    held = compare(
        tier_run(n=72), many(25, "routine", "m-cheap", config=8) + many(30, "routine", "m-dear")
    )
    routine = proposal(held, "routine")
    assert routine["current"]["model"] == "m-dear"
    assert routine["status"] == "hold"
    assert any("config version" in reason for reason in routine["reasons"])


def test_an_unknown_benchmark_config_cannot_rule_out_drift():
    jobs = tier_run(n=72)
    for job in jobs:
        job.pop("config_version")
    result = compare(jobs, many(25, "routine", "m-dear"))
    assert result["benchmark"]["config_versions"] == []
    assert "config_drift" in row(result, "routine", "m-dear")["flags"]
    assert any("config version is unknown" in w for w in result["warnings"])
    # Once the jobs report the version they ran, it is known.
    for job in jobs:
        job["config_version"] = 7
    pinned = compare(jobs, many(25, "routine", "m-dear"))
    assert pinned["benchmark"]["config_versions"] == [7]
    assert "config_drift" not in row(pinned, "routine", "m-dear")["flags"]


def test_production_that_contradicts_the_benchmark_holds_the_route():
    production_jobs = many(30, "routine", "m-cheap", fail_every=2) + many(30, "routine", "m-dear")
    result = compare(tier_run(n=72), production_jobs)
    cheap = row(result, "routine", "m-cheap")
    assert "inconsistent" in cheap["flags"]
    assert cheap["difference"]["interval"][1] < 0
    routine = proposal(result, "routine")
    assert routine["status"] == "hold"
    assert any("distinguishably worse" in reason for reason in routine["reasons"])


def test_a_shift_within_the_window_is_flagged_as_drift():
    production_jobs = [
        production(i, "routine", "m-dear", ok=i < 20, source="pool") for i in range(40)
    ]
    result = compare(tier_run(n=72), production_jobs)
    dear = row(result, "routine", "m-dear")
    trend = dear["production"]["trend"]
    assert trend["early"]["rate"] == 1.0 and trend["late"]["rate"] == 0.0
    assert trend["split_at"].startswith("2026-11-21T00:20")
    assert "trend_shift" in dear["flags"]
    assert "selection_bias" not in dear["flags"]


def test_jobs_finishing_at_the_same_instant_split_by_id_without_error():
    same = [
        stored(**(production_detail(i, "routine", "m-dear", ok=i < 2) | {"finishedAt": t}))
        for i, t in enumerate(["2026-11-21T00:00:00Z"] * 3 + ["2026-11-21T00:05:00Z"])
    ]
    trend = row(compare(tier_run(n=72), same), "routine", "m-dear")["production"]["trend"]
    # Ids p-routine-m-dear-0..2 tie on time; id order puts the two successes first.
    assert trend["early"]["successes"] == 2 and trend["early"]["trials"] == 2
    assert trend["late"]["successes"] == 0 and trend["late"]["trials"] == 2
    reversed_ = row(compare(tier_run(n=72), same[::-1]), "routine", "m-dear")["production"]
    assert reversed_["trend"] == trend


def test_other_repositories_are_a_workload_mismatch():
    result = compare(tier_run(n=72), many(25, "routine", "m-dear", repository="acme/other"))
    assert "workload_mismatch" in row(result, "routine", "m-dear")["flags"]
    narrowed = compare(
        tier_run(n=72), many(25, "routine", "m-dear", repository="acme/other"), repository="x/y"
    )
    assert narrowed["production"]["excluded"]["filtered"] == 25


def test_two_arms_on_one_model_are_an_ambiguous_join_and_an_arm_without_one_is_named():
    jobs = []
    for i in range(30):
        jobs += [
            tiered(f"r{i}", "a", "routine", ok=True, cost=0.1),
            tiered(f"r{i}", "b", "routine", ok=True, cost=0.2),
        ]
    for job in jobs:
        job["steps"][0]["model"] = "same"
    result = compare(jobs, many(25, "routine", "same"), arms=["a", "b"])
    same = row(result, "routine", "same")
    assert same["benchmark_arms"] == ["a", "b"]
    assert "ambiguous_join" in same["flags"]

    for job in jobs:
        if job["tags"]["team"] == "b":
            del job["steps"][0]["model"]
    unknown = compare(jobs, [], arms=["a", "b"])
    assert any("no single model" in w and "b" in w for w in unknown["warnings"])


def test_a_recommended_second_arm_on_a_shared_model_keeps_its_own_evidence():
    # Two arms on one model: "lo" (listed first) fails most complex cases, "hi" passes all.
    jobs = []
    for i in range(72):
        for arm, ok, cost in (("lo", i % 4 == 0, 0.1), ("hi", True, 1.0)):
            item = tiered(f"x{i}", arm, "complex", ok=ok, cost=cost)
            item["steps"][0]["model"] = "shared"
            jobs.append(item)
    report = bench.benchmark_report(jobs, "run-1", arms=["lo", "hi"])
    assert report["tiers"]["complex"]["recommendation"]["arm"] == "hi"
    context = prod.benchmark_context(report, jobs)
    result = prod.production_comparison(report, many(30, "complex", "shared"), context)

    shared = row(result, "complex", "shared")
    assert shared["benchmark_arms"] == ["lo", "hi"]
    assert shared["recommended"] is True
    # The recommended arm's own benchmark results, not the first arm's.
    assert shared["benchmark"]["arm"] == "hi"
    assert shared["benchmark"]["success_rate"]["rate"] == 1.0
    # Production on the shared model is neither arm's: no difference is drawn.
    assert shared["difference"] is None
    assert "ambiguous_join" in shared["flags"] and "inconsistent" not in shared["flags"]
    complex_ = proposal(result, "complex")
    assert complex_["status"] == "no_change"  # production already runs "shared"
    assert any("Another benchmark arm ran this model" in r for r in complex_["reasons"])

    # With another incumbent, the route is held rather than proposed on mixed evidence.
    moved = prod.production_comparison(report, many(30, "complex", "m-other"), context)
    held = proposal(moved, "complex")
    assert held["status"] == "hold"
    assert held["rollback"]["floor_basis"] == "current_production"


def test_a_recommendation_without_a_model_or_an_arm_is_not_proposed():
    report = bench.benchmark_report(tier_run(n=72), "run-1")
    context = prod.benchmark_context(report, [], None)
    report["tiers"]["routine"]["recommendation"]["model"] = None
    report["tiers"]["complex"]["recommendation"] = None
    result = prod.production_comparison(report, [], context)
    assert proposal(result, "routine")["status"] == "hold"
    complex_ = proposal(result, "complex")
    assert complex_["status"] == "none"
    assert complex_["reasons"] == ["The benchmark names no arm for this tier."]


def test_a_descriptive_only_tier_proposes_nothing_and_says_why():
    jobs = tier_run(n=72, graded=False)
    result = compare(jobs, many(25, "routine", "m-dear"))
    routine = proposal(result, "routine")
    assert routine["recommended"]["basis"] == "descriptive_only"
    assert routine["status"] == "none"
    assert any("Merge readiness" in reason for reason in routine["reasons"])


def test_a_benchmark_without_tiers_has_nothing_to_compare():
    jobs = [tiered(f"c{i}", arm, None, ok=True, cost=0.1) for i in range(3) for arm in "ab"]
    result = compare(jobs, many(3, "routine", "m-a"), arms=["a", "b"])
    assert result["proposals"] == []
    assert any("no difficulty tiers" in w for w in result["warnings"])
    assert row(result, "routine", "m-a")["population"] == "production_only"


# --------------------------------------------------------------------------- #
# The API
# --------------------------------------------------------------------------- #


@pytest.fixture
def table() -> FakeTable:
    return FakeTable()


@pytest.fixture
async def client(table) -> AsyncIterator[httpx.AsyncClient]:
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(agent_jobs.router, prefix="/api/v1")
    application.dependency_overrides[agent_jobs.get_agent_job_store] = lambda: AgentJobStore(table)
    application.dependency_overrides[agent_jobs.get_optional_bench_store] = lambda: None
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


#: The end of the window these fixtures' jobs finished in (2026-11-20 and 21).
END_OF_NOVEMBER = datetime(2026, 11, 30, tzinfo=UTC)


async def test_the_api_compares_a_run_with_production_in_its_window(client, table, monkeypatch):
    # The run's own jobs are read over its report's default window, the 30 days up to
    # now. Read against the real clock, the run fell out of it a month after these
    # fixtures were written: "now" is the end of their November instead.
    window_until_now = agent_jobs._window
    monkeypatch.setattr(
        agent_jobs,
        "_window",
        lambda since, until: window_until_now(since, until or END_OF_NOVEMBER),
    )
    store = AgentJobStore(table)
    for job in tier_run(n=20):
        # Re-store each benchmark job through the same path the ingest takes.
        event = JobFinished.model_validate(
            {
                **detail(jobId=job["job_id"]),
                "routing": {"source": "fixed", "assessedTier": job["routing"]["assessed_tier"]},
                "tags": {
                    "benchmarkId": "run-1",
                    "taskId": job["tags"]["task_id"],
                    "team": job["tags"]["team"],
                },
                "steps": [{"kind": "implement", "model": job["steps"][0]["model"]}],
            }
        )
        store.put(event, received_at=RECEIVED)
    for i in range(5):
        store.put(
            JobFinished.model_validate(production_detail(i, "routine", "m-dear")),
            received_at=RECEIVED,
        )
    window = {"since": "2026-11-01T00:00:00Z", "until": "2026-11-30T00:00:00Z"}
    response = await client.get(
        "/api/v1/agent-jobs/benchmarks/run-1/production", params={**window, "kind": "implement"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["benchmark_id"] == "run-1"
    assert body["window"]["since"] == "2026-11-01T00:00:00+00:00"
    assert body["benchmark_window"]["until"]
    assert body["truncated"] is False
    # The run's own jobs finished in the production window too: counted, never pooled.
    assert body["production"]["excluded"]["benchmark"] == 80
    assert row(body, "routine", "m-dear")["production"]["decided"] == 5
    assert all(p["applied"] is False for p in body["proposals"])

    # A production window that leaves the jobs out sees none of them.
    early = await client.get(
        "/api/v1/agent-jobs/benchmarks/run-1/production",
        params={"since": "2026-10-01T00:00:00Z", "until": "2026-10-30T00:00:00Z"},
    )
    assert early.json()["coverage"]["joinable"] == 0

    monkeypatch.setattr(AgentJobStore, "between", lambda self, s, u: ([], True))
    missing = await client.get("/api/v1/agent-jobs/benchmarks/run-1/production")
    assert missing.status_code == 404


async def test_the_api_warns_when_the_read_was_truncated(client, table, monkeypatch):
    jobs = tier_run(n=2)
    monkeypatch.setattr(AgentJobStore, "between", lambda self, s, u: (jobs, True))
    body = (await client.get("/api/v1/agent-jobs/benchmarks/run-1/production")).json()
    assert body["truncated"] is True
    assert any("Narrow them" in w for w in body["warnings"])
