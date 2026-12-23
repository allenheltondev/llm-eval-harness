import random

from nimbus.evals.optimize_selection import select_budgeted_cases as sel


def c(i, cost=1.0, rt=1.0, det=(), tags=()):
    return {"id": i, "cost_usd": cost, "runtime_s": rt, "detections": list(det), "tags": list(tags)}


def test_cheaper_case_same_failures_wins():
    r = sel([c("b", 2, det="x"), c("a", 1, det="x")], max_cases=1)
    assert r["selected_ids"] == ["a"]


def test_distinct_detections_preferred_and_order_independent():
    cs = [c("a", det="xy"), c("b", det="xy"), c("c", det="z"), c("d", det="x")]
    base = sel(cs, max_cases=2)
    assert base["selected_ids"] == ["a", "c"]
    for _ in range(5):
        random.shuffle(cs)
        assert sel(cs, max_cases=2) == base


def test_combined_limits_and_totals():
    cs = [c("a", 1, 10, "x"), c("b", 1, 10, "y")]
    r = sel(cs, max_cost_usd=5, max_runtime_s=15)
    assert r["selected_ids"] == ["a"] and r["omitted"][0]["reason"].startswith("over_budget")
    assert r["totals"]["runtime_s"] == 10


def test_zero_budget_feasible_empty():
    r = sel([c("a", det="x")], max_cases=0, max_cost_usd=0)
    assert r["feasible"] and r["selected_ids"] == []


def test_overlapping_tags_one_case_covers_both():
    cs = [c("a", 1, tags=["t1"]), c("b", 1, tags=["t2"]), c("ab", 1, tags=["t1", "t2"])]
    r = sel(cs, max_cases=1, required_tags=["t1", "t2"])
    assert r["selected_ids"] == ["ab"] and r["covered_tags"] == ["t1", "t2"]


def test_impossible_pins_and_constraints_echoed():
    r = sel([c("a", 5)], max_cost_usd=1, pinned_ids=["a", "zz"], required_tags=["q"])
    assert not r["feasible"] and r["selected_ids"] == []
    assert r["constraints"]["max_cost_usd"] == 1 and r["constraints"]["pinned_ids"] == ["a", "zz"]
    assert {x["code"] for x in r["reasons"]} >= {"unknown_pin", "uncoverable_tag"}
    r = sel([c("a", 5)], max_cost_usd=1, pinned_ids=["a"])
    assert r["reasons"][0]["code"] == "pins_exceed_limit"


def test_required_coverage_cannot_fit():
    r = sel([c("a", 1, tags=["t"]), c("b", 1, tags=["u"])], max_cases=1, required_tags=["t", "u"])
    assert not r["feasible"] and r["reasons"][0]["code"] == "required_coverage_cannot_fit"


def test_unknown_cost_never_free():
    cs = [c("a", None, det="x"), c("b", 1, det="y")]
    r = sel(cs, max_cost_usd=10)
    assert r["selected_ids"] == ["b"] and r["omitted"] == [{"id": "a", "reason": "unknown_cost"}]
    r = sel(cs, max_cases=2)
    assert r["totals"]["cost_usd"] is None and r["totals"]["unknown_cost_count"] == 1
    r = sel([c("a", 1, None, "x")], max_runtime_s=5)
    assert r["omitted"][0]["reason"] == "unknown_runtime"
    r = sel([c("a", None, tags=["t"])], max_cost_usd=5, required_tags=["t"])
    assert not r["feasible"]
    r = sel([c("a", None)], max_cost_usd=5, pinned_ids=["a"])
    assert r["reasons"][0]["code"] == "pin_unknown_cost"
