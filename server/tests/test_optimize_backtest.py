"""Backtesting a case selection against held-out comparisons (#118)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.config import Settings
from nimbus.errors import register_exception_handlers
from nimbus.evals import cloud, optimize_backtest
from nimbus.evals.ddb_reader import EvalTable
from nimbus.evals.optimize_backtest import (
    OptimizeBacktestError,
    backtest_history,
    backtest_selection,
)
from nimbus.routers import runs
from nimbus.store import db, ddb_items
from nimbus.store.repo import get_history_repo
from tests.fake_table import FakeTable

PASS, FAIL = "passed", "failed"
SPLIT = "2026-12-01T00:00:00+00:00"
CASES = [
    {"id": "refund", "tags": ["billing"], "cost_usd": 0.10, "runtime_s": 2.0},
    {"id": "hours", "tags": ["info"], "cost_usd": 0.20, "runtime_s": 3.0},
    {"id": "returns", "tags": ["billing"], "cost_usd": None, "runtime_s": None},
]


def comparison(comparison_id: str, ts: Any, *regressed: str, **extra: Any) -> dict[str, Any]:
    """Every case passed on the reference; the ``regressed`` ones failed on the candidate."""
    ids = [case["id"] for case in CASES]
    return {
        "id": comparison_id,
        "ts": ts,
        "reference": dict.fromkeys(ids, PASS),
        "candidate": {case_id: FAIL if case_id in regressed else PASS for case_id in ids},
        **extra,
    }


TRAINING = [
    comparison("train-1", "2026-11-01T00:00:00+00:00", "refund"),
    comparison("train-2", "2026-11-10T00:00:00+00:00"),
]
HELDOUT = [
    comparison("held-1", "2026-12-02T00:00:00+00:00", "refund"),
    comparison("held-2", "2026-12-05T00:00:00+00:00", "hours"),
]


def backtest(comparisons: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
    return backtest_selection(comparisons, **{"cases": CASES, "split_at": SPLIT, **overrides})


def codes(result: dict[str, Any]) -> list[str]:
    return [reason["code"] for reason in result["reasons"]]


# --------------------------------------------------------------------------- #
# The backtest
# --------------------------------------------------------------------------- #


def test_cases_are_chosen_before_the_split_and_tested_after_it() -> None:
    # Newest first, as the history lists them: the sides come back in date order.
    result = backtest([*reversed(HELDOUT), *reversed(TRAINING)])

    assert result["split_at"] == SPLIT
    assert result["training"] == {
        "count": 2,
        "comparison_ids": ["train-1", "train-2"],
        "from": "2026-11-01T00:00:00+00:00",
        "to": "2026-11-10T00:00:00+00:00",
    }
    assert result["heldout"] == {
        "count": 2,
        "comparison_ids": ["held-1", "held-2"],
        "from": "2026-12-02T00:00:00+00:00",
        "to": "2026-12-05T00:00:00+00:00",
    }
    assert result["feasible"] is True and result["reasons"] == []
    assert result["selection"]["selected_ids"] == ["refund"]
    assert result["selection"]["totals"]["detection_ids"] == ["train-1"]
    held = result["heldout_results"]
    assert (held["regressions_total"], held["detected"], held["missed"]) == (2, 1, 1)
    assert held["detection_rate"] == 0.5
    assert held["detected_comparison_ids"] == ["held-1"]
    assert held["missed_comparison_ids"] == ["held-2"]
    assert held["detected_links"][0]["caught_by"] == ["refund"]
    assert result["label"] == "historical estimate" and result["is_estimate"] is True


@pytest.mark.parametrize(
    "heldout",
    [
        [comparison("held-1", "2026-12-02T00:00:00+00:00", "hours", "returns")],
        [comparison("held-1", "2026-12-02T00:00:00+00:00")],
        [comparison(f"held-{n}", f"2026-12-{n:02}T00:00:00+00:00", "hours") for n in range(1, 31)],
        [
            comparison(
                "held-1",
                "2026-12-02T00:00:00+00:00",
                usage={
                    "refund": {"cost_usd": 99.0, "duration_s": 9999.0},
                    "returns": {"cost_usd": 0.0, "duration_s": 0.0},
                },
            )
        ],
    ],
    ids=["other-regressions", "no-regressions", "many-regressions", "other-costs"],
)
@pytest.mark.parametrize(
    "limits", [{}, {"max_cases": 1}, {"max_cost_usd": 0.15}, {"required_tags": ["info"]}]
)
def test_held_out_outcomes_never_change_the_selection(
    heldout: list[dict[str, Any]], limits: dict[str, Any]
) -> None:
    before, after = backtest(TRAINING + HELDOUT, **limits), backtest(TRAINING + heldout, **limits)
    assert after["selection"] == before["selection"]
    assert after["training"] == before["training"]
    assert after["heldout_results"] != before["heldout_results"]


def test_the_same_outcomes_before_the_split_do_change_the_selection() -> None:
    # What the test above relies on: these outcomes matter, and only their date keeps them out.
    novel = comparison("novel", "2026-12-02T00:00:00+00:00", "hours")
    assert backtest([*TRAINING, novel])["selection"]["selected_ids"] == ["refund"]
    earlier = {**novel, "ts": "2026-11-20T00:00:00+00:00"}
    chosen = backtest([*TRAINING, earlier, *HELDOUT])["selection"]["selected_ids"]
    assert chosen == ["refund", "hours"]


def test_a_novel_regression_is_missed_and_links_to_the_evaluation() -> None:
    # Nothing before the split ever failed `hours`, so nothing argued for choosing it.
    result = backtest([*TRAINING, HELDOUT[1]])
    assert result["selection"]["selected_ids"] == ["refund"]
    held = result["heldout_results"]
    assert (held["detected"], held["missed"], held["detection_rate"]) == (0, 1, 0.0)
    assert held["missed_links"] == [
        {
            "evaluation_id": "held-2",
            "link": "#/evals/held-2",
            "reference_evaluation_id": None,
            "ts": "2026-12-05T00:00:00+00:00",
            "regressed_cases": ["hours"],
            "caught_by": [],
        }
    ]
    # Pinning the case is what would have caught it.
    pinned = backtest([*TRAINING, HELDOUT[1]], pinned_ids=["hours"])
    assert pinned["heldout_results"]["detected_comparison_ids"] == ["held-2"]


@pytest.mark.parametrize(
    "tie",
    [
        SPLIT,
        "2026-12-01T00:00:00Z",
        "2026-12-01T00:00:00",
        "2026-11-30T19:00:00-05:00",
        datetime(2026, 12, 1),
        datetime(2026, 12, 1, tzinfo=UTC),
        datetime(2026, 11, 30, 19, tzinfo=timezone(timedelta(hours=-5))),
    ],
    ids=str,
)
def test_a_tie_with_the_split_is_held_out(tie: Any) -> None:
    just_before = comparison("just-before", "2026-11-30T23:59:59.999999+00:00", "refund")
    result = backtest([just_before, comparison("tie", tie, "hours")])
    assert result["training"]["comparison_ids"] == ["just-before"]
    assert result["heldout"]["comparison_ids"] == ["tie"]
    # The same instant is a tie however the split itself is written.
    assert backtest([comparison("tie", SPLIT)], split_at=tie)["heldout"]["count"] == 1


def test_a_comparison_and_its_repeats_are_on_one_side() -> None:
    repeats = {"refund": {"reference": [PASS, PASS, PASS], "candidate": [FAIL, PASS, FAIL]}}
    everything = [
        comparison("train", "2026-11-30T23:59:59+00:00", "refund", repeats=repeats),
        comparison("held", SPLIT, "refund", repeats=repeats),
    ]
    result = backtest(everything)
    assert result["training"]["comparison_ids"] == ["train"]
    assert result["heldout"]["comparison_ids"] == ["held"]
    # Three repeats are still one regression.
    assert result["heldout_results"]["regressions_total"] == 1


@pytest.mark.parametrize(
    ("comparisons", "says"),
    [
        (TRAINING, "nothing to test the choice on"),
        (HELDOUT, "nothing to choose cases from"),
        ([], "either side"),
        # An unusable comparison is not history.
        ([*TRAINING, {**HELDOUT[0], "candidate": {}}], "nothing to test the choice on"),
    ],
    ids=["no-heldout", "no-training", "nothing", "unusable-heldout"],
)
def test_insufficient_history_selects_nothing(comparisons: list[Any], says: str) -> None:
    result = backtest(comparisons, max_cases=2, pinned_ids=["refund"], required_tags=["info"])
    assert result["feasible"] is False
    assert codes(result) == ["insufficient_history"]
    assert says in result["reasons"][0]["message"]
    selection = result["selection"]
    assert selection["feasible"] is False
    assert selection["selected_ids"] == [] and selection["selected"] == []
    assert selection["totals"]["case_count"] == 0
    assert {case["id"]: case["reason"] for case in selection["omitted"]} == dict.fromkeys(
        ("hours", "refund", "returns"), "insufficient_history"
    )
    # What was asked for is still reported, and nothing was tested, so there is no rate.
    assert result["constraints"]["pinned_ids"] == ["refund"]
    assert result["constraints"]["max_cases"] == 2
    assert result["heldout_results"]["detection_rate"] is None
    # Nor is an unconstrained selection of nothing a feasible one.
    assert backtest(comparisons)["selection"]["feasible"] is False


def test_an_empty_side_has_no_dates() -> None:
    empty = {"count": 0, "comparison_ids": [], "from": None, "to": None}
    assert backtest(TRAINING)["heldout"] == empty
    assert backtest(HELDOUT)["training"] == empty


def test_no_held_out_regression_has_no_detection_rate() -> None:
    result = backtest([*TRAINING, comparison("held", "2026-12-02T00:00:00+00:00")])
    assert result["feasible"] is True
    assert result["heldout_results"] == {
        "regressions_total": 0,
        "detected": 0,
        "missed": 0,
        "detection_rate": None,
        "detected_comparison_ids": [],
        "missed_comparison_ids": [],
        "detected_links": [],
        "missed_links": [],
    }


def test_every_held_out_comparison_is_scored_in_date_order() -> None:
    heldout = [
        comparison("clean", "2026-12-02T00:00:00+00:00"),
        comparison("caught", "2026-12-03T00:00:00+00:00", "refund", "hours"),
        comparison("clean-again", "2026-12-04T00:00:00+00:00"),
        comparison("missed", "2026-12-05T00:00:00+00:00", "returns"),
        comparison("caught-too", "2026-12-06T00:00:00+00:00", "refund"),
    ]
    held = backtest(TRAINING + heldout)["heldout_results"]
    assert held["detected_comparison_ids"] == ["caught", "caught-too"]
    assert held["missed_comparison_ids"] == ["missed"]
    assert held["detection_rate"] == pytest.approx(2 / 3)
    # Every case that regressed is named, and which of them was selected.
    assert held["detected_links"][0]["regressed_cases"] == ["refund", "hours"]
    assert held["detected_links"][0]["caught_by"] == ["refund"]


def test_a_selection_that_catches_nothing_scores_zero_not_none() -> None:
    # Training never regressed, so no case earns a place, and the regression is missed.
    result = backtest([TRAINING[1], HELDOUT[0]])
    assert result["feasible"] is True
    assert result["selection"]["selected_ids"] == []
    assert result["heldout_results"]["detection_rate"] == 0.0


def test_errors_and_missing_outcomes_are_not_regressions() -> None:
    held = comparison("held", "2026-12-02T00:00:00+00:00")
    held["candidate"] = {"refund": "error", "returns": PASS}  # and no `hours` at all
    result = backtest([*TRAINING, held])
    assert result["heldout"]["comparison_ids"] == ["held"]
    assert result["heldout_results"]["regressions_total"] == 0
    # A reference that did not pass has nothing to regress from.
    held["reference"]["refund"], held["candidate"]["refund"] = FAIL, FAIL
    assert backtest([*TRAINING, held])["heldout_results"]["regressions_total"] == 0


def test_a_comparison_with_no_paired_outcomes_is_excluded_with_a_link() -> None:
    one_sided = {"reference": {"refund": PASS, "hours": "error"}, "candidate": {"hours": FAIL}}
    unusable = [
        {"id": "early", "ts": "2026-11-02T00:00:00+00:00", **one_sided},
        {"id": "late", "ts": "2026-12-03T00:00:00+00:00", "reference": None, "candidate": None},
        # Verdicts on a case the suite does not have say nothing about the suite.
        {"id": "other", "ts": SPLIT, "reference": {"x": PASS}, "candidate": {"x": FAIL}},
    ]
    result = backtest([*TRAINING, *unusable, *HELDOUT])
    assert [
        (entry["evaluation_id"], entry["reason"], entry["link"], entry["side"])
        for entry in result["exclusions"]
    ] == [
        ("early", "no_paired_outcomes", "#/evals/early", "training"),
        ("late", "no_paired_outcomes", "#/evals/late", "heldout"),
        ("other", "no_paired_outcomes", "#/evals/other", "heldout"),
    ]
    assert result["training"]["count"] == 2 and result["heldout"]["count"] == 2
    assert "verdict from both arms" in result["exclusions"][0]["message"]


@pytest.mark.parametrize("ts", [None, "", "yesterday", 1764547200])
def test_a_comparison_that_cannot_be_dated_is_on_neither_side(ts: Any) -> None:
    result = backtest([*TRAINING, comparison("undated", ts, "hours"), *HELDOUT])
    (exclusion,) = result["exclusions"]
    assert exclusion["evaluation_id"] == "undated" and exclusion["reason"] == "no_timestamp"
    assert exclusion["link"] == "#/evals/undated"
    assert "no readable timestamp" in exclusion["message"]
    assert result["selection"]["selected_ids"] == ["refund"]
    assert result["heldout"]["count"] == 2


def test_another_users_comparison_leaks_nothing() -> None:
    theirs = [
        comparison("secret-1", "2026-11-03T01:02:03+00:00", "hours", user="someone-else"),
        comparison("secret-2", "2026-12-03T04:05:06+00:00", config={"user": "someone-else"}),
    ]
    mine = [{**entry, "user": "me"} for entry in TRAINING]
    result = backtest([*mine, *theirs, *HELDOUT], viewer_user="me")
    # The same answer as without them, apart from saying that something was left out.
    assert {**result, "exclusions": []} == backtest([*mine, *HELDOUT], viewer_user="me")
    assert [(e["evaluation_id"], e["reason"], e["link"]) for e in result["exclusions"]] == [
        (None, "restricted", None)
    ] * 2
    assert "another user" in result["exclusions"][0]["message"]
    text = json.dumps(result)
    assert not any(leak in text for leak in ("secret", "someone-else", "01:02:03", "04:05:06"))
    # Local history has no viewer, so nothing is restricted.
    assert backtest([*TRAINING, *theirs])["training"]["count"] == 3


def test_detections_a_caller_left_on_the_cases_are_ignored() -> None:
    # Counted over all of history, they would tell the selection what comes after the split.
    leaky = [
        {**case, "detections": ["held-2"], "regression_ids": ["held-2"], "catches": ["held-2"]}
        for case in CASES
    ]
    comparisons = [*TRAINING, *HELDOUT]
    assert backtest(comparisons, cases=leaky) == backtest(comparisons)


def test_costs_not_stated_are_the_training_mean_and_unknown_is_never_free() -> None:
    def usage(cost: float | None, duration: float | None) -> dict[str, Any]:
        return {"refund": {"cost_usd": cost, "duration_s": duration}}

    history = [
        comparison("t1", "2026-11-01T00:00:00+00:00", "refund", usage=usage(0.01, 1.0)),
        comparison("t2", "2026-11-02T00:00:00+00:00", "refund", usage=usage(0.03, 3.0)),
        comparison("t3", "2026-11-03T00:00:00+00:00", "refund", usage=usage(None, None)),
        comparison("h1", "2026-12-02T00:00:00+00:00", "refund", usage=usage(50.0, 500.0)),
    ]

    def chosen(cases: list[dict[str, Any]], **limits: Any) -> list[dict[str, Any]]:
        return backtest(history, cases=cases, **limits)["selection"]["selected"]

    (estimated,) = chosen([{"id": "refund"}])
    assert estimated["cost_usd"] == pytest.approx(0.02)
    assert estimated["runtime_s"] == pytest.approx(2.0)
    # A stated figure is the caller's to state.
    (stated,) = chosen([{"id": "refund", "cost_usd": 0.5, "runtime_s": 9}])
    assert (stated["cost_usd"], stated["runtime_s"]) == (0.5, 9)
    # No usage for it anywhere: affordable under no budget, not under every budget.
    unknown = [comparison("t", "2026-11-01T00:00:00+00:00", "returns"), HELDOUT[0]]
    result = backtest(unknown, max_cost_usd=100.0)
    assert result["selection"]["selected_ids"] == []
    assert {"id": "returns", "reason": "unknown_cost"} in result["selection"]["omitted"]
    assert backtest(unknown)["selection"]["selected_ids"] == ["returns"]


def test_limits_pins_and_required_tags_mean_what_they_do_in_the_selection() -> None:
    result = backtest(TRAINING + HELDOUT, pinned_ids=["hours"], required_tags=["billing"])
    assert [(case["id"], case["reason"]) for case in result["selection"]["selected"]] == [
        ("hours", "pinned"),
        ("refund", "required_tag_coverage"),
    ]
    assert result["heldout_results"]["detection_rate"] == 1.0


#: Each limit leaves room for the cheapest and quickest case, and for no second one.
ONE_CASE = [{"max_cases": 1}, {"max_cost_usd": 0.15}, {"max_runtime_s": 2.5}]


@pytest.mark.parametrize("limit", ONE_CASE, ids=lambda limit: next(iter(limit)))
def test_each_limit_bounds_the_selection(limit: dict[str, float]) -> None:
    both = comparison("both", "2026-11-20T00:00:00+00:00", "hours")
    assert backtest([*TRAINING, both, *HELDOUT])["selection"]["selected_ids"] == ["refund", "hours"]
    result = backtest([*TRAINING, both, *HELDOUT], **limit)
    assert result["selection"]["selected_ids"] == ["refund"]
    assert {key: result["constraints"][key] for key in limit} == limit


def test_an_infeasible_selection_says_why_and_claims_no_rate() -> None:
    result = backtest(TRAINING + HELDOUT, pinned_ids=["refund", "hours"], max_cases=1)
    assert result["feasible"] is False
    assert codes(result) == ["pins_exceed_case_budget"]
    assert result["selection"]["selected_ids"] == []
    held = result["heldout_results"]
    # Nothing was tested, which is not the same as catching 0%.
    assert held["detection_rate"] is None
    assert held["regressions_total"] == held["missed"] == 2


def test_datetimes_are_reported_as_utc_text_and_the_inputs_are_left_alone() -> None:
    comparisons = [
        comparison("t", datetime(2026, 11, 1, 9, 30), "refund"),
        comparison("h", datetime(2026, 12, 2, 9, 30, tzinfo=UTC), "refund"),
    ]
    given = deepcopy(comparisons)
    result = backtest(comparisons, split_at=datetime(2026, 12, 1))
    assert comparisons == given
    assert json.loads(json.dumps(result)) == result
    # SQLite reads timestamps back without a zone; a browser must not take them for local.
    assert result["split_at"] == "2026-12-01T00:00:00+00:00"
    assert result["training"]["from"] == "2026-11-01T09:30:00+00:00"
    assert result["heldout_results"]["detected_links"][0]["ts"] == "2026-12-02T09:30:00+00:00"


def test_requests_that_cannot_be_answered_are_refused() -> None:
    with pytest.raises(OptimizeBacktestError) as bad_split:
        backtest(TRAINING, split_at="soon")
    assert bad_split.value.code == "optimize_split_invalid"
    # The same comparison twice could otherwise be on both sides at once.
    with pytest.raises(OptimizeBacktestError) as twice:
        backtest([TRAINING[0], {**TRAINING[0], "ts": "2026-12-09T00:00:00+00:00"}])
    assert twice.value.code == "optimize_duplicate_comparison"
    assert twice.value.detail == {"comparison_id": "train-1"}


def test_links_are_the_web_apps_routes() -> None:
    # As `encodeURIComponent` writes it (app/src/routing.ts `evaluationHref`).
    assert optimize_backtest.evaluation_href("a b/c(1)") == "#/evals/a%20b%2Fc(1)"


# --------------------------------------------------------------------------- #
# From stored evaluations
# --------------------------------------------------------------------------- #

SUITE_CASES = [
    {"id": "refund", "input": "Can I get a refund?"},
    {"id": "hours", "input": "Sunday hours?"},
]


def day(month: int, number: int) -> datetime:
    return datetime(2026, month, number, tzinfo=UTC)


def stored(
    evaluation_id: str,
    arm: str,
    ts: datetime,
    *failed: str,
    repeats: int = 1,
    categories: dict[str, str] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """One arm's run of the suite: every case passed but the ``failed`` ones."""
    config: dict[str, Any] = {
        "suite": {"name": "support", "run_config": {"model_id": "m"}, "cases": SUITE_CASES},
        "arm": {"name": arm},
        **overrides.pop("config", {}),
    }
    return {
        "id": evaluation_id,
        "ts": ts,
        "kind": "suite",
        "status": "completed",
        "config": config,
        "run_ids": [],
        "result": {
            "cases": [
                {
                    "id": case["id"],
                    "status": FAIL if case["id"] in failed else PASS,
                    "category": (categories or {}).get(case["id"]),
                    "repeats": [
                        {"run_id": f"{evaluation_id}-{case['id']}-{n}", "ran": True, "score": 1.0}
                        for n in range(repeats)
                    ],
                }
                for case in SUITE_CASES
            ]
        },
        **overrides,
    }


REFERENCES = [stored("ref-1", "reference", day(11, 1)), stored("ref-2", "reference", day(12, 5))]
CANDIDATES = [
    stored("cand-1", "candidate", day(11, 2), "refund"),
    stored("cand-2", "candidate", day(12, 6), "refund"),
    stored("cand-3", "candidate", day(12, 7), "hours"),
]


def backtest_stored(evaluations: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
    return backtest_history(
        evaluations,
        **{
            "suite_name": "support",
            "reference_arm": "reference",
            "candidate_arm": "candidate",
            "split_at": day(12, 1),
            "run_metrics": lambda run_id: {},
            **overrides,
        },
    )


def test_each_candidate_evaluation_is_compared_with_the_nearest_reference() -> None:
    result = backtest_stored([*REFERENCES, *CANDIDATES])
    assert result["training"]["comparison_ids"] == ["cand-1"]
    assert result["heldout"]["comparison_ids"] == ["cand-2", "cand-3"]
    assert result["selection"]["selected_ids"] == ["refund"]
    held = result["heldout_results"]
    assert held["detection_rate"] == 0.5
    assert [(e["evaluation_id"], e["reference_evaluation_id"]) for e in held["missed_links"]] == [
        ("cand-3", "ref-2")
    ]
    assert (result["suite_name"], result["reference_arm"], result["candidate_arm"]) == (
        "support",
        "reference",
        "candidate",
    )


def test_a_comparison_is_known_only_once_both_evaluations_have_run() -> None:
    # The candidate ran before the split, but there was nothing to compare it with yet.
    result = backtest_stored(
        [stored("cand", "candidate", day(11, 30)), stored("ref", "reference", day(12, 2))]
    )
    assert result["training"]["count"] == 0
    assert result["heldout"]["comparison_ids"] == ["cand"]
    assert result["heldout"]["from"] == "2026-12-02T00:00:00+00:00"


def test_a_reference_after_the_split_never_changes_the_training_side() -> None:
    history = [
        stored("ref-1", "reference", day(11, 1)),
        stored("cand-1", "candidate", day(11, 30), "refund"),
        stored("cand-2", "candidate", day(12, 9), "refund"),
    ]
    # It ran two days after cand-1, far nearer than ref-1 did, and failed what cand-1 failed.
    later = stored("ref-2", "reference", day(12, 2), "refund")
    before, after = backtest_stored(history), backtest_stored([*history, later])
    assert after["training"]["comparison_ids"] == ["cand-1"]
    assert after["training"] == before["training"]
    assert after["selection"] == before["selection"]


def test_an_evaluation_at_the_split_is_held_out_on_either_arm() -> None:
    history = [
        stored("ref-1", "reference", day(11, 1)),
        stored("cand-1", "candidate", day(11, 29), "refund"),
        # Both at the very split: the nearest reference to each other, and nothing to training.
        stored("ref-2", "reference", day(12, 1), "refund"),
        stored("cand-2", "candidate", day(12, 1), "hours"),
    ]
    read: list[str] = []
    result = backtest_stored(history, run_metrics=lambda run_id: read.append(run_id) or {})
    assert result["training"]["comparison_ids"] == ["cand-1"]
    assert result["selection"]["selected_ids"] == ["refund"]
    assert result["heldout"]["comparison_ids"] == ["cand-2"]
    assert result["heldout_results"]["missed_links"][0]["reference_evaluation_id"] == "ref-2"
    assert {run_id.rsplit("-", 2)[0] for run_id in read} == {"cand-1"}


def test_the_window_and_every_limit_reach_the_backtest() -> None:
    def metrics(run_id: str) -> dict[str, Any]:
        return {"cost_usd": 0.1, "latency_ms": 2000}

    history = [
        *REFERENCES,
        stored("too-old", "candidate", day(9, 1), "refund"),
        stored("early-1", "candidate", day(11, 2), "refund"),
        stored("early-2", "candidate", day(11, 3), "hours"),
        CANDIDATES[1],
        stored("too-new", "candidate", day(12, 30), "refund"),
    ]
    window = {"since": day(10, 1), "until": day(12, 20), "run_metrics": metrics}
    result = backtest_stored(history, **window)
    assert result["training"]["comparison_ids"] == ["early-1", "early-2"]
    assert result["heldout"]["comparison_ids"] == ["cand-2"]
    assert result["selection"]["selected_ids"] == ["hours", "refund"]
    for limit in ONE_CASE:
        assert backtest_stored(history, **window, **limit)["selection"]["selected_ids"] == ["hours"]


def test_costs_and_runtimes_are_read_from_training_runs_only() -> None:
    read: list[str] = []

    def run_metrics(run_id: str) -> dict[str, Any]:
        read.append(run_id)
        return {"cost_usd": 0.01, "latency_ms": 1500}

    history = [
        stored("ref-1", "reference", day(11, 1), repeats=2),
        stored("cand-1", "candidate", day(11, 2), "refund", repeats=2),
        stored("cand-2", "candidate", day(12, 6), "refund", repeats=2),
    ]
    result = backtest_stored(history, run_metrics=run_metrics)
    assert sorted(read) == [f"cand-1-{case}-{n}" for case in ("hours", "refund") for n in (0, 1)]
    # A case costs what all its repeats do, one after another.
    (case,) = result["selection"]["selected"]
    assert case["cost_usd"] == pytest.approx(0.02) and case["runtime_s"] == pytest.approx(3.0)


@pytest.mark.parametrize(
    ("metrics", "cost", "runtime"),
    [
        ({"cost_usd": 0.0, "latency_ms": 10}, 0.0, 0.02),
        ({"cost_usd": None, "latency_ms": 10}, None, 0.02),
        ({"cost_usd": 0.01, "latency_ms": 0}, 0.02, None),
        ({}, None, None),
    ],
    ids=["free-model", "unpriced-model", "unreported-latency", "run-gone"],
)
def test_an_unknown_cost_or_runtime_stays_unknown(
    metrics: dict[str, Any], cost: float | None, runtime: float | None
) -> None:
    history = [
        stored("ref-1", "reference", day(11, 1)),
        stored("cand-1", "candidate", day(11, 2), "refund", repeats=2),
        stored("cand-2", "candidate", day(12, 6)),
    ]
    (case,) = backtest_stored(history, run_metrics=lambda _: metrics)["selection"]["selected"]
    assert (case["cost_usd"], case["runtime_s"]) == (cost, runtime)

    # One unknown repeat is enough: a partial sum would look cheaper than the case is.
    def partly(run_id: str) -> dict[str, Any]:
        return metrics if run_id.endswith("-0") else {}

    (case,) = backtest_stored(history, run_metrics=partly)["selection"]["selected"]
    assert (case["cost_usd"], case["runtime_s"]) == (None, None)


def test_a_repeat_that_was_never_recorded_is_not_looked_up() -> None:
    lost = stored("cand-1", "candidate", day(11, 2), "refund")
    lost["result"]["cases"][0]["repeats"] = [{"run_id": None, "ran": False, "score": 0.0}]
    read: list[str] = []
    result = backtest_stored(
        [*REFERENCES, lost, CANDIDATES[1]], run_metrics=lambda run_id: read.append(run_id) or {}
    )
    assert read == ["cand-1-hours-0"]
    assert result["selection"]["selected"][0]["cost_usd"] is None


def test_reading_costs_stops_at_a_bound_newest_evaluations_first(monkeypatch) -> None:
    read: list[str] = []
    history = [
        *REFERENCES,
        *(stored(f"early-{n}", "candidate", day(11, n), "refund") for n in range(2, 7)),
        stored("late", "candidate", day(12, 6), "refund"),
    ]
    # Two runs each: two evaluations fill a bound of four exactly, and a third would pass five.
    for bound in (4, 5):
        monkeypatch.setattr(optimize_backtest, "MAX_USAGE_RUNS", bound)
        read.clear()
        backtest_stored(history, run_metrics=lambda run_id: read.append(run_id) or {})
        assert {run_id.rsplit("-", 2)[0] for run_id in read} == {"early-6", "early-5"}


def test_required_tags_are_the_categories_known_before_the_split() -> None:
    history = [
        stored("ref-1", "reference", day(11, 1), categories={"refund": "api", "hours": "other"}),
        stored("cand-1", "candidate", day(11, 2), categories={"refund": "data"}),
        # Relabelled later: not something the split date could have known.
        stored("cand-2", "candidate", day(12, 6), categories={"hours": "writing"}),
    ]
    tagged = backtest_stored(history, required_tags=["data", "other"])
    assert {case["id"]: case["tags"] for case in tagged["selection"]["selected"]} == {
        "refund": ["data"],
        "hours": ["other"],
    }
    assert codes(backtest_stored(history, required_tags=["writing"])) == ["uncoverable_tag"]


def test_what_the_history_selection_excluded_is_reported_with_links() -> None:
    changed = stored("changed", "candidate", day(12, 3), "hours")
    changed["config"] = deepcopy(changed["config"])
    changed["config"]["suite"]["cases"][0]["input"] = "A different question?"
    other_suite = stored("billing", "candidate", day(12, 4))
    other_suite["config"] = {**other_suite["config"], "suite": {"name": "billing"}}
    secret = stored("secret", "candidate", day(12, 4), config={"user": "someone-else"})
    result = backtest_stored(
        [
            *REFERENCES,
            *CANDIDATES,
            changed,
            secret,
            stored("cut", "candidate", day(12, 4), status="cancelled"),
            # Not of this suite, or not in this window: nobody asked about these.
            other_suite,
            stored("ancient", "candidate", day(1, 1)),
        ],
        since=day(10, 1),
        viewer_user="me",
    )
    assert {e["evaluation_id"]: (e["reason"], e["link"]) for e in result["exclusions"]} == {
        "changed": ("incompatible_case_definition", "#/evals/changed"),
        "cut": ("incomplete", "#/evals/cut"),
        None: ("restricted", None),
    }
    messages = {entry["evaluation_id"]: entry["message"] for entry in result["exclusions"]}
    assert "Case definitions differ" in messages["changed"]
    assert "secret" not in json.dumps(result)


# --------------------------------------------------------------------------- #
# GET /evaluations/optimize-backtest
# --------------------------------------------------------------------------- #

URL = "/api/v1/evaluations/optimize-backtest"
PARAMS = {
    "suite_name": "support",
    "reference_arm": "reference",
    "candidate_arm": "candidate",
    "split_at": "2026-12-01T00:00:00Z",
}


@pytest.fixture
def initialized_db(tmp_path):
    return db.init_db(str(tmp_path / "backtest-api.db"))


@pytest.fixture
def table() -> FakeTable:
    return FakeTable()


@pytest.fixture
def app(initialized_db, table) -> FastAPI:
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(runs.router, prefix="/api/v1")
    application.dependency_overrides[cloud.get_eval_table] = lambda: EvalTable(table)
    return application


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


def run_ids(evaluation: dict[str, Any]) -> list[str]:
    return [r["run_id"] for case in evaluation["result"]["cases"] for r in case["repeats"]]


def record_locally(*evaluations: dict[str, Any]) -> None:
    repo = get_history_repo(Settings(_env_file=None))
    for evaluation in evaluations:
        repo.create_evaluation(**evaluation)
        for run_id in run_ids(evaluation):
            repo.create_run(
                id=run_id,
                model_id="m",
                system_prompt="",
                user_prompt="",
                metrics={"cost_usd": 0.02, "latency_ms": 500},
            )


async def test_the_route_backtests_local_history(client: httpx.AsyncClient) -> None:
    record_locally(*REFERENCES, *CANDIDATES)
    response = await client.get(
        URL, params={**PARAMS, "max_cases": 1, "max_cost_usd": 0.05, "max_runtime_s": 60}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["training"]["comparison_ids"] == ["cand-1"]
    # Stored without a zone by SQLite, served with one.
    assert body["training"]["from"] == "2026-11-02T00:00:00+00:00"
    assert body["selection"]["selected"] == [
        {
            "id": "refund",
            "reason": "distinct_regression_detection",
            "tags": [],
            "cost_usd": 0.02,
            "runtime_s": 0.5,
        }
    ]
    assert body["heldout_results"]["detected_comparison_ids"] == ["cand-2"]
    assert body["heldout_results"]["missed_links"][0]["link"] == "#/evals/cand-3"
    assert body["constraints"]["max_cost_usd"] == 0.05
    assert body["label"] == "historical estimate" and body["is_estimate"] is True
    assert body["truncated"] is False


async def test_the_route_takes_pins_and_tags_and_survives_a_deleted_run(client) -> None:
    record_locally(*REFERENCES, *CANDIDATES)
    get_history_repo(Settings(_env_file=None)).delete_run("cand-1-refund-0")
    pinned = await client.get(URL, params={**PARAMS, "pinned_ids": ["refund", "hours"]})
    body = pinned.json()
    assert body["selection"]["selected_ids"] == ["refund", "hours"]
    # The deleted run's cost is unknown, so the total is too.
    assert [case["cost_usd"] for case in body["selection"]["selected"]] == [None, 0.02]
    assert body["selection"]["totals"]["cost_usd"] is None
    assert body["heldout_results"]["detection_rate"] == 1.0
    tagged = await client.get(URL, params={**PARAMS, "required_tags": ["ui", "api"]})
    assert tagged.status_code == 200
    assert tagged.json()["constraints"]["required_tags"] == ["ui", "api"]
    assert tagged.json()["feasible"] is False


async def test_the_route_backtests_cloud_history(client, table: FakeTable) -> None:
    for evaluation in (*REFERENCES, *CANDIDATES):
        table.add(ddb_items.evaluation_item(evaluation))
        for run_id in run_ids(evaluation):
            table.add(
                ddb_items.run_item(
                    {"id": run_id, "ts": day(11, 1), "metrics": {"cost_usd": 0.03}},
                )
            )
    body = (await client.get(URL, params={**PARAMS, "execution": "cloud"})).json()
    assert body["heldout_results"]["detection_rate"] == 0.5
    assert body["selection"]["selected"][0]["cost_usd"] == 0.03
    # The lanes are never mixed: none of it is in local history.
    local = await client.get(URL, params=PARAMS)
    assert local.status_code == 400
    assert local.json()["error"]["code"] == "optimize_unknown_arm"


async def test_the_route_says_when_it_did_not_read_all_of_history(client, monkeypatch) -> None:
    monkeypatch.setattr(runs, "MAX_OPTIMIZE_HISTORY", 100)
    padding = [stored(f"pad-{n}", "candidate", day(12, 8)) for n in range(100)]
    record_locally(*REFERENCES, *CANDIDATES, *(stored("ref-3", "reference", day(12, 9)), *padding))
    body = (await client.get(URL, params=PARAMS)).json()
    assert body["truncated"] is True
    # Only the newest were read, so nothing is left from before the split.
    assert body["training"]["count"] == 0
    assert codes(body) == ["insufficient_history"]


async def test_the_route_shows_a_signed_in_user_only_their_own_history(app, client) -> None:
    app.dependency_overrides[runs.get_claims] = lambda: {"sub": "me"}
    record_locally(
        *(
            stored(e["id"], e["config"]["arm"]["name"], e["ts"], config={"user": "me"})
            for e in REFERENCES
        ),
        stored("mine-1", "candidate", day(11, 2), "refund", config={"user": "me"}),
        stored("mine-2", "candidate", day(12, 6), "refund", config={"user": "me"}),
        stored("secret", "candidate", day(12, 7), "hours", config={"user": "someone-else"}),
    )
    response = await client.get(URL, params=PARAMS)
    body = response.json()
    assert body["heldout"]["comparison_ids"] == ["mine-2"]
    assert body["heldout_results"]["detection_rate"] == 1.0
    assert [(e["evaluation_id"], e["reason"]) for e in body["exclusions"]] == [(None, "restricted")]
    assert "secret" not in response.text and "someone-else" not in response.text


@pytest.mark.parametrize(
    ("change", "status", "code"),
    [
        ({"split_at": "soon"}, 422, "validation_error"),
        ({"split_at": None}, 422, "validation_error"),
        ({"max_cases": 0}, 422, "validation_error"),
        ({"max_cost_usd": "inf"}, 422, "validation_error"),
        ({"max_runtime_s": -1}, 422, "validation_error"),
        ({"candidate_arm": "nope"}, 400, "optimize_unknown_arm"),
        ({"candidate_arm": "reference"}, 400, "optimize_same_arm"),
    ],
)
async def test_the_route_refuses_what_it_cannot_answer(client, change, status, code) -> None:
    record_locally(*REFERENCES, *CANDIDATES)
    params = {key: value for key, value in {**PARAMS, **change}.items() if value is not None}
    response = await client.get(URL, params=params)
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
