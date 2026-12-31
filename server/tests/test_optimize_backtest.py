"""Tests for #118 backtesting."""

import copy

from nimbus.evals.optimize_backtest import backtest_selection

CASES = [
    {"id": "a", "cost_usd": 1.0, "runtime_s": 1.0},
    {"id": "b", "cost_usd": 1.0, "runtime_s": 1.0},
]


def comp(i, ts, catch=(), **extra):
    ref = {"a": "passed", "b": "passed"}
    cand = {"a": "passed", "b": "passed"}
    for c in catch:
        cand[c] = "failed"
    return {"id": i, "ts": ts, "reference": ref, "candidate": cand, **extra}


SPLIT = "2024-02-01T00:00:00Z"


def run(comps, **kw):
    return backtest_selection(comps, cases=CASES, split_at=SPLIT, **kw)


def test_basic_and_novel_miss():
    comps = [
        comp("t1", "2024-01-01T00:00:00Z", ["a"]),
        comp("h1", "2024-03-01T00:00:00Z", ["a"]),
        comp("h2", "2024-03-02T00:00:00Z", ["b"]),
    ]
    r = run(comps, max_cases=1)
    assert r["feasible"] and r["selection"]["selected_ids"] == ["a"]
    h = r["heldout_results"]
    assert (h["regressions_total"], h["detected"], h["missed"]) == (2, 1, 1)
    assert h["detection_rate"] == 0.5
    assert h["missed_links"] == [{"evaluation_id": "h2", "link": "#/evals/h2"}]
    assert r["label"] == "historical estimate" and r["is_estimate"] is True


def test_heldout_changes_do_not_alter_selection():
    comps = [comp("t1", "2024-01-01T00:00:00Z", ["a"]), comp("h1", "2024-03-01T00:00:00Z", ["a"])]
    before = run(comps, max_cases=1)
    changed = copy.deepcopy(comps)
    changed[1] = comp("h1", "2024-03-01T00:00:00Z", ["b"])
    after = run(changed, max_cases=1)
    assert before["selection"] == after["selection"]
    assert after["heldout_results"]["missed"] == 1


def test_boundary_goes_heldout():
    r = run([comp("t", "2024-01-31T23:59:59Z", ["a"]), comp("h", SPLIT, ["a"])])
    assert r["training"]["comparison_ids"] == ["t"]
    assert r["heldout"]["comparison_ids"] == ["h"]


def test_insufficient_history():
    r = run([comp("t", "2024-01-01T00:00:00Z", ["a"])])
    assert not r["feasible"] and r["selection"]["selected_ids"] == []
    assert r["reasons"][0]["code"] == "insufficient_history"
    r = run([comp("h", "2024-03-01T00:00:00Z", ["a"])])
    assert r["reasons"][0]["code"] == "insufficient_history"


def test_zero_denominator():
    r = run([comp("t", "2024-01-01T00:00:00Z", ["a"]), comp("h", "2024-03-01T00:00:00Z")])
    assert r["heldout_results"]["regressions_total"] == 0
    assert r["heldout_results"]["detection_rate"] is None


def test_exclusions_and_restricted():
    comps = [
        comp("t", "2024-01-01T00:00:00Z", ["a"]),
        comp("h", "2024-03-01T00:00:00Z", ["a"]),
        {"id": "e", "ts": "2024-03-01T00:00:00Z", "reference": {}, "candidate": {}},
        comp("secret", "2024-03-01T00:00:00Z", ["a"], user="bob"),
    ]
    r = run(comps, viewer_user="alice")
    assert {"evaluation_id": "e", "reason": "no_paired_outcomes", "link": "#/evals/e"} in r[
        "exclusions"
    ]
    assert {"evaluation_id": None, "reason": "restricted", "link": None} in r["exclusions"]
    assert "secret" not in str(r)


def test_unknown_cost_never_free():
    cases = [{"id": "a", "cost_usd": None, "runtime_s": 1.0}, {"id": "b", "cost_usd": 1.0}]
    r = backtest_selection(
        [comp("t", "2024-01-01T00:00:00Z", ["a", "b"]), comp("h", "2024-03-01T00:00:00Z", ["a"])],
        cases=cases,
        split_at=SPLIT,
        max_cost_usd=5,
    )
    assert r["selection"]["selected_ids"] == ["b"]
