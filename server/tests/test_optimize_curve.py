"""Tests for #119 savings curve."""
import json

from nimbus.evals.optimize_curve import accept_curve_response, adjust_shortlist, build_savings_curve

CASES = [
    {"id": "a", "cost_usd": 1.0, "runtime_s": 10, "tags": ["safety"]},
    {"id": "b", "cost_usd": 2.0, "runtime_s": 20, "tags": []},
    {"id": "c", "cost_usd": 4.0, "runtime_s": 40, "tags": []},
]


def comp(i, ts, failing):
    ref = {c: "passed" for c in "abc"}
    cand = {c: ("failed" if c in failing else "passed") for c in "abc"}
    return {"id": i, "ts": ts, "reference": ref, "candidate": cand}


COMPS = [comp("t1", "2024-01-01", "a"), comp("t2", "2024-01-02", "b"),
         comp("h1", "2024-02-01", "a"), comp("h2", "2024-02-02", "b"), comp("h3", "2024-02-03", "c")]
KW = {"cases": CASES, "split_at": "2024-02-01"}


def curve(**k):
    return build_savings_curve(COMPS, budgets=k.pop("budgets", [{"label": "small", "max_cost_usd": 1.0},
                                                               {"label": "mid", "max_cost_usd": 3.0}]), **KW, **k)


def test_curve_shape_and_full_suite():
    r = curve()
    json.dumps(r)
    assert r["is_independent_validation"] is False
    labels = [p["label"] for p in r["points"]]
    assert labels == ["small", "mid", "full_suite"]
    small, mid, full = r["points"]
    assert small["selected_ids"] == ["a"] and small["detection"] == {"detected": 1, "total": 3, "rate": 1 / 3}
    assert mid["selected_ids"] == ["a", "b"] and mid["detection"]["detected"] == 2
    assert mid["missed_regression_ids"] == ["h3"] and mid["missed_case_ids"] == ["c"]
    assert full["case_count"] == 3 and full["cost_usd"] == 7.0 and full["detection"]["rate"] == 1.0
    assert r["training"]["comparison_ids"] == ["t1", "t2"]


def test_table_agrees_with_points():
    r = curve()
    for p, row in zip(r["points"], r["table"], strict=True):
        assert (row["label"], row["selected_ids"], row["cost_usd"], row["detected"], row["missed_case_ids"]) == (
            p["label"], p["selected_ids"], p["cost_usd"], p["detection"]["detected"], p["missed_case_ids"])


def test_infeasible_point_kept():
    r = curve(budgets=[{"label": "tiny", "max_cost_usd": 0.5}], pinned_ids=["a"])
    p = r["points"][0]
    assert p["feasible"] is False and p["reasons"] and p["selected_ids"] == [] and p["cost_usd"] is None
    assert r["table"][0]["feasible"] is False
    assert r["points"][-1]["label"] == "full_suite"


def test_exploratory_label():
    assert "exploratory" in curve(tuned_on_heldout=True)["validation_label"]
    assert "exploratory" not in curve()["validation_label"]
    assert curve(tuned_on_heldout=True)["is_independent_validation"] is False


def test_selection_uses_training_only():
    # c only regresses in held-out; it must never be chosen even with a big budget.
    r = curve(budgets=[{"max_cost_usd": 100}])
    assert "c" not in r["points"][0]["selected_ids"]


def test_adjust_preserves_constraints_and_stale():
    b = {"label": "mid", "max_cost_usd": 3.0}
    r = adjust_shortlist(COMPS, budget=b, pinned_ids=["b"], required_tags=["safety"],
                         request_id=1, latest_request_id=2, **KW)
    assert r["stale"] is True
    assert r["constraints"] == {"split_at": "2024-02-01", "pinned_ids": ["b"], "required_tags": ["safety"]}
    assert r["points"][0]["budget"] == b and r["points"][0]["selected_ids"] == ["b", "a"]
    fresh = adjust_shortlist(COMPS, budget=b, request_id=2, latest_request_id=2, **KW)
    assert fresh["stale"] is False


def test_accept_refuses_stale():
    assert accept_curve_response({"request_id": 1}, latest_request_id=2) == {
        "accepted": False, "reason": "stale_response", "request_id": 1, "latest_request_id": 2}
    assert accept_curve_response({"request_id": 2}, latest_request_id=2)["accepted"] is True


def test_viewer_restriction_and_no_history():
    comps = COMPS + [{**comp("x", "2024-01-03", "a"), "user": "other"}]
    r = build_savings_curve(comps, budgets=[{"max_cases": 1}], viewer_user="me", **KW)
    assert "x" not in r["training"]["comparison_ids"] and r["exclusions"][0]["reason"] == "restricted"
    empty = build_savings_curve([], budgets=[{"max_cases": 1}], **KW)
    assert empty["points"][0]["feasible"] is False and empty["points"][-1]["label"] == "full_suite"
