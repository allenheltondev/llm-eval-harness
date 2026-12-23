"""Case reliability, overlap and cost for suite optimization (#116)."""

from __future__ import annotations

from typing import Any

import pytest

from nimbus.evals.optimize_reliability import (
    OptimizeReliabilityError,
    summarize_case_reliability,
)

CASES = [
    {"id": "refund", "tags": ["billing"], "category": "support", "critical": True},
    {"id": "hours", "tags": ["info"], "category": "support"},
    {"id": "location", "tags": ["info"], "category": "support"},
]


def comparison(
    comparison_id: str,
    *,
    reference: dict[str, str] | None = None,
    candidate: dict[str, str] | None = None,
    usage: dict[str, dict[str, float]] | None = None,
    repeats: dict[str, dict[str, list[str]]] | None = None,
    failure_reasons: dict[str, str] | None = None,
    user: str | None = None,
    ts: str = "2026-12-01T00:00:00+00:00",
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "id": comparison_id,
        "ts": ts,
        "reference": reference or {},
        "candidate": candidate or {},
    }
    if usage is not None:
        result["usage"] = usage
    if repeats is not None:
        result["repeats"] = repeats
    if failure_reasons is not None:
        result["failure_reasons"] = failure_reasons
    if user is not None:
        result["user"] = user
    return result


def test_basic_reliability_summary() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed", "location": "passed"},
            candidate={"refund": "failed", "hours": "passed", "location": "passed"},
            usage={
                "refund": {"cost_usd": 0.01, "duration_s": 1.5},
                "hours": {"cost_usd": 0.005, "duration_s": 0.8},
                "location": {"cost_usd": 0.003, "duration_s": 0.5},
            },
        ),
        comparison(
            "c2",
            reference={"refund": "passed", "hours": "failed", "location": "passed"},
            candidate={"refund": "passed", "hours": "failed", "location": "passed"},
            usage={
                "refund": {"cost_usd": 0.01, "duration_s": 1.5},
                "hours": {"cost_usd": 0.005, "duration_s": 0.8},
                "location": {"cost_usd": 0.003, "duration_s": 0.5},
            },
        ),
        comparison(
            "c3",
            reference={"refund": "passed", "hours": "passed", "location": "failed"},
            candidate={"refund": "passed", "hours": "passed", "location": "failed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)

    assert result["totals"]["comparisons"] == 3
    assert result["totals"]["cases"] == 3
    # c1 has a regression on "refund": reference passed, candidate failed.
    assert result["totals"]["regressions"] == 1

    by_id = {row["id"]: row for row in result["cases"]}

    refund = by_id["refund"]
    assert refund["critical"] is True
    assert refund["tags"] == ["billing"]
    assert refund["evidence"]["comparisons"] == 3
    assert refund["evidence"]["paired"] == 3
    assert refund["evidence"]["low_evidence"] is False
    assert refund["pass_rate"]["reference"] == {
        "passed": 3,
        "denominator": 3,
        "rate": 1.0,
    }
    assert refund["pass_rate"]["candidate"] == {
        "passed": 2,
        "denominator": 3,
        "rate": round(2 / 3, 4),
    }
    assert refund["arm_difference"] == round(2 / 3 - 1.0, 4)
    assert refund["regressions"]["caught"] == 1
    assert refund["regressions"]["unique"] == 1
    assert refund["regressions"]["comparison_ids"] == ["c1"]
    assert refund["cost"]["total"] == 0.02
    assert refund["cost"]["mean"] == 0.01
    assert refund["cost"]["denominator"] == 2
    assert refund["cost"]["missing"] == 1  # c3 has no usage

    hours = by_id["hours"]
    assert hours["critical"] is False
    assert hours["regressions"]["caught"] == 0


def test_missing_outcomes_are_not_failures() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed"},  # hours and location absent = missing
            candidate={"refund": "passed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    by_id = {row["id"]: row for row in result["cases"]}

    hours = by_id["hours"]
    assert hours["evidence"]["missing"] == 1
    assert hours["evidence"]["paired"] == 0
    assert hours["evidence"]["low_evidence"] is True
    assert hours["pass_rate"]["reference"]["rate"] is None
    assert hours["pass_rate"]["candidate"]["rate"] is None
    assert hours["arm_difference"] is None


def test_error_outcomes_are_not_failures() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "error"},
            candidate={"refund": "passed", "hours": "judge_error"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    by_id = {row["id"]: row for row in result["cases"]}

    hours = by_id["hours"]
    assert hours["evidence"]["errors"] == 1
    assert hours["evidence"]["paired"] == 0
    assert hours["pass_rate"]["reference"]["rate"] is None
    assert hours["pass_rate"]["candidate"]["rate"] is None


def test_repeat_disagreement() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
            repeats={
                "refund": {
                    "reference": ["passed", "passed"],
                    "candidate": ["passed", "failed"],
                }
            },
        ),
        comparison(
            "c2",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
            repeats={
                "refund": {
                    "reference": ["passed", "passed"],
                    "candidate": ["passed", "passed"],
                }
            },
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    by_id = {row["id"]: row for row in result["cases"]}

    refund = by_id["refund"]
    assert refund["repeat_disagreement"]["disagreements"] == 1
    assert refund["repeat_disagreement"]["observations"] == 8  # 2 arms x 2 repeats x 2 comparisons
    assert refund["repeat_disagreement"]["rate"] == round(1 / 8, 4)


def test_cost_missing_is_never_zero() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
            # No usage at all.
        ),
        comparison(
            "c2",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
            usage={"refund": {"cost_usd": 0.01, "duration_s": 1.0}},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    by_id = {row["id"]: row for row in result["cases"]}

    refund = by_id["refund"]
    assert refund["cost"]["total"] == 0.01
    assert refund["cost"]["mean"] == 0.01
    assert refund["cost"]["denominator"] == 1
    assert refund["cost"]["missing"] == 1
    # A case with no usage at all reports None, not 0.
    location = by_id["location"]
    assert location["cost"]["total"] is None
    assert location["cost"]["mean"] is None
    assert location["cost"]["denominator"] == 0


def test_failure_patterns_are_redacted() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
            failure_reasons={
                "refund": "Expected 14 days but got api_key=sk-12345 and Authorization: Bearer xyz"
            },
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    by_id = {row["id"]: row for row in result["cases"]}

    refund = by_id["refund"]
    assert len(refund["failure_patterns"]) == 1
    pattern = refund["failure_patterns"][0]
    assert pattern["count"] == 1
    assert pattern["comparison_ids"] == ["c1"]
    # Secrets are redacted.
    assert "sk-12345" not in pattern["pattern"]
    assert "xyz" not in pattern["pattern"]
    assert "***" in pattern["pattern"]


def test_restricted_comparisons_are_excluded_without_leak() -> None:
    comparisons = [
        comparison("c1", reference={"refund": "passed"}, candidate={"refund": "passed"}),
        comparison(
            "secret",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
            user="someone-else",
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES, viewer_user="me")

    assert result["totals"]["comparisons"] == 1
    assert result["totals"]["excluded"] == 1
    assert result["exclusions"] == [
        {
            "comparison_id": None,
            "reason": "restricted",
            "message": "Recorded by another user; its outcomes are not shown.",
        }
    ]
    # The restricted comparison's regression is not counted.
    assert result["totals"]["regressions"] == 0
    by_id = {row["id"]: row for row in result["cases"]}
    assert by_id["refund"]["regressions"]["caught"] == 0

    # Local history (no viewer) restricts nothing.
    local = summarize_case_reliability(comparisons, cases=CASES)
    assert local["totals"]["comparisons"] == 2
    assert local["totals"]["excluded"] == 0


def test_overlap_only_on_shared_paired_observations() -> None:
    comparisons = [
        # Both refund and hours are regressions.
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed", "location": "passed"},
            candidate={"refund": "failed", "hours": "failed", "location": "passed"},
        ),
        # Only refund is a regression; hours is decided but not regressed.
        comparison(
            "c2",
            reference={"refund": "passed", "hours": "passed", "location": "passed"},
            candidate={"refund": "failed", "hours": "passed", "location": "passed"},
        ),
        # hours is missing: not a shared paired observation.
        comparison(
            "c3",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)

    overlap = {(entry["left"], entry["right"]): entry for entry in result["overlap"]}
    refund_hours = overlap[("refund", "hours")]
    # c1 and c2 are shared paired; c3 is not (hours missing).
    assert refund_hours["shared_denominator"] == 2
    assert refund_hours["both_caught"] == 1  # c1
    assert refund_hours["only_left"] == 1  # c2: refund regressed, hours did not
    assert refund_hours["only_right"] == 0
    assert refund_hours["jaccard"] == round(1 / 2, 4)

    refund_location = overlap[("refund", "location")]
    # location is never a regression.
    assert refund_location["both_caught"] == 0
    assert refund_location["only_left"] == 2  # c1, c2
    assert refund_location["only_right"] == 0
    assert refund_location["jaccard"] == 0.0


def test_overlap_jaccard_none_when_nothing_caught() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "passed", "hours": "passed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    overlap = {(entry["left"], entry["right"]): entry for entry in result["overlap"]}
    refund_hours = overlap[("refund", "hours")]
    assert refund_hours["shared_denominator"] == 1
    assert refund_hours["both_caught"] == 0
    assert refund_hours["only_left"] == 0
    assert refund_hours["only_right"] == 0
    assert refund_hours["jaccard"] is None


def test_sort_by_candidate_pass_rate() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "passed"},
        ),
        comparison(
            "c2",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "passed", "hours": "failed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES, sort_by="candidate_pass_rate")
    ids = [row["id"] for row in result["cases"]]
    # refund: 1/2 = 0.5, hours: 1/2 = 0.5, location: no data = None (sorts last).
    # On a tie, the original order is preserved (stable sort).
    assert ids[-1] == "location"
    assert set(ids[:2]) == {"refund", "hours"}

    result_desc = summarize_case_reliability(
        comparisons, cases=CASES, sort_by="candidate_pass_rate", descending=True
    )
    ids_desc = [row["id"] for row in result_desc["cases"]]
    assert ids_desc[0] == "location"  # None now sorts first when descending


def test_sort_by_regressions_caught() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "passed"},
        ),
        comparison(
            "c2",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "failed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES, sort_by="regressions_caught")
    ids = [row["id"] for row in result["cases"]]
    # refund: 2 regressions, hours: 1, location: 0.
    assert ids == ["refund", "hours", "location"]


def test_sort_by_cost_mean() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
            usage={"refund": {"cost_usd": 0.10, "duration_s": 1.0}},
        ),
        comparison(
            "c2",
            reference={"hours": "passed"},
            candidate={"hours": "passed"},
            usage={"hours": {"cost_usd": 0.01, "duration_s": 1.0}},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES, sort_by="cost_mean")
    ids = [row["id"] for row in result["cases"]]
    # hours: 0.01, refund: 0.10, location: None (sorts last).
    assert ids == ["hours", "refund", "location"]


def test_sort_by_evidence() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
        ),
        comparison(
            "c2",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "passed", "hours": "passed"},
        ),
        comparison(
            "c3",
            reference={"refund": "passed", "hours": "passed", "location": "passed"},
            candidate={"refund": "passed", "hours": "passed", "location": "passed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES, sort_by="evidence")
    ids = [row["id"] for row in result["cases"]]
    # location: 1 paired, refund: 3, hours: 2. Descending by paired count.
    assert ids == ["refund", "hours", "location"]


def test_zero_regressions() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "passed", "hours": "passed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    assert result["totals"]["regressions"] == 0
    for row in result["cases"]:
        assert row["regressions"]["caught"] == 0
        assert row["regressions"]["unique"] == 0
        assert row["regressions"]["comparison_ids"] == []
        assert row["regressions"]["unique_comparison_ids"] == []


def test_identical_cases() -> None:
    # A case that passes in both arms in every comparison.
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
        ),
        comparison(
            "c2",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    by_id = {row["id"]: row for row in result["cases"]}

    refund = by_id["refund"]
    assert refund["pass_rate"]["reference"]["rate"] == 1.0
    assert refund["pass_rate"]["candidate"]["rate"] == 1.0
    assert refund["arm_difference"] == 0.0
    assert refund["regressions"]["caught"] == 0


def test_duplicate_case_ids_rejected() -> None:
    with pytest.raises(OptimizeReliabilityError) as exc_info:
        summarize_case_reliability(
            [], cases=[{"id": "a"}, {"id": "a"}]
        )
    assert exc_info.value.code == "optimize_duplicate_case"


def test_unknown_sort_by_rejected() -> None:
    with pytest.raises(OptimizeReliabilityError) as exc_info:
        summarize_case_reliability([], cases=CASES, sort_by="bogus")
    assert exc_info.value.code == "optimize_bad_sort"


def test_empty_comparisons() -> None:
    result = summarize_case_reliability([], cases=CASES)
    assert result["totals"]["comparisons"] == 0
    assert result["totals"]["regressions"] == 0
    assert len(result["cases"]) == 3
    for row in result["cases"]:
        assert row["evidence"]["comparisons"] == 0
        assert row["evidence"]["paired"] == 0
        assert row["evidence"]["low_evidence"] is True
        assert row["pass_rate"]["reference"]["rate"] is None
        assert row["cost"]["total"] is None
    # Overlap is still reported for every pair, with zero shared.
    assert len(result["overlap"]) == 3  # 3 choose 2
    for entry in result["overlap"]:
        assert entry["shared_denominator"] == 0
        assert entry["jaccard"] is None


def test_result_is_json_serializable() -> None:
    import json

    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
            usage={"refund": {"cost_usd": 0.01, "duration_s": 1.0}},
            failure_reasons={"refund": "api_key=secret123"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    # Must not raise.
    json.dumps(result)
