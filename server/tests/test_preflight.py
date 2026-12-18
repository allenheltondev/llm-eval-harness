"""A benchmark's preflight: cells, validation, availability, cost and the dispatch gate (#97)."""

from __future__ import annotations

import copy
import functools
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.agentjobs import benches as bench_mod
from nimbus.agentjobs.benches import BenchStore, add_arm, add_case, cell_key, freeze_cases
from nimbus.agentjobs.preflight import (
    INCOMPATIBLE_BASE,
    MIN_SIGNIFICANT_CASES,
    SMALL_SAMPLE_CASES,
    PlanChangedError,
    PreflightBlockedError,
    PreflightUnacknowledgedError,
    acknowledgement,
    agent_history,
    case_validation,
    estimate,
    plan_hash,
    preflight,
    require_clearance,
    require_plan,
)
from nimbus.agentjobs.schemas import JobFinished
from nimbus.agentjobs.store import AgentJobStore, build_item, record_of
from nimbus.errors import register_exception_handlers
from nimbus.routers import agent_jobs, benches
from tests.fake_table import FakeTable
from tests.test_agentjobs import detail
from tests.test_benches import HIDDEN, SHA, VAL, FakeUpdraft, bench, catalog

BASE_SHA = "b" * 40
OTHER = "c" * 40


def job(agent: str, cost: float | None, *, n: int = 0, duration: float = 600, **extra: Any):
    """A stored implement job credited to ``agent``."""
    telemetry = {"inputTokens": 10} if cost is None else {"costUsd": cost}
    body = detail(
        jobId=f"{agent}-{n}-{cost}",
        steps=[{"kind": "implement", "agent": agent, "adapter": "claude", "model": "m"}],
        telemetry=telemetry,
        durationSeconds=duration,
        **extra,
    )
    return record_of(build_item(JobFinished.model_validate(body)))


def planned(cases: int = 1, *, judge: str | None = "judge", **case: Any) -> dict[str, Any]:
    b = bench(judge=judge)
    b = add_arm(b, "flash-low", "flash", catalog())
    b = add_arm(b, "baseline", "sonnet", catalog())
    for i in range(cases):
        b = add_case(b, {"id": f"c{i}", "issue": 17, "hidden_tests": HIDDEN, **case}, catalog())
    return b


def valid(b: dict[str, Any], *, status: str = "valid", base: str = BASE_SHA, **v: Any):
    """Every case of ``b`` pinned to ``base`` and validated there with ``status``."""
    b = copy.deepcopy(b)
    for c in b["cases"]:
        c["base_sha"] = BASE_SHA
        c["validation"] = {
            "id": VAL,
            "state": "finished",
            "base": base,
            "reference": OTHER,
            "hidden_sha": SHA,
            "result": {"status": status},
            **v,
        }
    return b


def run(b: dict[str, Any], done: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    kwargs.setdefault("catalog", catalog())
    kwargs.setdefault("history", agent_history([], b["arms"].values()))
    return preflight(b, done or {}, **kwargs)


def codes(result: dict[str, Any], kind: str) -> list[str]:
    return [issue["code"] for issue in result[kind]]


# --------------------------------------------------------------------------- #
# Cells and the sample
# --------------------------------------------------------------------------- #


def test_the_planned_cells_and_sample_size():
    result = run(valid(planned(3)))
    assert result["cells"] == {
        "total": 6,
        "dispatched": 0,
        "refused": 0,
        "unsent": 6,
        "to_send": 6,
        "per_arm": {
            "flash-low": {"agent": "flash", "total": 3, "to_send": 3},
            "baseline": {"agent": "sonnet", "total": 3, "to_send": 3},
        },
    }
    assert result["sample"] == {"cases": 3, "arms": 2, "trials": 1, "trials_per_arm": 3}
    assert result["ready"] is True


def test_a_resumed_run_sends_and_costs_only_what_is_left():
    b = valid(planned(2))
    done = {
        cell_key("c0", "flash-low", None): {"status": 202},
        cell_key("c0", "baseline", None): {"status": 202},
        cell_key("c1", "flash-low", None): {"status": 409, "disposition": "nope"},
    }
    history = agent_history([job("flash", 2.0), job("sonnet", 4.0, n=1)], ["flash", "sonnet"])
    result = run(b, done, history=history)
    assert {k: result["cells"][k] for k in ("dispatched", "refused", "unsent", "to_send")} == {
        "dispatched": 2,
        "refused": 1,
        "unsent": 1,
        "to_send": 2,
    }
    assert result["estimates"]["per_arm"]["flash-low"]["cells"] == 1
    assert result["estimates"]["total"]["cost_usd"] == pytest.approx(6.0)


def test_a_case_already_dispatched_everywhere_raises_no_warning():
    b = planned(1)  # never validated, never pinned
    done = {cell_key("c0", arm, None): {"status": 202} for arm in b["arms"]}
    result = run(b, done)
    assert "validation_unvalidated" not in codes(result, "warnings")
    assert "unpinned_base" not in codes(result, "warnings")
    assert result["cells"]["to_send"] == 0


def test_trials_multiply_the_cells():
    b = valid(planned(1))
    b["trials"] = 3
    result = run(b, {cell_key("c0", "baseline", 2): {"status": 202}})
    assert result["cells"]["total"] == 6 and result["cells"]["to_send"] == 5
    assert result["sample"]["trials_per_arm"] == 3


def test_a_small_sample_is_a_warning_that_says_how_small():
    tiny = run(valid(planned(MIN_SIGNIFICANT_CASES - 1)))
    (warning,) = [w for w in tiny["warnings"] if w["code"] == "small_sample"]
    assert "no difference between arms can be significant" in warning["message"]
    some = run(valid(planned(MIN_SIGNIFICANT_CASES)))
    (warning,) = [w for w in some["warnings"] if w["code"] == "small_sample"]
    assert "only a large difference" in warning["message"]
    assert "small_sample" not in codes(run(valid(planned(SMALL_SAMPLE_CASES))), "warnings")


# --------------------------------------------------------------------------- #
# Blockers: an invalid spec
# --------------------------------------------------------------------------- #


def test_no_arms_or_cases_blocks():
    result = run(bench())
    assert codes(result, "blockers") == ["no_arms", "no_cases"]
    assert result["ready"] is False


def test_too_many_cells_blocks():
    assert "too_many_cells" in codes(run(valid(planned(2)), max_cells=3), "blockers")


def test_hidden_tests_without_a_pinned_commit_block():
    b = valid(planned(1))
    del b["cases"][0]["hidden_tests"]["sha"]
    assert "hidden_tests_unpinned" in codes(run(b), "blockers")


def test_hidden_tests_on_a_public_repository_block():
    assert "hidden_tests_need_private_repo" in codes(
        run(valid(planned(1)), catalog=catalog(private=False)), "blockers"
    )


def test_the_judge_as_an_arm_blocks():
    b = valid(planned(1))
    b["arms"]["judged"] = "judge"
    assert "judge_is_arm" in codes(run(b), "blockers")


def test_a_repository_updraft_no_longer_benchmarks_blocks():
    result = run(valid(planned(1)), catalog=catalog(repository="acme/other"))
    assert "repository_changed" in codes(result, "blockers")
    assert result["availability"]["arms"] == {"flash-low": "unknown", "baseline": "unknown"}


def test_a_missing_workflow_blocks():
    assert "workflow_missing" in codes(
        run(valid(planned(1)), catalog=catalog(workflows=[])), "blockers"
    )


# --------------------------------------------------------------------------- #
# Agents and the pinned config
# --------------------------------------------------------------------------- #


def test_a_missing_agent_or_judge_on_the_pinned_config_blocks():
    gone = catalog()
    gone["workflows"][0]["builders"] = [gone["workflows"][0]["builders"][1]]
    gone["workflows"][0]["judges"] = []
    result = run(valid(planned(1)), catalog=gone)
    assert codes(result, "blockers") == ["agent_missing", "judge_missing"]
    assert result["blockers"][0]["subjects"] == ["flash-low"]
    assert result["availability"] == {
        "config_version": {"pinned": 7, "active": 7},
        "arms": {"flash-low": "missing", "baseline": "available"},
        "judge": "missing",
    }


def test_a_changed_config_cannot_vouch_for_the_agents_so_it_warns():
    gone = catalog(configVersion=8)
    gone["workflows"][0]["builders"] = []
    result = run(valid(planned(1)), catalog=gone)
    assert result["blockers"] == []
    assert "config_changed" in codes(result, "warnings")
    assert result["availability"]["config_version"] == {"pinned": 7, "active": 8}
    assert set(result["availability"]["arms"].values()) == {"unknown"}


def test_an_unreadable_catalog_warns_and_checks_nothing_it_holds():
    result = run(valid(planned(1)), catalog=None)
    assert "catalog_unavailable" in codes(result, "warnings")
    assert result["availability"]["judge"] == "unknown"
    assert result["blockers"] == []


def test_a_bench_without_a_judge_has_no_judge_to_check():
    result = run(valid(planned(1, judge=None)))
    assert result["availability"]["judge"] is None


# --------------------------------------------------------------------------- #
# Validation, bases and hidden suites
# --------------------------------------------------------------------------- #


def test_validation_coverage_counts_every_case():
    b = valid(planned(3))
    b["cases"][1]["validation"] = {"id": VAL, "state": "pending"}
    b["cases"][2]["hidden_tests"] = None
    result = run(b)
    assert result["validation"]["cases"] == {
        "c0": "valid",
        "c1": "pending",
        "c2": "no_hidden_tests",
    }
    assert result["validation"]["coverage"]["valid"] == 1
    assert result["validation"]["coverage"]["no_hidden_tests"] == 1
    assert "validation_pending" in codes(result, "warnings")


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({"hidden_sha": OTHER}, "stale"),  # another hidden suite
        ({"base": OTHER}, "stale"),  # another base than the pinned one
        ({"result": {"status": "fails_on_reference"}}, "failed"),
        ({"result": {"status": "passes_on_base"}}, INCOMPATIBLE_BASE),
    ],
)
def test_a_validation_holds_only_for_its_suite_and_base(change, status):
    b = valid(planned(1), **change)
    assert case_validation(b["cases"][0]) == status


def test_a_stale_validation_warns():
    result = run(valid(planned(1), hidden_sha=OTHER))
    (warning,) = [w for w in result["warnings"] if w["code"] == "validation_stale"]
    assert warning["subjects"] == ["c0"]
    assert result["blockers"] == []


def test_hidden_tests_passing_at_the_pinned_base_block():
    result = run(valid(planned(1), status="passes_on_base"))
    assert codes(result, "blockers") == ["incompatible_base"]


def test_hidden_tests_passing_at_another_base_of_an_unpinned_case_only_warn():
    b = valid(planned(1), status="passes_on_base")
    b["cases"][0]["base_sha"] = None
    result = run(b)
    assert result["blockers"] == []
    assert {"validation_failed", "unpinned_base"} <= set(codes(result, "warnings"))


def test_a_status_given_by_the_caller_wins():
    result = run(planned(1), validation={"c0": "valid"})
    assert result["validation"]["cases"] == {"c0": "valid"}


def test_a_hidden_ref_that_moved_or_vanished_warns():
    moved = run(
        valid(planned(1)), catalog=catalog(hiddenRefs=[{"ref": HIDDEN["ref"], "sha": OTHER}])
    )
    assert "hidden_ref_moved" in codes(moved, "warnings")
    gone = run(valid(planned(1)), catalog=catalog(hiddenRefs=[]))
    assert "hidden_ref_gone" in codes(gone, "warnings")
    # A truncated list cannot say a ref is gone.
    unknown = run(valid(planned(1)), catalog=catalog(hiddenRefs=[], hiddenRefsTruncated=True))
    assert "hidden_ref_gone" not in codes(unknown, "warnings")


# --------------------------------------------------------------------------- #
# Cost
# --------------------------------------------------------------------------- #


def test_history_counts_the_agents_own_implement_jobs_benchmark_jobs_first():
    jobs = [
        job("flash", 1.0, n=1),
        job("flash", 3.0, n=2),
        job("flash", 100.0, n=3, kind="review"),
        job("other", 9.0, n=4),
        job("sonnet", 5.0, n=5, benchmark={"runId": "r", "caseId": "c", "arm": "a"}),
        job("sonnet", 50.0, n=6),
        job("flash", 7.0, n=7, stack="nimbus-smoke-x"),
    ]
    history = agent_history(jobs, ["flash", "sonnet", "nobody"])
    assert history["flash"]["source"] == "all" and history["flash"]["jobs"] == 2
    assert history["flash"]["mean_cost_usd"] == pytest.approx(2.0)
    assert history["sonnet"]["source"] == "benchmark" and history["sonnet"]["jobs"] == 1
    assert history["sonnet"]["mean_cost_usd"] == pytest.approx(5.0)
    assert history["nobody"] == {
        "source": None,
        "jobs": 0,
        "costed": 0,
        "mean_cost_usd": None,
        "sd_cost_usd": None,
        "timed": 0,
        "mean_duration_ms": None,
        "duration_ms_p50": None,
        "duration_ms_p90": None,
    }


def test_partial_pricing_never_counts_a_missing_cost_as_zero():
    jobs = [job("flash", 2.0, n=1), job("flash", 4.0, n=2), job("flash", None, n=3)]
    history = agent_history(jobs, ["flash", "sonnet"])
    assert history["flash"]["jobs"] == 3 and history["flash"]["costed"] == 2
    # The mean is over the jobs that reported a cost: 3.0, not 2.0.
    assert history["flash"]["mean_cost_usd"] == pytest.approx(3.0)
    result = run(valid(planned(2)), history=history)
    flash = result["estimates"]["per_arm"]["flash-low"]
    assert flash["cost_usd"] == pytest.approx(6.0)
    assert flash["coverage"] == {"jobs": 3, "costed": 2}
    assert "partial_cost" in codes(result, "warnings")
    # sonnet has no history: the total is not known, but what is known is said.
    total = result["estimates"]["total"]
    assert total["cost_usd"] is None and total["interval"] is None
    assert total["known_cost_usd"] == pytest.approx(6.0)
    assert total["unknown_arms"] == ["baseline"]
    (unknown,) = [w for w in result["warnings"] if w["code"] == "unknown_cost"]
    assert unknown["subjects"] == ["baseline"]
    assert result["estimates"]["coverage"] == {
        "cells": 4,
        "cells_estimated": 2,
        "jobs": 3,
        "costed": 2,
    }


def test_jobs_with_no_cost_at_all_leave_the_arm_unknown():
    history = agent_history([job("flash", None, n=1), job("sonnet", 1.0, n=2)], ["flash", "sonnet"])
    result = run(valid(planned(1)), history=history)
    assert result["estimates"]["per_arm"]["flash-low"]["cost_usd"] is None
    assert result["estimates"]["total"]["cost_usd"] is None


def test_a_fully_costed_estimate_has_a_total_and_an_interval():
    jobs = [job("flash", c, n=i) for i, c in enumerate([1.0, 2.0, 3.0])] + [
        job("sonnet", c, n=10 + i, duration=1200) for i, c in enumerate([4.0, 6.0])
    ]
    history = agent_history(jobs, ["flash", "sonnet"])
    result = run(valid(planned(4)), history=history)
    assert [w["code"] for w in result["warnings"] if "cost" in w["code"]] == []
    total = result["estimates"]["total"]
    assert total["cost_usd"] == pytest.approx(4 * 2.0 + 4 * 5.0)
    low, high = total["interval"]
    assert 0 <= low < total["cost_usd"] < high
    flash = result["estimates"]["per_arm"]["flash-low"]
    assert flash["interval"][0] < 8.0 < flash["interval"][1]
    assert result["estimates"]["per_arm"]["baseline"]["duration_ms_p50"] == 1_200_000
    assert result["estimates"]["job_ms"] == pytest.approx(4 * 600_000 + 4 * 1_200_000)


def test_one_costed_job_gives_an_estimate_without_an_interval():
    out = estimate({"a": 3}, {"a": "x"}, agent_history([job("x", 2.0)], ["x"]))
    assert out["per_arm"]["a"]["cost_usd"] == pytest.approx(6.0)
    assert out["per_arm"]["a"]["interval"] is None
    assert out["total"]["cost_usd"] == pytest.approx(6.0) and out["total"]["interval"] is None


def test_an_arm_with_nothing_left_to_send_costs_nothing():
    out = estimate({"a": 0}, {"a": "x"}, agent_history([], ["x"]))
    assert out["total"] == {
        "cost_usd": 0,
        "known_cost_usd": 0,
        "unknown_arms": [],
        "interval": [0.0, 0.0],
    }
    known = estimate({"a": 0}, {"a": "x"}, agent_history([job("x", 2.0)], ["x"]))
    assert known["per_arm"]["a"]["interval"] == [0.0, 0.0]


# --------------------------------------------------------------------------- #
# Acknowledging
# --------------------------------------------------------------------------- #


def test_the_acknowledgement_names_the_warnings_not_their_wording():
    a = [{"code": "x", "message": "1 case", "subjects": ["c1"]}]
    b = [{"code": "x", "message": "a different message", "subjects": ["c1"]}]
    c = [{"code": "x", "message": "1 case", "subjects": ["c2"]}]
    assert acknowledgement([]) is None
    assert acknowledgement(a) == acknowledgement(b) != acknowledgement(c)


def test_clearance_refuses_blockers_and_unacknowledged_warnings():
    blocked = run(bench())
    with pytest.raises(PreflightBlockedError):
        require_clearance(blocked, blocked["acknowledge"], blocked["plan"])
    warned = run(planned(1))
    assert warned["acknowledge"]
    with pytest.raises(PreflightUnacknowledgedError) as caught:
        require_clearance(warned, None, warned["plan"])
    assert caught.value.detail["acknowledge"] == warned["acknowledge"]
    with pytest.raises(PreflightUnacknowledgedError):
        require_clearance(warned, "stale-token", warned["plan"])
    require_clearance(warned, warned["acknowledge"], warned["plan"])
    require_clearance({"blockers": [], "acknowledge": None, "plan": "p"}, None, "p")
    with pytest.raises(PlanChangedError) as changed:
        require_clearance(warned, warned["acknowledge"], None)
    assert changed.value.detail == {"plan": warned["plan"]}


def test_the_plan_is_what_reaches_updraft():
    b = valid(planned(2))
    same = copy.deepcopy(b)
    same["cases"][0]["tags"] = ["new-tag"]
    same["cases"][0]["validation"] = None
    same["version"] += 3
    assert plan_hash(same) == plan_hash(b)
    for change in (
        lambda x: x["arms"].update(extra="sonnet"),
        lambda x: x["cases"].pop(),
        lambda x: x["cases"][0].update(base_sha=OTHER),
        lambda x: x["cases"][0]["hidden_tests"].update(sha=OTHER),
        lambda x: x.update(trials=2),
    ):
        other = copy.deepcopy(b)
        change(other)
        assert plan_hash(other) != plan_hash(b)
    # The acknowledgement is for one plan: the same warnings on another need confirming again.
    warnings = [{"code": "x", "message": "m", "subjects": []}]
    assert acknowledgement(warnings, "a") != acknowledgement(warnings, "b")
    require_plan(b, plan_hash(b))
    with pytest.raises(PlanChangedError):
        require_plan(b, plan_hash(same | {"trials": 3}))


def test_a_freeze_that_lost_a_race_rechecks_the_plan_it_read_again():
    table = FakeTable()
    store = BenchStore(table)
    b = store.create(valid(planned(1)))
    cleared = plan_hash(b)
    # Someone appends after the dispatch read the bench, before it froze it.
    store.save(add_case(b, {"id": "late", "issue": 17}, catalog()), expected_version=b["version"])
    with pytest.raises(PlanChangedError):
        freeze_cases(b, store, lambda current: require_plan(current, cleared))
    assert "frozen_cases" not in store.require("pilot")


# --------------------------------------------------------------------------- #
# The routes
# --------------------------------------------------------------------------- #


class RecordingTable(FakeTable):
    """A table that counts every write."""

    def __init__(self) -> None:
        super().__init__()
        self.writes = 0

    def put_item(self, **kwargs: Any) -> dict[str, Any]:
        self.writes += 1
        return super().put_item(**kwargs)

    def delete_item(self, **kwargs: Any) -> dict[str, Any]:
        self.writes += 1
        return super().delete_item(**kwargs)


@pytest.fixture
def table() -> RecordingTable:
    return RecordingTable()


@pytest.fixture
def updraft() -> FakeUpdraft:
    return FakeUpdraft()


def _app(table: FakeTable, updraft: FakeUpdraft, jobs: bool = True) -> FastAPI:
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(benches.router, prefix="/api/v1")
    application.dependency_overrides[benches.get_bench_store] = lambda: BenchStore(table)
    application.dependency_overrides[benches.get_updraft] = updraft.client
    application.dependency_overrides[agent_jobs.get_agent_job_store] = (
        (lambda: AgentJobStore(table)) if jobs else (lambda: None)
    )
    return application


@pytest.fixture
async def client(table, updraft) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=_app(table, updraft))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


async def _built(client: httpx.AsyncClient, table: FakeTable) -> None:
    await client.post("/api/v1/benches", json={"run_id": "pilot", "workflow": "build"})
    await client.post("/api/v1/benches/pilot/arms", json={"name": "flash-low", "agent": "flash"})
    await client.post(
        "/api/v1/benches/pilot/cases", json={"id": "c0", "issue": 17, "hidden_tests": HIDDEN}
    )
    now = datetime.now(UTC)
    event = JobFinished.model_validate(
        detail(
            jobId="old",
            finishedAt=now.isoformat(),
            steps=[{"kind": "implement", "agent": "flash"}],
            telemetry={"costUsd": 2.5},
        )
    )
    AgentJobStore(table).put(event, received_at=now)


def _posts(updraft: FakeUpdraft) -> list[httpx.Request]:
    return [r for r in updraft.requests if r.method != "GET"]


async def test_the_preflight_writes_nothing_and_dispatches_nothing(client, table, updraft):
    await _built(client, table)
    writes, posts = table.writes, len(_posts(updraft))
    before = (await client.get("/api/v1/benches/pilot")).json()
    response = await client.post("/api/v1/benches/pilot/preflight")
    assert response.status_code == 200
    result = response.json()
    assert result["cells"]["to_send"] == 1
    assert result["estimates"]["per_arm"]["flash-low"]["cost_usd"] == pytest.approx(2.5)
    assert {"validation_unvalidated", "unpinned_base", "small_sample"} <= set(
        codes(result, "warnings")
    )
    assert (table.writes, len(_posts(updraft))) == (writes, posts)
    after = (await client.get("/api/v1/benches/pilot")).json()
    assert after == before and "frozen_cases" not in after
    assert (await client.post("/api/v1/benches/nope/preflight")).status_code == 404


async def _dispatch(client: httpx.AsyncClient, **body: Any) -> httpx.Response:
    return await client.post("/api/v1/benches/pilot/dispatch", json=body)


async def test_a_dispatch_must_name_its_plan_and_acknowledge_the_warnings(client, table, updraft):
    await _built(client, table)
    plan = (await client.post("/api/v1/benches/pilot/preflight")).json()["plan"]
    writes = table.writes
    unplanned = await _dispatch(client, **{"pass": "p1"})
    assert unplanned.status_code == 409
    assert unplanned.json()["error"]["code"] == "preflight_plan_changed"
    refused = await _dispatch(client, **{"pass": "p1", "plan": plan})
    assert refused.status_code == 409
    body = refused.json()["error"]
    assert body["code"] == "preflight_unacknowledged"
    # Nothing sent, nothing written: the cases are not even frozen.
    assert table.writes == writes and _posts(updraft) == []
    stale = await _dispatch(client, **{"pass": "p1", "plan": plan, "acknowledge": "0" * 16})
    assert stale.status_code == 409
    token = body["detail"]["acknowledge"]
    sent = await _dispatch(client, **{"pass": "p1", "plan": plan, "acknowledge": token})
    assert sent.status_code == 200 and len(sent.json()["sent"]) == 1
    # A later batch of the same pass, under the same plan, goes on without asking again.
    again = await _dispatch(client, **{"pass": "p1", "plan": plan})
    assert again.status_code == 200 and again.json()["remaining"] == 0


async def test_an_append_between_preflight_and_dispatch_is_refused(client, table, updraft):
    await _built(client, table)
    checked = (await client.post("/api/v1/benches/pilot/preflight")).json()
    await client.post("/api/v1/benches/pilot/arms", json={"name": "baseline", "agent": "sonnet"})
    writes = table.writes
    response = await _dispatch(
        client, **{"pass": "p", "plan": checked["plan"], "acknowledge": checked["acknowledge"]}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "preflight_plan_changed"
    assert table.writes == writes and _posts(updraft) == []


async def test_an_append_between_preflight_and_freeze_is_refused(table, updraft):
    class RacingStore(BenchStore):
        """Someone appends a case just as the dispatch saves its freeze."""

        raced = False

        def save(self, bench: dict[str, Any], *, expected_version: int) -> dict[str, Any]:
            if "frozen_cases" in bench and not RacingStore.raced:
                RacingStore.raced = True
                current = self.require(bench["run_id"])
                late = add_case(current, {"id": "late", "issue": 17}, catalog())
                super().save(late, expected_version=current["version"])
            return super().save(bench, expected_version=expected_version)

    application = _app(table, updraft)
    application.dependency_overrides[benches.get_bench_store] = lambda: RacingStore(table)
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        await _built(ac, table)
        checked = (await ac.post("/api/v1/benches/pilot/preflight")).json()
        response = await _dispatch(
            ac, **{"pass": "p", "plan": checked["plan"], "acknowledge": checked["acknowledge"]}
        )
        assert RacingStore.raced
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "preflight_plan_changed"
        assert _posts(updraft) == []
        assert "frozen_cases" not in (await ac.get("/api/v1/benches/pilot")).json()


async def test_an_append_between_batches_stops_the_pass(client, table, updraft, monkeypatch):
    monkeypatch.setattr(benches, "run_bench", functools.partial(bench_mod.run_bench, batch=1))
    await _built(client, table)
    await client.post("/api/v1/benches/pilot/cases", json={"id": "c1", "issue": 17})
    checked = (await client.post("/api/v1/benches/pilot/preflight")).json()
    cleared = {"pass": "p", "plan": checked["plan"], "acknowledge": checked["acknowledge"]}
    first = await _dispatch(client, **cleared)
    assert first.json()["remaining"] == 1
    await client.post("/api/v1/benches/pilot/arms", json={"name": "baseline", "agent": "sonnet"})
    posts = len(_posts(updraft))
    stopped = await _dispatch(client, **{"pass": "p", "plan": checked["plan"]})
    assert stopped.status_code == 409
    assert stopped.json()["error"]["code"] == "preflight_plan_changed"
    # Naming the new plan without its preflight is a new clearance, not the pass going on.
    fresh = (await client.post("/api/v1/benches/pilot/preflight")).json()
    unconfirmed = await _dispatch(client, **{"pass": "p", "plan": fresh["plan"]})
    assert unconfirmed.json()["error"]["code"] == "preflight_unacknowledged"
    assert len(_posts(updraft)) == posts
    resumed = await _dispatch(
        client, **{"pass": "p", "plan": fresh["plan"], "acknowledge": fresh["acknowledge"]}
    )
    assert resumed.status_code == 200 and len(resumed.json()["sent"]) == 1


async def test_a_blocked_dispatch_sends_and_writes_nothing(client, table, updraft):
    await _built(client, table)
    updraft.catalog["workflows"][0]["builders"] = []
    checked = (await client.post("/api/v1/benches/pilot/preflight")).json()
    assert checked["ready"] is False and codes(checked, "blockers") == ["agent_missing"]
    writes = table.writes
    response = await _dispatch(
        client, **{"pass": "p", "plan": checked["plan"], "acknowledge": checked["acknowledge"]}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "preflight_blocked"
    assert table.writes == writes and _posts(updraft) == []


async def test_an_unreadable_catalog_is_a_warning_in_the_preflight(client, table, updraft):
    await _built(client, table)
    updraft.catalog = None  # type: ignore[assignment]

    def broken(request: httpx.Request) -> httpx.Response:
        updraft.requests.append(request)
        return httpx.Response(503, json={})

    updraft.handler = broken  # type: ignore[method-assign]
    result = (await client.post("/api/v1/benches/pilot/preflight")).json()
    assert "catalog_unavailable" in codes(result, "warnings")


async def test_without_stored_jobs_every_cost_is_unknown(table, updraft):
    transport = httpx.ASGITransport(app=_app(table, updraft, jobs=False))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        await _built(ac, table)
        result = (await ac.post("/api/v1/benches/pilot/preflight")).json()
        assert result["estimates"]["total"]["cost_usd"] is None
        assert "unknown_cost" in codes(result, "warnings")
        history = await ac.get("/api/v1/benchmark-cost-history", params={"agent": "flash"})
        assert history.status_code == 400


async def test_the_cost_history_route_serves_each_agent(client, table):
    await _built(client, table)
    response = await client.get(
        "/api/v1/benchmark-cost-history", params=[("agent", "flash"), ("agent", "nobody")]
    )
    body = response.json()
    assert body["history_days"] == 90
    assert body["agents"]["flash"]["mean_cost_usd"] == pytest.approx(2.5)
    assert body["agents"]["nobody"]["jobs"] == 0
