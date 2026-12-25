"""Savings curve, shortlist adjustment and their API (#119)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.config import Settings
from nimbus.errors import register_exception_handlers
from nimbus.evals.optimize_curve import (
    ESTIMATE_LABEL,
    TUNED_LABEL,
    OptimizeCurveError,
    accept_curve_response,
    adjust_shortlist,
    build_savings_curve,
)
from nimbus.evals.optimize_history import select_compatible_history
from nimbus.evals.optimize_inputs import curve_inputs
from nimbus.routers import runs
from nimbus.store import db
from nimbus.store.repo import get_history_repo

SPLIT = "2026-06-01"
CASES = [
    {"id": "a", "cost_usd": 0.1, "runtime_s": 1.0, "tags": ["billing"]},
    {"id": "b", "cost_usd": 0.2, "runtime_s": 2.0, "tags": []},
    {"id": "c", "cost_usd": 0.4, "runtime_s": None, "tags": ["safety"]},
]


def comparison(comparison_id: str, ts: str, *broken: str, **extra: Any) -> dict[str, Any]:
    ids = [case["id"] for case in CASES]
    return {
        "id": comparison_id,
        "ts": ts,
        "reference": dict.fromkeys(ids, "passed"),
        "candidate": {i: "failed" if i in broken else "passed" for i in ids},
        **extra,
    }


HISTORY = [
    comparison("t1", "2026-01-01", "a"),
    comparison("t2", "2026-02-01", "a"),
    comparison("h1", "2026-07-01", "a"),
    comparison("h2", "2026-08-01", "b"),
    comparison("h3", "2026-09-01", "c"),
    comparison("h4", "2026-10-01"),
]


def curve(budgets: list[dict[str, Any]], **options: Any) -> dict[str, Any]:
    return build_savings_curve(HISTORY, cases=CASES, split_at=SPLIT, budgets=budgets, **options)


def test_every_point_uses_one_split_and_training_only_selection() -> None:
    result = curve([{"max_cases": 1}, {"max_cases": 3, "label": "roomy"}], request_id=4)
    one, roomy, full = result["points"]
    assert result["training"]["comparison_ids"] == ["t1", "t2"]
    assert result["heldout"]["comparison_ids"] == ["h1", "h2", "h3", "h4"]
    # b and c only ever regress after the split, so selection cannot see them.
    assert one["selected_ids"] == roomy["selected_ids"] == ["a"]
    assert one["label"] == "max 1 cases" and roomy["label"] == "roomy"
    assert one["detection"] == {"detected": 1, "total": 3, "rate": 1 / 3}
    assert one["missed_regression_ids"] == ["h2", "h3"]
    assert one["missed_case_ids"] == ["b", "c"]
    assert full["label"] == "full_suite"
    assert full["selected_ids"] == ["a", "b", "c"]
    assert full["detection"]["rate"] == 1.0
    assert full["cost_usd"] == pytest.approx(0.7)
    assert full["runtime_s"] is None  # one runtime is unknown
    assert result["request_id"] == 4
    assert result["validation_label"] == ESTIMATE_LABEL
    assert result["is_independent_validation"] is False
    json.dumps(result)


def test_table_agrees_with_points() -> None:
    result = curve([{"max_cases": 1}, {"max_cost_usd": 0.05}], pinned_ids=["b"])
    assert [row["label"] for row in result["table"]] == [p["label"] for p in result["points"]]
    for row, point in zip(result["table"], result["points"], strict=True):
        assert row == {key: point[key] for key in row}
        assert point["case_count"] == len(point["selected_ids"])


def test_infeasible_points_stay_with_reasons_and_no_measurements() -> None:
    result = curve([{"max_cost_usd": 0.05}], pinned_ids=["b"])
    point = result["points"][0]
    assert point["feasible"] is False
    assert point["reasons"][0]["code"] == "pins_exceed_budget"
    assert point["reasons"][0]["message"]
    assert point["selected_ids"] == []
    assert point["cost_usd"] is None and point["runtime_s"] is None
    assert point["detection"] == {"detected": 0, "total": 0, "rate": None}
    assert point["missed_regression_ids"] == point["missed_case_ids"] == []
    assert result["points"][-1]["feasible"] is True


def test_unknown_runtime_pin_is_not_treated_as_free() -> None:
    point = curve([{"max_runtime_s": 100}], pinned_ids=["c"])["points"][0]
    assert point["feasible"] is False
    assert [r["code"] for r in point["reasons"]] == ["unknown_runtime_pin"]


def test_insufficient_history_still_shows_the_full_suite() -> None:
    result = build_savings_curve(HISTORY[2:], cases=CASES, split_at=SPLIT, budgets=[{}])
    budget, full = result["points"]
    assert budget["label"] == "no limit"
    assert [r["code"] for r in budget["reasons"]] == ["insufficient_history"]
    assert full["detection"]["detected"] == 3


def test_tuning_is_labelled_and_restricted_history_is_left_out() -> None:
    history = [*HISTORY, comparison("other", "2026-09-02", "a", user="someone-else")]
    result = build_savings_curve(
        history,
        cases=CASES,
        split_at=SPLIT,
        budgets=[],
        tuned_on_heldout=True,
        viewer_user="me",
    )
    assert result["validation_label"] == TUNED_LABEL
    assert result["is_independent_validation"] is False
    assert "other" not in json.dumps(result)


@pytest.mark.parametrize(
    "budget",
    [{"max_cases": 1.5}, {"max_cost_usd": -1}, {"max_runtime_s": float("nan")}, {"max": 1}],
)
def test_invalid_budgets_and_duplicate_cases_are_refused(budget: dict[str, Any]) -> None:
    with pytest.raises(OptimizeCurveError):
        curve([budget])
    with pytest.raises(OptimizeCurveError):
        build_savings_curve(HISTORY, cases=CASES + CASES, split_at=SPLIT, budgets=[])


def test_adjusting_pins_keeps_the_other_constraints() -> None:
    result = adjust_shortlist(
        HISTORY,
        cases=CASES,
        split_at=SPLIT,
        budget={"max_cases": 2},
        pinned_ids=["b", "b"],
        required_tags=["safety"],
        request_id=2,
        latest_request_id=3,
    )
    assert result["constraints"] == {
        "max_cases": 2,
        "max_cost_usd": None,
        "max_runtime_s": None,
        "pinned_ids": ["b"],
        "required_tags": ["safety"],
    }
    assert result["point"]["selected_ids"] == ["b", "c"]
    assert result["table"][0]["selected_ids"] == ["b", "c"]
    assert result["split_at"] == SPLIT
    assert result["stale"] is True
    assert result["validation_label"] == TUNED_LABEL


@pytest.mark.parametrize(("request_id", "accepted"), [(2, False), (3, True), (4, True)])
def test_stale_responses_are_refused(request_id: int, accepted: bool) -> None:
    outcome = accept_curve_response({"request_id": request_id}, latest_request_id=3)
    assert outcome["accepted"] is accepted
    assert outcome["reason"] == (None if accepted else "stale_response")


def evaluation(evaluation_id: str, ts: str, arm: str, statuses: dict[str, str]) -> dict:
    return {
        "id": evaluation_id,
        "ts": ts,
        "kind": "suite",
        "status": "completed",
        "config": {
            "kind": "suite",
            "arm": {"name": arm},
            "suite": {
                "name": "support",
                "cases": [
                    {"id": "a", "input": "A?", "category": "billing"},
                    {"id": "b", "input": "B?"},
                ],
            },
        },
        "result": {
            "cases": [
                {
                    "id": case_id,
                    "status": status,
                    "category": "judged",
                    "repeats": [
                        {"run_id": f"{evaluation_id}-{case_id}-{n}", "ran": True} for n in (1, 2)
                    ],
                }
                for case_id, status in statuses.items()
            ]
        },
    }


PASS = {"a": "passed", "b": "passed"}


def test_inputs_pair_the_nearest_reference_and_cost_from_training_only() -> None:
    history = [
        evaluation("ref-old", "2026-01-01T00:00:00Z", "reference", PASS),
        evaluation("ref-new", "2026-07-02T00:00:00Z", "reference", PASS),
        evaluation("cand-old", "2026-01-02T00:00:00Z", "candidate", PASS),
        evaluation("cand-new", "2026-07-01T00:00:00Z", "candidate", {**PASS, "a": "failed"}),
    ]
    preview = select_compatible_history(
        history, suite_name="support", reference_arm="reference", candidate_arm="candidate"
    )
    metrics = {
        "cand-old-a-1": {"cost_usd": 0.1, "latency_ms": 500},
        "cand-old-a-2": {"cost_usd": 0.2, "latency_ms": 1500},
        "cand-old-b-1": {"cost_usd": 0.1},
        # Held-out runs must not price a case.
        "cand-new-b-1": {"cost_usd": 9, "latency_ms": 9},
        "cand-new-b-2": {"cost_usd": 9, "latency_ms": 9},
    }
    comparisons, cases = curve_inputs(
        preview, history, split_at="2026-06-01T00:00:00Z", load_metrics=metrics.get
    )
    by_id = {c["id"]: c for c in comparisons}
    assert by_id["cand-old"]["reference_evaluation_id"] == "ref-old"
    assert by_id["cand-new"]["reference_evaluation_id"] == "ref-new"
    assert by_id["cand-new"]["ts"].startswith("2026-07-02")
    assert cases == [
        {"id": "a", "tags": ["billing"], "cost_usd": pytest.approx(0.3), "runtime_s": 2.0},
        {"id": "b", "tags": ["judged"], "cost_usd": None, "runtime_s": None},
    ]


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
    for arm in ("reference", "candidate"):
        stored = evaluation(arm, "", arm, PASS)
        record = repo.create_evaluation(
            kind="suite", run_ids=[], config=stored["config"], status="pending"
        )
        repo.update_evaluation(record.id, status="completed", result=stored["result"])
    body = {
        "suite_name": "support",
        "reference_arm": "reference",
        "candidate_arm": "candidate",
        "split_at": "2000-01-01T00:00:00Z",
        "budgets": [{"max_cases": 1}],
        "request_id": 7,
    }
    response = await client.post("/api/v1/evaluations/optimize-curve", json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["request_id"] == 7
    assert [p["kind"] for p in result["points"]] == ["budget", "full_suite"]
    assert result["heldout"]["count"] == 1
    # The runs named by the result are not stored, so nothing is priced.
    assert [case["cost_usd"] for case in result["cases"]] == [None, None]
    assert result["truncated"] is False

    # With the history before the split, cases are priced from the stored runs;
    # a run that is gone leaves its case unknown.
    for n in (1, 2):
        repo.create_run(
            id=f"candidate-a-{n}",
            model_id="m",
            system_prompt="",
            user_prompt="A?",
            metrics={"cost_usd": 0.25, "latency_ms": 1000},
        )
    later = await client.post(
        "/api/v1/evaluations/optimize-curve", json={**body, "split_at": "2100-01-01T00:00:00Z"}
    )
    priced = {case["id"]: case for case in later.json()["cases"]}
    assert (priced["a"]["cost_usd"], priced["a"]["runtime_s"]) == (0.5, 2.0)
    assert priced["b"]["cost_usd"] is None

    bad = await client.post(
        "/api/v1/evaluations/optimize-curve", json={**body, "budgets": [{"max_cases": -1}]}
    )
    assert bad.status_code == 422
