import json

from nimbus.evals.optimize_reliability import summarize_case_reliability as S

CASES = [{"id": "a", "tags": ["x"]}, {"id": "b"}]


def comp(i, ref, cand, **kw):
    return {"id": i, "ts": "t", "reference": ref, "candidate": cand, **kw}


def test_identical_cases_and_regression_counted_once():
    c = [comp("c1", {"a": "passed", "b": "passed"}, {"a": "failed", "b": "failed"})]
    out = S(c, cases=CASES)
    assert out["totals"]["regressions"] == 1
    a = out["cases"][0]
    assert a["regressions"]["caught"] == 1 and a["regressions"]["unique"] == 0
    assert out["overlap"][0]["jaccard"] == 1.0
    assert out["overlap"][0]["shared_denominator"] == 1


def test_unique_missing_usage_sparse():
    c = [
        comp(
            "c1",
            {"a": "passed", "b": "passed"},
            {"a": "failed", "b": "passed"},
            usage={"a": {"cost_usd": 0.5, "duration_s": 2}},
        ),
        comp("c2", {"a": "passed"}, {"a": "passed"}),
    ]
    out = S(c, cases=CASES, sort_by="regressions_caught", descending=True)
    a = out["cases"][0]
    assert a["id"] == "a" and a["regressions"]["unique_comparison_ids"] == ["c1"]
    assert a["cost"] == {"total": 0.5, "mean": 0.5, "denominator": 1, "missing": 1}
    b = out["cases"][1]
    assert b["cost"]["total"] is None and b["evidence"]["low_evidence"]
    assert b["evidence"]["missing"] == 1
    o = out["overlap"][0]
    assert o["shared_denominator"] == 1 and o["only_left"] == 1


def test_zero_regressions():
    out = S([comp("c1", {"a": "passed"}, {"a": "passed"})], cases=CASES)
    assert out["totals"]["regressions"] == 0
    assert out["overlap"][0]["jaccard"] is None
    assert S([], cases=CASES)["cases"][0]["pass_rate"]["candidate"]["rate"] is None


def test_restricted_and_redaction_and_repeats():
    c = [
        comp("secret-id", {"a": "passed"}, {"a": "failed"}, user="other"),
        comp(
            "c2",
            {"a": "passed"},
            {"a": "failed"},
            user="me",
            failure_reasons={"a": "bad api_key=sk-abcdef123456 Authorization: Bearer abc123456"},
            repeats={"a": {"reference": ["passed", "failed"], "candidate": ["failed"]}},
        ),
    ]
    out = S(c, cases=CASES, viewer_user="me")
    assert out["exclusions"] == [{"reason": "restricted", "evaluation_id": None}]
    text = json.dumps(out)
    assert "secret-id" not in text and "abcdef123456" not in text and "abc123456" not in text
    assert out["cases"][0]["repeat_disagreement"]["rate"] == 1.0
