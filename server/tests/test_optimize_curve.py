"""The savings curve and shortlist adjustment (#119)."""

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
    accept_curve_response,
    adjust_shortlist,
    build_savings_curve,
)
from nimbus.evals.optimize_curve_inputs import curve_inputs, normalize_ts
from nimbus.routers import runs
from nimbus.store import db
from nimbus.store.repo import get_history_repo

SPLIT = "2026-03-01"
CASES = [
    {"id": "a", "tags": ["billing"], "cost_usd": 1.0, "runtime_s": 10.0},
    {"id": "b", "tags": ["auth"], "cost_usd": 2.0, "runtime_s": 20.0},
    {"id": "c", "tags": ["auth"], "cost_usd": 4.0, "runtime_s": None},
]


def comparison(comparison_id: str, ts: str, *broken: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": comparison_id,
        "ts": ts,
        "reference": {case["id"]: "passed" for case in CASES},
        "candidate": {case["id"]: "failed" if case["id"] in broken else "passed" for case in CASES},
        **extra,
    }


HISTORY = [
    comparison("t1", "2026-01-01", "a"),
    comparison("t2", "2026-02-01", "a"),
    comparison("h1", "2026-03-01", "a"),
    comparison("h2", "2026-04-01", "b"),
]
BUDGETS = [{"label": "one", "max_cases": 1}, {"label": "none", "max_cases": 0}]


def curve(**overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {"cases": CASES, "split_at": SPLIT, "budgets": BUDGETS}
    arguments.update(overrides)
    return build_savings_curve(arguments.pop("comparisons", HISTORY), **arguments)


def points(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {point["label"]: point for point in result["points"]}


def assert_table_agrees(result: dict[str, Any]) -> None:
    assert [row["label"] for row in result["table"]] == [p["label"] for p in result["points"]]
    for row, point in zip(result["table"], result["points"], strict=True):
        for key in ("feasible", "case_count", "cost_usd", "runtime_s", "selected_ids"):
            assert row[key] == point[key]
        for key in ("detected", "total", "rate"):
            assert row[key] == point["detection"][key]
        assert row["missed_regression_ids"] == point["missed_regression_ids"]
        assert row["missed_case_ids"] == point["missed_case_ids"]
        assert point["case_count"] == len(point["selected_ids"])
        assert [m["comparison_id"] for m in point["missed"]] == point["missed_regression_ids"]


def test_every_point_uses_one_split_and_training_alone() -> None:
    result = curve()
    assert result["split_at"] == SPLIT
    assert result["training"]["comparison_ids"] == ["t1", "t2"]
    assert result["heldout"]["comparison_ids"] == ["h1", "h2"]
    one = points(result)["one"]
    # "b" only ever breaks on the held-out side, so training cannot choose it.
    assert one["selected_ids"] == ["a"]
    assert one["detection"] == {"detected": 1, "total": 2, "rate": 0.5}
    assert one["missed_regression_ids"] == ["h2"]
    assert one["missed_case_ids"] == ["b"]
    assert (one["cost_usd"], one["runtime_s"]) == (1.0, 10.0)
    assert_table_agrees(result)
    json.dumps(result)


def test_full_suite_is_always_a_point_and_unknowns_stay_unknown() -> None:
    result = curve(budgets=[])
    full = points(result)["full_suite"]
    assert full["selected_ids"] == ["a", "b", "c"]
    assert full["cost_usd"] == 7.0
    assert full["runtime_s"] is None
    assert full["detection"] == {"detected": 2, "total": 2, "rate": 1.0}
    assert_table_agrees(result)


def test_infeasible_points_stay_with_reasons() -> None:
    result = curve(
        pinned_ids=["b"],
        budgets=[{"label": "cheap", "max_cost_usd": 1.0}, {"label": "two", "max_cases": 2}],
    )
    cheap = points(result)["cheap"]
    assert cheap["feasible"] is False
    assert [r["code"] for r in cheap["reasons"]] == ["pins_exceed_budget"]
    assert (cheap["selected_ids"], cheap["cost_usd"], cheap["runtime_s"]) == ([], None, None)
    assert cheap["detection"]["rate"] is None
    assert points(result)["two"]["selected_ids"] == ["b", "a"]
    assert_table_agrees(result)


def test_a_pin_of_unknown_runtime_is_not_free_under_a_runtime_limit() -> None:
    result = curve(pinned_ids=["c"], budgets=[{"label": "quick", "max_runtime_s": 100.0}])
    quick = points(result)["quick"]
    assert quick["feasible"] is False
    assert quick["reasons"] == [{"code": "unknown_runtime_pin", "case_id": "c"}]


def test_too_little_history_makes_budget_points_infeasible() -> None:
    result = curve(split_at="2020-01-01")
    assert [r["code"] for r in points(result)["one"]["reasons"]] == ["insufficient_history"]
    assert points(result)["full_suite"]["feasible"] is True


def test_labels_are_unique_and_full_suite_is_reserved() -> None:
    budgets = [{"label": "x", "max_cases": 1}, {"label": "x"}, {"label": "full_suite"}, {}]
    labels = [p["label"] for p in curve(budgets=budgets)["points"]]
    assert labels == ["x", "x (2)", "full_suite (3)", "budget 4", "full_suite"]


def test_tuning_on_heldout_results_is_labelled_exploratory() -> None:
    plain, tuned = curve(), curve(tuned_on_heldout=True)
    assert "exploratory" not in plain["validation_label"].lower()
    assert tuned["validation_label"].startswith("Exploratory tuning on held-out results")
    assert plain["is_independent_validation"] is False
    assert tuned["is_independent_validation"] is False


def test_another_users_history_is_left_out_of_every_point() -> None:
    history = [*HISTORY, comparison("theirs", "2026-05-01", "c", user="someone-else")]
    result = curve(comparisons=history, viewer_user="me")
    assert result["heldout"]["comparison_ids"] == ["h1", "h2"]
    assert points(result)["full_suite"]["detection"]["total"] == 2
    assert "theirs" not in json.dumps(result)


def adjust(**overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "cases": CASES,
        "split_at": SPLIT,
        "budget": {"max_cases": 2},
    }
    arguments.update(overrides)
    return adjust_shortlist(HISTORY, **arguments)


def test_adjusting_pins_keeps_the_constraints_and_split() -> None:
    result = adjust(pinned_ids=["b"], required_tags=["billing"], request_id=3)
    assert result["constraints"] == {
        "budget": {"max_cases": 2},
        "pinned_ids": ["b"],
        "required_tags": ["billing"],
        "split_at": SPLIT,
    }
    assert result["point"]["selected_ids"] == ["b", "a"]
    assert result["table"][0]["selected_ids"] == ["b", "a"]
    assert result["training"]["comparison_ids"] == ["t1", "t2"]
    assert result["stale"] is False
    assert result["validation_label"].startswith("Exploratory")


def test_stale_responses_are_refused() -> None:
    old = adjust(request_id=1, latest_request_id=2)
    assert old["stale"] is True
    assert accept_curve_response(old, latest_request_id=2) == {
        "accepted": False,
        "reason": "stale_response",
    }
    assert accept_curve_response(curve(request_id=1), latest_request_id=2)["accepted"] is False
    assert accept_curve_response(curve(request_id=2), latest_request_id=2)["accepted"] is True


# --------------------------------------------------------------------------- #
# History to curve inputs, and the route
# --------------------------------------------------------------------------- #


def entry(evaluation_id: str, ts: str, run_id: str | None, outcome: str = "passed") -> dict:
    return {
        "evaluation_id": evaluation_id,
        "ts": ts,
        "cases": [
            {
                "id": "a",
                "outcome": outcome,
                "repeats": [{"run_id": run_id}],
                "run_ids": [run_id] if run_id else [],
            }
        ],
    }


def test_inputs_pair_earlier_references_and_estimate_from_training_only() -> None:
    preview = {
        "source": {"case_ids": ["a"]},
        "paired": {
            "reference_evaluations": ["ref"],
            "candidate_evaluations": ["early", "train", "unrun", "held"],
        },
        "compatible": [
            entry("early", "2026-01-01T00:00:00Z", "run-early"),
            entry("ref", "2026-01-02T00:00:00Z", "run-ref"),
            entry("train", "2026-02-01T00:00:00Z", "run-train", "failed"),
            entry("unrun", "2026-02-02T00:00:00Z", None, "error"),
            entry("held", "2026-04-01T00:00:00Z", "run-held"),
        ],
    }
    asked: list[str] = []

    def run_metrics(run_id: str) -> dict[str, Any]:
        asked.append(run_id)
        return {"cost_usd": 0.5, "latency_ms": 1500}

    comparisons, cases, exclusions = curve_inputs(
        preview,
        definitions=[{"id": "a", "category": "api"}],
        split_at=normalize_ts("2026-03-01"),
        run_metrics=run_metrics,
    )
    assert [c["id"] for c in comparisons] == ["train", "unrun", "held"]
    assert comparisons[0]["reference_evaluation_id"] == "ref"
    assert comparisons[0]["candidate"] == {"a": "failed"}
    assert cases == [{"id": "a", "tags": ["api"], "cost_usd": 0.5, "runtime_s": 1.5}]
    assert asked == ["run-train"]
    assert exclusions == [
        {
            "evaluation_id": "early",
            "reason": "no_earlier_reference",
            "link": "evaluations/early",
        }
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


def store(arm: str, *, passed: bool) -> str:
    """One stored suite evaluation of a single case, with its run."""
    repo = get_history_repo(Settings(_env_file=None))
    run = repo.create_run(
        model_id="model-a",
        system_prompt="",
        user_prompt="Refund?",
        metrics={"cost_usd": 0.25, "latency_ms": 2000},
        status="completed",
    )
    config = {
        "kind": "suite",
        "arm": {"name": arm},
        "suite": {
            "name": "support",
            "run_config": {"model_id": "model-a"},
            "cases": [{"id": "refund", "input": "Refund?", "category": "api"}],
        },
    }
    record = repo.create_evaluation(kind="suite", run_ids=[run.id], config=config)
    case = {
        "id": "refund",
        "status": "passed" if passed else "failed",
        "repeats": [{"run_id": run.id}],
        "run_ids": [run.id],
    }
    repo.update_evaluation(record.id, status="completed", result={"cases": [case]})
    return record.id


async def test_optimize_curve_route(client: httpx.AsyncClient) -> None:
    store("base", passed=True)
    store("new", passed=False)
    held = store("new", passed=False)
    repo = get_history_repo(Settings(_env_file=None))
    split_at = repo.get_evaluation(held).ts
    body = {
        "suite_name": "support",
        "reference_arm": "base",
        "candidate_arm": "new",
        "split_at": str(split_at.isoformat() if hasattr(split_at, "isoformat") else split_at),
        "budgets": [{"label": "one", "max_cases": 1}],
        "request_id": 7,
    }
    response = await client.post("/api/v1/evaluations/optimize-curve", json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["request_id"] == 7
    assert result["heldout"]["comparison_ids"] == [held]
    assert result["cases"] == [
        {"id": "refund", "tags": ["api"], "cost_usd": 0.25, "runtime_s": 2.0}
    ]
    one = result["points"][0]
    assert one["selected_ids"] == ["refund"]
    assert one["detection"] == {"detected": 1, "total": 1, "rate": 1.0}


async def test_optimize_curve_route_rejects_bad_requests(client: httpx.AsyncClient) -> None:
    body = {
        "suite_name": "support",
        "reference_arm": "base",
        "candidate_arm": "new",
        "split_at": SPLIT + "T00:00:00Z",
        "budgets": [{"max_cases": -1}],
    }
    response = await client.post("/api/v1/evaluations/optimize-curve", json=body)
    assert response.status_code in (400, 422)
    body["budgets"] = [{"max_cases": 1}]
    response = await client.post("/api/v1/evaluations/optimize-curve", json=body)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "optimize_unknown_arm"
