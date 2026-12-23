"""Export a smoke suite and recheck a report for drift (#120)."""

from __future__ import annotations

import json
from copy import deepcopy

import pytest
import yaml

from nimbus.cli.main import main
from nimbus.evals.optimize_export import (
    OptimizeExportError,
    export_smoke_suite,
    recheck_optimization_report,
)

SUITE = {
    "name": "support",
    "run_config": {"model_id": "model-a", "api_key": "super-secret"},
    "cases": [
        {
            "id": "refund",
            "input": "Can I get a refund?",
            "expected": "14 days.",
            "tags": ["billing"],
        },
        {
            "id": "hours",
            "input": "Sunday hours?",
            "criteria": "Must say 10am.",
            "tags": ["ui"],
        },
        {
            "id": "returns",
            "input": "How do returns work?",
            "assert": [{"type": "contains", "value": "30"}],
        },
    ],
    "repeats": 2,
    "pass_threshold": 0.7,
    "variables": {"store": "shoe-store"},
    "arms": [{"name": "primary", "model_id": "model-a"}],
    "gate": {"min_pass_rate": 0.8},
    "rubric": "Grade strictly.",
}


def test_export_filters_to_selected_cases_in_suite_order_and_renames() -> None:
    result = export_smoke_suite(SUITE, ["returns", "refund"])
    suite = result["suite"]
    assert suite["name"] == "support-smoke"
    # Suite order, not the order the ids were given in.
    assert [case["id"] for case in suite["cases"]] == ["refund", "returns"]
    # Settings are preserved.
    assert suite["repeats"] == 2
    assert suite["pass_threshold"] == 0.7
    assert suite["variables"] == {"store": "shoe-store"}
    assert suite["arms"] == [{"name": "primary", "model_id": "model-a"}]
    assert suite["gate"] == {"min_pass_rate": 0.8}
    assert suite["rubric"] == "Grade strictly."
    # The case definitions are preserved whole.
    assert suite["cases"][0]["expected"] == "14 days."
    assert suite["cases"][1]["assert"] == [{"type": "contains", "value": "30"}]


def test_export_redacts_secrets_and_never_mutates_the_source() -> None:
    original = deepcopy(SUITE)
    result = export_smoke_suite(SUITE, ["refund"])
    assert result["suite"]["run_config"]["api_key"] == "[redacted]"
    assert original == SUITE


def test_export_report_is_versioned_and_separate() -> None:
    result = export_smoke_suite(
        SUITE,
        ["refund", "hours"],
        constraints={"required_tags": ["billing"]},
        created_at="2026-01-01T00:00:00+00:00",
        source_evaluation_ids=["eval-1", "eval-2"],
    )
    report = result["report"]
    assert report["version"] == 1
    assert report["kind"] == "nimbus-optimization-report"
    assert report["created_at"] == "2026-01-01T00:00:00+00:00"
    assert report["source"]["name"] == "support"
    assert report["source"]["fingerprint"]
    assert set(report["source"]["case_fingerprints"]) == {"refund", "hours", "returns"}
    assert report["selected_case_ids"] == ["refund", "hours"]
    assert report["covered_tags"] == ["billing", "ui"]
    assert report["constraints"] == {"required_tags": ["billing"]}
    assert report["source_evaluation_ids"] == ["eval-1", "eval-2"]
    # The report is JSON-able on its own.
    json.dumps(report)


def test_export_refusals_carry_codes() -> None:
    with pytest.raises(OptimizeExportError) as empty:
        export_smoke_suite(SUITE, [])
    assert empty.value.code == "empty_selection"
    with pytest.raises(OptimizeExportError) as unknown:
        export_smoke_suite(SUITE, ["no-such-case"])
    assert unknown.value.code == "unknown_case"
    with pytest.raises(OptimizeExportError) as malformed:
        export_smoke_suite({"cases": "not-a-list"}, ["refund"])
    assert malformed.value.code == "malformed_suite"
    with pytest.raises(OptimizeExportError) as no_cases:
        export_smoke_suite({"name": "x"}, ["refund"])
    assert no_cases.value.code == "malformed_suite"


def test_recheck_no_drift_is_current() -> None:
    report = export_smoke_suite(SUITE, ["refund", "hours"])["report"]
    result = recheck_optimization_report(report, SUITE)
    assert result["stale"] is False
    assert result["refresh_offered"] is False
    assert result["reasons"] == []
    assert result["drift"] == {
        "changed_cases": [],
        "missing_cases": [],
        "lost_tag_coverage": [],
        "newly_missed_regressions": [],
        "missing_source_configuration": False,
    }
    assert result["selected_case_ids"] == ["refund", "hours"]


def test_recheck_flags_changed_and_missing_cases() -> None:
    report = export_smoke_suite(SUITE, ["refund", "hours"])["report"]
    changed = deepcopy(SUITE)
    changed["cases"][0]["input"] = "A different question?"
    changed["cases"] = changed["cases"][:1] + changed["cases"][2:]  # drop "hours"
    result = recheck_optimization_report(report, changed)
    assert result["stale"] is True
    assert result["refresh_offered"] is True
    assert result["drift"]["changed_cases"] == ["refund"]
    assert result["drift"]["missing_cases"] == ["hours"]
    assert result["reasons"] == ["changed_cases", "missing_cases"]


def test_recheck_flags_lost_tag_coverage_from_constraints_and_override() -> None:
    report = export_smoke_suite(
        SUITE, ["refund"], constraints={"required_tags": ["billing", "ui"]}
    )["report"]
    # "ui" was never covered by the selection: it is lost.
    result = recheck_optimization_report(report, SUITE)
    assert result["drift"]["lost_tag_coverage"] == ["ui"]
    # An override replaces the constraints' list.
    overridden = recheck_optimization_report(report, SUITE, required_tags=["billing"])
    assert overridden["drift"]["lost_tag_coverage"] == []
    assert overridden["stale"] is False


def test_recheck_flags_newly_missed_regressions_only_when_no_selected_case_catches() -> None:
    report = export_smoke_suite(SUITE, ["refund"])["report"]
    caught = {"id": "c1", "reference": {"refund": "passed"}, "candidate": {"refund": "failed"}}
    missed = {"id": "c2", "reference": {"hours": "passed"}, "candidate": {"hours": "failed"}}
    result = recheck_optimization_report(report, SUITE, new_comparisons=[caught, missed])
    assert result["drift"]["newly_missed_regressions"] == [
        {"comparison_id": "c2", "cases": ["hours"]}
    ]
    assert result["stale"] is True
    # A regression on a case the current suite no longer defines is missed too.
    gone = {"id": "c3", "reference": {"legacy": "passed"}, "candidate": {"legacy": "failed"}}
    result = recheck_optimization_report(report, SUITE, new_comparisons=[gone])
    assert result["drift"]["newly_missed_regressions"] == [
        {"comparison_id": "c3", "cases": ["legacy"]}
    ]


def test_recheck_flags_missing_source_configuration() -> None:
    report = export_smoke_suite(SUITE, ["refund"])["report"]
    report["source"]["fingerprint"] = None
    result = recheck_optimization_report(report, SUITE)
    assert result["drift"]["missing_source_configuration"] is True
    assert result["stale"] is True


def test_recheck_refusals_carry_codes() -> None:
    with pytest.raises(OptimizeExportError) as malformed:
        recheck_optimization_report({"version": 1}, SUITE)
    assert malformed.value.code == "malformed_report"
    with pytest.raises(OptimizeExportError) as version:
        recheck_optimization_report({"version": 2, "kind": "nimbus-optimization-report"}, SUITE)
    assert version.value.code == "unsupported_report_version"
    with pytest.raises(OptimizeExportError) as kind:
        recheck_optimization_report(
            {"version": 1, "kind": "something-else"}, SUITE
        )
    assert kind.value.code == "malformed_report"


def test_exported_suite_round_trips_through_the_suite_loader() -> None:
    from nimbus.suite_edit import stored_suite

    # A suite the strict loader accepts: no file-only keys, no secrets.
    valid = {
        "name": "support",
        "run_config": {"model_id": "model-a"},
        "cases": [
            {"id": "refund", "input": "Can I get a refund?", "expected": "14 days."},
            {
                "id": "returns",
                "input": "How do returns work?",
                "assert": [{"type": "contains", "value": "30"}],
            },
            {"id": "hours", "input": "Sunday hours?", "criteria": "Must say 10am."},
        ],
        "repeats": 2,
        "pass_threshold": 0.7,
        "rubric": "Grade strictly.",
    }
    result = export_smoke_suite(valid, ["refund", "returns"])
    stored = stored_suite(yaml.safe_load(yaml.dump(result["suite"])))
    assert [case["id"] for case in stored["cases"]] == ["refund", "returns"]
    assert stored["name"] == "support-smoke"
    assert stored["repeats"] == 2
    assert stored["cases"][1]["assert"][0]["type"] == "contains"
    assert stored["cases"][1]["assert"][0]["value"] == "30"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def test_cli_export_and_recheck(tmp_path) -> None:
    suite_path = tmp_path / "suite.yaml"
    suite_path.write_text(yaml.dump(SUITE), encoding="utf-8")
    out_suite = tmp_path / "smoke.yaml"
    out_report = tmp_path / "report.json"

    import io

    out, err = io.StringIO(), io.StringIO()
    code = main(
        [
            "optimize", "export",
            "--suite", str(suite_path),
            "--case", "refund", "--case", "hours",
            "--out-suite", str(out_suite),
            "--out-report", str(out_report),
            "--required-tag", "billing",
            "--json",
        ],
        stdout=out,
        stderr=err,
    )
    assert code == 0
    payload = json.loads(out.getvalue())
    assert payload["suite"]["name"] == "support-smoke"
    assert payload["suite"]["run_config"]["api_key"] == "[redacted]"
    assert json.loads(out_report.read_text(encoding="utf-8"))["version"] == 1

    out, err = io.StringIO(), io.StringIO()
    code = main(
        ["optimize", "recheck", "--report", str(out_report), "--suite", str(suite_path), "--json"],
        stdout=out,
        stderr=err,
    )
    assert code == 0
    assert json.loads(out.getvalue())["stale"] is False

    # A changed suite makes the recheck stale with exit 3.
    changed = deepcopy(SUITE)
    changed["cases"][0]["input"] = "Changed."
    changed_path = tmp_path / "changed.yaml"
    changed_path.write_text(yaml.dump(changed), encoding="utf-8")
    out, err = io.StringIO(), io.StringIO()
    code = main(
        ["optimize", "recheck", "--report", str(out_report), "--suite", str(changed_path)],
        stdout=out,
        stderr=err,
    )
    assert code == 3
    assert "STALE" in err.getvalue()
