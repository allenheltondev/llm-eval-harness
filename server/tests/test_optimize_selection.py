import json

from nimbus.evals.optimize_selection import select_budgeted_cases as sel


def C(i, d=(), cost=1.0, rt=1.0, tags=()):
    return {"id": i, "tags": list(tags), "cost_usd": cost, "runtime_s": rt, "detections": list(d)}


def test_cheaper_same_failures_wins_and_order_independent():
    cs = [C("b", ["x"], 2), C("a", ["x"], 1), C("c", ["x"], 1)]
    r = sel(cs)
    assert r["selected_ids"] == ["a"]
    assert sel(cs[::-1]) == r
    assert {o["id"] for o in r["omitted"]} == {"b", "c"}
    json.dumps(r)


def test_prefers_more_distinct_detections_within_budget():
    cs = [C("a", ["x", "y"], 5), C("b", ["x"], 1), C("c", ["y"], 1)]
    assert sel(cs, max_cost_usd=2)["selected_ids"] == ["b", "c"]
    assert sel(cs, max_cases=1)["selected_ids"] == ["a"]
    r = sel(cs, max_cost_usd=2, max_cases=1)
    assert len(r["selected_ids"]) == 1 and r["constraints"]["max_cases"] == 1


def test_overlapping_tags_and_pins():
    cs = [C("a", tags=["t1", "t2"], cost=3), C("b", tags=["t1"], cost=1), C("c", tags=["t2"], cost=1),
          C("d", ["x"], 1)]
    r = sel(cs, required_tags=["t1", "t2"], max_cases=2)
    assert r["feasible"] and r["selected_ids"][0] == "a" and set(r["covered_tags"]) == {"t1", "t2"}
    r = sel(cs, pinned_ids=["d"], required_tags=["t1", "t2"], max_cases=2)
    assert r["selected_ids"][0] == "d" and r["selected"][0]["reason"] == "pinned"
    assert "a" in r["selected_ids"]


def test_impossible_pins():
    cs = [C("a", cost=3), C("b", cost=3)]
    r = sel(cs, pinned_ids=["a", "b"], max_cost_usd=5)
    assert not r["feasible"] and r["selected_ids"] == [] and r["reasons"][0]["code"] == "pins_exceed_limit"
    assert r["constraints"]["pinned_ids"] == ["a", "b"] and r["constraints"]["max_cost_usd"] == 5
    assert sel(cs, pinned_ids=["zz"])["reasons"][0]["code"] == "unknown_pin"
    assert sel(cs, pinned_ids=["a", "b"], max_cases=1)["feasible"] is False


def test_required_tag_failures():
    cs = [C("a", tags=["t"], cost=None), C("b", tags=["u"], cost=9)]
    assert sel(cs, required_tags=["nope"])["reasons"][0]["code"] == "uncoverable_tag"
    assert sel(cs, required_tags=["t"], max_cost_usd=10)["reasons"][0]["code"] == "unknown_cost_only_tag"
    assert sel(cs, required_tags=["u"], max_cost_usd=1)["reasons"][0]["code"] == "required_coverage_cannot_fit"
    assert sel(cs, required_tags=["t"])["feasible"]


def test_zero_budget():
    cs = [C("a", ["x"], 1)]
    for kw in ({"max_cases": 0}, {"max_cost_usd": 0}, {"max_runtime_s": 0}):
        r = sel(cs, **kw)
        assert r["feasible"] and r["selected_ids"] == [] and r["omitted"][0]["id"] == "a"
    assert not sel(cs, max_cases=0, pinned_ids=["a"])["feasible"]


def test_unknown_never_free():
    cs = [C("a", ["x"], None, 1), C("b", ["y"], 1, None), C("c", ["z"], 1, 1)]
    r = sel(cs, max_cost_usd=10, max_runtime_s=10)
    assert r["selected_ids"] == ["c"]
    assert {o["id"]: o["reason"] for o in r["omitted"]} == {"a": "unknown_cost", "b": "unknown_runtime"}
    r = sel(cs)
    assert r["selected_ids"] == ["c", "a", "b"] or set(r["selected_ids"]) == {"a", "b", "c"}
    assert r["totals"]["cost_usd"] is None and r["totals"]["unknown_cost_count"] == 1
    assert r["totals"]["runtime_s"] is None and r["totals"]["unknown_runtime_count"] == 1
    assert not sel(cs, pinned_ids=["a"], max_cost_usd=5)["feasible"]


def test_invalid_and_duplicates():
    assert sel([C("a")], max_cases=-1)["reasons"][0]["code"] == "invalid_constraint"
    assert sel([C("a"), C("a")])["reasons"][0]["code"] == "duplicate_case"
