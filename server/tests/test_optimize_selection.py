"""Budgeted case selection for suite optimization (#117)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.errors import register_exception_handlers
from nimbus.evals.optimize_selection import select_budgeted_cases
from nimbus.routers import runs


def case(
    case_id: str,
    *,
    tags: list[str] | None = None,
    category: str | None = None,
    cost: float | None = 1.0,
    runtime: float | None = 10.0,
    detections: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": case_id,
        "tags": tags,
        "category": category,
        "cost_usd": cost,
        "runtime_s": runtime,
        "detections": detections if detections is not None else [],
    }


def omitted_reasons(result: dict[str, Any]) -> dict[str, str]:
    return {entry["id"]: entry["reason"] for entry in result["omitted"]}


def reason_codes(result: dict[str, Any]) -> list[str]:
    return [entry["code"] for entry in result["reasons"]]


def test_greedy_prefers_the_most_additional_distinct_detections() -> None:
    candidates = [
        case("a", detections=["c1"]),
        case("b", detections=["c1", "c2"]),
        case("c", detections=["c3"]),
    ]
    result = select_budgeted_cases(candidates)
    assert result["feasible"] is True
    # b covers two detections, so it goes first; a then adds nothing new.
    assert result["selected_ids"] == ["b", "c"]
    assert omitted_reasons(result) == {"a": "no_new_detections"}
    assert result["totals"]["detections"] == 3
    assert result["totals"]["detection_ids"] == ["c1", "c2", "c3"]
    reasons = {entry["id"]: entry["reason"] for entry in result["selected"]}
    assert reasons == {"b": "distinct_detections", "c": "distinct_detections"}


def test_cheaper_case_covering_the_same_failures_wins() -> None:
    candidates = [
        case("expensive", cost=9.0, runtime=30.0, detections=["c1"]),
        case("cheap", cost=1.0, runtime=5.0, detections=["c1"]),
    ]
    result = select_budgeted_cases(candidates, max_cases=2, max_cost_usd=100.0)
    assert result["selected_ids"] == ["cheap"]
    assert omitted_reasons(result) == {"expensive": "no_new_detections"}


def test_ties_break_by_cost_then_runtime_then_id_regardless_of_input_order() -> None:
    candidates = [
        case("b", cost=1.0, runtime=10.0, detections=["c1"]),
        case("a", cost=1.0, runtime=10.0, detections=["c1"]),
        case("c", cost=2.0, runtime=1.0, detections=["c1"]),
    ]
    forward = select_budgeted_cases(candidates, max_cases=1)
    backward = select_budgeted_cases(list(reversed(candidates)), max_cases=1)
    # Same cost and runtime: the case id decides, whatever the input order.
    assert forward["selected_ids"] == ["a"]
    assert backward["selected_ids"] == ["a"]
    assert forward == backward
    # Lower cost beats lower runtime.
    by_cost = select_budgeted_cases(
        [case("z", cost=1.0, runtime=99.0, detections=["c1"]), candidates[2]], max_cases=1
    )
    assert by_cost["selected_ids"] == ["z"]


def test_all_set_limits_are_enforced_together() -> None:
    candidates = [
        case("a", cost=1.0, runtime=10.0, detections=["c1"]),
        case("b", cost=1.0, runtime=10.0, detections=["c2"]),
        case("c", cost=1.0, runtime=10.0, detections=["c3"]),
    ]
    by_count = select_budgeted_cases(candidates, max_cases=2)
    assert by_count["selected_ids"] == ["a", "b"]
    assert omitted_reasons(by_count)["c"] == "over_budget"
    by_cost = select_budgeted_cases(candidates, max_cost_usd=2.5)
    assert by_cost["selected_ids"] == ["a", "b"]
    by_runtime = select_budgeted_cases(candidates, max_runtime_s=15.0)
    assert by_runtime["selected_ids"] == ["a"]
    assert select_budgeted_cases(candidates, max_cases=3, max_cost_usd=2.0, max_runtime_s=25.0)[
        "selected_ids"
    ] == ["a", "b"]


def test_zero_budget_with_no_pins_or_tags_is_a_feasible_empty_selection() -> None:
    candidates = [case("a", detections=["c1"]), case("b", cost=0.0, detections=["c2"])]
    for kwargs in (
        {"max_cases": 0},
        {"max_cost_usd": 0.0},
        {"max_runtime_s": 0.0},
        {"max_cases": 0, "max_cost_usd": 0.0, "max_runtime_s": 0.0},
    ):
        result = select_budgeted_cases(candidates, **kwargs)
        assert result["feasible"] is True
        assert result["selected_ids"] == []
        assert result["selected"] == []
        assert result["totals"]["cases"] == 0
        assert result["reasons"] == []
    # Every candidate is omitted with the limit that binds.
    result = select_budgeted_cases(candidates, max_cases=0)
    assert omitted_reasons(result) == {"a": "over_budget", "b": "over_budget"}
    assert result["omitted"][0]["limit"] == "max_cases"


def test_unknown_pin_refuses_with_constraints_echoed() -> None:
    result = select_budgeted_cases(
        [case("a", detections=["c1"])], pinned_ids=["ghost"], max_cases=3
    )
    assert result["feasible"] is False
    assert result["selected_ids"] == []
    assert result["selected"] == []
    assert reason_codes(result) == ["unknown_pin"]
    assert result["reasons"][0]["id"] == "ghost"
    assert result["constraints"] == {
        "max_cases": 3,
        "max_cost_usd": None,
        "max_runtime_s": None,
        "pinned_ids": ["ghost"],
        "required_tags": [],
    }


def test_pins_exceeding_any_limit_refuse() -> None:
    candidates = [
        case("a", cost=3.0, runtime=10.0),
        case("b", cost=3.0, runtime=10.0),
    ]
    by_count = select_budgeted_cases(candidates, max_cases=1, pinned_ids=["a", "b"])
    assert by_count["feasible"] is False
    assert reason_codes(by_count) == ["pins_exceed_limit"]
    assert by_count["reasons"][0]["limit"] == "max_cases"
    by_cost = select_budgeted_cases(candidates, max_cost_usd=5.0, pinned_ids=["a", "b"])
    assert by_cost["feasible"] is False
    assert by_cost["reasons"][0]["limit"] == "max_cost_usd"
    by_runtime = select_budgeted_cases(candidates, max_runtime_s=15.0, pinned_ids=["a", "b"])
    assert by_runtime["feasible"] is False
    assert by_runtime["reasons"][0]["limit"] == "max_runtime_s"
    # An unpriceable pin under its budget cannot be shown to fit.
    unknown = select_budgeted_cases(
        [case("a", cost=None)], max_cost_usd=5.0, pinned_ids=["a"]
    )
    assert unknown["feasible"] is False
    assert unknown["reasons"][0]["limit"] == "max_cost_usd"
    assert unknown["reasons"][0]["unknown_ids"] == ["a"]
    unknown_runtime = select_budgeted_cases(
        [case("a", runtime=None)], max_runtime_s=5.0, pinned_ids=["a"]
    )
    assert unknown_runtime["feasible"] is False
    assert unknown_runtime["reasons"][0]["limit"] == "max_runtime_s"
    assert unknown_runtime["reasons"][0]["unknown_ids"] == ["a"]


def test_pins_come_first_and_cover_required_tags() -> None:
    candidates = [
        case("pin", tags=["ui"], cost=5.0, detections=["c1"]),
        case("other", tags=["api"], cost=1.0, detections=["c2"]),
    ]
    result = select_budgeted_cases(
        candidates, max_cases=2, pinned_ids=["pin"], required_tags=["ui", "api"]
    )
    assert result["feasible"] is True
    assert result["selected_ids"] == ["other", "pin"]
    reasons = {entry["id"]: entry["reason"] for entry in result["selected"]}
    assert reasons == {"pin": "pinned", "other": "required_tag"}
    assert result["covered_tags"] == ["api", "ui"]
    assert result["required_tag_coverage"] == {"api": ["other"], "ui": ["pin"]}
    assert result["uncovered_required_tags"] == []


def test_overlapping_tags_are_covered_by_a_greedy_set_cover() -> None:
    candidates = [
        case("both", tags=["x", "y"], cost=5.0, runtime=10.0),
        case("ex", tags=["x"], cost=1.0, runtime=10.0),
        case("why", tags=["y"], cost=1.0, runtime=10.0),
    ]
    result = select_budgeted_cases(candidates, required_tags=["x", "y"])
    assert result["feasible"] is True
    # One case covers both tags, so it wins over two single-tag cases.
    assert result["selected_ids"] == ["both"]
    entry = result["selected"][0]
    assert entry["reason"] == "required_tag"
    assert entry["covers_tags"] == ["x", "y"]
    # When the wide case does not fit, the pair covers the tags instead.
    tight = select_budgeted_cases(candidates, required_tags=["x", "y"], max_cost_usd=2.0)
    assert tight["feasible"] is True
    assert tight["selected_ids"] == ["ex", "why"]


def test_uncoverable_and_unknown_cost_only_required_tags_refuse() -> None:
    none = select_budgeted_cases([case("a", tags=["x"])], required_tags=["zzz"])
    assert none["feasible"] is False
    assert reason_codes(none) == ["uncoverable_required_tag"]
    assert none["reasons"][0]["because"] == "no_candidate"
    assert none["constraints"]["required_tags"] == ["zzz"]

    only_unknown = select_budgeted_cases(
        [case("a", tags=["x"], cost=None)], max_cost_usd=5.0, required_tags=["x"]
    )
    assert only_unknown["feasible"] is False
    assert only_unknown["reasons"][0]["because"] == "unknown_cost_only"

    only_unknown_runtime = select_budgeted_cases(
        [case("a", tags=["x"], runtime=None)], max_runtime_s=5.0, required_tags=["x"]
    )
    assert only_unknown_runtime["feasible"] is False
    assert only_unknown_runtime["reasons"][0]["because"] == "unknown_runtime_only"

    # Mixed: each covering case is unselectable under a different budget.
    mixed = select_budgeted_cases(
        [
            case("a", tags=["x"], cost=None, runtime=5.0),
            case("b", tags=["x"], cost=1.0, runtime=None),
        ],
        max_cost_usd=5.0,
        max_runtime_s=5.0,
        required_tags=["x"],
    )
    assert mixed["feasible"] is False
    assert mixed["reasons"][0]["because"] == "no_selectable_candidate"


def test_required_coverage_that_cannot_fit_refuses() -> None:
    candidates = [case("a", tags=["x"], cost=10.0)]
    result = select_budgeted_cases(candidates, max_cost_usd=5.0, required_tags=["x"])
    assert result["feasible"] is False
    assert result["selected_ids"] == []
    assert reason_codes(result) == ["required_coverage_cannot_fit"]
    assert result["reasons"][0]["tags"] == ["x"]
    # A zero case budget leaves no room for coverage either.
    zero = select_budgeted_cases(candidates, max_cases=0, required_tags=["x"])
    assert zero["feasible"] is False
    assert reason_codes(zero) == ["required_coverage_cannot_fit"]


def test_unknown_cost_is_never_free_under_a_cost_budget() -> None:
    candidates = [
        case("known", cost=1.0, detections=["c1"]),
        case("unknown", cost=None, detections=["c2"]),
    ]
    result = select_budgeted_cases(candidates, max_cost_usd=10.0)
    assert result["feasible"] is True
    assert result["selected_ids"] == ["known"]
    assert omitted_reasons(result) == {"unknown": "unknown_cost"}
    assert result["totals"]["cost_usd"] == 1.0
    assert result["totals"]["unknown_cost_count"] == 0


def test_unknown_runtime_is_never_free_under_a_runtime_budget() -> None:
    candidates = [
        case("known", runtime=5.0, detections=["c1"]),
        case("unknown", runtime=None, detections=["c2"]),
    ]
    result = select_budgeted_cases(candidates, max_runtime_s=100.0)
    assert result["selected_ids"] == ["known"]
    assert omitted_reasons(result) == {"unknown": "unknown_runtime"}


def test_a_non_numeric_cost_is_unknown_not_free() -> None:
    # A bool is not a price: under a cost budget the case is unselectable.
    candidates = [
        {"id": "known", "cost_usd": 1.0, "runtime_s": 5.0, "detections": ["c1"]},
        {"id": "odd", "cost_usd": True, "runtime_s": 5.0, "detections": ["c2"]},
    ]
    result = select_budgeted_cases(candidates, max_cost_usd=10.0)
    assert result["selected_ids"] == ["known"]
    assert omitted_reasons(result) == {"odd": "unknown_cost"}


def test_without_that_budget_unknowns_may_select_and_totals_report_none() -> None:
    candidates = [
        case("unknown-cost", cost=None, runtime=5.0, detections=["c1", "c2"]),
        case("unknown-runtime", cost=1.0, runtime=None, detections=["c3"]),
    ]
    result = select_budgeted_cases(candidates)
    assert result["feasible"] is True
    assert result["selected_ids"] == ["unknown-cost", "unknown-runtime"]
    totals = result["totals"]
    assert totals["cost_usd"] is None
    assert totals["unknown_cost_count"] == 1
    assert totals["runtime_s"] is None
    assert totals["unknown_runtime_count"] == 1
    # A known cost never loses a tie to an unknown one.
    tie = select_budgeted_cases(
        [case("unknown", cost=None, detections=["c1"]), case("known", cost=7.0, detections=["c1"])]
    )
    assert tie["selected_ids"] == ["known"]


def test_category_labels_the_case_when_tags_are_absent() -> None:
    candidates = [case("a", category="ui", detections=["c1"])]
    result = select_budgeted_cases(candidates, required_tags=["ui"])
    assert result["feasible"] is True
    assert result["selected_ids"] == ["a"]
    assert result["selected"][0]["tags"] == ["ui"]


def test_constraints_are_echoed_unchanged_when_feasible() -> None:
    result = select_budgeted_cases(
        [case("a", detections=["c1"])],
        max_cases=2,
        max_cost_usd=5.0,
        max_runtime_s=60.0,
        pinned_ids=["a"],
        required_tags=["ui"],
    )
    assert result["constraints"] == {
        "max_cases": 2,
        "max_cost_usd": 5.0,
        "max_runtime_s": 60.0,
        "pinned_ids": ["a"],
        "required_tags": ["ui"],
    }


def test_result_is_json_able_and_deterministic() -> None:
    candidates = [
        case("b", tags=["y"], cost=2.0, runtime=20.0, detections=["c1", "c2"]),
        case("a", tags=["x"], cost=1.0, runtime=10.0, detections=["c2", "c3"]),
        case("c", cost=None, runtime=None, detections=["c4"]),
    ]
    kwargs = {"max_cases": 3, "pinned_ids": ["a"], "required_tags": ["y"]}
    forward = select_budgeted_cases(candidates, **kwargs)
    backward = select_budgeted_cases(list(reversed(candidates)), **kwargs)
    assert forward == backward
    json.dumps(forward)
    assert forward["feasible"] is True
    assert forward["heuristic"]
    assert isinstance(forward["heuristic"], str)


def test_empty_candidates_and_malformed_entries() -> None:
    empty = select_budgeted_cases([])
    assert empty["feasible"] is True
    assert empty["selected_ids"] == []
    assert empty["totals"] == {
        "cases": 0,
        "cost_usd": 0.0,
        "runtime_s": 0.0,
        "unknown_cost_count": 0,
        "unknown_runtime_count": 0,
        "detections": 0,
        "detection_ids": [],
    }
    malformed = select_budgeted_cases([{"cost_usd": 1.0}, "not-a-mapping", case("a")])
    assert malformed["feasible"] is True
    assert malformed["selected_ids"] == []
    assert malformed["ignored"] == [
        {"index": 0, "reason": "malformed_candidate"},
        {"index": 1, "reason": "malformed_candidate"},
    ]
    duplicate = select_budgeted_cases([case("a", detections=["c1"]), case("a", cost=99.0)])
    assert duplicate["selected_ids"] == ["a"]
    # The repeated id is reported, not silently dropped; the first occurrence wins.
    assert duplicate["omitted"] == [{"id": "a", "reason": "duplicate_id"}]


def test_invalid_limit_raises_instead_of_being_dropped() -> None:
    with pytest.raises(ValueError):
        select_budgeted_cases([case("a")], max_cost_usd="lots")


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(runs.router, prefix="/api/v1")
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


async def test_optimize_selection_route(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/v1/evaluations/optimize-selection",
        json={
            "candidates": [
                {
                    "id": "a",
                    "tags": ["ui"],
                    "cost_usd": 1.0,
                    "runtime_s": 10.0,
                    "detections": ["c1"],
                },
                {
                    "id": "b",
                    "tags": ["api"],
                    "cost_usd": 2.0,
                    "runtime_s": 20.0,
                    "detections": ["c2"],
                },
            ],
            "max_cases": 1,
            "required_tags": ["api"],
        },
    )
    assert response.status_code == 200
    body = response.json()
    # The required tag wins the one case slot over the cheaper detection.
    assert body["feasible"] is True
    assert body["selected_ids"] == ["b"]
    assert body["selected"][0]["reason"] == "required_tag"
    assert body["omitted"] == [{"id": "a", "reason": "over_budget", "limit": "max_cases"}]
    assert body["constraints"]["max_cases"] == 1
    assert body["constraints"]["required_tags"] == ["api"]
    json.dumps(body)


async def test_optimize_selection_route_refuses_with_reasons(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/v1/evaluations/optimize-selection",
        json={"candidates": [{"id": "a", "detections": ["c1"]}], "pinned_ids": ["ghost"]},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["feasible"] is False
    assert body["selected_ids"] == []
    assert [entry["code"] for entry in body["reasons"]] == ["unknown_pin"]
    assert body["constraints"]["pinned_ids"] == ["ghost"]
