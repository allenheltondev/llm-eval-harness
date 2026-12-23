from nimbus.evals.optimize_selection import select_budgeted_cases as sel


def C(i, cost=1.0, rt=1.0, det=(), tags=()):
    return {"id": i, "tags": list(tags), "cost_usd": cost, "runtime_s": rt, "detections": list(det)}


def test_greedy_distinct_and_cheaper_wins():
    cs = [C("a", 3, det=["x", "y"]), C("b", 1, det=["x", "y"]), C("c", 1, det=["y"]), C("d", 1, det=["z"])]
    r = sel(cs, max_cases=2)
    assert r["selected_ids"] == ["b", "d"]
    assert {o["id"]: o["reason"] for o in r["omitted"]}["a"] == "no_additional_detections"
    assert sel(list(reversed(cs)), max_cases=2) == r


def test_combined_limits():
    cs = [C("a", 5, 1, ["x"]), C("b", 1, 10, ["y"]), C("c", 1, 1, ["z"])]
    r = sel(cs, max_cost_usd=2, max_runtime_s=5)
    assert r["selected_ids"] == ["c"]
    assert {o["id"]: o["reason"] for o in r["omitted"]} == {"a": "exceeds_budget", "b": "exceeds_budget"}
    assert r["totals"]["cost_usd"] == 1


def test_zero_budget():
    r = sel([C("a", 1, 1, ["x"])], max_cases=0)
    assert r["feasible"] and r["selected_ids"] == []
    r = sel([C("a", 0, 0, ["x"])], max_cost_usd=0)
    assert r["selected_ids"] == ["a"]
    assert not sel([C("a")], max_cases=0, pinned_ids=["a"])["feasible"]


def test_overlapping_required_tags():
    cs = [C("a", 1, tags=["t1"]), C("b", 1, tags=["t2"]), C("c", 1.5, tags=["t1", "t2"])]
    r = sel(cs, required_tags=["t1", "t2"])
    assert r["selected_ids"] == ["c"]
    assert r["covered_tags"] == ["t1", "t2"]


def test_infeasible_shapes():
    cs = [C("a", 5, tags=["t"]), C("u", None, tags=["only_unknown"])]
    for kw, code in [
        ({"pinned_ids": ["zz"]}, "unknown_pin"),
        ({"pinned_ids": ["a"], "max_cost_usd": 1}, "pins_exceed_limit"),
        ({"required_tags": ["nope"]}, "uncoverable_tag"),
        ({"required_tags": ["only_unknown"], "max_cost_usd": 10}, "unknown_cost_only_tag"),
        ({"required_tags": ["t"], "max_cost_usd": 1}, "required_coverage_unfit"),
    ]:
        r = sel(cs, **kw)
        assert r["feasible"] is False and r["selected_ids"] == []
        assert r["reasons"][0]["code"] == code
        for k, v in kw.items():
            assert r["constraints"][k] == (list(v) if isinstance(v, (list, tuple)) else v)


def test_unknown_cost_handling():
    cs = [C("a", None, 1, ["x"]), C("b", 1, 1, ["y"])]
    r = sel(cs, max_cost_usd=10)
    assert r["selected_ids"] == ["b"]
    assert {o["id"]: o["reason"] for o in r["omitted"]}["a"] == "unknown_cost"
    r = sel(cs, max_cases=5)
    assert r["selected_ids"] == ["a", "b"]
    assert r["totals"]["cost_usd"] is None and r["totals"]["unknown_cost_count"] == 1
    r = sel([C("a", 1, None, ["x"])], max_runtime_s=3)
    assert r["omitted"][0]["reason"] == "unknown_runtime"
