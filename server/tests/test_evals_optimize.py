"""Tests for :func:`nimbus.evals.optimize.select_compatible_history`.

Hand-built stored evaluations pin each rule of the contract on its own:
windows and their echo, every exclusion reason and its precedence, the
canonical definition, compatibility of reordered/edited suites, outcome
mapping, restricted history, arm grouping, pairing and the error codes.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from nimbus.evals.optimize import OptimizeError, select_compatible_history

T0 = datetime(2024, 1, 1, tzinfo=UTC)


def at(day: int) -> datetime:
    return T0 + timedelta(days=day)


def make_case(case_id: str, **overrides: Any) -> dict[str, Any]:
    case: dict[str, Any] = {"id": case_id, "input": f"input for {case_id}"}
    case.update(overrides)
    return case


def make_result_case(
    case_id: str,
    status: str,
    *,
    score: Any = None,
    error: Any = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    run_id = run_id or f"run-{case_id}"
    return {
        "id": case_id,
        "status": status,
        "score": score,
        "scores": [score] if score is not None else [],
        "repeats": [{"run_id": run_id, "ran": True, "score": score}],
        "run_ids": [run_id],
        "error": error,
    }


def make_evaluation(
    evaluation_id: str,
    ts: Any,
    *,
    kind: Any = "suite",
    status: Any = "completed",
    suite_name: Any = "suite",
    cases: list[dict[str, Any]] | None = None,
    pass_threshold: Any = 0.7,
    repeats: Any = 1,
    arm: Any = None,
    user: Any = None,
    rubric: Any = None,
    grader: Any = None,
    panel: Any = None,
    run_config: Any = None,
    result_cases: list[dict[str, Any]] | None = None,
    no_result: bool = False,
    config_extra: dict[str, Any] | None = None,
    suite_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cases = cases if cases is not None else [make_case("a"), make_case("b")]
    suite: dict[str, Any] = {
        "name": suite_name,
        "cases": cases,
        "repeats": repeats,
        "pass_threshold": pass_threshold,
        "run_config": run_config
        if run_config is not None
        else {"model_id": "model-x", "provider": "bedrock", "system_prompt": "sys"},
    }
    if suite_extra:
        suite.update(suite_extra)
    config: dict[str, Any] = {
        "suite": suite,
        "rubric": rubric,
        "grader": grader
        if grader is not None
        else {"model_id": "judge-x", "provider": "bedrock", "system_prompt": None},
    }
    if arm is not None:
        config["arm"] = {"name": arm, "baseline": False}
    if user is not None:
        config["user"] = user
    if panel is not None:
        config["panel"] = panel
    if config_extra:
        config.update(config_extra)
    if no_result:
        result = None
    elif result_cases is not None:
        result = {"cases": result_cases}
    else:
        result = {
            "cases": [make_result_case(case["id"], "passed", score=1.0) for case in cases]
        }
    return {
        "id": evaluation_id,
        "ts": ts,
        "kind": kind,
        "status": status,
        "config": config,
        "result": result,
    }


def reasons(out: dict[str, Any]) -> list[tuple[Any, str]]:
    return [(x["evaluation_id"], x["reason"]) for x in out["exclusions"]]


def compatible_ids(out: dict[str, Any]) -> list[Any]:
    return [e["evaluation_id"] for e in out["compatible"]]


# --------------------------------------------------------------------------- #
# Window
# --------------------------------------------------------------------------- #


def test_window_bounds_are_inclusive():
    evals = [
        make_evaluation("e1", at(1)),
        make_evaluation("e2", at(2)),
        make_evaluation("e3", at(3)),
    ]
    out = select_compatible_history(evals, suite_name="suite", since=at(1), until=at(3))
    assert compatible_ids(out) == ["e1", "e2", "e3"]
    assert out["exclusions"] == []

    out = select_compatible_history(evals, suite_name="suite", since=at(2), until=at(2))
    assert compatible_ids(out) == ["e2"]
    assert reasons(out) == [("e1", "outside_window"), ("e3", "outside_window")]


def test_one_sided_windows():
    evals = [
        make_evaluation("e1", at(1)),
        make_evaluation("e2", at(2)),
        make_evaluation("e3", at(3)),
    ]
    out = select_compatible_history(evals, suite_name="suite", since=at(2))
    assert compatible_ids(out) == ["e2", "e3"]
    out = select_compatible_history(evals, suite_name="suite", until=at(2))
    assert compatible_ids(out) == ["e1", "e2"]


def test_evaluations_outside_the_window_are_excluded():
    evals = [make_evaluation("e1", at(1)), make_evaluation("e2", at(5))]
    out = select_compatible_history(evals, suite_name="suite", since=at(2), until=at(4))
    assert out["compatible"] == []
    assert out["source"] is None
    assert reasons(out) == [("e1", "outside_window"), ("e2", "outside_window")]


def test_window_accepts_iso_strings_and_echoes_them():
    evals = [
        make_evaluation("e1", at(1)),
        make_evaluation("e2", at(2)),
        make_evaluation("e3", at(3)),
    ]
    since = at(2).isoformat()
    until = at(3).isoformat().replace("+00:00", "Z")
    out = select_compatible_history(evals, suite_name="suite", since=since, until=until)
    assert compatible_ids(out) == ["e2", "e3"]
    assert out["window"] == {"since": since, "until": until}


def test_window_echoes_datetime_bounds_as_iso():
    out = select_compatible_history(
        [make_evaluation("e1", at(1))], suite_name="suite", since=at(1), until=at(2)
    )
    assert out["window"] == {"since": at(1).isoformat(), "until": at(2).isoformat()}


def test_ts_strings_echo_as_given_and_datetimes_as_iso():
    as_string = make_evaluation("e1", "2024-01-02 00:00:00+00:00")
    as_datetime = make_evaluation("e2", at(2))
    out = select_compatible_history([as_string, as_datetime], suite_name="suite")
    entries = {e["evaluation_id"]: e for e in out["compatible"]}
    assert entries["e1"]["ts"] == "2024-01-02 00:00:00+00:00"
    assert entries["e2"]["ts"] == at(2).isoformat()


def test_naive_datetimes_are_read_as_utc():
    naive = make_evaluation("e1", datetime(2024, 1, 2))  # at(1) read as UTC
    aware = make_evaluation("e2", at(3))
    out = select_compatible_history([naive, aware], suite_name="suite", since=at(1), until=at(2))
    assert compatible_ids(out) == ["e1"]
    assert reasons(out) == [("e2", "outside_window")]


def test_an_inverted_window_raises():
    with pytest.raises(OptimizeError) as excinfo:
        select_compatible_history([], suite_name="suite", since=at(2), until=at(1))
    assert excinfo.value.code == "optimize_window_inverted"


@pytest.mark.parametrize("bound", ["yesterday", 123, 4.5, True])
def test_an_unparseable_window_bound_raises(bound: Any):
    with pytest.raises(OptimizeError) as excinfo:
        select_compatible_history([], suite_name="suite", since=bound)
    assert excinfo.value.code == "optimize_window_invalid"


# --------------------------------------------------------------------------- #
# Exclusions
# --------------------------------------------------------------------------- #


def test_non_suite_kinds_are_excluded():
    evals = [
        make_evaluation("e1", at(1), kind="determinism"),
        make_evaluation("e2", at(2), kind=None),
        make_evaluation("e3", at(3)),
    ]
    out = select_compatible_history(evals, suite_name="suite")
    assert reasons(out) == [("e1", "not_suite"), ("e2", "not_suite")]
    assert compatible_ids(out) == ["e3"]


def test_another_suite_is_excluded():
    evals = [make_evaluation("e1", at(1), suite_name="other"), make_evaluation("e2", at(2))]
    out = select_compatible_history(evals, suite_name="suite")
    assert reasons(out) == [("e1", "different_suite")]
    assert compatible_ids(out) == ["e2"]


def test_an_unreadable_suite_or_config_reads_as_a_different_suite():
    no_suite = make_evaluation("e1", at(1))
    no_suite["config"]["suite"] = "nope"
    no_config = make_evaluation("e2", at(2))
    no_config["config"] = "nope"
    out = select_compatible_history([no_suite, no_config], suite_name="suite")
    assert reasons(out) == [("e1", "different_suite"), ("e2", "different_suite")]
    assert out["source"] is None


@pytest.mark.parametrize("status", ["pending", "running", "error", "cancelled", None])
def test_non_completed_statuses_are_incomplete(status: Any):
    out = select_compatible_history(
        [make_evaluation("e1", at(1), status=status)], suite_name="suite"
    )
    assert reasons(out) == [("e1", "incomplete")]
    assert out["compatible"] == []


def test_an_evaluation_without_a_result_is_incomplete():
    out = select_compatible_history(
        [make_evaluation("e1", at(1), no_result=True)], suite_name="suite"
    )
    assert reasons(out) == [("e1", "incomplete")]


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda ev: ev["config"]["suite"].update(cases=[]), id="empty-cases"),
        pytest.param(
            lambda ev: ev["config"]["suite"].update(cases="nope"), id="cases-not-a-list"
        ),
        pytest.param(
            lambda ev: ev["config"]["suite"].update(cases=["nope"]), id="case-not-an-object"
        ),
        pytest.param(lambda ev: ev["config"]["suite"]["cases"][0].pop("id"), id="case-id-missing"),
        pytest.param(
            lambda ev: ev["config"]["suite"]["cases"][0].update(id=""), id="case-id-empty"
        ),
        pytest.param(
            lambda ev: ev["config"]["suite"]["cases"][0].update(id=7),
            id="case-id-not-a-string",
        ),
        pytest.param(
            lambda ev: ev["config"]["suite"]["cases"].append(
                dict(ev["config"]["suite"]["cases"][0])
            ),
            id="duplicate-case-ids",
        ),
        pytest.param(
            lambda ev: ev["config"]["suite"].update(pass_threshold="high"),
            id="threshold-not-numeric",
        ),
        pytest.param(
            lambda ev: ev["config"]["suite"].update(pass_threshold=True), id="threshold-bool"
        ),
        pytest.param(lambda ev: ev["config"]["suite"].pop("pass_threshold"), id="threshold-absent"),
        pytest.param(lambda ev: ev.pop("ts"), id="ts-missing"),
        pytest.param(lambda ev: ev.update(ts="not-a-date"), id="ts-unreadable"),
        pytest.param(lambda ev: ev.update(ts=123), id="ts-not-a-date"),
    ],
)
def test_malformed_evaluations_are_excluded(mutate: Any):
    broken = make_evaluation("e1", at(1))
    mutate(broken)
    out = select_compatible_history([broken, make_evaluation("e2", at(2))], suite_name="suite")
    assert reasons(out) == [("e1", "malformed")]
    assert compatible_ids(out) == ["e2"]
    assert out["source"]["canonical_evaluation_id"] == "e2"


def test_a_non_object_entry_is_malformed():
    out = select_compatible_history(
        ["not-an-object", make_evaluation("e1", at(1))], suite_name="suite"
    )
    assert reasons(out) == [(None, "malformed")]
    assert compatible_ids(out) == ["e1"]


def test_exclusion_precedence():
    # The window is checked before the status: an evaluation that is both
    # outside the window and incomplete reports outside_window.
    outside_and_incomplete = make_evaluation("e1", at(1), status="error")
    # Restricted is checked before the kind, and leaks nothing.
    restricted_non_suite = make_evaluation("e2", at(2), kind="determinism", user="bob")
    # Malformed is checked before the canonical comparison: this row both
    # duplicates a case id and differs from the canonical definition.
    malformed = make_evaluation(
        "e3", at(3), cases=[make_case("a", input="changed"), make_case("b")]
    )
    malformed["config"]["suite"]["cases"].append(dict(malformed["config"]["suite"]["cases"][0]))
    out = select_compatible_history(
        [outside_and_incomplete, restricted_non_suite, malformed, make_evaluation("e4", at(4))],
        suite_name="suite",
        since=at(2),
        viewer_user="alice",
    )
    assert reasons(out) == [
        ("e1", "outside_window"),
        (None, "restricted"),
        ("e3", "malformed"),
    ]
    assert compatible_ids(out) == ["e4"]


def test_exclusions_are_listed_in_input_order_with_reasons_and_messages():
    evals = [
        make_evaluation("e1", at(1), kind="determinism"),
        make_evaluation("e2", at(2), suite_name="other"),
        make_evaluation("e3", at(3), status="running"),
        make_evaluation("e4", at(4), no_result=True),
        make_evaluation("e5", at(5)),
    ]
    out = select_compatible_history(evals, suite_name="suite")
    assert reasons(out) == [
        ("e1", "not_suite"),
        ("e2", "different_suite"),
        ("e3", "incomplete"),
        ("e4", "incomplete"),
    ]
    for exclusion in out["exclusions"]:
        assert exclusion["message"]
    assert compatible_ids(out) == ["e5"]


# --------------------------------------------------------------------------- #
# Canonical definition
# --------------------------------------------------------------------------- #


def test_the_latest_completed_evaluation_fixes_the_canonical_definition():
    evals = [
        make_evaluation(
            "e1", at(1), cases=[make_case("a"), make_case("b")], pass_threshold=0.5
        ),
        make_evaluation(
            "e2",
            at(2),
            cases=[make_case("b"), make_case("a", input="new prompt"), make_case("c")],
            pass_threshold=0.9,
        ),
    ]
    out = select_compatible_history(evals, suite_name="suite")
    source = out["source"]
    assert source["canonical_evaluation_id"] == "e2"
    assert source["suite_name"] == "suite"
    assert source["case_ids"] == ["b", "a", "c"]
    assert source["pass_threshold"] == 0.9
    assert set(source) == {
        "suite_name",
        "definition_fingerprint",
        "case_ids",
        "pass_threshold",
        "rubric_fingerprint",
        "canonical_evaluation_id",
    }
    # e1 is measured against e2's definitions: the case-id sets differ.
    assert reasons(out) == [("e1", "incompatible_case_definition")]
    assert compatible_ids(out) == ["e2"]


def test_a_newer_incomplete_evaluation_does_not_become_canonical():
    evals = [
        make_evaluation("e1", at(1)),
        make_evaluation("e2", at(2), status="running"),
        make_evaluation("e3", at(3), no_result=True),
    ]
    out = select_compatible_history(evals, suite_name="suite")
    assert out["source"]["canonical_evaluation_id"] == "e1"
    assert compatible_ids(out) == ["e1"]
    assert {x["reason"] for x in out["exclusions"]} == {"incomplete"}


def test_a_newer_malformed_evaluation_does_not_become_canonical():
    broken = make_evaluation("e2", at(2), cases=[make_case("a"), make_case("a")])
    out = select_compatible_history([make_evaluation("e1", at(1)), broken], suite_name="suite")
    assert out["source"]["canonical_evaluation_id"] == "e1"
    assert reasons(out) == [("e2", "malformed")]


# --------------------------------------------------------------------------- #
# Compatibility
# --------------------------------------------------------------------------- #


def test_reordered_cases_are_compatible():
    evals = [
        make_evaluation("e1", at(1), cases=[make_case("a"), make_case("b")]),
        make_evaluation("e2", at(2), cases=[make_case("b"), make_case("a")]),
    ]
    out = select_compatible_history(evals, suite_name="suite")
    assert out["exclusions"] == []
    assert compatible_ids(out) == ["e1", "e2"]
    # Every entry lists cases in the canonical (latest) evaluation's order.
    for entry in out["compatible"]:
        assert [c["id"] for c in entry["cases"]] == ["b", "a"]


def test_a_changed_prompt_is_an_incompatible_case_definition():
    evals = [
        make_evaluation("e1", at(1), cases=[make_case("a", input="old"), make_case("b")]),
        make_evaluation("e2", at(2), cases=[make_case("a", input="new"), make_case("b")]),
    ]
    out = select_compatible_history(evals, suite_name="suite")
    assert compatible_ids(out) == ["e2"]
    (exclusion,) = out["exclusions"]
    assert exclusion["evaluation_id"] == "e1"
    assert exclusion["reason"] == "incompatible_case_definition"
    assert exclusion["detail"]["case_ids"] == ["a"]


def test_a_changed_category_is_compatible():
    evals = [
        make_evaluation("e1", at(1), cases=[make_case("a", category="cat-x"), make_case("b")]),
        make_evaluation("e2", at(2), cases=[make_case("a", category="cat-y"), make_case("b")]),
    ]
    out = select_compatible_history(evals, suite_name="suite")
    assert out["exclusions"] == []
    assert compatible_ids(out) == ["e1", "e2"]


def test_an_unknown_case_field_change_is_incompatible():
    evals = [
        make_evaluation("e1", at(1), cases=[make_case("a", weight=2), make_case("b")]),
        make_evaluation("e2", at(2), cases=[make_case("a"), make_case("b")]),
    ]
    out = select_compatible_history(evals, suite_name="suite")
    assert compatible_ids(out) == ["e2"]
    assert reasons(out) == [("e1", "incompatible_case_definition")]
    assert out["exclusions"][0]["detail"]["case_ids"] == ["a"]


def test_a_different_case_id_set_is_incompatible():
    evals = [
        make_evaluation("e1", at(1), cases=[make_case("a"), make_case("b")]),
        make_evaluation("e2", at(2), cases=[make_case("a"), make_case("c")]),
    ]
    out = select_compatible_history(evals, suite_name="suite")
    assert compatible_ids(out) == ["e2"]
    assert reasons(out) == [("e1", "incompatible_case_definition")]
    assert out["exclusions"][0]["detail"]["case_ids"] == ["b", "c"]


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda ev: ev["config"].update(rubric="Score 0-10"), id="rubric-text"),
        pytest.param(
            lambda ev: ev["config"]["grader"].update(model_id="judge-y"), id="grader-model"
        ),
        pytest.param(
            lambda ev: ev["config"]["grader"].update(provider="other"), id="grader-provider"
        ),
        pytest.param(
            lambda ev: ev["config"]["grader"].update(system_prompt="Be strict"),
            id="grader-prompt",
        ),
        pytest.param(lambda ev: ev["config"].update(panel=["reviewer-1"]), id="panel-added"),
    ],
)
def test_rubric_changes_are_incompatible(mutate: Any):
    older = make_evaluation("e1", at(1))
    mutate(older)
    out = select_compatible_history([older, make_evaluation("e2", at(2))], suite_name="suite")
    assert compatible_ids(out) == ["e2"]
    assert reasons(out) == [("e1", "incompatible_rubric")]


def test_an_empty_panel_counts_as_no_panel():
    evals = [make_evaluation("e1", at(1), panel=[]), make_evaluation("e2", at(2))]
    out = select_compatible_history(evals, suite_name="suite")
    assert out["exclusions"] == []


def test_a_non_object_grader_reads_as_empty():
    first = make_evaluation("e1", at(1))
    first["config"]["grader"] = "nope"
    second = make_evaluation("e2", at(2))
    second["config"]["grader"] = "nope"
    out = select_compatible_history([first, second], suite_name="suite")
    assert out["exclusions"] == []

    # ...but an unreadable grader differs from a readable one.
    out = select_compatible_history([first, make_evaluation("e3", at(3))], suite_name="suite")
    assert reasons(out) == [("e1", "incompatible_rubric")]


def test_schema_versions_are_ignored():
    evals = [
        make_evaluation(
            "e1", at(1), config_extra={"schema_version": 1}, suite_extra={"format_version": 1}
        ),
        make_evaluation(
            "e2", at(2), config_extra={"schema_version": 2}, suite_extra={"format_version": 3}
        ),
    ]
    out = select_compatible_history(evals, suite_name="suite")
    assert out["exclusions"] == []
    assert compatible_ids(out) == ["e1", "e2"]


def test_a_changed_threshold_is_incompatible():
    evals = [
        make_evaluation("e1", at(1), pass_threshold=0.5),
        make_evaluation("e2", at(2), pass_threshold=0.9),
    ]
    out = select_compatible_history(evals, suite_name="suite")
    assert compatible_ids(out) == ["e2"]
    (exclusion,) = out["exclusions"]
    assert exclusion["reason"] == "incompatible_threshold"
    assert exclusion["detail"] == {"canonical": 0.9, "actual": 0.5}


def test_equal_thresholds_in_different_numeric_forms_are_compatible():
    evals = [
        make_evaluation("e1", at(1), pass_threshold=1),
        make_evaluation("e2", at(2), pass_threshold=1.0),
    ]
    out = select_compatible_history(evals, suite_name="suite")
    assert out["exclusions"] == []


def test_run_config_and_repeats_do_not_affect_compatibility():
    evals = [
        make_evaluation(
            "e1",
            at(1),
            arm="base",
            repeats=1,
            run_config={"model_id": "model-a", "provider": "p", "system_prompt": "pa"},
        ),
        make_evaluation(
            "e2",
            at(2),
            arm="cand",
            repeats=5,
            run_config={"model_id": "model-b", "provider": "p", "system_prompt": "pb"},
        ),
    ]
    out = select_compatible_history(evals, suite_name="suite")
    assert out["exclusions"] == []
    assert [a["arm"] for a in out["arms"]] == ["base", "cand"]
    # Entry-level repeats echo each evaluation's own config.
    assert [e["repeats"] for e in out["compatible"]] == [1, 5]


# --------------------------------------------------------------------------- #
# Outcomes
# --------------------------------------------------------------------------- #


def test_outcomes_distinguish_passed_failed_error_and_missing():
    cases = [make_case(c) for c in "abcde"]
    result_cases = [
        make_result_case("a", "passed", score=1.0),
        make_result_case("b", "failed", score=0.0),
        make_result_case("c", "error", error="judge unavailable"),
        make_result_case("d", "judge_error", error="bad judge output"),
        # "e" is absent from the result.
    ]
    out = select_compatible_history(
        [make_evaluation("e1", at(1), cases=cases, result_cases=result_cases)],
        suite_name="suite",
    )
    assert out["exclusions"] == []
    (entry,) = out["compatible"]
    assert [c["outcome"] for c in entry["cases"]] == [
        "passed",
        "failed",
        "error",
        "error",
        "missing",
    ]
    assert entry["counts"] == {"passed": 1, "failed": 1, "error": 2, "missing": 1}
    by_id = {c["id"]: c for c in entry["cases"]}
    assert by_id["a"]["status"] == "passed"
    assert by_id["b"]["score"] == 0.0
    assert by_id["c"]["error"] == "judge unavailable"
    # The status itself is preserved even when the outcome buckets as error.
    assert by_id["d"]["status"] == "judge_error"
    assert by_id["d"]["outcome"] == "error"
    assert "error" not in by_id["a"]
    assert by_id["e"] == {
        "id": "e",
        "outcome": "missing",
        "status": None,
        "score": None,
        "scores": [],
        "repeats": [],
        "run_ids": [],
    }


def test_repeats_and_run_ids_stay_with_their_own_evaluation():
    evals = [
        make_evaluation(
            "e1",
            at(1),
            result_cases=[
                make_result_case("a", "passed", score=1.0, run_id="r1a"),
                make_result_case("b", "passed", score=1.0, run_id="r1b"),
            ],
        ),
        make_evaluation(
            "e2",
            at(2),
            result_cases=[
                make_result_case("a", "passed", score=0.5, run_id="r2a"),
                make_result_case("b", "failed", score=0.0, run_id="r2b"),
            ],
        ),
    ]
    out = select_compatible_history(evals, suite_name="suite")
    e1, e2 = out["compatible"]
    assert [c["run_ids"] for c in e1["cases"]] == [["r1a"], ["r1b"]]
    assert [c["run_ids"] for c in e2["cases"]] == [["r2a"], ["r2b"]]
    assert e1["cases"][0]["repeats"] == [{"run_id": "r1a", "ran": True, "score": 1.0}]
    assert e1["cases"][0]["score"] == 1.0
    assert e2["cases"][0]["score"] == 0.5


def test_an_unreadable_result_reports_every_case_missing():
    garbage = make_evaluation("e1", at(1))
    garbage["result"] = "garbage"
    no_cases = make_evaluation("e2", at(2))
    no_cases["result"] = {"cases": "nope"}
    out = select_compatible_history([garbage, no_cases], suite_name="suite")
    assert out["exclusions"] == []
    for entry in out["compatible"]:
        assert [c["outcome"] for c in entry["cases"]] == ["missing", "missing"]
        assert entry["counts"] == {"passed": 0, "failed": 0, "error": 0, "missing": 2}


def test_unreadable_result_case_entries_are_skipped_and_first_duplicate_wins():
    ev = make_evaluation(
        "e1",
        at(1),
        result_cases=[
            "not-an-object",
            {"id": "", "status": "passed"},
            {"id": 7, "status": "passed"},
            make_result_case("a", "passed", score=1.0, run_id="first"),
            make_result_case("a", "failed", score=0.0, run_id="second"),
            make_result_case("b", "passed", score=1.0),
        ],
    )
    out = select_compatible_history([ev], suite_name="suite")
    by_id = {c["id"]: c for c in out["compatible"][0]["cases"]}
    assert by_id["a"]["outcome"] == "passed"
    assert by_id["a"]["run_ids"] == ["first"]
    assert by_id["b"]["outcome"] == "passed"


def test_non_list_score_fields_become_empty_lists():
    rc = make_result_case("a", "passed", score=1.0)
    rc["scores"] = "nope"
    rc["repeats"] = "nope"
    rc["run_ids"] = "nope"
    ev = make_evaluation(
        "e1", at(1), result_cases=[rc, make_result_case("b", "passed", score=1.0)]
    )
    out = select_compatible_history([ev], suite_name="suite")
    case_a = out["compatible"][0]["cases"][0]
    assert case_a["scores"] == []
    assert case_a["repeats"] == []
    assert case_a["run_ids"] == []
    assert case_a["score"] == 1.0


def test_compatible_entries_carry_the_contract_fields():
    out = select_compatible_history(
        [make_evaluation("e1", at(1), arm="ref", repeats=3)], suite_name="suite"
    )
    (entry,) = out["compatible"]
    assert set(entry) == {"evaluation_id", "ts", "arm", "status", "repeats", "cases", "counts"}
    assert entry["evaluation_id"] == "e1"
    assert entry["ts"] == at(1).isoformat()
    assert entry["arm"] == "ref"
    assert entry["status"] == "completed"
    assert entry["repeats"] == 3
    assert set(entry["counts"]) == {"passed", "failed", "error", "missing"}
    (case,) = entry["cases"][:1]
    assert set(case) == {"id", "outcome", "status", "score", "scores", "repeats", "run_ids"}


# --------------------------------------------------------------------------- #
# Restricted history
# --------------------------------------------------------------------------- #


def test_restricted_history_leaks_nothing():
    visible = make_evaluation("e1", at(1), user="alice")
    restricted = make_evaluation("secret-eval", at(2), user="bob")
    out = select_compatible_history([visible, restricted], suite_name="suite", viewer_user="alice")
    assert compatible_ids(out) == ["e1"]
    # The newer restricted row is neither compatible nor canonical.
    assert out["source"]["canonical_evaluation_id"] == "e1"
    (exclusion,) = out["exclusions"]
    assert exclusion["evaluation_id"] is None
    assert exclusion["reason"] == "restricted"
    assert "detail" not in exclusion
    leaked = json.dumps(out)
    assert "secret-eval" not in leaked
    assert "bob" not in leaked


def test_no_viewer_user_restricts_nothing():
    evals = [make_evaluation("e1", at(1), user="bob"), make_evaluation("e2", at(2))]
    out = select_compatible_history(evals, suite_name="suite")
    assert out["exclusions"] == []
    assert compatible_ids(out) == ["e1", "e2"]


def test_the_same_user_is_not_restricted():
    out = select_compatible_history(
        [make_evaluation("e1", at(1), user="alice")], suite_name="suite", viewer_user="alice"
    )
    assert out["exclusions"] == []
    assert compatible_ids(out) == ["e1"]


def test_an_evaluation_without_a_user_is_not_restricted():
    out = select_compatible_history(
        [make_evaluation("e1", at(1))], suite_name="suite", viewer_user="alice"
    )
    assert out["exclusions"] == []


# --------------------------------------------------------------------------- #
# Arms
# --------------------------------------------------------------------------- #


def test_arms_group_the_compatible_evaluations():
    evals = [
        make_evaluation("e1", at(1), arm="zeta"),
        make_evaluation("e2", at(2), arm="alpha"),
        make_evaluation("e3", at(3)),
        make_evaluation("e4", at(4), arm="alpha"),
    ]
    out = select_compatible_history(evals, suite_name="suite")
    assert out["arms"] == [
        {"arm": "alpha", "evaluations": ["e2", "e4"], "count": 2},
        {"arm": "zeta", "evaluations": ["e1"], "count": 1},
        {"arm": None, "evaluations": ["e3"], "count": 1},
    ]
    assert "paired" not in out


def test_a_non_object_arm_tag_means_no_arm():
    ev = make_evaluation("e1", at(1))
    ev["config"]["arm"] = "nope"
    out = select_compatible_history([ev], suite_name="suite")
    assert out["compatible"][0]["arm"] is None
    assert out["arms"] == [{"arm": None, "evaluations": ["e1"], "count": 1}]


def test_compatible_is_ascending_by_ts():
    evals = [
        make_evaluation("e3", at(3)),
        make_evaluation("e1", at(1)),
        make_evaluation("e2", at(2)),
    ]
    out = select_compatible_history(evals, suite_name="suite")
    assert compatible_ids(out) == ["e1", "e2", "e3"]


# --------------------------------------------------------------------------- #
# Pairing
# --------------------------------------------------------------------------- #


def test_pairing_compares_the_two_selected_arms():
    evals = [
        make_evaluation("e1", at(1), arm="ref"),
        make_evaluation("e2", at(2), arm="cand"),
        make_evaluation("e3", at(3), arm="other"),
    ]
    out = select_compatible_history(
        evals, suite_name="suite", reference_arm="ref", candidate_arm="cand"
    )
    paired = out["paired"]
    assert paired["reference_arm"] == "ref"
    assert paired["candidate_arm"] == "cand"
    assert paired["reference_evaluations"] == ["e1"]
    assert paired["candidate_evaluations"] == ["e2"]
    assert paired["paired_cases"] == 2
    assert [c["id"] for c in paired["cases"]] == ["a", "b"]
    for case in paired["cases"]:
        assert case["paired"] is True
        assert [s["evaluation_id"] for s in case["reference"]] == ["e1"]
        assert [s["evaluation_id"] for s in case["candidate"]] == ["e2"]
        assert case["reference"][0]["outcome"] == "passed"
    # The third arm stays in the preview but out of the pairing.
    assert compatible_ids(out) == ["e1", "e2", "e3"]
    assert [a["arm"] for a in out["arms"]] == ["cand", "other", "ref"]
    assert all(
        s["evaluation_id"] != "e3"
        for c in paired["cases"]
        for s in c["reference"] + c["candidate"]
    )


def test_a_case_is_paired_only_with_exactly_one_evaluation_per_arm():
    evals = [
        make_evaluation("e1", at(1), arm="ref"),
        make_evaluation("e2", at(2), arm="ref"),
        make_evaluation("e3", at(3), arm="cand"),
    ]
    out = select_compatible_history(
        evals, suite_name="suite", reference_arm="ref", candidate_arm="cand"
    )
    paired = out["paired"]
    assert paired["reference_evaluations"] == ["e1", "e2"]
    assert paired["paired_cases"] == 0
    assert all(c["paired"] is False for c in paired["cases"])
    assert all(len(c["reference"]) == 2 for c in paired["cases"])


def test_a_case_is_paired_only_when_both_sides_are_decided():
    cases = [make_case("a"), make_case("b"), make_case("c")]
    ref = make_evaluation(
        "e1",
        at(1),
        arm="ref",
        cases=cases,
        result_cases=[
            make_result_case("a", "passed", score=1.0),
            make_result_case("b", "failed", score=0.0),
            make_result_case("c", "passed", score=1.0),
        ],
    )
    cand = make_evaluation(
        "e2",
        at(2),
        arm="cand",
        cases=cases,
        result_cases=[
            make_result_case("a", "error", error="boom"),
            make_result_case("b", "failed", score=0.0),
            # "c" is missing on the candidate side.
        ],
    )
    out = select_compatible_history(
        [ref, cand], suite_name="suite", reference_arm="ref", candidate_arm="cand"
    )
    paired = out["paired"]
    flags = {c["id"]: c["paired"] for c in paired["cases"]}
    assert flags == {"a": False, "b": True, "c": False}
    assert paired["paired_cases"] == 1


@pytest.mark.parametrize("kwargs", [{"reference_arm": "ref"}, {"candidate_arm": "cand"}])
def test_selecting_exactly_one_arm_raises(kwargs: dict[str, Any]):
    with pytest.raises(OptimizeError) as excinfo:
        select_compatible_history(
            [make_evaluation("e1", at(1), arm="ref")], suite_name="suite", **kwargs
        )
    assert excinfo.value.code == "optimize_arm_selection_incomplete"


def test_selecting_the_same_arm_twice_raises():
    with pytest.raises(OptimizeError) as excinfo:
        select_compatible_history(
            [make_evaluation("e1", at(1), arm="ref")],
            suite_name="suite",
            reference_arm="ref",
            candidate_arm="ref",
        )
    assert excinfo.value.code == "optimize_same_arm"


def test_an_arm_without_a_compatible_evaluation_raises():
    evals = [make_evaluation("e1", at(1), arm="ref")]
    for kwargs in (
        {"reference_arm": "nope", "candidate_arm": "ref"},
        {"reference_arm": "ref", "candidate_arm": "nope"},
    ):
        with pytest.raises(OptimizeError) as excinfo:
            select_compatible_history(evals, suite_name="suite", **kwargs)
        assert excinfo.value.code == "optimize_unknown_arm"


def test_an_arm_present_only_in_excluded_evaluations_is_unknown():
    ghost = make_evaluation(
        "e1", at(1), arm="ghost", cases=[make_case("a", input="old"), make_case("b")]
    )
    current = make_evaluation(
        "e2", at(2), arm="ref", cases=[make_case("a", input="new"), make_case("b")]
    )
    with pytest.raises(OptimizeError) as excinfo:
        select_compatible_history(
            [ghost, current], suite_name="suite", reference_arm="ghost", candidate_arm="ref"
        )
    assert excinfo.value.code == "optimize_unknown_arm"


# --------------------------------------------------------------------------- #
# Empty history and miscellany
# --------------------------------------------------------------------------- #


def test_empty_history_is_an_empty_preview():
    out = select_compatible_history([], suite_name="suite")
    assert out == {
        "source": None,
        "window": {"since": None, "until": None},
        "compatible": [],
        "exclusions": [],
        "arms": [],
    }


def test_a_fully_excluded_history_is_an_empty_preview():
    out = select_compatible_history(
        [make_evaluation("e1", at(1), suite_name="other")], suite_name="suite"
    )
    assert out["source"] is None
    assert out["compatible"] == []
    assert out["arms"] == []
    assert reasons(out) == [("e1", "different_suite")]
    assert "paired" not in out


def test_empty_history_with_arms_raises_unknown_arm():
    with pytest.raises(OptimizeError) as excinfo:
        select_compatible_history([], suite_name="suite", reference_arm="a", candidate_arm="b")
    assert excinfo.value.code == "optimize_unknown_arm"


def test_the_result_is_json_able():
    out = select_compatible_history(
        [make_evaluation("e1", at(1), arm="ref"), make_evaluation("e2", at(2), arm="cand")],
        suite_name="suite",
        since=at(1),
        until=at(2),
        reference_arm="ref",
        candidate_arm="cand",
        viewer_user="alice",
    )
    json.dumps(out)


def test_fingerprints_are_stable_and_order_invariant():
    def build(cases: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        return select_compatible_history(
            [make_evaluation("e1", at(1), cases=cases, **kwargs)], suite_name="suite"
        )["source"]

    first = build([make_case("a"), make_case("b")])
    reordered = build([make_case("b"), make_case("a")])
    changed = build([make_case("a", input="changed"), make_case("b")])
    assert first["definition_fingerprint"] == reordered["definition_fingerprint"]
    assert first["definition_fingerprint"] != changed["definition_fingerprint"]
    assert len(first["definition_fingerprint"]) == 64
    assert len(first["rubric_fingerprint"]) == 64

    other = build([make_case("a"), make_case("b")], rubric="different")
    assert other["rubric_fingerprint"] != first["rubric_fingerprint"]
    assert other["definition_fingerprint"] == first["definition_fingerprint"]


def test_the_top_level_module_reexports_the_function():
    from nimbus.optimize import OptimizeError as TopOptimizeError
    from nimbus.optimize import select_compatible_history as top_select

    assert top_select is select_compatible_history
    assert TopOptimizeError is OptimizeError
