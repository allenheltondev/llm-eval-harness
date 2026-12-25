"""Savings curve and shortlist adjustment (#119)."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import httpx
import pytest
from fastapi import FastAPI

from nimbus.config import Settings
from nimbus.errors import NotFoundError, register_exception_handlers
from nimbus.evals.optimize_curve import (
    MAX_ESTIMATE_EVALUATIONS,
    accept_curve_response,
    adjust_shortlist,
    build_savings_curve,
    curve_inputs_from_history,
)
from nimbus.evals.optimize_history import OptimizeHistoryError
from nimbus.routers import runs
from nimbus.schemas.runs import EvaluationDetail
from nimbus.store import db
from nimbus.store.repo import get_history_repo

CASES = [
    {"id": "a", "cost_usd": 1.0, "runtime_s": 10.0, "tags": ["billing"]},
    {"id": "b", "cost_usd": 1.0, "runtime_s": 10.0, "tags": ["hours"]},
    {"id": "c", "cost_usd": 2.0, "runtime_s": None},
]


def comparison(comparison_id: str, ts: str, *failed: str, **extra) -> dict:
    return {
        "id": comparison_id,
        "ts": ts,
        "reference": {"a": "passed", "b": "passed", "c": "passed"},
        "candidate": {cid: "failed" if cid in failed else "passed" for cid in "abc"},
        **extra,
    }


HISTORY = [
    comparison("t1", "2026-01-01", "a"),
    comparison("t2", "2026-01-02", "a"),
    comparison("t3", "2026-01-03", "b"),
    comparison("h1", "2026-02-01", "a"),
    comparison("h2", "2026-02-02", "b"),
    comparison("h3", "2026-02-03", "c"),
]
SPLIT = "2026-02-01"


def curve(budgets, **kwargs) -> dict:
    return build_savings_curve(HISTORY, cases=CASES, split_at=SPLIT, budgets=budgets, **kwargs)


def test_every_point_shares_the_split_and_the_full_suite_is_included() -> None:
    result = curve([{"max_cases": 1}, {"label": "two", "max_cases": 2}], request_id=4)
    one, two, full = result["points"]
    assert result["training"]["comparison_ids"] == ["t1", "t2", "t3"]
    assert result["heldout"]["comparison_ids"] == ["h1", "h2", "h3"]
    assert (one["label"], two["label"], full["label"]) == ("≤1 cases", "two", "full_suite")
    assert one["selected_ids"] == ["a"]
    assert one["detection"] == {"detected": 1, "total": 3, "rate": 1 / 3}
    assert one["missed_regression_ids"] == ["h2", "h3"]
    assert one["missed_case_ids"] == ["b", "c"]
    assert (two["cost_usd"], two["runtime_s"]) == (2.0, 20.0)
    assert full["selected_ids"] == ["a", "b", "c"]
    assert full["detection"]["rate"] == 1.0
    assert (full["cost_usd"], full["runtime_s"]) == (4.0, None)
    assert result["request_id"] == 4
    assert result["is_independent_validation"] is False
    json.dumps(result)


def test_table_agrees_with_points() -> None:
    result = curve([{"max_cases": 1}, {"max_cases": 0}, {"max_cost_usd": 0.5}])
    assert len(result["table"]) == len(result["points"])
    for row, point in zip(result["table"], result["points"], strict=True):
        assert {key: row[key] for key in point} == point
        assert row["detected"] == point["detection"]["detected"]
        assert row["total"] == point["detection"]["total"]
        assert row["detection_rate"] == point["detection"]["rate"]
        assert point["case_count"] == len(point["selected_ids"])


def test_selection_uses_training_data_alone() -> None:
    changed = [*HISTORY[:3], comparison("h9", "2026-02-09", "c")]
    other = build_savings_curve(changed, cases=CASES, split_at=SPLIT, budgets=[{"max_cases": 1}])
    assert (
        other["points"][0]["selected_ids"] == curve([{"max_cases": 1}])["points"][0]["selected_ids"]
    )


@pytest.mark.parametrize(
    ("budget", "options", "code"),
    [
        ({"max_cases": 1}, {"pinned_ids": ["a", "b"]}, "pins_exceed_budget"),
        ({"max_cases": 2}, {"pinned_ids": ["nope"]}, "unknown_pin"),
        ({"max_runtime_s": 100}, {"pinned_ids": ["c"]}, "unknown_runtime_pin"),
        ({"max_cases": 2}, {"required_tags": ["ghost"]}, "uncoverable_tag"),
        (
            {"max_cases": 1},
            {"required_tags": ["billing", "hours"]},
            "required_coverage_infeasible",
        ),
    ],
)
def test_infeasible_points_are_marked_and_kept(budget, options, code) -> None:
    point, full = curve([budget], **options)["points"]
    assert point["feasible"] is False
    assert code in [reason["code"] for reason in point["reasons"]]
    assert all(reason["message"] for reason in point["reasons"])
    assert point["selected_ids"] == [] and point["missed_case_ids"] == []
    assert point["cost_usd"] is None and point["runtime_s"] is None
    assert point["detection"] == {"detected": 0, "total": 3, "rate": None}
    assert full["feasible"] is True


def test_insufficient_history_keeps_every_point() -> None:
    result = build_savings_curve(
        HISTORY[3:], cases=CASES, split_at=SPLIT, budgets=[{"max_cases": 1}]
    )
    point, full = result["points"]
    assert point["feasible"] is False
    assert point["reasons"][0]["code"] == "insufficient_history"
    assert full["detection"]["total"] == 3


def test_tuning_on_heldout_is_labelled() -> None:
    plain = curve([])["validation_label"]
    tuned = curve([], tuned_on_heldout=True)["validation_label"]
    assert "Exploratory" not in plain
    assert "Exploratory tuning on held-out results" in tuned
    assert "not independent validation" in tuned


def test_restricted_history_and_duplicate_cases() -> None:
    hidden = comparison("x", "2026-02-04", "a", user="someone-else")
    result = build_savings_curve(
        [*HISTORY, hidden], cases=CASES, split_at=SPLIT, budgets=[], viewer_user="me"
    )
    assert result["exclusions"] == [{"evaluation_id": None, "reason": "restricted", "link": None}]
    assert result["points"][0]["detection"]["total"] == 3
    with pytest.raises(ValueError, match="duplicate"):
        build_savings_curve(HISTORY, cases=[*CASES, CASES[0]], split_at=SPLIT, budgets=[])


def test_adjust_shortlist_changes_pins_and_keeps_constraints() -> None:
    options = {"cases": CASES, "split_at": SPLIT, "budget": {"max_cases": 2}}
    result = adjust_shortlist(
        HISTORY, pinned_ids=["c", "c"], required_tags=["billing"], request_id=2, **options
    )
    assert result["selected_ids"] == result["point"]["selected_ids"] == ["c", "a"]
    assert result["constraints"] == {
        "budget": {"max_cases": 2},
        "max_cases": 2,
        "max_cost_usd": None,
        "max_runtime_s": None,
        "pinned_ids": ["c"],
        "required_tags": ["billing"],
    }
    assert result["split_at"] == SPLIT and result["stale"] is False
    assert "Exploratory" in result["validation_label"]
    assert adjust_shortlist(HISTORY, request_id=1, latest_request_id=2, **options)["stale"]
    assert not adjust_shortlist(HISTORY, request_id=2, latest_request_id=2, **options)["stale"]


def test_stale_responses_are_refused() -> None:
    old = curve([], request_id=1)
    assert accept_curve_response(old, latest_request_id=2) == {
        "accepted": False,
        "reason": "stale_response",
    }
    assert accept_curve_response(old, latest_request_id=1) == {"accepted": True, "response": old}
    assert accept_curve_response({}, latest_request_id=0)["accepted"] is False


def entry(evaluation_id: str, ts: str, arm: str, run_ids: list, **case_outcomes) -> dict:
    return {
        "evaluation_id": evaluation_id,
        "ts": ts,
        "arm": arm,
        "repeats": 2,
        "cases": [
            {"id": cid, "outcome": outcome, "repeats": [{"run_id": run} for run in run_ids]}
            for cid, outcome in case_outcomes.items()
        ],
    }


def test_inputs_pair_with_an_earlier_reference_and_estimate_from_training() -> None:
    history = {
        "source": {"case_ids": ["a"]},
        "compatible": [
            entry("early", "2026-01-01T00:00:00+00:00", "cand", ["x"], a="passed"),
            entry("ref", "2026-01-02T00:00:00+00:00", "ref", ["x"], a="passed"),
            entry("train", "2026-01-03T00:00:00+00:00", "cand", ["r1", "r2"], a="failed"),
            entry("held", "2026-02-03T00:00:00+00:00", "cand", ["pricey"], a="failed"),
        ],
    }
    metrics = {
        "r1": {"cost_usd": 1.0, "latency_ms": 1000},
        "r2": {"cost_usd": 3.0, "latency_ms": 3000},
        "pricey": {"cost_usd": 100.0, "latency_ms": 100000},
    }
    inputs = curve_inputs_from_history(
        history,
        split_at="2026-02-01",
        reference_arm="ref",
        candidate_arm="cand",
        categories={"a": "billing"},
        load_metrics=metrics.get,
    )
    assert [c["id"] for c in inputs["comparisons"]] == ["train", "held"]
    assert inputs["comparisons"][0]["reference_evaluation_id"] == "ref"
    assert inputs["exclusions"][0]["reason"] == "no_reference_before"
    # Two repeats at a mean of $2 and 2 s each; the held-out run is never read.
    assert inputs["cases"] == [{"id": "a", "tags": ["billing"], "cost_usd": 4.0, "runtime_s": 4.0}]
    assert inputs["split_at"] == "2026-02-01T00:00:00+00:00"


@pytest.mark.parametrize("run_ids", [[], ["gone"], [None]])
def test_inputs_leave_unknown_cost_unknown(run_ids) -> None:
    history = {
        "source": {"case_ids": ["a"]},
        "compatible": [entry("train", "2026-01-03", "cand", run_ids, a="passed")],
    }
    inputs = curve_inputs_from_history(
        history,
        split_at="2026-02-01",
        reference_arm="ref",
        candidate_arm="cand",
        categories={},
        load_metrics=lambda _: None,
    )
    assert inputs["cases"] == [{"id": "a", "tags": [], "cost_usd": None, "runtime_s": None}]
    assert MAX_ESTIMATE_EVALUATIONS > 0
    with pytest.raises(OptimizeHistoryError):
        curve_inputs_from_history(
            history,
            split_at="soon",
            reference_arm="ref",
            candidate_arm="cand",
            categories={},
            load_metrics=lambda _: None,
        )


@pytest.fixture
async def client(tmp_path) -> AsyncIterator[httpx.AsyncClient]:
    db.init_db(str(tmp_path / "curve-api.db"))
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(runs.router, prefix="/api/v1")
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


async def test_optimize_curve_route(client: httpx.AsyncClient) -> None:
    repo = get_history_repo(Settings(_env_file=None))
    run = repo.create_run(
        model_id="m", system_prompt="", user_prompt="q", config={}, status="pending"
    )
    repo.update_run(run.id, status="completed", metrics={"cost_usd": 0.5, "latency_ms": 2000})

    def store(arm: str, status: str, run_id: str) -> None:
        record = repo.create_evaluation(
            kind="suite",
            run_ids=[],
            config={
                "arm": {"name": arm},
                "suite": {"name": "s", "cases": [{"id": "a", "input": "q", "category": "faq"}]},
            },
            status="pending",
        )
        case = {"id": "a", "status": status, "repeats": [{"run_id": run_id}]}
        repo.update_evaluation(record.id, status="completed", result={"cases": [case]})

    store("ref", "passed", run.id)
    store("cand", "failed", run.id)
    store("cand", "failed", "deleted-run")
    split_at = datetime.now(UTC).isoformat()
    time.sleep(0.01)
    store("cand", "failed", run.id)
    body = {
        "suite_name": "s",
        "reference_arm": "ref",
        "candidate_arm": "cand",
        "split_at": split_at,
        "budgets": [{"max_cases": 1}],
        "required_tags": ["faq"],
        "request_id": 7,
    }
    response = await client.post("/api/v1/evaluations/optimize-curve", json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["request_id"] == 7
    assert result["cases"] == [{"id": "a", "tags": ["faq"], "cost_usd": 0.5, "runtime_s": 2.0}]
    assert (result["training"]["count"], result["heldout"]["count"]) == (2, 1)
    assert result["points"][0]["selected_ids"] == ["a"]
    assert result["points"][0]["detection"] == {"detected": 1, "total": 1, "rate": 1.0}

    body["budgets"] = [{"max_cost": 1}]
    assert (await client.post("/api/v1/evaluations/optimize-curve", json=body)).status_code == 422


async def test_optimize_curve_route_reads_cloud_runs_from_the_table(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def evaluation(arm: str) -> EvaluationDetail:
        return EvaluationDetail(
            id=arm,
            ts="2026-01-01T00:00:00+00:00",
            kind="suite",
            status="completed",
            execution="cloud",
            run_ids=[],
            config={"arm": {"name": arm}, "suite": {"name": "s", "cases": [{"id": "a"}]}},
            result={"cases": [{"id": "a", "status": "passed", "run_ids": ["gone"]}]},
        )

    def get_run(table, run_id):
        raise NotFoundError(run_id)

    class Page:
        items = [evaluation("ref"), evaluation("cand")]
        next_cursor = None

    monkeypatch.setattr(runs.evals_cloud, "require_table", lambda table: table)
    monkeypatch.setattr(runs.evals_cloud, "list_evaluations", lambda table, **_: Page())
    monkeypatch.setattr(runs.evals_cloud, "get_run", get_run)
    body = {
        "suite_name": "s",
        "reference_arm": "ref",
        "candidate_arm": "cand",
        "split_at": "2026-02-01",
        "execution": "cloud",
        "budgets": [],
    }
    response = await client.post("/api/v1/evaluations/optimize-curve", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["cases"][0]["cost_usd"] is None
