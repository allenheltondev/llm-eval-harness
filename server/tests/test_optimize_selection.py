"""Budgeted case selection with protected coverage (#117)."""

from __future__ import annotations

import json
import random
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.errors import register_exception_handlers
from nimbus.evals.optimize_selection import HEURISTIC, select_budgeted_cases
from nimbus.routers import runs


def case(
    case_id: str,
    *,
    tags: list[str] | None = None,
    category: str | None = None,
    cost_usd: float | None = None,
    runtime_s: float | None = None,
    detections: list[str] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {"id": case_id, "detections": list(detections or [])}
    if tags is not None:
        entry["tags"] = list(tags)
    if category is not None:
        entry["category"] = category
    if cost_usd is not None:
        entry["cost_usd"] = cost_usd
    if runtime_s is not None:
        entry["runtime_s"] = runtime_s
    return entry


CASES = [
    case("alpha", tags=["smoke"], cost_usd=0.10, runtime_s=5.0, detections=["c1", "c2"]),
    case("beta", tags=["smoke", "deep"], cost_usd=0.05, runtime_s=2.0, detections=["c1"]),
    case("gamma", tags=["deep"], cost_usd=0.02, runtime_s=1.0, detections=["c3"]),
]


def omitted_reasons(result: dict[str, Any]) -> dict[str, str]:
    return {entry["id"]: entry["reason"] for entry in result["omitted"]}


def refusal_codes(result: dict[str, Any]) -> list[str]:
    return [entry["code"] for entry in result["reasons"]]


# --- Pins -------------------------------------------------------------------


def test_pins_are_selected_first_in_the_order_given() -> None:
    result = select_budgeted_cases(CASES, pinned_ids=["gamma", "alpha"])
    assert result["feasible"] is True
    assert result["selected_ids"][:2] == ["gamma", "alpha"]
    pinned = [entry for entry in result["selected"] if entry["reason"] == "pinned"]
    assert [entry["id"] for entry in pinned] == ["gamma", "alpha"]


def test_duplicate_pins_are_selected_once() -> None:
    result = select_budgeted_cases(CASES, pinned_ids=["alpha", "alpha"])
    assert result["selected_ids"].count("alpha") == 1
    assert result["constraints"]["pinned_ids"] == ["alpha", "alpha"]


def test_unknown_pin_is_infeasible_and_constraints_are_echoed() -> None:
    result = select_budgeted_cases(
        CASES, pinned_ids=["nope"], max_cases=2, required_tags=["smoke"]
    )
    assert result["feasible"] is False
    assert result["selected_ids"] == [] and result["selected"] == []
    assert refusal_codes(result) == ["unknown_pin"]
    assert result["reasons"][0]["pin"] == "nope"
    assert result["constraints"] == {
        "max_cases": 2,
        "max_cost_usd": None,
        "max_runtime_s": None,
        "pinned_ids": ["nope"],
        "required_tags": ["smoke"],
    }
    # Every candidate is omitted, and the refusal is not silently dropped.
    assert set(omitted_reasons(result)) == {"alpha", "beta", "gamma"}


def test_pins_exceeding_max_cases_are_refused() -> None:
    result = select_budgeted_cases(CASES, pinned_ids=["alpha", "beta"], max_cases=1)
    assert result["feasible"] is False
    assert "pins_exceed_max_cases" in refusal_codes(result)
    assert result["selected_ids"] == []


def test_pins_exceeding_max_cost_are_refused() -> None:
    result = select_budgeted_cases(
        CASES, pinned_ids=["alpha", "beta"], max_cost_usd=0.10
    )
    assert result["feasible"] is False
    assert "pins_exceed_max_cost_usd" in refusal_codes(result)


def test_pins_exceeding_max_runtime_are_refused() -> None:
    result = select_budgeted_cases(
        CASES, pinned_ids=["alpha", "beta"], max_runtime_s=6.0
    )
    assert result["feasible"] is False
    assert "pins_exceed_max_runtime_s" in refusal_codes(result)


def test_pinned_case_with_unknown_cost_under_cost_budget_is_refused() -> None:
    candidates = [case("mystery", tags=["smoke"], runtime_s=1.0, detections=["c1"])]
    result = select_budgeted_cases(candidates, pinned_ids=["mystery"], max_cost_usd=1.0)
    assert result["feasible"] is False
    assert refusal_codes(result) == ["pin_unknown_cost"]


def test_pinned_case_with_unknown_runtime_under_runtime_budget_is_refused() -> None:
    candidates = [case("mystery", tags=["smoke"], cost_usd=0.10, detections=["c1"])]
    result = select_budgeted_cases(candidates, pinned_ids=["mystery"], max_runtime_s=10.0)
    assert result["feasible"] is False
    assert refusal_codes(result) == ["pin_unknown_runtime"]


def test_pinned_case_with_unknown_cost_without_budget_is_selectable() -> None:
    candidates = [case("mystery", tags=["smoke"], runtime_s=1.0, detections=["c1"])]
    result = select_budgeted_cases(candidates, pinned_ids=["mystery"])
    assert result["feasible"] is True
    assert result["selected_ids"] == ["mystery"]
    assert result["totals"]["cost_usd"] is None
    assert result["totals"]["unknown_cost_count"] == 1


# --- Required tags ----------------------------------------------------------


def test_one_case_covering_two_required_tags_is_picked_once() -> None:
    result = select_budgeted_cases(CASES, required_tags=["smoke", "deep"], max_cases=1)
    assert result["feasible"] is True
    assert result["selected_ids"] == ["beta"]
    entry = result["selected"][0]
    assert entry["reason"] == "required_tag"
    assert entry["covered_tags"] == ["smoke", "deep"]


def test_required_tag_covered_by_a_pin_needs_no_extra_case() -> None:
    result = select_budgeted_cases(
        CASES, pinned_ids=["beta"], required_tags=["deep"], max_cases=1
    )
    assert result["feasible"] is True
    assert result["selected_ids"] == ["beta"]
    assert result["selected"][0]["reason"] == "pinned"
    assert "deep" in result["covered_tags"]


def test_overlapping_tags_choose_the_case_covering_most_uncovered() -> None:
    candidates = [
        case("one", tags=["a"], cost_usd=0.01, runtime_s=1.0, detections=[]),
        case("two", tags=["a", "b"], cost_usd=0.01, runtime_s=1.0, detections=[]),
        case("three", tags=["b"], cost_usd=0.01, runtime_s=1.0, detections=[]),
    ]
    result = select_budgeted_cases(candidates, required_tags=["a", "b"], max_cases=1)
    assert result["feasible"] is True
    assert result["selected_ids"] == ["two"]


def test_uncoverable_required_tag_is_refused_with_detail() -> None:
    result = select_budgeted_cases(CASES, required_tags=["nope"])
    assert result["feasible"] is False
    assert refusal_codes(result) == ["uncoverable_required_tag"]
    assert result["reasons"][0]["tag"] == "nope"
    assert result["reasons"][0]["detail"] == "no_candidate"
    assert result["constraints"]["required_tags"] == ["nope"]


def test_required_tag_with_only_unknown_cost_carriers_is_refused() -> None:
    candidates = [case("mystery", tags=["t"], runtime_s=1.0, detections=[])]
    result = select_budgeted_cases(candidates, required_tags=["t"], max_cost_usd=1.0)
    assert result["feasible"] is False
    assert result["reasons"][0]["code"] == "uncoverable_required_tag"
    assert result["reasons"][0]["detail"] == "unknown_cost_only"


def test_required_tag_with_only_unknown_runtime_carriers_is_refused() -> None:
    candidates = [case("mystery", tags=["t"], cost_usd=0.10, detections=[])]
    result = select_budgeted_cases(candidates, required_tags=["t"], max_runtime_s=10.0)
    assert result["feasible"] is False
    assert result["reasons"][0]["detail"] == "unknown_runtime_only"


def test_required_coverage_that_cannot_fit_max_cases_is_refused() -> None:
    candidates = [
        case("one", tags=["a"], cost_usd=0.01, runtime_s=1.0, detections=[]),
        case("two", tags=["b"], cost_usd=0.01, runtime_s=1.0, detections=[]),
    ]
    result = select_budgeted_cases(candidates, required_tags=["a", "b"], max_cases=1)
    assert result["feasible"] is False
    assert "required_coverage_exceeds_max_cases" in refusal_codes(result)


def test_required_coverage_that_cannot_fit_cost_after_pins_is_refused() -> None:
    candidates = [
        case("pin", tags=["x"], cost_usd=0.09, runtime_s=1.0, detections=[]),
        case("carrier", tags=["t"], cost_usd=0.05, runtime_s=1.0, detections=[]),
    ]
    result = select_budgeted_cases(
        candidates, pinned_ids=["pin"], required_tags=["t"], max_cost_usd=0.10
    )
    assert result["feasible"] is False
    assert "required_coverage_exceeds_max_cost_usd" in refusal_codes(result)


def test_category_falls_back_to_a_tag() -> None:
    candidates = [case("cat", category="ui", cost_usd=0.01, runtime_s=1.0, detections=[])]
    result = select_budgeted_cases(candidates, required_tags=["ui"])
    assert result["feasible"] is True
    assert result["selected_ids"] == ["cat"]
    assert result["selected"][0]["tags"] == ["ui"]


# --- Budgets and zero budget ------------------------------------------------


def test_zero_case_budget_with_no_pins_or_tags_is_a_feasible_empty_selection() -> None:
    result = select_budgeted_cases(CASES, max_cases=0)
    assert result["feasible"] is True
    assert result["selected_ids"] == [] and result["selected"] == []
    assert result["totals"]["cases"] == 0
    assert set(omitted_reasons(result).values()) == {"max_cases_reached"}


def test_zero_cost_budget_omits_every_priced_case() -> None:
    result = select_budgeted_cases(CASES, max_cost_usd=0.0)
    assert result["feasible"] is True
    assert result["selected_ids"] == []
    assert set(omitted_reasons(result).values()) == {"exceeds_max_cost_usd"}


def test_zero_budget_with_a_pin_is_refused() -> None:
    result = select_budgeted_cases(CASES, pinned_ids=["alpha"], max_cases=0)
    assert result["feasible"] is False
    assert "pins_exceed_max_cases" in refusal_codes(result)


def test_all_set_limits_are_enforced_together() -> None:
    result = select_budgeted_cases(
        CASES, max_cases=3, max_cost_usd=0.11, max_runtime_s=3.0
    )
    assert result["feasible"] is True
    totals = result["totals"]
    assert totals["cases"] <= 3
    assert totals["cost_usd"] is not None and totals["cost_usd"] <= 0.11
    assert totals["runtime_s"] is not None and totals["runtime_s"] <= 3.0
    # alpha (runtime 5.0) cannot fit the runtime budget; gamma is cheapest.
    assert "alpha" not in result["selected_ids"]


def test_unknown_cost_under_cost_budget_is_omitted_as_unknown_cost() -> None:
    candidates = CASES + [case("mystery", tags=["deep"], runtime_s=1.0, detections=["c9"])]
    result = select_budgeted_cases(candidates, max_cost_usd=1.0)
    assert "mystery" not in result["selected_ids"]
    assert omitted_reasons(result)["mystery"] == "unknown_cost"


def test_unknown_runtime_under_runtime_budget_is_omitted_as_unknown_runtime() -> None:
    candidates = CASES + [case("mystery", tags=["deep"], cost_usd=0.01, detections=["c9"])]
    result = select_budgeted_cases(candidates, max_runtime_s=100.0)
    assert "mystery" not in result["selected_ids"]
    assert omitted_reasons(result)["mystery"] == "unknown_runtime"


def test_unknown_cost_wins_over_unknown_runtime_in_the_omitted_reason() -> None:
    candidates = [case("mystery", tags=["deep"], detections=["c9"])]
    result = select_budgeted_cases(candidates, max_cost_usd=1.0, max_runtime_s=100.0)
    assert omitted_reasons(result)["mystery"] == "unknown_cost"


def test_unknown_dimensions_without_budgets_are_selectable_and_totalled_as_none() -> None:
    candidates = [case("mystery", tags=["deep"], detections=["c9"])]
    result = select_budgeted_cases(candidates)
    assert result["feasible"] is True
    assert result["selected_ids"] == ["mystery"]
    totals = result["totals"]
    assert totals["cost_usd"] is None and totals["runtime_s"] is None
    assert totals["unknown_cost_count"] == 1
    assert totals["unknown_runtime_count"] == 1


# --- Greedy distinct detections and ties ------------------------------------


def test_cheaper_case_covering_the_same_failures_wins() -> None:
    candidates = [
        case("pricey", tags=["smoke"], cost_usd=0.50, runtime_s=9.0, detections=["c1"]),
        case("cheap", tags=["smoke"], cost_usd=0.05, runtime_s=1.0, detections=["c1"]),
    ]
    result = select_budgeted_cases(candidates)
    assert result["selected_ids"] == ["cheap"]
    assert omitted_reasons(result)["pricey"] == "no_distinct_detections"


def test_cheaper_case_wins_under_a_tight_case_budget() -> None:
    candidates = [
        case("pricey", tags=["smoke"], cost_usd=0.50, runtime_s=9.0, detections=["c1"]),
        case("cheap", tags=["smoke"], cost_usd=0.05, runtime_s=1.0, detections=["c1"]),
    ]
    result = select_budgeted_cases(candidates, max_cases=1)
    assert result["selected_ids"] == ["cheap"]
    assert omitted_reasons(result)["pricey"] == "max_cases_reached"


def test_ties_break_by_runtime_then_case_id() -> None:
    candidates = [
        case("b-case", tags=["smoke"], cost_usd=0.05, runtime_s=2.0, detections=["c1"]),
        case("a-case", tags=["smoke"], cost_usd=0.05, runtime_s=2.0, detections=["c1"]),
        case("slow", tags=["smoke"], cost_usd=0.05, runtime_s=9.0, detections=["c1"]),
    ]
    result = select_budgeted_cases(candidates, max_cases=1)
    assert result["selected_ids"] == ["a-case"]


def test_known_cost_beats_unknown_cost_in_a_tie() -> None:
    candidates = [
        case("known", tags=["smoke"], cost_usd=0.05, runtime_s=1.0, detections=["c1"]),
        case("unknown", tags=["smoke"], runtime_s=1.0, detections=["c1"]),
    ]
    result = select_budgeted_cases(candidates, max_cases=1)
    assert result["selected_ids"] == ["known"]


def test_greedy_picks_the_most_new_detections_first() -> None:
    candidates = [
        case("few", tags=["smoke"], cost_usd=0.01, runtime_s=1.0, detections=["c1"]),
        case("many", tags=["smoke"], cost_usd=0.01, runtime_s=1.0, detections=["c1", "c2", "c3"]),
    ]
    result = select_budgeted_cases(candidates, max_cases=1)
    assert result["selected_ids"] == ["many"]
    assert result["selected"][0]["reason"] == "distinct_detections"
    assert result["selected"][0]["new_detections"] == ["c1", "c2", "c3"]


def test_greedy_counts_only_detections_not_already_covered() -> None:
    candidates = [
        case("first", tags=["smoke"], cost_usd=0.01, runtime_s=1.0, detections=["c1", "c2"]),
        case("overlap", tags=["smoke"], cost_usd=0.01, runtime_s=1.0, detections=["c1", "c2"]),
        case("fresh", tags=["smoke"], cost_usd=0.01, runtime_s=1.0, detections=["c3"]),
    ]
    result = select_budgeted_cases(candidates)
    assert result["selected_ids"] == ["first", "fresh"]
    assert omitted_reasons(result)["overlap"] == "no_distinct_detections"
    assert result["totals"]["detection_ids"] == ["c1", "c2", "c3"]


def test_budget_reason_outranks_no_distinct_detections_in_omitted() -> None:
    # The documented omitted-reason priority decides budget limits first.
    candidates = [
        case("first", tags=["smoke"], cost_usd=0.01, runtime_s=1.0, detections=["c1", "c2"]),
        case("overlap", tags=["smoke"], cost_usd=0.01, runtime_s=1.0, detections=["c1", "c2"]),
        case("fresh", tags=["smoke"], cost_usd=0.01, runtime_s=1.0, detections=["c3"]),
    ]
    result = select_budgeted_cases(candidates, max_cases=2)
    assert result["selected_ids"] == ["first", "fresh"]
    assert omitted_reasons(result)["overlap"] == "max_cases_reached"


def test_selection_is_deterministic_regardless_of_candidate_order() -> None:
    baseline = select_budgeted_cases(
        CASES, max_cases=2, max_cost_usd=1.0, required_tags=["smoke"]
    )
    for seed in range(10):
        shuffled = list(CASES)
        random.Random(seed).shuffle(shuffled)
        assert (
            select_budgeted_cases(
                shuffled, max_cases=2, max_cost_usd=1.0, required_tags=["smoke"]
            )
            == baseline
        )


# --- Result shape -----------------------------------------------------------


def test_empty_candidates_are_a_feasible_empty_selection() -> None:
    result = select_budgeted_cases([])
    assert result["feasible"] is True
    assert result["selected_ids"] == [] and result["omitted"] == []
    assert result["totals"]["cases"] == 0
    assert result["covered_tags"] == []


def test_result_is_json_able_and_carries_the_heuristic() -> None:
    result = select_budgeted_cases(CASES, max_cases=2, pinned_ids=["alpha"])
    roundtripped = json.loads(json.dumps(result))
    assert roundtripped == result
    assert result["heuristic"] == HEURISTIC
    assert isinstance(result["heuristic"], str) and result["heuristic"]
    for key in (
        "feasible",
        "selected_ids",
        "selected",
        "omitted",
        "reasons",
        "constraints",
        "totals",
        "covered_tags",
        "heuristic",
    ):
        assert key in result


def test_selected_entries_carry_id_reason_tags_cost_runtime() -> None:
    result = select_budgeted_cases(CASES, pinned_ids=["alpha"])
    entry = result["selected"][0]
    assert entry["id"] == "alpha"
    assert entry["reason"] == "pinned"
    assert entry["tags"] == ["smoke"]
    assert entry["cost_usd"] == 0.10
    assert entry["runtime_s"] == 5.0


def test_omitted_entries_are_sorted_by_id() -> None:
    result = select_budgeted_cases(CASES, max_cases=1)
    ids = [entry["id"] for entry in result["omitted"]]
    assert ids == sorted(ids)


def test_covered_tags_are_the_sorted_union_of_selected_tags() -> None:
    result = select_budgeted_cases(CASES, pinned_ids=["beta", "gamma"])
    assert result["covered_tags"] == ["deep", "smoke"]


def test_constraints_echo_unset_limits_as_none() -> None:
    result = select_budgeted_cases(CASES)
    assert result["constraints"] == {
        "max_cases": None,
        "max_cost_usd": None,
        "max_runtime_s": None,
        "pinned_ids": [],
        "required_tags": [],
    }


# --- Malformed input --------------------------------------------------------


def test_duplicate_candidate_ids_raise() -> None:
    with pytest.raises(ValueError, match="duplicate candidate id"):
        select_budgeted_cases([case("a"), case("a")])


def test_candidate_without_id_raises() -> None:
    with pytest.raises(ValueError, match="no id"):
        select_budgeted_cases([{"tags": ["smoke"]}])


def test_detections_that_are_not_a_list_raise() -> None:
    with pytest.raises(ValueError, match="detections"):
        select_budgeted_cases([{"id": "a", "detections": 5}])


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"max_cases": -1}, "max_cases"),
        ({"max_cost_usd": -0.5}, "max_cost_usd"),
        ({"max_runtime_s": float("nan")}, "max_runtime_s"),
        ({"max_runtime_s": float("inf")}, "max_runtime_s"),
        ({"max_cases": True}, "max_cases"),
        ({"max_cost_usd": "lots"}, "max_cost_usd"),
    ],
)
def test_invalid_limits_raise(kwargs: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        select_budgeted_cases(CASES, **kwargs)


def test_non_numeric_cost_is_treated_as_unknown_not_free() -> None:
    candidates = [{"id": "a", "cost_usd": "free", "runtime_s": 1.0, "detections": ["c1"]}]
    result = select_budgeted_cases(candidates, max_cost_usd=1.0)
    assert result["selected_ids"] == []
    assert omitted_reasons(result)["a"] == "unknown_cost"


# --- Router -----------------------------------------------------------------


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
            "candidates": CASES,
            "max_cases": 2,
            "max_cost_usd": 1.0,
            "required_tags": ["smoke"],
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["feasible"] is True
    assert body["selected_ids"]
    assert body["constraints"]["max_cases"] == 2
    assert body["heuristic"] == HEURISTIC
    json.dumps(body)


async def test_optimize_selection_route_refuses_an_unknown_pin(
    client: httpx.AsyncClient,
) -> None:
    response = await client.post(
        "/api/v1/evaluations/optimize-selection",
        json={"candidates": CASES, "pinned_ids": ["nope"]},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["feasible"] is False
    assert body["selected_ids"] == []
    assert body["reasons"][0]["code"] == "unknown_pin"
    assert body["constraints"]["pinned_ids"] == ["nope"]


async def test_optimize_selection_route_rejects_malformed_input(
    client: httpx.AsyncClient,
) -> None:
    response = await client.post(
        "/api/v1/evaluations/optimize-selection",
        json={"candidates": [{"id": "a"}, {"id": "a"}], "max_cases": -1},
    )
    assert response.status_code == 400
