"""Smoke-suite export and drift recheck (#120): the pure functions in ``optimize_export``."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime

import pytest

from nimbus.evals.optimize_export import (
    KIND,
    OptimizeExportError,
    comparisons_from_paired,
    export_smoke_suite,
    recheck_optimization_report,
    source_suite_of,
)
from nimbus.suite_edit import stored_suite


def source_suite() -> dict:
    """A suite that uses every setting the export has to carry through."""
    return {
        "name": "support",
        "run_config": {
            "model_id": "m1",
            "system_prompt": "Be brief.",
            "inference": {"max_tokens": 200},
        },
        "repeats": 3,
        "pass_threshold": 0.6,
        "rubric": "Answers must be accurate.",
        "min_pass_rate": 0.8,
        "readiness": {"max_regression_rate": 0.1},
        "arms": [{"name": "terse", "system_prompt": "Be terse."}],
        "cases": [
            {
                "id": "greet",
                "input": "  Hello there\n",
                "expected": "hi",
                "assert": [{"type": "contains", "value": "hi"}],
                "category": "ui",
                "critical": True,
            },
            {
                "id": "refund",
                "input": "Refund please",
                "criteria": "Says the refund window is 30 days.",
                "category": "api",
                "assert": [{"type": "contains", "value": "refund"}],
            },
            {"id": "bye", "input": "bye", "category": "api"},
        ],
    }


def comparison(cid: str, reference: dict, candidate: dict) -> dict:
    return {"id": cid, "reference": reference, "candidate": candidate}


def exported(**overrides):
    kwargs = {"created_at": "2026-01-01T00:00:00Z", **overrides}
    return export_smoke_suite(source_suite(), ["refund", "greet"], **kwargs)


# --------------------------------------------------------------------------- export: the suite


def test_the_smoke_suite_keeps_the_selected_cases_in_suite_order_and_is_renamed():
    result = exported()

    assert result["suite"]["name"] == "support-smoke"
    assert [case["id"] for case in result["suite"]["cases"]] == ["greet", "refund"]
    assert result["report"]["selected_case_ids"] == ["greet", "refund"]


def test_everything_else_the_suite_sets_is_carried_over_unchanged():
    source = source_suite()
    suite = exported()["suite"]

    for key in ("run_config", "repeats", "pass_threshold", "rubric", "min_pass_rate", "readiness"):
        assert suite[key] == source[key], key
    assert suite["arms"] == source["arms"]
    greet = next(case for case in suite["cases"] if case["id"] == "greet")
    assert greet == source["cases"][0]
    assert greet["assert"] == [{"type": "contains", "value": "hi"}]
    assert greet["critical"] is True


def test_the_smoke_suite_round_trips_through_the_suite_loader():
    source = source_suite()
    suite = exported()["suite"]

    loaded = stored_suite(copy.deepcopy(suite))
    original = stored_suite(copy.deepcopy(source))

    assert loaded["repeats"] == original["repeats"] == 3
    assert loaded["pass_threshold"] == original["pass_threshold"] == 0.6
    assert loaded["min_pass_rate"] == original["min_pass_rate"] == 0.8
    assert loaded["name"] == "support-smoke"
    by_id = {case["id"]: case for case in original["cases"]}
    for case in loaded["cases"]:
        assert case == by_id[case["id"]]


def test_the_source_suite_is_never_mutated():
    source = source_suite()
    before = copy.deepcopy(source)

    export_smoke_suite(source, ["greet"], constraints={"required_tags": ["ui"]})

    assert source == before


def test_inputs_are_kept_exactly_as_written():
    suite = exported()["suite"]

    greet = next(case for case in suite["cases"] if case["id"] == "greet")
    assert greet["input"] == "  Hello there\n"


def test_an_exported_suite_is_a_copy_not_shared_state():
    source = source_suite()
    suite = export_smoke_suite(source, ["greet"])["suite"]

    suite["cases"][0]["input"] = "edited"
    suite["run_config"]["model_id"] = "other"

    assert source["cases"][0]["input"] == "  Hello there\n"
    assert source["run_config"]["model_id"] == "m1"


# --------------------------------------------------------------------------- export: secrets


def test_secret_keys_are_removed_wherever_they_sit_and_named_in_the_report():
    source = source_suite()
    source["arms"] = [
        {
            "name": "terse",
            "api_key": "sk-live-123",
            "headers": {"Authorization": "Bearer abc", "x-api-key": "k"},
        }
    ]
    result = export_smoke_suite(
        source, ["greet"], constraints={"password": "hunter2", "required_tags": ["ui"]}
    )

    text = json.dumps(result)
    for secret in ("sk-live-123", "Bearer abc", "hunter2"):
        assert secret not in text
    assert result["suite"]["arms"] == [{"name": "terse", "headers": {}}]
    assert result["report"]["constraints"] == {"required_tags": ["ui"]}
    assert result["report"]["redacted_keys"] == sorted(
        ["Authorization", "api_key", "password", "x-api-key"]
    )


def test_token_words_inside_other_names_are_not_mistaken_for_secrets():
    suite = export_smoke_suite(source_suite(), ["greet"])["suite"]

    assert suite["run_config"]["inference"] == {"max_tokens": 200}


def test_a_secret_in_the_source_does_not_stop_the_export_loading():
    source = source_suite()
    source["run_config"]["api_key"] = "sk-live-123"

    suite = export_smoke_suite(source, ["greet"])["suite"]

    assert "api_key" not in suite["run_config"]


# --------------------------------------------------------------------------- export: the report


def test_the_report_is_versioned_and_separate_from_the_suite():
    report = exported(
        constraints={"required_tags": ["ui"]},
        source_evaluation_ids=["ev-1", "ev-2"],
    )["report"]

    assert report["version"] == 1
    assert report["kind"] == KIND
    assert report["created_at"] == "2026-01-01T00:00:00Z"
    assert report["source"]["name"] == "support"
    assert report["source"]["fingerprint"]
    assert sorted(report["source"]["case_fingerprints"]) == ["bye", "greet", "refund"]
    assert report["covered_tags"] == ["api", "ui"]
    assert report["constraints"] == {"required_tags": ["ui"]}
    assert report["source_evaluation_ids"] == ["ev-1", "ev-2"]
    assert "cases" not in report and "suite" not in report


def test_created_at_defaults_to_now_in_utc_and_accepts_a_datetime():
    moment = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)

    assert exported(created_at=moment)["report"]["created_at"] == "2026-03-04T05:06:07Z"
    default = export_smoke_suite(source_suite(), ["greet"])["report"]["created_at"]
    assert default.endswith("Z") and "T" in default


def test_relabelling_a_case_does_not_change_its_fingerprint():
    first = exported()["report"]["source"]["case_fingerprints"]
    relabelled = source_suite()
    relabelled["cases"][0]["category"] = "api"

    second = export_smoke_suite(relabelled, ["greet"])["report"]["source"]["case_fingerprints"]

    assert second == first


def test_the_export_is_json_able():
    result = exported(constraints={"required_tags": ["ui"]})

    assert json.loads(json.dumps(result)) == result


# --------------------------------------------------------------------------- export: refusals


def test_an_empty_selection_is_refused():
    with pytest.raises(OptimizeExportError) as refused:
        export_smoke_suite(source_suite(), [])

    assert refused.value.code == "empty_selection"


def test_a_selected_id_the_suite_does_not_have_is_refused_and_named():
    with pytest.raises(OptimizeExportError) as refused:
        export_smoke_suite(source_suite(), ["greet", "nope"])

    assert refused.value.code == "unknown_case"
    assert "nope" in refused.value.message
    assert refused.value.detail == {"unknown": ["nope"]}


def test_a_selection_that_is_not_a_list_of_ids_is_refused():
    with pytest.raises(OptimizeExportError) as refused:
        export_smoke_suite(source_suite(), "greet")

    assert refused.value.code == "unknown_case"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s.pop("name"),
        lambda s: s.update(name="  "),
        lambda s: s.update(cases=[]),
        lambda s: s.update(cases="greet"),
        lambda s: s["cases"].append({"input": "no id"}),
        lambda s: s["cases"].append({"id": "greet", "input": "again"}),
        lambda s: s["cases"][0].update(variables={"x": 1}),
        lambda s: s.update(variables={"x": 1}),
        lambda s: s.update(gate={"min_pass_rate": 0.5}),
        lambda s: s["cases"][0].update(tags=["ui"]),
        lambda s: s["cases"][0].update(input=""),
    ],
)
def test_a_suite_the_loader_cannot_read_is_malformed(mutate):
    source = source_suite()
    mutate(source)

    with pytest.raises(OptimizeExportError) as refused:
        export_smoke_suite(source, ["greet"])

    assert refused.value.code == "malformed_suite"


def test_a_suite_that_is_not_a_mapping_is_malformed():
    with pytest.raises(OptimizeExportError) as refused:
        export_smoke_suite(["greet"], ["greet"])

    assert refused.value.code == "malformed_suite"


# --------------------------------------------------------------------------- recheck


def test_an_unchanged_suite_is_not_stale():
    report = exported()["report"]

    result = recheck_optimization_report(report, source_suite())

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
    assert result["selected_case_ids"] == ["greet", "refund"]


def test_a_changed_selected_case_is_drift_and_offers_a_refresh():
    report = exported()["report"]
    current = source_suite()
    current["cases"][0]["expected"] = "hello"

    result = recheck_optimization_report(report, current)

    assert result["drift"]["changed_cases"] == ["greet"]
    assert result["stale"] is True
    assert result["refresh_offered"] is True
    assert [reason["code"] for reason in result["reasons"]] == ["changed_cases"]


def test_a_change_to_an_unselected_case_is_not_drift_for_the_smoke_suite():
    report = exported()["report"]
    current = source_suite()
    current["cases"][2]["expected"] = "goodbye"

    result = recheck_optimization_report(report, current)

    assert result["stale"] is False


def test_a_selected_case_that_is_gone_is_missing():
    report = exported()["report"]
    current = source_suite()
    current["cases"] = [case for case in current["cases"] if case["id"] != "refund"]

    result = recheck_optimization_report(report, current)

    assert result["drift"]["missing_cases"] == ["refund"]
    assert result["stale"] is True


def test_a_required_tag_no_longer_covered_is_lost():
    report = exported(constraints={"required_tags": ["ui"]})["report"]
    current = source_suite()
    current["cases"][0]["category"] = "api"

    result = recheck_optimization_report(report, current)

    assert result["drift"]["lost_tag_coverage"] == ["ui"]
    assert result["stale"] is True


def test_a_tag_still_covered_by_another_selected_case_is_not_lost():
    report = exported(constraints={"required_tags": ["api"]})["report"]
    current = source_suite()
    current["cases"][0]["category"] = "api"

    result = recheck_optimization_report(report, current)

    assert result["drift"]["lost_tag_coverage"] == []


def test_required_tags_given_to_the_recheck_override_the_reports():
    report = exported(constraints={"required_tags": ["ui"]})["report"]
    current = source_suite()
    current["cases"][0]["category"] = "api"

    overridden = recheck_optimization_report(report, current, required_tags=["data"])

    assert overridden["drift"]["lost_tag_coverage"] == ["data"]
    relaxed = recheck_optimization_report(report, current, required_tags=[])
    assert relaxed["drift"]["lost_tag_coverage"] == []


def test_a_new_regression_no_selected_case_catches_is_newly_missed():
    report = exported()["report"]
    new = [comparison("e9", {"bye": "passed"}, {"bye": "failed"})]

    result = recheck_optimization_report(report, source_suite(), new_comparisons=new)

    assert result["drift"]["newly_missed_regressions"] == ["e9"]
    assert result["stale"] is True


def test_a_regression_a_selected_case_catches_is_not_newly_missed():
    report = exported()["report"]
    new = [comparison("e9", {"refund": "passed"}, {"refund": "failed", "bye": "failed"})]

    result = recheck_optimization_report(report, source_suite(), new_comparisons=new)

    assert result["drift"]["newly_missed_regressions"] == []


def test_a_regression_only_a_dropped_case_caught_is_not_counted_as_missed():
    report = exported()["report"]
    current = source_suite()
    current["cases"] = [case for case in current["cases"] if case["id"] != "bye"]
    new = [comparison("e9", {"bye": "passed"}, {"bye": "failed"})]

    result = recheck_optimization_report(report, current, new_comparisons=new)

    assert result["drift"]["newly_missed_regressions"] == []
    assert result["drift"]["missing_cases"] == []


def test_comparisons_without_a_regression_are_not_missed():
    report = exported()["report"]
    new = [
        comparison("e1", {"bye": "passed"}, {"bye": "passed"}),
        comparison("e2", {"bye": "failed"}, {"bye": "failed"}),
        comparison("e3", {"bye": "passed"}, {"bye": "error"}),
    ]

    result = recheck_optimization_report(report, source_suite(), new_comparisons=new)

    assert result["drift"]["newly_missed_regressions"] == []


def test_outcomes_given_as_objects_are_read_by_their_outcome():
    report = exported()["report"]
    new = [
        comparison(
            "e9",
            {"bye": {"outcome": "passed", "score": 1.0}},
            {"bye": {"outcome": "failed", "score": 0.0}},
        )
    ]

    result = recheck_optimization_report(report, source_suite(), new_comparisons=new)

    assert result["drift"]["newly_missed_regressions"] == ["e9"]


def test_a_report_that_does_not_name_its_source_is_flagged():
    report = exported()["report"]
    del report["source"]["name"]
    del report["source"]["fingerprint"]
    del report["source"]["case_fingerprints"]["refund"]

    result = recheck_optimization_report(report, source_suite())

    assert result["drift"]["missing_source_configuration"] == [
        "source.name",
        "source.fingerprint",
        "source.case_fingerprints.refund",
    ]
    assert result["stale"] is True


@pytest.mark.parametrize(
    "report",
    [
        "not a report",
        {"kind": "something-else", "version": 1},
        {"kind": KIND},
        {"kind": KIND, "version": True},
    ],
)
def test_something_that_is_not_a_report_is_malformed(report):
    with pytest.raises(OptimizeExportError) as refused:
        recheck_optimization_report(report, source_suite())

    assert refused.value.code == "malformed_report"


def test_a_report_missing_a_required_field_is_malformed():
    report = exported()["report"]
    del report["selected_case_ids"]

    with pytest.raises(OptimizeExportError) as refused:
        recheck_optimization_report(report, source_suite())

    assert refused.value.code == "malformed_report"
    assert "selected_case_ids" in refused.value.message


@pytest.mark.parametrize("selected", [[], ["greet", "greet"], "greet", [1]])
def test_a_report_with_a_bad_selection_is_malformed(selected):
    report = exported()["report"]
    report["selected_case_ids"] = selected

    with pytest.raises(OptimizeExportError) as refused:
        recheck_optimization_report(report, source_suite())

    assert refused.value.code == "malformed_report"


@pytest.mark.parametrize("version", [2, 0, "1"])
def test_a_report_from_another_version_is_unsupported(version):
    report = exported()["report"]
    report["version"] = version

    with pytest.raises(OptimizeExportError) as refused:
        recheck_optimization_report(report, source_suite())

    assert refused.value.code == "unsupported_report_version"


def test_a_current_suite_the_loader_cannot_read_is_malformed():
    report = exported()["report"]
    current = source_suite()
    current["variables"] = {"x": 1}

    with pytest.raises(OptimizeExportError) as refused:
        recheck_optimization_report(report, current)

    assert refused.value.code == "malformed_suite"


def test_the_recheck_changes_neither_the_report_nor_the_suite():
    report = exported(constraints={"required_tags": ["ui"]})["report"]
    current = source_suite()
    current["cases"][0]["expected"] = "changed"
    before_report, before_suite = copy.deepcopy(report), copy.deepcopy(current)

    result = recheck_optimization_report(
        report, current, new_comparisons=[comparison("e9", {"bye": "passed"}, {"bye": "failed"})]
    )

    assert report == before_report
    assert current == before_suite
    assert json.loads(json.dumps(result)) == result


def test_an_export_checked_against_the_same_suite_is_current():
    source = source_suite()
    report = export_smoke_suite(
        source, ["greet", "refund"], constraints={"required_tags": ["api"]}
    )["report"]

    result = recheck_optimization_report(report, source)

    assert result["stale"] is False


# --------------------------------------------------------------------------- edge cases


def test_no_selection_at_all_is_an_empty_selection():
    with pytest.raises(OptimizeExportError) as refused:
        export_smoke_suite(source_suite(), None)

    assert refused.value.code == "empty_selection"


def test_a_selection_holding_something_other_than_text_is_unknown_case():
    with pytest.raises(OptimizeExportError) as refused:
        export_smoke_suite(source_suite(), ["greet", 7])

    assert refused.value.code == "unknown_case"


def test_a_selection_repeating_an_id_keeps_it_once():
    result = export_smoke_suite(source_suite(), ["greet", "greet"])

    assert result["report"]["selected_case_ids"] == ["greet"]


def test_an_evaluation_that_kept_no_suite_cannot_be_exported():
    with pytest.raises(OptimizeExportError) as refused:
        source_suite_of({"rubric": "x"})

    assert refused.value.code == "malformed_suite"


def test_an_evaluation_keeps_its_grading_with_its_suite():
    config = {
        "suite": source_suite(),
        "rubric": "Cite the policy.",
        "grader": {"provider": "bedrock", "model_id": "judge-1", "system_prompt": None},
        "panel": [],
        "readiness": {"max_regression_rate": 0.2},
    }

    suite = source_suite_of(config)

    assert suite["rubric"] == "Cite the policy."
    assert suite["grader"] == config["grader"]
    assert "panel" not in suite
    assert suite["readiness"] == {"max_regression_rate": 0.2}
    assert suite["cases"] == source_suite()["cases"]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r.update(source="nimbus"),
        lambda r: r["source"].update(case_fingerprints=["a"]),
        lambda r: r.update(constraints=["ui"]),
        lambda r: r.update(constraints={"required_tags": "ui"}),
        lambda r: r.update(covered_tags="ui"),
        lambda r: r.update(source_evaluation_ids="ev-1"),
    ],
)
def test_a_report_with_a_wrong_shape_is_malformed(mutate):
    report = exported()["report"]
    mutate(report)

    with pytest.raises(OptimizeExportError) as refused:
        recheck_optimization_report(report, source_suite())

    assert refused.value.code == "malformed_report"


def test_a_new_comparison_that_is_not_an_object_is_malformed():
    report = exported()["report"]

    with pytest.raises(OptimizeExportError) as refused:
        recheck_optimization_report(report, source_suite(), new_comparisons=["e9"])

    assert refused.value.code == "malformed_report"


def test_a_report_with_no_source_fingerprints_is_flagged_not_malformed():
    report = exported()["report"]
    del report["source"]["case_fingerprints"]

    result = recheck_optimization_report(report, source_suite())

    assert "source.case_fingerprints.greet" in result["drift"]["missing_source_configuration"]
    assert result["drift"]["changed_cases"] == []


def test_comparisons_paired_by_evaluation_become_one_comparison_each():
    paired = {
        "reference_evaluations": ["r1", "r2"],
        "candidate_evaluations": ["c1"],
        "cases": [
            {
                "id": "greet",
                "reference": [
                    {"evaluation_id": "r1", "outcome": "passed"},
                    {"evaluation_id": "r2", "outcome": "failed"},
                ],
                "candidate": [{"evaluation_id": "c1", "outcome": "failed"}],
            }
        ],
    }

    comparisons = comparisons_from_paired(paired)

    assert [c["id"] for c in comparisons] == ["r1 vs c1", "r2 vs c1"]
    assert comparisons[0] == {
        "id": "r1 vs c1",
        "reference": {"greet": "passed"},
        "candidate": {"greet": "failed"},
    }
    assert comparisons[1]["reference"] == {"greet": "failed"}
