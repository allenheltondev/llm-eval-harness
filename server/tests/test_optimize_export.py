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
    "run_config": {"model": "m", "max_tokens": 50, "api_key": "sk-1"},
    "variables": {"x": "1"},
    "arms": [{"name": "a", "headers": {"Authorization": "Bearer abc"}}],
    "gate": {"min_pass_rate": 0.9},
    "cases": [
        {"id": "a", "input": "hi", "expected": "e", "assert": [{"type": "contains"}], "tags": ["t1"]},
        {"id": "b", "input": "yo", "expected": "e", "category": "c1"},
        {"id": "c", "input": "x", "expected": "e", "tags": ["t2"]},
    ],
}


def test_export_preserves_and_redacts():
    src = copy.deepcopy(SUITE)
    r = export_smoke_suite(src, ["c", "a"], created_at="t")
    assert src == SUITE
    s = r["suite"]
    assert s["name"] == "core-smoke"
    assert [c["id"] for c in s["cases"]] == ["a", "c"]
    assert s["cases"][0]["assert"] == [{"type": "contains"}]
    assert s["repeats"] == 2 and s["variables"] == {"x": "1"} and s["gate"] == SUITE["gate"]
    assert s["run_config"]["max_tokens"] == 50
    assert "sk-1" not in json.dumps(r) and "abc" not in json.dumps(r)
    rep = r["report"]
    assert rep["version"] == 1 and rep["covered_tags"] == ["t1", "t2"]
    assert set(rep["source"]["case_fingerprints"]) == {"a", "c"}


@pytest.mark.parametrize(
    "suite,ids,code",
    [
        ([], ["a"], "malformed_suite"),
        ({"cases": [{"id": "a"}, {"id": "a"}]}, ["a"], "malformed_suite"),
        (SUITE, ["zzz"], "unknown_case"),
        (SUITE, [], "empty_selection"),
    ],
)
def test_export_refusals(suite, ids, code):
    with pytest.raises(OptimizeExportError) as e:
        export_smoke_suite(suite, ids)
    assert e.value.code == code


def _report(**kw):
    return export_smoke_suite(SUITE, ["a", "c"], constraints={"required_tags": ["t1", "t2"]}, **kw)["report"]


def test_recheck_clean():
    r = recheck_optimization_report(_report(), SUITE)
    assert not r["stale"] and not r["refresh_offered"] and r["selected_case_ids"] == ["a", "c"]


def test_recheck_drift():
    cur = copy.deepcopy(SUITE)
    cur["cases"][0]["input"] = "changed"
    del cur["cases"][2]
    r = recheck_optimization_report(_report(), cur)
    assert r["stale"] and r["refresh_offered"]
    assert r["drift"]["changed_cases"] == ["a"]
    assert r["drift"]["missing_cases"] == ["c"]
    assert r["drift"]["lost_tag_coverage"] == ["t2"]
    assert recheck_optimization_report(_report(), cur, required_tags=[])["drift"]["lost_tag_coverage"] == []


def test_recheck_new_history_and_source_config():
    comps = [
        {"id": "k1", "reference": {"a": "passed", "b": "passed"}, "candidate": {"a": "passed", "b": "failed"}},
        {"id": "k2", "reference": {"a": "passed"}, "candidate": {"a": "failed"}},
    ]
    r = recheck_optimization_report(_report(), SUITE, new_comparisons=comps)
    assert r["drift"]["newly_missed_regressions"] == ["k1"]
    rep = _report()
    rep["source"].pop("name")
    rep["source"].pop("fingerprint")
    r = recheck_optimization_report(rep, SUITE)
    assert r["stale"] and r["drift"]["missing_source_configuration"] == ["source.name", "source.fingerprint"]


def test_malformed_reports():
    for bad in (None, {}, {"kind": "nimbus-optimization-report", "version": 1}):
        with pytest.raises(OptimizeExportError) as e:
            recheck_optimization_report(bad, SUITE)
        assert e.value.code == "malformed_report"
    rep = _report()
    rep["version"] = 2
    with pytest.raises(OptimizeExportError) as e:
        recheck_optimization_report(rep, SUITE)
    assert e.value.code == "unsupported_report_version"


def test_cli_roundtrip(tmp_path, capsys):
    src = tmp_path / "s.json"
    src.write_text(json.dumps(SUITE))
    out, rep = tmp_path / "o.json", tmp_path / "r.json"
    base = ["optimize", "export", str(src), "--case", "a", "--out", str(out), "--report", str(rep)]
    assert main([*base, "--required-tag", "t1"]) == 0
    assert json.loads(src.read_text()) == SUITE
    assert json.loads(out.read_text())["name"] == "core-smoke"
    assert main(base) == 2  # exists
    assert main(["optimize", "export", str(src), "--case", "a", "--out", str(src), "--report", str(rep)]) == 2
    assert main(["optimize", "recheck", str(rep), str(src)]) == 0
    changed = json.loads(src.read_text())
    changed["cases"][0]["input"] = "z"
    src.write_text(json.dumps(changed))
    assert main(["optimize", "recheck", str(rep), str(src), "--json"]) == 1
