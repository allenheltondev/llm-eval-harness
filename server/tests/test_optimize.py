"""Selecting the evaluation history a suite optimization can build on."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from nimbus.errors import BadRequestError
from nimbus.evals.schemas import EvaluationRequest
from nimbus.optimize import OptimizeError, select_compatible_history

_UNSET = object()


def ts(day: int, hour: int = 0) -> str:
    """An ISO timestamp on a January 2025 day."""
    return f"2025-01-{day:02d}T{hour:02d}:00:00+00:00"


def case(case_id: str, **overrides: Any) -> dict[str, Any]:
    base = {
        "id": case_id,
        "input": f"input for {case_id}",
        "expected": f"expected for {case_id}",
        "criteria": None,
        "assert": [],
        "critical": False,
        "category": "general",
    }
    base.update(overrides)
    return base


def result_case(
    case_id: str,
    status: str = "passed",
    *,
    score: float | None = 1.0,
    run_id: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    rid = run_id or f"run-{case_id}"
    entry: dict[str, Any] = {
        "id": case_id,
        "status": status,
        "score": score,
        "scores": [] if score is None else [score],
        "repeats": [] if score is None else [{"run_id": rid, "ran": True, "score": score}],
        "run_ids": [rid],
    }
    if error is not None:
        entry["error"] = error
    return entry


def evaluation(
    eval_id: str,
    day: int,
    *,
    hour: int = 0,
    kind: str = "suite",
    status: str = "completed",
    suite_name: str = "support",
    cases: list | None = None,
    repeats: int = 1,
    pass_threshold: Any = 0.7,
    arm: str | None = None,
    user: str | None = None,
    rubric: Any = "Be helpful.",
    grader: dict | None = None,
    panel: Any = _UNSET,
    run_config: dict | None = None,
    result_cases: list | None = None,
    with_result: bool = True,
    extra_config: dict | None = None,
    extra_suite: dict | None = None,
    ts_value: Any = _UNSET,
) -> dict[str, Any]:
    """A stored-evaluation dict; the defaults are one complete, compatible suite run."""
    cases = cases if cases is not None else [case("a"), case("b")]
    suite: dict[str, Any] = {
        "name": suite_name,
        "cases": cases,
        "repeats": repeats,
        "pass_threshold": pass_threshold,
        "run_config": run_config
        if run_config is not None
        else {"model_id": "m1", "provider": "bedrock", "system_prompt": ""},
    }
    if extra_suite:
        suite.update(extra_suite)
    config: dict[str, Any] = {
        "kind": kind,
        "suite": suite,
        "rubric": rubric,
        "grader": grader
        if grader is not None
        else {"model_id": "judge-1", "provider": "bedrock", "system_prompt": "Grade."},
    }
    if panel is not _UNSET:
        config["panel"] = panel
    if arm is not None:
        config["arm"] = {"name": arm, "baseline": False}
    if user is not None:
        config["user"] = user
    if extra_config:
        config.update(extra_config)
    stored: dict[str, Any] = {
        "id": eval_id,
        "ts": ts(day, hour) if ts_value is _UNSET else ts_value,
        "kind": kind,
        "status": status,
        "config": config,
        "result": None,
    }
    if with_result:
        if result_cases is None:
            result_cases = [
                result_case(c.get("id", "unknown") if isinstance(c, dict) else "unknown")
                for c in cases
            ]
        stored["result"] = {"cases": result_cases}
    return stored


def select(evaluations, **kwargs):
    kwargs.setdefault("suite_name", "support")
    return select_compatible_history(evaluations, **kwargs)


def reasons(outcome) -> list[str]:
    return [entry["reason"] for entry in outcome["exclusions"]]


def exclusion_for(outcome, eval_id):
    return next(e for e in outcome["exclusions"] if e["evaluation_id"] == eval_id)


# --------------------------------------------------------------------------- #
# The window and the arm selection
# --------------------------------------------------------------------------- #


def test_an_inverted_window_is_rejected():
    with pytest.raises(OptimizeError) as err:
        select([evaluation("ev", 1)], since=ts(5), until=ts(1))
    assert err.value.code == "optimize_window_inverted"
    assert err.value.status_code == 400


def test_an_inverted_window_of_datetimes_is_rejected():
    with pytest.raises(OptimizeError) as err:
        select(
            [],
            since=datetime(2025, 2, 1, tzinfo=UTC),
            until=datetime(2025, 1, 1, tzinfo=UTC),
        )
    assert err.value.code == "optimize_window_inverted"


def test_equal_window_bounds_are_not_inverted():
    outcome = select([evaluation("ev", 2)], since=ts(2), until=ts(2))
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev"]


def test_an_unreadable_window_bound_is_a_bad_request():
    with pytest.raises(BadRequestError):
        select([], since="not-a-date")


def test_naming_only_one_arm_is_rejected():
    with pytest.raises(OptimizeError) as err:
        select([], reference_arm="ref")
    assert err.value.code == "optimize_arm_selection_incomplete"
    with pytest.raises(OptimizeError) as err:
        select([], candidate_arm="cand")
    assert err.value.code == "optimize_arm_selection_incomplete"


def test_naming_the_same_arm_twice_is_rejected():
    with pytest.raises(OptimizeError) as err:
        select([], reference_arm="ref", candidate_arm="ref")
    assert err.value.code == "optimize_same_arm"


def test_the_window_is_echoed_back():
    outcome = select([evaluation("ev", 2)], since=ts(1), until=ts(3))
    assert outcome["window"] == {"since": ts(1), "until": ts(3)}


def test_datetime_window_bounds_are_echoed_as_iso_strings():
    outcome = select(
        [evaluation("ev", 2)],
        since=datetime(2025, 1, 1, tzinfo=UTC),
        until=datetime(2025, 1, 3, tzinfo=UTC),
    )
    assert outcome["window"] == {
        "since": "2025-01-01T00:00:00+00:00",
        "until": "2025-01-03T00:00:00+00:00",
    }


def test_the_window_is_inclusive_at_both_ends():
    evals = [evaluation("ev1", 1), evaluation("ev2", 2), evaluation("ev3", 3)]
    outcome = select(evals, since=ts(1), until=ts(3))
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev1", "ev2", "ev3"]
    assert outcome["exclusions"] == []


def test_evaluations_outside_the_window_are_excluded():
    evals = [evaluation("ev1", 1), evaluation("ev2", 2), evaluation("ev3", 3)]
    outcome = select(evals, since=ts(2), until=ts(2))
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev2"]
    assert [(e["evaluation_id"], e["reason"]) for e in outcome["exclusions"]] == [
        ("ev1", "outside_window"),
        ("ev3", "outside_window"),
    ]


def test_a_one_sided_window():
    evals = [evaluation("ev1", 1), evaluation("ev2", 2), evaluation("ev3", 3)]
    only_since = select(evals, since=ts(2))
    assert [e["evaluation_id"] for e in only_since["compatible"]] == ["ev2", "ev3"]
    only_until = select(evals, until=ts(2))
    assert [e["evaluation_id"] for e in only_until["compatible"]] == ["ev1", "ev2"]


# --------------------------------------------------------------------------- #
# Screening exclusions
# --------------------------------------------------------------------------- #


def test_a_non_suite_kind_is_excluded():
    outcome = select([evaluation("ev", 1, kind="determinism")])
    assert outcome["compatible"] == []
    entry = outcome["exclusions"][0]
    assert entry["evaluation_id"] == "ev"
    assert entry["reason"] == "not_suite"
    assert set(entry) == {"evaluation_id", "reason", "message"}


def test_an_evaluation_without_an_id_names_nothing():
    ev = evaluation("ev", 1, kind="grade")
    del ev["id"]
    entry = select([ev])["exclusions"][0]
    assert entry["evaluation_id"] is None
    assert entry["reason"] == "not_suite"
    assert entry["message"].startswith("An evaluation")


def test_an_entry_that_is_not_a_mapping_is_excluded():
    outcome = select(["junk"])
    entry = outcome["exclusions"][0]
    assert entry["evaluation_id"] is None
    assert entry["reason"] == "not_suite"


def test_another_suite_is_excluded():
    outcome = select([evaluation("ev", 1, suite_name="billing")])
    assert reasons(outcome) == ["different_suite"]


def test_an_incomplete_evaluation_is_excluded():
    assert reasons(select([evaluation("ev1", 1, status="running")])) == ["incomplete"]
    assert reasons(select([evaluation("ev2", 1, with_result=False)])) == ["incomplete"]
    assert reasons(select([evaluation("ev3", 1, status="failed")])) == ["incomplete"]


@pytest.mark.parametrize(
    "cases, pass_threshold",
    [
        ([], 0.7),  # no cases
        ([case("a"), case("a")], 0.7),  # duplicate ids
        ([{"input": "no id"}], 0.7),  # an unreadable id
        ([case("")], 0.7),  # an empty id
        ([case("a"), "junk"], 0.7),  # a case that is not a mapping
        ([case("a")], "high"),  # a non-numeric threshold
        ([case("a")], True),  # a bool is not a threshold
        ([case("a")], None),  # no threshold at all
    ],
)
def test_a_malformed_suite_definition_is_excluded(cases, pass_threshold):
    outcome = select([evaluation("ev", 1, cases=cases, pass_threshold=pass_threshold)])
    entry = outcome["exclusions"][0]
    assert entry["evaluation_id"] == "ev"
    assert entry["reason"] == "malformed"
    assert set(entry) == {"evaluation_id", "reason", "message", "detail"}
    assert "problem" in entry["detail"]


def test_the_first_matching_reason_wins():
    # kind is checked before the window
    outcome = select([evaluation("ev1", 1, kind="determinism")], since=ts(5))
    assert reasons(outcome) == ["not_suite"]
    # the suite is checked before the status
    outcome = select([evaluation("ev2", 1, suite_name="other", status="running")])
    assert reasons(outcome) == ["different_suite"]
    # the window is checked before the status
    outcome = select([evaluation("ev3", 1, status="running")], since=ts(5))
    assert reasons(outcome) == ["outside_window"]
    # the status is checked before the definition
    outcome = select([evaluation("ev4", 1, status="running", cases=[])])
    assert reasons(outcome) == ["incomplete"]
    # restricted is checked before everything
    outcome = select([evaluation("ev5", 1, kind="determinism", user="bob")], viewer_user="alice")
    assert reasons(outcome) == ["restricted"]


# --------------------------------------------------------------------------- #
# Restricted history
# --------------------------------------------------------------------------- #


def test_another_users_evaluation_is_restricted_and_leaks_nothing():
    outcome = select([evaluation("ev-secret", 1, user="bob")], viewer_user="alice")
    assert outcome["compatible"] == []
    assert outcome["source"] is None
    entry = outcome["exclusions"][0]
    assert set(entry) == {"evaluation_id", "reason", "message"}
    assert entry["evaluation_id"] is None
    assert entry["reason"] == "restricted"
    payload = json.dumps(outcome)
    assert "ev-secret" not in payload
    assert "bob" not in payload


def test_the_same_user_sees_their_own_evaluation():
    outcome = select([evaluation("ev", 1, user="alice")], viewer_user="alice")
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev"]
    assert outcome["exclusions"] == []


def test_an_unowned_evaluation_is_not_restricted():
    outcome = select([evaluation("ev", 1)], viewer_user="alice")
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev"]


def test_no_viewer_means_nothing_is_restricted():
    outcome = select([evaluation("ev", 1, user="bob")])
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev"]


def test_a_restricted_evaluation_cannot_be_canonical():
    evals = [
        evaluation("ev-mine", 1, user="alice"),
        evaluation("ev-theirs", 2, user="bob"),
    ]
    outcome = select(evals, viewer_user="alice")
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev-mine"]
    assert outcome["source"]["canonical_evaluation_id"] == "ev-mine"
    assert reasons(outcome) == ["restricted"]


# --------------------------------------------------------------------------- #
# Compatibility against the canonical evaluation
# --------------------------------------------------------------------------- #


def test_compatible_evaluations_are_ascending_by_ts():
    evals = [evaluation("ev3", 3), evaluation("ev1", 1), evaluation("ev2", 2)]
    outcome = select(evals)
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev1", "ev2", "ev3"]
    assert outcome["exclusions"] == []


def test_the_source_describes_the_canonical_evaluation():
    outcome = select([evaluation("ev1", 1), evaluation("ev2", 2)])
    source = outcome["source"]
    assert set(source) == {
        "suite_name",
        "definition_fingerprint",
        "case_ids",
        "pass_threshold",
        "rubric_fingerprint",
        "canonical_evaluation_id",
    }
    assert source["suite_name"] == "support"
    assert source["case_ids"] == ["a", "b"]
    assert source["pass_threshold"] == 0.7
    assert source["canonical_evaluation_id"] == "ev2"  # the latest completed
    assert len(source["definition_fingerprint"]) == 16
    assert len(source["rubric_fingerprint"]) == 16


def test_the_outcome_keys_with_and_without_a_pairing():
    outcome = select([evaluation("ev", 1)])
    assert set(outcome) == {"source", "window", "compatible", "exclusions", "arms"}
    paired = select(
        [evaluation("ev1", 1, arm="r"), evaluation("ev2", 2, arm="c")],
        reference_arm="r",
        candidate_arm="c",
    )
    assert set(paired) == {"source", "window", "compatible", "exclusions", "arms", "paired"}


def test_a_compatible_entry_carries_its_own_evidence():
    ev = evaluation(
        "ev",
        1,
        arm="ref",
        repeats=2,
        result_cases=[
            result_case("a", "passed", run_id="r1", score=1.0),
            result_case("b", "failed", run_id="r2", score=0.0),
        ],
    )
    entry = select([ev])["compatible"][0]
    assert set(entry) == {"evaluation_id", "ts", "arm", "status", "repeats", "cases", "counts"}
    assert entry["evaluation_id"] == "ev"
    assert entry["ts"] == ts(1)
    assert entry["arm"] == "ref"
    assert entry["status"] == "completed"
    assert entry["repeats"] == 2
    assert entry["counts"] == {"passed": 1, "failed": 1, "error": 0, "missing": 0}
    passed, failed = entry["cases"]
    assert passed == {
        "id": "a",
        "outcome": "passed",
        "status": "passed",
        "score": 1.0,
        "scores": [1.0],
        "repeats": [{"run_id": "r1", "ran": True, "score": 1.0}],
        "run_ids": ["r1"],
    }
    assert failed["outcome"] == "failed"
    assert failed["status"] == "failed"
    assert failed["score"] == 0.0


def test_reordered_cases_are_compatible():
    evals = [
        evaluation("ev1", 1, cases=[case("a"), case("b")]),
        evaluation("ev2", 2, cases=[case("b"), case("a")]),
    ]
    outcome = select(evals)
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev1", "ev2"]
    # the canonical (latest) evaluation's order fixes the reported case order
    assert outcome["source"]["case_ids"] == ["b", "a"]


def test_a_category_change_is_compatible():
    evals = [
        evaluation("ev1", 1, cases=[case("a", category="general"), case("b")]),
        evaluation("ev2", 2, cases=[case("a", category="billing"), case("b")]),
    ]
    outcome = select(evals)
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev1", "ev2"]


def test_an_older_evaluation_with_a_changed_prompt_is_excluded():
    evals = [
        evaluation("ev-old", 1, cases=[case("a", input="a changed prompt"), case("b")]),
        evaluation("ev-new", 2),
    ]
    outcome = select(evals)
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev-new"]
    entry = exclusion_for(outcome, "ev-old")
    assert entry["reason"] == "incompatible_case_definition"
    assert entry["detail"] == {"cases": ["a"]}


def test_a_newer_evaluation_with_a_changed_prompt_becomes_canonical():
    evals = [
        evaluation("ev-old", 1),
        evaluation("ev-new", 2, cases=[case("a", input="a changed prompt"), case("b")]),
    ]
    outcome = select(evals)
    assert outcome["source"]["canonical_evaluation_id"] == "ev-new"
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev-new"]
    assert exclusion_for(outcome, "ev-old")["reason"] == "incompatible_case_definition"


def test_an_unknown_case_field_counts_toward_the_definition():
    evals = [
        evaluation("ev-old", 1, cases=[case("a", weight=2), case("b")]),
        evaluation("ev-new", 2),
    ]
    entry = exclusion_for(select(evals), "ev-old")
    assert entry["reason"] == "incompatible_case_definition"
    assert entry["detail"] == {"cases": ["a"]}


def test_a_different_case_id_set_is_excluded():
    evals = [
        evaluation("ev-old", 1, cases=[case("a"), case("c")]),
        evaluation("ev-new", 2),
    ]
    entry = exclusion_for(select(evals), "ev-old")
    assert entry["reason"] == "incompatible_case_definition"
    assert entry["detail"] == {"cases": ["b", "c"]}


def test_a_changed_rubric_is_excluded():
    outcome = select([evaluation("ev-old", 1, rubric="Be terse."), evaluation("ev-new", 2)])
    entry = exclusion_for(outcome, "ev-old")
    assert entry["reason"] == "incompatible_rubric"
    assert entry["detail"] == {"fields": ["rubric"]}


@pytest.mark.parametrize(
    "grader",
    [
        {"model_id": "judge-2", "provider": "bedrock", "system_prompt": "Grade."},
        {"model_id": "judge-1", "provider": "anthropic", "system_prompt": "Grade."},
        {"model_id": "judge-1", "provider": "bedrock", "system_prompt": "Grade harshly."},
    ],
)
def test_a_changed_grader_is_excluded(grader):
    outcome = select([evaluation("ev-old", 1, grader=grader), evaluation("ev-new", 2)])
    entry = exclusion_for(outcome, "ev-old")
    assert entry["reason"] == "incompatible_rubric"
    assert entry["detail"] == {"fields": ["grader"]}


def test_a_changed_panel_is_excluded():
    panel = [{"model_id": "judge-2", "provider": "bedrock", "system_prompt": None}]
    outcome = select([evaluation("ev-old", 1, panel=panel), evaluation("ev-new", 2)])
    entry = exclusion_for(outcome, "ev-old")
    assert entry["reason"] == "incompatible_rubric"
    assert entry["detail"] == {"fields": ["panel"]}


def test_an_empty_panel_is_the_same_as_no_panel():
    outcome = select([evaluation("ev-old", 1, panel=[]), evaluation("ev-new", 2)])
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev-old", "ev-new"]


def test_a_changed_threshold_is_excluded():
    outcome = select([evaluation("ev-old", 1, pass_threshold=0.9), evaluation("ev-new", 2)])
    entry = exclusion_for(outcome, "ev-old")
    assert entry["reason"] == "incompatible_threshold"
    assert entry["detail"] == {"expected": 0.7, "actual": 0.9}


def test_the_run_config_model_and_prompt_do_not_affect_compatibility():
    evals = [
        evaluation(
            "ev-old",
            1,
            run_config={"model_id": "m1", "provider": "bedrock", "system_prompt": ""},
        ),
        evaluation(
            "ev-new",
            2,
            run_config={"model_id": "m2", "provider": "anthropic", "system_prompt": "Be terse."},
        ),
    ]
    outcome = select(evals)
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev-old", "ev-new"]


def test_repeats_do_not_affect_compatibility():
    outcome = select([evaluation("ev-old", 1, repeats=1), evaluation("ev-new", 2, repeats=3)])
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev-old", "ev-new"]
    assert [e["repeats"] for e in outcome["compatible"]] == [1, 3]


def test_schema_and_format_versions_are_ignored():
    evals = [
        evaluation(
            "ev-old", 1, extra_config={"schema_version": 1}, extra_suite={"format_version": 1}
        ),
        evaluation(
            "ev-new", 2, extra_config={"schema_version": 2}, extra_suite={"format_version": 2}
        ),
    ]
    outcome = select(evals)
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev-old", "ev-new"]


def test_tags_and_other_settings_do_not_affect_compatibility():
    evals = [
        evaluation(
            "ev-old",
            1,
            extra_config={"tags": ["holdout"]},
            extra_suite={"min_pass_rate": 0.5, "calibrate": True},
        ),
        evaluation("ev-new", 2, extra_config={"readiness": {"min_pass_rate": 0.8}}),
    ]
    outcome = select(evals)
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev-old", "ev-new"]


def test_the_canonical_evaluation_is_the_latest_completed_one():
    evals = [
        evaluation("ev-done", 1),
        evaluation("ev-running", 2, status="running"),
    ]
    outcome = select(evals)
    assert outcome["source"]["canonical_evaluation_id"] == "ev-done"
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev-done"]
    assert reasons(outcome) == ["incomplete"]


def test_the_definition_fingerprint_tracks_the_definitions():
    base = select([evaluation("ev", 1)])["source"]["definition_fingerprint"]
    reordered = select([evaluation("ev", 1, cases=[case("b"), case("a")])])["source"][
        "definition_fingerprint"
    ]
    recategorized = select([evaluation("ev", 1, cases=[case("a", category="x"), case("b")])])[
        "source"
    ]["definition_fingerprint"]
    changed = select([evaluation("ev", 1, cases=[case("a", input="changed"), case("b")])])[
        "source"
    ]["definition_fingerprint"]
    assert reordered == base
    assert recategorized == base
    assert changed != base


def test_the_rubric_fingerprint_tracks_the_rubric_identity():
    base = select([evaluation("ev", 1)])["source"]["rubric_fingerprint"]
    assert select([evaluation("ev", 1, panel=[])])["source"]["rubric_fingerprint"] == base
    assert select([evaluation("ev", 1, rubric="Other.")])["source"]["rubric_fingerprint"] != base
    other_grader = {"model_id": "judge-2", "provider": "bedrock", "system_prompt": "Grade."}
    assert (
        select([evaluation("ev", 1, grader=other_grader)])["source"]["rubric_fingerprint"] != base
    )
    panel = [{"model_id": "judge-2", "provider": "bedrock", "system_prompt": None}]
    assert select([evaluation("ev", 1, panel=panel)])["source"]["rubric_fingerprint"] != base


# --------------------------------------------------------------------------- #
# Case outcomes
# --------------------------------------------------------------------------- #


def test_a_case_absent_from_the_result_is_missing():
    ev = evaluation("ev", 1, result_cases=[result_case("a")])
    entry = select([ev])["compatible"][0]
    assert entry["counts"] == {"passed": 1, "failed": 0, "error": 0, "missing": 1}
    assert entry["cases"][1] == {
        "id": "b",
        "outcome": "missing",
        "status": None,
        "score": None,
        "scores": [],
        "repeats": [],
        "run_ids": [],
    }


def test_error_statuses_are_errors_with_the_status_preserved():
    ev = evaluation(
        "ev",
        1,
        result_cases=[
            result_case("a", "error", score=None, error="the run blew up"),
            result_case("b", "judge_error", score=None),
        ],
    )
    entry = select([ev])["compatible"][0]
    assert entry["counts"] == {"passed": 0, "failed": 0, "error": 2, "missing": 0}
    first, second = entry["cases"]
    assert first["outcome"] == "error"
    assert first["status"] == "error"
    assert first["error"] == "the run blew up"
    assert second["outcome"] == "error"
    assert second["status"] == "judge_error"
    assert "error" not in second


def test_an_unknown_case_status_is_an_error():
    ev = evaluation("ev", 1, result_cases=[result_case("a", "weird", score=None), result_case("b")])
    entry = select([ev])["compatible"][0]
    assert entry["cases"][0]["outcome"] == "error"
    assert entry["cases"][0]["status"] == "weird"
    assert entry["counts"]["error"] == 1


def test_counts_cover_every_outcome():
    ev = evaluation(
        "ev",
        1,
        cases=[case("a"), case("b"), case("c"), case("d")],
        result_cases=[
            result_case("a", "passed"),
            result_case("b", "failed", score=0.0),
            result_case("c", "error", score=None),
            # d is absent from the result
        ],
    )
    entry = select([ev])["compatible"][0]
    assert entry["counts"] == {"passed": 1, "failed": 1, "error": 1, "missing": 1}


def test_repeats_and_run_ids_stay_with_their_own_evaluation():
    evals = [
        evaluation(
            "ev1",
            1,
            result_cases=[result_case("a", run_id="r1"), result_case("b", run_id="r2")],
        ),
        evaluation(
            "ev2",
            2,
            result_cases=[result_case("a", run_id="r3"), result_case("b", run_id="r4")],
        ),
    ]
    first, second = select(evals)["compatible"]
    assert first["cases"][0]["run_ids"] == ["r1"]
    assert second["cases"][0]["run_ids"] == ["r3"]
    assert first["cases"][0]["repeats"][0]["run_id"] == "r1"
    assert second["cases"][0]["repeats"][0]["run_id"] == "r3"


def test_an_unreadable_result_still_reports_every_case_missing():
    ev = evaluation("ev", 1)
    ev["result"] = {"cases": "not-a-list"}
    entry = select([ev])["compatible"][0]
    assert entry["counts"] == {"passed": 0, "failed": 0, "error": 0, "missing": 2}


def test_result_cases_that_are_not_mappings_are_skipped():
    ev = evaluation("ev", 1)
    ev["result"] = {"cases": ["junk", {"id": 5, "status": "passed"}, result_case("a")]}
    entry = select([ev])["compatible"][0]
    assert entry["cases"][0]["outcome"] == "passed"
    assert entry["cases"][1]["outcome"] == "missing"


def test_a_result_case_without_lists_reports_empty_lists():
    ev = evaluation("ev", 1)
    ev["result"] = {"cases": [{"id": "a", "status": "passed", "score": 1.0}]}
    case_a = select([ev])["compatible"][0]["cases"][0]
    assert case_a["scores"] == []
    assert case_a["repeats"] == []
    assert case_a["run_ids"] == []


# --------------------------------------------------------------------------- #
# Arms
# --------------------------------------------------------------------------- #


def test_arms_group_the_compatible_evaluations():
    evals = [
        evaluation("ev1", 1, arm="ref"),
        evaluation("ev2", 2, arm="cand"),
        evaluation("ev3", 3, arm="ref"),
        evaluation("ev4", 4),  # untagged
    ]
    outcome = select(evals)
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev1", "ev2", "ev3", "ev4"]
    assert outcome["arms"] == [
        {"arm": "ref", "evaluations": ["ev1", "ev3"], "count": 2},
        {"arm": "cand", "evaluations": ["ev2"], "count": 1},
    ]


def test_the_arm_identity_is_its_name():
    ev1 = evaluation("ev1", 1)
    ev1["config"]["arm"] = {"name": "ref", "baseline": True}
    ev2 = evaluation("ev2", 2, arm="ref")
    outcome = select([ev1, ev2])
    assert outcome["arms"] == [{"arm": "ref", "evaluations": ["ev1", "ev2"], "count": 2}]


def test_an_unreadable_arm_tag_means_no_arm():
    ev1 = evaluation("ev1", 1)
    ev1["config"]["arm"] = "ref"
    ev2 = evaluation("ev2", 2)
    ev2["config"]["arm"] = {"baseline": True}
    outcome = select([ev1, ev2])
    assert outcome["arms"] == []
    assert [e["arm"] for e in outcome["compatible"]] == [None, None]


# --------------------------------------------------------------------------- #
# Paired arms
# --------------------------------------------------------------------------- #


def test_paired_outcomes_for_two_arms():
    evals = [
        evaluation(
            "ev-ref",
            1,
            arm="ref",
            result_cases=[result_case("a", run_id="r1"), result_case("b", run_id="r2")],
        ),
        evaluation(
            "ev-cand",
            2,
            arm="cand",
            result_cases=[
                result_case("a", run_id="r3"),
                result_case("b", "failed", score=0.0, run_id="r4"),
            ],
        ),
    ]
    paired = select(evals, reference_arm="ref", candidate_arm="cand")["paired"]
    assert paired["reference_arm"] == "ref"
    assert paired["candidate_arm"] == "cand"
    assert paired["reference_evaluations"] == ["ev-ref"]
    assert paired["candidate_evaluations"] == ["ev-cand"]
    assert paired["paired_cases"] == 2
    case_a, case_b = paired["cases"]
    assert case_a["id"] == "a"
    assert case_a["paired"] is True
    assert case_a["reference"][0]["evaluation_id"] == "ev-ref"
    assert case_a["reference"][0]["outcome"] == "passed"
    assert case_a["reference"][0]["run_ids"] == ["r1"]
    assert case_a["candidate"][0]["evaluation_id"] == "ev-cand"
    assert case_b["paired"] is True  # a failure is still a verdict
    assert case_b["candidate"][0]["outcome"] == "failed"


def test_a_case_is_not_paired_when_one_side_errored():
    evals = [
        evaluation("ev-ref", 1, arm="ref"),
        evaluation(
            "ev-cand",
            2,
            arm="cand",
            result_cases=[result_case("a"), result_case("b", "error", score=None)],
        ),
    ]
    paired = select(evals, reference_arm="ref", candidate_arm="cand")["paired"]
    assert [c["paired"] for c in paired["cases"]] == [True, False]
    assert paired["paired_cases"] == 1


def test_a_case_is_not_paired_when_one_side_is_missing():
    evals = [
        evaluation("ev-ref", 1, arm="ref"),
        evaluation("ev-cand", 2, arm="cand", result_cases=[result_case("a")]),
    ]
    paired = select(evals, reference_arm="ref", candidate_arm="cand")["paired"]
    assert [c["paired"] for c in paired["cases"]] == [True, False]


def test_cases_are_not_paired_when_an_arm_has_several_evaluations():
    evals = [
        evaluation("ev-ref-1", 1, arm="ref"),
        evaluation("ev-ref-2", 2, arm="ref"),
        evaluation("ev-cand", 3, arm="cand"),
    ]
    paired = select(evals, reference_arm="ref", candidate_arm="cand")["paired"]
    assert paired["reference_evaluations"] == ["ev-ref-1", "ev-ref-2"]
    assert paired["paired_cases"] == 0
    assert all(not c["paired"] for c in paired["cases"])
    # both evaluations' evidence is still listed, unpooled
    assert len(paired["cases"][0]["reference"]) == 2


def test_other_arms_stay_compatible_but_out_of_the_pairing():
    evals = [
        evaluation("ev-ref", 1, arm="ref"),
        evaluation("ev-cand", 2, arm="cand"),
        evaluation("ev-other", 3, arm="other"),
    ]
    outcome = select(evals, reference_arm="ref", candidate_arm="cand")
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev-ref", "ev-cand", "ev-other"]
    assert [a["arm"] for a in outcome["arms"]] == ["ref", "cand", "other"]
    assert outcome["paired"]["reference_evaluations"] == ["ev-ref"]
    assert outcome["paired"]["candidate_evaluations"] == ["ev-cand"]


def test_a_selected_arm_without_a_compatible_evaluation_is_an_error():
    with pytest.raises(OptimizeError) as err:
        select([evaluation("ev", 1, arm="ref")], reference_arm="ref", candidate_arm="cand")
    assert err.value.code == "optimize_unknown_arm"
    assert err.value.detail["arms"] == ["cand"]
    assert err.value.detail["available"] == ["ref"]


def test_an_empty_history_with_arms_selected_is_an_error():
    with pytest.raises(OptimizeError) as err:
        select([], reference_arm="ref", candidate_arm="cand")
    assert err.value.code == "optimize_unknown_arm"


# --------------------------------------------------------------------------- #
# Empty histories, timestamps, and the shape of the outcome
# --------------------------------------------------------------------------- #


def test_an_empty_history_is_an_empty_preview():
    outcome = select([])
    assert outcome == {
        "source": None,
        "window": {"since": None, "until": None},
        "compatible": [],
        "exclusions": [],
        "arms": [],
    }


def test_a_history_with_nothing_usable_is_an_empty_preview():
    outcome = select([evaluation("ev", 1, kind="determinism")])
    assert outcome["source"] is None
    assert outcome["compatible"] == []
    assert outcome["arms"] == []
    assert reasons(outcome) == ["not_suite"]


def test_exclusions_come_out_in_input_order():
    evals = [
        evaluation("ev-changed", 1, cases=[case("a", input="changed"), case("b")]),
        evaluation("ev-kind", 2, kind="grade"),
        evaluation("ev-ok", 3),
        evaluation("ev-suite", 4, suite_name="other"),
    ]
    outcome = select(evals)
    assert [e["evaluation_id"] for e in outcome["exclusions"]] == [
        "ev-changed",
        "ev-kind",
        "ev-suite",
    ]
    assert reasons(outcome) == ["incompatible_case_definition", "not_suite", "different_suite"]
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev-ok"]


def test_datetime_timestamps_are_emitted_as_iso_strings():
    ev = evaluation("ev", 1, ts_value=datetime(2025, 1, 5, tzinfo=UTC))
    outcome = select([ev], since=datetime(2025, 1, 1, tzinfo=UTC))
    assert outcome["compatible"][0]["ts"] == "2025-01-05T00:00:00+00:00"


def test_a_naive_datetime_is_read_as_utc():
    ev = evaluation("ev", 1, ts_value=datetime(2025, 1, 5, 12))
    outcome = select(
        [ev],
        since=datetime(2025, 1, 1, tzinfo=UTC),
        until=datetime(2025, 2, 1, tzinfo=UTC),
    )
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev"]


def test_a_zulu_timestamp_parses():
    ev = evaluation("ev", 1, ts_value="2025-01-05T00:00:00Z")
    outcome = select([ev], until="2025-01-05T00:00:00+00:00")
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev"]


def test_an_unreadable_timestamp_falls_outside_a_window():
    outcome = select([evaluation("ev", 1, ts_value="garbage")], since=ts(1))
    assert reasons(outcome) == ["outside_window"]


def test_a_missing_timestamp_falls_outside_a_window():
    outcome = select([evaluation("ev", 1, ts_value=None)], since=ts(1))
    assert reasons(outcome) == ["outside_window"]


def test_an_unreadable_timestamp_sorts_oldest_without_a_window():
    evals = [evaluation("ev-bad", 1, ts_value="garbage"), evaluation("ev-good", 2)]
    outcome = select(evals)
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev-bad", "ev-good"]
    assert outcome["source"]["canonical_evaluation_id"] == "ev-good"


def test_the_outcome_is_json_able():
    evals = [
        evaluation(
            "ev-ref",
            1,
            arm="ref",
            ts_value=datetime(2025, 1, 1, tzinfo=UTC),
            result_cases=[
                result_case("a"),
                result_case("b", "error", score=None, error="boom"),
            ],
        ),
        evaluation("ev-cand", 2, arm="cand"),
        evaluation("ev-theirs", 3, user="bob"),
    ]
    outcome = select(evals, reference_arm="ref", candidate_arm="cand", viewer_user="alice")
    json.dumps(outcome)
    assert outcome["paired"]["paired_cases"] == 1
    assert reasons(outcome) == ["restricted"]


# --------------------------------------------------------------------------- #
# Stored configs produced by the evaluation schema
# --------------------------------------------------------------------------- #


def _stored_evaluation(eval_id: str, day: int, *, arm: str, model_id: str, system_prompt: str = ""):
    request = EvaluationRequest.model_validate(
        {
            "kind": "suite",
            "suite": {
                "name": "support",
                "run_config": {"model_id": model_id, "system_prompt": system_prompt},
                "cases": [
                    {"id": "a", "input": "What is your refund policy?"},
                    {
                        "id": "b",
                        "input": "How do I reset my password?",
                        "expected": "Email the reset link.",
                    },
                ],
            },
            "rubric": "Judge answers against the expected facts.",
            "grader": {"model_id": "judge-1"},
            "arm": {"name": arm},
        }
    )
    return {
        "id": eval_id,
        "ts": ts(day),
        "kind": "suite",
        "status": "completed",
        "config": request.stored_config(),
        "result": {"cases": [result_case("a"), result_case("b")]},
    }


def test_stored_configs_from_the_evaluation_schema_are_compatible():
    evals = [
        _stored_evaluation("ev-base", 1, arm="baseline", model_id="m1"),
        _stored_evaluation("ev-cand", 2, arm="candidate", model_id="m2", system_prompt="Be terse."),
    ]
    outcome = select(evals, reference_arm="baseline", candidate_arm="candidate")
    assert [e["evaluation_id"] for e in outcome["compatible"]] == ["ev-base", "ev-cand"]
    assert outcome["source"]["case_ids"] == ["a", "b"]
    assert outcome["source"]["pass_threshold"] == evals[0]["config"]["suite"]["pass_threshold"]
    assert outcome["source"]["canonical_evaluation_id"] == "ev-cand"
    assert outcome["paired"]["paired_cases"] == 2
