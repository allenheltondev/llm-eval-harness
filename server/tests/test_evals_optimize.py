"""Selecting compatible evaluation history for an optimization.

Each test pins one rule of the contract on hand-built stored evaluations:
the exclusion pipeline and its reasons, the canonical definition, case and
rubric identity, restricted history, arms and the paired selection.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from nimbus.evals.optimize import OptimizeError, select_compatible_history

SUITE = "checkout"
T0 = "2024-01-01T00:00:00+00:00"
T1 = "2024-01-02T00:00:00+00:00"
T2 = "2024-01-03T00:00:00+00:00"
T3 = "2024-01-04T00:00:00+00:00"

#: Distinguishes "the caller did not pass this" from "the caller passed None".
_UNSET: Any = object()


def case(case_id: str, **fields: Any) -> dict[str, Any]:
    return {"id": case_id, "input": f"input-{case_id}", **fields}


def result_case(
    case_id: str,
    status: str,
    *,
    score: float | None = 1.0,
    run_ids: list[str] | None = None,
    error: Any = None,
) -> dict[str, Any]:
    return {
        "id": case_id,
        "status": status,
        "score": score,
        "scores": [score],
        "repeats": [{"run_id": f"run-{case_id}", "ran": True, "score": score}],
        "run_ids": [f"run-{case_id}"] if run_ids is None else run_ids,
        "error": error,
    }


def evaluation(
    evaluation_id: str,
    ts: Any,
    *,
    kind: str = "suite",
    status: str = "completed",
    suite_name: Any = SUITE,
    cases: Any = _UNSET,
    repeats: Any = 1,
    pass_threshold: Any = 0.7,
    rubric: Any = "rubric-v1",
    grader: Any = None,
    panel: Any = None,
    arm: Any = None,
    user: Any = None,
    run_config: Any = None,
    result: Any = _UNSET,
    extra_config: dict[str, Any] | None = None,
    extra_suite: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A stored-evaluation dict in the shape the contract describes."""
    if cases is _UNSET:
        cases = [case("a"), case("b")]
    if result is _UNSET:
        result = {
            "cases": [
                result_case("a", "passed"),
                result_case("b", "failed", score=0.2),
            ]
        }
    suite: dict[str, Any] = {
        "name": suite_name,
        "cases": cases,
        "repeats": repeats,
        "pass_threshold": pass_threshold,
        "run_config": run_config
        or {"model_id": "model-x", "provider": "bedrock", "system_prompt": "be nice"},
    }
    suite.update(extra_suite or {})
    config: dict[str, Any] = {
        "suite": suite,
        "rubric": rubric,
        "grader": grader
        or {"model_id": "judge-x", "provider": "bedrock", "system_prompt": "grade well"},
    }
    if panel is not None:
        config["panel"] = panel
    if arm is not None:
        config["arm"] = arm
    if user is not None:
        config["user"] = user
    config.update(extra_config or {})
    return {
        "id": evaluation_id,
        "ts": ts,
        "kind": kind,
        "status": status,
        "config": config,
        "result": result,
    }


def reasons(preview: dict[str, Any]) -> dict[Any, str]:
    """Map evaluation id -> exclusion reason (restricted entries map None)."""
    return {entry["evaluation_id"]: entry["reason"] for entry in preview["exclusions"]}


# --------------------------------------------------------------------------- #
# Empty history and the shape of the preview
# --------------------------------------------------------------------------- #


def test_empty_history_is_an_empty_preview_not_an_error():
    preview = select_compatible_history([], suite_name=SUITE)

    assert preview["source"] is None
    assert preview["compatible"] == []
    assert preview["exclusions"] == []
    assert preview["arms"] == []
    assert preview["window"] == {"since": None, "until": None}
    assert "paired" not in preview


def test_a_single_evaluation_is_its_own_canonical_source():
    preview = select_compatible_history([evaluation("e1", T1)], suite_name=SUITE)

    assert [entry["evaluation_id"] for entry in preview["compatible"]] == ["e1"]
    source = preview["source"]
    assert source["suite_name"] == SUITE
    assert source["case_ids"] == ["a", "b"]
    assert source["pass_threshold"] == 0.7
    assert source["canonical_evaluation_id"] == "e1"
    assert isinstance(source["definition_fingerprint"], str)
    assert isinstance(source["rubric_fingerprint"], str)
    assert preview["exclusions"] == []


def test_the_preview_is_json_able():
    preview = select_compatible_history(
        [evaluation("e1", datetime(2024, 1, 1, tzinfo=UTC))],
        suite_name=SUITE,
        since=datetime(2023, 12, 31, tzinfo=UTC),
    )
    json.dumps(preview)


# --------------------------------------------------------------------------- #
# The exclusion pipeline
# --------------------------------------------------------------------------- #


def test_a_non_suite_evaluation_is_excluded_as_not_suite():
    preview = select_compatible_history(
        [evaluation("e1", T1), evaluation("e2", T2, kind="determinism")], suite_name=SUITE
    )

    assert reasons(preview) == {"e2": "not_suite"}
    assert [entry["evaluation_id"] for entry in preview["compatible"]] == ["e1"]


def test_another_suite_is_excluded_as_different_suite():
    preview = select_compatible_history(
        [evaluation("e1", T1), evaluation("e2", T2, suite_name="other")], suite_name=SUITE
    )

    assert reasons(preview) == {"e2": "different_suite"}


def test_a_suite_evaluation_with_no_suite_config_is_a_different_suite():
    broken = evaluation("e2", T2)
    del broken["config"]["suite"]

    preview = select_compatible_history([evaluation("e1", T1), broken], suite_name=SUITE)

    assert reasons(preview) == {"e2": "different_suite"}


def test_evaluations_outside_the_window_are_excluded():
    preview = select_compatible_history(
        [evaluation("e0", T0), evaluation("e1", T1), evaluation("e2", T2), evaluation("e3", T3)],
        suite_name=SUITE,
        since=T1,
        until=T2,
    )

    assert reasons(preview) == {"e0": "outside_window", "e3": "outside_window"}
    assert [entry["evaluation_id"] for entry in preview["compatible"]] == ["e1", "e2"]


def test_the_window_bounds_are_inclusive():
    preview = select_compatible_history(
        [evaluation("e1", T1), evaluation("e2", T2)],
        suite_name=SUITE,
        since=T1,
        until=T2,
    )

    assert [entry["evaluation_id"] for entry in preview["compatible"]] == ["e1", "e2"]
    assert preview["exclusions"] == []


def test_the_window_accepts_datetimes_and_naive_values_read_as_utc():
    preview = select_compatible_history(
        [evaluation("e1", datetime(2024, 1, 2))],  # naive: read as UTC
        suite_name=SUITE,
        since=datetime(2024, 1, 1, tzinfo=UTC),
        until=datetime(2024, 1, 3, tzinfo=UTC),
    )

    assert [entry["evaluation_id"] for entry in preview["compatible"]] == ["e1"]


def test_an_inverted_window_raises():
    with pytest.raises(OptimizeError) as caught:
        select_compatible_history([], suite_name=SUITE, since=T2, until=T1)

    assert caught.value.code == "optimize_window_inverted"


def test_an_unparseable_window_bound_raises():
    with pytest.raises(OptimizeError) as caught:
        select_compatible_history([], suite_name=SUITE, since="not-a-date")

    assert caught.value.code == "optimize_window_invalid"


def test_a_window_bound_that_is_neither_datetime_nor_string_raises():
    with pytest.raises(OptimizeError) as caught:
        select_compatible_history([], suite_name=SUITE, until=123)

    assert caught.value.code == "optimize_window_invalid"


def test_an_evaluation_with_an_unreadable_timestamp_is_malformed():
    preview = select_compatible_history(
        [evaluation("e1", T1), evaluation("e2", "not-a-date")], suite_name=SUITE
    )

    assert reasons(preview) == {"e2": "malformed"}


def test_an_evaluation_with_a_non_string_timestamp_is_malformed():
    preview = select_compatible_history(
        [evaluation("e1", T1), evaluation("e2", 123)], suite_name=SUITE
    )

    assert reasons(preview) == {"e2": "malformed"}


@pytest.mark.parametrize("status", ["pending", "running", "error", "cancelled"])
def test_a_non_completed_evaluation_is_incomplete(status):
    preview = select_compatible_history(
        [evaluation("e1", T1), evaluation("e2", T2, status=status)], suite_name=SUITE
    )

    assert reasons(preview) == {"e2": "incomplete"}


def test_a_completed_evaluation_with_no_result_is_incomplete():
    preview = select_compatible_history(
        [evaluation("e1", T1), evaluation("e2", T2, result=None)], suite_name=SUITE
    )

    assert reasons(preview) == {"e2": "incomplete"}


def test_an_evaluation_with_no_result_key_at_all_is_incomplete():
    broken = evaluation("e2", T2)
    del broken["result"]

    preview = select_compatible_history([evaluation("e1", T1), broken], suite_name=SUITE)

    assert reasons(preview) == {"e2": "incomplete"}


@pytest.mark.parametrize(
    ("cases", "threshold"),
    [
        ([], 0.7),  # empty case list
        (None, 0.7),  # unreadable case list
        ("nope", 0.7),  # case list that is not a list
        ([case("a"), case("a")], 0.7),  # duplicate ids
        ([{"input": "x"}], 0.7),  # missing id
        ([case("")], 0.7),  # empty id
        ([{"id": 7}], 0.7),  # non-string id
        (["not-a-dict"], 0.7),  # unreadable case entry
        ([case("a")], "0.7"),  # non-numeric threshold
        ([case("a")], None),  # absent threshold
        ([case("a")], True),  # a boolean is not a number
    ],
)
def test_a_malformed_definition_is_excluded(cases, threshold):
    preview = select_compatible_history(
        [
            evaluation("e1", T1),
            evaluation("e2", T2, cases=cases, pass_threshold=threshold),
        ],
        suite_name=SUITE,
    )

    assert reasons(preview) == {"e2": "malformed"}
    assert [entry["evaluation_id"] for entry in preview["compatible"]] == ["e1"]


def test_exclusions_follow_the_order_the_evaluations_were_given():
    preview = select_compatible_history(
        [
            evaluation("e3", T3, suite_name="other"),
            evaluation("e1", T1, kind="grade"),
            evaluation("e2", T2, status="error"),
        ],
        suite_name=SUITE,
    )

    assert [entry["evaluation_id"] for entry in preview["exclusions"]] == ["e3", "e1", "e2"]
    assert [entry["reason"] for entry in preview["exclusions"]] == [
        "different_suite",
        "not_suite",
        "incomplete",
    ]


def test_each_exclusion_carries_a_reason_and_a_message():
    preview = select_compatible_history([evaluation("e1", T1, kind="grade")], suite_name=SUITE)

    entry = preview["exclusions"][0]
    assert entry["evaluation_id"] == "e1"
    assert entry["reason"] == "not_suite"
    assert isinstance(entry["message"], str) and entry["message"]


# --------------------------------------------------------------------------- #
# The canonical definition and compatibility
# --------------------------------------------------------------------------- #


def test_the_latest_completed_evaluation_in_the_window_is_canonical():
    preview = select_compatible_history(
        [evaluation("e1", T1), evaluation("e2", T3), evaluation("e3", T2)],
        suite_name=SUITE,
    )

    assert preview["source"]["canonical_evaluation_id"] == "e2"
    # Compatible ascends by ts whatever order the evaluations were given in.
    assert [entry["evaluation_id"] for entry in preview["compatible"]] == ["e1", "e3", "e2"]


def test_a_newer_but_incomplete_evaluation_does_not_become_canonical():
    preview = select_compatible_history(
        [evaluation("e1", T1), evaluation("e2", T3, status="error")],
        suite_name=SUITE,
    )

    assert preview["source"]["canonical_evaluation_id"] == "e1"


def test_the_latest_definition_wins_so_an_older_mismatch_is_excluded():
    # The latest evaluation raised the threshold; the older original no longer matches.
    preview = select_compatible_history(
        [evaluation("e1", T1), evaluation("e2", T2, pass_threshold=0.9)],
        suite_name=SUITE,
    )

    assert reasons(preview) == {"e1": "incompatible_threshold"}
    assert preview["source"]["canonical_evaluation_id"] == "e2"
    assert [entry["evaluation_id"] for entry in preview["compatible"]] == ["e2"]


def test_reordered_cases_are_compatible_and_reported_in_canonical_order():
    # The older evaluation ran the same cases in a different order.
    reordered = evaluation("e1", T1, cases=[case("b"), case("a")])

    preview = select_compatible_history([reordered, evaluation("e2", T2)], suite_name=SUITE)

    assert [entry["evaluation_id"] for entry in preview["compatible"]] == ["e1", "e2"]
    assert preview["exclusions"] == []
    entry = next(e for e in preview["compatible"] if e["evaluation_id"] == "e1")
    assert [c["id"] for c in entry["cases"]] == ["a", "b"]


def test_reordering_cases_does_not_change_the_definition_fingerprint():
    first = select_compatible_history([evaluation("e1", T1)], suite_name=SUITE)
    second = select_compatible_history(
        [evaluation("e1", T1, cases=[case("b"), case("a")])], suite_name=SUITE
    )

    assert first["source"]["definition_fingerprint"] == second["source"]["definition_fingerprint"]


def test_a_changed_case_definition_is_incompatible():
    # The older evaluation ran a different case input than the canonical latest.
    changed = evaluation("e1", T1, cases=[case("a"), case("b", input="different")])

    preview = select_compatible_history([changed, evaluation("e2", T2)], suite_name=SUITE)

    assert reasons(preview) == {"e1": "incompatible_case_definition"}
    entry = preview["exclusions"][0]
    assert entry["detail"]["cases"] == ["b"]
    assert [e["evaluation_id"] for e in preview["compatible"]] == ["e2"]


def test_a_changed_case_id_set_is_incompatible():
    changed = evaluation("e1", T1, cases=[case("a"), case("c")])

    preview = select_compatible_history([changed, evaluation("e2", T2)], suite_name=SUITE)

    assert reasons(preview) == {"e1": "incompatible_case_definition"}


def test_an_unknown_case_field_counts_toward_the_definition():
    changed = evaluation("e1", T1, cases=[case("a", future_field=1), case("b")])

    preview = select_compatible_history([changed, evaluation("e2", T2)], suite_name=SUITE)

    assert reasons(preview) == {"e1": "incompatible_case_definition"}


def test_a_category_change_does_not_affect_compatibility():
    changed = evaluation(
        "e1", T1, cases=[case("a", category="billing"), case("b", category="support")]
    )

    preview = select_compatible_history([changed, evaluation("e2", T2)], suite_name=SUITE)

    assert preview["exclusions"] == []
    assert len(preview["compatible"]) == 2


def test_a_changed_run_config_model_or_prompt_does_not_affect_compatibility():
    changed = evaluation(
        "e1",
        T1,
        run_config={"model_id": "model-y", "provider": "anthropic", "system_prompt": "be terse"},
        repeats=3,
    )

    preview = select_compatible_history([changed, evaluation("e2", T2)], suite_name=SUITE)

    assert preview["exclusions"] == []
    entry = next(e for e in preview["compatible"] if e["evaluation_id"] == "e1")
    assert entry["repeats"] == 3  # repeats are reported, not pooled away


def test_schema_and_format_versions_are_ignored():
    changed = evaluation(
        "e1",
        T1,
        extra_config={"schema_version": 2},
        extra_suite={"format_version": 99},
    )

    preview = select_compatible_history([changed, evaluation("e2", T2)], suite_name=SUITE)

    assert preview["exclusions"] == []


@pytest.mark.parametrize(
    "change",
    [
        {"rubric": "rubric-v2"},
        {"grader": {"model_id": "judge-y", "provider": "bedrock", "system_prompt": "grade well"}},
        {"grader": {"model_id": "judge-x", "provider": "anthropic", "system_prompt": "grade well"}},
        {
            "grader": {
                "model_id": "judge-x",
                "provider": "bedrock",
                "system_prompt": "grade harshly",
            }
        },
        {"panel": [{"model_id": "judge-y", "provider": "bedrock", "system_prompt": None}]},
    ],
)
def test_a_changed_rubric_or_grader_is_incompatible(change):
    preview = select_compatible_history(
        [evaluation("e1", T1, **change), evaluation("e2", T2)], suite_name=SUITE
    )

    assert reasons(preview) == {"e1": "incompatible_rubric"}


def test_a_changed_pass_threshold_is_incompatible():
    preview = select_compatible_history(
        [evaluation("e1", T1, pass_threshold=0.9), evaluation("e2", T2)],
        suite_name=SUITE,
    )

    assert reasons(preview) == {"e1": "incompatible_threshold"}


def test_case_definition_is_checked_before_rubric_and_threshold():
    changed = evaluation(
        "e1",
        T1,
        cases=[case("a", input="different"), case("b")],
        rubric="rubric-v2",
        pass_threshold=0.9,
    )

    preview = select_compatible_history([changed, evaluation("e2", T2)], suite_name=SUITE)

    assert reasons(preview) == {"e1": "incompatible_case_definition"}


def test_the_rubric_fingerprint_tracks_the_grader():
    first = select_compatible_history([evaluation("e1", T1)], suite_name=SUITE)
    second = select_compatible_history(
        [
            evaluation(
                "e1",
                T1,
                grader={
                    "model_id": "judge-y",
                    "provider": "bedrock",
                    "system_prompt": "grade well",
                },
            )
        ],
        suite_name=SUITE,
    )

    assert first["source"]["rubric_fingerprint"] != second["source"]["rubric_fingerprint"]


# --------------------------------------------------------------------------- #
# Outcomes: passed, failed, error, missing
# --------------------------------------------------------------------------- #


def test_outcomes_distinguish_passed_failed_error_and_missing():
    stored = evaluation(
        "e1",
        T1,
        cases=[case("a"), case("b"), case("c"), case("d")],
        result={
            "cases": [
                result_case("a", "passed"),
                result_case("b", "failed", score=0.1),
                result_case("c", "error", score=None, error={"code": "not_run"}),
                # "d" never appears in the result
            ]
        },
    )

    preview = select_compatible_history([stored], suite_name=SUITE)

    entry = preview["compatible"][0]
    outcomes = {c["id"]: c["outcome"] for c in entry["cases"]}
    assert outcomes == {"a": "passed", "b": "failed", "c": "error", "d": "missing"}
    assert entry["counts"] == {"passed": 1, "failed": 1, "error": 1, "missing": 1}


def test_a_judge_error_preserves_its_status():
    stored = evaluation(
        "e1",
        T1,
        result={"cases": [result_case("a", "judge_error", score=None), result_case("b", "passed")]},
    )

    preview = select_compatible_history([stored], suite_name=SUITE)

    case_a = next(c for c in preview["compatible"][0]["cases"] if c["id"] == "a")
    assert case_a["outcome"] == "error"
    assert case_a["status"] == "judge_error"


def test_a_missing_case_does_not_exclude_the_evaluation():
    stored = evaluation("e1", T1, result={"cases": [result_case("a", "passed")]})

    preview = select_compatible_history([stored], suite_name=SUITE)

    assert preview["exclusions"] == []
    entry = preview["compatible"][0]
    case_b = next(c for c in entry["cases"] if c["id"] == "b")
    assert case_b == {
        "id": "b",
        "outcome": "missing",
        "status": None,
        "score": None,
        "scores": [],
        "repeats": [],
        "run_ids": [],
    }
    assert entry["counts"]["missing"] == 1


def test_an_error_case_carries_its_error():
    stored = evaluation(
        "e1",
        T1,
        result={
            "cases": [
                result_case("a", "error", score=None, error={"code": "not_run", "message": "x"}),
                result_case("b", "passed"),
            ]
        },
    )

    preview = select_compatible_history([stored], suite_name=SUITE)

    case_a = next(c for c in preview["compatible"][0]["cases"] if c["id"] == "a")
    assert case_a["error"] == {"code": "not_run", "message": "x"}
    case_b = next(c for c in preview["compatible"][0]["cases"] if c["id"] == "b")
    assert "error" not in case_b


def test_a_result_whose_cases_are_not_a_list_reports_every_case_missing():
    stored = evaluation("e1", T1)
    stored["result"] = {"cases": "nope"}

    preview = select_compatible_history([stored], suite_name=SUITE)

    assert preview["exclusions"] == []
    entry = preview["compatible"][0]
    for case_entry in entry["cases"]:
        assert case_entry["outcome"] == "missing"
        assert case_entry["status"] is None
        assert case_entry["score"] is None
        assert case_entry["scores"] == []
        assert case_entry["repeats"] == []
        assert case_entry["run_ids"] == []
    assert entry["counts"] == {"passed": 0, "failed": 0, "error": 0, "missing": 2}


def test_a_result_case_entry_that_is_not_a_mapping_reports_that_case_missing():
    stored = evaluation("e1", T1, result={"cases": ["junk", result_case("a", "passed")]})

    preview = select_compatible_history([stored], suite_name=SUITE)

    outcomes = {c["id"]: c["outcome"] for c in preview["compatible"][0]["cases"]}
    assert outcomes == {"a": "passed", "b": "missing"}


def test_a_non_mapping_evaluation_entry_is_malformed():
    preview = select_compatible_history([evaluation("e1", T1), "junk"], suite_name=SUITE)

    assert reasons(preview) == {None: "malformed"}
    assert preview["compatible"][0]["evaluation_id"] == "e1"


def test_an_evaluation_whose_config_is_not_a_mapping_reads_as_no_suite():
    stored = evaluation("e1", T1)
    stored["config"] = "nope"

    preview = select_compatible_history([stored], suite_name=SUITE)

    assert reasons(preview) == {"e1": "different_suite"}


def test_repeats_and_run_ids_stay_under_their_own_evaluation():
    first = evaluation(
        "e1",
        T1,
        result={
            "cases": [
                result_case("a", "passed", run_ids=["run-e1-a"]),
                result_case("b", "passed", run_ids=["run-e1-b"]),
            ]
        },
    )
    second = evaluation(
        "e2",
        T2,
        result={
            "cases": [
                result_case("a", "failed", score=0.0, run_ids=["run-e2-a"]),
                result_case("b", "failed", score=0.0, run_ids=["run-e2-b"]),
            ]
        },
    )

    preview = select_compatible_history([first, second], suite_name=SUITE)

    by_id = {entry["evaluation_id"]: entry for entry in preview["compatible"]}
    assert by_id["e1"]["cases"][0]["run_ids"] == ["run-e1-a"]
    assert by_id["e2"]["cases"][0]["run_ids"] == ["run-e2-a"]
    # Nothing pooled: each evaluation keeps exactly its own repeats.
    assert by_id["e1"]["cases"][0]["repeats"][0]["run_id"] == "run-a"
    assert by_id["e2"]["cases"][0]["repeats"][0]["run_id"] == "run-a"


# --------------------------------------------------------------------------- #
# Restricted history
# --------------------------------------------------------------------------- #


def test_another_users_evaluation_is_restricted_and_leaks_nothing():
    preview = select_compatible_history(
        [evaluation("e1", T1), evaluation("e2", T2, user="bob")],
        suite_name=SUITE,
        viewer_user="alice",
    )

    assert [entry["evaluation_id"] for entry in preview["compatible"]] == ["e1"]
    restricted = [e for e in preview["exclusions"] if e["reason"] == "restricted"]
    assert len(restricted) == 1
    entry = restricted[0]
    assert entry["evaluation_id"] is None
    assert "detail" not in entry
    assert "e2" not in entry["message"]
    assert "bob" not in entry["message"]
    # The restricted evaluation is not canonical even though it is the latest.
    assert preview["source"]["canonical_evaluation_id"] == "e1"


def test_the_same_user_sees_their_own_evaluation():
    preview = select_compatible_history(
        [evaluation("e1", T1, user="alice")], suite_name=SUITE, viewer_user="alice"
    )

    assert [entry["evaluation_id"] for entry in preview["compatible"]] == ["e1"]
    assert preview["exclusions"] == []


def test_no_viewer_means_nothing_is_restricted():
    preview = select_compatible_history(
        [evaluation("e1", T1, user="bob")], suite_name=SUITE, viewer_user=None
    )

    assert [entry["evaluation_id"] for entry in preview["compatible"]] == ["e1"]


def test_an_evaluation_with_no_recorded_user_is_not_restricted():
    preview = select_compatible_history(
        [evaluation("e1", T1)], suite_name=SUITE, viewer_user="alice"
    )

    assert [entry["evaluation_id"] for entry in preview["compatible"]] == ["e1"]


def test_restricted_is_checked_before_the_other_reasons():
    # A restricted evaluation that is also not a suite leaks only "restricted".
    preview = select_compatible_history(
        [evaluation("e1", T1), evaluation("e2", T2, kind="grade", user="bob")],
        suite_name=SUITE,
        viewer_user="alice",
    )

    assert reasons(preview) == {None: "restricted"}


def test_each_restricted_evaluation_gets_its_own_entry():
    preview = select_compatible_history(
        [evaluation("e1", T1, user="bob"), evaluation("e2", T2, user="carol")],
        suite_name=SUITE,
        viewer_user="alice",
    )

    restricted = [e for e in preview["exclusions"] if e["reason"] == "restricted"]
    assert len(restricted) == 2
    assert all(entry["evaluation_id"] is None for entry in restricted)
    assert preview["source"] is None
    assert preview["compatible"] == []


# --------------------------------------------------------------------------- #
# Arms
# --------------------------------------------------------------------------- #


def test_arms_group_the_compatible_evaluations():
    preview = select_compatible_history(
        [
            evaluation("e1", T1, arm={"name": "baseline", "baseline": True}),
            evaluation("e2", T2, arm={"name": "candidate"}),
            evaluation("e3", T3, arm={"name": "baseline", "baseline": True}),
        ],
        suite_name=SUITE,
    )

    assert preview["arms"] == [
        {"arm": "baseline", "evaluations": ["e1", "e3"], "count": 2},
        {"arm": "candidate", "evaluations": ["e2"], "count": 1},
    ]


def test_untagged_evaluations_form_the_unnamed_arm():
    preview = select_compatible_history([evaluation("e1", T1)], suite_name=SUITE)

    assert preview["arms"] == [{"arm": None, "evaluations": ["e1"], "count": 1}]
    assert preview["compatible"][0]["arm"] is None


# --------------------------------------------------------------------------- #
# The paired selection
# --------------------------------------------------------------------------- #


def two_arm_history() -> list[dict[str, Any]]:
    return [
        evaluation(
            "e1",
            T1,
            arm={"name": "baseline", "baseline": True},
            result={"cases": [result_case("a", "passed"), result_case("b", "failed", score=0.1)]},
        ),
        evaluation(
            "e2",
            T2,
            arm={"name": "candidate"},
            result={"cases": [result_case("a", "failed", score=0.2), result_case("b", "passed")]},
        ),
    ]


def test_both_arms_given_add_the_paired_selection():
    preview = select_compatible_history(
        two_arm_history(),
        suite_name=SUITE,
        reference_arm="baseline",
        candidate_arm="candidate",
    )

    paired = preview["paired"]
    assert paired["reference_arm"] == "baseline"
    assert paired["candidate_arm"] == "candidate"
    assert paired["reference_evaluations"] == ["e1"]
    assert paired["candidate_evaluations"] == ["e2"]
    assert paired["paired_cases"] == ["a", "b"]
    by_id = {c["id"]: c for c in paired["cases"]}
    assert by_id["a"]["paired"] is True
    assert by_id["a"]["reference"][0]["evaluation_id"] == "e1"
    assert by_id["a"]["reference"][0]["outcome"] == "passed"
    assert by_id["a"]["candidate"][0]["evaluation_id"] == "e2"
    assert by_id["a"]["candidate"][0]["outcome"] == "failed"
    # The rest of the preview is untouched by the selection.
    assert [entry["evaluation_id"] for entry in preview["compatible"]] == ["e1", "e2"]
    assert len(preview["arms"]) == 2


def test_a_case_is_not_paired_when_either_side_is_an_error():
    history = two_arm_history()
    history[1]["result"]["cases"][0] = result_case("a", "error", score=None)

    preview = select_compatible_history(
        history, suite_name=SUITE, reference_arm="baseline", candidate_arm="candidate"
    )

    by_id = {c["id"]: c for c in preview["paired"]["cases"]}
    assert by_id["a"]["paired"] is False
    assert by_id["b"]["paired"] is True
    assert preview["paired"]["paired_cases"] == ["b"]


def test_a_case_is_not_paired_when_either_side_is_missing():
    history = two_arm_history()
    history[1]["result"]["cases"] = [result_case("b", "passed")]

    preview = select_compatible_history(
        history, suite_name=SUITE, reference_arm="baseline", candidate_arm="candidate"
    )

    by_id = {c["id"]: c for c in preview["paired"]["cases"]}
    assert by_id["a"]["paired"] is False
    assert by_id["a"]["candidate"][0]["outcome"] == "missing"
    assert preview["paired"]["paired_cases"] == ["b"]


def test_a_case_is_not_paired_when_an_arm_has_two_evaluations():
    history = two_arm_history()
    history.append(
        evaluation(
            "e3",
            T3,
            arm={"name": "baseline", "baseline": True},
            result={"cases": [result_case("a", "passed"), result_case("b", "passed")]},
        )
    )

    preview = select_compatible_history(
        history, suite_name=SUITE, reference_arm="baseline", candidate_arm="candidate"
    )

    paired = preview["paired"]
    assert paired["reference_evaluations"] == ["e1", "e3"]
    assert paired["paired_cases"] == []
    by_id = {c["id"]: c for c in paired["cases"]}
    assert by_id["a"]["paired"] is False
    # Both reference evaluations are listed, each under its own id.
    assert [line["evaluation_id"] for line in by_id["a"]["reference"]] == ["e1", "e3"]


def test_other_arms_stay_in_the_preview_but_out_of_the_pairing():
    history = two_arm_history()
    history.append(evaluation("e3", T3, arm={"name": "third"}))

    preview = select_compatible_history(
        history, suite_name=SUITE, reference_arm="baseline", candidate_arm="candidate"
    )

    assert [entry["evaluation_id"] for entry in preview["compatible"]] == ["e1", "e2", "e3"]
    assert [arm["arm"] for arm in preview["arms"]] == ["baseline", "candidate", "third"]
    paired = preview["paired"]
    assert paired["reference_evaluations"] == ["e1"]
    assert paired["candidate_evaluations"] == ["e2"]


def test_exactly_one_arm_raises():
    with pytest.raises(OptimizeError) as caught:
        select_compatible_history(two_arm_history(), suite_name=SUITE, reference_arm="baseline")

    assert caught.value.code == "optimize_arm_selection_incomplete"


def test_the_same_arm_twice_raises():
    with pytest.raises(OptimizeError) as caught:
        select_compatible_history(
            two_arm_history(),
            suite_name=SUITE,
            reference_arm="baseline",
            candidate_arm="baseline",
        )

    assert caught.value.code == "optimize_same_arm"


def test_an_arm_with_no_compatible_evaluation_raises():
    with pytest.raises(OptimizeError) as caught:
        select_compatible_history(
            two_arm_history(),
            suite_name=SUITE,
            reference_arm="baseline",
            candidate_arm="no-such-arm",
        )

    assert caught.value.code == "optimize_unknown_arm"


def test_arms_named_against_an_empty_history_raise_unknown_arm():
    with pytest.raises(OptimizeError) as caught:
        select_compatible_history(
            [], suite_name=SUITE, reference_arm="baseline", candidate_arm="candidate"
        )

    assert caught.value.code == "optimize_unknown_arm"


def test_an_arm_whose_evaluations_are_all_excluded_raises_unknown_arm():
    history = two_arm_history()
    # The older baseline no longer matches the canonical (latest) threshold.
    history[0]["config"]["suite"]["pass_threshold"] = 0.99

    with pytest.raises(OptimizeError) as caught:
        select_compatible_history(
            history, suite_name=SUITE, reference_arm="baseline", candidate_arm="candidate"
        )

    assert caught.value.code == "optimize_unknown_arm"


def test_neither_arm_given_means_no_paired_key():
    preview = select_compatible_history(two_arm_history(), suite_name=SUITE)

    assert "paired" not in preview
