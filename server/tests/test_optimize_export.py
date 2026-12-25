"""Smoke-suite export and drift recheck for suite optimization (#120)."""

from __future__ import annotations

import copy
from datetime import UTC, datetime

import pytest

from nimbus.evals.optimize_export import (
    REPORT_KIND,
    OptimizeExportError,
    export_smoke_suite,
    recheck_optimization_report,
)
from nimbus.evals.schemas import Suite

CREATED = datetime(2026, 12, 1, tzinfo=UTC)


def source_suite(**overrides):
    suite = {
        "name": "support",
        "run_config": {
            "provider": "bedrock",
            "model_id": "model-a",
            "inference": {"temperature": 0.2, "max_tokens": 256},
        },
        "repeats": 3,
        "pass_threshold": 0.8,
        "min_pass_rate": 0.75,
        "rubric": "Answers must be accurate.",
        "cases": [
            {
                "id": "refund",
                "input": "Can I get a refund?",
                "expected": "14 days.",
                "assert": [{"contains": "14 days"}],
                "critical": True,
                "category": "api",
                "tags": ["billing"],
            },
            {"id": "hours", "input": "Sunday hours?", "criteria": "Must say 10am."},
            {"id": "shipping", "input": "Ship to Canada?", "category": "api"},
        ],
        "variables": {"region": "eu-west-1"},
        "arms": [{"name": "primary", "model_id": "model-a"}],
    }
    suite.update(overrides)
    return suite


def loadable(suite):
    """The suite as the loader sees it: the request-level and extra keys split off."""
    keys = {"rubric", "grader", "panel", "max_cost_usd", "variables", "arms", "matrix"}
    probe = {k: v for k, v in suite.items() if k not in keys}
    probe["cases"] = [{k: v for k, v in c.items() if k != "tags"} for c in suite["cases"]]
    return Suite.model_validate(probe)


def export(suite=None, selected=("hours", "refund"), **kwargs):
    kwargs.setdefault("created_at", CREATED)
    return export_smoke_suite(
        suite if suite is not None else source_suite(),
        None if selected is None else list(selected),
        **kwargs,
    )


def refusal_code(callable_, *args, **kwargs):
    with pytest.raises(OptimizeExportError) as caught:
        callable_(*args, **kwargs)
    return caught.value.code


# --- export -----------------------------------------------------------------


def test_export_keeps_selected_cases_in_suite_order_and_renames_the_suite():
    result = export()

    assert result["suite"]["name"] == "support-smoke"
    assert [case["id"] for case in result["suite"]["cases"]] == ["refund", "hours"]
    assert result["report"]["selected_case_ids"] == ["refund", "hours"]


def test_export_preserves_assertions_repeats_variables_arms_gate_and_rubric():
    suite = source_suite()
    smoke = export(suite)["suite"]

    refund = smoke["cases"][0]
    assert refund["assert"] == [{"contains": "14 days"}]
    assert refund["critical"] is True
    assert smoke["repeats"] == 3
    assert smoke["pass_threshold"] == 0.8
    assert smoke["min_pass_rate"] == 0.75
    assert smoke["variables"] == {"region": "eu-west-1"}
    assert smoke["arms"] == [{"name": "primary", "model_id": "model-a"}]
    assert smoke["rubric"] == "Answers must be accurate."
    assert smoke["run_config"] == suite["run_config"]


def test_the_exported_suite_round_trips_through_the_loader():
    smoke = export()["suite"]

    loaded = loadable(smoke)

    assert loaded.name == "support-smoke"
    assert loaded.repeats == 3
    assert [entry.type for entry in loaded.cases[0].assert_] == ["contains"]
    assert loaded.cases[0].assert_[0].model_dump()["value"] == "14 days"
    assert loaded.run_config.inference.max_tokens == 256


def test_the_input_and_the_source_are_never_mutated():
    suite = source_suite()
    before = copy.deepcopy(suite)

    result = export(suite)
    result["suite"]["cases"][0]["input"] = "changed in the copy"

    assert suite == before


def test_secret_keys_are_redacted_and_never_exported():
    suite = source_suite(
        variables={
            "api_key": "sk-live-123",
            "headers": {"Authorization": "Bearer abc", "X-Api-Key": "k-9"},
            "db_password": "hunter2",
            "access_token": "tok-value-zz",
        }
    )

    result = export(suite)
    text = repr(result)

    for secret in ("sk-live-123", "Bearer abc", "k-9", "hunter2", "tok-value-zz"):
        assert secret not in text
    assert result["suite"]["variables"]["api_key"] == "[redacted]"
    assert "variables.headers.Authorization" in result["report"]["redacted_fields"]


def test_token_limits_are_not_mistaken_for_credentials():
    smoke = export()["suite"]

    assert smoke["run_config"]["inference"]["max_tokens"] == 256
    assert "redacted_fields" not in smoke


def test_the_original_is_not_written_by_export(tmp_path):
    source = tmp_path / "support.yaml"
    source.write_text("name: support\n", encoding="utf-8")

    export()

    assert source.read_text(encoding="utf-8") == "name: support\n"


def test_export_report_is_versioned_and_separate_from_the_suite():
    result = export(source_evaluation_ids=["eval-1"], constraints={"required_tags": ["billing"]})
    report = result["report"]

    assert report["version"] == 1
    assert report["kind"] == REPORT_KIND
    assert report["created_at"] == CREATED.isoformat()
    assert report["source"]["name"] == "support"
    assert report["source"]["fingerprint"]
    assert set(report["source"]["case_fingerprints"]) == {"refund", "hours", "shipping"}
    assert report["covered_tags"] == ["billing"]
    assert report["constraints"] == {"required_tags": ["billing"]}
    assert report["source_evaluation_ids"] == ["eval-1"]
    assert "cases" not in report and "name" not in report


def test_a_case_fingerprint_ignores_its_labels():
    suite = source_suite()
    relabelled = source_suite()
    relabelled["cases"][0]["category"] = "data"
    relabelled["cases"][0]["tags"] = ["renamed"]

    assert (
        export(suite)["report"]["source"]["case_fingerprints"]
        == export(relabelled)["report"]["source"]["case_fingerprints"]
    )


@pytest.mark.parametrize(
    "broken",
    [
        {"name": None},
        {"name": "  "},
        {"cases": []},
        {"cases": [{"id": "refund", "input": "a"}, {"id": "refund", "input": "b"}]},
        {"cases": [{"id": "refund", "input": ""}]},
        {"repeats": 0},
        {"unknown_field": True},
    ],
)
def test_a_malformed_suite_is_refused(broken):
    assert refusal_code(export, source_suite(**broken)) == "malformed_suite"


def test_a_suite_that_is_not_a_mapping_is_refused():
    assert refusal_code(export_smoke_suite, ["not", "a", "suite"], ["x"]) == "malformed_suite"


def test_an_empty_selection_is_refused():
    assert refusal_code(export, selected=[]) == "empty_selection"
    assert refusal_code(export, selected=None) == "empty_selection"


def test_an_unknown_case_is_refused_and_named():
    with pytest.raises(OptimizeExportError) as caught:
        export(selected=["refund", "nope"])

    assert caught.value.code == "unknown_case"
    assert caught.value.detail == {"case_ids": ["nope"]}


def test_a_selection_may_repeat_a_case_without_duplicating_it():
    result = export(selected=["hours", "hours"])

    assert [case["id"] for case in result["suite"]["cases"]] == ["hours"]


def test_constraints_must_be_plain_json():
    assert refusal_code(export, constraints={"when": object()}) == "malformed_report"


# --- recheck ----------------------------------------------------------------


def recheck(result, suite=None, **kwargs):
    return recheck_optimization_report(
        result["report"], suite if suite is not None else source_suite(), **kwargs
    )


def test_a_report_checked_against_its_own_suite_is_not_stale():
    result = export()

    checked = recheck(result)

    assert checked["stale"] is False
    assert checked["refresh_offered"] is False
    assert checked["reasons"] == []
    assert checked["selected_case_ids"] == ["refund", "hours"]
    assert all(value == [] for value in checked["drift"].values())


def test_a_changed_selected_case_is_drift_and_offers_a_refresh():
    result = export()
    suite = source_suite()
    suite["cases"][1]["expected"] = "Open 10am to 4pm."

    checked = recheck(result, suite)

    assert checked["stale"] is True
    assert checked["refresh_offered"] is True
    assert checked["drift"]["changed_cases"] == ["hours"]
    assert [reason["code"] for reason in checked["reasons"]] == ["changed_cases"]


def test_a_change_to_an_unselected_case_is_not_drift():
    result = export()
    suite = source_suite()
    suite["cases"][2]["expected"] = "Yes."

    assert recheck(result, suite)["stale"] is False


def test_a_removed_selected_case_is_missing_drift():
    result = export()
    suite = source_suite()
    suite["cases"] = [case for case in suite["cases"] if case["id"] != "refund"]

    checked = recheck(result, suite)

    assert checked["drift"]["missing_cases"] == ["refund"]
    assert checked["stale"] is True


def test_lost_tag_coverage_is_drift_for_required_tags():
    result = export(constraints={"required_tags": ["billing"]})
    suite = source_suite()
    for case in suite["cases"]:
        case.pop("tags", None)
        case.pop("category", None)

    checked = recheck(result, suite)

    assert checked["drift"]["lost_tag_coverage"] == ["billing"]
    assert checked["stale"] is True


def test_required_tags_can_be_overridden_at_recheck():
    result = export(constraints={"required_tags": ["billing"]})

    assert recheck(result, required_tags=["billing"])["drift"]["lost_tag_coverage"] == []
    assert recheck(result, required_tags=["api"])["drift"]["lost_tag_coverage"] == ["api"]


def test_a_new_regression_no_selected_case_catches_is_newly_missed():
    result = export()
    comparisons = [
        {
            "id": "eval-new",
            "reference": {"refund": "passed", "shipping": "passed"},
            "candidate": {"refund": "passed", "shipping": "failed"},
        }
    ]

    checked = recheck(result, new_comparisons=comparisons)

    assert checked["drift"]["newly_missed_regressions"] == ["eval-new"]
    assert checked["stale"] is True


def test_a_regression_a_selected_case_catches_is_not_missed():
    result = export()
    comparisons = [
        {
            "id": "eval-caught",
            "reference": {"hours": "passed"},
            "candidate": {"hours": "failed"},
        },
        {"id": "eval-clean", "reference": {"hours": "passed"}, "candidate": {"hours": "passed"}},
    ]

    assert recheck(result, new_comparisons=comparisons)["drift"]["newly_missed_regressions"] == []


def test_a_report_without_source_name_or_fingerprint_is_flagged():
    result = export()
    del result["report"]["source"]["name"]
    result["report"]["source"].pop("fingerprint")

    checked = recheck(result)

    assert checked["drift"]["missing_source_configuration"] == [
        "source.name",
        "source.fingerprint",
    ]
    assert checked["stale"] is True


def test_a_report_missing_a_selected_fingerprint_is_flagged_not_called_changed():
    result = export()
    result["report"]["source"]["case_fingerprints"].pop("hours")

    checked = recheck(result)

    assert checked["drift"]["missing_source_configuration"] == ["source.case_fingerprints.hours"]
    assert checked["drift"]["changed_cases"] == []


@pytest.mark.parametrize(
    "report",
    [
        None,
        [],
        {"kind": "something-else", "version": 1},
        {"kind": REPORT_KIND},
        {"kind": REPORT_KIND, "version": "1"},
        {"kind": REPORT_KIND, "version": True},
        {"kind": REPORT_KIND, "version": 1, "selected_case_ids": [], "source": {}},
        {"kind": REPORT_KIND, "version": 1, "selected_case_ids": ["a", "a"], "source": {}},
        {"kind": REPORT_KIND, "version": 1, "selected_case_ids": ["a"]},
    ],
)
def test_a_malformed_report_is_refused(report):
    assert refusal_code(recheck_optimization_report, report, source_suite()) == "malformed_report"


def test_a_report_from_a_newer_version_is_refused_as_unsupported():
    result = export()
    result["report"]["version"] = 2

    code = refusal_code(recheck_optimization_report, result["report"], source_suite())

    assert code == "unsupported_report_version"


def test_a_malformed_current_suite_is_refused_at_recheck():
    result = export()

    assert refusal_code(recheck_optimization_report, result["report"], {"name": "x"}) == (
        "malformed_suite"
    )


def test_a_malformed_new_comparison_is_refused():
    result = export()

    code = refusal_code(
        recheck_optimization_report, result["report"], source_suite(), new_comparisons=[{}]
    )

    assert code == "malformed_report"


def test_recheck_does_not_mutate_its_inputs():
    result = export()
    report_before = copy.deepcopy(result["report"])
    suite = source_suite()
    suite_before = copy.deepcopy(suite)

    recheck_optimization_report(result["report"], suite, new_comparisons=[])

    assert result["report"] == report_before
    assert suite == suite_before


def test_a_suite_as_stored_on_an_evaluation_exports_and_round_trips():
    """History keeps assertions in canonical form (``type`` plus fields); they must export."""
    stored = source_suite(rubric=None)
    del stored["rubric"]
    stored["cases"][0]["assert"] = [
        {"type": "contains", "value": "14 days", "case_sensitive": True}
    ]

    smoke = export(stored, selected=["refund"])["suite"]

    assert smoke["cases"][0]["assert"] == [
        {"type": "contains", "value": "14 days", "case_sensitive": True}
    ]
    assert loadable(smoke).cases[0].assert_[0].type == "contains"
