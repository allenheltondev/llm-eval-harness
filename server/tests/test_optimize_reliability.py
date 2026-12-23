"""Per-case reliability summary for suite optimization (#116)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from nimbus.evals.optimize_reliability import (
    OptimizeReliabilityError,
    summarize_case_reliability,
)

CASES = [
    {"id": "refund", "tags": ["billing"], "category": "support", "critical": True},
    {"id": "hours", "tags": ["info"], "category": "support"},
    {"id": "location", "category": "support"},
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
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "id": comparison_id,
        "ts": "2026-12-01T00:00:00+00:00",
        "reference": reference if reference is not None else {},
        "candidate": candidate if candidate is not None else {},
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


def by_id(summary: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {case["id"]: case for case in summary["cases"]}


def test_identical_cases_produce_zero_regressions_and_full_overlap() -> None:
    """When both arms agree on every case, there are no regressions and every
    pair of cases overlaps perfectly on the comparisons they share."""
    comps = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "passed", "hours": "passed"},
        ),
        comparison(
            "c2",
            reference={"refund": "passed", "hours": "failed"},
            candidate={"refund": "passed", "hours": "failed"},
        ),
    ]
    summary = summarize_case_reliability(comps, cases=CASES)
    cases = by_id(summary)

    assert summary["totals"]["regressions"] == 0
    assert cases["refund"]["regressions"]["caught"] == 0
    assert cases["hours"]["regressions"]["caught"] == 0

    # Both cases were paired in both comparisons, and neither caught a
    # regression: the overlap is over shared observations with a zero union.
    refund_hours = next(
        o for o in summary["overlap"] if o["left"] == "hours" and o["right"] == "refund"
    )
    assert refund_hours["shared_denominator"] == 2
    assert refund_hours["both_caught"] == 0
    assert refund_hours["only_left"] == 0
    assert refund_hours["only_right"] == 0
    assert refund_hours["jaccard"] is None


def test_regression_is_reference_passed_candidate_failed() -> None:
    comps = [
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
    summary = summarize_case_reliability(comps, cases=CASES)
    cases = by_id(summary)

    # c1: refund regressed (ref passed, cand failed). hours did not.
    # c2: hours regressed (ref passed, cand failed). refund improved.
    assert cases["refund"]["regressions"]["caught"] == 1
    assert cases["refund"]["regressions"]["comparison_ids"] == ["c1"]
    assert cases["hours"]["regressions"]["caught"] == 1
    assert cases["hours"]["regressions"]["comparison_ids"] == ["c2"]

    # Suite-level total counts one per comparison, not per case.
    assert summary["totals"]["regressions"] == 2


def test_one_detection_per_comparison_when_multiple_cases_regress() -> None:
    """A comparison where two cases regress counts once in totals.regressions."""
    comps = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "failed"},
        ),
    ]
    summary = summarize_case_reliability(comps, cases=CASES)
    assert summary["totals"]["regressions"] == 1
    cases = by_id(summary)
    assert cases["refund"]["regressions"]["caught"] == 1
    assert cases["hours"]["regressions"]["caught"] == 1


def test_missing_usage_is_missing_never_zero() -> None:
    """A comparison without usage data reports missing, not a free case."""
    comps = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
            # no usage at all
        ),
        comparison(
            "c2",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
            usage={"refund": {"cost_usd": 0.05, "duration_s": 1.2}},
        ),
    ]
    summary = summarize_case_reliability(comps, cases=CASES)
    refund = by_id(summary)["refund"]

    assert refund["cost"]["denominator"] == 1
    assert refund["cost"]["missing"] == 1
    assert refund["cost"]["total"] == 0.05
    assert refund["cost"]["mean"] == 0.05
    assert refund["duration"]["denominator"] == 1
    assert refund["duration"]["missing"] == 1


def test_zero_usage_is_not_missing() -> None:
    """An explicitly reported zero cost is a real measurement, not missing."""
    comps = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
            usage={"refund": {"cost_usd": 0.0, "duration_s": 0.0}},
        ),
    ]
    summary = summarize_case_reliability(comps, cases=CASES)
    refund = by_id(summary)["refund"]
    assert refund["cost"]["denominator"] == 1
    assert refund["cost"]["missing"] == 0
    assert refund["cost"]["total"] == 0.0
    assert refund["cost"]["mean"] == 0.0


def test_sparse_evidence_is_flagged_low_evidence() -> None:
    """Fewer than three paired observations means low evidence."""
    comps = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
        ),
        comparison(
            "c2",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
        ),
    ]
    summary = summarize_case_reliability(comps, cases=CASES)
    refund = by_id(summary)["refund"]
    assert refund["evidence"]["paired"] == 2
    assert refund["evidence"]["low_evidence"] is True
    assert summary["totals"]["low_evidence_cases"] >= 1

    # A third paired comparison clears the flag.
    comps.append(
        comparison(
            "c3",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
        )
    )
    summary = summarize_case_reliability(comps, cases=CASES)
    refund = by_id(summary)["refund"]
    assert refund["evidence"]["paired"] == 3
    assert refund["evidence"]["low_evidence"] is False


def test_errors_and_missing_are_not_failures() -> None:
    """Error and missing outcomes are counted separately from failures."""
    comps = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "error"},
            candidate={"refund": "failed", "hours": "passed"},
        ),
        comparison(
            "c2",
            reference={"refund": "passed"},  # hours absent: missing
            candidate={"refund": "passed", "hours": "judge_error"},
        ),
    ]
    summary = summarize_case_reliability(comps, cases=CASES)
    cases = by_id(summary)

    hours = cases["hours"]
    assert hours["evidence"]["errors"] == 2
    assert hours["evidence"]["missing"] == 1
    assert hours["evidence"]["paired"] == 0
    # No decided outcomes on either side for hours: no pass rate.
    assert hours["pass_rate"]["reference"]["denominator"] == 0
    assert hours["pass_rate"]["reference"]["rate"] is None
    assert hours["pass_rate"]["candidate"]["denominator"] == 1
    assert hours["pass_rate"]["candidate"]["rate"] == 1.0


def test_arm_difference_is_candidate_minus_reference() -> None:
    comps = [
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
    ]
    summary = summarize_case_reliability(comps, cases=CASES)
    cases = by_id(summary)

    # refund: reference 2/2 = 1.0, candidate 1/2 = 0.5, difference = -0.5
    assert cases["refund"]["pass_rate"]["reference"]["rate"] == 1.0
    assert cases["refund"]["pass_rate"]["candidate"]["rate"] == 0.5
    assert cases["refund"]["arm_difference"] == -0.5

    # hours: reference 1/2 = 0.5, candidate 1/2 = 0.5, difference = 0.0
    assert cases["hours"]["arm_difference"] == 0.0


def test_arm_difference_none_when_one_side_has_no_denominator() -> None:
    comps = [
        comparison(
            "c1",
            reference={"refund": "error"},
            candidate={"refund": "passed"},
        ),
    ]
    summary = summarize_case_reliability(comps, cases=CASES)
    refund = by_id(summary)["refund"]
    assert refund["pass_rate"]["reference"]["rate"] is None
    assert refund["pass_rate"]["candidate"]["rate"] == 1.0
    assert refund["arm_difference"] is None


def test_repeat_disagreement_counts_differing_decided_repeats() -> None:
    comps = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
            repeats={
                "refund": {
                    "reference": ["passed", "passed", "failed"],
                    "candidate": ["passed", "failed", "failed"],
                }
            },
        ),
    ]
    summary = summarize_case_reliability(comps, cases=CASES)
    refund = by_id(summary)["refund"]
    # Three repeat pairs, all decided; one differs (index 1).
    assert refund["repeat_disagreement"]["observations"] == 3
    assert refund["repeat_disagreement"]["disagreements"] == 1
    assert refund["repeat_disagreement"]["rate"] == 1 / 3


def test_repeat_disagreement_ignores_undecided_repeats() -> None:
    comps = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
            repeats={
                "refund": {
                    "reference": ["passed", "error"],
                    "candidate": ["passed", "passed"],
                }
            },
        ),
    ]
    summary = summarize_case_reliability(comps, cases=CASES)
    refund = by_id(summary)["refund"]
    # Only the first pair is decided on both sides; they agree.
    assert refund["repeat_disagreement"]["observations"] == 1
    assert refund["repeat_disagreement"]["disagreements"] == 0
    assert refund["repeat_disagreement"]["rate"] == 0.0


def test_failure_patterns_are_grouped_and_secrets_redacted() -> None:
    comps = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
            failure_reasons={"refund": "auth failed: api_key=sk-secret123"},
        ),
        comparison(
            "c2",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
            failure_reasons={"refund": "auth failed: api_key=sk-secret123"},
        ),
        comparison(
            "c3",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
            failure_reasons={"refund": "Authorization: Bearer tok123"},
        ),
    ]
    summary = summarize_case_reliability(comps, cases=CASES)
    refund = by_id(summary)["refund"]

    patterns = {p["pattern"]: p for p in refund["failure_patterns"]}
    # The two identical reasons group together.
    grouped = patterns["auth failed: api_key=[REDACTED]"]
    assert grouped["count"] == 2
    assert grouped["comparison_ids"] == ["c1", "c2"]
    # The Authorization value is redacted too.
    assert "Authorization: Bearer [REDACTED]" in patterns

    # No secret value appears anywhere in the serialized output.
    serialized = json.dumps(summary)
    assert "sk-secret123" not in serialized
    assert "tok123" not in serialized
    assert "sk-" not in serialized


def test_password_and_token_values_are_redacted() -> None:
    comps = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
            failure_reasons={"refund": "password=hunter2 token=abc123"},
        ),
    ]
    summary = summarize_case_reliability(comps, cases=CASES)
    serialized = json.dumps(summary)
    assert "hunter2" not in serialized
    assert "abc123" not in serialized


def test_restricted_comparison_leaks_no_identity() -> None:
    comps = [
        comparison(
            "secret",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
            user="someone-else",
        ),
        comparison(
            "mine",
            reference={"refund": "passed"},
            candidate={"refund": "passed"},
            user="me",
        ),
    ]
    summary = summarize_case_reliability(comps, cases=CASES, viewer_user="me")

    # The other user's comparison is excluded with no id and no outcomes.
    assert summary["exclusions"] == [
        {
            "evaluation_id": None,
            "reason": "restricted",
            "message": "Recorded by another user; its history is not shown.",
        }
    ]
    # Only "mine" contributed evidence.
    refund = by_id(summary)["refund"]
    assert refund["evidence"]["comparisons"] == 1
    assert refund["regressions"]["caught"] == 0

    # The serialized output leaks no comparison id or outcome from "secret".
    serialized = json.dumps(summary)
    assert "secret" not in serialized


def test_no_viewer_restricts_nothing() -> None:
    comps = [
        comparison(
            "theirs",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
            user="someone-else",
        ),
    ]
    summary = summarize_case_reliability(comps, cases=CASES)
    assert summary["exclusions"] == []
    assert by_id(summary)["refund"]["evidence"]["comparisons"] == 1


def test_overlap_only_on_shared_paired_observations() -> None:
    """Cases that are never paired in the same comparison have no overlap."""
    comps = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "error"},
            candidate={"refund": "failed", "hours": "passed"},
        ),
        comparison(
            "c2",
            reference={"refund": "error", "hours": "passed"},
            candidate={"refund": "passed", "hours": "failed"},
        ),
    ]
    summary = summarize_case_reliability(comps, cases=CASES)

    # refund is paired only in c1; hours is paired only in c2.
    # They share no paired comparison, so shared_denominator is 0.
    refund_hours = next(
        o for o in summary["overlap"] if o["left"] == "hours" and o["right"] == "refund"
    )
    assert refund_hours["shared_denominator"] == 0
    assert refund_hours["both_caught"] == 0
    assert refund_hours["only_left"] == 0
    assert refund_hours["only_right"] == 0
    assert refund_hours["jaccard"] is None


def test_overlap_jaccard_on_shared_observations() -> None:
    comps = [
        # Both paired, both regress: both_caught.
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "failed"},
        ),
        # Both paired, only refund regresses: only_left (refund is right).
        comparison(
            "c2",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "failed", "hours": "passed"},
        ),
        # Both paired, only hours regresses: only_right.
        comparison(
            "c3",
            reference={"refund": "passed", "hours": "passed"},
            candidate={"refund": "passed", "hours": "failed"},
        ),
    ]
    summary = summarize_case_reliability(comps, cases=CASES)
    pair = next(
        o for o in summary["overlap"] if o["left"] == "hours" and o["right"] == "refund"
    )
    assert pair["shared_denominator"] == 3
    assert pair["both_caught"] == 1
    # refund is "right": c2 is only_right (refund caught, hours did not).
    assert pair["only_right"] == 1
    # hours is "left": c3 is only_left.
    assert pair["only_left"] == 1
    # jaccard = both / (both + only_left + only_right) = 1/3
    assert pair["jaccard"] == 1 / 3


def test_sort_by_each_key() -> None:
    comps = [
        comparison(
            "c1",
            reference={"refund": "passed", "hours": "passed", "location": "passed"},
            candidate={"refund": "failed", "hours": "passed", "location": "passed"},
            usage={
                "refund": {"cost_usd": 0.10, "duration_s": 2.0},
                "hours": {"cost_usd": 0.02, "duration_s": 0.5},
                "location": {"cost_usd": 0.05, "duration_s": 1.0},
            },
        ),
        comparison(
            "c2",
            reference={"refund": "passed", "hours": "passed", "location": "passed"},
            candidate={"refund": "failed", "hours": "failed", "location": "passed"},
            usage={
                "refund": {"cost_usd": 0.10, "duration_s": 2.0},
                "hours": {"cost_usd": 0.02, "duration_s": 0.5},
                "location": {"cost_usd": 0.05, "duration_s": 1.0},
            },
        ),
        comparison(
            "c3",
            reference={"refund": "passed", "hours": "passed", "location": "passed"},
            candidate={"refund": "failed", "hours": "failed", "location": "failed"},
            usage={
                "refund": {"cost_usd": 0.10, "duration_s": 2.0},
                "hours": {"cost_usd": 0.02, "duration_s": 0.5},
                "location": {"cost_usd": 0.05, "duration_s": 1.0},
            },
        ),
    ]

    # By id (default): alphabetical.
    summary = summarize_case_reliability(comps, cases=CASES)
    assert [c["id"] for c in summary["cases"]] == ["hours", "location", "refund"]
    assert summary["sort"] == {"sort_by": "id", "descending": False}

    # By candidate pass rate (ascending, the default): refund (0.0) < hours (1/3) < location (1.0).
    summary = summarize_case_reliability(comps, cases=CASES, sort_by="candidate_pass_rate")
    assert [c["id"] for c in summary["cases"]] == ["refund", "hours", "location"]

    # Descending: location (1.0) > hours (1/3) > refund (0.0).
    summary = summarize_case_reliability(
        comps, cases=CASES, sort_by="candidate_pass_rate", descending=True
    )
    assert [c["id"] for c in summary["cases"]] == ["location", "hours", "refund"]

    # By regressions caught (ascending): location (1) < hours (2) < refund (3).
    summary = summarize_case_reliability(comps, cases=CASES, sort_by="regressions_caught")
    assert [c["id"] for c in summary["cases"]] == ["location", "hours", "refund"]

    # Descending flips it.
    summary = summarize_case_reliability(
        comps, cases=CASES, sort_by="regressions_caught", descending=True
    )
    assert [c["id"] for c in summary["cases"]] == ["refund", "hours", "location"]

    # By cost mean (ascending): hours (0.02) < location (0.05) < refund (0.10).
    summary = summarize_case_reliability(comps, cases=CASES, sort_by="cost_mean")
    assert [c["id"] for c in summary["cases"]] == ["hours", "location", "refund"]

    # By evidence (paired count): all have 3.
    summary = summarize_case_reliability(comps, cases=CASES, sort_by="evidence")
    assert [c["id"] for c in summary["cases"]] == ["hours", "location", "refund"]


def test_sort_by_unknown_key_raises() -> None:
    with pytest.raises(OptimizeReliabilityError) as exc_info:
        summarize_case_reliability([], cases=CASES, sort_by="nonsense")
    assert exc_info.value.code == "optimize_bad_sort"


def test_empty_comparisons_produce_zero_evidence_rows() -> None:
    """With no comparisons, each case still appears with zero evidence."""
    summary = summarize_case_reliability([], cases=CASES)
    assert len(summary["cases"]) == 3
    for case in summary["cases"]:
        assert case["evidence"]["comparisons"] == 0
        assert case["evidence"]["paired"] == 0
        assert case["evidence"]["low_evidence"] is True
        assert case["pass_rate"]["reference"]["rate"] is None
        assert case["pass_rate"]["candidate"]["rate"] is None
        assert case["regressions"]["caught"] == 0
        assert case["cost"]["total"] is None
    # Overlap still lists every case pair, with no shared observations.
    assert len(summary["overlap"]) == 3
    for pair in summary["overlap"]:
        assert pair["shared_denominator"] == 0
        assert pair["jaccard"] is None
    assert summary["exclusions"] == []
    assert summary["totals"]["cases"] == 3
    assert summary["totals"]["comparisons"] == 0
    assert summary["totals"]["regressions"] == 0


def test_cases_without_ids_are_skipped() -> None:
    summary = summarize_case_reliability(
        [], cases=[{"id": "valid"}, {"no_id": True}, "not-a-dict"]
    )
    assert [c["id"] for c in summary["cases"]] == ["valid"]


def test_output_is_json_serializable() -> None:
    comps = [
        comparison(
            "c1",
            reference={"refund": "passed"},
            candidate={"refund": "failed"},
            usage={"refund": {"cost_usd": 0.05, "duration_s": 1.0}},
            failure_reasons={"refund": "api_key=secret"},
        ),
    ]
    summary = summarize_case_reliability(comps, cases=CASES)
    # Must not raise.
    json.dumps(summary)
