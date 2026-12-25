"""Per-case reliability for suite optimization (#116)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from nimbus.evals.optimize_reliability import (
    OptimizeReliabilityError,
    redact,
    summarize_case_reliability,
)

CASES = [
    {"id": "refund", "tags": ["billing"], "critical": True, "category": "policy"},
    {"id": "hours", "tags": ["support"]},
]


def comparison(
    comparison_id: str,
    *,
    ts: str = "2026-12-01T00:00:00+00:00",
    reference: dict[str, Any] | None = None,
    candidate: dict[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "id": comparison_id,
        "ts": ts,
        "reference": reference if reference is not None else {},
        "candidate": candidate if candidate is not None else {},
        **extra,
    }


def case_row(result: dict[str, Any], case_id: str) -> dict[str, Any]:
    return next(row for row in result["cases"] if row["id"] == case_id)


def pair(result: dict[str, Any], left: str, right: str) -> dict[str, Any]:
    return next(p for p in result["overlap"] if (p["left"], p["right"]) == (left, right))


def test_regression_is_counted_once_per_comparison_and_unique_is_per_case():
    comparisons = [
        # Both cases regress in c1: one comparison, two per-case detections, neither unique.
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "failed"},
        ),
        # Only refund regresses in c2: unique to refund.
        comparison(
            "c2",
            ts="2026-12-02T00:00:00+00:00",
            reference={"refund": "passed", "hours": "failed"},
            candidate={"refund": "failed", "hours": "failed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)

    refund = case_row(result, "refund")
    hours = case_row(result, "hours")
    assert refund["regressions"] == {
        "caught": 2,
        "unique": 1,
        "comparison_ids": ["c1", "c2"],
        "unique_comparison_ids": ["c2"],
    }
    assert hours["regressions"] == {
        "caught": 1,
        "unique": 0,
        "comparison_ids": ["c1"],
        "unique_comparison_ids": [],
    }
    assert result["totals"]["regressions"] == 2


def test_regression_needs_reference_pass_and_candidate_fail():
    comparisons = [
        comparison("c1", reference={"refund": "failed"}, candidate={"refund": "failed"}),
        comparison("c2", reference={"refund": "passed"}, candidate={"refund": "error"}),
        comparison("c3", reference={"refund": "passed"}, candidate={"refund": "judge_error"}),
        comparison("c4", reference={"refund": "passed"}, candidate={}),
        comparison("c5", reference={"refund": "passed"}, candidate={"refund": "passed"}),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)

    assert case_row(result, "refund")["regressions"]["caught"] == 0
    assert result["totals"]["regressions"] == 0


def test_pass_rates_use_verdicts_only_and_errors_and_missing_are_counted_apart():
    comparisons = [
        comparison("c1", reference={"refund": "passed"}, candidate={"refund": "passed"}),
        comparison("c2", reference={"refund": "failed"}, candidate={"refund": "error"}),
        comparison("c3", reference={"refund": "passed"}, candidate={}),
        comparison("c4", reference={"refund": "judge_error"}, candidate={"refund": "failed"}),
    ]
    row = case_row(summarize_case_reliability(comparisons, cases=CASES), "refund")

    assert row["pass_rate"]["reference"] == {"passed": 2, "denominator": 3, "rate": 2 / 3}
    assert row["pass_rate"]["candidate"] == {"passed": 1, "denominator": 2, "rate": 0.5}
    assert row["arm_difference"] == pytest.approx(0.5 - 2 / 3)
    assert row["evidence"] == {
        "comparisons": 4,
        "paired": 1,
        "reference": 3,
        "candidate": 2,
        "errors": 2,
        "missing": 1,
        "low_evidence": True,
    }


def test_identical_cases_overlap_fully_on_shared_observations():
    comparisons = [
        comparison(
            f"c{n}",
            ts=f"2026-12-0{n}T00:00:00+00:00",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "failed"},
        )
        for n in (1, 2)
    ] + [
        comparison(
            "c3",
            ts="2026-12-03T00:00:00+00:00",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "passed", "hours": "passed"},
        )
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)

    overlap = pair(result, "hours", "refund")
    assert overlap == {
        "left": "hours",
        "right": "refund",
        "shared_denominator": 3,
        "both_caught": 2,
        "only_left": 0,
        "only_right": 0,
        "jaccard": 1.0,
    }


def test_overlap_counts_only_comparisons_where_both_cases_are_paired():
    comparisons = [
        # Shared and both caught.
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "failed"},
        ),
        # Only refund caught.
        comparison(
            "c2",
            ts="2026-12-02T00:00:00+00:00",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "passed"},
        ),
        # Not shared: hours has no candidate result, so it is not in the denominator.
        comparison(
            "c3",
            ts="2026-12-03T00:00:00+00:00",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed"},
        ),
        # Only hours caught.
        comparison(
            "c4",
            ts="2026-12-04T00:00:00+00:00",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "passed", "hours": "failed"},
        ),
    ]
    overlap = pair(summarize_case_reliability(comparisons, cases=CASES), "hours", "refund")

    assert overlap["shared_denominator"] == 3
    assert overlap["both_caught"] == 1
    assert overlap["only_left"] == 1  # hours
    assert overlap["only_right"] == 1  # refund
    assert overlap["jaccard"] == pytest.approx(1 / 3)


def test_zero_regressions_yield_zero_counts_and_no_jaccard():
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "failed"},
            candidate={"refund": "passed", "hours": "failed"},
        ),
        comparison(
            "c2",
            ts="2026-12-02T00:00:00+00:00",
            reference={"refund": "failed", "hours": "passed"},
            candidate={"refund": "passed", "hours": "passed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)

    assert result["totals"]["regressions"] == 0
    for row in result["cases"]:
        assert row["regressions"]["caught"] == 0
        assert row["regressions"]["unique"] == 0
        assert row["regressions"]["comparison_ids"] == []
    overlap = pair(result, "hours", "refund")
    assert overlap["shared_denominator"] == 2
    assert overlap["both_caught"] == 0
    assert overlap["jaccard"] is None


def test_missing_usage_is_missing_never_free():
    comparisons = [
        comparison("c1", usage={"refund": {"cost_usd": 0.02, "duration_s": 3.0}}),
        comparison("c2", ts="2026-12-02T00:00:00+00:00"),  # no usage at all
        comparison(
            "c3",
            ts="2026-12-03T00:00:00+00:00",
            usage={"refund": {"cost_usd": 0.04}},  # cost known, duration not
        ),
    ]
    row = case_row(summarize_case_reliability(comparisons, cases=CASES), "refund")

    assert row["cost"] == {
        "total": pytest.approx(0.06),
        "mean": pytest.approx(0.03),
        "denominator": 2,
        "missing": 1,
    }
    assert row["duration"] == {"total": 3.0, "mean": 3.0, "denominator": 1, "missing": 2}


def test_case_with_no_usage_at_all_has_no_cost_total():
    comparisons = [comparison("c1", reference={"hours": "passed"}, candidate={"hours": "passed"})]
    row = case_row(summarize_case_reliability(comparisons, cases=CASES), "hours")

    assert row["cost"] == {"total": None, "mean": None, "denominator": 0, "missing": 1}
    assert row["duration"] == {"total": None, "mean": None, "denominator": 0, "missing": 1}


@pytest.mark.parametrize("bad", [-1, True, "0.5", float("nan"), float("inf"), None])
def test_unusable_usage_values_are_missing(bad):
    comparisons = [comparison("c1", usage={"refund": {"cost_usd": bad, "duration_s": bad}})]
    row = case_row(summarize_case_reliability(comparisons, cases=CASES), "refund")

    assert row["cost"]["total"] is None
    assert row["cost"]["denominator"] == 0
    assert row["cost"]["missing"] == 1
    assert row["duration"]["total"] is None


def test_sparse_evidence_is_flagged_and_gives_no_rates():
    comparisons = [
        comparison("c1", reference={"refund": "passed"}, candidate={"refund": "passed"}),
        comparison(
            "c2",
            ts="2026-12-02T00:00:00+00:00",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)

    refund = case_row(result, "refund")
    assert refund["evidence"]["paired"] == 2
    assert refund["evidence"]["low_evidence"] is True

    hours = case_row(result, "hours")
    assert hours["evidence"] == {
        "comparisons": 0,
        "paired": 0,
        "reference": 0,
        "candidate": 0,
        "errors": 0,
        "missing": 4,
        "low_evidence": True,
    }
    assert hours["pass_rate"]["reference"] == {"passed": 0, "denominator": 0, "rate": None}
    assert hours["arm_difference"] is None
    assert hours["repeat_disagreement"] == {"disagreements": 0, "observations": 0, "rate": None}
    assert hours["regressions"]["caught"] == 0
    assert result["totals"]["low_evidence_cases"] == 2


def test_arm_difference_is_none_when_either_arm_has_no_verdict():
    comparisons = [comparison("c1", reference={"refund": "passed"}, candidate={"refund": "error"})]
    row = case_row(summarize_case_reliability(comparisons, cases=CASES), "refund")

    assert row["pass_rate"]["candidate"]["rate"] is None
    assert row["arm_difference"] is None


def test_repeat_disagreement_is_within_each_arm_and_needs_two_verdicts():
    comparisons = [
        comparison(
            "c1",
            repeats={
                "refund": {"reference": ["passed", "failed"], "candidate": ["passed", "passed"]}
            },
        ),
        comparison(
            "c2",
            ts="2026-12-02T00:00:00+00:00",
            repeats={
                "refund": {
                    "reference": ["passed"],  # one verdict: no observation
                    "candidate": ["failed", "error"],
                }
            },  # one verdict
        ),
    ]
    row = case_row(summarize_case_reliability(comparisons, cases=CASES), "refund")

    assert row["repeat_disagreement"] == {"disagreements": 1, "observations": 2, "rate": 0.5}


def test_failure_patterns_group_identical_reasons_and_redact_secrets():
    comparisons = [
        comparison(
            "c1",
            failure_reasons={
                "refund": "Timeout  after 30s",
                "hours": 'config {"api_key": "sk-live-abcdefghijklmnop", "password": "hunter2"}',
            },
        ),
        comparison(
            "c2",
            ts="2026-12-02T00:00:00+00:00",
            failure_reasons={
                "refund": "Timeout after 30s",
                "hours": "retry with token=ghp_secretvalue123 and AKIAABCDEFGHIJKLMNOP",
            },
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    dumped = json.dumps(result, allow_nan=False)

    for secret in (
        "sk-live-abcdefghijklmnop",
        "hunter2",
        "eyJhbGciOiJIUzI1NiJ9",
        "ghp_secretvalue123",
        "AKIAABCDEFGHIJKLMNOP",
    ):
        assert secret not in dumped

    refund = case_row(result, "refund")
    assert refund["failure_patterns"] == [
        {"pattern": "Timeout after 30s", "count": 2, "comparison_ids": ["c1", "c2"]}
    ]
    hours = case_row(result, "hours")
    assert {p["count"] for p in hours["failure_patterns"]} == {1}
    assert all("[REDACTED]" in p["pattern"] for p in hours["failure_patterns"])


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("api_key=abc123xyz", "abc123xyz"),
        ("x-api-key: k9", "k9"),
        ("Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
        ('{"token": "tok_12345"}', "tok_12345"),
        ("password='p@ss word'", "p@ss word"),
        ("session_token=abcdef", "abcdef"),
        ("sk-proj-ABCDEFGHIJKLMN", "sk-proj-ABCDEFGHIJKLMN"),
    ],
)
def test_redact_removes_secret_values(text, secret):
    redacted = redact(text)
    assert secret not in redacted
    assert "[REDACTED]" in redacted


def test_redact_leaves_ordinary_reasons_alone():
    text = "Expected 14 days; got 7 days. max_tokens=50 was fine"
    assert redact(text) == text


def test_restricted_comparisons_are_excluded_with_no_id_or_outcome_leak():
    comparisons = [
        comparison(
            "mine", user="alice", reference={"refund": "passed"}, candidate={"refund": "failed"}
        ),
        comparison(
            "theirs-secret-id",
            user="bob",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
            failure_reasons={"refund": "private reason"},
        ),
        comparison(
            "unowned",
            ts="2026-12-02T00:00:00+00:00",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES, viewer_user="alice")
    dumped = json.dumps(result)

    assert "theirs-secret-id" not in dumped
    assert "private reason" not in dumped
    assert result["exclusions"] == [
        {
            "evaluation_id": None,
            "reason": "restricted",
            "message": "Recorded by another user; its history is not shown.",
        }
    ]
    assert result["totals"]["retained"] == 2
    assert case_row(result, "refund")["regressions"]["comparison_ids"] == ["mine"]
    assert result["totals"]["regressions"] == 1


def test_without_a_viewer_nothing_is_restricted():
    comparisons = [
        comparison(
            "bob-run", user="bob", reference={"refund": "passed"}, candidate={"refund": "failed"}
        )
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)

    assert result["exclusions"] == []
    assert result["totals"]["regressions"] == 1


def test_malformed_comparisons_are_excluded_with_a_reason():
    comparisons = [
        "not a record",
        {"ts": "2026-12-01T00:00:00+00:00", "reference": {}, "candidate": {}},  # no id
        comparison("c1", reference={"refund": "passed"}, candidate={"refund": "failed"}),
        comparison("c1", reference={"refund": "passed"}, candidate={"refund": "passed"}),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)

    assert [e["reason"] for e in result["exclusions"]] == ["malformed"] * 3
    assert result["totals"]["retained"] == 1
    assert result["totals"]["regressions"] == 1


def test_unknown_case_ids_in_comparisons_are_ignored():
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed", "ghost": "passed"},
            candidate={"refund": "failed", "ghost": "failed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)

    assert [row["id"] for row in result["cases"]] == ["hours", "refund"]
    assert all(row["id"] != "ghost" for row in result["cases"])
    assert result["totals"]["regressions"] == 1


def test_empty_inputs_return_zeroed_results():
    result = summarize_case_reliability([], cases=[])

    assert result["cases"] == []
    assert result["overlap"] == []
    assert result["exclusions"] == []
    assert result["totals"] == {
        "cases": 0,
        "comparisons": 0,
        "retained": 0,
        "excluded": 0,
        "regressions": 0,
        "low_evidence_cases": 0,
    }


def test_cases_with_no_comparisons_are_still_listed():
    result = summarize_case_reliability([], cases=CASES)

    assert [row["id"] for row in result["cases"]] == ["hours", "refund"]
    assert result["totals"]["low_evidence_cases"] == 2
    assert case_row(result, "refund")["tags"] == ["billing"]
    assert case_row(result, "refund")["critical"] is True
    assert case_row(result, "hours")["critical"] is False


def test_result_is_json_able():
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "error"},
            usage={"refund": {"cost_usd": 0.1, "duration_s": 2}},
            repeats={
                "refund": {"reference": ["passed", "passed"], "candidate": ["failed", "passed"]}
            },
            failure_reasons={"refund": "wrong refund window"},
        ),
    ]
    dumped = json.dumps(summarize_case_reliability(comparisons, cases=CASES), allow_nan=False)
    assert json.loads(dumped)["totals"]["regressions"] == 1


@pytest.fixture
def ranked_comparisons() -> list[dict[str, Any]]:
    cases = [{"id": n} for n in ("alpha", "bravo", "charlie", "delta")]
    # alpha: 2 paired, candidate 0/2; bravo: 3 paired, candidate 1/1 (+ caught 0);
    # charlie: 1 paired, no candidate verdict; delta: no evidence at all.
    comparisons = [
        comparison(
            "c1",
            ts="2026-12-01T00:00:00+00:00",
            reference={"alpha": "passed", "bravo": "passed", "charlie": "passed"},
            candidate={"alpha": "failed", "bravo": "passed"},
            usage={"alpha": {"cost_usd": 0.5}, "bravo": {"cost_usd": 0.1}},
        ),
        comparison(
            "c2",
            ts="2026-12-02T00:00:00+00:00",
            reference={"alpha": "passed", "bravo": "passed"},
            candidate={"alpha": "failed", "bravo": "passed"},
            usage={"alpha": {"cost_usd": 0.7}},
        ),
        comparison(
            "c3",
            ts="2026-12-03T00:00:00+00:00",
            reference={"bravo": "failed"},
            candidate={"bravo": "passed"},
            usage={"bravo": {"cost_usd": 0.3}},
        ),
    ]
    return [{"cases": cases}, comparisons]


def ids_of(result: dict[str, Any]) -> list[str]:
    return [row["id"] for row in result["cases"]]


def test_default_sort_is_by_id_ascending(ranked_comparisons):
    _, comparisons = ranked_comparisons[0], ranked_comparisons[1]
    result = summarize_case_reliability(comparisons, cases=ranked_comparisons[0]["cases"])
    assert result["sort"] == {"by": "id", "descending": False}
    assert ids_of(result) == ["alpha", "bravo", "charlie", "delta"]


def test_sort_by_candidate_pass_rate_puts_missing_rates_last(ranked_comparisons):
    cases, comparisons = ranked_comparisons[0]["cases"], ranked_comparisons[1]
    result = summarize_case_reliability(
        comparisons, cases=cases, sort_by="candidate_pass_rate", descending=True
    )
    # bravo 1.0, alpha 0.0, then charlie and delta have no candidate verdict (None).
    assert ids_of(result) == ["bravo", "alpha", "charlie", "delta"]
    ascending = summarize_case_reliability(comparisons, cases=cases, sort_by="candidate_pass_rate")
    assert ids_of(ascending) == ["alpha", "bravo", "charlie", "delta"]


def test_sort_by_regressions_caught(ranked_comparisons):
    cases, comparisons = ranked_comparisons[0]["cases"], ranked_comparisons[1]
    result = summarize_case_reliability(
        comparisons, cases=cases, sort_by="regressions_caught", descending=True
    )
    # alpha regressed in c1 and c2; bravo in none; charlie and delta in none.
    assert ids_of(result)[0] == "alpha"
    assert ids_of(result)[1:] == ["bravo", "charlie", "delta"]


def test_sort_by_cost_mean_puts_unknown_last(ranked_comparisons):
    cases, comparisons = ranked_comparisons[0]["cases"], ranked_comparisons[1]
    result = summarize_case_reliability(
        comparisons, cases=cases, sort_by="cost_mean", descending=True
    )
    # alpha mean 0.6, bravo mean 0.2, charlie and delta have no known cost.
    assert ids_of(result) == ["alpha", "bravo", "charlie", "delta"]


def test_sort_by_evidence_uses_paired_count(ranked_comparisons):
    cases, comparisons = ranked_comparisons[0]["cases"], ranked_comparisons[1]
    result = summarize_case_reliability(
        comparisons, cases=cases, sort_by="evidence", descending=True
    )
    assert ids_of(result) == ["bravo", "alpha", "charlie", "delta"]


def test_descending_ties_still_order_by_id(ranked_comparisons):
    cases, comparisons = ranked_comparisons[0]["cases"], ranked_comparisons[1]
    result = summarize_case_reliability(
        comparisons, cases=cases, sort_by="regressions_caught", descending=True
    )
    # bravo, charlie and delta tie at zero caught: id order is kept, not reversed.
    assert ids_of(result)[1:] == ["bravo", "charlie", "delta"]


def test_unknown_sort_is_rejected():
    with pytest.raises(OptimizeReliabilityError) as raised:
        summarize_case_reliability([], cases=CASES, sort_by="name")
    assert raised.value.code == "reliability_unknown_sort"
    assert raised.value.status_code == 400


def test_case_without_id_and_duplicate_case_are_rejected():
    with pytest.raises(OptimizeReliabilityError) as no_id:
        summarize_case_reliability([], cases=[{"tags": ["x"]}])
    assert no_id.value.code == "reliability_case_without_id"

    with pytest.raises(OptimizeReliabilityError) as duplicate:
        summarize_case_reliability([], cases=[{"id": "a"}, {"id": "a"}])
    assert duplicate.value.code == "reliability_duplicate_case"


def test_overlap_pairs_cover_every_case_pair_once():
    cases = [{"id": n} for n in ("a", "b", "c")]
    result = summarize_case_reliability([], cases=cases)
    assert [(p["left"], p["right"]) for p in result["overlap"]] == [
        ("a", "b"),
        ("a", "c"),
        ("b", "c"),
    ]
    assert all(p["shared_denominator"] == 0 and p["jaccard"] is None for p in result["overlap"])
