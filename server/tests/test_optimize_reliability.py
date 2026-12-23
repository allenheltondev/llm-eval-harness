"""Case reliability, overlap and cost for suite optimization (#116)."""

from __future__ import annotations

import json

import pytest

from nimbus.evals.optimize_reliability import (
    OptimizeReliabilityError,
    summarize_case_reliability,
)

CASES = [{"id": "a", "tags": ["x"]}, {"id": "b", "critical": True}]


def cmp(cid, ref, cand, **extra):
    return {"id": cid, "ts": "t", "reference": ref, "candidate": cand, **extra}


def row(out, cid):
    return next(r for r in out["cases"] if r["id"] == cid)


def test_identical_cases_overlap_and_one_detection_per_comparison():
    both = {"a": "passed", "b": "passed"}
    bad = {"a": "failed", "b": "failed"}
    out = summarize_case_reliability([cmp("c1", both, bad), cmp("c2", both, both)], cases=CASES)
    assert out["totals"]["regressions"] == 1
    assert row(out, "a")["regressions"]["unique"] == 0
    assert row(out, "a")["regressions"]["caught"] == 1
    o = out["overlap"][0]
    assert (o["shared_denominator"], o["both_caught"], o["jaccard"]) == (2, 1, 1.0)


def test_unique_regression_and_pass_rates():
    ref = {"a": "passed", "b": "passed"}
    out = summarize_case_reliability(
        [cmp("c1", ref, {"a": "failed", "b": "passed"}), cmp("c2", ref, ref)], cases=CASES
    )
    a = row(out, "a")
    assert a["regressions"]["unique_comparison_ids"] == ["c1"]
    assert a["pass_rate"]["candidate"] == {"passed": 1, "denominator": 2, "rate": 0.5}
    assert a["arm_difference"] == -0.5
    assert out["overlap"][0]["only_left"] == 1


def test_missing_usage_is_missing_not_free():
    ref = {"a": "passed"}
    out = summarize_case_reliability(
        [
            cmp("c1", ref, ref, usage={"a": {"cost_usd": 0.5, "duration_s": 2}}),
            cmp("c2", ref, ref),
        ],
        cases=CASES[:1],
    )
    cost = row(out, "a")["cost"]
    assert (cost["total"], cost["mean"], cost["denominator"], cost["missing"]) == (0.5, 0.5, 1, 1)
    none = summarize_case_reliability([cmp("c", ref, ref)], cases=CASES[:1])
    assert row(none, "a")["cost"]["mean"] is None


def test_sparse_evidence_and_zero_regressions():
    out = summarize_case_reliability([cmp("c1", {"a": "passed"}, {})], cases=CASES)
    a = row(out, "a")
    assert a["evidence"]["paired"] == 0 and a["evidence"]["low_evidence"]
    assert a["pass_rate"]["candidate"]["rate"] is None and a["arm_difference"] is None
    assert out["totals"]["regressions"] == 0
    assert out["overlap"][0]["jaccard"] is None
    empty = summarize_case_reliability([], cases=CASES)
    assert empty["totals"]["regressions"] == 0


def test_repeat_disagreement_and_redaction():
    ok, bad = {"a": "passed"}, {"a": "failed"}
    out = summarize_case_reliability(
        [
            cmp(
                "c1",
                ok,
                bad,
                repeats={
                    "a": {"reference": ["passed", "failed"], "candidate": ["failed", "failed"]}
                },
                failure_reasons={
                    "a": "401 api_key=sk-abcdefghijklmnop1234 Authorization: Bearer tok123"
                },
            )
        ],
        cases=CASES[:1],
    )
    assert row(out, "a")["repeat_disagreement"] == {
        "disagreements": 1,
        "observations": 2,
        "rate": 0.5,
    }
    text = json.dumps(out)
    for secret in ("sk-abcdefghijklmnop1234", "tok123"):
        assert secret not in text
    assert row(out, "a")["failure_patterns"][0]["count"] == 1


def test_restricted_comparisons_do_not_leak():
    ref, bad = {"a": "passed"}, {"a": "failed"}
    out = summarize_case_reliability(
        [cmp("secret-id", ref, bad, user="bob"), cmp("mine", ref, ref, user="amy")],
        cases=CASES[:1],
        viewer_user="amy",
    )
    assert out["exclusions"] == [{"reason": "restricted", "evaluation_id": None}]
    assert "secret-id" not in json.dumps(out)
    assert out["totals"]["regressions"] == 0


def test_sorting():
    ref = {"a": "passed", "b": "passed"}
    comps = [cmp("c1", ref, {"a": "failed", "b": "passed"})]
    out = summarize_case_reliability(
        comps, cases=CASES, sort_by="regressions_caught", descending=True
    )
    assert [r["id"] for r in out["cases"]] == ["a", "b"]
    out = summarize_case_reliability(comps, cases=CASES, sort_by="candidate_pass_rate")
    assert [r["id"] for r in out["cases"]] == ["a", "b"]
    with pytest.raises(OptimizeReliabilityError):
        summarize_case_reliability(comps, cases=CASES, sort_by="nope")
