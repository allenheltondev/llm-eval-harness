"""Backtesting a budgeted selection against unseen comparisons (#118)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.config import Settings
from nimbus.errors import register_exception_handlers
from nimbus.evals.ddb_reader import EvalTable
from nimbus.evals.optimize_backtest import (
    OptimizeBacktestError,
    backtest_history,
    backtest_selection,
)
from nimbus.evals.optimize_history import OptimizeHistoryError
from nimbus.routers import runs
from nimbus.store import db
from nimbus.store.ddb_history import DynamoHistoryRepo
from nimbus.store.repo import HistoryRepo, get_history_repo
from tests.fake_table import FakeTable
from tests.test_optimize_history import evaluation

SPLIT = "2026-11-15T00:00:00+00:00"
IDS = ("a", "b", "c")
CASES = [{"id": case_id, "cost_usd": 0.01, "runtime_s": 1.0} for case_id in IDS]


def day(number: int) -> str:
    return f"2026-11-{number:02d}T00:00:00+00:00"


def comparison(comparison_id: str, ts: str, failed: str = "", **extra: Any) -> dict[str, Any]:
    """The reference passed every case; the candidate failed those in ``failed``."""
    return {
        "id": comparison_id,
        "ts": ts,
        "reference": dict.fromkeys(IDS, "passed"),
        "candidate": {case_id: "failed" if case_id in failed else "passed" for case_id in IDS},
        **extra,
    }


def backtest(comparisons: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
    return backtest_selection(comparisons, **{"cases": CASES, "split_at": SPLIT, **overrides})


#: ``a`` regressed before the split, so it is what gets selected; ``b`` only ever after it.
HISTORY = [
    comparison("train-quiet", day(1)),
    comparison("train-a", day(5), failed="a"),
    comparison("held-a", day(16), failed="a"),
    comparison("held-quiet", day(17)),
    comparison("held-b", day(18), failed="b"),
]


# --------------------------------------------------------------------------- #
# The split
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "boundary",
    [SPLIT, "2026-11-15T00:00:00Z", "2026-11-14T18:00:00-06:00", datetime(2026, 11, 15)],
)
def test_a_comparison_dated_exactly_at_the_split_is_held_out(boundary: Any) -> None:
    result = backtest(
        [
            comparison("before", "2026-11-14T23:59:59.999999Z"),
            comparison("tie", boundary),
            comparison("also-tied", boundary),
            comparison("after", day(16)),
        ]
    )
    assert result["training"]["comparison_ids"] == ["before"]
    assert result["heldout"]["comparison_ids"] == ["tie", "also-tied", "after"]


def test_each_side_reports_its_count_and_dates_oldest_first() -> None:
    result = backtest(list(reversed(HISTORY)))
    assert result["split_at"] == SPLIT
    assert result["training"] == {
        "count": 2,
        "comparison_ids": ["train-quiet", "train-a"],
        "from": day(1),
        "to": day(5),
    }
    assert result["heldout"] == {
        "count": 3,
        "comparison_ids": ["held-a", "held-quiet", "held-b"],
        "from": day(16),
        "to": day(18),
    }


def test_a_comparison_and_all_its_repeats_stay_on_one_side() -> None:
    nested = comparison(
        "nested",
        day(5),
        failed="a",
        repeats={"a": {"reference": ["passed"] * 2, "candidate": ["failed", "passed"]}},
    )
    # The same comparison recorded once per repeat, on both sides of the split:
    # its later repeat holds all of it out, the earlier one's failure included.
    straddling = [
        comparison("straddling", day(14), failed="b"),
        comparison("straddling", day(16), failed="b"),
    ]
    result = backtest([nested, *straddling])
    assert result["training"]["comparison_ids"] == ["nested"]
    assert result["heldout"]["comparison_ids"] == ["straddling"]
    assert result["heldout"]["count"] == 1
    assert result["selection"]["selected_ids"] == ["a"]
    assert result["heldout_results"]["regressions_total"] == 1


def test_a_reference_evaluation_used_in_training_is_not_unseen() -> None:
    result = backtest(
        [
            comparison("train", day(5), failed="a", reference_evaluation_id="ref-1"),
            comparison("reuses", day(16), failed="a", reference_evaluation_id="ref-1"),
            comparison("fresh", day(17), failed="a", reference_evaluation_id="ref-2"),
        ]
    )
    assert result["heldout"]["comparison_ids"] == ["fresh"]
    assert [(e["evaluation_id"], e["reason"]) for e in result["exclusions"]] == [
        ("reuses", "reference_in_training")
    ]
    assert result["heldout_results"]["regressions"][0]["reference_link"] == "#/evals/ref-2"


@pytest.mark.parametrize("split_at", ["soon", None, ""])
def test_a_split_that_is_not_a_date_is_refused(split_at: Any) -> None:
    with pytest.raises(OptimizeBacktestError) as refused:
        backtest(HISTORY, split_at=split_at)
    assert refused.value.code == "optimize_invalid_split"
    assert refused.value.status_code == 400


# --------------------------------------------------------------------------- #
# Selection sees training alone
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("failed", ["", "a", "b", "c", "bc", "abc"])
def test_changing_held_out_outcomes_never_changes_the_selection(failed: str) -> None:
    changed = [
        row if row["ts"] < SPLIT else comparison(row["id"], row["ts"], failed) for row in HISTORY
    ]
    before, after = backtest(HISTORY, max_cases=2), backtest(changed, max_cases=2)
    assert after["selection"] == before["selection"]
    assert after["training"] == before["training"]
    assert after["heldout_results"] != before["heldout_results"]


def test_detections_a_case_arrives_with_do_not_reach_the_selection() -> None:
    """A case described over the whole history carries held-out evidence; it is recounted."""
    leaky = [
        {**case, "detections": ["held-b"], "regression_ids": ["held-b"], "catches": ["held-b"]}
        for case in CASES
    ]
    assert backtest(HISTORY, cases=leaky)["selection"] == backtest(HISTORY)["selection"]


def test_overlapping_detections_are_counted_once() -> None:
    result = backtest(
        [
            comparison("t1", day(1), failed="ab"),
            comparison("t2", day(2), failed="ab"),
            comparison("t3", day(3), failed="c"),
            comparison("h1", day(16)),
        ]
    )
    # ``b`` caught two regressions, but both of them are ``a``'s already.
    assert result["selection"]["selected_ids"] == ["a", "c"]
    assert result["selection"]["totals"]["detection_ids"] == ["t1", "t2", "t3"]


def test_pins_required_tags_and_limits_are_the_budgeted_selections() -> None:
    cases = [
        {"id": "a", "cost_usd": 0.01, "runtime_s": 1.0},
        {"id": "b", "cost_usd": 0.01, "runtime_s": 1.0, "tags": ["ui"]},
        {"id": "c", "cost_usd": 0.01, "runtime_s": 1.0, "category": "api"},
    ]
    assert backtest(HISTORY, cases=cases, required_tags=["api"])["selection"]["selected_ids"] == [
        "c",
        "a",
    ]
    result = backtest(HISTORY, cases=cases, pinned_ids=["c", "c"], required_tags=["ui"])
    assert [(row["id"], row["reason"]) for row in result["selection"]["selected"]] == [
        ("c", "pinned"),
        ("b", "required_tag_coverage"),
        ("a", "distinct_regression_detection"),
    ]
    assert result["constraints"] == {
        "max_cases": None,
        "max_cost_usd": None,
        "max_runtime_s": None,
        "pinned_ids": ["c"],
        "required_tags": ["ui"],
    }
    # The same pins and tags leave no room for the detection in two cases.
    limited = backtest(HISTORY, cases=cases, pinned_ids=["c"], required_tags=["ui"], max_cases=2)
    assert limited["selection"]["selected_ids"] == ["c", "b"]
    assert limited["heldout_results"]["detected_comparison_ids"] == ["held-b"]


@pytest.mark.parametrize(
    ("limit", "figure"), [("max_cost_usd", "cost_usd"), ("max_runtime_s", "runtime_s")]
)
def test_an_unknown_figure_is_never_free(limit: str, figure: str) -> None:
    unknown = [{**case, figure: None} if case["id"] == "a" else case for case in CASES]
    # Unlimited, the figure does not matter and ``a`` is selected with it unknown.
    assert backtest(HISTORY, cases=unknown)["selection"]["selected"][0][figure] is None
    # Under that limit it cannot be shown to fit, so its regression is missed.
    result = backtest(HISTORY, cases=unknown, **{limit: 100.0})
    assert result["selection"]["selected_ids"] == []
    assert result["heldout_results"]["missed_comparison_ids"] == ["held-a", "held-b"]


# --------------------------------------------------------------------------- #
# Held-out results
# --------------------------------------------------------------------------- #


def test_a_regression_training_never_saw_is_missed_and_linked() -> None:
    results = backtest(HISTORY)["heldout_results"]
    assert results["regressions_total"] == 2
    assert (results["detected"], results["missed"]) == (1, 1)
    assert results["detection_rate"] == 0.5
    assert results["detected_comparison_ids"] == ["held-a"]
    assert results["missed_comparison_ids"] == ["held-b"]
    assert results["missed_links"] == [{"evaluation_id": "held-b", "link": "#/evals/held-b"}]
    caught, novel = results["regressions"]
    assert (caught["ts"], novel["ts"]) == (day(16), day(18))
    assert (caught["regressed_case_ids"], caught["detected_by"]) == (["a"], ["a"])
    assert (novel["regressed_case_ids"], novel["detected_by"]) == (["b"], [])


def test_a_regression_on_a_case_that_is_not_a_candidate_is_missed_not_ignored() -> None:
    only_a = [case for case in CASES if case["id"] == "a"]
    assert backtest(HISTORY, cases=only_a)["heldout_results"]["missed_comparison_ids"] == ["held-b"]


def test_without_a_held_out_regression_there_is_no_rate() -> None:
    result = backtest([*HISTORY[:2], comparison("held-quiet", day(16))])
    assert result["feasible"] is True
    assert result["selection"]["selected_ids"] == ["a"]
    assert result["heldout_results"] == {
        "regressions_total": 0,
        "detected": 0,
        "missed": 0,
        "detection_rate": None,
        "detected_comparison_ids": [],
        "missed_comparison_ids": [],
        "missed_links": [],
        "regressions": [],
    }


@pytest.mark.parametrize(
    ("comparisons", "counts", "says"),
    [
        (HISTORY[2:], (0, 3), "before the split"),
        (HISTORY[:2], (2, 0), "at or after the split"),
        ([], (0, 0), "either side"),
        # An excluded comparison is not history to test against.
        ([*HISTORY[:2], {"id": "x", "ts": day(16)}], (2, 0), "at or after the split"),
    ],
)
def test_too_little_history_selects_nothing(
    comparisons: list[dict[str, Any]], counts: tuple[int, int], says: str
) -> None:
    result = backtest(comparisons, pinned_ids=["a"], max_cases=1)
    assert (result["training"]["count"], result["heldout"]["count"]) == counts
    assert result["feasible"] is False
    (reason,) = result["reasons"]
    assert reason["code"] == "insufficient_history"
    assert says in reason["message"]
    assert result["selection"]["selected_ids"] == []
    assert result["selection"]["selected"] == []
    assert result["selection"]["omitted"] == [
        {"id": case_id, "reason": "insufficient_history"} for case_id in IDS
    ]
    assert result["constraints"]["max_cases"] == 1
    assert result["constraints"]["pinned_ids"] == ["a"]
    assert result["heldout_results"]["regressions_total"] == 0
    assert result["heldout_results"]["detection_rate"] is None


def test_a_selection_that_cannot_be_made_is_not_scored_as_missing_everything() -> None:
    result = backtest(HISTORY, pinned_ids=["a", "b"], max_cases=1)
    assert result["feasible"] is False
    assert [reason["code"] for reason in result["reasons"]] == ["pins_exceed_case_budget"]
    assert result["heldout"]["count"] == 3
    assert result["heldout_results"]["missed"] == 0
    assert result["heldout_results"]["detection_rate"] is None


# --------------------------------------------------------------------------- #
# Exclusions
# --------------------------------------------------------------------------- #


def test_comparisons_that_cannot_be_used_are_excluded_with_their_links() -> None:
    errored = {**comparison("err/1", day(16)), "candidate": {"a": "error", "b": "judge_error"}}
    crossed = {"id": "crossed", "ts": day(3), "reference": {"a": "passed"}, "candidate": None}
    undated = comparison("undated", "last week", failed="a")
    result = backtest([*HISTORY, errored, crossed, undated])
    assert [(e["evaluation_id"], e["reason"], e["link"]) for e in result["exclusions"]] == [
        ("err/1", "no_paired_outcomes", "#/evals/err%2F1"),
        ("crossed", "no_paired_outcomes", "#/evals/crossed"),
        ("undated", "undated", "#/evals/undated"),
    ]
    assert all(exclusion["message"] for exclusion in result["exclusions"])
    assert {k: v for k, v in result.items() if k != "exclusions"} == {
        k: v for k, v in backtest(HISTORY).items() if k != "exclusions"
    }


def test_another_users_comparison_is_excluded_without_leaking_it() -> None:
    theirs = [
        comparison("secret-1", day(2), failed="c", user="rival"),
        comparison("secret-2", day(19), failed="c", config={"user": "rival"}),
    ]
    mine = [{**row, "user": "me"} for row in HISTORY]
    result = backtest([*mine, *theirs], viewer_user="me")
    assert [(e["evaluation_id"], e["reason"], e["link"]) for e in result["exclusions"]] == [
        (None, "restricted", None)
    ] * 2
    assert "secret" not in json.dumps(result)
    assert "rival" not in json.dumps(result)
    assert result["selection"] == backtest(HISTORY)["selection"]
    # Without a viewer (local history) nothing is restricted.
    assert backtest([*mine, *theirs])["exclusions"] == []


def test_the_result_is_a_labelled_json_estimate_and_the_inputs_are_untouched() -> None:
    dated = [{**row, "ts": datetime.fromisoformat(row["ts"])} for row in HISTORY]
    before = deepcopy((dated, CASES))
    result = backtest(dated, split_at=datetime(2026, 11, 15, tzinfo=UTC), pinned_ids=iter("b"))
    assert (dated, CASES) == before
    assert result["label"] == "historical estimate"
    assert result["is_estimate"] is True
    assert result["split_at"] == SPLIT
    assert json.loads(json.dumps(result)) == result
    assert result == backtest(HISTORY, pinned_ids=["b"])


# --------------------------------------------------------------------------- #
# From stored evaluations
# --------------------------------------------------------------------------- #


def stored(evaluation_id: str, ts: str, arm: str, failed: str = "", **kwargs: Any) -> dict:
    """A stored evaluation of cases ``refund`` and ``hours``, two answered runs each."""
    kwargs.setdefault(
        "result_cases",
        [
            {
                "id": case_id,
                "status": "failed" if case_id == failed else "passed",
                "run_ids": [f"{evaluation_id}-{case_id}-{repeat}" for repeat in (1, 2)],
                "category": "judged",
            }
            for case_id in ("refund", "hours")
        ],
    )
    return evaluation(evaluation_id, ts=ts, arm=arm, **kwargs)


STORED = [
    stored("ref-1", day(1), "reference"),
    stored("cand-1", day(2), "candidate", failed="refund"),
    stored("ref-2", day(16), "reference"),
    stored("cand-2", day(17), "candidate", failed="refund"),
    stored("cand-3", day(18), "candidate", failed="hours"),
]


def history_backtest(evaluations: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
    return backtest_history(
        evaluations,
        **{
            "suite_name": "support",
            "reference_arm": "reference",
            "candidate_arm": "candidate",
            "split_at": SPLIT,
            "run_metrics": lambda run_id: None,
            **overrides,
        },
    )


def test_each_candidate_evaluation_is_one_comparison_with_the_reference_of_its_time() -> None:
    result = history_backtest(list(reversed(STORED)))
    assert result["training"]["comparison_ids"] == ["cand-1"]
    assert result["heldout"]["comparison_ids"] == ["cand-2", "cand-3"]
    assert result["selection"]["selected_ids"] == ["refund"]
    assert [
        (row["evaluation_id"], row["reference_evaluation_id"], row["detected_by"])
        for row in result["heldout_results"]["regressions"]
    ] == [("cand-2", "ref-2", ["refund"]), ("cand-3", "ref-2", [])]
    assert (result["reference_arm"], result["candidate_arm"]) == ("reference", "candidate")
    assert result["suite_name"] == "support"


def test_a_reference_from_the_same_moment_is_the_one_compared() -> None:
    same_moment = [
        stored("ref-1", day(1), "reference"),
        stored("cand-1", day(2), "candidate"),
        stored("ref-2", day(16), "reference"),
        stored("cand-2", day(16), "candidate", failed="refund"),
    ]
    (regression,) = history_backtest(same_moment)["heldout_results"]["regressions"]
    assert regression["reference_evaluation_id"] == "ref-2"


def test_nothing_recorded_after_the_split_reaches_the_selection() -> None:
    """Outcomes, the judge's categories and the runs' cost may all differ after it."""

    def run_metrics(price: float) -> Any:
        return lambda run_id: {
            "cost_usd": 0.01 if run_id.startswith("cand-1") else price,
            "latency_ms": 100,
        }

    rewritten = [
        row
        if row["ts"] < SPLIT
        else {
            **row,
            "result": {
                "cases": [
                    {**case, "status": "passed", "category": "relabelled"}
                    for case in row["result"]["cases"]
                ]
            },
        }
        for row in STORED
    ]
    limits = {"max_cost_usd": 0.1, "required_tags": ["judged"]}
    before = history_backtest(STORED, run_metrics=run_metrics(0.01), **limits)
    after = history_backtest(rewritten, run_metrics=run_metrics(9.0), **limits)
    assert before["selection"]["selected_ids"] == ["refund"]
    assert after["selection"] == before["selection"]
    assert after["heldout_results"] != before["heldout_results"]


def test_a_comparison_is_dated_when_both_its_outcomes_were_known() -> None:
    """The first candidate ran before the split, but had no reference until after it."""
    result = history_backtest(
        [
            stored("cand-0", day(14), "candidate", failed="refund"),
            stored("ref-1", day(16), "reference"),
        ]
    )
    assert result["training"]["count"] == 0
    assert result["heldout"]["comparison_ids"] == ["cand-0"]
    assert result["heldout"]["from"] == day(16)


def test_a_reference_run_shared_across_the_split_is_reported_as_seen() -> None:
    result = history_backtest([row for row in STORED if row["id"] != "ref-2"])
    assert result["feasible"] is False
    (reason,) = result["reasons"]
    assert reason["code"] == "insufficient_history"
    assert "Run the reference arm again" in reason["message"]
    assert [(e["evaluation_id"], e["reason"]) for e in result["exclusions"]] == [
        ("cand-2", "reference_in_training"),
        ("cand-3", "reference_in_training"),
    ]


def test_cost_and_runtime_come_from_the_latest_training_runs_alone() -> None:
    read: list[str] = []

    def run_metrics(run_id: str) -> dict[str, Any] | None:
        read.append(run_id)
        evaluation_id, case_id, _ = run_id.rsplit("-", 2)
        if case_id == "hours":  # An unpriced model, on a provider that reports no latency.
            return {"cost_usd": None, "latency_ms": 0}
        if evaluation_id == "cand-4":
            return None  # The run was deleted from history.
        return {"cost_usd": 0.01 * int(evaluation_id[-1]), "latency_ms": 1500}

    dropped = {"id": "dropped", "status": "passed", "run_ids": ["cand-4-dropped-1"]}
    training = [
        row
        for number in range(1, 5)
        for row in (
            stored(f"ref-{number}", day(number), "reference"),
            stored(f"cand-{number}", day(number), "candidate", failed="refund"),
        )
    ]
    training[-1]["result"]["cases"].insert(0, dropped)
    heldout = [
        stored("ref-9", day(16), "reference"),
        stored("cand-9", day(17), "candidate", failed="refund", suite={"repeats": 5}),
    ]
    result = history_backtest([*training, *heldout], run_metrics=run_metrics, pinned_ids=["hours"])

    assert {run_id.rsplit("-", 2)[0] for run_id in read} == {"cand-2", "cand-3", "cand-4"}
    assert {run_id.rsplit("-", 2)[1] for run_id in read} == {"refund", "hours"}
    hours, refund = result["selection"]["selected"]
    # The mean of a run in cand-2 and cand-3, times the training suite's two repeats.
    assert refund["id"] == "refund"
    assert refund["cost_usd"] == pytest.approx(0.05)
    assert refund["runtime_s"] == pytest.approx(3.0)
    assert (hours["cost_usd"], hours["runtime_s"]) == (None, None)


def test_a_cases_category_is_the_tag_a_selection_can_require() -> None:
    labelled = [
        {"id": "refund", "input": "Can I get a refund?", "expected": "14 days."},
        {
            "id": "hours",
            "input": "Sunday hours?",
            "criteria": "Must say 10am.",
            "category": "authored",
        },
    ]
    # The author's label is on the suite as it is now; the judge's is from training.
    history = [*STORED[:-1], stored("cand-3", day(18), "candidate", cases=labelled)]
    result = history_backtest(history, required_tags=["authored", "judged"])
    assert {row["id"]: row["tags"] for row in result["selection"]["selected"]} == {
        "hours": ["authored"],
        "refund": ["judged"],
    }
    uncovered = history_backtest(STORED, required_tags=["authored"])
    assert [reason["code"] for reason in uncovered["reasons"]] == ["uncoverable_tag"]


def test_exclusions_cover_these_arms_history_and_nothing_else() -> None:
    changed = [{"id": "refund", "input": "A different question?"}]
    unfinished = stored("cand-running", day(13), "candidate")
    unfinished["status"] = "running"
    no_verdict = [{"id": "refund", "status": "error", "run_ids": []}]
    history = [
        *STORED,
        unfinished,
        stored("cand-old", day(3), "candidate", cases=changed),
        stored("other-arm-old", day(3), "other", cases=changed),
        stored("other-suite", day(4), "candidate", suite={"name": "billing"}),
        stored("too-early", "2026-10-01T00:00:00+00:00", "candidate"),
        stored("too-late", day(28), "candidate"),
        stored("secret", day(5), "candidate", user="rival"),
        stored("cand-error", day(19), "candidate", result_cases=no_verdict),
    ]
    window = {"since": datetime(2026, 11, 1, tzinfo=UTC), "until": datetime(2026, 11, 20)}
    result = history_backtest(history, **window, viewer_user="me")
    assert {(e["evaluation_id"], e["reason"], e["link"]) for e in result["exclusions"]} == {
        ("cand-running", "incomplete", "#/evals/cand-running"),
        ("cand-old", "incompatible_case_definition", "#/evals/cand-old"),
        (None, "restricted", None),
        ("cand-error", "no_paired_outcomes", "#/evals/cand-error"),
    }
    assert all(exclusion["message"] for exclusion in result["exclusions"])
    assert result["window"] == {"since": day(1), "until": day(20)}


def test_arms_that_cannot_be_paired_are_refused_as_in_the_preview() -> None:
    with pytest.raises(OptimizeHistoryError) as unknown:
        history_backtest(STORED, candidate_arm="nope")
    assert unknown.value.code == "optimize_unknown_arm"


# --------------------------------------------------------------------------- #
# GET /evaluations/optimize-backtest
# --------------------------------------------------------------------------- #

URL = "/api/v1/evaluations/optimize-backtest"
PARAMS = {
    "suite_name": "support",
    "reference_arm": "reference",
    "candidate_arm": "candidate",
    "split_at": SPLIT,
}


@pytest.fixture
def repo(tmp_path) -> HistoryRepo:
    db.init_db(str(tmp_path / "backtest-api.db"))
    return get_history_repo(Settings(_env_file=None))


@pytest.fixture
def application(repo) -> FastAPI:
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(runs.router, prefix="/api/v1")
    return application


@pytest.fixture
async def client(application) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


def save(repo: HistoryRepo, evaluations: list[dict[str, Any]], **metrics: Any) -> None:
    """Store the evaluations, and every run they name with ``metrics``."""
    for row in evaluations:
        repo.create_evaluation(
            id=row["id"],
            ts=datetime.fromisoformat(row["ts"]),
            kind="suite",
            run_ids=[],
            config=row["config"],
            status=row["status"],
            result=row["result"],
        )
        for case in row["result"]["cases"]:
            for run_id in case["run_ids"]:
                repo.create_run(
                    id=run_id,
                    model_id="model-a",
                    system_prompt="",
                    user_prompt="",
                    status="completed",
                    metrics=metrics,
                )


async def test_the_route_backtests_stored_history(client, repo) -> None:
    save(repo, STORED, cost_usd=0.02, latency_ms=2500)
    response = await client.get(URL, params={**PARAMS, "max_cases": 1, "max_cost_usd": 1})
    assert response.status_code == 200
    body = response.json()
    assert body["split_at"] == SPLIT
    assert body["training"]["comparison_ids"] == ["cand-1"]
    (selected,) = body["selection"]["selected"]
    assert (selected["id"], selected["cost_usd"], selected["runtime_s"]) == ("refund", 0.04, 5.0)
    assert body["heldout_results"]["detection_rate"] == 0.5
    assert body["heldout_results"]["missed_links"] == [
        {"evaluation_id": "cand-3", "link": "#/evals/cand-3"}
    ]
    assert body["constraints"]["max_cases"] == 1
    assert body["label"] == "historical estimate"
    assert body["truncated"] is False


async def test_the_route_takes_pins_and_tags_and_survives_deleted_runs(client, repo) -> None:
    save(repo, STORED, cost_usd=0.02)
    repo.delete_run("cand-1-hours-1")
    repo.delete_run("cand-1-hours-2")
    params = [*PARAMS.items(), ("pinned_ids", "hours"), ("pinned_ids", "refund")]
    body = (await client.get(URL, params=[*params, ("required_tags", "judged")])).json()
    assert body["constraints"]["pinned_ids"] == ["hours", "refund"]
    assert body["constraints"]["required_tags"] == ["judged"]
    assert [row["cost_usd"] for row in body["selection"]["selected"]] == [None, 0.04]


async def test_too_short_a_history_is_an_answer_not_an_error(client, repo) -> None:
    save(repo, STORED)
    response = await client.get(URL, params={**PARAMS, "split_at": day(30)})
    assert response.status_code == 200
    assert response.json()["feasible"] is False
    assert response.json()["reasons"][0]["code"] == "insufficient_history"


@pytest.mark.parametrize(
    ("override", "status", "code"),
    [
        ({"split_at": "soon"}, 422, "validation_error"),
        ({"max_cases": 0}, 422, "validation_error"),
        ({"max_cost_usd": "nan"}, 422, "validation_error"),
        ({"max_runtime_s": "inf"}, 422, "validation_error"),
        ({"candidate_arm": "reference"}, 400, "optimize_same_arm"),
        ({"candidate_arm": "nope"}, 400, "optimize_unknown_arm"),
    ],
)
async def test_a_request_that_cannot_be_answered_says_why(
    client, repo, override: dict[str, Any], status: int, code: str
) -> None:
    save(repo, STORED)
    response = await client.get(URL, params={**PARAMS, **override})
    assert response.status_code == status
    assert response.json()["error"]["code"] == code


async def test_the_route_hides_other_users_history(application, client, repo) -> None:
    save(repo, [*STORED, stored("secret", day(5), "candidate", failed="hours", user="rival")])
    application.dependency_overrides[runs.get_claims] = lambda: {"sub": "me"}
    response = await client.get(URL, params=PARAMS)
    assert response.json()["selection"]["selected_ids"] == ["refund"]
    assert [e["reason"] for e in response.json()["exclusions"]] == ["restricted"]
    assert "secret" not in response.text and "rival" not in response.text


async def test_the_cloud_lane_reads_its_own_evaluations_and_runs(application, client) -> None:
    table = FakeTable()
    save(DynamoHistoryRepo(table), STORED, cost_usd=0.03, latency_ms=1000)
    application.dependency_overrides[runs.get_eval_table] = lambda: EvalTable(table)
    body = (await client.get(URL, params={**PARAMS, "execution": "cloud"})).json()
    assert body["training"]["comparison_ids"] == ["cand-1"]
    assert body["selection"]["totals"]["cost_usd"] == pytest.approx(0.06)
    assert body["heldout_results"]["detected"] == 1


@pytest.mark.parametrize("path", [URL, "/api/v1/evaluations/optimize-history"])
async def test_history_cut_short_says_so(client, repo, monkeypatch, path: str) -> None:
    older = [
        stored(
            f"{arm}-{index}",
            (datetime.fromisoformat(day(1)) - timedelta(days=index)).isoformat(),
            arm,
        )
        for index in range(2)
        for arm in ("reference", "candidate")
    ]
    save(repo, [*STORED, *older])
    assert (await client.get(path, params=PARAMS)).json()["truncated"] is False
    # One page holds more than the limit: the rest of it is dropped, and reported.
    monkeypatch.setattr(runs, "MAX_OPTIMIZE_HISTORY", len(STORED))
    assert (await client.get(path, params=PARAMS)).json()["truncated"] is True
