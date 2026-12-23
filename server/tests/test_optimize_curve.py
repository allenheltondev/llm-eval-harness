from nimbus.evals.optimize_curve import accept_curve_response, adjust_shortlist, build_savings_curve

CASES = [
    {"id": "a", "cost_usd": 1.0, "runtime_s": 10, "tags": ["x"]},
    {"id": "b", "cost_usd": 2.0, "runtime_s": 20, "tags": ["y"]},
    {"id": "c", "cost_usd": 3.0, "runtime_s": 30, "tags": ["y"]},
]


def comp(i, ts, failing):
    return {"id": i, "ts": ts,
            "reference": {c["id"]: "passed" for c in CASES},
            "candidate": {c["id"]: ("failed" if c["id"] in failing else "passed") for c in CASES}}


HIST = [comp("t1", "2024-01-01", ["a"]), comp("t2", "2024-01-02", ["b"]),
        comp("h1", "2024-02-01", ["a"]), comp("h2", "2024-02-02", ["c"])]
KW = dict(cases=CASES, split_at="2024-02-01")


def test_curve_points_table_and_full_suite():
    r = build_savings_curve(HIST, budgets=[{"label": "one", "max_cases": 1}, {"max_cost_usd": 3}], **KW)
    assert [p["label"] for p in r["points"]] == ["one", "budget-2", "full_suite"]
    assert r["points"][-1]["selected_ids"] == ["a", "b", "c"]
    assert r["points"][-1]["detection"] == {"detected": 2, "total": 2, "rate": 1.0}
    assert r["is_independent_validation"] is False
    one = r["points"][0]
    assert one["selected_ids"] == ["a"] and one["detection"]["detected"] == 1
    assert one["missed_regression_ids"] == ["h2"] and one["missed_case_ids"] == ["c"]
    for p, row in zip(r["points"], r["table"]):
        assert row["selected_ids"] == p["selected_ids"] and row["detected"] == p["detection"]["detected"]
        assert row["cost_usd"] == p["cost_usd"] and row["feasible"] == p["feasible"]
    assert r["split_at"] == "2024-02-01" and r["training"]["count"] == 2


def test_infeasible_kept_and_pins_not_lost():
    r = build_savings_curve(HIST, budgets=[{"max_cases": 1}], pinned_ids=["b", "c"], **KW)
    p = r["points"][0]
    assert p["feasible"] is False and p["reasons"] and p["detection"]["rate"] is None
    assert len(r["points"]) == 2 and r["table"][0]["feasible"] is False


def test_exploratory_label():
    a = build_savings_curve(HIST, budgets=[], **KW)
    b = build_savings_curve(HIST, budgets=[], tuned_on_heldout=True, **KW)
    assert a["validation_label"] != b["validation_label"]
    assert "exploratory" in b["validation_label"].lower() and b["is_independent_validation"] is False


def test_selection_uses_training_only():
    changed = [dict(h) for h in HIST]
    changed[3] = comp("h2", "2024-02-02", [])
    a = build_savings_curve(HIST, budgets=[{"max_cases": 1}], **KW)
    b = build_savings_curve(changed, budgets=[{"max_cases": 1}], **KW)
    assert a["points"][0]["selected_ids"] == b["points"][0]["selected_ids"]


def test_adjust_and_stale():
    r = adjust_shortlist(HIST, budget={"max_cases": 2}, pinned_ids=["c"], required_tags=["x"],
                         request_id=1, latest_request_id=2, **KW)
    assert r["stale"] is True and r["constraints"]["pinned_ids"] == ["c"]
    assert r["constraints"]["required_tags"] == ["x"] and r["constraints"]["max_cases"] == 2
    assert r["point"]["selected_ids"] == ["c", "a"]
    assert "exploratory" in r["validation_label"].lower()
    fresh = adjust_shortlist(HIST, budget={"max_cases": 2}, request_id=2, latest_request_id=2, **KW)
    assert fresh["stale"] is False


def test_accept_curve_response():
    assert accept_curve_response({"request_id": 1}, latest_request_id=2) == {
        "accepted": False, "reason": "stale_response", "request_id": 1, "latest_request_id": 2}
    assert accept_curve_response({"request_id": 2}, latest_request_id=2)["accepted"] is True
