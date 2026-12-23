"""Export a smoke suite and recheck an optimization report for drift (#120)."""

from __future__ import annotations

import json

import pytest

from nimbus.evals.optimize_export import (
    OptimizeExportError,
    export_smoke_suite,
    recheck_optimization_report,
)

SUITE = {
    "name": "support",
    "cases": [
        {
            "id": "refund",
            "input": "Can I get a refund?",
            "expected": "14 days.",
            "criteria": "Must mention the window.",
            "assert": [{"type": "contains", "value": "14"}],
            "critical": True,
            "category": "billing",
            "tags": ["billing", "refunds"],
        },
        {
            "id": "hours",
            "input": "Sunday hours?",
            "expected": "10am to 6pm.",
            "tags": ["hours"],
        },
        {
            "id": "location",
            "input": "Where are you?",
            "expected": "Lisbon.",
            "category": "company",
        },
    ],
    "repeats": 2,
    "pass_threshold": 0.7,
    "run_config": {"provider": "bedrock", "model_id": "model-a"},
    "variables": {"api_key": "sk-secret", "region": "us-east-1"},
    "arms": [{"name": "reference"}, {"name": "candidate"}],
    "gate": {"min_pass_rate": 0.8},
    "rubric": "Grade strictly.",
}


def test_export_filters_cases_in_suite_order_and_renames_with_smoke_suffix():
    result = export_smoke_suite(SUITE, ["hours", "refund"])
    suite = result["suite"]
    assert suite["name"] == "support-smoke"
    # Suite order, not selection order.
    assert [c["id"] for c in suite["cases"]] == ["refund", "hours"]
    # The source is never mutated.
    assert SUITE["name"] == "support"
    assert len(SUITE["cases"]) == 3


def test_export_preserves_suite_settings_and_redacts_secrets():
    result = export_smoke_suite(SUITE, ["refund"])
    suite = result["suite"]
    assert suite["repeats"] == 2
    assert suite["pass_threshold"] == 0.7
    assert suite["run_config"] == {"provider": "bedrock", "model_id": "model-a"}
    assert suite["arms"] == [{"name": "reference"}, {"name": "candidate"}]
    assert suite["gate"] == {"min_pass_rate": 0.8}
    assert suite["rubric"] == "Grade strictly."
    # The case's assertions, critical flag, category and tags survive.
    case = suite["cases"][0]
    assert case["assert"] == [{"type": "contains", "value": "14"}]
    assert case["critical"] is True
    assert case["category"] == "billing"
    assert case["tags"] == ["billing", "refunds"]
    # Secrets are redacted at any depth.
    assert suite["variables"]["api_key"] == "[redacted]"
    assert suite["variables"]["region"] == "us-east-1"
    assert "sk-secret" not in json.dumps(suite)


def test_export_report_is_versioned_and_separate_from_the_suite():
    result = export_smoke_suite(
        SUITE, ["refund", "hours"], constraints={"max_cases": 5}, source_evaluation_ids=["eval-1"]
    )
    report = result["report"]
    assert report["version"] == 1
    assert report["kind"] == "nimbus-optimization-report"
    assert report["source"]["name"] == "support"
    assert report["source"]["fingerprint"]
    assert set(report["source"]["case_fingerprints"]) == {"refund", "hours", "location"}
    assert report["selected_case_ids"] == ["refund", "hours"]
    assert report["covered_tags"] == ["billing", "hours", "refunds"]
    assert report["constraints"] == {"max_cases": 5}
    assert report["source_evaluation_ids"] == ["eval-1"]
    assert report["created_at"]
    # The report is not inside the suite.
    assert "report" not in result["suite"]


def test_export_refusals_carry_error_codes():
    with pytest.raises(OptimizeExportError) as malformed:
        export_smoke_suite({"name": "x"}, ["a"])
    assert malformed.value.code == "malformed_suite"

    with pytest.raises(OptimizeExportError) as unknown:
        export_smoke_suite(SUITE, ["nope"])
    assert unknown.value.code == "unknown_case"

    with pytest.raises(OptimizeExportError) as empty:
        export_smoke_suite(SUITE, [])
    assert empty.value.code == "empty_selection"


def test_recheck_no_drift_is_current():
    exported = export_smoke_suite(SUITE, ["refund", "hours"])
    result = recheck_optimization_report(exported["report"], SUITE)
    assert result["stale"] is False
    assert result["refresh_offered"] is False
    assert result["reasons"] == []
    assert result["drift"] == {
        "changed_cases": [],
        "missing_cases": [],
        "lost_tag_coverage": [],
        "newly_missed_regressions": [],
        "missing_source_configuration": [],
    }
    assert result["selected_case_ids"] == ["refund", "hours"]


def test_recheck_flags_changed_and_missing_cases():
    exported = export_smoke_suite(SUITE, ["refund", "hours"])
    changed = json.loads(json.dumps(SUITE))
    changed["cases"][0]["expected"] = "30 days."
    changed["cases"] = [c for c in changed["cases"] if c["id"] != "hours"]
    result = recheck_optimization_report(exported["report"], changed)
    assert result["stale"] is True
    assert result["refresh_offered"] is True
    assert result["drift"]["changed_cases"] == ["refund"]
    assert result["drift"]["missing_cases"] == ["hours"]
    codes = {r["code"] for r in result["reasons"]}
    assert codes == {"case_changed", "case_missing"}


def test_recheck_flags_lost_tag_coverage_from_report_constraints():
    exported = export_smoke_suite(
        SUITE, ["refund"], constraints={"required_tags": ["billing", "hours"]}
    )
    result = recheck_optimization_report(exported["report"], SUITE)
    assert result["stale"] is True
    assert result["drift"]["lost_tag_coverage"] == ["hours"]

    # An explicit override replaces the report's constraints.
    result = recheck_optimization_report(exported["report"], SUITE, required_tags=["billing"])
    assert result["drift"]["lost_tag_coverage"] == []
    assert result["stale"] is False


def test_recheck_flags_newly_missed_regressions():
    exported = export_smoke_suite(SUITE, ["refund"])
    # A new comparison where the candidate fails "hours", which the selection
    # (refund only) does not catch.
    new = [{"id": "cmp-1", "reference": {"hours": "passed"}, "candidate": {"hours": "failed"}}]
    result = recheck_optimization_report(exported["report"], SUITE, new_comparisons=new)
    assert result["stale"] is True
    assert result["drift"]["newly_missed_regressions"] == ["cmp-1"]

    # A regression the selection does catch is not missed.
    caught = [{"id": "cmp-2", "reference": {"refund": "passed"}, "candidate": {"refund": "failed"}}]
    result = recheck_optimization_report(exported["report"], SUITE, new_comparisons=caught)
    assert result["drift"]["newly_missed_regressions"] == []


def test_recheck_flags_missing_source_configuration():
    exported = export_smoke_suite(SUITE, ["refund"])
    # A report with no source name cannot be tied back to its suite.
    report = dict(exported["report"])
    report["source"] = {**report["source"], "name": None}
    result = recheck_optimization_report(report, SUITE)
    assert result["drift"]["missing_source_configuration"] == ["name"]
    assert result["stale"] is True

    # A report with no source fingerprint is equally incomplete.
    report = dict(exported["report"])
    report["source"] = {k: v for k, v in report["source"].items() if k != "fingerprint"}
    result = recheck_optimization_report(report, SUITE)
    assert result["drift"]["missing_source_configuration"] == ["fingerprint"]
    assert result["stale"] is True


def test_recheck_refusals_carry_error_codes():
    exported = export_smoke_suite(SUITE, ["refund"])

    with pytest.raises(OptimizeExportError) as malformed:
        recheck_optimization_report({"kind": "something-else"}, SUITE)
    assert malformed.value.code == "malformed_report"

    with pytest.raises(OptimizeExportError) as version:
        recheck_optimization_report({**exported["report"], "version": 99}, SUITE)
    assert version.value.code == "unsupported_report_version"
