"""``nimbus optimize export`` and ``nimbus optimize recheck`` (#120)."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
import yaml

from nimbus.cli.main import main
from nimbus.evals.optimize_export import REPORT_KIND
from nimbus.evals.schemas import Suite

SUITE = """\
name: support
run_config:
  provider: bedrock
  model_id: model-a
  inference:
    max_tokens: 256
repeats: 2
pass_threshold: 0.8
cases:
  - id: refund
    input: Can I get a refund?
    expected: 14 days.
    assert:
      - contains: 14 days
    category: api
  - id: hours
    input: Sunday hours?
    criteria: Must say 10am.
  - id: shipping
    input: Ship to Canada?
    category: data
"""


def run(*argv: str):
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def suite(tmp_path: Path) -> Path:
    path = tmp_path / "support.yaml"
    path.write_text(SUITE, encoding="utf-8")
    return path


def export(suite: Path, *cases: str, extra: tuple[str, ...] = ()):
    argv = ["optimize", "export", str(suite)]
    for case in cases:
        argv += ["--case", case]
    return run(*argv, *extra)


def test_export_writes_a_runnable_smoke_suite_and_a_separate_report(suite: Path):
    code, _, err = export(suite, "refund", "hours")

    assert code == 0, err
    smoke_path = suite.with_name("support-smoke.yaml")
    report_path = suite.with_name("support-smoke.report.json")
    smoke = yaml.safe_load(smoke_path.read_text(encoding="utf-8"))
    report = json.loads(report_path.read_text(encoding="utf-8"))

    assert smoke["name"] == "support-smoke"
    assert [case["id"] for case in smoke["cases"]] == ["refund", "hours"]
    assert smoke["cases"][0]["assert"] == [{"contains": "14 days"}]
    assert smoke["repeats"] == 2 and smoke["pass_threshold"] == 0.8
    Suite.model_validate(smoke)
    assert report["kind"] == REPORT_KIND and report["version"] == 1
    assert report["selected_case_ids"] == ["refund", "hours"]


def test_export_never_writes_over_the_source(suite: Path):
    before = suite.read_bytes()

    code, _, err = export(suite, "refund", extra=("-o", str(suite)))

    assert code == 1
    assert "refusing to write over the source suite" in err
    assert suite.read_bytes() == before


def test_export_refuses_existing_outputs_unless_forced(suite: Path):
    assert export(suite, "refund")[0] == 0
    first = suite.with_name("support-smoke.yaml").read_text(encoding="utf-8")

    code, _, err = export(suite, "hours")
    assert code == 1
    assert "already exists; pass --force" in err
    assert suite.with_name("support-smoke.yaml").read_text(encoding="utf-8") == first

    assert export(suite, "hours", extra=("--force",))[0] == 0
    assert "hours" in suite.with_name("support-smoke.yaml").read_text(encoding="utf-8")


def test_an_unknown_case_is_refused_with_its_code(suite: Path):
    code, _, err = export(suite, "refund", "nope")

    assert code == 1
    assert "unknown_case" in err and "nope" in err


def test_a_malformed_suite_is_refused(tmp_path: Path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("cases: []\n", encoding="utf-8")

    code, _, err = export(bad, "refund")

    assert code == 1
    assert "malformed_suite" in err


def test_json_output_names_the_files_written(suite: Path):
    code, out, _ = run("--json", "optimize", "export", str(suite), "--case", "hours")

    assert code == 0
    payload = json.loads(out)
    assert payload["type"] == "optimize_export"
    assert payload["selected_case_ids"] == ["hours"]
    assert Path(payload["suite"]).exists() and Path(payload["report"]).exists()


def test_a_fresh_report_rechecks_clean(suite: Path):
    export(suite, "refund", "hours", extra=("--required-tag", "api"))
    report = suite.with_name("support-smoke.report.json")

    code, _, err = run("optimize", "recheck", str(report), "--suite", str(suite))

    assert code == 0, err
    assert "report is current; 2 selected case(s) unchanged" in err


def test_a_changed_case_is_stale_with_exit_three(suite: Path):
    export(suite, "refund")
    report = suite.with_name("support-smoke.report.json")
    suite.write_text(
        suite.read_text(encoding="utf-8").replace("14 days.", "30 days."), encoding="utf-8"
    )

    code, _, err = run("optimize", "recheck", str(report), "--suite", str(suite))

    assert code == 3
    assert "stale: selected case(s) changed since the export: refund" in err
    assert "refresh offered" in err


def test_lost_required_tags_are_drift(suite: Path):
    export(suite, "refund", extra=("--required-tag", "data"))
    report = suite.with_name("support-smoke.report.json")

    code, out, _ = run("--json", "optimize", "recheck", str(report), "--suite", str(suite))

    assert code == 3
    payload = json.loads(out)
    assert payload["drift"]["lost_tag_coverage"] == ["data"]
    assert payload["refresh_offered"] is True


def test_new_history_with_a_missed_regression_is_stale(suite: Path, tmp_path: Path):
    export(suite, "hours")
    report = suite.with_name("support-smoke.report.json")
    comparisons = tmp_path / "comparisons.json"
    comparisons.write_text(
        json.dumps(
            {
                "comparisons": [
                    {
                        "id": "eval-9",
                        "reference": {"refund": "passed"},
                        "candidate": {"refund": "failed"},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    code, out, _ = run(
        "--json",
        "optimize",
        "recheck",
        str(report),
        "--suite",
        str(suite),
        "--comparisons",
        str(comparisons),
    )

    assert code == 3
    assert json.loads(out)["drift"]["newly_missed_regressions"] == ["eval-9"]


def test_a_report_that_is_not_json_is_refused(suite: Path, tmp_path: Path):
    report = tmp_path / "report.json"
    report.write_text("{not json", encoding="utf-8")

    code, _, err = run("optimize", "recheck", str(report), "--suite", str(suite))

    assert code == 1
    assert "not valid JSON" in err


def test_a_newer_report_version_is_refused(suite: Path):
    export(suite, "hours")
    report = suite.with_name("support-smoke.report.json")
    document = json.loads(report.read_text(encoding="utf-8"))
    document["version"] = 2
    report.write_text(json.dumps(document), encoding="utf-8")

    code, _, err = run("optimize", "recheck", str(report), "--suite", str(suite))

    assert code == 1
    assert "unsupported_report_version" in err


def test_a_comparisons_file_that_is_not_a_list_is_refused(suite: Path, tmp_path: Path):
    export(suite, "hours")
    report = suite.with_name("support-smoke.report.json")
    comparisons = tmp_path / "comparisons.json"
    comparisons.write_text('{"nope": 1}', encoding="utf-8")

    code, _, err = run(
        "optimize", "recheck", str(report), "--suite", str(suite), "--comparisons", str(comparisons)
    )

    assert code == 1
    assert "expected a list of comparisons" in err
