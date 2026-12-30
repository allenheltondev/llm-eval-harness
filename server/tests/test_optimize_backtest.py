"""Backtesting a case selection against comparisons it has not seen (#118)."""

from __future__ import annotations

import itertools
import json
import random
from collections.abc import AsyncIterator, Iterable
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.config import Settings
from nimbus.errors import register_exception_handlers
from nimbus.evals import cloud
from nimbus.evals.ddb_reader import EvalTable
from nimbus.evals.optimize_backtest import (
    OptimizeBacktestError,
    backtest_selection,
    comparisons_from_history,
    training_run_ids,
    usage_from_runs,
)
from nimbus.evals.optimize_history import select_compatible_history
from nimbus.evals.optimize_reliability import summarize_case_reliability
from nimbus.routers import runs
from nimbus.store import db, ddb_items
from nimbus.store.repo import get_history_repo
from tests.fake_table import FakeTable
from tests.test_optimize_history import evaluation

CASES = [
    {"id": "refund", "tags": ["billing"], "cost_usd": 0.10, "runtime_s": 2.0},
    {"id": "hours", "tags": ["store"], "cost_usd": 0.20, "runtime_s": 3.0},
    {"id": "late", "tags": ["billing"], "cost_usd": 0.30, "runtime_s": 4.0},
]
CASE_IDS = [case["id"] for case in CASES]
SPLIT = "2026-02-01T00:00:00Z"


def comparison(
    comparison_id: str, ts: Any, regressed: Iterable[str] = (), **extra: Any
) -> dict[str, Any]:
    """A comparison whose reference passed every case and whose candidate failed ``regressed``."""
    return {
        "id": comparison_id,
        "ts": ts,
        "reference": dict.fromkeys(CASE_IDS, "passed"),
        "candidate": {c: "failed" if c in set(regressed) else "passed" for c in CASE_IDS},
        **extra,
    }


#: ``refund`` catches both training regressions, so ``hours`` adds nothing to it. ``late``
#: catches nothing until after the split.
HISTORY = [
    comparison("train-1", "2026-01-05T00:00:00Z", ["refund"]),
    comparison("train-2", "2026-01-20T00:00:00Z", ["refund", "hours"]),
    comparison("held-1", "2026-02-03T00:00:00Z", ["refund"]),
    comparison("held-2", "2026-02-08T00:00:00Z", ["late"]),
    comparison("held-3", "2026-02-09T00:00:00Z"),
]


def backtest(comparisons: list[dict[str, Any]] = HISTORY, **overrides: Any) -> dict[str, Any]:
    return backtest_selection(comparisons, **{"cases": CASES, "split_at": SPLIT, **overrides})


def counts(result: dict[str, Any]) -> tuple[int, int, int, float | None]:
    held = result["heldout_results"]
    return (held["regressions_total"], held["detected"], held["missed"], held["detection_rate"])


# --------------------------------------------------------------------------- #
# Training chooses, held-out scores
# --------------------------------------------------------------------------- #


def test_cases_chosen_before_the_split_are_scored_on_what_came_after() -> None:
    result = backtest()
    assert result["feasible"] is True and result["reasons"] == []
    assert result["selection"]["selected_ids"] == ["refund"]
    assert result["training"] == {
        "count": 2,
        "comparison_ids": ["train-1", "train-2"],
        "from": "2026-01-05T00:00:00Z",
        "to": "2026-01-20T00:00:00Z",
        "regressions": 2,
    }
    assert result["heldout"] == {
        "count": 3,
        "comparison_ids": ["held-1", "held-2", "held-3"],
        "from": "2026-02-03T00:00:00Z",
        "to": "2026-02-09T00:00:00Z",
        "regressions": 2,
    }
    assert counts(result) == (2, 1, 1, 0.5)
    assert result["heldout_results"]["detected_comparison_ids"] == ["held-1"]
    assert result["heldout_results"]["missed_comparison_ids"] == ["held-2"]


def test_a_result_is_labelled_as_an_estimate() -> None:
    result = backtest()
    assert result["label"] == "historical estimate"
    assert result["is_estimate"] is True
    assert result["split_at"] == SPLIT


def test_a_novel_regression_is_missed_and_linked() -> None:
    (missed,) = backtest()["heldout_results"]["missed_links"]
    assert missed == {
        "evaluation_id": "held-2",
        "link": "#/evals/held-2",
        "compare_link": None,
        "ts": "2026-02-08T00:00:00Z",
        "caught_by": ["late"],
        "detected_by": [],
        "novel": True,
    }


def test_a_regression_missed_for_want_of_budget_is_not_novel() -> None:
    history = [
        comparison("train-1", "2026-01-05T00:00:00Z", ["refund"]),
        comparison("train-2", "2026-01-20T00:00:00Z", ["hours"]),
        comparison("held-1", "2026-02-03T00:00:00Z", ["hours"]),
    ]
    result = backtest(history, max_cases=1)
    assert result["selection"]["selected_ids"] == ["refund"]
    (missed,) = result["heldout_results"]["missed_links"]
    assert missed["caught_by"] == ["hours"] and missed["novel"] is False


def test_changing_held_out_outcomes_leaves_the_selection_unchanged() -> None:
    expected = backtest(max_cases=2, max_cost_usd=0.5)
    seen = set()
    outcomes = ("passed", "failed", "error")
    for flips in itertools.product(outcomes, repeat=2 * len(CASE_IDS)):
        changed = [
            *HISTORY[:2],
            HISTORY[2] | {"candidate": dict(zip(CASE_IDS, flips[:3], strict=True))},
            HISTORY[3] | {"candidate": dict(zip(CASE_IDS, flips[3:], strict=True))},
            HISTORY[4] | {"usage": {"refund": {"cost_usd": 99.0, "duration_s": 99.0}}},
        ]
        result = backtest(changed, max_cases=2, max_cost_usd=0.5)
        for part in ("training", "selection", "selection_inputs", "reasons", "constraints"):
            assert result[part] == expected[part]
        seen.add(counts(result))
    # The outcomes that were changed did reach the score.
    assert (2, 2, 0, 1.0) in seen and (2, 0, 2, 0.0) in seen and (0, 0, 0, None) in seen


def test_what_a_caller_counted_over_the_whole_history_is_ignored() -> None:
    counted = [
        case | {key: ["held-1", "held-2"] for key in ("detections", "regression_ids", "catches")}
        for case in CASES
    ]
    result = backtest(cases=counted)
    assert result["selection"] == backtest()["selection"]
    by_id = {entry["id"]: entry["detections"] for entry in result["selection_inputs"]}
    assert by_id == {"refund": ["train-1", "train-2"], "hours": ["train-2"], "late": []}


def test_cost_and_runtime_are_estimated_from_training_alone() -> None:
    def used(cost: float | None, seconds: float | None) -> dict[str, Any]:
        return {"usage": {"refund": {"cost_usd": cost, "duration_s": seconds}}}

    history = [
        HISTORY[0] | used(0.02, 1.0),
        HISTORY[1] | used(0.04, None),
        HISTORY[2] | used(50.0, 500.0),
    ]
    result = backtest(history, cases=[{"id": "refund"}, {"id": "hours", "cost_usd": 0.5}])
    refund, hours = result["selection_inputs"]
    assert refund["cost_usd"] == pytest.approx(0.03)
    assert refund["runtime_s"] == 1.0  # an unrecorded one is left out of the mean, not zero
    assert hours["cost_usd"] == 0.5  # the caller's own figure stands
    assert hours["runtime_s"] is None


def test_training_detections_are_the_ones_case_reliability_reports() -> None:
    """The two modules must not come to mean different things by "regression"."""
    rng = random.Random(118)

    def outcomes() -> dict[str, str]:
        drawn = rng.choices(("passed", "failed", "error", "missing"), (5, 5, 1, 1), k=len(CASE_IDS))
        return dict(zip(CASE_IDS, drawn, strict=True))

    history = [
        {
            "id": f"c{day}",
            "ts": f"2026-01-{day:02}T00:00:00Z",
            "reference": outcomes(),
            "candidate": outcomes(),
            "usage": {
                case_id: {"cost_usd": rng.choice((None, rng.random())), "duration_s": rng.random()}
                for case_id in CASE_IDS
            },
        }
        for day in range(1, 29)
    ]
    result = backtest([*history, HISTORY[2]], cases=[{"id": case_id} for case_id in CASE_IDS])
    used = set(result["training"]["comparison_ids"])
    summary = summarize_case_reliability(
        [entry for entry in history if entry["id"] in used],
        cases=[{"id": case_id} for case_id in CASE_IDS],
    )
    assert result["training"]["regressions"] == summary["totals"]["regressions"] > 10
    rows = {row["id"]: row for row in summary["cases"]}
    for entry in result["selection_inputs"]:
        row = rows[entry["id"]]
        assert entry["detections"] == row["regressions"]["comparison_ids"]
        assert entry["cost_usd"] == pytest.approx(row["cost"]["mean"])
        assert entry["runtime_s"] == pytest.approx(row["duration"]["mean"])


# --------------------------------------------------------------------------- #
# The split
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "split_at",
    [
        "2026-02-01T00:00:00Z",
        "2026-02-01T00:00:00+00:00",
        "2026-01-31T18:00:00-06:00",
        "2026-02-01T00:00:00",  # no zone: UTC
        "2026-02-01",
        date(2026, 2, 1),
        datetime(2026, 2, 1, tzinfo=UTC),
        datetime(2026, 1, 31, 18, tzinfo=timezone(timedelta(hours=-6))),
        datetime(2026, 2, 1, tzinfo=UTC).timestamp(),
    ],
)
def test_a_tie_at_the_split_is_held_out(split_at: Any) -> None:
    just_before = datetime(2026, 1, 31, 23, 59, 59, 999999, tzinfo=UTC)
    history = [
        comparison("before", just_before, ["refund"]),
        comparison("tie-1", "2026-02-01T00:00:00Z", ["hours"]),
        comparison("tie-2", "2026-02-01T01:00:00+01:00", ["hours"]),
    ]
    result = backtest(history, split_at=split_at)
    assert result["training"]["comparison_ids"] == ["before"]
    assert result["heldout"]["comparison_ids"] == ["tie-1", "tie-2"]
    assert result["selection"]["selected_ids"] == ["refund"]
    json.dumps(result, allow_nan=False)


def test_a_comparison_and_its_repeats_stay_on_one_side() -> None:
    repeats = {"refund": {"reference": ["passed"] * 3, "candidate": ["failed", "passed", "failed"]}}
    history = [entry | {"repeats": repeats} for entry in HISTORY]
    result = backtest(history)
    training, heldout = (set(result[side]["comparison_ids"]) for side in ("training", "heldout"))
    assert training.isdisjoint(heldout)
    assert training | heldout == {entry["id"] for entry in HISTORY}
    # A repeat is not a comparison of its own.
    assert result["training"]["count"] + result["heldout"]["count"] == len(HISTORY)
    assert counts(result) == counts(backtest())


def test_the_order_comparisons_arrive_in_changes_nothing() -> None:
    assert backtest(HISTORY[::-1]) == backtest()


@pytest.mark.parametrize(
    ("history", "training", "heldout", "hint"),
    [
        (HISTORY[:2], 2, 0, "Move the split earlier"),
        (HISTORY[2:], 0, 3, "Move the split later"),
        ([], 0, 0, "either side"),
    ],
)
def test_history_on_one_side_only_is_insufficient(
    history: list[dict[str, Any]], training: int, heldout: int, hint: str
) -> None:
    result = backtest(history, max_cases=2, pinned_ids=["refund"], required_tags=["billing"])
    assert (result["training"]["count"], result["heldout"]["count"]) == (training, heldout)
    assert result["feasible"] is False
    (reason,) = result["reasons"]
    assert reason["code"] == "insufficient_history" and hint in reason["message"]
    assert result["selection"]["selected_ids"] == [] == result["selection"]["selected"]
    assert result["selection"]["totals"]["case_count"] == 0
    assert result["selection"]["omitted"] == [
        {"id": case_id, "reason": "insufficient_history"} for case_id in sorted(CASE_IDS)
    ]
    # What was asked for is still reported, so it can be asked again with another split.
    assert result["constraints"]["max_cases"] == 2
    assert result["constraints"]["pinned_ids"] == ["refund"]
    assert counts(result) == (0, 0, 0, None)


def test_an_empty_side_has_no_dates() -> None:
    result = backtest(HISTORY[:2])
    assert result["heldout"]["from"] is None and result["heldout"]["to"] is None


@pytest.mark.parametrize("split_at", ["yesterday", None, "", True, float("nan"), 1e30])
def test_a_split_that_is_not_a_time_is_refused(split_at: Any) -> None:
    with pytest.raises(OptimizeBacktestError) as refused:
        backtest(split_at=split_at)
    assert refused.value.code == "optimize_split_invalid"
    assert refused.value.status_code == 400


# --------------------------------------------------------------------------- #
# The selection's own rules
# --------------------------------------------------------------------------- #


def test_no_held_out_regression_means_no_rate_not_a_perfect_one() -> None:
    result = backtest([*HISTORY[:2], HISTORY[4]])
    assert result["feasible"] is True
    assert result["selection"]["selected_ids"] == ["refund"]
    assert counts(result) == (0, 0, 0, None)


def test_pins_and_required_tags_can_catch_what_training_never_showed() -> None:
    pinned = backtest(pinned_ids=["late"])
    assert pinned["selection"]["selected_ids"] == ["late", "refund"]
    assert counts(pinned) == (2, 2, 0, 1.0)
    (_, novel) = pinned["heldout_results"]["detected_links"]
    assert novel["detected_by"] == ["late"] and novel["novel"] is True

    tagged = backtest(required_tags=["store"])
    assert set(tagged["selection"]["selected_ids"]) == {"refund", "hours"}


def test_selecting_every_case_misses_nothing() -> None:
    assert counts(backtest(pinned_ids=CASE_IDS)) == (2, 2, 0, 1.0)


def test_an_unknown_cost_is_never_free() -> None:
    cases = [CASES[0] | {"cost_usd": None}, *CASES[1:]]
    result = backtest(cases=cases, max_cost_usd=1.0)
    assert result["selection"]["selected_ids"] == ["hours"]
    omitted = {entry["id"]: entry["reason"] for entry in result["selection"]["omitted"]}
    assert omitted["refund"] == "unknown_cost"


def test_a_selection_that_does_not_fit_is_not_scored() -> None:
    result = backtest(pinned_ids=["refund", "hours"], max_cases=1)
    assert result["feasible"] is False
    assert [reason["code"] for reason in result["reasons"]] == ["pins_exceed_case_budget"]
    assert result["selection"]["selected_ids"] == []
    # Two held-out comparisons regressed, but there is no selection to have missed them.
    assert result["heldout"]["regressions"] == 2
    assert counts(result) == (0, 0, 0, None)
    assert result["heldout_results"]["missed_links"] == []


def test_outcomes_for_cases_that_are_not_listed_are_not_counted() -> None:
    result = backtest(cases=CASES[:1])
    assert result["heldout"]["regressions"] == 1  # held-2 regressed only on ``late``
    assert counts(result) == (1, 1, 0, 1.0)


# --------------------------------------------------------------------------- #
# What is left out
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("reference", "candidate"),
    [
        ({}, {}),
        ({"refund": "passed"}, {"hours": "failed"}),
        ({"refund": "error"}, {"refund": "failed"}),
        ({"refund": "passed"}, {"refund": "judge_error"}),
        (None, None),
    ],
)
def test_a_comparison_with_no_paired_outcome_is_excluded_with_a_link(
    reference: Any, candidate: Any
) -> None:
    unpaired = {"reference": reference, "candidate": candidate}
    result = backtest(
        [
            *HISTORY,
            {"id": "early", "ts": "2026-01-06T00:00:00Z", **unpaired},
            {"id": "a/b", "ts": "2026-02-06T00:00:00Z", **unpaired},
        ]
    )
    message = "No case has a verdict from both arms."
    assert result["exclusions"] == [
        {
            "evaluation_id": "early",
            "reason": "no_paired_outcomes",
            "message": message,
            "link": "#/evals/early",
            "side": "training",
        },
        {
            "evaluation_id": "a/b",
            "reason": "no_paired_outcomes",
            "message": message,
            "link": "#/evals/a%2Fb",
            "side": "heldout",
        },
    ]
    assert (result["training"]["count"], result["heldout"]["count"]) == (2, 3)


@pytest.mark.parametrize("owner", [{"user": "someone-else"}, {"config": {"user": "someone-else"}}])
def test_another_users_comparison_is_excluded_without_a_trace(owner: dict[str, Any]) -> None:
    theirs = [
        comparison("secret-1", "2025-12-31T01:02:03Z", ["late"], **owner),
        comparison("secret-2", "2026-02-28T01:02:03Z", ["hours"], **owner),
    ]
    mine = [entry | {"user": "me"} for entry in HISTORY]
    result = backtest([*theirs, *mine], viewer_user="me")
    assert [entry["evaluation_id"] for entry in result["exclusions"]] == [None, None]
    assert {entry["reason"] for entry in result["exclusions"]} == {"restricted"}
    assert all(entry["link"] is None and entry["side"] is None for entry in result["exclusions"])
    text = json.dumps(result)
    assert not any(leak in text for leak in ("secret", "someone-else", "01:02:03"))
    # Everything else is as if it were not there.
    assert result | {"exclusions": []} == backtest()
    # With no signed-in viewer (local history) nothing is restricted.
    assert backtest([*theirs, *mine])["exclusions"] == []


def test_undated_and_repeated_comparisons_are_excluded() -> None:
    again = comparison("train-1", "2026-02-20T00:00:00Z", ["late"])
    result = backtest([*HISTORY, comparison("lost", None, ["late"]), again])
    assert [(entry["evaluation_id"], entry["reason"]) for entry in result["exclusions"]] == [
        ("lost", "undated"),
        ("train-1", "duplicate"),
    ]
    assert result | {"exclusions": []} == backtest()


# --------------------------------------------------------------------------- #
# From stored history
# --------------------------------------------------------------------------- #


def case_results(failed: Iterable[str] = (), run: str = "run") -> list[dict[str, Any]]:
    return [
        {
            "id": case_id,
            "status": "failed" if case_id in set(failed) else "passed",
            "score": 1.0,
            "repeats": [{"run_id": f"{run}-{case_id}", "ran": True, "score": 1.0}],
            "run_ids": [f"{run}-{case_id}"],
        }
        for case_id in ("hours", "refund")
    ]


def preview(*evaluations: tuple[str, str, str]) -> dict[str, Any]:
    """The paired preview of ``(id, arm, ts)`` evaluations."""
    return select_compatible_history(
        [
            evaluation(evaluation_id, arm=arm, ts=ts, result_cases=case_results(run=evaluation_id))
            for evaluation_id, arm, ts in evaluations
        ],
        suite_name="support",
        reference_arm="ref",
        candidate_arm="cand",
    )


def test_each_candidate_is_compared_once_with_the_reference_of_its_time() -> None:
    comparisons = comparisons_from_history(
        preview(
            ("cand-0", "cand", "2026-01-01T00:00:00Z"),  # before any reference
            ("ref-1", "ref", "2026-01-02T00:00:00Z"),
            ("cand-1", "cand", "2026-01-02T01:00:00Z"),
            ("ref-2", "ref", "2026-01-05T00:00:00Z"),
            ("cand-2", "cand", "2026-01-05T00:00:00Z"),  # at the same moment
            ("cand-3", "cand", "2026-01-09T00:00:00Z"),  # the reference was not run again
            ("ref-9", "ref", "2026-01-20T00:00:00Z"),
        )
    )
    assert [(entry["id"], entry["reference_id"], entry["ts"]) for entry in comparisons] == [
        ("cand-0", "ref-1", "2026-01-02T00:00:00+00:00"),  # dated by the later of the two
        ("cand-1", "ref-1", "2026-01-02T01:00:00+00:00"),
        ("cand-2", "ref-2", "2026-01-05T00:00:00+00:00"),
        ("cand-3", "ref-2", "2026-01-09T00:00:00+00:00"),
    ]
    assert comparisons[0]["runs"] == {"hours": ["cand-0-hours"], "refund": ["cand-0-refund"]}


def test_a_result_from_before_repeats_still_names_its_runs() -> None:
    history = preview(
        ("ref-1", "ref", "2026-01-02T00:00:00Z"), ("cand-1", "cand", "2026-01-03T00:00:00Z")
    )
    for case in history["compatible"][1]["cases"]:
        case["repeats"] = []
    (only,) = comparisons_from_history(history)
    assert only["runs"]["refund"] == ["cand-1-refund"]


def test_only_training_runs_are_read_latest_first_and_whole() -> None:
    comparisons = [
        {"ts": f"2026-01-{day:02}T00:00:00Z", "runs": {"a": [f"{day}-a"], "b": [f"{day}-b", None]}}
        for day in (1, 2, 3, 4)
    ]
    split = "2026-01-04T00:00:00Z"
    everything = ["3-a", "3-b", "2-a", "2-b", "1-a", "1-b"]
    assert training_run_ids(comparisons, split) == everything
    assert training_run_ids(comparisons, split, limit=5) == everything[:4]
    assert training_run_ids(comparisons, split, limit=1) == everything[:2]  # never none at all


def test_usage_adds_up_repeats_and_never_guesses() -> None:
    metrics = {
        "r1": {"cost_usd": 0.01, "latency_ms": 1500},
        "r2": {"cost_usd": 0.03, "latency_ms": 500},
        "free": {"cost_usd": 0.0, "latency_ms": 0},
        "unpriced": {"cost_usd": None, "latency_ms": 100},
        "crashed": {},
    }
    usage = usage_from_runs(
        {
            "both": ["r1", "r2"],
            "free": ["free"],
            "unpriced": ["r1", "unpriced"],
            "crashed": ["r1", "crashed"],
            "deleted": ["r1", "gone"],
            "unrecorded": ["r1", None],
            "never-ran": [],
        },
        metrics,
    )
    unknown = {"cost_usd": None, "duration_s": None}
    assert usage == {
        "both": {"cost_usd": pytest.approx(0.04), "duration_s": 2.0},
        # A local model costs nothing; a provider that reports no latency is not instant.
        "free": {"cost_usd": 0.0, "duration_s": None},
        "unpriced": {"cost_usd": None, "duration_s": 1.6},
        "crashed": unknown,
        "deleted": unknown,
        "unrecorded": unknown,
        "never-ran": unknown,
    }


# --------------------------------------------------------------------------- #
# GET /evaluations/optimize-backtest
# --------------------------------------------------------------------------- #

URL = "/api/v1/evaluations/optimize-backtest"
QUERY = {
    "suite_name": "support",
    "reference_arm": "ref",
    "candidate_arm": "cand",
    "split_at": SPLIT,
}
SUITE_CASES = [
    {"id": "refund", "input": "Can I get a refund?", "expected": "14 days.", "category": "billing"},
    {"id": "hours", "input": "Sunday hours?", "criteria": "Must say 10am."},
]


@pytest.fixture
def application(tmp_path) -> FastAPI:
    db.init_db(str(tmp_path / "backtest-api.db"))
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(runs.router, prefix="/api/v1")
    return application


@pytest.fixture
async def client(application: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


def store(
    evaluation_id: str,
    arm: str,
    ts: str,
    failed: Iterable[str] = (),
    *,
    cost: float | None = None,
    status: str = "completed",
    **config: Any,
) -> None:
    """Store a suite evaluation, and the runs behind it when they have a ``cost``."""
    repo = get_history_repo(Settings(_env_file=None))
    results = case_results(failed, run=evaluation_id)
    for case in results if cost is not None else []:
        repo.create_run(
            id=case["run_ids"][0],
            model_id="model-a",
            system_prompt="",
            user_prompt="",
            metrics={"cost_usd": cost, "latency_ms": 1000},
            status="completed",
        )
    stored = evaluation(evaluation_id, arm=arm, cases=SUITE_CASES, **config)
    repo.create_evaluation(
        id=evaluation_id,
        ts=datetime.fromisoformat(ts),
        kind="suite",
        run_ids=[],
        config=stored["config"],
        status=status,
        result={"cases": results},
    )


def store_history() -> None:
    store("ref-1", "ref", "2026-01-05T00:00:00Z")
    store("cand-1", "cand", "2026-01-05T01:00:00Z", ["refund"], cost=0.02)
    store("cand-2", "cand", "2026-01-20T00:00:00Z", ["refund"], cost=0.04)
    store("ref-2", "ref", "2026-02-01T00:00:00Z")
    store("cand-3", "cand", "2026-02-01T00:00:00Z", ["refund"], cost=9.0)
    store("cand-4", "cand", "2026-02-08T00:00:00Z", ["hours"], cost=9.0)


async def test_the_route_backtests_stored_history(client: httpx.AsyncClient) -> None:
    store_history()
    store("cand-5", "cand", "2026-02-09T00:00:00Z", status="error")
    store("other-arm", "third-arm", "2026-02-09T00:00:00Z", status="error")
    store("other-suite", "cand", "2026-02-09T00:00:00Z", suite={"name": "billing"})
    response = await client.get(URL, params=QUERY)
    assert response.status_code == 200
    body = response.json()
    assert (body["reference_arm"], body["candidate_arm"]) == ("ref", "cand")
    assert body["source"]["suite_name"] == "support" and body["truncated"] is False
    assert body["training"]["comparison_ids"] == ["cand-1", "cand-2"]
    assert body["training"]["from"] == "2026-01-05T01:00:00+00:00"
    assert body["heldout"]["comparison_ids"] == ["cand-3", "cand-4"]
    assert body["selection"]["selected_ids"] == ["refund"]
    # Priced from the runs behind the training comparisons, not the dearer ones after them.
    refund = next(entry for entry in body["selection_inputs"] if entry["id"] == "refund")
    assert refund["cost_usd"] == pytest.approx(0.03) and refund["runtime_s"] == 1.0
    assert refund["tags"] == ["billing"]

    held = body["heldout_results"]
    assert (held["detected_comparison_ids"], held["missed_comparison_ids"]) == (
        ["cand-3"],
        ["cand-4"],
    )
    assert held["missed_links"][0]["link"] == "#/evals/cand-4"
    assert held["missed_links"][0]["compare_link"] == "#/evals/compare/ref-2,cand-4"
    # An evaluation that never became a comparison is accounted for; one of another arm or
    # another suite was never going to.
    assert body["exclusions"] == [
        {
            "evaluation_id": "cand-5",
            "reason": "incomplete",
            "message": "Evaluation is 'error' with a partial result.",
            "link": "#/evals/cand-5",
            "side": "heldout",
        }
    ]


async def test_the_route_passes_limits_pins_and_tags(client: httpx.AsyncClient) -> None:
    store_history()
    limits = {"max_cases": 2, "max_cost_usd": 0.05, "max_runtime_s": 60}
    query = QUERY | limits | {"pinned_ids": ["hours"], "required_tags": ["billing"]}
    body = (await client.get(URL, params=query)).json()
    assert body["constraints"] == limits | {"pinned_ids": ["hours"], "required_tags": ["billing"]}
    # ``hours`` and ``refund`` are 0.03 each: together they pass the cost limit.
    assert body["feasible"] is False
    assert body["reasons"][0]["code"] == "required_coverage_infeasible"

    roomier = (await client.get(URL, params=query | {"max_cost_usd": 0.06})).json()
    assert roomier["selection"]["selected_ids"] == ["hours", "refund"]
    assert roomier["selection"]["totals"]["cost_usd"] == pytest.approx(0.06)


async def test_rewriting_everything_after_the_split_keeps_the_selection(
    client: httpx.AsyncClient,
) -> None:
    store_history()
    before = (await client.get(URL, params=QUERY)).json()
    repo = get_history_repo(Settings(_env_file=None))
    for evaluation_id in ("ref-2", "cand-3", "cand-4"):
        flipped = case_results(["refund", "hours"] if "cand" in evaluation_id else [])
        repo.update_evaluation(evaluation_id, result={"cases": flipped})
    after = (await client.get(URL, params=QUERY)).json()
    for part in ("training", "selection", "selection_inputs"):
        assert after[part] == before[part]
    assert after["heldout_results"] != before["heldout_results"]


async def test_a_deleted_run_leaves_its_cost_unknown(client: httpx.AsyncClient) -> None:
    store_history()
    repo = get_history_repo(Settings(_env_file=None))
    repo.delete_run("cand-1-refund")
    repo.delete_run("cand-2-hours")
    repo.delete_run("cand-1-hours")
    body = (await client.get(URL, params=QUERY | {"max_cost_usd": 5})).json()
    costs = {entry["id"]: entry["cost_usd"] for entry in body["selection_inputs"]}
    assert costs == {"refund": 0.04, "hours": None}


async def test_the_route_hides_another_users_history(
    application: FastAPI, client: httpx.AsyncClient
) -> None:
    application.dependency_overrides[runs.get_claims] = lambda: {"sub": "me"}
    store_history()
    store("secret", "cand", "2026-02-10T00:00:00Z", ["hours"], user="someone-else")
    response = await client.get(URL, params=QUERY)
    body = response.json()
    assert body["heldout"]["comparison_ids"] == ["cand-3", "cand-4"]
    (excluded,) = body["exclusions"]
    assert (excluded["reason"], excluded["evaluation_id"], excluded["link"], excluded["side"]) == (
        "restricted",
        None,
        None,
        None,
    )
    assert "secret" not in response.text and "someone-else" not in response.text


@pytest.mark.parametrize(("cap", "truncated"), [(5, True), (6, False), (7, False)])
async def test_the_route_says_when_history_was_cut(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, cap: int, truncated: bool
) -> None:
    store_history()  # six evaluations, the oldest a reference
    monkeypatch.setattr(runs, "MAX_OPTIMIZE_HISTORY", cap)
    for path in (URL, URL.replace("backtest", "history")):
        assert (await client.get(path, params=QUERY)).json()["truncated"] is truncated


async def test_the_route_reads_the_cloud_lane(
    application: FastAPI, client: httpx.AsyncClient
) -> None:
    table = FakeTable()
    application.dependency_overrides[cloud.get_eval_table] = lambda: EvalTable(table)
    for evaluation_id, arm, ts, failed in (
        ("ref-1", "ref", "2026-01-05T00:00:00+00:00", []),
        ("cand-1", "cand", "2026-01-05T01:00:00+00:00", ["refund"]),
        ("cand-2", "cand", "2026-02-05T00:00:00+00:00", ["refund"]),
    ):
        stored = evaluation(
            evaluation_id,
            arm=arm,
            ts=ts,
            cases=SUITE_CASES,
            result_cases=case_results(failed, run=evaluation_id),
        )
        table.items.append(ddb_items.evaluation_item(stored))
    run = {"id": "cand-1-refund", "ts": "2026-01-05T01:00:00+00:00", "status": "completed"}
    table.items.append(ddb_items.run_item(run | {"metrics": {"cost_usd": 0.5, "latency_ms": 10}}))

    body = (await client.get(URL, params=QUERY | {"execution": "cloud"})).json()
    assert counts(body) == (1, 1, 0, 1.0)
    costs = {entry["id"]: entry["cost_usd"] for entry in body["selection_inputs"]}
    assert costs == {"refund": 0.5, "hours": None}


@pytest.mark.parametrize(
    ("changes", "status", "code"),
    [
        ({"split_at": None}, 422, "validation_error"),
        ({"split_at": "soon"}, 422, "validation_error"),
        ({"max_cases": 0}, 422, "validation_error"),
        ({"max_cost_usd": -1}, 422, "validation_error"),
        ({"max_cost_usd": "inf"}, 422, "validation_error"),
        ({"max_runtime_s": "nan"}, 422, "validation_error"),
        ({"candidate_arm": "ref"}, 400, "optimize_same_arm"),
        ({"candidate_arm": "nobody"}, 400, "optimize_unknown_arm"),
    ],
)
async def test_a_backtest_that_cannot_be_run_says_why(
    client: httpx.AsyncClient, changes: dict[str, Any], status: int, code: str
) -> None:
    store_history()
    query = {key: value for key, value in (QUERY | changes).items() if value is not None}
    response = await client.get(URL, params=query)
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
