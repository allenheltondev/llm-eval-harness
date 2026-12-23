"""Tests for #118 backtesting."""
import copy

import pytest

from nimbus.evals.optimize_backtest import backtest_selection

CASES = [{"id": "a", "tags": ["x"], "cost_usd": 1, "runtime_s": 1},
         {"id": "b", "tags": ["y"], "cost_usd": 1, "runtime_s": 1},
         {"id": "c", "tags": [], "cost_usd": None, "runtime_s": 1}]


def comp(i, ts, bad=(), user=None, **kw):
    ref = {c: "passed" for c in "abc"}
    cand = {c: ("failed" if c in bad else "passed") for c in "abc"}
    return {"id": i, "ts": ts, "reference": ref, "candidate": cand, "user": user, **kw}


def history():
    return [comp("t1", "2024-01-01T00:00:00Z", "a"), comp("t2", "2024-01-02T00:00:00Z", "a"),
            comp("h1", "2024-02-01T00:00:00Z", "a"), comp("h2", "2024-02-02T00:00:00Z", "b")]


def run(h, **kw):
    return backtest_selection(h, cases=CASES, split_at="2024-02-01T00:00:00Z", max_cases=1, **kw)


def test_novel_missed_regression_and_boundary_ties():
    r = run(history())
    assert r["selection"] == ["a"]
    assert r["training"]["comparison_ids"] == ["t1", "t2"]
    assert r["heldout"]["comparison_ids"] == ["h1", "h2"]  # tie at boundary is held out
    hr = r["heldout_results"]
    assert (hr["regressions_total"], hr["detected"], hr["missed"]) == (2, 1, 1)
    assert hr["detection_rate"] == 0.5
    assert hr["missed_links"] == [{"evaluation_id": "h2", "link": "/evaluations/h2"}]
    assert r["label"] == "historical estimate" and r["is_estimate"] is True


def test_heldout_outcomes_do_not_change_selection():
    h = history()
    h2 = copy.deepcopy(h)
    h2[3]["candidate"] = {c: "failed" for c in "abc"}
    h2[2]["candidate"] = {c: "passed" for c in "abc"}
    assert run(h)["selection"] == run(h2)["selection"]


def test_zero_denominator():
    h = [x for x in history() if x["id"] not in ("h1", "h2")] + [comp("h3", "2024-03-01T00:00:00Z")]
    r = run(h)
    assert r["heldout_results"]["regressions_total"] == 0
    assert r["heldout_results"]["detection_rate"] is None


@pytest.mark.parametrize("keep", [("t1", "t2"), ("h1", "h2")])
def test_insufficient_history(keep):
    r = run([x for x in history() if x["id"] in keep])
    assert r["feasible"] is False and r["selection"] == []
    assert r["reasons"][0]["code"] == "insufficient_history"


def test_exclusions_and_restriction():
    h = history() + [{"id": "n", "ts": "2024-01-05T00:00:00Z", "reference": {}, "candidate": {}},
                     comp("secret", "2024-01-06T00:00:00Z", "b", user="other")]
    r = run(h, viewer_user="me")
    assert {"evaluation_id": "n", "reason": "no_paired_outcomes", "link": "/evaluations/n"} in r["exclusions"]
    restricted = [e for e in r["exclusions"] if e["reason"] == "restricted"]
    assert restricted[0]["evaluation_id"] is None and "secret" not in str(r)


def test_repeats_stay_with_comparison():
    h = history()
    h[0]["repeats"] = {"a": {"candidate": ["failed", "passed"]}}
    r = run(h)
    assert r["training"]["count"] == 2 and "t1" in r["training"]["comparison_ids"]


def test_unknown_cost_never_free():
    r = backtest_selection(history(), cases=CASES, split_at="2024-02-01T00:00:00Z", max_cost_usd=10)
    assert "c" not in r["selection"]
