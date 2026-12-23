"""Tests for #118 backtesting."""
from nimbus.evals.optimize_backtest import backtest_selection

CASES = [{"id": "a", "cost_usd": 1, "runtime_s": 1}, {"id": "b", "cost_usd": 1, "runtime_s": 1}]


def comp(i, ts, a="passed", b="passed", **kw):
    return {"id": i, "ts": ts, "reference": {"a": "passed", "b": "passed"}, "candidate": {"a": a, "b": b}, **kw}


def run(comps, **kw):
    return backtest_selection(comps, cases=CASES, split_at=10, **kw)


def test_boundary_goes_heldout_and_estimate_label():
    r = run([comp("t", 1, a="failed"), comp("h", 10, a="failed")])
    assert r["training"]["comparison_ids"] == ["t"] and r["heldout"]["comparison_ids"] == ["h"]
    assert r["is_estimate"] and r["label"] == "historical estimate"
    assert r["selection"] == ["a"] and r["heldout_results"]["detection_rate"] == 1.0


def test_novel_missed_regression_with_link():
    r = run([comp("t", 1, a="failed"), comp("h", 11, b="failed")])
    h = r["heldout_results"]
    assert h["missed_comparison_ids"] == ["h"] and h["detection_rate"] == 0.0
    assert h["missed_links"][0]["evaluation_id"] == "h" and h["missed_links"][0]["link"]


def test_heldout_outcomes_do_not_change_selection():
    base = [comp("t", 1, a="failed")]
    r1 = run(base + [comp("h", 11, b="failed")])
    r2 = run(base + [comp("h", 11, a="failed", b="failed")])
    assert r1["selection"] == r2["selection"] and r1["constraints"] == r2["constraints"]


def test_insufficient_history():
    for comps in ([comp("t", 1)], [comp("h", 11)], []):
        r = run(comps)
        assert not r["feasible"] and r["selection"] == []
        assert r["reasons"][0]["code"] == "insufficient_history"


def test_zero_denominator():
    r = run([comp("t", 1, a="failed"), comp("h", 11)])
    assert r["heldout_results"]["regressions_total"] == 0
    assert r["heldout_results"]["detection_rate"] is None


def test_exclusions_and_restricted():
    unpaired = {"id": "x", "ts": 5, "reference": {}, "candidate": {}}
    other = comp("o", 5, user="bob", a="failed")
    r = run([comp("t", 1, a="failed"), comp("h", 11, a="failed"), unpaired, other], viewer_user="al")
    ex = {(e["evaluation_id"], e["reason"]) for e in r["exclusions"]}
    assert ex == {("x", "no_paired_outcomes"), (None, "restricted")}
    assert "bob" not in str(r) and "o" not in r["training"]["comparison_ids"]


def test_repeats_stay_with_comparison():
    r = run([comp("t", 1, a="failed", repeats={"a": {"candidate": ["failed", "passed"]}}), comp("h", 10)])
    assert r["training"]["count"] == 1 and r["heldout"]["count"] == 1
