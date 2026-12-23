"""Tests for #120: smoke suite export and drift recheck."""

import copy
import io
import json

import pytest

from nimbus.cli.main import main
from nimbus.evals.optimize_export import (
    OptimizeExportError,
    export_smoke_suite,
    recheck_optimization_report,
)
from nimbus.evals.schemas import Suite


def suite():
    return {
        "name": "core",
        "run_config": {
            "model_id": "m",
            "max_tokens": 50,
            "api_key": "sk-secret",
            "headers": {"Authorization": "Bearer x"},
        },
        "repeats": 3,
        "pass_threshold": 0.8,
        "variables": {"a": "b"},
        "gate": {"min_pass_rate": 0.9},
        "cases": [
            {
                "id": "a",
                "input": "hi {{a}}",
                "tags": ["x"],
                "critical": True,
                "assert": [{"type": "contains", "value": "hi"}],
            },
            {"id": "b", "input": "yo", "category": "reasoning"},
            {"id": "c", "input": "hey", "tags": ["y"]},
        ],
    }


def test_export_filters_and_preserves():
    src = suite()
    before = copy.deepcopy(src)
    r = export_smoke_suite(src, ["c", "a"], created_at="t", constraints={"required_tags": ["x"]})
    assert src == before
    s = r["suite"]
    assert s["name"] == "core-smoke"
    assert [c["id"] for c in s["cases"]] == ["a", "c"]
    assert s["repeats"] == 3 and s["variables"] == {"a": "b"} and s["gate"] == before["gate"]
    assert s["cases"][0]["assert"] == before["cases"][0]["assert"]
    assert s["run_config"]["max_tokens"] == 50
    assert "sk-secret" not in json.dumps(r) and "Bearer x" not in json.dumps(r)
    rep = r["report"]
    assert rep["version"] == 1 and rep["kind"] == "nimbus-optimization-report"
    assert rep["selected_case_ids"] == ["a", "c"] and rep["covered_tags"] == ["x", "y"]
    assert set(rep["source"]["case_fingerprints"]) == {"a", "c"}


def test_round_trips_through_loader():
    s = suite()
    s["run_config"] = {"model_id": "m"}
    del s["gate"], s["variables"]
    for c in s["cases"]:
        c.pop("tags", None)
    out = export_smoke_suite(s, ["a", "b"])["suite"]
    parsed = Suite.model_validate(json.loads(json.dumps(out)))
    assert [c.id for c in parsed.cases] == ["a", "b"] and parsed.repeats == 3
    assert parsed.cases[0].critical and len(parsed.cases[0].assert_) == 1


@pytest.mark.parametrize(
    "bad,ids,code",
    [
        ("x", ["a"], "malformed_suite"),
        ({"cases": []}, ["a"], "malformed_suite"),
        ({"cases": [{"id": "a"}, {"id": "a"}]}, ["a"], "malformed_suite"),
        (suite(), [], "empty_selection"),
        (suite(), ["zz"], "unknown_case"),
    ],
)
def test_export_refusals(bad, ids, code):
    with pytest.raises(OptimizeExportError) as e:
        export_smoke_suite(bad, ids)
    assert e.value.code == code


def report():
    return export_smoke_suite(suite(), ["a", "c"], constraints={"required_tags": ["x", "y"]})[
        "report"
    ]


def test_recheck_clean():
    r = recheck_optimization_report(report(), suite())
    assert not r["stale"] and not r["refresh_offered"] and r["reasons"] == []


def test_recheck_drift():
    cur = suite()
    cur["cases"][0]["input"] = "changed"
    del cur["cases"][2]
    r = recheck_optimization_report(report(), cur)
    d = r["drift"]
    assert d["changed_cases"] == ["a"] and d["missing_cases"] == ["c"]
    assert d["lost_tag_coverage"] == ["y"]
    assert r["stale"] and r["refresh_offered"]
    assert (
        recheck_optimization_report(report(), cur, required_tags=[])["drift"]["lost_tag_coverage"]
        == []
    )


def test_recheck_new_history_and_missing_source():
    comps = [
        {"id": "k1", "reference": {"b": "passed"}, "candidate": {"b": "failed"}},
        {"id": "k2", "reference": {"a": "passed"}, "candidate": {"a": "failed"}},
    ]
    r = recheck_optimization_report(report(), suite(), new_comparisons=comps)
    assert r["drift"]["newly_missed_regressions"] == ["k1"] and r["stale"]
    rep = report()
    rep["source"] = {}
    r = recheck_optimization_report(rep, suite())
    assert r["drift"]["missing_source_configuration"] == ["name", "fingerprint"] and r["stale"]


def test_recheck_malformed_reports():
    for bad in (None, {}, {"kind": "nimbus-optimization-report", "version": "1"}):
        with pytest.raises(OptimizeExportError) as e:
            recheck_optimization_report(bad, suite())
        assert e.value.code == "malformed_report"
    rep = report()
    rep["version"] = 2
    with pytest.raises(OptimizeExportError) as e:
        recheck_optimization_report(rep, suite())
    assert e.value.code == "unsupported_report_version"


def test_cli_round_trip(tmp_path):
    src = tmp_path / "s.json"
    src.write_text(json.dumps(suite()))
    out, err = io.StringIO(), io.StringIO()
    args = [
        "optimize",
        "export",
        str(src),
        "--select",
        "a,c",
        "--out",
        str(tmp_path / "smoke.json"),
    ]
    assert main(args, stdout=out, stderr=err) == 0
    assert json.loads(src.read_text()) == suite()
    rep = tmp_path / "smoke.report.json"
    assert rep.exists()
    assert main(args, stdout=out, stderr=err) == 2  # refuses to replace existing files
    assert (
        main(
            ["optimize", "export", str(src), "--select", "a", "--out", str(src), "--force"],
            stdout=out,
            stderr=err,
        )
        == 2
    )
    assert json.loads(src.read_text()) == suite()
    assert main(["optimize", "recheck", str(rep), "--suite", str(src)], stdout=out, stderr=err) == 0
    cur = suite()
    cur["cases"][0]["input"] = "z"
    src.write_text(json.dumps(cur))
    assert (
        main(
            ["optimize", "recheck", str(rep), "--suite", str(src), "--json"], stdout=out, stderr=err
        )
        == 1
    )


async def test_routes(client) -> None:
    exported = await client.post(
        "/api/v1/evaluations/optimize-export",
        json={"suite": suite(), "selected_ids": ["a"]},
    )
    assert exported.status_code == 200
    body = exported.json()
    assert body["suite"]["name"] == "core-smoke"
    bad = await client.post(
        "/api/v1/evaluations/optimize-export", json={"suite": suite(), "selected_ids": ["zz"]}
    )
    assert bad.status_code == 400 and "unknown_case" in bad.text
    check = await client.post(
        "/api/v1/evaluations/optimize-recheck", json={"report": body["report"], "suite": suite()}
    )
    assert check.status_code == 200 and check.json()["stale"] is False
