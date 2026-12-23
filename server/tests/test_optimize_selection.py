"""Tests for #117: budgeted case selection with protected coverage.

Covers the scenarios the issue names -- overlapping tags, impossible pins,
zero budget, a cheaper case covering the same failures -- plus combined
limits, unknown cost/runtime handling, determinism regardless of input order,
and the refusal shapes.
"""

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nimbus.evals.optimize_selection import select_budgeted_cases
from nimbus.routers import runs


def case(cid, *, tags=None, category=None, cost=None, runtime=None, detections=()):
    return {
        "id": cid,
        "tags": tags,
        "category": category,
        "cost_usd": cost,
        "runtime_s": runtime,
        "detections": list(detections),
    }


def omitted_reasons(result):
    return {entry["id"]: entry["reason"] for entry in result["omitted"]}


# -- Basic shape ---------------------------------------------------------


def test_result_shape_and_json_able():
    result = select_budgeted_cases(
        [case("a", tags=["x"], cost=1.0, runtime=2.0, detections=["c1"])],
        max_cases=3,
        max_cost_usd=10.0,
        max_runtime_s=60.0,
        pinned_ids=("a",),
        required_tags=("x",),
    )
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
        assert key in result, key
    json.dumps(result)  # must be JSON-able
    assert isinstance(result["heuristic"], str) and result["heuristic"]


def test_constraints_echoed_unchanged():
    result = select_budgeted_cases(
        [case("a", cost=1.0)],
        max_cases=2,
        max_cost_usd=5.0,
        max_runtime_s=None,
        pinned_ids=("b", "a"),
        required_tags=("t2", "t1"),
    )
    assert result["constraints"] == {
        "max_cases": 2,
        "max_cost_usd": 5.0,
        "max_runtime_s": None,
        "pinned_ids": ["b", "a"],
        "required_tags": ["t2", "t1"],
    }


def test_no_limits_selects_greedy_distinct_cover():
    result = select_budgeted_cases(
        [
            case("a", cost=1.0, detections=["d1"]),
            case("b", cost=1.0, detections=["d1"]),  # redundant with a
            case("c", cost=1.0, detections=["d2"]),
        ]
    )
    assert result["feasible"] is True
    assert result["selected_ids"] == ["a", "c"]
    assert omitted_reasons(result) == {"b": "no_new_detections"}
    assert result["totals"]["detections"] == 2


# -- Pins -----------------------------------------------------------------


def test_pins_selected_first_in_id_order():
    result = select_budgeted_cases(
        [
            case("b", cost=1.0, detections=["d1"]),
            case("a", cost=1.0, detections=["d2"]),
            case("c", cost=1.0, detections=["d3"]),
        ],
        pinned_ids=("b", "a"),
    )
    assert result["feasible"] is True
    assert result["selected_ids"][:2] == ["a", "b"]
    reasons = {s["id"]: s["reason"] for s in result["selected"]}
    assert reasons["a"] == "pinned"
    assert reasons["b"] == "pinned"


def test_unknown_pin_is_infeasible():
    result = select_budgeted_cases(
        [case("a", cost=1.0)], pinned_ids=("ghost",)
    )
    assert result["feasible"] is False
    assert result["selected_ids"] == []
    assert result["reasons"][0]["code"] == "unknown_pin"
    assert result["constraints"]["pinned_ids"] == ["ghost"]


def test_pins_exceeding_max_cases_is_infeasible():
    result = select_budgeted_cases(
        [case("a", cost=1.0), case("b", cost=1.0)],
        max_cases=1,
        pinned_ids=("a", "b"),
    )
    assert result["feasible"] is False
    assert result["selected_ids"] == []
    assert result["reasons"][0]["code"] == "pins_exceed_max_cases"


def test_pins_exceeding_cost_budget_is_infeasible():
    result = select_budgeted_cases(
        [case("a", cost=3.0), case("b", cost=4.0)],
        max_cost_usd=5.0,
        pinned_ids=("a", "b"),
    )
    assert result["feasible"] is False
    assert result["reasons"][0]["code"] == "pins_exceed_max_cost"


def test_pins_exceeding_runtime_budget_is_infeasible():
    result = select_budgeted_cases(
        [case("a", runtime=3.0), case("b", runtime=4.0)],
        max_runtime_s=5.0,
        pinned_ids=("a", "b"),
    )
    assert result["feasible"] is False
    assert result["reasons"][0]["code"] == "pins_exceed_max_runtime"


def test_pin_with_unknown_cost_under_budget_is_infeasible():
    result = select_budgeted_cases(
        [case("a", cost=None)], max_cost_usd=5.0, pinned_ids=("a",)
    )
    assert result["feasible"] is False
    assert result["reasons"][0]["code"] == "pin_unknown_cost"


def test_pin_with_unknown_runtime_under_budget_is_infeasible():
    result = select_budgeted_cases(
        [case("a", runtime=None)], max_runtime_s=5.0, pinned_ids=("a",)
    )
    assert result["feasible"] is False
    assert result["reasons"][0]["code"] == "pin_unknown_runtime"


def test_pin_with_unknown_cost_without_budget_selects():
    result = select_budgeted_cases(
        [case("a", cost=None, runtime=1.0, detections=["d1"])],
        pinned_ids=("a",),
    )
    assert result["feasible"] is True
    assert result["selected_ids"] == ["a"]
    # Unknown cost is never priced as free: the dimension totals to None.
    assert result["totals"]["cost_usd"] is None
    assert result["totals"]["unknown_cost_count"] == 1
    assert result["totals"]["runtime_s"] == 1.0


# -- Required tags ---------------------------------------------------------


def test_overlapping_tags_covered_by_one_case():
    result = select_budgeted_cases(
        [
            case("a", tags=["x", "y"], cost=1.0, detections=["d1"]),
            case("b", tags=["x"], cost=1.0, detections=["d2"]),
            case("c", tags=["y"], cost=1.0, detections=["d3"]),
        ],
        required_tags=("x", "y"),
    )
    assert result["feasible"] is True
    # The case covering both tags wins the greedy cover.
    assert result["selected_ids"][0] == "a"
    assert result["covered_tags"] == ["x", "y"]
    selected = {s["id"]: s for s in result["selected"]}
    assert selected["a"]["reason"] == "required_tag"
    assert selected["a"]["covers"] == ["x", "y"]


def test_required_tags_need_separate_cases():
    result = select_budgeted_cases(
        [
            case("a", tags=["x"], cost=1.0, detections=["d1"]),
            case("b", tags=["y"], cost=1.0, detections=["d2"]),
        ],
        required_tags=("x", "y"),
    )
    assert result["feasible"] is True
    assert result["selected_ids"] == ["a", "b"]
    assert result["covered_tags"] == ["x", "y"]


def test_category_falls_back_to_tag():
    result = select_budgeted_cases(
        [case("a", category="billing", cost=1.0, detections=["d1"])],
        required_tags=("billing",),
    )
    assert result["feasible"] is True
    assert result["selected_ids"] == ["a"]
    assert result["covered_tags"] == ["billing"]


def test_uncoverable_required_tag_is_infeasible():
    result = select_budgeted_cases(
        [case("a", tags=["x"], cost=1.0)], required_tags=("zzz",)
    )
    assert result["feasible"] is False
    assert result["selected_ids"] == []
    assert result["reasons"][0]["code"] == "uncoverable_tag"
    assert result["constraints"]["required_tags"] == ["zzz"]


def test_unknown_cost_only_required_tag_is_infeasible():
    result = select_budgeted_cases(
        [
            case("a", tags=["x"], cost=None),
            case("b", tags=["y"], cost=1.0),
        ],
        max_cost_usd=5.0,
        required_tags=("x",),
    )
    assert result["feasible"] is False
    assert result["reasons"][0]["code"] == "unknown_cost_only_tag"


def test_unknown_runtime_only_required_tag_is_infeasible():
    result = select_budgeted_cases(
        [case("a", tags=["x"], runtime=None)],
        max_runtime_s=5.0,
        required_tags=("x",),
    )
    assert result["feasible"] is False
    assert result["reasons"][0]["code"] == "unknown_runtime_only_tag"


def test_required_coverage_that_cannot_fit_is_infeasible():
    result = select_budgeted_cases(
        [
            case("a", tags=["x"], cost=4.0),
            case("b", tags=["y"], cost=4.0),
        ],
        max_cost_usd=5.0,
        required_tags=("x", "y"),
    )
    assert result["feasible"] is False
    assert result["selected_ids"] == []
    codes = {r["code"] for r in result["reasons"]}
    assert "required_coverage_exceeds_max_cost" in codes
    # Constraints are echoed, never silently dropped.
    assert result["constraints"]["required_tags"] == ["x", "y"]
    assert result["constraints"]["max_cost_usd"] == 5.0


def test_required_coverage_exceeding_max_cases_is_infeasible():
    result = select_budgeted_cases(
        [
            case("a", tags=["x"], cost=1.0),
            case("b", tags=["y"], cost=1.0),
        ],
        max_cases=1,
        required_tags=("x", "y"),
    )
    assert result["feasible"] is False
    codes = {r["code"] for r in result["reasons"]}
    assert "required_coverage_exceeds_max_cases" in codes


def test_pinned_case_covers_required_tag():
    result = select_budgeted_cases(
        [
            case("a", tags=["x"], cost=1.0, detections=["d1"]),
            case("b", tags=["y"], cost=1.0, detections=["d2"]),
        ],
        pinned_ids=("a",),
        required_tags=("x",),
    )
    assert result["feasible"] is True
    assert result["covered_tags"] == ["x"]
    # The pin covers the required tag; b is still added for its distinct d2.
    assert result["selected_ids"] == ["a", "b"]


# -- Zero budget -----------------------------------------------------------


def test_zero_max_cases_gives_feasible_empty_selection():
    result = select_budgeted_cases(
        [case("a", cost=1.0, detections=["d1"])], max_cases=0
    )
    assert result["feasible"] is True
    assert result["selected_ids"] == []
    assert result["selected"] == []
    assert result["totals"]["cases"] == 0
    assert omitted_reasons(result) == {"a": "over_max_cases"}


def test_zero_cost_budget_gives_feasible_empty_selection():
    result = select_budgeted_cases(
        [case("a", cost=1.0, detections=["d1"])], max_cost_usd=0.0
    )
    assert result["feasible"] is True
    assert result["selected_ids"] == []
    assert omitted_reasons(result) == {"a": "over_max_cost"}


def test_zero_runtime_budget_gives_feasible_empty_selection():
    result = select_budgeted_cases(
        [case("a", runtime=1.0, detections=["d1"])], max_runtime_s=0.0
    )
    assert result["feasible"] is True
    assert result["selected_ids"] == []
    assert omitted_reasons(result) == {"a": "over_max_runtime"}


def test_zero_budget_with_unknown_cost_is_unselectable_not_free():
    result = select_budgeted_cases(
        [case("a", cost=None, detections=["d1"])], max_cost_usd=0.0
    )
    assert result["feasible"] is True
    assert result["selected_ids"] == []
    assert omitted_reasons(result) == {"a": "unknown_cost"}


# -- Unknown cost/runtime ---------------------------------------------------


def test_unknown_cost_under_budget_is_omitted():
    result = select_budgeted_cases(
        [
            case("a", cost=None, detections=["d1"]),
            case("b", cost=1.0, detections=["d2"]),
        ],
        max_cost_usd=5.0,
    )
    assert result["feasible"] is True
    assert result["selected_ids"] == ["b"]
    assert omitted_reasons(result) == {"a": "unknown_cost"}


def test_unknown_runtime_under_budget_is_omitted():
    result = select_budgeted_cases(
        [
            case("a", runtime=None, detections=["d1"]),
            case("b", runtime=1.0, detections=["d2"]),
        ],
        max_runtime_s=5.0,
    )
    assert result["feasible"] is True
    assert result["selected_ids"] == ["b"]
    assert omitted_reasons(result) == {"a": "unknown_runtime"}


def test_unknown_cost_without_budget_selects_and_totals_none():
    result = select_budgeted_cases(
        [
            case("a", cost=None, runtime=2.0, detections=["d1"]),
            case("b", cost=1.0, runtime=1.0, detections=["d2"]),
        ]
    )
    assert result["feasible"] is True
    assert set(result["selected_ids"]) == {"a", "b"}
    assert result["totals"]["cost_usd"] is None
    assert result["totals"]["unknown_cost_count"] == 1
    assert result["totals"]["runtime_s"] == 3.0
    assert result["totals"]["unknown_runtime_count"] == 0


def test_unknown_runtime_without_budget_totals_none():
    result = select_budgeted_cases(
        [case("a", cost=1.0, runtime=None, detections=["d1"])]
    )
    assert result["feasible"] is True
    assert result["selected_ids"] == ["a"]
    assert result["totals"]["runtime_s"] is None
    assert result["totals"]["unknown_runtime_count"] == 1
    assert result["totals"]["cost_usd"] == 1.0


def test_unknowns_sort_after_known_in_ties():
    # Same detections: the known-cost case wins over the unknown-cost one.
    result = select_budgeted_cases(
        [
            case("a", cost=None, detections=["d1"]),
            case("b", cost=5.0, detections=["d1"]),
        ]
    )
    assert result["selected_ids"] == ["b"]
    assert omitted_reasons(result) == {"a": "no_new_detections"}


# -- Cheaper case covering the same failures --------------------------------


def test_cheaper_case_covering_same_failures_wins():
    result = select_budgeted_cases(
        [
            case("expensive", cost=9.0, runtime=1.0, detections=["d1", "d2"]),
            case("cheap", cost=1.0, runtime=1.0, detections=["d1", "d2"]),
        ],
        max_cost_usd=10.0,
    )
    assert result["feasible"] is True
    assert result["selected_ids"] == ["cheap"]
    assert omitted_reasons(result) == {"expensive": "no_new_detections"}
    assert result["totals"]["cost_usd"] == 1.0


def test_tie_break_lower_runtime_then_id():
    result = select_budgeted_cases(
        [
            case("b", cost=1.0, runtime=5.0, detections=["d1"]),
            case("a", cost=1.0, runtime=5.0, detections=["d1"]),
            case("c", cost=1.0, runtime=1.0, detections=["d1"]),
        ]
    )
    # c wins on runtime; a and b tie on cost+runtime, so id decides.
    assert result["selected_ids"] == ["c"]


def test_tie_break_case_id_when_cost_and_runtime_equal():
    result = select_budgeted_cases(
        [
            case("b", cost=1.0, runtime=1.0, detections=["d1"]),
            case("a", cost=1.0, runtime=1.0, detections=["d1"]),
        ]
    )
    assert result["selected_ids"] == ["a"]


# -- Combined limits ---------------------------------------------------------


def test_combined_limits_enforced_together():
    result = select_budgeted_cases(
        [
            case("a", cost=1.0, runtime=1.0, detections=["d1"]),
            case("b", cost=1.0, runtime=1.0, detections=["d2"]),
            case("c", cost=1.0, runtime=1.0, detections=["d3"]),
        ],
        max_cases=2,
        max_cost_usd=10.0,
        max_runtime_s=10.0,
    )
    assert result["feasible"] is True
    assert len(result["selected_ids"]) == 2
    assert result["totals"]["cases"] == 2
    assert result["totals"]["cost_usd"] == 2.0
    assert result["totals"]["runtime_s"] == 2.0


def test_cost_limit_binds_before_case_limit():
    result = select_budgeted_cases(
        [
            case("a", cost=3.0, runtime=1.0, detections=["d1"]),
            case("b", cost=3.0, runtime=1.0, detections=["d2"]),
            case("c", cost=3.0, runtime=1.0, detections=["d3"]),
        ],
        max_cases=3,
        max_cost_usd=5.0,
    )
    assert result["feasible"] is True
    assert len(result["selected_ids"]) == 1
    assert result["totals"]["cost_usd"] == 3.0
    reasons = omitted_reasons(result)
    assert reasons == {"b": "over_max_cost", "c": "over_max_cost"}


def test_runtime_limit_binds():
    result = select_budgeted_cases(
        [
            case("a", cost=1.0, runtime=4.0, detections=["d1"]),
            case("b", cost=1.0, runtime=4.0, detections=["d2"]),
        ],
        max_runtime_s=5.0,
    )
    assert result["feasible"] is True
    assert len(result["selected_ids"]) == 1
    assert omitted_reasons(result)["b"] == "over_max_runtime"


def test_pins_plus_greedy_respect_remaining_budget():
    result = select_budgeted_cases(
        [
            case("pin", cost=4.0, runtime=1.0, detections=["d0"]),
            case("a", cost=4.0, runtime=1.0, detections=["d1"]),
            case("b", cost=1.0, runtime=1.0, detections=["d2"]),
        ],
        max_cost_usd=5.0,
        pinned_ids=("pin",),
    )
    assert result["feasible"] is True
    assert result["selected_ids"] == ["pin", "b"]
    assert omitted_reasons(result) == {"a": "over_max_cost"}
    assert result["totals"]["cost_usd"] == 5.0


# -- Greedy distinct detections ----------------------------------------------


def test_greedy_prefers_most_new_detections():
    result = select_budgeted_cases(
        [
            case("a", cost=1.0, detections=["d1"]),
            case("b", cost=1.0, detections=["d1", "d2", "d3"]),
        ],
        max_cases=1,
    )
    assert result["selected_ids"] == ["b"]
    assert result["totals"]["detections"] == 3


def test_greedy_skips_cases_with_nothing_new():
    result = select_budgeted_cases(
        [
            case("a", cost=1.0, detections=["d1", "d2"]),
            case("b", cost=1.0, detections=["d1"]),
            case("c", cost=1.0, detections=[]),
        ]
    )
    assert result["selected_ids"] == ["a"]
    assert omitted_reasons(result) == {
        "b": "no_new_detections",
        "c": "no_new_detections",
    }


def test_required_coverage_detections_count_toward_coverage():
    # The required-tag pick already covers d1, so the greedy phase must not
    # re-add a case just for d1.
    result = select_budgeted_cases(
        [
            case("a", tags=["x"], cost=1.0, detections=["d1"]),
            case("b", cost=1.0, detections=["d1"]),
            case("c", cost=1.0, detections=["d2"]),
        ],
        required_tags=("x",),
    )
    assert result["feasible"] is True
    assert result["selected_ids"] == ["a", "c"]
    assert omitted_reasons(result) == {"b": "no_new_detections"}


# -- Determinism --------------------------------------------------------------


def test_deterministic_regardless_of_input_order():
    candidates = [
        case("a", tags=["x"], cost=2.0, runtime=3.0, detections=["d1", "d2"]),
        case("b", tags=["y"], cost=1.0, runtime=1.0, detections=["d2", "d3"]),
        case("c", tags=["x", "y"], cost=3.0, runtime=2.0, detections=["d1"]),
        case("d", cost=None, runtime=None, detections=["d4"]),
        case("e", cost=1.0, runtime=1.0, detections=["d1", "d3"]),
    ]
    kwargs = dict(max_cases=3, max_cost_usd=6.0, required_tags=("x", "y"))
    baseline = select_budgeted_cases(candidates, **kwargs)
    for perm in (
        list(reversed(candidates)),
        [candidates[i] for i in (2, 0, 4, 1, 3)],
        [candidates[i] for i in (4, 3, 2, 1, 0)],
    ):
        result = select_budgeted_cases(perm, **kwargs)
        assert result["selected_ids"] == baseline["selected_ids"]
        assert result["omitted"] == baseline["omitted"]
        assert result["totals"] == baseline["totals"]
        assert result["covered_tags"] == baseline["covered_tags"]


def test_deterministic_ties_regardless_of_input_order():
    candidates = [
        case("b", cost=1.0, runtime=1.0, detections=["d1"]),
        case("a", cost=1.0, runtime=1.0, detections=["d1"]),
        case("c", cost=1.0, runtime=1.0, detections=["d1"]),
    ]
    first = select_budgeted_cases(candidates, max_cases=1)
    second = select_budgeted_cases(list(reversed(candidates)), max_cases=1)
    assert first["selected_ids"] == ["a"]
    assert second["selected_ids"] == ["a"]


# -- Refusal shape -------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(pinned_ids=("ghost",)),
        dict(max_cases=1, pinned_ids=("a", "b")),
        dict(max_cost_usd=1.0, pinned_ids=("a", "b")),
        dict(required_tags=("nope",)),
    ],
)
def test_refusal_shape(kwargs):
    result = select_budgeted_cases(
        [
            case("a", tags=["x"], cost=1.0, runtime=1.0, detections=["d1"]),
            case("b", tags=["y"], cost=1.0, runtime=1.0, detections=["d2"]),
        ],
        **kwargs,
    )
    assert result["feasible"] is False
    assert result["selected_ids"] == []
    assert result["selected"] == []
    assert isinstance(result["reasons"], list) and result["reasons"]
    for reason in result["reasons"]:
        assert "code" in reason
    # Constraints echoed unchanged, never silently dropped.
    assert result["constraints"]["max_cases"] == kwargs.get("max_cases")
    assert result["constraints"]["max_cost_usd"] == kwargs.get("max_cost_usd")
    assert result["constraints"]["pinned_ids"] == list(kwargs.get("pinned_ids", ()))
    assert result["constraints"]["required_tags"] == list(kwargs.get("required_tags", ()))
    json.dumps(result)


def test_empty_candidates_no_constraints_is_feasible_empty():
    result = select_budgeted_cases([])
    assert result["feasible"] is True
    assert result["selected_ids"] == []
    assert result["omitted"] == []
    assert result["totals"]["cases"] == 0


def test_empty_candidates_with_pin_is_infeasible():
    result = select_budgeted_cases([], pinned_ids=("a",))
    assert result["feasible"] is False
    assert result["reasons"][0]["code"] == "unknown_pin"


def test_heuristic_explains_the_heuristic():
    result = select_budgeted_cases([case("a", cost=1.0, detections=["d1"])])
    heuristic = result["heuristic"]
    assert "greedy" in heuristic.lower()
    assert "distinct" in heuristic.lower()
    assert "tie" in heuristic.lower()
    assert "deterministic" in heuristic.lower()
    assert "unknown" in heuristic.lower()


# -- HTTP endpoint ------------------------------------------------------------


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(runs.router, prefix="/api/v1")
    return TestClient(app)


def test_endpoint_selects_and_explains():
    response = _client().post(
        "/api/v1/evaluations/optimize-selection",
        json={
            "candidates": [
                {
                    "id": "a",
                    "tags": ["x"],
                    "cost_usd": 1.0,
                    "runtime_s": 2.0,
                    "detections": ["c1"],
                },
                {
                    "id": "b",
                    "tags": ["y"],
                    "cost_usd": 5.0,
                    "runtime_s": 1.0,
                    "detections": ["c1"],
                },
            ],
            "max_cost_usd": 3.0,
            "required_tags": ["x"],
        },
    )
    assert response.status_code == 200
    result = response.json()
    assert result["feasible"] is True
    assert result["selected_ids"] == ["a"]
    assert result["selected"][0]["reason"] == "required_tag"
    assert result["omitted"] == [{"id": "b", "reason": "no_new_detections"}]
    assert result["constraints"]["max_cost_usd"] == 3.0
    assert result["constraints"]["required_tags"] == ["x"]
    assert result["totals"]["cost_usd"] == 1.0
    assert result["covered_tags"] == ["x"]


def test_endpoint_refusal_echoes_constraints():
    response = _client().post(
        "/api/v1/evaluations/optimize-selection",
        json={
            "candidates": [{"id": "a", "cost_usd": 1.0, "detections": ["c1"]}],
            "pinned_ids": ["ghost"],
            "max_cases": 2,
        },
    )
    assert response.status_code == 200
    result = response.json()
    assert result["feasible"] is False
    assert result["selected_ids"] == []
    assert result["reasons"][0]["code"] == "unknown_pin"
    assert result["constraints"] == {
        "max_cases": 2,
        "max_cost_usd": None,
        "max_runtime_s": None,
        "pinned_ids": ["ghost"],
        "required_tags": [],
    }
