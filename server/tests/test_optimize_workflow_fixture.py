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
    assert build_optimizer_fixture() == build_optimizer_fixture()
    assert len(build_optimizer_fixture()["cases"]) == 5


def test_verify_disclosed_values():
    fx = build_optimizer_fixture()
    before = copy.deepcopy(fx)
    v = verify_optimizer_workflow(fx)
    assert fx == before
    json.dumps(v)
    assert v["totals"] == fx["expected"]
    assert all(v["checks"].values()) and len(v["checks"]) == 7
    assert [(p["max_cases"], p["selected_ids"], p["feasible"], p["training_detected"]) for p in v["curve"]] == [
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
    assert v["infeasible_example"] == {
        "max_cases": 0, "pinned_ids": ["protected"], "required_tags": ["critical"],
        "feasible": False, "reason": "pins_exceed_max_cases",
    }
    assert v["missing_data_example"] == {"case_id": "alpha", "cost_usd": None, "reason": "unknown_cost"}


def test_export_and_reopen():
    exp = export_optimizer_selection()
    assert exp["kind"] == "nimbus-optimizer-workflow-export" and exp["version"] == 1
    assert reopen_optimizer_export(exp) == {
        "stale": False, "reasons": [], "selected_ids": exp["selected_ids"],
        "refreshed_selected_ids": exp["selected_ids"], "missing_case_ids": [],
        "lost_required_tags": [],
    }
    fx = build_optimizer_fixture()
    fx["cases"] = [c for c in fx["cases"] if c["id"] != "protected"]
    r = reopen_optimizer_export(exp, fx)
    assert r["reasons"][:2] == ["missing_cases", "lost_required_tags"]
    assert r["stale"] and r["missing_case_ids"] == ["protected"]


@pytest.mark.parametrize("bad", [None, [], {"kind": "x", "version": 1, "selected_ids": []},
    {"kind": "nimbus-optimizer-workflow-export", "version": 2, "selected_ids": []},
    {"kind": "nimbus-optimizer-workflow-export", "version": 1},
    {"kind": "nimbus-optimizer-workflow-export", "version": 1, "selected_ids": [1]}])
def test_malformed(bad):
    with pytest.raises(ValueError):
        reopen_optimizer_export(bad)


def test_split_boundary_is_heldout():
    fx = build_optimizer_fixture()
    fx["comparisons"][0]["ts"] = fx["split_at"]
    assert verify_optimizer_workflow(fx)["totals"]["heldout_regressions"] == 2
