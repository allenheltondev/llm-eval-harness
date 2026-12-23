import json

import pytest

from nimbus.evals.optimize_reliability import summarize_case_reliability as summarize

CASES = [{"id": "a", "tags": ["x"]}, {"id": "b"}, {"id": "c", "critical": True}]


def comp(i, ref, cand, **kw):
    return {"id": i, "ts": "2025-01-01T00:00:00Z", "reference": ref, "candidate": cand, **kw}


def by_id(result):
    return {c["id"]: c for c in result["cases"]}


def test_regressions_unique_and_overlap_on_shared():
    comps = [
        comp("1", {"a": "passed", "b": "passed"}, {"a": "failed", "b": "failed"}),
        comp("2", {"a": "passed", "b": "passed"}, {"a": "failed", "b": "passed"}),
        comp("3", {"a": "passed"}, {"a": "passed"}),
    ]
    r = summarize(comps, cases=CASES)
    c = by_id(r)
    assert c["a"]["regressions"]["caught"] == 2
    assert c["a"]["regressions"]["unique_comparison_ids"] == ["2"]
    assert c["b"]["regressions"]["unique"] == 0
    assert r["totals"]["regressions"] == 2
    ab = next(o for o in r["overlap"] if (o["left"], o["right"]) == ("a", "b"))
    assert (ab["shared_denominator"], ab["both_caught"], ab["only_left"], ab["jaccard"]) == (
        2,
        1,
        1,
        0.5,
    )
    assert c["a"]["evidence"]["paired"] == 3 and not c["a"]["evidence"]["low_evidence"]
    assert c["b"]["evidence"]["low_evidence"]


def test_identical_cases_full_overlap():
    comps = [
        comp(str(i), {"a": "passed", "b": "passed"}, {"a": "failed", "b": "failed"})
        for i in range(3)
    ]
    r = summarize(comps, cases=CASES[:2])
    assert r["overlap"][0]["jaccard"] == 1.0
    assert r["totals"]["regressions"] == 3
    assert by_id(r)["a"]["regressions"]["unique"] == 0


def test_missing_usage_is_not_zero():
    comps = [
        comp(
            "1", {"a": "passed"}, {"a": "passed"}, usage={"a": {"cost_usd": 0.5, "duration_s": 2}}
        ),
        comp("2", {"a": "passed"}, {"a": "passed"}),
    ]
    a = by_id(summarize(comps, cases=CASES[:1]))["a"]
    assert a["cost"] == {"total": 0.5, "mean": 0.5, "denominator": 1, "missing": 1}
    none = by_id(summarize(comps[1:], cases=CASES[:1]))["a"]
    assert none["cost"]["total"] is None and none["cost"]["mean"] is None


def test_sparse_and_zero_regressions():
    r = summarize([comp("1", {"a": "passed"}, {})], cases=CASES)
    a = by_id(r)["a"]
    assert a["evidence"]["paired"] == 0 and a["evidence"]["missing"] == 1
    assert a["pass_rate"]["candidate"]["rate"] is None and a["arm_difference"] is None
    assert r["totals"]["regressions"] == 0
    assert all(o["jaccard"] is None and o["shared_denominator"] == 0 for o in r["overlap"])
    assert summarize([], cases=CASES)["totals"]["comparisons"] == 0


def test_repeats_patterns_redaction():
    comps = [
        comp(
            "1",
            {"a": "passed"},
            {"a": "error"},
            repeats={"a": {"reference": ["passed", "failed"], "candidate": ["failed"]}},
            failure_reasons={
                "a": "401 Authorization: Bearer abc123 api_key=sk-secret12345 password: hunter2"
            },
        )
    ]
    r = summarize(comps, cases=CASES[:1])
    a = by_id(r)["a"]
    assert a["repeat_disagreement"] == {"disagreements": 1, "observations": 1, "rate": 1.0}
    assert a["evidence"]["errors"] == 1
    text = json.dumps(r)
    for secret in ("abc123", "sk-secret12345", "hunter2"):
        assert secret not in text
    assert a["failure_patterns"][0]["comparison_ids"] == ["1"]


def test_restricted_and_sorting():
    comps = [
        comp("mine", {"a": "passed", "b": "passed"}, {"a": "failed", "b": "passed"}, user="u1"),
        comp("theirs", {"a": "passed"}, {"a": "failed"}, user="u2"),
    ]
    r = summarize(
        comps, cases=CASES[:2], viewer_user="u1", sort_by="regressions_caught", descending=True
    )
    assert r["exclusions"] == [
        {"evaluation_id": None, "reason": "restricted", "message": r["exclusions"][0]["message"]}
    ]
    assert "theirs" not in json.dumps(r)
    assert [c["id"] for c in r["cases"]] == ["a", "b"]
    with pytest.raises(ValueError):
        summarize([], cases=CASES, sort_by="nope")
