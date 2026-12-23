"""Tests for #119 savings curve."""
from nimbus.evals.optimize_curve import accept_curve_response, adjust_shortlist, build_savings_curve

CASES = [
    {"id": "a", "cost_usd": 1.0, "runtime_s": 10, "tags": ["safety"]},
    {"id": "b", "cost_usd": 2.0, "runtime_s": 20, "tags": ["math"]},
    {"id": "c", "cost_usd": 4.0, "runtime_s": 40, "tags": []},
]


def comp(i, ts, failing):
    return {"id": i, "ts": ts,
            "reference": {c["id"]: "passed" for c in CASES},
            "candidate": {c["id"]: ("failed" if c["id"] in failing else "passed") for c in CASES}}


COMPS = [comp("t1", "2024-01-01", {"a"}), comp("t2", "2024-01-02", {"b"}),
         comp("h1", "2024-02-01", {"a"}), comp("h2", "2024-02-02", {"c"})]
KW = dict(cases=CASES, split_at="2024-02-01")


def test_curve_points_table_and_full_suite():
    r = build_savings_curve(COMPS, budgets=[{"label": "small", "max_cost_usd": 1.0},
                                           {"label": "tiny", "max_cost_usd": 0.1}], **KW)
    labels = [p["label"] for p in r["points"]]
    assert labels[-1] == "full_suite" and "tiny" in labels
    small = r["points"][0]
    assert small["selected_ids"] == ["a"] and small["detection"] == {"detected": 1, "total": 2, "rate": 0.5}
    assert small["missed_regression_ids"] == ["h2"] and small["missed_case_ids"] == ["c"]
    full = r["points"][-1]
    assert full["cost_usd"] == 7.0 and full["detection"]["detected"] == 2
    tiny = r["points"][1]
    assert tiny["selected_ids"] == [] or tiny["feasible"]
    assert r["is_independent_validation"] is False
    for p, t in zip(r["points"], r["table"]):
        assert (p["label"], p["selected_ids"], p["cost_usd"], p["detection"]["detected"],
                p["missed_regression_ids"]) == (t["label"], t["selected_ids"], t["cost_usd"],
                                                t["detected"], t["missed_regression_ids"])


def test_infeasible_point_kept():
    r = build_savings_curve(COMPS, budgets=[{"label": "x", "max_cases": 1}], pinned_ids=["a", "b"], **KW)
    p = r["points"][0]
    assert p["feasible"] is False and p["reasons"] and p["cost_usd"] is None
    assert r["points"][-1]["label"] == "full_suite"


def test_exploratory_label():
    a = build_savings_curve(COMPS, budgets=[], **KW)
    b = build_savings_curve(COMPS, budgets=[], tuned_on_heldout=True, **KW)
    assert "Exploratory" in b["validation_label"] and a["validation_label"] != b["validation_label"]
    assert b["is_independent_validation"] is False


def test_selection_uses_training_only():
    r = build_savings_curve(COMPS, budgets=[{"max_cases": 3}], **KW)
    assert "c" not in r["points"][0]["selected_ids"]  # c only regresses in held-out


def test_adjust_preserves_constraints_and_flags_stale():
    r = adjust_shortlist(COMPS, budget={"max_cost_usd": 3.0}, pinned_ids=["b"], required_tags=["math"],
                         request_id=1, latest_request_id=2, **KW)
    assert r["stale"] is True
    assert r["constraints"] == {"max_cases": None, "max_cost_usd": 3.0, "max_runtime_s": None,
                                "pinned_ids": ["b"], "required_tags": ["math"]}
    assert r["point"]["selected_ids"][0] == "b" and r["split_at"] == "2024-02-01"
    assert adjust_shortlist(COMPS, budget={}, request_id=2, latest_request_id=2, **KW)["stale"] is False


def test_accept_curve_response():
    assert accept_curve_response({"request_id": 1}, latest_request_id=2) == {
        "accepted": False, "reason": "stale_response", "request_id": 1, "latest_request_id": 2}
    assert accept_curve_response({"request_id": 2}, latest_request_id=2)["accepted"] is True
