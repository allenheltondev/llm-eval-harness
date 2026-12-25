"""Smoke-suite export and recheck: the pure core of ``nimbus optimize`` (#120).

Export parity is checked by reading the exported suite back through the same
loader ``nimbus eval --suite`` uses. Redaction is checked on keys only: a case's
input is the user's text and must come out exactly as it went in.
"""

from __future__ import annotations

import copy
import datetime as dt

import pytest
import yaml

from nimbus.evals import optimize_export as oe
from nimbus.evals.optimize_export import OptimizeExportError, recheck_optimization_report
from nimbus.suite_edit import stored_suite, validate_suite_text

CREATED = dt.datetime(2026, 12, 25, 12, 0, tzinfo=dt.UTC)


def source(**overrides):
    """A stored suite, as an evaluation keeps it, with the keys a smoke suite must preserve."""
    suite = {
        "name": "support",
        "run_config": {
            "model_id": "amazon.nova-lite-v1:0",
            "provider": "bedrock",
            "inference": {"temperature": 0.0, "max_tokens": 50},
        },
        "cases": [
            {
                "id": "refund",
                "input": "Can I get a refund after 20 days?",
                "expected": "Store credit only.",
                "tags": ["billing"],
                "category": "reasoning",
                "assert": [{"type": "contains", "value": "credit"}],
            },
            {
                "id": "hours",
                "input": "What time do you open on Sunday?",
                "criteria": "Must say 10am.",
                "critical": True,
                "category": "api",
            },
            {"id": "ship", "input": "Do you ship abroad?", "tags": ["shipping"]},
        ],
        "repeats": 2,
        "pass_threshold": 0.7,
        "variables": {"tone": "friendly"},
        "arms": [{"name": "primary"}, {"name": "fallback"}],
        "gate": {"min_pass_rate": 0.9},
        "rubric": "Be correct and brief.",
    }
    suite.update(overrides)
    return suite


def export(suite=None, selected=("refund", "hours"), **kwargs):
    return oe.export_smoke_suite(
        source() if suite is None else suite, list(selected), created_at=CREATED, **kwargs
    )


# --------------------------------------------------------------------------- #
# Export
# --------------------------------------------------------------------------- #


class TestExport:
    def test_keeps_selected_cases_in_suite_order_and_renames_the_copy(self):
        result = export(selected=("hours", "refund"))
        assert result["suite"]["name"] == "support-smoke"
        assert [case["id"] for case in result["suite"]["cases"]] == ["refund", "hours"]
        assert result["report"]["selected_case_ids"] == ["refund", "hours"]

    def test_preserves_assertions_repeats_variables_arms_gate_rubric_and_run_config(self):
        original = source()
        suite = oe.export_smoke_suite(original, ["refund"], created_at=CREATED)["suite"]
        expected = {**original, "name": "support-smoke", "cases": [original["cases"][0]]}
        assert suite == expected
        assert suite["cases"][0]["assert"] == [{"type": "contains", "value": "credit"}]
        assert suite["repeats"] == 2 and suite["variables"] == {"tone": "friendly"}
        assert suite["arms"] == [{"name": "primary"}, {"name": "fallback"}]
        assert suite["gate"] == {"min_pass_rate": 0.9}
        assert suite["rubric"] == "Be correct and brief."
        assert suite["run_config"] == original["run_config"]

    def test_never_mutates_the_source_and_shares_no_structure_with_it(self):
        original = source()
        snapshot = copy.deepcopy(original)
        result = oe.export_smoke_suite(original, ["refund", "hours"], created_at=CREATED)
        assert original == snapshot
        result["suite"]["cases"][0]["assert"][0]["value"] = "changed"
        result["suite"]["run_config"]["model_id"] = "changed"
        assert original == snapshot

    def test_redacts_credential_keys_wherever_they_appear_and_keeps_the_rest(self):
        original = source(
            run_config={
                "model_id": "m",
                "inference": {"max_tokens": 50},
                "mcp_servers": [
                    {"name": "docs", "headers": {"Authorization": "Bearer abc", "X-Api-Key": "k1"}}
                ],
            }
        )
        original["grader"] = {"model_id": "judge", "api_key": "sk-secret"}
        original["cases"][0]["password"] = "hunter2"
        result = oe.export_smoke_suite(original, ["refund"], created_at=CREATED)
        text = repr(result)
        for secret in ("abc", "k1", "sk-secret", "hunter2", "Bearer"):
            assert secret not in text
        assert result["suite"]["run_config"]["inference"]["max_tokens"] == 50
        assert "api_key" not in result["suite"]["grader"]
        assert sorted(result["report"]["redacted_fields"]) == [
            "cases[0].password",
            "grader.api_key",
            "run_config.mcp_servers[0].headers.Authorization",
            "run_config.mcp_servers[0].headers.X-Api-Key",
        ]

    def test_case_text_is_never_altered_even_when_it_looks_like_a_secret(self):
        original = source()
        original["cases"][2]["input"] = "My token: abc123 expired, what now?"
        result = oe.export_smoke_suite(original, ["ship"], created_at=CREATED)
        assert result["suite"]["cases"][0]["input"] == "My token: abc123 expired, what now?"

    def test_report_is_versioned_and_names_its_source(self):
        result = export(
            constraints={"required_tags": ["billing"]}, source_evaluation_ids=["ev-1", "ev-2"]
        )
        report = result["report"]
        assert report["version"] == 1
        assert report["kind"] == "nimbus-optimization-report"
        assert report["created_at"] == CREATED.isoformat()
        assert report["source"]["name"] == "support"
        assert report["source"]["fingerprint"]
        assert set(report["source"]["case_fingerprints"]) == {"refund", "hours"}
        # A case covers its tags, else its category: refund has a tag, hours a category.
        assert report["covered_tags"] == ["api", "billing"]
        assert report["constraints"] == {"required_tags": ["billing"]}
        assert report["source_evaluation_ids"] == ["ev-1", "ev-2"]

    def test_the_report_fingerprints_ignore_category_but_not_the_question(self):
        base = export()["report"]["source"]["case_fingerprints"]
        relabelled = source()
        relabelled["cases"][0]["category"] = "api"
        assert (
            oe.export_smoke_suite(relabelled, ["refund"], created_at=CREATED)["report"]["source"][
                "case_fingerprints"
            ]["refund"]
            == base["refund"]
        )
        reworded = source()
        reworded["cases"][0]["input"] = "A different question"
        assert (
            oe.export_smoke_suite(reworded, ["refund"], created_at=CREATED)["report"]["source"][
                "case_fingerprints"
            ]["refund"]
            != base["refund"]
        )

    def test_created_at_defaults_to_now_and_accepts_text(self):
        assert oe.export_smoke_suite(source(), ["refund"])["report"]["created_at"]
        stamped = oe.export_smoke_suite(source(), ["refund"], created_at="2026-01-02T03:04:05Z")
        assert stamped["report"]["created_at"] == "2026-01-02T03:04:05Z"

    @pytest.mark.parametrize(
        "mutate, detail",
        [
            (lambda s: s.pop("name"), "name"),
            (lambda s: s.update(name="  "), "name"),
            (lambda s: s.update(cases=[]), "at least one case"),
            (lambda s: s.update(cases="refund"), "at least one case"),
            (lambda s: s["cases"].append(dict(s["cases"][0])), "repeated"),
            (lambda s: s["cases"][0].pop("id"), "no id"),
            (lambda s: s["cases"][0].update(input=""), "no input"),
            (lambda s: s["cases"][0].update(tags="billing"), "tags"),
            (lambda s: s["cases"][0].update(category=3), "category"),
            (lambda s: s.pop("repeats"), "repeats"),
            (lambda s: s.update(repeats=0), "repeats"),
            (lambda s: s.update(repeats=True), "repeats"),
            (lambda s: s.pop("pass_threshold"), "pass_threshold"),
            (lambda s: s.update(pass_threshold=1.5), "pass_threshold"),
            (lambda s: s.pop("run_config"), "run_config"),
            (lambda s: s.update(run_config="model"), "run_config"),
        ],
    )
    def test_refuses_a_malformed_suite(self, mutate, detail):
        suite = source()
        mutate(suite)
        with pytest.raises(OptimizeExportError) as refused:
            oe.export_smoke_suite(suite, ["refund"], created_at=CREATED)
        assert refused.value.code == "malformed_suite"
        assert detail in refused.value.message

    def test_refuses_a_suite_that_is_not_a_mapping(self):
        with pytest.raises(OptimizeExportError) as refused:
            oe.export_smoke_suite(["refund"], ["refund"])
        assert refused.value.code == "malformed_suite"

    def test_refuses_an_empty_selection(self):
        with pytest.raises(OptimizeExportError) as refused:
            oe.export_smoke_suite(source(), [])
        assert refused.value.code == "empty_selection"

    def test_refuses_an_unknown_case_and_names_it(self):
        with pytest.raises(OptimizeExportError) as refused:
            oe.export_smoke_suite(source(), ["refund", "nope"])
        assert refused.value.code == "unknown_case"
        assert refused.value.detail == {"case_ids": ["nope"]}

    def test_refuses_a_required_tag_no_selected_case_carries(self):
        with pytest.raises(OptimizeExportError) as refused:
            oe.export_smoke_suite(source(), ["hours"], constraints={"required_tags": ["billing"]})
        assert refused.value.code == "uncovered_required_tag"
        assert refused.value.detail == {"tags": ["billing"]}

    def test_a_single_id_string_is_one_selection_not_its_characters(self):
        result = oe.export_smoke_suite(source(), "refund", created_at=CREATED)
        assert result["report"]["selected_case_ids"] == ["refund"]

    def test_export_parity_through_the_existing_loader(self):
        # The loader knows categories, not per-case tags, and no `variables` or `gate`.
        original = source()
        for key in ("arms", "variables", "gate"):
            original.pop(key)
        for case in original["cases"]:
            case.pop("tags", None)
        original["cases"][0]["assert"] = [{"contains": "credit", "case_sensitive": False}]
        result = oe.export_smoke_suite(original, ["refund", "hours"], created_at=CREATED)
        text = yaml.safe_dump(result["suite"], sort_keys=False, allow_unicode=True)
        validate_suite_text(text)
        loaded = stored_suite(yaml.safe_load(text))
        expected = stored_suite(original)
        assert loaded["name"] == "support-smoke"
        assert loaded["cases"] == [c for c in expected["cases"] if c["id"] in {"refund", "hours"}]
        assert loaded["repeats"] == expected["repeats"]
        assert loaded["pass_threshold"] == expected["pass_threshold"]
        assert loaded["run_config"] == expected["run_config"]


# --------------------------------------------------------------------------- #
# Recheck
# --------------------------------------------------------------------------- #


def report_for(suite=None, selected=("refund", "hours"), **kwargs):
    return export(suite, selected, **kwargs)["report"]


def comparison(cid, reference, candidate):
    return {"id": cid, "reference": reference, "candidate": candidate}


class TestRecheck:
    def test_a_fresh_report_is_not_stale(self):
        result = recheck_optimization_report(report_for(), source())
        assert result["stale"] is False
        assert result["refresh_offered"] is False
        assert result["reasons"] == []
        assert result["selected_case_ids"] == ["refund", "hours"]
        assert result["source_fingerprint_changed"] is False
        assert set(result["drift"]) == {
            "changed_cases",
            "missing_cases",
            "lost_tag_coverage",
            "newly_missed_regressions",
            "missing_source_configuration",
        }
        assert all(value == [] for value in result["drift"].values())

    def test_a_reworded_selected_case_is_changed_and_refresh_is_offered(self):
        current = source()
        current["cases"][1]["criteria"] = "Must say 11am."
        result = recheck_optimization_report(report_for(), current)
        assert result["drift"]["changed_cases"] == ["hours"]
        assert result["stale"] is True and result["refresh_offered"] is True
        assert result["reasons"][0]["code"] == "changed_cases"
        assert result["reasons"][0]["items"] == ["hours"]
        assert result["source_fingerprint_changed"] is True

    def test_a_change_to_an_unselected_case_is_not_drift_for_the_smoke_suite(self):
        current = source()
        current["cases"][2]["input"] = "Do you ship to Canada?"
        result = recheck_optimization_report(report_for(), current)
        assert result["stale"] is False
        assert result["source_fingerprint_changed"] is True

    def test_a_relabelled_category_is_not_drift(self):
        current = source()
        current["cases"][1]["category"] = "reasoning"
        assert recheck_optimization_report(report_for(), current)["stale"] is False

    def test_a_removed_selected_case_is_missing_and_loses_its_tag(self):
        current = source()
        current["cases"] = [c for c in current["cases"] if c["id"] != "refund"]
        result = recheck_optimization_report(report_for(), current, required_tags=["billing"])
        assert result["drift"]["missing_cases"] == ["refund"]
        assert result["drift"]["lost_tag_coverage"] == ["billing"]
        assert result["stale"] is True

    def test_required_tags_come_from_the_report_unless_overridden(self):
        report = report_for(constraints={"required_tags": ["billing"]})
        assert recheck_optimization_report(report, source())["stale"] is False
        overridden = recheck_optimization_report(report, source(), required_tags=["shipping"])
        assert overridden["drift"]["lost_tag_coverage"] == ["shipping"]
        assert recheck_optimization_report(report, source(), required_tags=[])["stale"] is False

    def test_a_required_tag_is_covered_by_its_selected_case_only(self):
        report = report_for(selected=("refund",), constraints={"required_tags": ["billing"]})
        current = source()
        current["cases"][0]["tags"] = ["returns"]
        result = recheck_optimization_report(report, current)
        assert result["drift"]["changed_cases"] == ["refund"]
        assert result["drift"]["lost_tag_coverage"] == ["billing"]

    def test_new_history_with_a_regression_no_selected_case_catches_is_newly_missed(self):
        report = report_for(selected=("hours",))
        # `refund` regresses (reference passed, candidate failed); only `refund` catches it.
        missed = comparison("ev-7", {"refund": "passed"}, {"refund": "failed"})
        result = recheck_optimization_report(report, source(), new_comparisons=[missed])
        assert result["drift"]["newly_missed_regressions"] == ["ev-7"]
        assert result["stale"] is True

    def test_a_regression_a_selected_case_catches_is_not_missed(self):
        report = report_for(selected=("refund",))
        caught = comparison("ev-8", {"refund": "passed"}, {"refund": "failed"})
        result = recheck_optimization_report(report, source(), new_comparisons=[caught])
        assert result["drift"]["newly_missed_regressions"] == []
        assert result["stale"] is False

    def test_history_without_a_regression_misses_nothing(self):
        report = report_for(selected=("hours",))
        quiet = [
            comparison("ev-1", {"refund": "passed"}, {"refund": "passed"}),
            comparison("ev-2", {"refund": "failed"}, {"refund": "failed"}),
            comparison("ev-3", {"refund": "passed"}, {"refund": "error"}),
        ]
        result = recheck_optimization_report(report, source(), new_comparisons=quiet)
        assert result["drift"]["newly_missed_regressions"] == []

    def test_a_regression_on_a_case_the_suite_no_longer_has_is_not_counted(self):
        report = report_for(selected=("hours",))
        gone = comparison("ev-4", {"removed": "passed"}, {"removed": "failed"})
        result = recheck_optimization_report(report, source(), new_comparisons=[gone])
        assert result["drift"]["newly_missed_regressions"] == []

    def test_a_report_without_source_name_or_fingerprints_is_flagged(self):
        report = report_for()
        report["source"].pop("name")
        report["source"].pop("fingerprint")
        report["source"]["case_fingerprints"].pop("hours")
        result = recheck_optimization_report(report, source())
        assert result["drift"]["missing_source_configuration"] == [
            "source.name",
            "source.fingerprint",
            "source.case_fingerprints.hours",
        ]
        assert result["stale"] is True
        assert result["source_fingerprint_changed"] is None

    def test_a_report_without_selected_fingerprints_flags_only_the_missing_ones(self):
        report = report_for()
        report["source"]["case_fingerprints"] = {}
        result = recheck_optimization_report(report, source())
        assert result["drift"]["missing_source_configuration"] == [
            "source.case_fingerprints.refund",
            "source.case_fingerprints.hours",
        ]

    def test_source_fingerprint_change_alone_is_information_not_staleness(self):
        current = source()
        current["run_config"]["model_id"] = "another-model"
        result = recheck_optimization_report(report_for(), current)
        assert result["source_fingerprint_changed"] is False  # run_config is not a case
        assert result["stale"] is False

    @pytest.mark.parametrize(
        "mutate, code",
        [
            (lambda r: r.update(kind="something-else"), "malformed_report"),
            (lambda r: r.pop("version"), "malformed_report"),
            (lambda r: r.update(version="1"), "malformed_report"),
            (lambda r: r.update(version=True), "malformed_report"),
            (lambda r: r.update(version=2), "unsupported_report_version"),
            (lambda r: r.pop("source"), "malformed_report"),
            (lambda r: r.update(source="support"), "malformed_report"),
            (lambda r: r["source"].update(case_fingerprints=["x"]), "malformed_report"),
            (lambda r: r.update(selected_case_ids=[]), "malformed_report"),
            (lambda r: r.update(selected_case_ids="refund"), "malformed_report"),
            (lambda r: r.update(selected_case_ids=[1]), "malformed_report"),
            (lambda r: r.update(constraints=["billing"]), "malformed_report"),
            (lambda r: r.update(constraints={"required_tags": "billing"}), "malformed_report"),
        ],
    )
    def test_refuses_a_malformed_or_unsupported_report(self, mutate, code):
        report = report_for()
        mutate(report)
        with pytest.raises(OptimizeExportError) as refused:
            recheck_optimization_report(report, source())
        assert refused.value.code == code

    def test_refuses_a_report_that_is_not_a_mapping(self):
        with pytest.raises(OptimizeExportError) as refused:
            recheck_optimization_report(["report"], source())
        assert refused.value.code == "malformed_report"

    def test_refuses_comparisons_that_cannot_be_reported_by_id(self):
        with pytest.raises(OptimizeExportError) as refused:
            recheck_optimization_report(report_for(), source(), new_comparisons=[{"reference": {}}])
        assert refused.value.code == "malformed_report"
        with pytest.raises(OptimizeExportError) as refused:
            recheck_optimization_report(
                report_for(), source(), new_comparisons=[{"id": "ev", "reference": ["x"]}]
            )
        assert refused.value.code == "malformed_report"

    def test_refuses_a_current_suite_that_is_malformed(self):
        broken = source()
        broken["cases"][0].pop("input")
        broken["cases"][0]["input"] = ""
        with pytest.raises(OptimizeExportError) as refused:
            recheck_optimization_report(report_for(), broken)
        assert refused.value.code == "malformed_suite"

    def test_recheck_does_not_mutate_its_inputs(self):
        report = report_for()
        current = source()
        before = (copy.deepcopy(report), copy.deepcopy(current))
        recheck_optimization_report(
            report,
            current,
            new_comparisons=[comparison("ev", {"refund": "passed"}, {"refund": "failed"})],
        )
        assert (report, current) == before

    def test_redacted_secrets_do_not_make_a_report_stale(self):
        original = source()
        original["grader"] = {"model_id": "judge", "api_key": "sk-one"}
        report = report_for(original)
        rotated = source()
        rotated["grader"] = {"model_id": "judge", "api_key": "sk-two"}
        assert recheck_optimization_report(report, rotated)["stale"] is False
