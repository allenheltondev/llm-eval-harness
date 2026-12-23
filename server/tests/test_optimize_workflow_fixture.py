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
    assert len(build_optimizer_fixture()["cases"]) == 5


def test_verify_disclosed_totals_and_checks():
    fx = build_optimizer_fixture()
    before = copy.deepcopy(fx)
    out = verify_optimizer_workflow(fx)
    assert fx == before
    json.dumps(out)
    assert out["totals"] == fx["expected"]
    assert all(out["checks"].values()) and len(out["checks"]) == 7
    assert out["missed"] == {
        "training_regression_ids": [],
        "heldout_regression_ids": ["hold-1"],
        "missed_case_ids": ["holdout-unique"],
    }
    assert out["infeasible_example"]["max_cases"] == 0
    assert out["missing_data_example"] == {
        "case_id": "alpha",
        "cost_usd": None,
        "reason": "unknown_cost",
    }


def test_curve():
    curve = verify_optimizer_workflow()["curve"]
    assert [p["selected_ids"] for p in curve] == [
        ["protected"],
        ["protected"],
        ["alpha", "protected"],
        ["alpha", "flaky", "protected"],
        ["alpha", "flaky", "protected"],
        ["alpha", "flaky", "protected"],
    ]
    assert [p["feasible"] for p in curve] == [False, True, True, True, True, True]
    assert [p["training_detected"] for p in curve] == [0, 0, 1, 2, 2, 2]
    assert all(p["training_total"] == 2 and p["heldout_missed"] == 1 for p in curve)


def test_export_and_reopen():
    exp = export_optimizer_selection()
    assert set(exp) == {"kind", "version", "selected_ids", "constraints", "split_at", "totals"}
    ok = reopen_optimizer_export(exp)
    assert ok["stale"] is False and ok["reasons"] == []

    fx = build_optimizer_fixture()
    fx["cases"] = [c for c in fx["cases"] if c["id"] != "protected"]
    stale = reopen_optimizer_export(exp, fx)
    assert stale["reasons"] == ["missing_cases", "lost_required_tags"]
    assert stale["missing_case_ids"] == ["protected"]
    assert stale["lost_required_tags"] == ["critical"]


@pytest.mark.parametrize(
    "bad",
    [
        [],
        {"kind": "x", "version": 1, "selected_ids": []},
        {"kind": "nimbus-optimizer-workflow-export", "version": 2, "selected_ids": []},
        {"kind": "nimbus-optimizer-workflow-export", "version": 1},
        {"kind": "nimbus-optimizer-workflow-export", "version": 1, "selected_ids": [1]},
    ],
)
def test_reopen_malformed(bad):
    with pytest.raises(ValueError):
        reopen_optimizer_export(bad)


def test_boundary_split_is_heldout_and_no_padding():
    fx = build_optimizer_fixture()
    fx["comparisons"][0]["ts"] = fx["split_at"]
    out = verify_optimizer_workflow(fx)
    assert out["totals"]["heldout_regressions"] == 2
    assert out["totals"]["selected_ids"] == ["flaky", "protected"]


def test_reopen_selection_changed():
    exp = export_optimizer_selection()
    fx = build_optimizer_fixture()
    fx["constraints"]["max_cases"] = 2
    out = reopen_optimizer_export(exp, fx)
    assert out["reasons"] == ["selection_changed"]
    assert out["refreshed_selected_ids"] == ["alpha", "protected"]
