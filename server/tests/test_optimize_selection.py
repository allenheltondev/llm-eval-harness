"""Budgeted selection of a smaller suite (#117): the pure selection, then the route over it."""

from __future__ import annotations

import copy
import itertools
import json
import random
from collections.abc import AsyncIterator, Iterable
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.config import Settings
from nimbus.errors import register_exception_handlers
from nimbus.evals import cloud
from nimbus.evals.ddb_reader import EvalTable
from nimbus.evals.optimize_selection import select_budgeted_cases
from nimbus.routers import runs
from nimbus.store import db, ddb_items
from nimbus.store.history import EvaluationRecord, RunRecord
from nimbus.store.repo import get_history_repo
from tests.fake_table import FakeTable


def case(
    case_id: str,
    detections: list[str] | None = None,
    *,
    cost: Any = 1.0,
    runtime: Any = 10.0,
    **labels: Any,
) -> dict[str, Any]:
    return {
        "id": case_id,
        "cost_usd": cost,
        "runtime_s": runtime,
        "detections": detections or [],
        **labels,
    }


def select(candidates: list[dict[str, Any]], **constraints: Any) -> dict[str, Any]:
    """``select_budgeted_cases``, holding every answer to what is always true of one."""
    before = copy.deepcopy(candidates)
    result = select_budgeted_cases(candidates, **constraints)
    json.dumps(result, allow_nan=False)
    assert candidates == before, "the candidates were changed"
    assert result["selected_ids"] == [row["id"] for row in result["selected"]]
    listed = [*result["selected_ids"], *(row["id"] for row in result["omitted"])]
    assert sorted(listed) == sorted(candidate["id"] for candidate in candidates)
    assert result["feasible"] is not bool(result["reasons"])
    for said in [*result["selected"], *result["omitted"], *result["reasons"]]:
        assert isinstance(said["message"], str) and said["message"].endswith(".")
    return result


def why(result: dict[str, Any]) -> dict[str, str]:
    """Case id to reason code, for the selected and the omitted alike."""
    return {row["id"]: row["reason"] for row in [*result["selected"], *result["omitted"]]}


def codes(result: dict[str, Any]) -> list[str]:
    return [reason["code"] for reason in result["reasons"]]


# --------------------------------------------------------------------------- #
# What is chosen
# --------------------------------------------------------------------------- #


def test_a_cheaper_case_that_catches_the_same_failures_wins():
    result = select([case("dear", ["r1", "r2"], cost=5), case("cheap", ["r2", "r1"], cost=1)])

    assert why(result) == {"cheap": "additional_detections", "dear": "no_additional_detections"}
    assert result["totals"]["detections"] == result["totals"]["detections_available"] == 2


def test_only_distinct_new_regressions_count():
    # "loud" lists the most detections and catches one regression; "wide" catches two.
    result = select(
        [case("loud", ["r1", "r1", "r1", "r1"]), case("wide", ["r1", "r2"]), case("none")]
    )

    assert result["selected_ids"] == ["wide"]
    assert result["selected"][0]["new_detections"] == ["r1", "r2"]
    assert why(result) == {
        "wide": "additional_detections",
        "loud": "no_additional_detections",
        "none": "no_detections",
    }


def test_ties_go_to_cost_then_runtime_then_id_in_any_input_order():
    tied = [
        case("a-slow", ["r1"], cost=1, runtime=20),
        case("b", ["r1"], cost=1, runtime=10),
        case("c", ["r1"], cost=1, runtime=10),
        case("d-dear", ["r1"], cost=2, runtime=1),
        case("e-unpriced", ["r1"], cost=None, runtime=1),
    ]
    first = select(tied)

    assert first["selected_ids"] == ["b"]
    for order in itertools.permutations(tied):
        assert select(list(order)) == first


def test_every_limit_that_is_set_applies_at_once():
    pool = [
        case("long", ["r1", "r2", "r3"], cost=1, runtime=90),
        case("dear", ["r4", "r5"], cost=9, runtime=5),
        case("a", ["r6"], cost=1, runtime=5),
        case("b", ["r2"], cost=1, runtime=10),
        case("c", ["r7"], cost=1, runtime=20),
        case("d", ["r1"], cost=2, runtime=20),
    ]
    limits = {"max_cases": 3, "max_cost_usd": 5, "max_runtime_s": 60}

    assert select(pool, **limits)["selected_ids"] == ["a", "b", "c"]
    # Each of the three is what keeps something out: lift one and the answer changes.
    assert select(pool, **{**limits, "max_cases": None})["selected_ids"] == ["a", "b", "c", "d"]
    assert select(pool, **{**limits, "max_cost_usd": None})["selected_ids"][0] == "dear"
    assert select(pool, **{**limits, "max_runtime_s": None})["selected_ids"][0] == "long"


def test_an_omitted_case_says_what_it_would_have_caught_and_what_it_was_short_of():
    result = select(
        [case("in", ["r1", "r2"], cost=0.1, runtime=5), case("out", ["r2", "r3"], cost=0.2)],
        max_cost_usd=0.25,
        max_runtime_s=12,
    )

    assert result["omitted"][0]["message"] == (
        "It would catch 1 more regression, but takes $0.2 ($0.15 left of the estimated spend "
        "limit) and 10 s (7 s left of the serial runtime limit)."
    )


def test_a_selection_exactly_at_its_limits_fits():
    # As floats, 0.1 + 0.2 is over 0.3.
    result = select(
        [case("a", ["r1"], cost=0.1, runtime=0.1), case("b", ["r2"], cost=0.2, runtime=0.2)],
        max_cases=2,
        max_cost_usd=0.3,
        max_runtime_s=0.3,
    )

    assert result["selected_ids"] == ["a", "b"]
    assert result["totals"]["cost_usd"] == result["totals"]["runtime_s"] == 0.3


def test_room_left_over_is_not_filled_with_cases_that_catch_nothing_new():
    result = select([case("a", ["r1"]), case("b", ["r1"]), case("c")], max_cases=3)

    assert result["selected_ids"] == ["a"]


@pytest.mark.parametrize("limit", ["max_cases", "max_cost_usd", "max_runtime_s"])
def test_a_zero_budget_selects_nothing_and_is_not_an_error(limit):
    result = select([case("a", ["r1"]), case("b", ["r2"])], **{limit: 0})

    assert result["feasible"] is True
    assert result["selected_ids"] == []
    assert set(why(result).values()) == {f"exceeds_{limit}"}
    assert result["totals"]["cases"] == result["totals"]["cost_usd"] == 0


def test_a_case_known_to_be_free_fits_a_zero_spend_limit():
    # A local model is priced at 0: a known cost, unlike a missing one.
    result = select(
        [case("local", ["r1"], cost=0), case("unpriced", ["r2"], cost=None)], max_cost_usd=0
    )

    assert why(result) == {"local": "additional_detections", "unpriced": "unknown_cost"}


def test_every_row_carries_the_facts_it_was_judged_by():
    result = select(
        [case("in", ["r2", "r1"], tags=["slow"], category="ui"), case("out", cost=None)]
    )

    assert result["selected"] == [
        {
            "id": "in",
            "reason": "additional_detections",
            "message": "Catches 2 regressions that nothing selected before it catches.",
            "tags": ["slow", "ui"],
            "cost_usd": 1,
            "runtime_s": 10,
            "new_detections": ["r1", "r2"],
        }
    ]
    assert result["omitted"] == [
        {
            "id": "out",
            "reason": "no_detections",
            "message": "It caught no regression in this history.",
            "tags": [],
            "cost_usd": None,
            "runtime_s": 10,
        }
    ]


def test_no_candidates_is_an_empty_selection():
    assert select([])["feasible"] is True


# --------------------------------------------------------------------------- #
# Unknown is not free
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("limit", "figure", "reason"),
    [
        ("max_cost_usd", "cost", "unknown_cost"),
        ("max_runtime_s", "runtime", "unknown_runtime"),
    ],
)
def test_an_unknown_figure_is_unselectable_under_its_limit_only(limit, figure, reason):
    pool = [case("known", ["r1"]), case("unknown", ["r1", "r2", "r3"], **{figure: None})]
    total, tally = {
        "cost": ("cost_usd", "unknown_cost_count"),
        "runtime": ("runtime_s", "unknown_runtime_count"),
    }[figure]

    limited = select(pool, **{limit: 1_000})
    assert why(limited) == {"known": "additional_detections", "unknown": reason}
    assert limited["totals"][total] is not None and limited["totals"][tally] == 0

    # Without that limit it may be selected, and then there is no total to report.
    free = select(pool, max_cases=1)
    assert free["selected_ids"] == ["unknown"]
    assert free["totals"][total] is None and free["totals"][tally] == 1
    assert free["totals"][f"known_{total}"] == 0


def test_a_total_with_an_unknown_part_still_says_what_is_known_of_it():
    totals = select([case("a", ["r1"], cost=0.25), case("b", ["r2"], cost=None)])["totals"]

    assert totals["cost_usd"] is None
    assert (totals["known_cost_usd"], totals["unknown_cost_count"]) == (0.25, 1)
    assert (totals["runtime_s"], totals["unknown_runtime_count"]) == (20, 0)


@pytest.mark.parametrize("figure", [None, -1, float("nan"), float("inf"), True, "0.01"])
def test_anything_but_an_amount_is_unknown(figure):
    assert why(select([case("a", ["r1"], cost=figure)], max_cost_usd=5)) == {"a": "unknown_cost"}


def test_a_missing_figure_is_unknown():
    bare = {"id": "a", "detections": ["r1"]}

    assert why(select([bare], max_runtime_s=5)) == {"a": "unknown_runtime"}
    assert select([bare])["totals"]["cost_usd"] is None


# --------------------------------------------------------------------------- #
# Pins
# --------------------------------------------------------------------------- #


def test_pins_come_first_whatever_they_catch_and_use_up_the_budget():
    pool = [case("pin", cost=4), case("best", ["r1", "r2"], cost=2), case("small", ["r1"], cost=1)]

    result = select(pool, pinned_ids=["pin", "pin"], max_cost_usd=5)

    assert why(result) == {
        "pin": "pinned",
        "small": "additional_detections",
        "best": "exceeds_max_cost_usd",
    }
    assert result["totals"]["cost_usd"] == 5


def test_a_pin_that_is_not_a_candidate_refuses_the_selection():
    result = select([case("a", ["r1"])], pinned_ids=["a", "gone"])

    assert codes(result) == ["unknown_pin"]
    assert result["reasons"][0]["id"] == "gone"


@pytest.mark.parametrize(
    ("limits", "short"),
    [
        ({"max_cases": 1}, ["max_cases"]),
        ({"max_cost_usd": 1.5}, ["max_cost_usd"]),
        ({"max_runtime_s": 15}, ["max_runtime_s"]),
        ({"max_cases": 1, "max_cost_usd": 9, "max_runtime_s": 15}, ["max_cases", "max_runtime_s"]),
    ],
)
def test_pins_over_any_limit_refuse_the_selection(limits, short):
    result = select([case("a"), case("b")], pinned_ids=["b", "a"], **limits)

    assert codes(result) == ["pins_exceed_limit"] * len(short)
    assert [reason["limit"] for reason in result["reasons"]] == short


def test_a_pin_with_no_known_cost_cannot_be_held_to_a_spend_limit():
    pool = [case("a", ["r1"], cost=None)]

    refused = select(pool, pinned_ids=["a"], max_cost_usd=100)
    assert codes(refused) == ["pin_unknown_cost"]
    assert why(refused) == {"a": "unknown_cost"}
    assert select(pool, pinned_ids=["a"])["selected_ids"] == ["a"]


# --------------------------------------------------------------------------- #
# Required tags
# --------------------------------------------------------------------------- #


def test_one_case_can_cover_several_required_tags():
    pool = [
        case("x", ["r1"], tags=["x"]),
        case("y", ["r2"], tags=["y"]),
        case("both", cost=1.5, tags=["x", "y"]),
    ]

    result = select(pool, required_tags=["y", "x", "y"], max_cases=1)

    assert why(result)["both"] == "required_tag"
    assert result["selected_ids"] == ["both"]
    assert result["covered_tags"] == ["x", "y"]


def test_a_tag_a_pin_carries_needs_no_other_case():
    result = select(
        [case("pin", tags=["x"]), case("other", tags=["x"], cost=0.1)],
        pinned_ids=["pin"],
        required_tags=["x"],
    )

    assert result["selected_ids"] == ["pin"]


def test_a_category_counts_as_a_tag():
    result = select(
        [case("a", category="ui"), case("b", tags=["slow"], category="api")],
        required_tags=["ui", "api", "slow"],
    )

    assert sorted(result["selected_ids"]) == ["a", "b"]
    assert result["covered_tags"] == ["api", "slow", "ui"]


def test_a_required_tag_is_covered_by_the_case_that_catches_most_then_the_cheapest():
    pool = [
        case("cheap", tags=["x"], cost=0.1),
        case("useful", ["r1"], tags=["x"], cost=3),
        case("useful-too", ["r1"], tags=["x"], cost=2),
    ]

    assert select(pool, required_tags=["x"])["selected_ids"] == ["useful-too"]
    # The catch is only worth it within the budget.
    assert select(pool, required_tags=["x"], max_cost_usd=1)["selected_ids"] == ["cheap"]


def test_a_cover_that_exists_is_found_even_when_the_preferred_case_would_use_up_the_budget():
    # "greedy" carries the most tags and catches the most, and leaves too little for "z".
    pool = [
        case("greedy", ["r1", "r2"], tags=["x", "y"], cost=3),
        case("z", tags=["z"], cost=3),
        case("x", tags=["x"], cost=1),
        case("yz", tags=["y", "z"], cost=3),
    ]

    tight = select(pool, required_tags=["x", "y", "z"], max_cost_usd=5)
    assert sorted(tight["selected_ids"]) == ["x", "yz"]
    loose = select(pool, required_tags=["x", "y", "z"], max_cost_usd=6)
    assert sorted(loose["selected_ids"]) == ["greedy", "yz"]


def test_a_required_tag_no_case_carries_refuses_the_selection():
    result = select([case("a", ["r1"], tags=["x"])], required_tags=["x", "nope"])

    assert codes(result) == ["uncoverable_tag"]
    assert result["reasons"][0]["tag"] == "nope"


def test_a_required_tag_carried_only_by_unpriced_cases_refuses_under_a_spend_limit():
    pool = [
        case("a", tags=["x"], cost=None),
        case("b", tags=["x"], cost=None),
        case("c", ["r1"]),
    ]

    refused = select(pool, required_tags=["x"], max_cost_usd=100)
    assert codes(refused) == ["tag_unknown_cost"]
    assert refused["reasons"][0]["ids"] == ["a", "b"]
    assert why(refused) == {"a": "unknown_cost", "b": "unknown_cost", "c": "infeasible"}
    assert select(pool, required_tags=["x"])["feasible"] is True
    # One priced case is enough.
    priced = select([*pool, case("d", tags=["x"])], required_tags=["x"], max_cost_usd=100)
    assert "d" in priced["selected_ids"]


def test_each_figure_missing_from_a_tags_cases_is_named():
    pool = [case("a", tags=["x"], cost=None), case("b", tags=["x"], runtime=None)]

    result = select(pool, required_tags=["x"], max_cost_usd=9, max_runtime_s=99)

    assert codes(result) == ["tag_unknown_cost", "tag_unknown_runtime"]


@pytest.mark.parametrize(
    ("limits", "short", "said"),
    [
        ({"max_cases": 1}, ["max_cases"], "at least 2 cases (1 case left"),
        ({"max_cost_usd": 1.5}, ["max_cost_usd"], "at least $2 ($1.5 left"),
        ({"max_runtime_s": 0}, ["max_runtime_s"], "at least 20 s (none left"),
        # Two cases are exactly enough: only the money is short.
        ({"max_cases": 2, "max_cost_usd": 1}, ["max_cost_usd"], "at least $2 ($1 left"),
    ],
)
def test_required_tags_that_do_not_fit_say_the_least_they_take(limits, short, said):
    pool = [case("a", tags=["x"]), case("b", tags=["y"]), case("c", tags=["y"], cost=5)]

    result = select(pool, required_tags=["x", "y"], **limits)

    assert codes(result) == ["required_tags_exceed_limits"]
    assert result["reasons"][0]["limits"] == short
    assert result["reasons"][0]["tags"] == ["x", "y"]
    assert said in result["reasons"][0]["message"]


def test_required_tags_that_fit_each_limit_but_not_all_of_them_are_refused():
    pool = [
        case("cheap-slow", tags=["x"], cost=1, runtime=100),
        case("dear-fast", tags=["x"], cost=100, runtime=1),
    ]

    result = select(pool, required_tags=["x"], max_cost_usd=10, max_runtime_s=10)

    assert codes(result) == ["required_tags_exceed_limits"]
    assert result["reasons"][0]["limits"] == ["max_cost_usd", "max_runtime_s"]
    assert "all of them together" in result["reasons"][0]["message"]


# --------------------------------------------------------------------------- #
# Refusals and the contract around them
# --------------------------------------------------------------------------- #


def test_a_refusal_selects_nothing_and_gives_every_constraint_back_as_it_was():
    asked = {
        "max_cases": 1,
        "max_cost_usd": 0.5,
        "max_runtime_s": 3,
        "pinned_ids": ["b", "gone", "b"],
        "required_tags": ["z", "x", "z"],
    }

    result = select([case("a", ["r1"], tags=["x"]), case("b")], **asked)

    assert result["feasible"] is False
    assert result["constraints"] == asked
    assert result["selected"] == result["covered_tags"] == []
    assert result["totals"]["cases"] == result["totals"]["detections"] == 0
    assert why(result) == {"a": "infeasible", "b": "infeasible"}
    # Everything wrong is reported at once, not one thing per attempt.
    assert codes(result) == [
        "unknown_pin",
        "pins_exceed_limit",
        "pins_exceed_limit",
        "uncoverable_tag",
    ]


def test_an_accepted_selection_gives_the_constraints_back_too():
    result = select([case("a", tags=["x"])], pinned_ids=("a",), required_tags=("x",), max_cases=2)

    assert result["constraints"] == {
        "max_cases": 2,
        "max_cost_usd": None,
        "max_runtime_s": None,
        "pinned_ids": ["a"],
        "required_tags": ["x"],
    }


def test_every_reason_for_a_refusal_says_what_it_is_about():
    pool = [
        case("a", tags=["x"], cost=None),
        case("b", tags=["x"], cost=None),
        case("c", tags=["y"], runtime=None),
        case("d"),
        case("e"),
    ]
    spend, runtime = "the estimated spend limit", "the serial runtime limit"

    refused = select(
        pool,
        pinned_ids=["a", "d", "e", "gone"],
        required_tags=["x", "y", "z"],
        max_cost_usd=1.5,
        max_runtime_s=60,
    )

    assert refused["reasons"] == [
        {
            "code": "unknown_pin",
            "message": "Pinned case 'gone' is not one of the candidates.",
            "id": "gone",
        },
        {
            "code": "pin_unknown_cost",
            "message": f"Pinned case 'a' has no known cost, so it cannot be shown to fit {spend}.",
            "id": "a",
            "limit": "max_cost_usd",
        },
        {
            "code": "pins_exceed_limit",
            "message": f"The pins take $2, over {spend} of $1.5.",
            "limit": "max_cost_usd",
        },
        {
            "code": "tag_unknown_cost",
            "message": "Required tag 'x' cannot be covered: cases a, b have no known cost, so "
            f"cannot be shown to fit {spend}.",
            "tag": "x",
            "limit": "max_cost_usd",
            "ids": ["a", "b"],
        },
        {
            "code": "tag_unknown_runtime",
            "message": "Required tag 'y' cannot be covered: case c has no known runtime, so "
            f"cannot be shown to fit {runtime}.",
            "tag": "y",
            "limit": "max_runtime_s",
            "ids": ["c"],
        },
        {
            "code": "uncoverable_tag",
            "message": "No candidate carries required tag 'z'.",
            "tag": "z",
        },
    ]


@pytest.mark.parametrize("limit", ["max_cases", "max_cost_usd", "max_runtime_s"])
def test_a_limit_that_is_not_an_amount_is_refused_rather_than_ignored(limit):
    # Nothing compares as over NaN, so treating it as a limit would lift the limit.
    for value in (-1, float("nan"), "5"):
        result = select_budgeted_cases([case("a", ["r1"])], **{limit: value})
        assert [(reason["code"], reason["limit"]) for reason in result["reasons"]] == [
            ("invalid_limit", limit)
        ]
        assert result["selected_ids"] == []


def test_a_repeated_candidate_id_is_a_mistake_not_a_choice():
    with pytest.raises(ValueError, match="'a'"):
        select_budgeted_cases([case("a"), case("b"), case("a", cost=0.1)])


def test_the_heuristic_is_explained_with_every_answer():
    for result in (select([case("a", ["r1"])]), select([], pinned_ids=["gone"])):
        for word in ("Greedy", "Ties", "lower cost", "lower runtime", "case id", "not guarantee"):
            assert word in result["heuristic"]


def allowed(chosen: Iterable[dict[str, Any]], constraints: dict[str, Any]) -> bool:
    """Whether ``chosen`` meets every constraint, worked out the long way."""
    chosen = list(chosen)
    if not set(constraints["pinned_ids"]) <= {one["id"] for one in chosen}:
        return False
    if not set(constraints["required_tags"]) <= {tag for one in chosen for tag in one["tags"]}:
        return False
    if constraints["max_cases"] is not None and len(chosen) > constraints["max_cases"]:
        return False
    for limit, figure in (("max_cost_usd", "cost_usd"), ("max_runtime_s", "runtime_s")):
        if constraints[limit] is None:
            continue
        figures = [one[figure] for one in chosen]
        if None in figures or sum(map(exact, figures)) > exact(constraints[limit]):
            return False
    return True


def exact(figure: float) -> Fraction:
    return Fraction(str(figure))


def test_a_selection_is_refused_exactly_when_no_choice_of_cases_would_do():
    """Against every subset of small random pools: refusals are right, and so are selections."""
    rng = random.Random(117)
    refused = 0
    for _ in range(400):
        tags = ["x", "y", "z"][: rng.randint(1, 3)]
        pool = [
            case(
                f"c{index}",
                rng.sample(["r1", "r2", "r3", "r4"], rng.randint(0, 3)),
                cost=rng.choice([None, 0, 0.1, 0.2, 0.3, 0.7]),
                runtime=rng.choice([None, 1, 2, 5, 7.5]),
                tags=rng.sample(tags, rng.randint(0, len(tags))),
            )
            for index in range(rng.randint(1, 7))
        ]
        constraints = {
            "max_cases": rng.choice([None, 1, 2, 3]),
            "max_cost_usd": rng.choice([None, 0.3, 0.6, 1]),
            "max_runtime_s": rng.choice([None, 3, 7.5, 12]),
            "pinned_ids": rng.sample([one["id"] for one in pool], rng.choice([0, 0, 1])),
            "required_tags": rng.sample(tags, rng.randint(0, len(tags))),
        }

        result = select(pool, **constraints)

        subsets = itertools.chain.from_iterable(
            itertools.combinations(pool, size) for size in range(len(pool) + 1)
        )
        assert result["feasible"] is any(allowed(subset, constraints) for subset in subsets)
        refused += not result["feasible"]
        if result["feasible"]:
            chosen = [one for one in pool if one["id"] in result["selected_ids"]]
            assert allowed(chosen, constraints)
            caught = {regression for one in chosen for regression in one["detections"]}
            for one in pool:  # Nothing left out would both fit and catch something new.
                if set(one["detections"]) - caught:
                    assert not allowed([*chosen, one], constraints)
        rng.shuffle(pool)
        assert select(pool, **constraints) == result
    assert 100 < refused < 300, "the pools should exercise both answers"


# --------------------------------------------------------------------------- #
# GET /evaluations/optimize-selection
# --------------------------------------------------------------------------- #

START = datetime(2026, 12, 1, tzinfo=UTC)
#: What one run of each case records on the candidate arm. The model behind "tone"
#: reports no latency, which a run stores as 0.
RUN_METRICS = {
    "refund": {"cost_usd": 0.02, "latency_ms": 1500},
    "hours": {"cost_usd": 0.01, "latency_ms": 500},
    "tone": {"cost_usd": 0.03, "latency_ms": 0},
}


def stored_history(failures: dict[str, set[str]]) -> tuple[list[EvaluationRecord], list[RunRecord]]:
    """A reference and a candidate evaluation per release, with the runs behind the candidate's.

    ``failures`` names the cases the candidate failed in each release; two repeats a case.
    """
    evaluations, stored_runs = [], []
    for day, (release, failed) in enumerate(failures.items()):
        for arm in ("reference", "candidate"):
            evaluation_id = f"{release}-{arm}"
            results = []
            for case_id, metrics in RUN_METRICS.items():
                run_ids = [f"{evaluation_id}-{case_id}-{repeat}" for repeat in range(2)]
                broke = arm == "candidate" and case_id in failed
                results.append(
                    {
                        "id": case_id,
                        "status": "failed" if broke else "passed",
                        "score": 0.0 if broke else 1.0,
                        "run_ids": run_ids,
                        "category": "writing" if case_id == "tone" else None,
                    }
                )
                if arm == "candidate":
                    stored_runs += [
                        RunRecord(
                            id=run_id,
                            ts=START,
                            model_id="m",
                            system_prompt="",
                            user_prompt=case_id,
                            config={},
                            output="",
                            tool_transcript=None,
                            metrics=metrics,
                            guardrail_trace=None,
                            status="completed",
                            error=None,
                        )
                        for run_id in run_ids
                    ]
            evaluations.append(
                EvaluationRecord(
                    id=evaluation_id,
                    ts=START + timedelta(days=day, minutes=arm == "candidate"),
                    kind="suite",
                    status="completed",
                    config={
                        "kind": "suite",
                        "arm": {"name": arm},
                        "suite": {
                            "name": "support",
                            "run_config": {"model_id": "m"},
                            "repeats": 2,
                            "pass_threshold": 0.7,
                            "cases": [
                                {"id": "refund", "input": "?", "category": "api", "critical": True},
                                {"id": "hours", "input": "?", "category": "ui"},
                                {"id": "tone", "input": "?"},
                            ],
                        },
                    },
                    run_ids=[],
                    result={"cases": results},
                    progress=None,
                    error=None,
                )
            )
    return evaluations, stored_runs


FAILURES = {"r1": {"refund", "tone"}, "r2": {"tone"}, "r3": {"hours"}, "r4": set()}


@pytest.fixture
def initialized_db(tmp_path):
    return db.init_db(str(tmp_path / "optimize-selection.db"))


@pytest.fixture
def application(initialized_db) -> FastAPI:
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(runs.router, prefix="/api/v1")
    return application


@pytest.fixture
async def client(application: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


def store_locally(failures: dict[str, set[str]] = FAILURES, *, named: bool = True) -> None:
    repo = get_history_repo(Settings(_env_file=None))
    evaluations, stored_runs = stored_history(failures)
    for evaluation in evaluations:
        if not named:  # As `nimbus eval --arm MODEL --arm MODEL` stores them.
            model = evaluation.config.pop("arm")["name"]
            evaluation.config["suite"]["run_config"]["model_id"] = f"{model}-v1:0"
        repo.create_evaluation(**vars(evaluation))
    for run in stored_runs:
        repo.create_run(**vars(run))


ARMS = {"suite_name": "support", "reference_arm": "reference", "candidate_arm": "candidate"}


async def ask(client: httpx.AsyncClient, **params: Any) -> httpx.Response:
    return await client.get("/api/v1/evaluations/optimize-selection", params={**ARMS, **params})


async def test_a_smaller_suite_is_selected_from_stored_history(client):
    store_locally()

    response = await ask(client)

    assert response.status_code == 200
    body = response.json()
    # "tone" caught two of the three regressions, "refund" only one it had already caught.
    assert body["selected_ids"] == ["tone", "hours"]
    assert body["selected"][0]["new_detections"] == ["r1-candidate", "r2-candidate"]
    assert why(body)["refund"] == "no_additional_detections"
    assert body["comparisons"][0] == {
        "id": "r4-candidate",
        "reference_evaluation_id": "r4-reference",
    }
    assert (len(body["comparisons"]), body["totals"]["detections_available"]) == (4, 3)
    # Two repeats a case, from what the candidate's runs recorded; no latency is not 0 s.
    assert [(row["id"], row["cost_usd"], row["runtime_s"]) for row in body["selected"]] == [
        ("tone", 0.06, None),
        ("hours", 0.02, 1.0),
    ]
    assert body["repeats"] == 2
    assert body["totals"]["runtime_s"] is None
    assert body["truncated"] is False


async def test_every_constraint_reaches_the_selection(client):
    store_locally()

    body = (
        await ask(
            client,
            max_cases=2,
            max_cost_usd=0.1,
            max_runtime_s=30,
            pinned_ids=["refund"],
            required_tags=["api", "ui"],
        )
    ).json()

    assert body["constraints"] == {
        "max_cases": 2,
        "max_cost_usd": 0.1,
        "max_runtime_s": 30,
        "pinned_ids": ["refund"],
        "required_tags": ["api", "ui"],
    }
    assert why(body) == {"refund": "pinned", "hours": "required_tag", "tone": "unknown_runtime"}


async def test_constraints_that_cannot_be_met_are_an_answer_not_an_error(client):
    store_locally()

    response = await ask(client, required_tags=["writing", "math"], max_runtime_s=60)

    assert response.status_code == 200
    body = response.json()
    assert body["feasible"] is False and body["selected_ids"] == []
    assert codes(body) == ["uncoverable_tag", "tag_unknown_runtime"]


async def test_arms_without_a_name_are_selected_by_their_model(client):
    store_locally(named=False)

    response = await ask(
        client,
        reference_arm="bedrock:reference-v1:0",
        candidate_arm="bedrock:candidate-v1:0",
    )

    assert response.json()["selected_ids"] == ["tone", "hours"]


async def test_a_deleted_run_leaves_its_cost_unknown(client):
    store_locally({"r1": {"hours"}})
    for repeat in range(2):
        await client.delete(f"/api/v1/runs/r1-candidate-hours-{repeat}")

    assert why((await ask(client, max_cost_usd=5)).json())["hours"] == "unknown_cost"
    assert (await ask(client)).json()["totals"]["unknown_cost_count"] == 1


async def test_the_cloud_lane_is_selected_from_the_same_way(application, client):
    evaluations, stored_runs = stored_history(FAILURES)
    table = FakeTable(
        [
            *(ddb_items.evaluation_item(evaluation) for evaluation in evaluations),
            *(ddb_items.run_item(run) for run in stored_runs),
        ]
    )
    application.dependency_overrides[cloud.get_eval_table] = lambda: EvalTable(table)

    in_cloud = (await ask(client, execution="cloud", max_cost_usd=0.07)).json()
    store_locally()
    locally = (await ask(client, max_cost_usd=0.07)).json()

    assert in_cloud["selected_ids"] == ["tone"]
    assert in_cloud == locally


async def test_a_selection_from_part_of_the_history_says_so(client, monkeypatch):
    monkeypatch.setattr(runs, "MAX_OPTIMIZE_HISTORY", 2)
    monkeypatch.setattr(runs.history, "_clamp_limit", lambda limit: 2)
    store_locally()

    body = (await ask(client)).json()

    assert body["truncated"] is True
    assert len(body["comparisons"]) == 1


async def test_both_arms_have_to_be_named(client):
    store_locally()

    response = await client.get(
        "/api/v1/evaluations/optimize-selection", params={"suite_name": "support"}
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "optimize_arm_selection_incomplete"


@pytest.mark.parametrize(
    "bad",
    [{"max_cases": -1}, {"max_cases": 1.5}, {"max_cost_usd": "nan"}, {"max_runtime_s": -0.1}],
)
async def test_a_limit_that_makes_no_sense_is_rejected(client, bad):
    store_locally()

    response = await ask(client, **bad)

    assert response.status_code == 422
    assert response.json()["error"]["detail"][0]["loc"] == ["query", *bad]
