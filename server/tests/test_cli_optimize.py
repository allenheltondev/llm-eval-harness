"""``nimbus optimize export`` and ``nimbus optimize recheck``: the files around the core (#120).

Every export is read back through the loader ``nimbus eval --suite`` uses, and every
refusal is checked for its exit code and the reason it names. Nothing here calls a
model or touches a history database: neither command needs one.
"""

from __future__ import annotations

import io
import json
import types

import pytest
import yaml

from nimbus import arms as arms_module
from nimbus.cli.main import main
from nimbus.suite_edit import stored_suite, validate_suite_text

SUITE = """\
name: support-basics
run_config:
  model_id: amazon.nova-lite-v1:0
  inference:
    temperature: 0
repeats: 2
pass_threshold: 0.7
rubric: Be correct and brief.
cases:
  - id: refund
    input: Can I get a refund after 20 days?
    expected: Store credit only.
    category: reasoning
    assert:
      - contains: credit
  - id: hours
    input: What time do you open on Sunday?
    criteria: Must say 10am.
    category: api
    critical: true
  - id: ship
    input: Do you ship abroad?
"""


def cli(*argv: str) -> types.SimpleNamespace:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err)
    return types.SimpleNamespace(code=code, out=out.getvalue(), err=err.getvalue())


@pytest.fixture
def suite(tmp_path):
    path = tmp_path / "support.yaml"
    path.write_text(SUITE, encoding="utf-8")
    return path


def export(suite, *cases, **extra):
    argv = ["optimize", "export", str(suite)]
    for case in cases:
        argv += ["--case", case]
    for flag, values in extra.items():
        for value in values:
            argv += [flag, value]
    return cli(*argv)


def smoke_paths(suite):
    return suite.with_name("support-smoke.yaml"), suite.with_name("support-smoke.report.json")


def write_comparisons(tmp_path, document):
    path = tmp_path / "comparisons.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


class TestExport:
    def test_writes_a_smoke_suite_the_loader_accepts_and_a_separate_report(self, suite):
        result = export(suite, "refund", "hours")
        assert result.code == 0, result.err
        assert "smoke suite: 2 of 3 cases" in result.err
        smoke, report = smoke_paths(suite)
        text = smoke.read_text(encoding="utf-8")
        validate_suite_text(text)
        loaded = stored_suite(yaml.safe_load(text))
        assert loaded["name"] == "support-basics-smoke"
        assert [case["id"] for case in loaded["cases"]] == ["refund", "hours"]
        assert loaded["repeats"] == 2 and loaded["pass_threshold"] == 0.7
        assert loaded["run_config"]["model_id"] == "amazon.nova-lite-v1:0"
        assert yaml.safe_load(text)["rubric"] == "Be correct and brief."
        document = json.loads(report.read_text(encoding="utf-8"))
        assert document["kind"] == "nimbus-optimization-report" and document["version"] == 1
        assert document["selected_case_ids"] == ["refund", "hours"]
        assert document["source"]["name"] == "support-basics"

    def test_the_source_is_left_exactly_as_it_was(self, suite):
        before = suite.read_bytes()
        assert export(suite, "refund").code == 0
        assert suite.read_bytes() == before

    def test_json_prints_the_summary_on_stdout(self, suite):
        result = cli("--json", "optimize", "export", str(suite), "--case", "ship")
        assert result.code == 0, result.err
        summary = json.loads(result.out)
        smoke, report = smoke_paths(suite)
        assert summary["suite"] == str(smoke)
        assert summary["report"] == str(report)
        assert summary["selected_case_ids"] == ["ship"]

    def test_explicit_paths_are_honoured_and_json_suites_are_written_as_json(self, suite, tmp_path):
        out = tmp_path / "out" / "smoke.json"
        out.parent.mkdir()
        report = tmp_path / "out" / "why.json"
        result = cli(
            "optimize",
            "export",
            str(suite),
            "--case",
            "refund",
            "--out",
            str(out),
            "--report",
            str(report),
        )
        assert result.code == 0, result.err
        assert json.loads(out.read_text(encoding="utf-8"))["name"] == "support-basics-smoke"
        assert json.loads(report.read_text(encoding="utf-8"))["selected_case_ids"] == ["refund"]

    def test_never_overwrites_an_existing_file_or_the_source(self, suite):
        assert export(suite, "refund").code == 0
        again = export(suite, "refund")
        assert again.code == 2
        assert "already exists" in again.err
        clash = cli("optimize", "export", str(suite), "--case", "refund", "--out", str(suite))
        assert clash.code == 2
        assert "nothing is overwritten" in clash.err
        assert "support-basics" in suite.read_text(encoding="utf-8")

    def test_refuses_outputs_that_share_one_path(self, suite, tmp_path):
        target = tmp_path / "same.yaml"
        result = cli(
            "optimize",
            "export",
            str(suite),
            "--case",
            "refund",
            "--out",
            str(target),
            "--report",
            str(target),
        )
        assert result.code == 2
        assert not target.exists()

    def test_an_empty_selection_is_refused_with_its_code(self, suite):
        result = cli("optimize", "export", str(suite))
        assert result.code == 2
        assert "empty_selection" in result.err
        assert not smoke_paths(suite)[0].exists()

    def test_an_unknown_case_is_refused_and_named(self, suite):
        result = export(suite, "refund", "nope")
        assert result.code == 2
        assert "unknown_case" in result.err and "nope" in result.err
        assert not smoke_paths(suite)[0].exists()

    def test_a_required_tag_nothing_selected_carries_is_refused(self, suite):
        result = export(suite, "ship", **{"--require-tag": ["api"]})
        assert result.code == 2
        assert "uncovered_required_tag" in result.err

    def test_required_tags_and_evaluations_are_recorded_in_the_report(self, suite):
        result = export(suite, "hours", **{"--require-tag": ["api"], "--evaluation": ["ev-1"]})
        assert result.code == 0, result.err
        document = json.loads(smoke_paths(suite)[1].read_text(encoding="utf-8"))
        assert document["constraints"] == {"required_tags": ["api"]}
        assert document["covered_tags"] == ["api"]
        assert document["source_evaluation_ids"] == ["ev-1"]

    def test_a_suite_the_loader_refuses_is_refused_with_the_file_and_field(self, tmp_path):
        bad = tmp_path / "bad.yaml"
        bad.write_text(SUITE.replace("    input: Do you ship abroad?\n", ""), encoding="utf-8")
        result = export(bad, "ship")
        assert result.code == 2
        assert "bad.yaml" in result.err
        assert "cases.2.input" in result.err

    def test_a_suite_with_fields_the_loader_does_not_know_is_refused(self, tmp_path):
        bad = tmp_path / "gated.yaml"
        bad.write_text(SUITE + "gate:\n  min_pass_rate: 0.9\n", encoding="utf-8")
        result = export(bad, "refund")
        assert result.code == 2
        assert "gate" in result.err

    def test_malformed_yaml_is_a_usage_error(self, tmp_path):
        bad = tmp_path / "broken.yaml"
        bad.write_text("name: [unclosed\n", encoding="utf-8")
        result = export(bad, "refund")
        assert result.code == 2
        assert "not valid YAML or JSON" in result.err

    def test_a_suite_that_is_a_list_is_refused(self, tmp_path):
        bad = tmp_path / "list.yaml"
        bad.write_text("- one\n- two\n", encoding="utf-8")
        result = export(bad, "refund")
        assert result.code == 2
        assert "expected a mapping" in result.err

    def test_a_missing_suite_file_is_a_usage_error(self, tmp_path):
        result = export(tmp_path / "absent.yaml", "refund")
        assert result.code == 2
        assert "absent.yaml" in result.err

    def test_a_suite_with_prompt_files_is_written_beside_them_and_still_resolves(self, tmp_path):
        prompts = tmp_path / "prompts"
        prompts.mkdir()
        (prompts / "primary.md").write_text("Be brief.", encoding="utf-8")
        (prompts / "fallback.md").write_text("Be brief and kind.", encoding="utf-8")
        arms_suite = tmp_path / "arms.yaml"
        arms_suite.write_text(
            SUITE
            + "arms:\n"
            + "  - {name: primary, system_prompt_file: prompts/primary.md}\n"
            + "  - {name: fallback, system_prompt_file: prompts/fallback.md}\n",
            encoding="utf-8",
        )
        result = export(arms_suite, "refund")
        assert result.code == 0, result.err
        smoke = tmp_path / "arms-smoke.yaml"
        keys = arms_module.split_file_keys(yaml.safe_load(smoke.read_text(encoding="utf-8")))[1]
        plan = arms_module.expand(keys, tmp_path)
        assert [arm.name for arm in plan.arms] == ["primary", "fallback"]

    def test_prompt_files_are_refused_outside_the_suite_directory(self, tmp_path):
        prompts = tmp_path / "prompts"
        prompts.mkdir()
        (prompts / "primary.md").write_text("Be brief.", encoding="utf-8")
        suite_file = tmp_path / "arms.yaml"
        suite_file.write_text(
            SUITE + "arms:\n  - {name: primary, system_prompt_file: prompts/primary.md}\n"
            "  - {name: other, model_id: m}\n",
            encoding="utf-8",
        )
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        result = cli(
            "optimize",
            "export",
            str(suite_file),
            "--case",
            "refund",
            "--out",
            str(elsewhere / "smoke.yaml"),
            "--report",
            str(elsewhere / "smoke.report.json"),
        )
        assert result.code == 2
        assert "prompt files" in result.err
        assert not (elsewhere / "smoke.yaml").exists()


class TestRecheck:
    def exported(self, suite, *cases, **extra):
        assert export(suite, *cases, **extra).code == 0
        return smoke_paths(suite)[1]

    def test_a_fresh_report_holds_and_exits_zero(self, suite):
        report = self.exported(suite, "refund", "hours")
        result = cli("optimize", "recheck", str(report), str(suite))
        assert result.code == 0, result.err
        assert "fresh" in result.out
        assert "report still holds" in result.err

    def test_a_reworded_case_makes_the_report_stale_and_exits_three(self, suite):
        report = self.exported(suite, "refund", "hours")
        suite.write_text(SUITE.replace("Must say 10am.", "Must say 11am."), encoding="utf-8")
        result = cli("optimize", "recheck", str(report), str(suite))
        assert result.code == 3
        assert "stale" in result.out
        assert "changed cases: hours" in result.out

    def test_json_gives_the_whole_drift_document(self, suite):
        report = self.exported(suite, "refund", "hours")
        suite.write_text(SUITE.replace("Must say 10am.", "Must say noon."), encoding="utf-8")
        result = cli("--json", "optimize", "recheck", str(report), str(suite))
        assert result.code == 3, result.err
        document = json.loads(result.out)
        assert document["stale"] is True and document["refresh_offered"] is True
        assert document["drift"]["changed_cases"] == ["hours"]
        assert document["drift"]["missing_cases"] == []
        assert document["selected_case_ids"] == ["refund", "hours"]

    def test_a_removed_case_is_missing(self, suite):
        report = self.exported(suite, "refund", "hours")
        suite.write_text(
            SUITE.replace("  - id: hours\n", "  - id: hours-gone\n").replace(
                "    criteria: Must say 10am.\n    category: api\n    critical: true\n", ""
            ),
            encoding="utf-8",
        )
        result = cli("--json", "optimize", "recheck", str(report), str(suite))
        assert result.code == 3
        assert json.loads(result.out)["drift"]["missing_cases"] == ["hours"]

    def test_a_relabelled_category_loses_the_tag_it_covered(self, suite):
        report = self.exported(suite, "hours", **{"--require-tag": ["api"]})
        suite.write_text(SUITE.replace("category: api", "category: ui"), encoding="utf-8")
        result = cli("--json", "optimize", "recheck", str(report), str(suite))
        document = json.loads(result.out)
        assert result.code == 3
        assert document["drift"]["changed_cases"] == []
        assert document["drift"]["lost_tag_coverage"] == ["api"]

    def test_the_required_tags_can_be_overridden(self, suite):
        report = self.exported(suite, "hours")
        result = cli(
            "--json", "optimize", "recheck", str(report), str(suite), "--require-tag", "reasoning"
        )
        assert result.code == 3
        assert json.loads(result.out)["drift"]["lost_tag_coverage"] == ["reasoning"]

    def test_new_history_that_a_selected_case_misses_is_reported(self, suite, tmp_path):
        report = self.exported(suite, "hours")
        comparisons = write_comparisons(
            tmp_path,
            [
                {
                    "id": "ev-7",
                    "reference": {"refund": "passed"},
                    "candidate": {"refund": "failed"},
                },
                {"id": "ev-8", "reference": {"hours": "passed"}, "candidate": {"hours": "passed"}},
            ],
        )
        result = cli(
            "--json",
            "optimize",
            "recheck",
            str(report),
            str(suite),
            "--comparisons",
            str(comparisons),
        )
        assert result.code == 3
        assert json.loads(result.out)["drift"]["newly_missed_regressions"] == ["ev-7"]

    def test_comparisons_may_be_wrapped_in_a_mapping(self, suite, tmp_path):
        report = self.exported(suite, "refund")
        comparisons = write_comparisons(
            tmp_path,
            {
                "comparisons": [
                    {
                        "id": "ev-9",
                        "reference": {"refund": "passed"},
                        "candidate": {"refund": "failed"},
                    },
                ]
            },
        )
        result = cli(
            "--json",
            "optimize",
            "recheck",
            str(report),
            str(suite),
            "--comparisons",
            str(comparisons),
        )
        assert json.loads(result.out)["drift"]["newly_missed_regressions"] == []
        assert result.code == 0

    def test_comparisons_that_are_not_a_list_are_a_usage_error(self, suite, tmp_path):
        report = self.exported(suite, "refund")
        comparisons = write_comparisons(tmp_path, {"id": "ev-1"})
        result = cli(
            "optimize", "recheck", str(report), str(suite), "--comparisons", str(comparisons)
        )
        assert result.code == 2
        assert "expected a list of comparisons" in result.err

    def test_a_report_that_is_not_json_or_yaml_is_a_usage_error(self, suite, tmp_path):
        bad = tmp_path / "report.json"
        bad.write_text("{not: [valid", encoding="utf-8")
        result = cli("optimize", "recheck", str(bad), str(suite))
        assert result.code == 2
        assert "not valid YAML or JSON" in result.err

    def test_a_report_from_a_future_version_is_refused(self, suite):
        report = self.exported(suite, "refund")
        document = json.loads(report.read_text(encoding="utf-8"))
        document["version"] = 2
        report.write_text(json.dumps(document), encoding="utf-8")
        result = cli("optimize", "recheck", str(report), str(suite))
        assert result.code == 2
        assert "unsupported_report_version" in result.err

    def test_a_document_that_is_not_an_optimization_report_is_refused(self, suite, tmp_path):
        other = tmp_path / "plan.json"
        other.write_text(json.dumps({"version": 1, "kind": "fallback-plan"}), encoding="utf-8")
        result = cli("optimize", "recheck", str(other), str(suite))
        assert result.code == 2
        assert "malformed_report" in result.err

    def test_a_missing_suite_or_report_is_a_usage_error(self, suite, tmp_path):
        report = self.exported(suite, "refund")
        assert cli("optimize", "recheck", str(report), str(tmp_path / "gone.yaml")).code == 2
        assert cli("optimize", "recheck", str(tmp_path / "gone.json"), str(suite)).code == 2
