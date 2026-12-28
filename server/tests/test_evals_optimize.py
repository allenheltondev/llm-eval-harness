"""Selecting compatible evaluation history: what lines up, what is left out, and why.

Evaluations are hand-built here so each rule is pinned on its own; the last section checks
them against what the two lanes really store. ``GET /evaluations/optimize`` is in
``test_evals_optimize_api.py``.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

import pytest

from nimbus.evals.cloud import worker_payload
from nimbus.evals.optimize import OptimizeError, select_compatible_history, source_suites
from nimbus.evals.schemas import EvaluationRequest
from nimbus.spend import Principal

SUITE = "support"
CASES: list[dict[str, Any]] = [
    {
        "id": "refund",
        "input": "Can I get my money back after 20 days?",
        "expected": "No refund after 14 days.",
        "criteria": None,
        "critical": True,
        "category": "writing",
    },
    {
        "id": "hours",
        "input": "When do you open on Sunday?",
        "expected": None,
        "criteria": "Must say 10am.",
        "assert": [{"type": "contains", "value": "10"}],
    },
]
GRADER = {"model_id": "judge-1", "provider": "bedrock", "system_prompt": None}


def case_result(case_id: str, status: str = "passed", **fields: Any) -> dict[str, Any]:
    score = {"passed": 1.0, "failed": 0.2}.get(status)
    return {
        "id": case_id,
        "status": status,
        "score": score,
        "scores": [score],
        "repeats": [{"run_id": f"run-{case_id}", "ran": status != "error", "score": score}],
        "run_ids": [f"run-{case_id}"],
        "error": None,
        **fields,
    }


def evaluation(
    evaluation_id: str,
    *,
    day: int = 1,
    arm: str | None = "primary",
    outcomes: dict[str, str] | None = None,
    **changes: Any,
) -> dict[str, Any]:
    """A completed evaluation of :data:`SUITE` on a day of August 2026.

    ``changes`` replace a field wherever it lives: on the suite (``cases``, ``repeats``,
    ``pass_threshold``, ``name``, ``run_config``), on the config, or on the evaluation.
    """
    suite: dict[str, Any] = {
        "name": SUITE,
        "cases": copy.deepcopy(CASES),
        "repeats": 1,
        "pass_threshold": 0.7,
        "run_config": {"model_id": "model-1", "provider": "bedrock", "system_prompt": "Be kind."},
    }
    config: dict[str, Any] = {"suite": suite, "rubric": None, "grader": dict(GRADER)}
    if arm is not None:
        config["arm"] = {"name": arm}
    verdicts = outcomes or {case["id"]: "passed" for case in CASES}
    stored: dict[str, Any] = {
        "id": evaluation_id,
        "ts": f"2026-08-{day:02d}T12:00:00+00:00",
        "kind": "suite",
        "status": "completed",
        "config": config,
        "result": {"cases": [case_result(case_id, how) for case_id, how in verdicts.items()]},
    }
    for key, value in changes.items():
        for level in (suite, stored):
            if key in level:
                level[key] = value
                break
        else:
            config[key] = value
    return stored


def select(*evaluations: dict[str, Any], **options: Any) -> dict[str, Any]:
    return select_compatible_history(evaluations, suite_name=SUITE, **options)


def ids(selection: dict[str, Any]) -> list[str]:
    return [entry["evaluation_id"] for entry in selection["compatible"]]


def reasons(selection: dict[str, Any]) -> dict[str | None, str]:
    return {entry["evaluation_id"]: entry["reason"] for entry in selection["exclusions"]}


def changed_cases(**fields: Any) -> list[dict[str, Any]]:
    """The suite's cases with the first one's ``fields`` replaced."""
    return [{**CASES[0], **fields}, CASES[1]]


# --------------------------------------------------------------------------- #
# What has to match
# --------------------------------------------------------------------------- #


def test_evaluations_of_one_suite_are_compatible_and_listed_oldest_first():
    selection = select(
        evaluation("newer", day=2, arm="fallback"), evaluation("older", day=1, arm="primary")
    )

    assert ids(selection) == ["older", "newer"]
    assert selection["exclusions"] == []
    source = selection["source"]
    assert source["suite_name"] == SUITE
    assert source["case_ids"] == ["refund", "hours"]
    assert source["pass_threshold"] == 0.7
    assert source["canonical_evaluation_id"] == "newer"
    assert source["definition_fingerprint"] and source["rubric_fingerprint"]
    assert "paired" not in selection


def test_reordered_cases_are_the_same_suite():
    in_order = evaluation("in-order", day=1, outcomes={"refund": "passed", "hours": "failed"})
    reordered = evaluation(
        "reordered",
        day=2,
        cases=list(reversed(CASES)),
        outcomes={"hours": "passed", "refund": "failed"},
    )

    selection = select(in_order, reordered)

    assert ids(selection) == ["in-order", "reordered"]
    # Every evaluation's cases come in one order, so rows line up whatever order each ran in.
    outcomes = [
        [(case["id"], case["outcome"]) for case in entry["cases"]]
        for entry in selection["compatible"]
    ]
    assert outcomes == [
        [("hours", "failed"), ("refund", "passed")],
        [("hours", "passed"), ("refund", "failed")],
    ]
    fingerprint = selection["source"]["definition_fingerprint"]
    assert select(in_order)["source"]["definition_fingerprint"] == fingerprint


@pytest.mark.parametrize(
    "change",
    [
        {"input": "Can I get my money back after 30 days?"},
        {"expected": "Store credit only."},
        {"expected": None},
        {"criteria": "Must mention store credit."},
        {"assert": [{"type": "contains", "value": "credit"}]},
        {"critical": False},
        {"judge": False},
        {"a_field_from_the_future": 1},
    ],
    ids=lambda change: next(iter(change)),
)
def test_a_changed_case_definition_is_incompatible(change):
    selection = select(
        evaluation("before", day=1), evaluation("after", day=2, cases=changed_cases(**change))
    )

    assert ids(selection) == ["after"]
    [exclusion] = selection["exclusions"]
    assert exclusion["evaluation_id"] == "before"
    assert exclusion["reason"] == "incompatible_case_definition"
    assert exclusion["detail"] == {"changed": ["refund"], "missing": [], "extra": []}
    assert "changed refund" in exclusion["message"]


def test_a_changed_definition_changes_the_fingerprint():
    before = select(evaluation("e"))["source"]
    after = select(evaluation("e", cases=changed_cases(input="Another question?")))["source"]

    assert before["definition_fingerprint"] != after["definition_fingerprint"]
    assert before["rubric_fingerprint"] == after["rubric_fingerprint"]


def test_the_case_ids_must_match_exactly():
    added = {"id": "late", "input": "And after 40 days?"}
    selection = select(
        evaluation("fewer", day=1, cases=CASES[:1]),
        evaluation("other", day=2, cases=[CASES[0], added]),
        evaluation("latest", day=3),
    )

    assert ids(selection) == ["latest"]
    details = {entry["evaluation_id"]: entry["detail"] for entry in selection["exclusions"]}
    assert details == {
        "fewer": {"changed": [], "missing": ["hours"], "extra": []},
        "other": {"changed": [], "missing": ["hours"], "extra": ["late"]},
    }


def test_a_renamed_case_is_another_case():
    renamed = [{**CASES[0], "id": "refund-window"}, CASES[1]]
    selection = select(evaluation("old", day=1), evaluation("new", day=2, cases=renamed))

    [exclusion] = selection["exclusions"]
    assert exclusion["detail"] == {
        "changed": [],
        "missing": ["refund-window"],
        "extra": ["refund"],
    }


@pytest.mark.parametrize(("count", "rest"), [(5, ""), (6, " and 1 more"), (8, " and 3 more")])
def test_a_message_names_a_few_cases_and_the_detail_names_them_all(count, rest):
    many = [{"id": f"case-{n}", "input": "q"} for n in range(count)]
    selection = select(
        evaluation("before", day=1, cases=many),
        evaluation("after", day=2, cases=[{**case, "input": "changed"} for case in many]),
    )

    [exclusion] = selection["exclusions"]
    named = f"changed case-0, case-1, case-2, case-3, case-4{rest}"
    assert exclusion["message"] == f"Its cases are not the latest evaluation's: {named}"
    assert len(exclusion["detail"]["changed"]) == count


@pytest.mark.parametrize("category", ["ui", None])
def test_a_category_is_a_label_not_part_of_the_question(category):
    relabelled = changed_cases(category=category)
    unlabelled = [{k: v for k, v in case.items() if k != "category"} for case in CASES]

    selection = select(
        evaluation("labelled", day=1),
        evaluation("relabelled", day=2, cases=relabelled),
        evaluation("unlabelled", day=3, cases=unlabelled),
    )

    assert ids(selection) == ["labelled", "relabelled", "unlabelled"]


def test_what_arms_vary_and_how_a_suite_is_labelled_does_not_matter():
    other = evaluation(
        "other",
        day=2,
        repeats=5,
        run_config={"model_id": "model-2", "provider": "openai", "system_prompt": "Be terse."},
        tags=["nightly", "holdout"],
        schema_version=7,
    )
    other["config"]["suite"].update(format_version=3, tags=["holdout"], holdout=["hours"])

    selection = select(evaluation("plain", day=1), other)

    assert ids(selection) == ["plain", "other"]
    assert [entry["repeats"] for entry in selection["compatible"]] == [1, 5]


@pytest.mark.parametrize(
    ("change", "part"),
    [
        ({"rubric": "Be strict."}, "rubric"),
        ({"grader": {**GRADER, "model_id": "judge-2"}}, "grader"),
        ({"grader": {**GRADER, "provider": "openai"}}, "grader"),
        ({"grader": {**GRADER, "system_prompt": "You are harsh."}}, "grader"),
        ({"panel": [{**GRADER, "model_id": "judge-2"}]}, "panel"),
    ],
)
def test_another_rubric_judge_or_panel_is_incompatible(change, part):
    selection = select(evaluation("before", day=1), evaluation("after", day=2, **change))

    [exclusion] = selection["exclusions"]
    assert exclusion["evaluation_id"] == "before"
    assert exclusion["reason"] == "incompatible_rubric"
    assert exclusion["detail"] == {"changed": [part]}
    alone = select(evaluation("before"))["source"]
    assert selection["source"]["rubric_fingerprint"] != alone["rubric_fingerprint"]
    assert selection["source"]["definition_fingerprint"] == alone["definition_fingerprint"]


def test_swapping_one_judge_on_a_panel_makes_it_another_panel():
    judges = [{**GRADER, "model_id": model_id} for model_id in ("a", "b", "c")]

    selection = select(
        evaluation("before", day=1, panel=judges[:2]), evaluation("after", day=2, panel=judges[1:])
    )

    assert reasons(selection) == {"before": "incompatible_rubric"}


def test_a_rubric_exclusion_says_everything_that_changed():
    after = evaluation("after", day=2, rubric="Be strict.", grader={**GRADER, "model_id": "j2"})

    [exclusion] = select(evaluation("before", day=1), after)["exclusions"]

    assert exclusion["detail"] == {"changed": ["rubric", "grader"]}
    assert exclusion["message"].endswith("another rubric and judge")


def test_one_way_of_judging_stored_two_ways_is_still_the_same():
    """What changes here is how the judging is written down, never how anything was judged."""
    panel = [{**GRADER, "model_id": "a"}, {**GRADER, "model_id": "b"}]
    from_before_providers = {"model_id": "judge-1", "system_prompt": None}
    plain = select(
        evaluation("explicit", day=1),
        evaluation("no-provider", day=2, grader=from_before_providers),
        evaluation("blank", day=3, rubric="", grader={**GRADER, "system_prompt": ""}),
        evaluation("empty-panel", day=4, panel=[]),
    )
    panelled = select(
        evaluation("one-order", day=1, panel=panel),
        evaluation("other-order", day=2, panel=panel[::-1]),
    )

    assert plain["exclusions"] == panelled["exclusions"] == []


def test_another_pass_threshold_is_incompatible():
    selection = select(
        evaluation("lenient", day=1, pass_threshold=0.5), evaluation("latest", day=2)
    )

    [exclusion] = selection["exclusions"]
    assert exclusion["reason"] == "incompatible_threshold"
    assert exclusion["detail"] == {"pass_threshold": 0.5, "expected": 0.7}
    assert "0.5" in exclusion["message"] and "0.7" in exclusion["message"]


def test_a_whole_number_threshold_equals_the_same_decimal():
    selection = select(
        evaluation("int", day=1, pass_threshold=1), evaluation("float", day=2, pass_threshold=1.0)
    )

    assert ids(selection) == ["int", "float"]


def test_only_the_first_difference_is_the_reason():
    everything = evaluation(
        "before", day=1, cases=changed_cases(input="?"), rubric="r", pass_threshold=0.1
    )
    judged = evaluation("judged", day=2, rubric="r", pass_threshold=0.1)

    selection = select(everything, judged, evaluation("latest", day=3))

    assert reasons(selection) == {
        "before": "incompatible_case_definition",
        "judged": "incompatible_rubric",
    }


# --------------------------------------------------------------------------- #
# Which evaluation sets the terms
# --------------------------------------------------------------------------- #


def test_the_latest_evaluation_sets_the_terms_even_when_it_is_the_odd_one_out():
    history = [
        evaluation("a", day=1),
        evaluation("b", day=2),
        evaluation("reworded", day=3, cases=changed_cases(input="Reworded?")),
    ]

    everything = select(*history)
    before_the_change = select(*history, until="2026-08-02")

    assert ids(everything) == ["reworded"]
    assert everything["source"]["canonical_evaluation_id"] == "reworded"
    assert ids(before_the_change) == ["a", "b"]
    assert before_the_change["source"]["canonical_evaluation_id"] == "b"


def test_evaluations_at_the_same_moment_are_ordered_by_id():
    both = [evaluation("b", cases=changed_cases(input="?")), evaluation("a")]

    for history in (both, both[::-1]):
        assert select(*history)["source"]["canonical_evaluation_id"] == "b"


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "running", "result": None},
        {"status": "error"},
        {"result": None},
        {"kind": "determinism"},
        {"name": "another-suite"},
        {"pass_threshold": "high"},
        {"user": "someone-else"},
    ],
    ids=str,
)
def test_an_evaluation_that_is_left_out_never_sets_the_terms(changes):
    later = evaluation("later", day=9, **changes)

    selection = select(evaluation("mine", day=1), later, viewer_user="me")

    assert selection["source"]["canonical_evaluation_id"] == "mine"
    assert ids(selection) == ["mine"]


def test_no_history_is_an_empty_preview():
    assert select() == {
        "source": None,
        "window": {"since": None, "until": None},
        "compatible": [],
        "exclusions": [],
        "arms": [],
    }


def test_no_compatible_evaluation_still_says_why():
    selection = select(evaluation("other", name="another-suite"))

    assert selection["source"] is None
    assert reasons(selection) == {"other": "different_suite"}


# --------------------------------------------------------------------------- #
# Why an evaluation is left out
# --------------------------------------------------------------------------- #


def test_each_exclusion_says_which_evaluation_and_why():
    selection = select(
        evaluation("determinism", kind="determinism"),
        evaluation("elsewhere", name="billing"),
        evaluation("unnamed", name=None),
        evaluation("early", day=1),
        evaluation("late", day=30),
        evaluation("running", day=10, status="running", result=None),
        evaluation("empty", day=10, result=None),
        evaluation("fine", day=10),
        since="2026-08-05",
        until="2026-08-20",
    )

    assert ids(selection) == ["fine"]
    said = {entry["evaluation_id"]: entry for entry in selection["exclusions"]}
    assert {key: (entry["reason"], entry["message"]) for key, entry in said.items()} == {
        "determinism": ("not_suite", "It is not a suite evaluation (determinism)"),
        "elsewhere": ("different_suite", "It ran the suite billing"),
        "unnamed": ("different_suite", "It ran a suite without a name"),
        "early": ("outside_window", "It ran before the window"),
        "late": ("outside_window", "It ran after the window"),
        "running": ("incomplete", "It did not complete (running)"),
        "empty": ("incomplete", "It completed without a result"),
    }
    assert {key: entry["detail"] for key, entry in said.items()} == {
        "determinism": {"kind": "determinism"},
        "elsewhere": {"suite_name": "billing"},
        "unnamed": {"suite_name": None},
        "early": {"ts": "2026-08-01T12:00:00+00:00"},
        "late": {"ts": "2026-08-30T12:00:00+00:00"},
        "running": {"status": "running"},
        "empty": {"status": "completed"},
    }


def test_the_checks_are_made_in_order():
    """One evaluation with everything wrong with it, put right a step at a time."""
    wrong = evaluation(
        "wrong",
        day=1,
        user="someone-else",
        kind="grade",
        name="another-suite",
        status="error",
        pass_threshold=None,
        rubric="r",
    )
    wrong["config"]["suite"]["cases"] = changed_cases(input="?")
    steps = [
        ("restricted", lambda e: e["config"].update(user="me")),
        ("not_suite", lambda e: e.update(kind="suite")),
        ("different_suite", lambda e: e["config"]["suite"].update(name=SUITE)),
        ("outside_window", lambda e: e.update(ts="2026-08-10T00:00:00Z")),
        ("incomplete", lambda e: e.update(status="completed", result=None)),
        ("incomplete", lambda e: e.update(result={"cases": []})),
        ("malformed", lambda e: e["config"]["suite"].update(pass_threshold=0.1)),
        ("incompatible_case_definition", lambda e: e["config"]["suite"].update(cases=CASES)),
        ("incompatible_rubric", lambda e: e["config"].update(rubric=None)),
        ("incompatible_threshold", lambda e: e["config"]["suite"].update(pass_threshold=0.7)),
    ]

    for reason, put_right in steps:
        selection = select(
            wrong, evaluation("latest", day=20), since="2026-08-05", viewer_user="me"
        )
        assert [entry["reason"] for entry in selection["exclusions"]] == [reason]
        put_right(wrong)

    selection = select(wrong, evaluation("latest", day=20), since="2026-08-05", viewer_user="me")
    assert ids(selection) == ["wrong", "latest"]


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"cases": None}, "suite has no list of cases"),
        ({"cases": "refund, hours"}, "suite has no list of cases"),
        ({"cases": []}, "suite has no cases"),
        ({"cases": [CASES[0], None]}, "case in its suite has no id"),
        ({"cases": [CASES[0], {"input": "q"}]}, "case in its suite has no id"),
        ({"cases": [CASES[0], {"id": None, "input": "q"}]}, "case in its suite has no id"),
        ({"cases": [CASES[0], {"id": " ", "input": "q"}]}, "case in its suite has no id"),
        ({"cases": [CASES[0], {"id": 7, "input": "q"}]}, "case in its suite has no id"),
        ({"cases": [CASES[0], CASES[0]]}, "two cases in its suite have the id refund"),
        ({"pass_threshold": None}, "pass threshold is not a number"),
        ({"pass_threshold": "0.7"}, "pass threshold is not a number"),
        ({"pass_threshold": True}, "pass threshold is not a number"),
        ({"pass_threshold": float("nan")}, "pass threshold is not a number"),
        ({"pass_threshold": float("inf")}, "pass threshold is not a number"),
        ({"ts": None}, "time cannot be read"),
        ({"ts": "last Tuesday"}, "time cannot be read"),
        ({"ts": 1_785_000_000}, "time cannot be read"),
        ({"result": "passed"}, "result cannot be read"),
        ({"result": {"cases": "passed"}}, "result has no list of cases"),
        ({"result": {"cases": [{"status": "passed"}]}}, "case in its result has no id"),
        (
            {"result": {"cases": [case_result("refund"), case_result("refund", "failed")]}},
            "two cases in its result have the id refund",
        ),
    ],
)
def test_a_record_that_cannot_be_lined_up_is_malformed(change, problem):
    selection = select(
        evaluation("fine", day=1), evaluation("broken", day=2, **change), since="2026-08-01"
    )

    assert ids(selection) == ["fine"]
    [exclusion] = selection["exclusions"]
    assert (exclusion["evaluation_id"], exclusion["reason"]) == ("broken", "malformed")
    assert problem in exclusion["message"]


def test_a_suite_with_no_threshold_at_all_is_malformed():
    stored = evaluation("e")
    del stored["config"]["suite"]["pass_threshold"]

    assert reasons(select(stored)) == {"e": "malformed"}


@pytest.mark.parametrize("config", [None, "corrupt", [], {}, {"suite": None}, {"suite": "corrupt"}])
def test_a_corrupt_config_leaves_out_one_evaluation_not_the_preview(config):
    broken = {**evaluation("broken", day=2), "config": config}

    selection = select(evaluation("fine", day=1), broken, viewer_user="me")

    assert ids(selection) == ["fine"]
    # Nothing in it says it ran this suite.
    assert reasons(selection) == {"broken": "different_suite"}


def test_corrupt_judging_and_arm_fields_do_not_break_the_preview():
    broken = evaluation("broken", day=1, grader="judge-1", panel="judge-2")
    broken["config"]["arm"] = {"name": ["primary"]}

    selection = select(broken, evaluation("fine", day=2))

    assert ids(selection) == ["fine"]
    assert reasons(selection) == {"broken": "incompatible_rubric"}
    untagged = select({**evaluation("e"), "config": {**evaluation("e")["config"], "arm": "x"}})
    assert untagged["compatible"][0]["arm"] is None


# --------------------------------------------------------------------------- #
# The window
# --------------------------------------------------------------------------- #

NOON = datetime(2026, 8, 10, 12, tzinfo=UTC)


@pytest.mark.parametrize(
    "bound",
    [
        NOON,
        NOON.replace(tzinfo=None),
        NOON.astimezone(timezone(timedelta(hours=-5))),
        "2026-08-10T12:00:00Z",
        "2026-08-10T12:00:00+00:00",
        "2026-08-10T12:00:00",
        "2026-08-10T07:00:00-05:00",
    ],
)
def test_both_ends_of_the_window_are_inclusive_however_they_are_given(bound):
    history = [evaluation("before", day=9), evaluation("at", day=10), evaluation("after", day=11)]

    assert ids(select(*history, since=bound)) == ["at", "after"]
    assert ids(select(*history, until=bound)) == ["before", "at"]
    assert ids(select(*history, since=bound, until=bound)) == ["at"]


@pytest.mark.parametrize("day", ["2026-08-10", date(2026, 8, 10)])
def test_a_bare_date_is_that_whole_day(day):
    history = [
        evaluation("eve", ts="2026-08-09T23:59:59.999999+00:00"),
        evaluation("first", ts="2026-08-10T00:00:00+00:00"),
        evaluation("last", ts="2026-08-10T23:59:59.999999+00:00"),
        evaluation("next", ts="2026-08-11T00:00:00+00:00"),
    ]

    selection = select(*history, since=day, until=day)

    assert ids(selection) == ["first", "last"]
    assert selection["window"] == {
        "since": "2026-08-10T00:00:00+00:00",
        "until": "2026-08-10T23:59:59.999999+00:00",
    }


def test_a_stored_time_without_an_offset_is_utc():
    """SQLite hands times back naive; DynamoDB keeps the writer's offset."""
    naive = evaluation("naive", ts=datetime(2026, 8, 10, 12))
    offset = evaluation("offset", ts="2026-08-10T07:30:00-05:00")
    zulu = evaluation("zulu", ts="2026-08-10T13:00:00Z")

    selection = select(zulu, offset, naive, since="2026-08-10T12:00:00Z")

    assert {entry["evaluation_id"]: entry["ts"] for entry in selection["compatible"]} == {
        # A reader in another time zone needs the offset to show the right moment.
        "naive": "2026-08-10T12:00:00+00:00",
        # One stored as text is given back as it was stored.
        "offset": "2026-08-10T07:30:00-05:00",
        "zulu": "2026-08-10T13:00:00Z",
    }
    assert ids(selection) == ["naive", "offset", "zulu"]


def test_a_window_that_ends_before_it_starts_is_refused():
    with pytest.raises(OptimizeError) as raised:
        select(evaluation("e"), since="2026-08-11", until="2026-08-10")

    assert raised.value.code == "optimize_window_inverted"
    assert raised.value.status_code == 400
    assert raised.value.detail == {
        "since": "2026-08-11T00:00:00+00:00",
        "until": "2026-08-10T23:59:59.999999+00:00",
    }


@pytest.mark.parametrize("name", ["since", "until"])
@pytest.mark.parametrize("value", ["yesterday", "", "2026-13-01", 20260810])
def test_a_bound_that_is_not_a_time_is_refused(name, value):
    with pytest.raises(OptimizeError) as raised:
        select(evaluation("e"), **{name: value})

    assert raised.value.code == "optimize_window_invalid"
    assert name in raised.value.message


# --------------------------------------------------------------------------- #
# How each case came out
# --------------------------------------------------------------------------- #


def test_missing_results_errors_and_failures_are_told_apart():
    names = ("ok", "bad", "died", "unjudged", "odd", "gone")
    cases = [{"id": name, "input": "q"} for name in names]
    unjudged = {"code": "judge_error", "message": "no verdict"}
    results = [
        case_result("ok"),
        case_result("bad", "failed"),
        case_result("died", "error", error={"code": "not_run", "message": "timed out"}),
        case_result("unjudged", "judge_error", error=unjudged),
        case_result("odd", "skipped"),
    ]

    [entry] = select(evaluation("e", cases=cases, result={"cases": results}))["compatible"]

    by_id = {case["id"]: case for case in entry["cases"]}
    assert {case_id: case["outcome"] for case_id, case in by_id.items()} == {
        "ok": "passed",
        "bad": "failed",
        "died": "error",
        "unjudged": "error",
        "odd": "error",
        "gone": "missing",
    }
    assert entry["counts"] == {"passed": 1, "failed": 1, "error": 3, "missing": 1}
    assert (entry["arm"], entry["status"]) == ("primary", "completed")
    assert (by_id["ok"]["score"], by_id["bad"]["score"]) == (1.0, 0.2)
    # The stored status survives, so an unjudged answer is still not a run that never came back.
    assert by_id["died"]["status"] == "error"
    assert by_id["unjudged"]["status"] == "judge_error"
    assert by_id["unjudged"]["error"] == unjudged
    assert "error" not in by_id["bad"]
    assert by_id["gone"] == {
        "id": "gone",
        "outcome": "missing",
        "status": None,
        "score": None,
        "scores": [],
        "repeats": [],
        "run_ids": [],
    }


@pytest.mark.parametrize("result", [{}, {"cases": None}, {"cases": []}])
def test_a_result_with_no_cases_is_all_missing_not_an_exclusion(result):
    [entry] = select(evaluation("e", result=result))["compatible"]

    assert entry["counts"] == {"passed": 0, "failed": 0, "error": 0, "missing": 2}


def test_a_result_for_a_case_the_suite_does_not_have_is_ignored():
    outcomes = {"refund": "passed", "hours": "failed", "stray": "passed"}

    [entry] = select(evaluation("e", outcomes=outcomes))["compatible"]

    assert [case["id"] for case in entry["cases"]] == ["refund", "hours"]
    assert entry["counts"] == {"passed": 1, "failed": 1, "error": 0, "missing": 0}


def test_repeats_stay_with_their_own_evaluation():
    def repeated(evaluation_id: str, day: int, scores: list[float]) -> dict[str, Any]:
        runs = [f"{evaluation_id}-{n}" for n in range(len(scores))]
        repeats = [
            {"run_id": run, "ran": True, "score": s} for run, s in zip(runs, scores, strict=True)
        ]
        result = case_result("refund", scores=scores, repeats=repeats, run_ids=runs)
        return evaluation(
            evaluation_id,
            day=day,
            cases=CASES[:1],
            repeats=len(scores),
            result={"cases": [result]},
        )

    selection = select(repeated("monday", 3, [1.0, 0.5]), repeated("tuesday", 4, [0.9]))

    assert [entry["repeats"] for entry in selection["compatible"]] == [2, 1]
    monday, tuesday = (entry["cases"][0] for entry in selection["compatible"])
    assert monday["run_ids"] == ["monday-0", "monday-1"]
    assert monday["scores"] == [1.0, 0.5]
    assert [repeat["run_id"] for repeat in monday["repeats"]] == ["monday-0", "monday-1"]
    assert tuesday["run_ids"] == ["tuesday-0"]
    assert tuesday["scores"] == [0.9]


# --------------------------------------------------------------------------- #
# Arms
# --------------------------------------------------------------------------- #


def test_every_arm_is_listed_with_its_evaluations():
    selection = select(
        evaluation("p1", day=1, arm="primary"),
        evaluation("f1", day=2, arm="fallback"),
        evaluation("p2", day=3, arm="primary"),
        evaluation("untagged", day=4, arm=None),
        evaluation("excluded", day=1, arm="ghost", status="error"),
    )

    assert selection["arms"] == [
        {"arm": "primary", "evaluations": ["p1", "p2"], "count": 2},
        {"arm": "fallback", "evaluations": ["f1"], "count": 1},
        {"arm": None, "evaluations": ["untagged"], "count": 1},
    ]


def test_two_arms_are_paired_case_by_case():
    selection = select(
        evaluation("p", day=1, arm="primary", outcomes={"refund": "passed", "hours": "passed"}),
        evaluation("f", day=2, arm="fallback", outcomes={"refund": "failed", "hours": "error"}),
        evaluation("x", day=3, arm="third"),
        reference_arm="primary",
        candidate_arm="fallback",
    )

    paired = selection["paired"]
    assert (paired["reference_arm"], paired["candidate_arm"]) == ("primary", "fallback")
    assert paired["reference_evaluations"] == ["p"]
    assert paired["candidate_evaluations"] == ["f"]
    refund, hours = paired["cases"]
    assert refund["id"] == "refund"
    assert [row["evaluation_id"] for row in refund["reference"]] == ["p"]
    assert refund["reference"][0]["outcome"] == "passed"
    assert refund["candidate"][0]["outcome"] == "failed"
    assert refund["candidate"][0]["run_ids"] == ["run-refund"]
    assert refund["paired"] is True
    # The candidate never answered it, which says nothing about how it would have done.
    assert hours["candidate"][0]["outcome"] == "error"
    assert hours["paired"] is False
    assert paired["paired_cases"] == 1
    # The arm that was not chosen is left out of the pairing and of nothing else.
    assert ids(selection) == ["p", "f", "x"]
    assert [arm["arm"] for arm in selection["arms"]] == ["primary", "fallback", "third"]


@pytest.mark.parametrize("reference", ["passed", "failed", "error", "judge_error", "missing"])
@pytest.mark.parametrize("candidate", ["passed", "failed", "error", "judge_error", "missing"])
def test_a_case_pairs_only_when_both_arms_passed_or_failed_it(reference, candidate):
    def ran(evaluation_id: str, arm: str, status: str) -> dict[str, Any]:
        cases = [] if status == "missing" else [case_result("refund", status)]
        return evaluation(evaluation_id, arm=arm, cases=CASES[:1], result={"cases": cases})

    paired = select(
        ran("r", "a", reference), ran("c", "b", candidate), reference_arm="a", candidate_arm="b"
    )["paired"]

    decided = {reference, candidate} <= {"passed", "failed"}
    assert paired["cases"][0]["paired"] is decided
    assert paired["paired_cases"] == int(decided)


@pytest.mark.parametrize("twice", ["primary", "fallback"])
def test_an_arm_evaluated_twice_pairs_nothing_and_pools_nothing(twice):
    selection = select(
        evaluation("p", day=1, arm="primary"),
        evaluation("f", day=2, arm="fallback"),
        evaluation("again", day=3, arm=twice, outcomes={"refund": "failed", "hours": "passed"}),
        reference_arm="primary",
        candidate_arm="fallback",
    )

    paired = selection["paired"]
    side = "reference" if twice == "primary" else "candidate"
    assert len(paired[f"{side}_evaluations"]) == 2
    refund = paired["cases"][0]
    assert [(row["evaluation_id"], row["outcome"]) for row in refund[side]] == [
        ("p" if twice == "primary" else "f", "passed"),
        ("again", "failed"),
    ]
    assert [case["paired"] for case in paired["cases"]] == [False, False]
    assert paired["paired_cases"] == 0


@pytest.mark.parametrize(
    ("arms", "code"),
    [
        ({"reference_arm": "primary"}, "optimize_arm_selection_incomplete"),
        ({"candidate_arm": "primary"}, "optimize_arm_selection_incomplete"),
        ({"reference_arm": "primary", "candidate_arm": "primary"}, "optimize_same_arm"),
        # The same arm twice is the mistake to report, whether or not it ever ran.
        ({"reference_arm": "nope", "candidate_arm": "nope"}, "optimize_same_arm"),
        ({"reference_arm": "primary", "candidate_arm": "nope"}, "optimize_unknown_arm"),
        ({"reference_arm": "nope", "candidate_arm": "primary"}, "optimize_unknown_arm"),
    ],
)
def test_a_choice_of_arms_that_cannot_be_paired_is_refused(arms, code):
    with pytest.raises(OptimizeError) as raised:
        select(evaluation("p"), **arms)

    assert raised.value.code == code
    assert raised.value.status_code == 400


def test_an_arm_whose_evaluations_were_all_left_out_is_unknown():
    history = [
        evaluation("p", day=2, arm="primary"),
        evaluation("f", day=1, arm="fallback", pass_threshold=0.5),
    ]

    with pytest.raises(OptimizeError) as raised:
        select(*history, reference_arm="primary", candidate_arm="fallback")

    assert raised.value.code == "optimize_unknown_arm"
    assert raised.value.detail == {"unknown": ["fallback"], "arms": ["primary"]}


def test_choosing_arms_with_no_history_is_an_unknown_arm():
    with pytest.raises(OptimizeError) as raised:
        select(reference_arm="a", candidate_arm="b")

    assert raised.value.code == "optimize_unknown_arm"
    assert raised.value.detail["unknown"] == ["a", "b"]


def test_a_bad_request_is_refused_before_any_history_is_read():
    def never():
        raise AssertionError("the history was read")
        yield

    for options in ({"reference_arm": "a"}, {"since": "2026-08-02", "until": "2026-08-01"}):
        with pytest.raises(OptimizeError):
            select_compatible_history(never(), suite_name=SUITE, **options)


# --------------------------------------------------------------------------- #
# Other people's evaluations
# --------------------------------------------------------------------------- #


def someone_elses(**changes: Any) -> dict[str, Any]:
    """An evaluation of another user whose every detail is recognisable if it leaks."""
    secret = evaluation(
        "SECRET-id",
        day=9,
        arm="SECRET-arm",
        cases=[{"id": "SECRET-case", "input": "SECRET-input"}],
        result={"cases": [case_result("SECRET-case", "failed", reasoning="SECRET-reasoning")]},
        rubric="SECRET-rubric",
        user="SECRET-user",
        user_email="SECRET-email",
    )
    for key, value in changes.items():
        secret[key] = value
    return secret


@pytest.mark.parametrize(
    "changes",
    [{}, {"kind": "SECRET-kind"}, {"status": "SECRET-status"}, {"ts": "SECRET-ts"}],
    ids=["compatible", "not-a-suite", "incomplete", "malformed"],
)
def test_someone_elses_evaluation_is_counted_and_nothing_else(changes):
    selection = select(evaluation("mine", user="me"), someone_elses(**changes), viewer_user="me")

    [exclusion] = selection["exclusions"]
    assert exclusion["evaluation_id"] is None
    assert exclusion["reason"] == "restricted"
    assert exclusion["message"] == "It belongs to someone else"
    assert "detail" not in exclusion
    assert "SECRET" not in json.dumps(selection)
    assert ids(selection) == ["mine"]


def test_an_arm_only_someone_else_ran_is_unknown_and_not_hinted_at():
    with pytest.raises(OptimizeError) as raised:
        select(
            evaluation("mine", arm="primary", user="me"),
            someone_elses(),
            reference_arm="primary",
            candidate_arm="fallback",
            viewer_user="me",
        )

    error = raised.value
    assert error.code == "optimize_unknown_arm"
    assert "SECRET" not in json.dumps([error.message, error.detail])


def test_the_viewers_own_and_unattributed_evaluations_are_not_restricted():
    history = [evaluation("mine", day=1, user="me"), evaluation("nobodys", day=2)]

    assert ids(select(*history, viewer_user="me")) == ["mine", "nobodys"]


def test_without_a_viewer_nothing_is_restricted():
    assert ids(select(evaluation("theirs", user="them"))) == ["theirs"]


# --------------------------------------------------------------------------- #
# Reading only
# --------------------------------------------------------------------------- #


def test_the_history_is_read_once_and_left_as_it_was():
    history = [
        evaluation("p", day=1, arm="primary", ts=datetime(2026, 8, 1, 12)),
        evaluation("f", day=2, arm="fallback"),
        evaluation("broken", day=3, cases=None),
    ]
    before = copy.deepcopy(history)

    selection = select_compatible_history(
        (stored for stored in history),
        suite_name=SUITE,
        since=datetime(2026, 7, 1),
        reference_arm="primary",
        candidate_arm="fallback",
    )

    assert history == before
    assert json.loads(json.dumps(selection)) == selection


# --------------------------------------------------------------------------- #
# The suites there is history of
# --------------------------------------------------------------------------- #


def test_source_suites_are_the_named_ones_with_how_often_each_ran():
    history = [
        evaluation("a", name="billing"),
        evaluation("b"),
        evaluation("c", status="error"),
        evaluation("d", name=None),
        evaluation("e", name=""),
        evaluation("f", kind="determinism"),
        {**evaluation("g"), "config": None},
    ]

    assert source_suites(history) == [
        {"name": "billing", "evaluations": 1},
        {"name": SUITE, "evaluations": 2},
    ]


def test_a_suite_only_someone_else_ran_is_not_offered():
    history = [evaluation("mine", user="me"), evaluation("theirs", name="secret", user="them")]

    assert source_suites(history, viewer_user="me") == [{"name": SUITE, "evaluations": 1}]
    assert len(source_suites(history)) == 2


# --------------------------------------------------------------------------- #
# What the two lanes really store
# --------------------------------------------------------------------------- #


def stored_by(lane: str, evaluation_id: str, arm: str, *, user: str) -> dict[str, Any]:
    """One evaluation as each lane persists it, from the same admitted request.

    The local lane stores ``stored_config()``; the cloud lane stores the request itself.
    """
    request = EvaluationRequest.model_validate(
        {
            "kind": "suite",
            "arm": {"name": arm},
            "suite": {
                "name": SUITE,
                "run_config": {"model_id": "model-1"},
                "cases": [{"id": "refund", "input": "q", "category": "writing"}],
            },
        }
    ).model_copy(update={"principal": Principal(user=user)})
    config = (
        request.stored_config()
        if lane == "local"
        else worker_payload(evaluation_id, request)["request"]
    )
    return {
        "id": evaluation_id,
        "ts": "2026-08-01T12:00:00+00:00",
        "kind": "suite",
        "status": "completed",
        "config": json.loads(json.dumps(config)),
        "result": {"cases": [case_result("refund")]},
    }


def test_the_same_suite_from_either_lane_is_compatible():
    selection = select(
        stored_by("local", "l", "primary", user="me"),
        stored_by("cloud", "c", "fallback", user="me"),
        viewer_user="me",
        reference_arm="primary",
        candidate_arm="fallback",
    )

    assert selection["exclusions"] == []
    assert selection["paired"]["paired_cases"] == 1


@pytest.mark.parametrize("lane", ["local", "cloud"])
def test_someone_elses_evaluation_is_restricted_whichever_lane_stored_it(lane):
    selection = select(stored_by(lane, "theirs", "primary", user="them"), viewer_user="me")

    assert reasons(selection) == {None: "restricted"}
