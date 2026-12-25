"""``nimbus optimize export`` and ``recheck`` (#120): the files they touch, and exit codes."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
import yaml

from nimbus.cli.main import main

SUITE = """\
name: support
run_config:
  model_id: m1
repeats: 2
pass_threshold: 0.6
min_pass_rate: 0.8
cases:
  - id: greet
    input: Hello there
    expected: hi
    category: ui
  - id: refund
    input: Refund please
    category: api
    assert:
      - type: contains
        value: refund
  - id: bye
    input: bye
    category: api
"""


def run(*argv: str):
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdin=io.StringIO(""), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def export(suite_file: Path, *cases: str, extra: tuple[str, ...] = ()):
    case_args = [value for case in cases for value in ("--case", case)]
    return run("optimize", "export", str(suite_file), *case_args, *extra)


@pytest.fixture
def suite_file(tmp_path: Path) -> Path:
    path = tmp_path / "suite.yaml"
    path.write_text(SUITE, encoding="utf-8")
    return path


def write_report(tmp_path: Path, suite_file: Path, *cases: str) -> Path:
    export(suite_file, *cases, extra=("--required-tag", "ui", "--force"))
    return tmp_path / "suite-smoke.report.json"


# --------------------------------------------------------------------------- export


def test_export_writes_the_smoke_suite_and_report_beside_the_source(suite_file, tmp_path):
    code, out, err = export(
        suite_file,
        "refund",
        "greet",
        extra=("--required-tag", "ui", "--evaluation", "ev-1"),
    )

    assert code == 0
    smoke = tmp_path / "suite-smoke.yaml"
    report_file = tmp_path / "suite-smoke.report.json"
    assert out.splitlines() == [str(smoke), str(report_file)]
    assert "2 of 3 case(s)" in err

    suite = yaml.safe_load(smoke.read_text(encoding="utf-8"))
    assert suite["name"] == "support-smoke"
    assert [case["id"] for case in suite["cases"]] == ["greet", "refund"]
    report = json.loads(report_file.read_text(encoding="utf-8"))
    assert report["kind"] == "nimbus-optimization-report"
    assert report["constraints"] == {"required_tags": ["ui"]}
    assert report["source_evaluation_ids"] == ["ev-1"]


def test_export_never_writes_or_changes_the_source(suite_file):
    before = suite_file.read_bytes()

    export(suite_file, "greet")

    assert suite_file.read_bytes() == before


def test_export_json_prints_the_suite_and_report(suite_file):
    code, out, _ = run("--json", "optimize", "export", str(suite_file), "--case", "bye")

    assert code == 0
    payload = json.loads(out)
    assert payload["suite"]["name"] == "support-smoke"
    assert payload["report"]["selected_case_ids"] == ["bye"]
    assert payload["suite_path"].endswith("suite-smoke.yaml")


def test_export_refuses_to_replace_existing_outputs_without_force(suite_file, tmp_path):
    (tmp_path / "suite-smoke.yaml").write_text("existing\n", encoding="utf-8")

    code, _, err = export(suite_file, "greet")

    assert code == 2
    assert "already exists" in err
    assert (tmp_path / "suite-smoke.yaml").read_text(encoding="utf-8") == "existing\n"
    assert not (tmp_path / "suite-smoke.report.json").exists()


def test_force_replaces_existing_outputs(suite_file, tmp_path):
    (tmp_path / "suite-smoke.yaml").write_text("existing\n", encoding="utf-8")

    code, _, _ = export(suite_file, "greet", extra=("--force",))

    assert code == 0
    assert "support-smoke" in (tmp_path / "suite-smoke.yaml").read_text(encoding="utf-8")


def test_the_source_is_refused_as_an_output_even_with_force(suite_file):
    before = suite_file.read_bytes()

    code, _, err = export(suite_file, "greet", extra=("--out", str(suite_file), "--force"))

    assert code == 2
    assert "never overwritten" in err
    assert suite_file.read_bytes() == before


def test_the_suite_and_report_need_different_paths(suite_file, tmp_path):
    same = str(tmp_path / "out.json")

    code, _, err = export(suite_file, "greet", extra=("--out", same, "--report", same))

    assert code == 2
    assert "different paths" in err


def test_a_json_suite_path_is_written_as_json(suite_file, tmp_path):
    target = tmp_path / "smoke.json"

    code, _, _ = export(
        suite_file,
        "greet",
        extra=("--out", str(target), "--report", str(tmp_path / "r.json")),
    )

    assert code == 0
    assert json.loads(target.read_text(encoding="utf-8"))["name"] == "support-smoke"


def test_an_unknown_case_is_refused_and_nothing_is_written(suite_file, tmp_path):
    code, _, err = export(suite_file, "greet", "nope")

    assert code == 2
    assert "nope" in err
    assert not (tmp_path / "suite-smoke.yaml").exists()


def test_a_suite_file_that_is_not_yaml_is_refused(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text("name: [unclosed\n", encoding="utf-8")

    code, _, err = export(path, "greet")

    assert code == 2
    assert "not valid YAML or JSON" in err


def test_a_suite_file_that_is_not_a_mapping_is_refused(tmp_path):
    path = tmp_path / "list.yaml"
    path.write_text("- a\n- b\n", encoding="utf-8")

    code, _, err = export(path, "a")

    assert code == 2
    assert "mapping" in err


def test_a_missing_suite_file_is_refused(tmp_path):
    code, _, err = export(tmp_path / "missing.yaml", "greet")

    assert code == 2
    assert "missing.yaml" in err


def test_export_needs_at_least_one_case(suite_file):
    with pytest.raises(SystemExit) as exit_info:
        run("optimize", "export", str(suite_file))

    assert exit_info.value.code == 2


# --------------------------------------------------------------------------- recheck


def test_an_unchanged_suite_rechecks_current_and_exits_zero(suite_file, tmp_path):
    report = write_report(tmp_path, suite_file, "greet", "refund")

    code, out, err = run("optimize", "recheck", str(report), "--suite", str(suite_file))

    assert code == 0
    assert out == ""
    assert "report is current" in err


def test_drift_exits_three_and_offers_the_refresh(suite_file, tmp_path):
    report = write_report(tmp_path, suite_file, "greet", "refund")
    changed = tmp_path / "changed.yaml"
    changed.write_text(SUITE.replace("expected: hi", "expected: hello"), encoding="utf-8")

    code, _, err = run("optimize", "recheck", str(report), "--suite", str(changed))

    assert code == 3
    assert "stale: selected cases changed since the report: greet" in err
    assert f"nimbus optimize export {changed} --case greet --case refund" in err


def test_drift_json_is_the_recheck_result(suite_file, tmp_path):
    report = write_report(tmp_path, suite_file, "greet", "refund")
    missing = tmp_path / "missing.yaml"
    missing.write_text(SUITE.replace("  - id: refund", "  - id: refund2"), encoding="utf-8")

    code, out, _ = run("--json", "optimize", "recheck", str(report), "--suite", str(missing))

    payload = json.loads(out)
    assert code == 3
    assert payload["stale"] is True
    assert payload["refresh_offered"] is True
    assert payload["drift"]["missing_cases"] == ["refund"]
    assert payload["selected_case_ids"] == ["greet", "refund"]


def test_require_tag_overrides_the_tags_the_report_recorded(suite_file, tmp_path):
    report = write_report(tmp_path, suite_file, "greet", "refund")

    code, out, _ = run(
        "--json",
        "optimize",
        "recheck",
        str(report),
        "--suite",
        str(suite_file),
        "--require-tag",
        "data",
    )

    assert code == 3
    assert json.loads(out)["drift"]["lost_tag_coverage"] == ["data"]


def test_comparisons_from_a_file_show_newly_missed_regressions(suite_file, tmp_path):
    report = write_report(tmp_path, suite_file, "greet")
    comparisons = tmp_path / "comparisons.json"
    comparisons.write_text(
        json.dumps(
            {
                "comparisons": [
                    {"id": "e9", "reference": {"bye": "passed"}, "candidate": {"bye": "failed"}}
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
        str(suite_file),
        "--comparisons",
        str(comparisons),
    )

    assert code == 3
    assert json.loads(out)["drift"]["newly_missed_regressions"] == ["e9"]


def test_a_comparisons_file_that_is_a_list_also_works(suite_file, tmp_path):
    report = write_report(tmp_path, suite_file, "greet")
    comparisons = tmp_path / "list.json"
    comparisons.write_text(
        json.dumps([{"id": "e9", "reference": {"bye": "passed"}, "candidate": {"bye": "failed"}}]),
        encoding="utf-8",
    )

    code, _, _ = run(
        "optimize",
        "recheck",
        str(report),
        "--suite",
        str(suite_file),
        "--comparisons",
        str(comparisons),
    )

    assert code == 3


@pytest.mark.parametrize("content", ["not json", '{"comparisons": "nope"}', "[1, 2]"])
def test_a_comparisons_file_that_cannot_be_used_is_refused(suite_file, tmp_path, content):
    report = write_report(tmp_path, suite_file, "greet")
    comparisons = tmp_path / "bad.json"
    comparisons.write_text(content, encoding="utf-8")

    code, _, err = run(
        "optimize",
        "recheck",
        str(report),
        "--suite",
        str(suite_file),
        "--comparisons",
        str(comparisons),
    )

    assert code == 2
    assert "--comparisons" in err


def test_a_report_that_is_not_json_is_refused(suite_file, tmp_path):
    report = tmp_path / "report.json"
    report.write_text("{ not json", encoding="utf-8")

    code, _, err = run("optimize", "recheck", str(report), "--suite", str(suite_file))

    assert code == 2
    assert "not valid JSON" in err


def test_a_report_from_another_version_is_refused(suite_file, tmp_path):
    report = write_report(tmp_path, suite_file, "greet")
    document = json.loads(report.read_text(encoding="utf-8"))
    document["version"] = 9
    report.write_text(json.dumps(document), encoding="utf-8")

    code, _, err = run("optimize", "recheck", str(report), "--suite", str(suite_file))

    assert code == 2
    assert "version 9 is not supported" in err


def test_recheck_needs_the_suite_it_checks_against(suite_file, tmp_path):
    report = write_report(tmp_path, suite_file, "greet")

    with pytest.raises(SystemExit) as exit_info:
        run("optimize", "recheck", str(report))

    assert exit_info.value.code == 2


def test_a_suite_path_that_is_a_directory_is_refused(tmp_path):
    code, _, err = export(tmp_path, "greet")

    assert code == 2
    assert "suite" in err


def test_an_output_that_cannot_be_written_fails_the_command(suite_file, tmp_path):
    code, _, err = export(
        suite_file, "greet", extra=("--out", str(tmp_path / "missing-dir" / "smoke.yaml"))
    )

    assert code == 1
    assert "could not write the export" in err


def test_a_recheck_suite_that_is_not_a_mapping_is_refused(suite_file, tmp_path):
    report = write_report(tmp_path, suite_file, "greet")
    listing = tmp_path / "list.yaml"
    listing.write_text("- one\n- two\n", encoding="utf-8")

    code, _, err = run("optimize", "recheck", str(report), "--suite", str(listing))

    assert code == 2
    assert "mapping" in err


def test_a_report_that_cannot_be_read_is_refused(suite_file, tmp_path):
    code, _, err = run(
        "optimize", "recheck", str(tmp_path / "gone.json"), "--suite", str(suite_file)
    )

    assert code == 2
    assert "report" in err and "gone.json" in err
