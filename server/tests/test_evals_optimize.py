"""Selecting compatible evaluation history for suite optimization (#115).

Each test pins one rule of the contract on hand-built stored-evaluation dicts:
the exclusion reasons and their order, the canonical definition, case/rubric/
threshold compatibility, restricted history, the window, arm selection, and
the paired view.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from nimbus.evals.optimize import OptimizeError, select_compatible_history

T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def _ts(offset_minutes: int) -> datetime:
    return T0 + timedelta(minutes=offset_minutes)


def case(
    case_id: str,
    *,
    input: str = "What is 2+2?",
    expected: str | None = "4",
    criteria: str | None = None,
    category: str | None = None,
    critical: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    """A suite case definition, as stored under ``config.suite.cases``."""
    entry: dict[str, Any] = {"id": case_id, "input": input}
    if expected is not None:
        entry["expected"] = expected
    if criteria is not None:
        entry["criteria"] = criteria
    if category is not None:
        entry["category"] = category
    if critical:
        entry["critical"] = True
    entry.update(extra)
    return entry


def result_case(
    case_id: str,
    status: str,
    *,
    score: float | None = None,
    scores: list[Any] | None = None,
    run_ids: list[str] | None = None,
    repeats: list[Any] | None = None,
    error: Any = None,
) -> dict[str, Any]:
    """A case entry in ``result.cases``."""
    entry: dict[str, Any] = {
        "id": case_id,
        "status": status,
        "score": score,
        "scores": scores if scores is not None else ([score] if score is not None else None),
        "run_ids": run_ids if run_ids is not None else [f"run-{case_id}"],
        "repeats": repeats
        if repeats is not None
        else [{"run_id": f"run-{case_id}", "ran": True, "score": score}],
        "error": error,
    }
    return entry


def evaluation(
    evaluation_id: str,
    *,
    ts: Any = None,
    kind: str = "suite",
    status: str = "completed",
    suite_name: str = "math",
    cases: list[dict[str, Any]] | None = None,
    result_cases: list[dict[str, Any]] | None = None,
    result: Any = ...,
    repeats: int = 1,
    pass_threshold: Any = 0.7,
    rubric: Any = "Be accurate.",
    grader: dict[str, Any] | None = None,
    panel: Any = None,
    arm: str | None = None,
    baseline: bool = False,
    user: str | None = None,
    run_config: dict[str, Any] | None = None,
    schema_version: Any = None,
    format_version: Any = None,
    **config_extra: Any,
) -> dict[str, Any]:
    """A stored-evaluation dict as :func:`select_compatible_history` reads it."""
    if cases is None:
        cases = [case("a"), case("b")]
    suite: dict[str, Any] = {
        "name": suite_name,
        "cases": cases,
        "repeats": repeats,
        "pass_threshold": pass_threshold,
        "run_config": run_config
        or {"model_id": "model-x", "provider": "bedrock", "system_prompt": "You are helpful."},
    }
    if format_version is not None:
        suite["format_version"] = format_version
    config: dict[str, Any] = {
        "suite": suite,
        "rubric": rubric,
        "grader": grader or {"model_id": "judge-x", "provider": "bedrock", "system_prompt": None},
    }
    if panel is not None:
        config["panel"] = panel
    if arm is not None:
        config["arm"] = {"name": arm}
        if baseline:
            config["arm"]["baseline"] = True
    if user is not None:
        config["user"] = user
    if schema_version is not None:
        config["schema_version"] = schema_version
    config.update(config_extra)

    if result is ...:
        if result_cases is None:
            result_cases = [
                result_case("a", "passed", score=1.0),
                result_case("b", "passed", score=1.0),
            ]
        result = {"cases": result_cases}

    return {
        "id": evaluation_id,
        "ts": ts if ts is not None else _ts(0),
        "kind": kind,
        "status": status,
        "config": config,
        "result": result,
    }


def reasons(result: dict[str, Any]) -> list[str]:
    return [entry["reason"] for entry in result["exclusions"]]


def exclusion_for(result: dict[str, Any], evaluation_id: str) -> dict[str, Any]:
    for entry in result["exclusions"]:
        if entry["evaluation_id"] == evaluation_id:
            return entry
    raise AssertionError(f"no exclusion for {evaluation_id}: {result['exclusions']}")


# --------------------------------------------------------------------------- #
# Empty history and the shape of the result
# --------------------------------------------------------------------------- #


def test_empty_history_is_an_empty_preview_not_an_error():
    result = select_compatible_history([], suite_name="math")
    assert result["source"] is None
    assert result["compatible"] == []
    assert result["exclusions"] == []
    assert result["arms"] == []
    assert "paired" not in result


def test_window_is_echoed_as_iso_strings():
    result = select_compatible_history(
        [], suite_name="math", since=_ts(0), until="2026-01-01T13:00:00+00:00"
    )
    assert result["window"] == {
        "since": _ts(0).isoformat(),
        "until": "2026-01-01T13:00:00+00:00",
    }


def test_a_single_compatible_evaluation_defines_the_source():
    result = select_compatible_history([evaluation("e1")], suite_name="math")
    assert result["source"] is not None
    assert result["source"]["suite_name"] == "math"
    assert result["source"]["case_ids"] == ["a", "b"]
    assert result["source"]["pass_threshold"] == 0.7
    assert result["source"]["canonical_evaluation_id"] == "e1"
    assert len(result["source"]["definition_fingerprint"]) == 16
    assert len(result["source"]["rubric_fingerprint"]) == 16
    assert [e["evaluation_id"] for e in result["compatible"]] == ["e1"]


# --------------------------------------------------------------------------- #
# Exclusion reasons
# --------------------------------------------------------------------------- #


def test_kind_other_than_suite_is_excluded_as_not_suite():
    result = select_compatible_history([evaluation("e1", kind="determinism")], suite_name="math")
    assert result["compatible"] == []
    assert reasons(result) == ["not_suite"]


def test_a_different_suite_name_is_excluded():
    result = select_compatible_history([evaluation("e1", suite_name="other")], suite_name="math")
    assert reasons(result) == ["different_suite"]
    assert exclusion_for(result, "e1")["evaluation_id"] == "e1"


def test_evaluations_outside_the_window_are_excluded():
    result = select_compatible_history(
        [
            evaluation("old", ts=_ts(-60)),
            evaluation("inside", ts=_ts(0)),
            evaluation("new", ts=_ts(60)),
        ],
        suite_name="math",
        since=_ts(-30),
        until=_ts(30),
    )
    assert [e["evaluation_id"] for e in result["compatible"]] == ["inside"]
    assert sorted(reasons(result)) == ["outside_window", "outside_window"]


def test_the_window_is_inclusive_on_both_ends():
    result = select_compatible_history(
        [evaluation("low", ts=_ts(0)), evaluation("high", ts=_ts(30))],
        suite_name="math",
        since=_ts(0),
        until=_ts(30),
    )
    assert [e["evaluation_id"] for e in result["compatible"]] == ["low", "high"]


def test_status_other_than_completed_is_incomplete():
    for status in ("pending", "running", "error", "cancelled"):
        result = select_compatible_history([evaluation("e1", status=status)], suite_name="math")
        assert reasons(result) == ["incomplete"], status


def test_a_completed_evaluation_without_a_result_is_incomplete():
    result = select_compatible_history([evaluation("e1", result=None)], suite_name="math")
    assert reasons(result) == ["incomplete"]


def test_duplicate_case_ids_are_malformed():
    result = select_compatible_history(
        [evaluation("e1", cases=[case("a"), case("a")])], suite_name="math"
    )
    assert reasons(result) == ["malformed"]
    assert "duplicate" in exclusion_for(result, "e1")["message"]


def test_empty_case_ids_are_malformed():
    result = select_compatible_history(
        [evaluation("e1", cases=[case("a"), {"id": "", "input": "x"}])],
        suite_name="math",
    )
    assert reasons(result) == ["malformed"]


def test_a_case_without_an_id_is_malformed():
    result = select_compatible_history(
        [evaluation("e1", cases=[case("a"), {"input": "x"}])], suite_name="math"
    )
    assert reasons(result) == ["malformed"]


def test_an_empty_case_list_is_malformed():
    result = select_compatible_history([evaluation("e1", cases=[])], suite_name="math")
    assert reasons(result) == ["malformed"]


def test_a_non_numeric_threshold_is_malformed():
    for threshold in ("high", None, True, [0.7]):
        result = select_compatible_history(
            [evaluation("e1", pass_threshold=threshold)], suite_name="math"
        )
        assert reasons(result) == ["malformed"], threshold


def test_an_integer_threshold_is_accepted():
    result = select_compatible_history([evaluation("e1", pass_threshold=1)], suite_name="math")
    assert result["source"]["pass_threshold"] == 1.0
    assert result["compatible"] != []


# --------------------------------------------------------------------------- #
# Canonical definition and compatibility
# --------------------------------------------------------------------------- #


def test_the_latest_evaluation_fixes_the_canonical_definition():
    result = select_compatible_history(
        [
            evaluation("old", ts=_ts(0), cases=[case("a"), case("b")]),
            evaluation("new", ts=_ts(10), cases=[case("a"), case("b"), case("c")]),
        ],
        suite_name="math",
    )
    # The latest has three cases; the older two-case evaluation no longer matches.
    assert result["source"]["canonical_evaluation_id"] == "new"
    assert result["source"]["case_ids"] == ["a", "b", "c"]
    assert [e["evaluation_id"] for e in result["compatible"]] == ["new"]
    assert reasons(result) == ["incompatible_case_definition"]


def test_reordered_cases_are_compatible():
    result = select_compatible_history(
        [
            evaluation("e1", ts=_ts(0), cases=[case("a"), case("b")]),
            evaluation("e2", ts=_ts(10), cases=[case("b"), case("a")]),
        ],
        suite_name="math",
    )
    assert [e["evaluation_id"] for e in result["compatible"]] == ["e1", "e2"]
    assert result["exclusions"] == []


def test_a_changed_prompt_is_an_incompatible_case_definition():
    result = select_compatible_history(
        [
            evaluation("e1", ts=_ts(0), cases=[case("a", input="What is 2+2?")]),
            evaluation("e2", ts=_ts(10), cases=[case("a", input="What is 3+3?")]),
        ],
        suite_name="math",
    )
    assert [e["evaluation_id"] for e in result["compatible"]] == ["e2"]
    assert reasons(result) == ["incompatible_case_definition"]


def test_a_changed_expected_answer_is_an_incompatible_case_definition():
    result = select_compatible_history(
        [
            evaluation("e1", ts=_ts(0), cases=[case("a", expected="4")]),
            evaluation("e2", ts=_ts(10), cases=[case("a", expected="5")]),
        ],
        suite_name="math",
    )
    assert reasons(result) == ["incompatible_case_definition"]


def test_a_changed_critical_flag_is_an_incompatible_case_definition():
    result = select_compatible_history(
        [
            evaluation("e1", ts=_ts(0), cases=[case("a")]),
            evaluation("e2", ts=_ts(10), cases=[case("a", critical=True)]),
        ],
        suite_name="math",
    )
    assert reasons(result) == ["incompatible_case_definition"]


def test_an_unknown_case_field_still_distinguishes_definitions():
    result = select_compatible_history(
        [
            evaluation("e1", ts=_ts(0), cases=[case("a", holdout=True)]),
            evaluation("e2", ts=_ts(10), cases=[case("a", holdout=False)]),
        ],
        suite_name="math",
    )
    assert reasons(result) == ["incompatible_case_definition"]


def test_case_category_does_not_affect_compatibility():
    result = select_compatible_history(
        [
            evaluation("e1", ts=_ts(0), cases=[case("a", category="arithmetic")]),
            evaluation("e2", ts=_ts(10), cases=[case("a", category="reasoning")]),
        ],
        suite_name="math",
    )
    assert [e["evaluation_id"] for e in result["compatible"]] == ["e1", "e2"]


def test_case_id_sets_must_match_exactly():
    result = select_compatible_history(
        [
            evaluation("e1", ts=_ts(0), cases=[case("a"), case("b")]),
            evaluation("e2", ts=_ts(10), cases=[case("a"), case("c")]),
        ],
        suite_name="math",
    )
    assert reasons(result) == ["incompatible_case_definition"]


def test_a_changed_rubric_is_incompatible():
    result = select_compatible_history(
        [
            evaluation("e1", ts=_ts(0), rubric="Be accurate."),
            evaluation("e2", ts=_ts(10), rubric="Be brief."),
        ],
        suite_name="math",
    )
    assert reasons(result) == ["incompatible_rubric"]


def test_a_changed_grader_model_is_incompatible():
    result = select_compatible_history(
        [
            evaluation("e1", ts=_ts(0), grader={"model_id": "j1", "provider": "bedrock"}),
            evaluation("e2", ts=_ts(10), grader={"model_id": "j2", "provider": "bedrock"}),
        ],
        suite_name="math",
    )
    assert reasons(result) == ["incompatible_rubric"]


def test_a_changed_grader_system_prompt_is_incompatible():
    result = select_compatible_history(
        [
            evaluation(
                "e1",
                ts=_ts(0),
                grader={"model_id": "j", "provider": "bedrock", "system_prompt": "A"},
            ),
            evaluation(
                "e2",
                ts=_ts(10),
                grader={"model_id": "j", "provider": "bedrock", "system_prompt": "B"},
            ),
        ],
        suite_name="math",
    )
    assert reasons(result) == ["incompatible_rubric"]


def test_a_changed_panel_is_incompatible():
    panel_a = [{"model_id": "p1", "provider": "bedrock"}]
    panel_b = [{"model_id": "p2", "provider": "bedrock"}]
    result = select_compatible_history(
        [
            evaluation("e1", ts=_ts(0), panel=panel_a),
            evaluation("e2", ts=_ts(10), panel=panel_b),
        ],
        suite_name="math",
    )
    assert reasons(result) == ["incompatible_rubric"]


def test_a_panel_vs_no_panel_is_incompatible():
    result = select_compatible_history(
        [
            evaluation("e1", ts=_ts(0), panel=None),
            evaluation("e2", ts=_ts(10), panel=[{"model_id": "p1", "provider": "bedrock"}]),
        ],
        suite_name="math",
    )
    assert reasons(result) == ["incompatible_rubric"]


def test_a_changed_threshold_is_incompatible():
    result = select_compatible_history(
        [
            evaluation("e1", ts=_ts(0), pass_threshold=0.7),
            evaluation("e2", ts=_ts(10), pass_threshold=0.9),
        ],
        suite_name="math",
    )
    assert reasons(result) == ["incompatible_threshold"]
    detail = exclusion_for(result, "e1")["detail"]
    assert detail == {"threshold": 0.7, "canonical": 0.9}


def test_run_config_model_and_prompt_do_not_affect_compatibility():
    result = select_compatible_history(
        [
            evaluation(
                "e1",
                ts=_ts(0),
                run_config={"model_id": "m1", "provider": "bedrock", "system_prompt": "A"},
            ),
            evaluation(
                "e2",
                ts=_ts(10),
                run_config={"model_id": "m2", "provider": "bedrock", "system_prompt": "B"},
            ),
        ],
        suite_name="math",
    )
    assert [e["evaluation_id"] for e in result["compatible"]] == ["e1", "e2"]


def test_repeats_do_not_affect_compatibility():
    result = select_compatible_history(
        [
            evaluation("e1", ts=_ts(0), repeats=1),
            evaluation("e2", ts=_ts(10), repeats=5),
        ],
        suite_name="math",
    )
    assert [e["evaluation_id"] for e in result["compatible"]] == ["e1", "e2"]


def test_schema_and_format_versions_are_ignored():
    result = select_compatible_history(
        [
            evaluation("e1", ts=_ts(0), schema_version=1, format_version=1),
            evaluation("e2", ts=_ts(10), schema_version=2, format_version=99),
        ],
        suite_name="math",
    )
    assert [e["evaluation_id"] for e in result["compatible"]] == ["e1", "e2"]


def test_tags_do_not_affect_compatibility():
    result = select_compatible_history(
        [
            evaluation("e1", ts=_ts(0), tags=["nightly"]),
            evaluation("e2", ts=_ts(10), tags=["release", "holdout"]),
        ],
        suite_name="math",
    )
    assert [e["evaluation_id"] for e in result["compatible"]] == ["e1", "e2"]


def test_compatible_entries_are_ascending_by_ts():
    result = select_compatible_history(
        [
            evaluation("late", ts=_ts(20)),
            evaluation("early", ts=_ts(0)),
            evaluation("mid", ts=_ts(10)),
        ],
        suite_name="math",
    )
    assert [e["evaluation_id"] for e in result["compatible"]] == ["early", "mid", "late"]


# --------------------------------------------------------------------------- #
# Case outcomes: passed, failed, error, missing
# --------------------------------------------------------------------------- #


def test_case_outcomes_distinguish_passed_failed_error_and_missing():
    result = select_compatible_history(
        [
            evaluation(
                "e1",
                cases=[case("a"), case("b"), case("c"), case("d")],
                result_cases=[
                    result_case("a", "passed", score=1.0),
                    result_case("b", "failed", score=0.2),
                    result_case("c", "error", error={"code": "run_failed", "message": "boom"}),
                    # d is absent from the result: missing
                ],
            )
        ],
        suite_name="math",
    )
    entry = result["compatible"][0]
    outcomes = {c["id"]: c["outcome"] for c in entry["cases"]}
    assert outcomes == {"a": "passed", "b": "failed", "c": "error", "d": "missing"}
    assert entry["counts"] == {"passed": 1, "failed": 1, "error": 1, "missing": 1}


def test_judge_error_preserves_its_status_under_the_error_outcome():
    result = select_compatible_history(
        [
            evaluation(
                "e1",
                cases=[case("a")],
                result_cases=[
                    result_case(
                        "a", "judge_error", error={"code": "judge_error", "message": "no verdict"}
                    )
                ],
            )
        ],
        suite_name="math",
    )
    entry = result["compatible"][0]["cases"][0]
    assert entry["outcome"] == "error"
    assert entry["status"] == "judge_error"
    assert entry["error"] == {"code": "judge_error", "message": "no verdict"}


def test_a_missing_case_does_not_exclude_the_evaluation():
    result = select_compatible_history(
        [
            evaluation(
                "e1",
                cases=[case("a"), case("b")],
                result_cases=[result_case("a", "passed", score=1.0)],
            )
        ],
        suite_name="math",
    )
    assert [e["evaluation_id"] for e in result["compatible"]] == ["e1"]
    assert result["compatible"][0]["counts"]["missing"] == 1


def test_repeats_and_run_ids_stay_under_their_own_evaluation():
    result = select_compatible_history(
        [
            evaluation(
                "e1",
                ts=_ts(0),
                repeats=2,
                result_cases=[
                    result_case(
                        "a",
                        "passed",
                        score=1.0,
                        scores=[1.0, 1.0],
                        run_ids=["run-e1-a-1", "run-e1-a-2"],
                        repeats=[
                            {"run_id": "run-e1-a-1", "ran": True, "score": 1.0},
                            {"run_id": "run-e1-a-2", "ran": True, "score": 1.0},
                        ],
                    )
                ],
                cases=[case("a")],
            ),
            evaluation(
                "e2",
                ts=_ts(10),
                repeats=3,
                result_cases=[
                    result_case(
                        "a",
                        "failed",
                        score=0.1,
                        scores=[0.1, 0.2, 0.0],
                        run_ids=["run-e2-a-1"],
                        repeats=[
                            {"run_id": "run-e2-a-1", "ran": True, "score": 0.1},
                            {"run_id": None, "ran": False, "score": 0.0},
                            {"run_id": None, "ran": False, "score": 0.0},
                        ],
                    )
                ],
                cases=[case("a")],
            ),
        ],
        suite_name="math",
    )
    first, second = result["compatible"]
    assert first["repeats"] == 2
    assert second["repeats"] == 3
    assert first["cases"][0]["run_ids"] == ["run-e1-a-1", "run-e1-a-2"]
    assert second["cases"][0]["run_ids"] == ["run-e2-a-1"]
    assert len(second["cases"][0]["repeats"]) == 3
    # Nothing pooled: each evaluation keeps exactly its own repeats.
    assert first["cases"][0]["repeats"] != second["cases"][0]["repeats"]


def test_arm_names_group_the_compatible_evaluations():
    result = select_compatible_history(
        [
            evaluation("e1", ts=_ts(0), arm="baseline"),
            evaluation("e2", ts=_ts(10), arm="candidate"),
            evaluation("e3", ts=_ts(20), arm="baseline"),
            evaluation("e4", ts=_ts(30)),
        ],
        suite_name="math",
    )
    assert result["arms"] == [
        {"arm": None, "evaluations": ["e4"], "count": 1},
        {"arm": "baseline", "evaluations": ["e1", "e3"], "count": 2},
        {"arm": "candidate", "evaluations": ["e2"], "count": 1},
    ]


# --------------------------------------------------------------------------- #
# Restricted history
# --------------------------------------------------------------------------- #


def test_another_users_evaluation_is_restricted_and_leaks_nothing():
    result = select_compatible_history(
        [
            evaluation("mine", ts=_ts(0), user="alice"),
            evaluation("theirs", ts=_ts(10), user="bob"),
        ],
        suite_name="math",
        viewer_user="alice",
    )
    assert [e["evaluation_id"] for e in result["compatible"]] == ["mine"]
    restricted = [e for e in result["exclusions"] if e["reason"] == "restricted"]
    assert len(restricted) == 1
    entry = restricted[0]
    # No id, no outcome, no reasoning about the hidden evaluation.
    assert entry["evaluation_id"] is None
    assert "theirs" not in entry["message"]
    assert "bob" not in entry["message"]
    assert "detail" not in entry


def test_viewer_user_none_restricts_nothing():
    result = select_compatible_history(
        [
            evaluation("e1", ts=_ts(0), user="alice"),
            evaluation("e2", ts=_ts(10), user="bob"),
        ],
        suite_name="math",
        viewer_user=None,
    )
    assert [e["evaluation_id"] for e in result["compatible"]] == ["e1", "e2"]
    assert result["exclusions"] == []


def test_an_evaluation_without_a_user_is_visible_to_any_viewer():
    result = select_compatible_history(
        [evaluation("e1", user=None)], suite_name="math", viewer_user="alice"
    )
    assert [e["evaluation_id"] for e in result["compatible"]] == ["e1"]


def test_the_viewers_own_evaluation_is_not_restricted():
    result = select_compatible_history(
        [evaluation("e1", user="alice")], suite_name="math", viewer_user="alice"
    )
    assert [e["evaluation_id"] for e in result["compatible"]] == ["e1"]


def test_a_restricted_evaluation_cannot_become_canonical():
    # Bob's newer evaluation would fix the canonical definition if it were visible.
    result = select_compatible_history(
        [
            evaluation("mine", ts=_ts(0), user="alice", cases=[case("a")]),
            evaluation("theirs", ts=_ts(10), user="bob", cases=[case("a"), case("b")]),
        ],
        suite_name="math",
        viewer_user="alice",
    )
    assert result["source"]["canonical_evaluation_id"] == "mine"
    assert result["source"]["case_ids"] == ["a"]


# --------------------------------------------------------------------------- #
# Window and arm-selection errors
# --------------------------------------------------------------------------- #


def test_an_inverted_window_raises():
    with pytest.raises(OptimizeError) as caught:
        select_compatible_history([], suite_name="math", since=_ts(10), until=_ts(0))
    assert caught.value.code == "optimize_window_inverted"


def test_exactly_one_arm_raises():
    with pytest.raises(OptimizeError) as caught:
        select_compatible_history([], suite_name="math", reference_arm="a")
    assert caught.value.code == "optimize_arm_selection_incomplete"
    with pytest.raises(OptimizeError) as caught:
        select_compatible_history([], suite_name="math", candidate_arm="b")
    assert caught.value.code == "optimize_arm_selection_incomplete"


def test_the_same_arm_twice_raises():
    with pytest.raises(OptimizeError) as caught:
        select_compatible_history([], suite_name="math", reference_arm="a", candidate_arm="a")
    assert caught.value.code == "optimize_same_arm"


def test_an_unknown_reference_arm_raises():
    with pytest.raises(OptimizeError) as caught:
        select_compatible_history(
            [evaluation("e1", arm="baseline")],
            suite_name="math",
            reference_arm="ghost",
            candidate_arm="baseline",
        )
    assert caught.value.code == "optimize_unknown_arm"


def test_an_unknown_candidate_arm_raises():
    with pytest.raises(OptimizeError) as caught:
        select_compatible_history(
            [evaluation("e1", arm="baseline")],
            suite_name="math",
            reference_arm="baseline",
            candidate_arm="ghost",
        )
    assert caught.value.code == "optimize_unknown_arm"


def test_arms_with_no_compatible_evaluation_raise_even_on_empty_history():
    with pytest.raises(OptimizeError) as caught:
        select_compatible_history([], suite_name="math", reference_arm="a", candidate_arm="b")
    assert caught.value.code == "optimize_unknown_arm"


# --------------------------------------------------------------------------- #
# The paired view
# --------------------------------------------------------------------------- #


def test_paired_view_lines_up_reference_and_candidate_per_case():
    result = select_compatible_history(
        [
            evaluation(
                "ref",
                ts=_ts(0),
                arm="baseline",
                cases=[case("a"), case("b")],
                result_cases=[
                    result_case("a", "passed", score=1.0),
                    result_case("b", "failed", score=0.1),
                ],
            ),
            evaluation(
                "cand",
                ts=_ts(10),
                arm="candidate",
                cases=[case("a"), case("b")],
                result_cases=[
                    result_case("a", "failed", score=0.2),
                    result_case("b", "passed", score=0.9),
                ],
            ),
        ],
        suite_name="math",
        reference_arm="baseline",
        candidate_arm="candidate",
    )
    paired = result["paired"]
    assert paired["reference_arm"] == "baseline"
    assert paired["candidate_arm"] == "candidate"
    assert paired["reference_evaluations"] == ["ref"]
    assert paired["candidate_evaluations"] == ["cand"]
    assert paired["paired_cases"] == 2
    by_id = {c["id"]: c for c in paired["cases"]}
    assert by_id["a"]["paired"] is True
    assert by_id["a"]["reference"][0]["evaluation_id"] == "ref"
    assert by_id["a"]["reference"][0]["outcome"] == "passed"
    assert by_id["a"]["candidate"][0]["outcome"] == "failed"
    assert by_id["b"]["paired"] is True


def test_a_case_is_not_paired_when_either_side_errored():
    result = select_compatible_history(
        [
            evaluation(
                "ref",
                arm="baseline",
                cases=[case("a")],
                result_cases=[result_case("a", "error", error={"code": "x", "message": "y"})],
            ),
            evaluation(
                "cand",
                arm="candidate",
                cases=[case("a")],
                result_cases=[result_case("a", "passed", score=1.0)],
            ),
        ],
        suite_name="math",
        reference_arm="baseline",
        candidate_arm="candidate",
    )
    assert result["paired"]["cases"][0]["paired"] is False
    assert result["paired"]["paired_cases"] == 0


def test_a_case_is_not_paired_when_either_side_is_missing():
    result = select_compatible_history(
        [
            evaluation(
                "ref",
                arm="baseline",
                cases=[case("a"), case("b")],
                result_cases=[result_case("a", "passed", score=1.0)],
            ),
            evaluation(
                "cand",
                arm="candidate",
                cases=[case("a"), case("b")],
                result_cases=[
                    result_case("a", "passed", score=1.0),
                    result_case("b", "passed", score=1.0),
                ],
            ),
        ],
        suite_name="math",
        reference_arm="baseline",
        candidate_arm="candidate",
    )
    by_id = {c["id"]: c for c in result["paired"]["cases"]}
    assert by_id["a"]["paired"] is True
    assert by_id["b"]["paired"] is False
    assert by_id["b"]["reference"] == [] or by_id["b"]["reference"][0]["outcome"] == "missing"


def test_repeated_evaluations_of_an_arm_are_not_paired():
    result = select_compatible_history(
        [
            evaluation("ref1", ts=_ts(0), arm="baseline"),
            evaluation("ref2", ts=_ts(5), arm="baseline"),
            evaluation("cand", ts=_ts(10), arm="candidate"),
        ],
        suite_name="math",
        reference_arm="baseline",
        candidate_arm="candidate",
    )
    paired = result["paired"]
    assert paired["reference_evaluations"] == ["ref1", "ref2"]
    assert paired["paired_cases"] == 0
    assert all(not c["paired"] for c in paired["cases"])
    # Both reference evaluations still appear per case.
    assert len(paired["cases"][0]["reference"]) == 2


def test_other_arms_stay_in_compatible_and_arms_but_out_of_paired():
    result = select_compatible_history(
        [
            evaluation("ref", ts=_ts(0), arm="baseline"),
            evaluation("cand", ts=_ts(10), arm="candidate"),
            evaluation("other", ts=_ts(20), arm="third"),
        ],
        suite_name="math",
        reference_arm="baseline",
        candidate_arm="candidate",
    )
    assert [e["evaluation_id"] for e in result["compatible"]] == ["ref", "cand", "other"]
    assert [a["arm"] for a in result["arms"]] == ["baseline", "candidate", "third"]
    paired = result["paired"]
    assert paired["reference_evaluations"] == ["ref"]
    assert paired["candidate_evaluations"] == ["cand"]
    assert all(
        entry["evaluation_id"] != "other"
        for case in paired["cases"]
        for entry in case["reference"] + case["candidate"]
    )


def test_no_paired_key_without_arm_selection():
    result = select_compatible_history([evaluation("e1", arm="baseline")], suite_name="math")
    assert "paired" not in result


# --------------------------------------------------------------------------- #
# The result is JSON-able
# --------------------------------------------------------------------------- #


def test_the_result_serializes_to_json():
    import json

    result = select_compatible_history(
        [
            evaluation("e1", ts=_ts(0), arm="baseline", user="alice"),
            evaluation("e2", ts=_ts(10), arm="candidate"),
            evaluation("e3", ts=_ts(20), kind="grade"),
        ],
        suite_name="math",
        since=_ts(-10),
        until=_ts(30),
        reference_arm="baseline",
        candidate_arm="candidate",
        viewer_user="alice",
    )
    text = json.dumps(result)
    assert json.loads(text)["source"]["suite_name"] == "math"


def test_iso_string_timestamps_are_accepted():
    result = select_compatible_history(
        [
            evaluation("e1", ts="2026-01-01T12:00:00+00:00"),
            evaluation("e2", ts="2026-01-01T12:30:00+00:00"),
        ],
        suite_name="math",
        since="2026-01-01T00:00:00+00:00",
        until="2026-01-02T00:00:00+00:00",
    )
    assert [e["evaluation_id"] for e in result["compatible"]] == ["e1", "e2"]
    assert result["compatible"][0]["ts"] == "2026-01-01T12:00:00+00:00"


def test_naive_datetimes_are_read_as_utc():
    naive = datetime(2026, 1, 1, 12, 0, 0)  # no tzinfo
    result = select_compatible_history(
        [evaluation("e1", ts=naive)],
        suite_name="math",
        since=datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
        until=datetime(2026, 1, 2, 0, 0, 0, tzinfo=UTC),
    )
    assert [e["evaluation_id"] for e in result["compatible"]] == ["e1"]


def test_mixing_naive_and_aware_timestamps_sorts_without_error():
    result = select_compatible_history(
        [
            evaluation("aware", ts=datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)),
            evaluation("naive", ts=datetime(2026, 1, 1, 11, 0, 0)),
        ],
        suite_name="math",
    )
    assert [e["evaluation_id"] for e in result["compatible"]] == ["naive", "aware"]
