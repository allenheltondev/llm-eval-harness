"""Per-case reliability, overlap and cost for suite optimization (#116)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.config import Settings
from nimbus.errors import register_exception_handlers
from nimbus.evals import optimize_history
from nimbus.evals import optimize_reliability as rel
from nimbus.evals.optimize_reliability import (
    MAX_COMPARISONS,
    ReliabilityError,
    comparisons_from_history,
    redact,
    summarize_case_reliability,
)
from nimbus.routers import runs
from nimbus.store import db
from nimbus.store.repo import get_history_repo, get_repo
from tests.test_optimize_history import evaluation

CASES = [{"id": "a"}, {"id": "b"}, {"id": "c"}]


def comparison(
    comparison_id: str,
    reference: dict[str, str],
    candidate: dict[str, str],
    *,
    ts: str = "2026-12-01T00:00:00+00:00",
    **extra: Any,
) -> dict[str, Any]:
    return {
        "id": comparison_id,
        "ts": ts,
        "reference": reference,
        "candidate": candidate,
        **extra,
    }


def summarize(comparisons: list[dict[str, Any]], cases=CASES, **kwargs: Any) -> dict[str, Any]:
    return summarize_case_reliability(comparisons, cases=cases, **kwargs)


def row(summary: dict[str, Any], case_id: str) -> dict[str, Any]:
    return next(case for case in summary["cases"] if case["id"] == case_id)


def pair(summary: dict[str, Any], left: str, right: str) -> dict[str, Any]:
    return next(p for p in summary["overlap"] if (p["left"], p["right"]) == (left, right))


def test_regression_is_a_reference_pass_with_a_candidate_failure() -> None:
    summary = summarize(
        [
            comparison(
                "c1",
                {"a": "passed", "b": "passed", "c": "passed"},
                {"a": "failed", "b": "failed", "c": "passed"},
            ),
            comparison(
                "c2",
                {"a": "passed", "b": "passed", "c": "passed"},
                {"a": "failed", "b": "passed", "c": "passed"},
            ),
        ]
    )
    # Both cases catch c1, so it is one detection for the totals, not two.
    assert summary["totals"]["regressions"] == 2
    a, b = row(summary, "a"), row(summary, "b")
    assert a["regressions"] == {
        "caught": 2,
        "unique": 1,
        "comparison_ids": ["c1", "c2"],
        "unique_comparison_ids": ["c2"],
    }
    assert b["regressions"]["caught"] == 1
    assert b["regressions"]["unique"] == 0
    assert b["regressions"]["unique_comparison_ids"] == []
    # A failure that was already failing in the reference is not a regression.
    c = row(summary, "c")
    assert c["regressions"]["caught"] == 0


def test_error_and_missing_outcomes_are_never_failures() -> None:
    summary = summarize(
        [
            comparison("c1", {"a": "passed", "b": "error"}, {"a": "error", "b": "judge_error"}),
            comparison("c2", {"a": "passed"}, {}),
        ]
    )
    a = row(summary, "a")
    assert a["regressions"]["caught"] == 0
    assert a["pass_rate"]["candidate"] == {"passed": 0, "denominator": 0, "rate": None}
    assert a["pass_rate"]["reference"] == {"passed": 2, "denominator": 2, "rate": 1.0}
    assert a["arm_difference"] is None
    assert a["evidence"]["errors"] == 1
    # c2 has no candidate record for a: one missing slot, and c1 has none.
    assert a["evidence"]["missing"] == 1
    assert a["evidence"]["paired"] == 0
    assert summary["totals"]["regressions"] == 0


def test_an_unknown_outcome_is_an_error_not_a_verdict() -> None:
    summary = summarize([comparison("c1", {"a": "passed"}, {"a": "maybe"})])
    a = row(summary, "a")
    assert a["evidence"]["errors"] == 1
    assert a["regressions"]["caught"] == 0


def test_pass_rates_and_arm_difference_carry_their_denominators() -> None:
    summary = summarize(
        [
            comparison("c1", {"a": "passed"}, {"a": "passed"}),
            comparison("c2", {"a": "passed"}, {"a": "failed"}),
            comparison("c3", {"a": "passed"}, {"a": "passed"}),
            comparison("c4", {"a": "failed"}, {"a": "passed"}),
        ]
    )
    a = row(summary, "a")
    assert a["pass_rate"]["reference"] == {"passed": 3, "denominator": 4, "rate": 0.75}
    assert a["pass_rate"]["candidate"] == {"passed": 3, "denominator": 4, "rate": 0.75}
    assert a["arm_difference"] == 0.0
    assert a["evidence"] == {
        "comparisons": 4,
        "paired": 4,
        "reference": 4,
        "candidate": 4,
        "errors": 0,
        "missing": 0,
        "low_evidence": False,
    }


def test_overlap_is_only_on_shared_paired_observations() -> None:
    summary = summarize(
        [
            # Only a and b are paired here, and both catch the regression.
            comparison(
                "c1",
                {"a": "passed", "b": "passed", "c": "missing"},
                {"a": "failed", "b": "failed"},
            ),
            # a catches, b does not; both paired.
            comparison(
                "c2",
                {"a": "passed", "b": "passed", "c": "passed"},
                {"a": "failed", "b": "passed", "c": "passed"},
            ),
            # b catches, but a is not paired here, so it is not shared.
            comparison(
                "c3",
                {"a": "passed", "b": "passed"},
                {"a": "error", "b": "failed"},
            ),
        ]
    )
    ab = pair(summary, "a", "b")
    assert ab == {
        "left": "a",
        "right": "b",
        "shared_denominator": 2,
        "both_caught": 1,
        "only_left": 1,
        "only_right": 0,
        "jaccard": 0.5,
    }
    # a and c share one paired observation (c2) where neither catches.
    ac = pair(summary, "a", "c")
    assert ac["shared_denominator"] == 1
    assert ac["both_caught"] == 0 and ac["only_left"] == 1 and ac["only_right"] == 0
    assert ac["jaccard"] == pytest.approx(0.0)


def test_identical_cases_overlap_completely() -> None:
    same = [
        comparison(
            f"c{k}",
            {"a": "passed", "b": "passed"},
            {"a": "failed", "b": "failed"},
        )
        for k in range(3)
    ]
    summary = summarize(same, cases=[{"id": "a"}, {"id": "b"}])
    ab = pair(summary, "a", "b")
    assert ab["both_caught"] == 3
    assert ab["only_left"] == 0 and ab["only_right"] == 0
    assert ab["jaccard"] == 1.0
    assert summary["totals"]["regressions"] == 3


def test_zero_regressions_leave_nothing_to_overlap() -> None:
    summary = summarize(
        [
            comparison("c1", {"a": "passed", "b": "failed"}, {"a": "passed", "b": "failed"}),
            comparison("c2", {"a": "failed", "b": "passed"}, {"a": "failed", "b": "passed"}),
        ]
    )
    assert summary["totals"] == {"cases": 3, "comparisons": 2, "excluded": 0, "regressions": 0}
    for case in summary["cases"]:
        assert case["regressions"] == {
            "caught": 0,
            "unique": 0,
            "comparison_ids": [],
            "unique_comparison_ids": [],
        }
    for overlap in summary["overlap"]:
        assert overlap["both_caught"] == 0
        assert overlap["jaccard"] is None
    assert pair(summary, "a", "b")["shared_denominator"] == 2


def test_missing_usage_is_missing_never_free() -> None:
    summary = summarize(
        [
            comparison("c1", {"a": "passed"}, {"a": "passed"}),
            comparison(
                "c2",
                {"a": "passed"},
                {"a": "passed"},
                usage={"a": {"cost_usd": 0.02, "duration_s": 1.5}},
            ),
            comparison(
                "c3",
                {"a": "passed"},
                {"a": "passed"},
                usage={"a": {"cost_usd": True, "duration_s": None}},
            ),
        ]
    )
    a = row(summary, "a")
    assert a["cost"] == {"total": 0.02, "mean": 0.02, "denominator": 1, "missing": 2}
    assert a["duration"] == {"total": 1.5, "mean": 1.5, "denominator": 1, "missing": 2}
    assert a["cost"]["total"] != 0.0


def test_no_usage_at_all_gives_none_not_zero() -> None:
    summary = summarize([comparison("c1", {"a": "passed"}, {"a": "passed"})])
    a = row(summary, "a")
    assert a["cost"] == {"total": None, "mean": None, "denominator": 0, "missing": 1}
    assert a["duration"] == {"total": None, "mean": None, "denominator": 0, "missing": 1}


def test_sparse_evidence_is_flagged_below_three_paired() -> None:
    sparse = summarize(
        [comparison(f"c{k}", {"a": "passed"}, {"a": "passed"}) for k in range(2)],
        cases=[{"id": "a"}],
    )
    assert row(sparse, "a")["evidence"]["low_evidence"] is True
    enough = summarize(
        [comparison(f"c{k}", {"a": "passed"}, {"a": "passed"}) for k in range(3)],
        cases=[{"id": "a"}],
    )
    assert row(enough, "a")["evidence"]["low_evidence"] is False


def test_empty_history_is_an_empty_but_valid_summary() -> None:
    summary = summarize([])
    a = row(summary, "a")
    assert a["evidence"]["low_evidence"] is True
    assert a["pass_rate"]["candidate"]["rate"] is None
    assert summary["totals"] == {"cases": 3, "comparisons": 0, "excluded": 0, "regressions": 0}


def test_repeat_disagreement_counts_mixed_decided_repeats() -> None:
    summary = summarize(
        [
            comparison(
                "c1",
                {"a": "passed"},
                {"a": "passed"},
                repeats={
                    "a": {"reference": ["passed", "failed"], "candidate": ["passed", "passed"]}
                },
            ),
            comparison(
                "c2",
                {"a": "passed"},
                {"a": "passed"},
                repeats={"a": {"reference": ["passed", "error"], "candidate": ["failed", "error"]}},
            ),
        ],
        cases=[{"id": "a"}],
    )
    disagreement = row(summary, "a")["repeat_disagreement"]
    # c1 reference mixes; c1 candidate is consistent; c2 has one decided repeat per arm.
    assert disagreement == {"disagreements": 1, "observations": 2, "rate": 0.5}


def test_failure_patterns_group_and_never_show_secrets() -> None:
    summary = summarize(
        [
            comparison(
                "c1",
                {"a": "passed"},
                {"a": "failed"},
                failure_reasons={"a": "api_key=sk-LIVE-SECRET-VALUE-123 rejected the answer"},
            ),
            comparison(
                "c2",
                {"a": "passed"},
                {"a": "failed"},
                failure_reasons={"a": "api_key=sk-OTHER-SECRET-VALUE-999 rejected the answer"},
            ),
            comparison(
                "c3",
                {"a": "passed"},
                {"a": "failed"},
                failure_reasons={
                    "a": (
                        'Authorization: Bearer abc.def.ghi\n  wrong   date {"password": "hunter 2"}'
                    )
                },
            ),
            comparison(
                "c4",
                {"a": "passed"},
                {"a": "passed"},
                failure_reasons={"a": "this candidate passed, so it is not a failure pattern"},
            ),
        ],
        cases=[{"id": "a"}],
    )
    patterns = row(summary, "a")["failure_patterns"]
    assert patterns == [
        # An unquoted secret is redacted to the next delimiter, so the rest of the
        # sentence goes too: safer than leaving any part of a secret visible.
        {
            "pattern": "api_key=[redacted]",
            "count": 2,
            "comparison_ids": ["c1", "c2"],
        },
        {
            "pattern": 'Authorization: [redacted] wrong date {"password": [redacted]}',
            "count": 1,
            "comparison_ids": ["c3"],
        },
    ]
    dumped = json.dumps(summary)
    for secret in ("LIVE-SECRET", "OTHER-SECRET", "abc.def", "hunter"):
        assert secret not in dumped


def test_redaction_covers_common_secret_shapes() -> None:
    assert redact("token: xyz987 expired") == "token: [redacted]"
    assert redact("password=hunter2&next=/x") == "password=[redacted]&next=/x"
    assert redact("Authorization: Basic dXNlcjpwYXNz") == "Authorization: [redacted]"
    assert redact("used Bearer tok_123 here") == "used Bearer [redacted] here"
    assert redact("key AKIAABCDEFGHIJKLMNOP leaked") == "key [redacted] leaked"
    assert redact("tokens: 5 used") == "tokens: 5 used"
    assert redact("nothing to hide") == "nothing to hide"


def test_restricted_comparisons_leak_no_id_or_outcome() -> None:
    summary = summarize(
        [
            comparison("theirs", {"a": "passed"}, {"a": "failed"}, user="someone-else"),
            comparison("mine", {"a": "passed"}, {"a": "passed"}, user="me"),
            comparison("local", {"a": "passed"}, {"a": "failed"}),
        ],
        cases=[{"id": "a"}],
        viewer_user="me",
    )
    assert summary["exclusions"] == [
        {
            "evaluation_id": None,
            "reason": "restricted",
            "message": "Recorded by another user; its results are not shown.",
        }
    ]
    assert summary["totals"]["comparisons"] == 2
    assert row(summary, "a")["regressions"]["comparison_ids"] == ["local"]
    dumped = json.dumps(summary)
    assert "theirs" not in dumped and "someone-else" not in dumped


def test_no_viewer_sees_every_comparison() -> None:
    summary = summarize(
        [comparison("theirs", {"a": "passed"}, {"a": "failed"}, user="someone-else")],
        cases=[{"id": "a"}],
    )
    assert summary["exclusions"] == []
    assert row(summary, "a")["regressions"]["caught"] == 1


def test_malformed_comparisons_are_excluded_with_a_reason() -> None:
    summary = summarize(
        [
            "not a record",
            {"id": "no-reference", "candidate": {}},
            comparison("dup", {"a": "passed"}, {"a": "passed"}),
            comparison("dup", {"a": "passed"}, {"a": "failed"}),
            {"reference": {}, "candidate": {}},
            comparison("ok", {"a": "passed"}, {"a": "failed"}),
        ],
        cases=[{"id": "a"}],
    )
    assert [e["reason"] for e in summary["exclusions"]] == [
        "malformed",
        "malformed",
        "malformed",
        "malformed",
    ]
    assert summary["totals"]["comparisons"] == 2
    assert row(summary, "a")["regressions"]["comparison_ids"] == ["ok"]


def test_outcomes_for_unknown_cases_are_ignored() -> None:
    summary = summarize(
        [comparison("c1", {"a": "passed", "ghost": "passed"}, {"a": "passed", "ghost": "failed"})],
        cases=[{"id": "a"}],
    )
    assert summary["totals"]["regressions"] == 0
    assert [case["id"] for case in summary["cases"]] == ["a"]


def test_case_metadata_is_carried_through() -> None:
    summary = summarize(
        [comparison("c1", {"a": "passed"}, {"a": "passed"})],
        cases=[
            {"id": "a", "tags": ["billing", "fast"], "category": "ui", "critical": True},
            {"id": "b", "category": "api"},
            {"id": "c"},
        ],
    )
    a, b, c = (row(summary, case_id) for case_id in ("a", "b", "c"))
    assert a["tags"] == ["billing", "fast"] and a["critical"] is True and a["category"] == "ui"
    assert b["tags"] == ["api"] and b["critical"] is False
    assert c["tags"] == [] and c["category"] is None


def test_sorting_puts_missing_values_last_in_either_direction() -> None:
    comparisons = [
        comparison(
            "c1",
            {"a": "passed", "b": "passed", "c": "passed"},
            {"a": "passed", "b": "failed", "c": "passed"},
        ),
        comparison(
            "c2",
            {"a": "passed", "b": "passed", "c": "passed"},
            {"a": "passed", "b": "failed", "c": "passed"},
        ),
        comparison(
            "c3",
            {"a": "passed", "b": "passed", "c": "passed"},
            {"a": "passed", "b": "passed", "c": "passed"},
        ),
    ]
    ids = lambda s: [case["id"] for case in s["cases"]]  # noqa: E731
    assert ids(summarize(comparisons)) == ["a", "b", "c"]
    assert ids(summarize(comparisons, sort_by="id", descending=True)) == ["c", "b", "a"]
    # Candidate rates: a 1.0, b 1/3, c 1.0. Ties keep id order in both directions.
    assert ids(summarize(comparisons, sort_by="candidate_pass_rate")) == ["b", "a", "c"]
    assert ids(summarize(comparisons, sort_by="candidate_pass_rate", descending=True)) == [
        "a",
        "c",
        "b",
    ]
    assert ids(summarize(comparisons, sort_by="regressions_caught", descending=True)) == [
        "b",
        "a",
        "c",
    ]
    # No cost recorded anywhere: every cost_mean is None, so the order is id order.
    assert ids(summarize(comparisons, sort_by="cost_mean", descending=True)) == ["a", "b", "c"]
    assert summarize(comparisons, sort_by="evidence")["sort"] == {
        "by": "evidence",
        "descending": False,
    }


def test_sort_by_evidence_orders_by_paired_then_comparisons() -> None:
    comparisons = [
        comparison("c1", {"a": "passed", "b": "error"}, {"a": "passed", "b": "passed"}),
        comparison("c2", {"a": "passed", "b": "passed"}, {"a": "passed", "b": "passed"}),
    ]
    ordered = summarize(comparisons, sort_by="evidence", descending=True)
    assert [case["id"] for case in ordered["cases"]] == ["a", "b", "c"]


def test_sort_by_cost_orders_known_means_first() -> None:
    comparisons = [
        comparison(
            "c1",
            {"a": "passed", "b": "passed"},
            {"a": "passed", "b": "passed"},
            usage={"a": {"cost_usd": 0.5}, "b": {"cost_usd": 0.1}},
        ),
    ]
    ordered = summarize(
        comparisons, cases=[{"id": "a"}, {"id": "b"}, {"id": "c"}], sort_by="cost_mean"
    )
    assert [case["id"] for case in ordered["cases"]] == ["b", "a", "c"]
    ordered = summarize(
        comparisons,
        cases=[{"id": "a"}, {"id": "b"}, {"id": "c"}],
        sort_by="cost_mean",
        descending=True,
    )
    # Known means first, highest first; the missing one last.
    assert [case["id"] for case in ordered["cases"]] == ["a", "b", "c"]


def test_unknown_sort_key_is_refused() -> None:
    with pytest.raises(ReliabilityError) as caught:
        summarize([], sort_by="tags")
    assert caught.value.code == "optimize_reliability_sort_invalid"
    assert caught.value.status_code == 400


def test_duplicate_and_missing_case_ids_are_refused() -> None:
    with pytest.raises(ReliabilityError) as duplicate:
        summarize([], cases=[{"id": "a"}, {"id": "a"}])
    assert duplicate.value.code == "optimize_reliability_case_invalid"
    with pytest.raises(ReliabilityError):
        summarize([], cases=[{"tags": ["x"]}])


def test_overlap_lists_every_pair_once_and_the_output_is_json() -> None:
    summary = summarize(
        [
            comparison(
                "c1",
                {"a": "passed", "b": "passed", "c": "passed"},
                {"a": "failed", "b": "failed", "c": "passed"},
            )
        ],
    )
    assert [(p["left"], p["right"]) for p in summary["overlap"]] == [
        ("a", "b"),
        ("a", "c"),
        ("b", "c"),
    ]
    # allow_nan=False: no NaN or Infinity, and every value survives JSON.
    assert json.loads(json.dumps(summary, allow_nan=False)) == summary


def test_non_finite_and_boolean_costs_are_missing() -> None:
    summary = summarize(
        [
            comparison(
                "c1",
                {"a": "passed"},
                {"a": "passed"},
                usage={"a": {"cost_usd": float("nan"), "duration_s": "fast"}},
            ),
        ],
        cases=[{"id": "a"}],
    )
    assert row(summary, "a")["cost"]["denominator"] == 0
    assert row(summary, "a")["duration"]["denominator"] == 0


# --- from the compatible history of #115 --------------------------------------------------


def _ref_and_cand(**overrides: Any) -> list[dict[str, Any]]:
    return [
        evaluation("ref-1", ts="2026-11-01T00:00:00+00:00"),
        evaluation("cand-1", arm="candidate", **overrides),
    ]


def test_history_pairs_each_reference_with_each_candidate() -> None:
    history = optimize_history.select_compatible_history(
        [
            evaluation("ref-1", ts="2026-11-01T00:00:00+00:00"),
            evaluation("ref-2", ts="2026-11-02T00:00:00+00:00"),
            evaluation("cand-1", arm="candidate"),
            evaluation("cand-2", arm="candidate", ts="2026-11-03T00:00:00+00:00"),
        ],
        suite_name="support",
        reference_arm="reference",
        candidate_arm="candidate",
    )
    comparisons = comparisons_from_history(history)
    # Candidates are in window order (cand-2 is older), so that is the pair order.
    assert [c["id"] for c in comparisons] == [
        "ref-1 vs cand-2",
        "ref-1 vs cand-1",
        "ref-2 vs cand-2",
        "ref-2 vs cand-1",
    ]
    first = comparisons[0]
    # The stored `hours` case failed; `refund` passed.
    assert first["reference"] == {"refund": "passed", "hours": "failed"}
    assert first["candidate"] == {"refund": "passed", "hours": "failed"}
    assert first["repeats"]["refund"] == {
        "reference": ["passed", "passed"],
        "candidate": ["passed", "passed"],
    }
    # `hours` is a failure with reasoning recorded: it is the pattern for the row.
    assert first["failure_reasons"] == {}


def test_history_failure_reasons_come_from_reasoning_or_a_failed_assertion() -> None:
    cases = [
        {"id": "refund", "input": "Can I get a refund?", "expected": "14 days."},
        {"id": "hours", "input": "Sunday hours?", "criteria": "Must say 10am."},
    ]
    ref = evaluation("ref-1", cases=cases)
    result = [
        {
            "id": "refund",
            "status": "failed",
            "score": 0.2,
            "scores": [0.2],
            "repeats": [
                {
                    "run_id": "r1",
                    "ran": True,
                    "score": 0.2,
                    "assertions": [
                        {"type": "contains", "passed": False, "detail": "missing 14 days"}
                    ],
                    "assertions_passed": False,
                }
            ],
            "run_ids": ["r1"],
            "reasoning": None,
        },
        {
            "id": "hours",
            "status": "failed",
            "score": 0.3,
            "scores": [0.3],
            "repeats": [{"run_id": "r2", "ran": True, "score": 0.3}],
            "run_ids": ["r2"],
            "reasoning": "Said 9am; api_key=ZZZ-LEAK was echoed.",
        },
    ]
    cand = evaluation("cand-1", arm="candidate", cases=cases, result_cases=result)
    history = optimize_history.select_compatible_history(
        [ref, cand], suite_name="support", reference_arm="reference", candidate_arm="candidate"
    )
    (comparison_row,) = comparisons_from_history(history)
    reasons = comparison_row["failure_reasons"]
    assert reasons["refund"] == "contains failed: missing 14 days"
    assert reasons["hours"] == "Said 9am; api_key=ZZZ-LEAK was echoed."
    summary = summarize([comparison_row], cases=[{"id": "refund"}, {"id": "hours"}])
    assert "ZZZ-LEAK" not in json.dumps(summary)


def test_history_repeats_use_the_pass_threshold() -> None:
    result = [
        {
            "id": "refund",
            "status": "passed",
            "score": 0.8,
            "scores": [0.9, 0.7, None],
            "repeats": [
                {"run_id": "r1", "ran": True, "score": 0.9},
                {"run_id": "r2", "ran": True, "score": 0.6},
                {"run_id": "r3", "ran": True, "score": None},
                {"run_id": None, "ran": False, "score": 0.0},
            ],
            "run_ids": ["r1", "r2", "r3"],
        },
    ]
    history = optimize_history.select_compatible_history(
        [
            evaluation("ref-1", result_cases=result),
            evaluation("cand-1", arm="candidate", result_cases=result),
        ],
        suite_name="support",
        reference_arm="reference",
        candidate_arm="candidate",
    )
    (comparison_row,) = comparisons_from_history(history)
    assert comparison_row["repeats"]["refund"]["reference"] == [
        "passed",
        "failed",
        "judge_error",
        "error",
    ]


def test_history_comparisons_are_capped_not_truncated() -> None:
    history: dict[str, Any] = {
        "source": {"pass_threshold": 0.7},
        "compatible": [],
        "paired": {"reference_evaluations": [], "candidate_evaluations": []},
    }
    side = int(MAX_COMPARISONS**0.5) + 1
    entries = [{"evaluation_id": f"r{k}", "cases": [], "ts": ""} for k in range(side)]
    history["compatible"] = entries + [
        {"evaluation_id": f"c{k}", "cases": [], "ts": ""} for k in range(side)
    ]
    history["paired"] = {
        "reference_evaluations": [f"r{k}" for k in range(side)],
        "candidate_evaluations": [f"c{k}" for k in range(side)],
    }
    with pytest.raises(ReliabilityError) as too_big:
        comparisons_from_history(history)
    assert too_big.value.code == "optimize_reliability_too_large"


def test_no_paired_history_gives_no_comparisons() -> None:
    assert comparisons_from_history({"compatible": []}) == []


def test_case_metadata_keeps_only_real_cases() -> None:
    metadata = rel.case_metadata(
        [
            {"id": "a", "category": "ui", "critical": True, "input": "x"},
            {"input": "no id"},
            "not a case",
        ]
    )
    assert metadata == [{"id": "a", "category": "ui", "critical": True}]


# --- route ---------------------------------------------------------------------------------


@pytest.fixture
def initialized_db(tmp_path):
    return db.init_db(str(tmp_path / "reliability-api.db"))


@pytest.fixture
async def client(initialized_db) -> AsyncIterator[httpx.AsyncClient]:
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(runs.router, prefix="/api/v1")
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


async def _store_pair() -> None:
    repo = get_history_repo(Settings(_env_file=None))
    for arm in ("reference", "candidate"):
        stored = evaluation(f"stored-{arm}", arm=arm)
        record = repo.create_evaluation(
            kind="suite", run_ids=[], config=stored["config"], status="pending"
        )
        repo.update_evaluation(record.id, status="completed", result=stored["result"])


async def test_optimize_reliability_route(client: httpx.AsyncClient) -> None:
    await _store_pair()
    response = await client.get(
        "/api/v1/evaluations/optimize-reliability",
        params={
            "suite_name": "support",
            "reference_arm": "reference",
            "candidate_arm": "candidate",
            "sort_by": "candidate_pass_rate",
            "descending": "true",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["source"]["suite_name"] == "support"
    assert body["reference_arm"] == "reference" and body["candidate_arm"] == "candidate"
    assert body["truncated"] is False
    assert body["totals"]["comparisons"] == 1
    # Descending by candidate pass rate: refund passed (1.0), hours failed (0.0).
    assert [case["id"] for case in body["cases"]] == ["refund", "hours"]
    refund = next(case for case in body["cases"] if case["id"] == "refund")
    assert refund["pass_rate"]["candidate"] == {"passed": 1, "denominator": 1, "rate": 1.0}
    assert refund["cost"]["missing"] == 1 and refund["cost"]["total"] is None
    assert body["sort"] == {"by": "candidate_pass_rate", "descending": True}


async def test_optimize_reliability_route_refuses_an_unknown_sort(
    client: httpx.AsyncClient,
) -> None:
    await _store_pair()
    response = await client.get(
        "/api/v1/evaluations/optimize-reliability",
        params={
            "suite_name": "support",
            "reference_arm": "reference",
            "candidate_arm": "candidate",
            "sort_by": "tags",
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "optimize_reliability_sort_invalid"


async def test_optimize_reliability_route_needs_both_arms(client: httpx.AsyncClient) -> None:
    response = await client.get(
        "/api/v1/evaluations/optimize-reliability",
        params={"suite_name": "support", "reference_arm": "reference"},
    )
    assert response.status_code == 422


def test_a_long_failure_reason_is_cut_to_a_pattern_length() -> None:
    reason = "wrong answer " * 40
    pattern = rel.failure_pattern(reason)
    assert len(pattern) == rel.MAX_PATTERN_CHARS
    assert pattern.endswith("…")
    assert rel.failure_pattern(" \n ") == ""


def test_timestamps_may_be_datetimes() -> None:
    later = datetime(2026, 12, 2, tzinfo=UTC)
    earlier = datetime(2026, 12, 1, tzinfo=UTC)
    summary = summarize(
        [
            comparison("late", {"a": "passed"}, {"a": "failed"}, ts=later),
            comparison("early", {"a": "passed"}, {"a": "failed"}, ts=earlier),
        ],
        cases=[{"id": "a"}],
    )
    assert row(summary, "a")["regressions"]["comparison_ids"] == ["early", "late"]


def test_a_repeat_that_is_not_a_record_is_an_error() -> None:
    assert rel._repeat_outcomes({"repeats": ["not a record"]}, 0.7) == ["error"]


@pytest.fixture
def cloud_table(monkeypatch):
    seen: list[tuple] = []

    def fake_list(table, *, kind, cursor, limit):
        seen.append((table, kind, cursor, limit))
        return SimpleNamespace(items=[], next_cursor=None)

    monkeypatch.setattr(runs.evals_cloud, "list_evaluations", fake_list)
    monkeypatch.setattr(runs.evals_cloud, "require_table", lambda table: "cloud-table")
    return seen


async def test_the_cloud_lane_reads_the_cloud_table(
    client: httpx.AsyncClient, cloud_table: list[tuple]
) -> None:
    response = await client.get(
        "/api/v1/evaluations/optimize-reliability",
        params={
            "suite_name": "support",
            "reference_arm": "reference",
            "candidate_arm": "candidate",
            "execution": "cloud",
        },
    )
    # Nothing stored in the cloud table: no compatible arm, so the request is refused.
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "optimize_unknown_arm"
    assert cloud_table == [("cloud-table", "suite", None, 100)]


async def test_a_history_with_more_pages_says_it_was_truncated() -> None:
    class Pages:
        def __init__(self) -> None:
            self.calls: list[str | None] = []

        def list_evaluations(self, *, kind, cursor, limit):
            self.calls.append(cursor)
            if cursor is None:
                return [
                    evaluation("ref-1", arm="reference"),
                    evaluation("cand-1", arm="candidate"),
                ], "more"
            raise AssertionError("the read stops once the cap is reached")

    pages = Pages()
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(runs.router, prefix="/api/v1")
    application.dependency_overrides[get_repo] = lambda: pages
    transport = httpx.ASGITransport(app=application)
    cap = runs.MAX_OPTIMIZE_HISTORY
    runs.MAX_OPTIMIZE_HISTORY = 2
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.get(
                "/api/v1/evaluations/optimize-reliability",
                params={
                    "suite_name": "support",
                    "reference_arm": "reference",
                    "candidate_arm": "candidate",
                },
            )
    finally:
        runs.MAX_OPTIMIZE_HISTORY = cap
    assert response.status_code == 200
    assert response.json()["truncated"] is True
    assert pages.calls == [None]
