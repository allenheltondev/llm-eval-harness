import copy
import json

import pytest

from nimbus.evals.optimize_workflow_fixture import (
    build_optimizer_fixture,
    export_optimizer_selection,
    reopen_optimizer_export,
    verify_optimizer_workflow,
)


def test_fixture_is_fresh_and_equal():
    a = build_optimizer_fixture()
    a["cases"].clear()
    assert build_optimizer_fixture()["cases"][0]["id"] == "alpha"


def test_verify_disclosed_totals_and_curve():
    fx = build_optimizer_fixture()
    before = copy.deepcopy(fx)
    v = verify_optimizer_workflow(fx)
    assert fx == before
    assert v["totals"] == fx["expected"]
    assert all(v["checks"].values()) and len(v["checks"]) == 7
    assert [
        (p["max_cases"], p["selected_ids"], p["feasible"], p["training_detected"])
        for p in v["curve"]
    ] == [
        (0, ["protected"], False, 0),
        (1, ["protected"], True, 0),
        (2, ["alpha", "protected"], True, 1),
        (3, ["alpha", "flaky", "protected"], True, 2),
        (4, ["alpha", "flaky", "protected"], True, 2),
        (5, ["alpha", "flaky", "protected"], True, 2),
    ]
    assert v["missed"] == {
        "training_regression_ids": [],
        "heldout_regression_ids": ["hold-1"],
        "missed_case_ids": ["holdout-unique"],
    }
    assert v["infeasible_example"]["max_cases"] == 0
    assert v["missing_data_example"] == {
        "case_id": "alpha",
        "cost_usd": None,
        "reason": "unknown_cost",
    }
    json.dumps(v)


def test_split_boundary_is_heldout():
    fx = build_optimizer_fixture()
    fx["comparisons"][0]["ts"] = fx["split_at"]
    assert verify_optimizer_workflow(fx)["totals"]["heldout_regressions"] == 2


def test_export_reopen_roundtrip_and_stale():
    exp = export_optimizer_selection()
    assert set(exp) == {"kind", "version", "selected_ids", "constraints", "split_at", "totals"}
    ok = reopen_optimizer_export(exp)
    assert ok["stale"] is False and ok["reasons"] == []
    fx = build_optimizer_fixture()
    fx["cases"] = [c for c in fx["cases"] if c["id"] != "protected"]
    r = reopen_optimizer_export(exp, fx)
    assert r["reasons"][:2] == ["missing_cases", "lost_required_tags"]
    assert r["missing_case_ids"] == ["protected"] and r["lost_required_tags"] == ["critical"]


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {"kind": "nimbus-optimizer-workflow-export", "version": 2, "selected_ids": []},
        {"kind": "nimbus-optimizer-workflow-export", "version": 1, "selected_ids": [1]},
    ],
)
def test_reopen_rejects_malformed(bad):
    with pytest.raises(ValueError):
        reopen_optimizer_export(bad)
