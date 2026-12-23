"""Per-case reliability summary for suite optimization (#116)."""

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
    {"id": "escalation", "tags": ["billing", "urgent"]},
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
    """Build a comparison record for tests."""
    record: dict[str, Any] = {
        "id": comparison_id,
        "ts": ts,
        "reference": reference if reference is not None else {},
        "candidate": candidate if candidate is not None else {},
    }
    if usage is not None:
        record["usage"] = usage
    if repeats is not None:
        record["repeats"] = repeats
    if failure_reasons is not None:
        record["failure_reasons"] = failure_reasons
    if user is not None:
        record["user"] = user
    return record


# --------------------------------------------------------------------------- #
# Basic reliability and pass rates
# --------------------------------------------------------------------------- #


def test_identical_cases_across_comparisons() -> None:
    """When both arms agree on every case, there are no regressions."""
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed", "escalation": "passed"},
            candidate={"refund": "passed", "hours": "passed", "escalation": "passed"},
        ),
        comparison(
            "c2",
            reference={"refund": "passed", "hours": "failed", "escalation": "passed"},
            candidate={"refund": "passed", "hours": "failed", "escalation": "passed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    assert result["totals"]["regressions"] == 0
    assert result["totals"]["comparisons"] == 2
    for case in result["cases"]:
        assert case["regressions"]["caught"] == 0
        assert case["arm_difference"] == 0.0


def test_regression_definition_reference_passed_candidate_failed() -> None:
    """A regression is reference=passed AND candidate=failed in the same comparison."""
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "passed"},
        ),
        comparison(
            "c2",
            reference={"refund": "failed", "hours": "passed"},
            candidate={"refund": "passed", "hours": "failed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    by_id = {c["id"]: c for c in result["cases"]}
    # refund regressed in c1 (ref passed, cand failed), improved in c2.
    assert by_id["refund"]["regressions"]["caught"] == 1
    assert by_id["refund"]["regressions"]["comparison_ids"] == ["c1"]
    # hours regressed in c2.
    assert by_id["hours"]["regressions"]["caught"] == 1
    assert by_id["hours"]["regressions"]["comparison_ids"] == ["c2"]
    # escalation never appeared: no evidence.
    assert by_id["escalation"]["evidence"]["comparisons"] == 0
    # Totals count one per comparison, not one per case.
    assert result["totals"]["regressions"] == 2  # c1 and c2 each had one regression


def test_multiple_cases_regressing_in_one_comparison_counts_once() -> None:
    """totals.regressions counts one per comparison, even with several regressions."""
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed", "escalation": "passed"},
            candidate={"refund": "failed", "hours": "failed", "escalation": "failed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    assert result["totals"]["regressions"] == 1  # one comparison, not three
    by_id = {c["id"]: c for c in result["cases"]}
    for case_id in ("refund", "hours", "escalation"):
        assert by_id[case_id]["regressions"]["caught"] == 1


def test_pass_rates_and_arm_difference() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "passed"},
        ),
        comparison(
            "c2",
            reference={"refund": "passed", "hours": "failed"},
            candidate={"refund": "passed", "hours": "failed"},
        ),
        comparison(
            "c3",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "passed", "hours": "passed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    by_id = {c["id"]: c for c in result["cases"]}
    refund = by_id["refund"]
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
    hours = by_id["hours"]
    assert hours["pass_rate"]["reference"]["rate"] == round(2 / 3, 4)
    assert hours["pass_rate"]["candidate"]["rate"] == round(2 / 3, 4)


def test_missing_outcomes_are_distinct_from_failures() -> None:
    """An absent outcome is 'missing', not 'failed'."""
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed"},  # hours and escalation absent
            candidate={"refund": "passed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    by_id = {c["id"]: c for c in result["cases"]}
    hours = by_id["hours"]
    assert hours["evidence"]["missing"] == 2  # missing in both arms
    assert hours["pass_rate"]["reference"]["denominator"] == 0
    assert hours["pass_rate"]["reference"]["rate"] is None
    assert hours["evidence"]["low_evidence"] is True


def test_error_and_judge_error_are_not_verdicts() -> None:
    """error/judge_error outcomes are counted separately from passed/failed."""
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "error", "hours": "passed"},
            candidate={"refund": "judge_error", "hours": "passed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    by_id = {c["id"]: c for c in result["cases"]}
    refund = by_id["refund"]
    assert refund["evidence"]["errors"] == 2  # one error in each arm
    assert refund["evidence"]["paired"] == 0  # not a decidable pair
    assert refund["pass_rate"]["reference"]["denominator"] == 0
    assert refund["pass_rate"]["candidate"]["denominator"] == 0


# --------------------------------------------------------------------------- #
# Evidence and low-evidence flag
# --------------------------------------------------------------------------- #


def test_low_evidence_flag_when_paired_below_threshold() -> None:
    """A case with fewer than 3 paired observations is flagged low_evidence."""
    comparisons = [
        comparison(
            f"c{i}",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
        )
        for i in range(2)
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    by_id = {c["id"]: c for c in result["cases"]}
    assert by_id["refund"]["evidence"]["paired"] == 2
    assert by_id["refund"]["evidence"]["low_evidence"] is True

    # Add a third paired comparison.
    comparisons.append(
        comparison(
            "c3",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
        )
    )
    result = summarize_case_reliability(comparisons, cases=CASES)
    by_id = {c["id"]: c for c in result["cases"]}
    assert by_id["refund"]["evidence"]["paired"] == 3
    assert by_id["refund"]["evidence"]["low_evidence"] is False


# --------------------------------------------------------------------------- #
# Cost and duration (unknown usage is missing, never zero)
# --------------------------------------------------------------------------- #


def test_missing_usage_is_missing_not_zero() -> None:
    """A comparison without usage data reports missing, never 0 or free."""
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
            usage={"refund": {"cost_usd": 0.05, "duration_s": 1.2}},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    by_id = {c["id"]: c for c in result["cases"]}
    refund = by_id["refund"]
    assert refund["cost"]["total"] == 0.05
    assert refund["cost"]["mean"] == 0.05
    assert refund["cost"]["denominator"] == 1
    assert refund["cost"]["missing"] == 1  # c1 had no usage for refund
    assert refund["duration"]["total"] == 1.2
    assert refund["duration"]["mean"] == 1.2
    assert refund["duration"]["denominator"] == 1
    assert refund["duration"]["missing"] == 1


def test_cost_mean_over_known_values_only() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
            usage={"refund": {"cost_usd": 0.10, "duration_s": 2.0}},
        ),
        comparison(
            "c2",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
            usage={"refund": {"cost_usd": 0.20, "duration_s": 4.0}},
        ),
        comparison(
            "c3",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    by_id = {c["id"]: c for c in result["cases"]}
    refund = by_id["refund"]
    assert refund["cost"]["total"] == 0.30
    assert refund["cost"]["mean"] == 0.15
    assert refund["cost"]["denominator"] == 2
    assert refund["cost"]["missing"] == 1


def test_no_usage_at_all_reports_none_not_zero() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    by_id = {c["id"]: c for c in result["cases"]}
    refund = by_id["refund"]
    assert refund["cost"]["total"] is None
    assert refund["cost"]["mean"] is None
    assert refund["cost"]["denominator"] == 0
    assert refund["cost"]["missing"] == 1


# --------------------------------------------------------------------------- #
# Repeat disagreement
# --------------------------------------------------------------------------- #


def test_repeat_disagreement_counts_differing_arms() -> None:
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
    by_id = {c["id"]: c for c in result["cases"]}
    refund = by_id["refund"]
    assert refund["repeat_disagreement"]["disagreements"] == 1
    assert refund["repeat_disagreement"]["observations"] == 8  # 4 repeats x 2 arms x 2 comparisons
    assert refund["repeat_disagreement"]["rate"] == round(1 / 8, 4)


# --------------------------------------------------------------------------- #
# Failure patterns and secret redaction
# --------------------------------------------------------------------------- #


def test_failure_patterns_are_grouped_and_counted() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
            failure_reasons={"refund": "Answer did not mention the 14-day policy."},
        ),
        comparison(
            "c2",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
            failure_reasons={"refund": "Answer did not mention the 14-day policy."},
        ),
        comparison(
            "c3",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
            failure_reasons={"refund": "Answer was too vague."},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    by_id = {c["id"]: c for c in result["cases"]}
    patterns = by_id["refund"]["failure_patterns"]
    assert len(patterns) == 2
    # Most common first.
    assert patterns[0]["count"] == 2
    assert patterns[0]["comparison_ids"] == ["c1", "c2"]
    assert patterns[1]["count"] == 1
    assert patterns[1]["comparison_ids"] == ["c3"]


def test_secrets_are_redacted_from_failure_patterns() -> None:
    """API keys, Authorization headers, passwords and tokens never appear."""
    secret_reasons = [
        "Failed because api_key=sk-1234567890abcdefghij was invalid",
        "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.secret",
        "password=hunter2 was rejected",
        "token=ghp_1234567890abcdefghijklmnop was expired",
        "AKIAIOSFODNN7EXAMPLE access key not found",
    ]
    comparisons = [
        comparison(
            f"c{i}",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
            failure_reasons={"refund": reason},
        )
        for i, reason in enumerate(secret_reasons)
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    by_id = {c["id"]: c for c in result["cases"]}
    patterns = by_id["refund"]["failure_patterns"]
    # Serialize all patterns and check no secret survives.
    import json

    serialized = json.dumps(patterns)
    assert "sk-1234567890abcdefghij" not in serialized
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.secret" not in serialized
    assert "hunter2" not in serialized
    assert "ghp_1234567890abcdefghijklmnop" not in serialized
    assert "AKIAIOSFODNN7EXAMPLE" not in serialized
    assert "[REDACTED]" in serialized


# --------------------------------------------------------------------------- #
# Overlap on shared paired observations
# --------------------------------------------------------------------------- #


def test_overlap_only_on_shared_paired_observations() -> None:
    """Overlap is computed only over comparisons where BOTH cases were paired."""
    comparisons = [
        # Both refund and hours paired; both regress.
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "failed"},
        ),
        # Both paired; only refund regresses.
        comparison(
            "c2",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "passed"},
        ),
        # Only refund paired (hours missing in candidate); refund regresses.
        comparison(
            "c3",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed"},  # hours absent = missing
        ),
        # Neither case appears.
        comparison(
            "c4",
            reference={},
            candidate={},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    overlap = {(o["left"], o["right"]): o for o in result["overlap"]}
    refund_hours = overlap[("hours", "refund")]  # sorted: hours < refund
    # Shared paired: c1, c2 (c3 has hours missing in candidate, c4 has nothing).
    assert refund_hours["shared_denominator"] == 2
    # Both caught: c1 (both regressed).
    assert refund_hours["both_caught"] == 1
    # Only refund: c2.
    assert refund_hours["only_right"] == 1  # refund is "right" in sorted order
    assert refund_hours["only_left"] == 0
    # Jaccard = both_caught / (both + only_left + only_right) = 1/2
    assert refund_hours["jaccard"] == 0.5


def test_overlap_jaccard_none_when_no_shared_paired() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
        ),
        comparison(
            "c2",
            reference={"hours": "passed"},
            candidate={"hours": "failed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    overlap = {(o["left"], o["right"]): o for o in result["overlap"]}
    refund_hours = overlap[("hours", "refund")]
    assert refund_hours["shared_denominator"] == 0
    assert refund_hours["jaccard"] is None


def test_overlap_identical_cases_have_perfect_jaccard() -> None:
    """Two cases that regress in exactly the same comparisons have jaccard 1.0."""
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "failed"},
        ),
        comparison(
            "c2",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "passed", "hours": "passed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    overlap = {(o["left"], o["right"]): o for o in result["overlap"]}
    refund_hours = overlap[("hours", "refund")]
    assert refund_hours["shared_denominator"] == 2
    assert refund_hours["both_caught"] == 1
    assert refund_hours["only_left"] == 0
    assert refund_hours["only_right"] == 0
    assert refund_hours["jaccard"] == 1.0


# --------------------------------------------------------------------------- #
# Sorting
# --------------------------------------------------------------------------- #


def test_sort_by_id() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "passed", "hours": "passed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES, sort_by="id")
    assert [c["id"] for c in result["cases"]] == ["escalation", "hours", "refund"]
    assert result["sort"] == {"sort_by": "id", "descending": False}


def test_sort_by_id_descending() -> None:
    comparisons = []
    result = summarize_case_reliability(comparisons, cases=CASES, sort_by="id", descending=True)
    assert [c["id"] for c in result["cases"]] == ["refund", "hours", "escalation"]


def test_sort_by_candidate_pass_rate() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed", "escalation": "passed"},
            candidate={"refund": "failed", "hours": "passed", "escalation": "passed"},
        ),
        comparison(
            "c2",
            reference={"refund": "passed", "hours": "passed", "escalation": "passed"},
            candidate={"refund": "passed", "hours": "failed", "escalation": "passed"},
        ),
    ]
    result = summarize_case_reliability(
        comparisons, cases=CASES, sort_by="candidate_pass_rate"
    )
    # escalation: 2/2 = 1.0, refund: 1/2 = 0.5, hours: 1/2 = 0.5
    # Ties broken by id: hours before refund.
    assert [c["id"] for c in result["cases"]] == ["escalation", "hours", "refund"]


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
    # refund: 2 regressions, hours: 1, escalation: 0
    assert [c["id"] for c in result["cases"]] == ["refund", "hours", "escalation"]


def test_sort_by_cost_mean() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "passed", "hours": "passed"},
            usage={
                "refund": {"cost_usd": 0.10},
                "hours": {"cost_usd": 0.05},
            },
        ),
        comparison(
            "c2",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "passed", "hours": "passed"},
            usage={
                "refund": {"cost_usd": 0.20},
                "hours": {"cost_usd": 0.15},
            },
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES, sort_by="cost_mean")
    # hours mean = 0.10, refund mean = 0.15, escalation = None (sorts last)
    assert [c["id"] for c in result["cases"]] == ["hours", "refund", "escalation"]


def test_sort_by_evidence() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "passed", "hours": "passed"},
        ),
        comparison(
            "c2",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES, sort_by="evidence")
    # refund: 2 paired, hours: 1 paired, escalation: 0 paired
    assert [c["id"] for c in result["cases"]] == ["refund", "hours", "escalation"]


def test_invalid_sort_by_raises() -> None:
    with pytest.raises(OptimizeReliabilityError) as exc_info:
        summarize_case_reliability([], cases=CASES, sort_by="nonexistent")
    assert exc_info.value.code == "optimize_bad_sort"


# --------------------------------------------------------------------------- #
# Restricted comparisons (viewer_user)
# --------------------------------------------------------------------------- #


def test_restricted_comparisons_are_excluded_without_leak() -> None:
    """A comparison by another user is excluded with no id or outcome leaked."""
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
            user="alice",
        ),
        comparison(
            "c2",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
            user="bob",
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES, viewer_user="alice")
    # Only alice's comparison is usable.
    assert result["totals"]["comparisons"] == 1
    assert len(result["exclusions"]) == 1
    exclusion = result["exclusions"][0]
    assert exclusion["reason"] == "restricted"
    assert exclusion["evaluation_id"] is None
    # No outcome from bob's comparison leaked: refund was passed/passed in c2,
    # but only c1 (passed/failed) is counted.
    by_id = {c["id"]: c for c in result["cases"]}
    assert by_id["refund"]["pass_rate"]["candidate"]["passed"] == 0
    assert by_id["refund"]["pass_rate"]["candidate"]["denominator"] == 1


def test_no_viewer_means_nothing_is_restricted() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
            user="bob",
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    assert result["totals"]["comparisons"] == 1
    assert result["exclusions"] == []


def test_comparison_without_user_is_not_restricted() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES, viewer_user="alice")
    assert result["totals"]["comparisons"] == 1
    assert result["exclusions"] == []


# --------------------------------------------------------------------------- #
# Edge cases: empty inputs
# --------------------------------------------------------------------------- #


def test_empty_comparisons() -> None:
    result = summarize_case_reliability([], cases=CASES)
    assert result["totals"]["comparisons"] == 0
    assert result["totals"]["regressions"] == 0
    assert len(result["cases"]) == 3
    for case in result["cases"]:
        assert case["evidence"]["comparisons"] == 0
        assert case["evidence"]["low_evidence"] is True
        assert case["pass_rate"]["reference"]["rate"] is None
        assert case["cost"]["total"] is None


def test_empty_cases() -> None:
    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=[])
    assert result["cases"] == []
    assert result["overlap"] == []
    assert result["totals"]["cases"] == 0
    # The comparison had a regression on a case not in the suite; it still
    # counts in totals because the comparison record itself shows one.
    # (The case is not in case_defs, so no per-case row is built, but the
    # comparison is still iterated.)


def test_duplicate_case_id_raises() -> None:
    with pytest.raises(OptimizeReliabilityError) as exc_info:
        summarize_case_reliability(
            [], cases=[{"id": "a"}, {"id": "a"}]
        )
    assert exc_info.value.code == "optimize_duplicate_case"


def test_case_without_id_raises() -> None:
    with pytest.raises(OptimizeReliabilityError) as exc_info:
        summarize_case_reliability([], cases=[{"tags": ["x"]}])
    assert exc_info.value.code == "optimize_bad_case"


# --------------------------------------------------------------------------- #
# JSON-ability
# --------------------------------------------------------------------------- #


def test_result_is_json_serializable() -> None:
    import json

    comparisons = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "passed"},
            usage={"refund": {"cost_usd": 0.05, "duration_s": 1.5}},
            repeats={"refund": {"reference": ["passed"], "candidate": ["failed"]}},
            failure_reasons={"refund": "Wrong answer."},
        ),
    ]
    result = summarize_case_reliability(comparisons, cases=CASES)
    # Must not raise.
    json.dumps(result)
