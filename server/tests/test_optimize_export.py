"""Tests for #120: smoke suite export and drift recheck."""

import copy
import json

import pytest

from nimbus.cli.main import main
from nimbus.evals.optimize_export import (
    OptimizeExportError,
    export_smoke_suite,
    recheck_optimization_report,
)

SUITE = {
    "name": "core",
    "repeats": 2,
    "pass_threshold": 0.8,
    "run_config": {
        "model": "m",
        "max_tokens": 50,
        "api_key": "sk-x",
        "headers": {"Authorization": "Bearer abc"},
    },
    "variables": {"who": "bob"},
    "gate": {"min_pass_rate": 0.9},
    "cases": [
        {
            "id": "a",
            "input": "hi {who}",
            "expected": "x",
            "assert": [{"type": "contains", "value": "x"}],
            "tags": ["t1"],
        },
        {"id": "b", "input": "yo", "expected": "y", "category": "c2"},
        {"id": "c", "input": "hey", "expected": "z", "tags": ["t1", "t3"], "critical": True},
    ],
}


def code(fn, *a, **k):
    with pytest.raises(OptimizeExportError) as e:
        fn(*a, **k)
    return e.value.code


def test_export_filters_preserves_and_redacts():
    before = copy.deepcopy(SUITE)
    out = export_smoke_suite(SUITE, ["c", "a"], created_at="t")
    assert before == SUITE
    suite, report = out["suite"], out["report"]
    assert suite["name"] == "core-smoke"
    assert [c["id"] for c in suite["cases"]] == ["a", "c"]
    assert suite["cases"][0]["assert"] == SUITE["cases"][0]["assert"]
    assert (
        suite["repeats"] == 2
        and suite["gate"] == SUITE["gate"]
        and suite["variables"] == SUITE["variables"]
    )
    assert suite["run_config"]["max_tokens"] == 50
    assert "sk-x" not in json.dumps(out) and "abc" not in json.dumps(out)
    assert report["version"] == 1 and report["kind"] == "nimbus-optimization-report"
    assert report["selected_case_ids"] == ["a", "c"]
    assert report["covered_tags"] == ["t1", "t3"]
    assert set(report["source"]["case_fingerprints"]) == {"a", "b", "c"}


def test_refusals():
    assert code(export_smoke_suite, [], ["a"]) == "malformed_suite"
    assert code(export_smoke_suite, SUITE, []) == "empty_selection"
    assert code(export_smoke_suite, SUITE, ["zz"]) == "unknown_case"
    report = export_smoke_suite(SUITE, ["a"])["report"]
    assert code(recheck_optimization_report, {}, SUITE) == "malformed_report"
    assert (
        code(recheck_optimization_report, {**report, "version": 2}, SUITE)
        == "unsupported_report_version"
    )


def test_recheck_clean_then_drift():
    report = export_smoke_suite(SUITE, ["a", "c"], constraints={"required_tags": ["t1", "t3"]})[
        "report"
    ]
    clean = recheck_optimization_report(report, SUITE)
    assert not clean["stale"] and not clean["refresh_offered"] and clean["reasons"] == []
    cur = copy.deepcopy(SUITE)
    cur["cases"][0]["input"] = "changed"
    del cur["cases"][2]
    cmp = {"id": "n1", "reference": {"b": "passed"}, "candidate": {"b": "failed"}}
    res = recheck_optimization_report(report, cur, new_comparisons=[cmp])
    d = res["drift"]
    assert d["changed_cases"] == ["a"] and d["missing_cases"] == ["c"]
    assert d["lost_tag_coverage"] == ["t3"] and d["newly_missed_regressions"] == ["n1"]
    assert res["stale"] and res["refresh_offered"]


def test_regression_caught_by_selected_case_is_not_missed():
    report = export_smoke_suite(SUITE, ["a"])["report"]
    cmp = {"reference": {"a": "passed"}, "candidate": {"a": "failed"}}
    assert not recheck_optimization_report(report, SUITE, new_comparisons=[cmp])["stale"]


def test_missing_source_configuration():
    report = export_smoke_suite(SUITE, ["a"])["report"]
    report["source"].pop("name")
    report["source"]["fingerprint"] = ""
    res = recheck_optimization_report(report, SUITE)
    assert res["drift"]["missing_source_configuration"] == ["name", "fingerprint"] and res["stale"]


def test_cli_round_trip_never_overwrites(tmp_path, capsys):
    src = tmp_path / "s.json"
    src.write_text(json.dumps(SUITE))
    out, rep = tmp_path / "smoke.json", tmp_path / "rep.json"
    argv = [
        "optimize",
        "export",
        "--suite",
        str(src),
        "--case",
        "a",
        "--out",
        str(out),
        "--report",
        str(rep),
    ]
    assert main(argv) == 0
    assert json.loads(src.read_text()) == SUITE
    assert json.loads(out.read_text())["cases"][0]["id"] == "a"
    assert main(argv) == 2  # exists: not overwritten
    assert main(["optimize", "recheck", "--report", str(rep), "--suite", str(src)]) == 0
    other = tmp_path / "o.json"
    other.write_text(json.dumps({**SUITE, "cases": SUITE["cases"][1:]}))
    assert main(["optimize", "recheck", "--report", str(rep), "--suite", str(other)]) == 3
