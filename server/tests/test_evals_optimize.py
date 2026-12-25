"""Which evaluations of a suite can be read together: every rule, on hand-built history.

The rows are stored evaluations as the history returns them. What the engine really stores is
checked in ``test_evals_optimize_api.py``, which selects from evaluations it ran.
"""

from __future__ import annotations

import copy
import itertools
import json
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from nimbus.evals.optimize import OptimizeError, evaluated_suites, select_compatible_history

SUITE = "support"


def case(case_id: str, **fields: Any) -> dict[str, Any]:
    """A case as it is stored: ``expected`` and ``criteria`` always, the rest only when set."""
    return {"id": case_id, "input": f"question {case_id}", "expected": None, "criteria": None} | (
        fields
    )


def came_out(case_id: str, status: str = "passed", **fields: Any) -> dict[str, Any]:
    """A case's line in a result."""
    score = {"passed": 1.0, "failed": 0.2}.get(status)
    return {
        "id": case_id,
        "status": status,
        "passed": status == "passed",
        "score": score,
        "scores": [score],
        "repeats": [{"run_id": f"run-{case_id}", "ran": True, "score": score}],
        "run_ids": [f"run-{case_id}"],
        "reasoning": "because",
        "error": None,
    } | fields


def day(number: int, hour: int = 12) -> datetime:
    return datetime(2026, 8, number, hour, tzinfo=UTC)


def evaluation(
    evaluation_id: str,
    ran: int | datetime | str = 1,
    *,
    arm: str | None = None,
    cases: list[Any] | None = None,
    results: list[Any] | None = None,
    suite: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
    **row: Any,
) -> dict[str, Any]:
    """A stored suite evaluation: two cases, both passed, unless told otherwise."""
    cases = [case("a"), case("b")] if cases is None else cases
    if results is None:
        results = [came_out(entry["id"]) for entry in cases if "id" in entry]
    return {
        "id": evaluation_id,
        "ts": day(ran) if isinstance(ran, int) else ran,
        "kind": "suite",
        "status": "completed",
        "config": {
            "kind": "suite",
            "rubric": None,
            "grader": {"model_id": "judge", "provider": "bedrock", "system_prompt": None},
            "suite": {
                "name": SUITE,
                "run_config": {"model_id": "m", "provider": "bedrock", "system_prompt": "P"},
                "cases": cases,
                "repeats": 1,
                "pass_threshold": 0.7,
            }
            | (suite or {}),
        }
        | ({"arm": {"name": arm}} if arm else {})
        | (config or {}),
        "result": {"score": 80, "cases": results},
    } | row


def select(*evaluations: dict[str, Any], **options: Any) -> dict[str, Any]:
    return select_compatible_history(evaluations, suite_name=SUITE, **options)


def compatible(selection: dict[str, Any]) -> list[str]:
    return [entry["evaluation_id"] for entry in selection["compatible"]]


def reasons(selection: dict[str, Any]) -> dict[str | None, str]:
    return {entry["evaluation_id"]: entry["reason"] for entry in selection["exclusions"]}


def refused(*evaluations: dict[str, Any], **options: Any) -> OptimizeError:
    with pytest.raises(OptimizeError) as caught:
        select(*evaluations, **options)
    return caught.value


# --------------------------------------------------------------------------- #
# What the suite is
# --------------------------------------------------------------------------- #


def test_the_newest_completed_evaluation_says_what_the_suite_is():
    selection = select(
        evaluation("old", 1), evaluation("new", 3, cases=[case("a"), case("c")]), evaluation("m", 2)
    )

    source = selection["source"]
    assert source["suite_name"] == SUITE
    assert source["canonical_evaluation_id"] == "new"
    assert source["case_ids"] == ["a", "c"]
    assert source["pass_threshold"] == 0.7
    assert source["definition_fingerprint"] and source["rubric_fingerprint"]
    assert compatible(selection) == ["new"]
    assert reasons(selection) == dict.fromkeys(["old", "m"], "incompatible_case_definition")


def test_compatible_evaluations_come_oldest_first():
    assert compatible(select(evaluation("c", 3), evaluation("a", 1), evaluation("b", 2))) == [
        "a",
        "b",
        "c",
    ]


def test_the_order_the_history_arrives_in_changes_nothing():
    history = [
        evaluation("e1", 1, arm="base"),
        evaluation("e2", 2, arm="new", results=[came_out("b", "failed")]),
        evaluation("e3", 3, cases=[case("a", input="another question"), case("b")]),
        evaluation("e4", 4, status="running"),
        evaluation("e5", 5, arm="base", cases=[case("b"), case("a")]),
        evaluation("theirs", 2, config={"user": "someone-else"}),
    ]
    expected = select(*history, viewer_user="me")

    for order in itertools.permutations(history):
        assert select(*order, viewer_user="me") == expected


def test_two_evaluations_at_one_instant_are_settled_by_id():
    older = evaluation("b", 1, suite={"pass_threshold": 0.9})
    tied = evaluation("c", 1)

    for order in ((older, tied), (tied, older)):
        assert select(*order)["source"]["canonical_evaluation_id"] == "c"


@pytest.mark.parametrize(
    "newest",
    [
        evaluation("x", 9, status="running", result=None),
        evaluation("x", 9, status="cancelled"),
        evaluation("x", 9, kind="determinism"),
        evaluation("x", 9, suite={"name": "other"}),
        evaluation("x", 9, suite={"pass_threshold": "high"}),
        evaluation("x", 20),
        evaluation("x", 9, config={"user": "someone-else"}),
    ],
    ids=["running", "cancelled", "not-a-suite", "another-suite", "malformed", "outside", "theirs"],
)
def test_an_evaluation_that_is_left_out_never_says_what_the_suite_is(newest):
    selection = select(evaluation("e", 1), newest, until=day(10), viewer_user="me")

    assert selection["source"]["canonical_evaluation_id"] == "e"
    assert compatible(selection) == ["e"]


def test_with_nothing_to_go_on_the_selection_is_empty_and_not_an_error():
    assert select() == {
        "source": None,
        "window": {"since": None, "until": None},
        "compatible": [],
        "exclusions": [],
        "arms": [],
    }


def test_a_history_of_nothing_usable_still_says_why():
    selection = select(evaluation("e", status="error"))

    assert selection["source"] is None
    assert reasons(selection) == {"e": "incomplete"}


# --------------------------------------------------------------------------- #
# The cases
# --------------------------------------------------------------------------- #


def test_reordered_cases_are_the_same_cases():
    forwards = evaluation("forwards", 1, cases=[case("a"), case("b"), case("c")])
    backwards = evaluation(
        "backwards",
        2,
        cases=[case("c"), case("b"), case("a")],
        results=[came_out("b", "failed"), came_out("c"), came_out("a")],
    )

    selection = select(forwards, backwards)

    assert compatible(selection) == ["forwards", "backwards"]
    # Every evaluation lists them in one order, the newest one's, so they line up.
    assert selection["source"]["case_ids"] == ["c", "b", "a"]
    for entry in selection["compatible"]:
        assert [result["id"] for result in entry["cases"]] == ["c", "b", "a"]
    assert [result["outcome"] for result in selection["compatible"][1]["cases"]] == [
        "passed",
        "failed",
        "passed",
    ]


def test_the_definition_fingerprint_ignores_the_order_of_the_cases():
    one = select(evaluation("e", cases=[case("a"), case("b")]))["source"]
    other = select(evaluation("e", cases=[case("b"), case("a")]))["source"]

    assert one["definition_fingerprint"] == other["definition_fingerprint"]


@pytest.mark.parametrize(
    "field",
    [
        {"input": "a changed prompt"},
        {"expected": "a changed answer"},
        {"criteria": "must say so"},
        {"assert": [{"type": "contains", "value": "x"}]},
        {"critical": True},
        {"judge": False},
        {"a_field_from_the_future": 1},
    ],
    ids=lambda field: next(iter(field)),
)
def test_a_case_that_changed_in_any_way_is_another_case(field):
    before = evaluation("before", 1, cases=[case("a", **field), case("b")])

    selection = select(before, evaluation("now", 2))

    assert compatible(selection) == ["now"]
    (left_out,) = selection["exclusions"]
    assert left_out["reason"] == "incompatible_case_definition"
    assert left_out["message"] == "Its cases are not the newest evaluation's: changed a."
    assert left_out["detail"]["changed"] == ["a"]
    assert (
        select(before)["source"]["definition_fingerprint"]
        != selection["source"]["definition_fingerprint"]
    )


def test_a_category_is_a_label_and_not_part_of_the_case():
    labelled = evaluation("labelled", 1, cases=[case("a", category="ui"), case("b")])

    selection = select(labelled, evaluation("plain", 2))

    assert compatible(selection) == ["labelled", "plain"]
    assert (
        select(labelled)["source"]["definition_fingerprint"]
        == selection["source"]["definition_fingerprint"]
    )


def test_a_suite_with_other_cases_is_another_suite():
    fewer = evaluation("fewer", 1, cases=[case("a")])
    more = evaluation("more", 2, cases=[case("a"), case("b"), case("c")])

    selection = select(fewer, more, evaluation("now", 3))

    left_out = {entry["evaluation_id"]: entry for entry in selection["exclusions"]}
    assert {entry["reason"] for entry in left_out.values()} == {"incompatible_case_definition"}
    assert left_out["fewer"]["detail"]["missing"] == ["b"]
    assert left_out["more"]["detail"]["added"] == ["c"]


@pytest.mark.parametrize(
    ("count", "said"),
    [
        (5, "changed c0, c1, c2, c3, c4."),
        (6, "changed c0, c1, c2, c3, c4 and 1 more."),
        (8, "changed c0, c1, c2, c3, c4 and 3 more."),
    ],
)
def test_a_long_list_of_changes_is_named_in_part_and_given_in_full(count, said):
    ids = [f"c{number}" for number in range(count)]
    before = evaluation("before", 1, cases=[case(id_, input="then") for id_ in ids])

    (left_out,) = select(before, evaluation("now", 2, cases=[case(id_) for id_ in ids]))[
        "exclusions"
    ]

    assert left_out["message"].endswith(said)
    assert left_out["detail"]["changed"] == ids


def test_every_kind_of_change_to_the_cases_is_told():
    before = evaluation("before", 1, cases=[case("a", input="then"), case("z")])

    (left_out,) = select(before, evaluation("now", 2))["exclusions"]

    assert left_out["message"] == (
        "Its cases are not the newest evaluation's: changed a; missing b; added z."
    )


# --------------------------------------------------------------------------- #
# The rubric and the threshold
# --------------------------------------------------------------------------- #

GRADER = {"model_id": "judge", "provider": "bedrock", "system_prompt": None}
PANEL = [
    {"model_id": "second", "provider": "openai", "system_prompt": None},
    {"model_id": "third", "provider": "anthropic", "system_prompt": None},
]


@pytest.mark.parametrize(
    ("config", "part"),
    [
        ({"rubric": "be strict"}, "rubric"),
        ({"grader": GRADER | {"model_id": "another"}}, "grader.model_id"),
        ({"grader": GRADER | {"provider": "openai"}}, "grader.provider"),
        ({"grader": GRADER | {"system_prompt": "You are harsh"}}, "grader.system_prompt"),
        ({"panel": PANEL}, "panel"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_an_evaluation_judged_another_way_is_not_comparable(config, part):
    selection = select(evaluation("before", 1, config=config), evaluation("now", 2))

    assert compatible(selection) == ["now"]
    (left_out,) = selection["exclusions"]
    assert left_out["reason"] == "incompatible_rubric"
    assert left_out["detail"]["differs"] == [part]
    before = select(evaluation("before", 1, config=config))["source"]
    assert before["rubric_fingerprint"] != selection["source"]["rubric_fingerprint"]


def test_every_part_that_judged_differently_is_named():
    grader = GRADER | {"model_id": "another"}
    before = evaluation("before", 1, config={"rubric": "strict", "grader": grader, "panel": PANEL})

    (left_out,) = select(before, evaluation("now", 2))["exclusions"]

    assert left_out["message"] == (
        "It was graded with a different rubric, judge model and judge panel than the newest "
        "evaluation."
    )


def test_a_panel_is_the_same_panel_in_any_order_and_a_changed_one_is_not():
    now = evaluation("now", 9, config={"panel": PANEL})

    selection = select(
        evaluation("reordered", 1, config={"panel": PANEL[::-1]}),
        evaluation("shorter", 2, config={"panel": PANEL[:1]}),
        evaluation("reworded", 3, config={"panel": [PANEL[0], PANEL[1] | {"system_prompt": "x"}]}),
        now,
    )

    assert compatible(selection) == ["reordered", "now"]
    assert set(reasons(selection)) == {"shorter", "reworded"}


def test_a_judge_is_the_same_judge_however_its_fields_were_written_down():
    backwards = [dict(reversed(judge.items())) for judge in PANEL]

    selection = select(
        evaluation("before", 1, config={"panel": backwards}),
        evaluation("now", 2, config={"panel": PANEL}),
    )

    assert compatible(selection) == ["before", "now"]


@pytest.mark.parametrize(
    "config",
    [
        {"rubric": ""},
        {"panel": []},
        {"panel": None},
        {"grader": GRADER | {"system_prompt": ""}},
        {"grader": {"model_id": "judge", "system_prompt": None}},
    ],
    ids=["empty-rubric", "no-judges", "no-panel", "empty-prompt", "provider-not-recorded"],
)
def test_what_the_judge_reads_the_same_is_the_same_rubric(config):
    same = evaluation("same", 1, config=config)

    selection = select(same, evaluation("now", 2))

    assert compatible(selection) == ["same", "now"]
    assert select(same)["source"]["rubric_fingerprint"] == selection["source"]["rubric_fingerprint"]


def test_a_different_bar_is_a_different_test():
    selection = select(
        evaluation("before", 1, suite={"pass_threshold": 0.85}), evaluation("now", 2)
    )

    (left_out,) = selection["exclusions"]
    assert left_out["reason"] == "incompatible_threshold"
    assert left_out["message"] == ("Its cases pass at 0.85; the newest evaluation's pass at 0.7.")
    assert left_out["detail"]["pass_threshold"] == 0.85
    assert left_out["detail"]["expected"] == 0.7


def test_a_whole_number_is_the_same_bar_however_it_was_written():
    one = evaluation("one", 1, suite={"pass_threshold": 1})

    assert compatible(select(one, evaluation("now", 2, suite={"pass_threshold": 1.0}))) == [
        "one",
        "now",
    ]


@pytest.mark.parametrize(
    "different",
    [
        {"suite": {"run_config": {"model_id": "m2", "provider": "openai", "system_prompt": "P"}}},
        {"suite": {"run_config": {"model_id": "m", "provider": "bedrock", "system_prompt": "Q"}}},
        {"suite": {"repeats": 5}},
        {"suite": {"tags": ["holdout"], "min_pass_rate": 0.5, "holdout": ["a"]}},
        {"suite": {"format_version": 7}},
        {"config": {"tags": ["nightly", "holdout"]}},
        {"config": {"schema_version": 2}},
        {"arm": "another"},
    ],
    ids=["model", "system-prompt", "repeats", "suite-labels", "format", "tags", "schema", "arm"],
)
def test_what_an_optimization_varies_does_not_make_history_incompatible(different):
    assert compatible(select(evaluation("before", 1, **different), evaluation("now", 2))) == [
        "before",
        "now",
    ]


# --------------------------------------------------------------------------- #
# What is left out, and why
# --------------------------------------------------------------------------- #


def test_every_evaluation_is_either_compatible_or_left_out_with_a_reason():
    history = [
        evaluation("other-kind", 5, kind="determinism"),
        evaluation("other-suite", 5, suite={"name": "billing"}),
        evaluation("unnamed", 5, suite={"name": None}),
        evaluation("too-old", 1),
        evaluation("running", 5, status="running", result=None),
        evaluation("no-result", 5, result=None),
        evaluation("no-cases", 5, cases=[]),
        evaluation("other-cases", 5, cases=[case("z")]),
        evaluation("other-rubric", 5, config={"rubric": "strict"}),
        evaluation("other-bar", 5, suite={"pass_threshold": 0.5}),
        evaluation("theirs", 5, config={"user": "someone-else"}),
        evaluation("fine", 6),
    ]

    selection = select(*history, since=day(2), viewer_user="me")

    said = {entry["evaluation_id"]: entry["message"] for entry in selection["exclusions"]}
    detail = {entry["evaluation_id"]: entry.get("detail") for entry in selection["exclusions"]}
    assert said["other-kind"] == "It is a determinism evaluation, not a suite."
    assert detail["other-kind"]["kind"] == "determinism"
    assert said["other-suite"] == "It ran the suite 'billing'."
    assert detail["other-suite"]["suite_name"] == "billing"
    assert said["unnamed"] == "It ran a suite with no name."
    assert said["too-old"] == "It ran outside the window."
    assert said["running"] == "It did not complete (status: running)."
    assert said["no-result"] == "It completed without a result."
    assert detail["no-result"]["status"] == "completed"
    assert compatible(selection) == ["fine"]
    assert reasons(selection) == {
        "other-kind": "not_suite",
        "other-suite": "different_suite",
        "unnamed": "different_suite",
        "too-old": "outside_window",
        "running": "incomplete",
        "no-result": "incomplete",
        "no-cases": "malformed",
        "other-cases": "incompatible_case_definition",
        "other-rubric": "incompatible_rubric",
        "other-bar": "incompatible_threshold",
        None: "restricted",
    }
    assert all(entry["message"] for entry in selection["exclusions"])
    assert len(selection["exclusions"]) + 1 == len(history)


def test_the_first_reason_that_holds_is_the_one_given():
    """Everything is wrong with it; putting each thing right uncovers the next."""
    wrong = evaluation(
        "e",
        1,
        kind="grade",
        status="running",
        result=None,
        cases=[],
        suite={"name": "billing", "pass_threshold": 0.5},
        config={"user": "someone-else", "rubric": "strict"},
    )
    now = evaluation("now", 9)

    def reason() -> str:
        return select(wrong, now, since=day(2), viewer_user="me")["exclusions"][0]["reason"]

    seen = [reason()]
    for fix in (
        lambda: wrong["config"].pop("user"),
        lambda: wrong.update(kind="suite"),
        lambda: wrong["config"]["suite"].update(name=SUITE),
        lambda: wrong.update(ts=day(3)),
        lambda: wrong.update(status="completed"),
        lambda: wrong.update(result={"cases": []}),
        lambda: wrong["config"]["suite"].update(cases=[case("z")]),
        lambda: wrong["config"]["suite"].update(cases=[case("a"), case("b")]),
        lambda: wrong["config"].update(rubric=None),
    ):
        fix()
        seen.append(reason())

    assert seen == [
        "restricted",
        "not_suite",
        "different_suite",
        "outside_window",
        "incomplete",
        "incomplete",
        "malformed",
        "incompatible_case_definition",
        "incompatible_rubric",
        "incompatible_threshold",
    ]


UNREADABLE_CASES = "The cases in its suite cannot be read."
NO_ID = "A case in its suite has no id."
NO_BAR = "Its pass threshold is not a number."


@pytest.mark.parametrize(
    ("broken", "why"),
    [
        ({"cases": []}, "Its suite has no cases."),
        ({"suite": {"cases": None}}, UNREADABLE_CASES),
        ({"suite": {"cases": "a, b"}}, UNREADABLE_CASES),
        ({"cases": ["a", "b"]}, NO_ID),
        ({"cases": [case("a"), {"input": "no id"}]}, NO_ID),
        ({"cases": [case("a"), case("")]}, NO_ID),
        ({"cases": [case("a"), case("  ")]}, NO_ID),
        ({"cases": [case("a"), case("b") | {"id": 7}]}, NO_ID),
        ({"cases": [case("a"), case("a")]}, "Two cases in its suite have the id 'a'."),
        (
            {"results": [came_out("a"), came_out("a", "failed")]},
            "Two cases in its result have the id 'a'.",
        ),
        ({"results": [came_out("a"), {"status": "passed"}]}, "A case in its result has no id."),
        ({"results": ["passed"]}, "A case in its result has no id."),
        ({"result": {"cases": {"a": "passed"}}}, "The cases in its result cannot be read."),
        ({"result": "passed"}, "Its result cannot be read."),
        ({"suite": {"pass_threshold": None}}, NO_BAR),
        ({"suite": {"pass_threshold": "0.7"}}, NO_BAR),
        ({"suite": {"pass_threshold": True}}, NO_BAR),
        ({"suite": {"pass_threshold": float("nan")}}, NO_BAR),
        ({"ts": "last tuesday"}, "Its time cannot be read."),
        ({"ts": None}, "Its time cannot be read."),
    ],
)
def test_an_evaluation_that_cannot_be_read_is_malformed(broken, why):
    selection = select(evaluation("broken", 2, **broken), evaluation("fine", 1))

    assert compatible(selection) == ["fine"]
    (left_out,) = selection["exclusions"]
    assert (left_out["evaluation_id"], left_out["reason"]) == ("broken", "malformed")
    assert left_out["message"] == why
    json.dumps(selection)


def test_what_is_left_out_comes_oldest_first_and_the_undated_after_the_dated():
    def left_out(evaluation_id: str, ran: Any) -> dict[str, Any]:
        return evaluation(evaluation_id, status="error", ts=ran)

    history = [
        left_out("later", day(5)),
        left_out("tied-b", day(3)),
        left_out("tied-a", day(3)),
        evaluation("undated-b", ts=None),
        evaluation("undated-a", ts="last tuesday"),
        evaluation("theirs", 1, config={"user": "them"}),
        left_out("earlier", "2026-08-01T00:00:00Z"),
    ]
    expected = ["earlier", "tied-a", "tied-b", "later", "undated-a", "undated-b", None]

    for order in (history, history[::-1]):
        selection = select(*order, viewer_user="me")
        assert [entry["evaluation_id"] for entry in selection["exclusions"]] == expected


@pytest.mark.parametrize(
    "row",
    [{"config": None}, {"config": "{}"}, {"config": {"suite": None}}, {"config": {}}],
    ids=["none", "text", "no-suite", "empty"],
)
def test_a_row_with_no_readable_suite_does_not_take_the_rest_down_with_it(row):
    selection = select(evaluation("odd", 2) | row, evaluation("fine", 1))

    assert compatible(selection) == ["fine"]
    assert reasons(selection) == {"odd": "different_suite"}


def test_an_exclusion_says_when_it_ran_and_as_which_arm():
    (left_out,) = select(evaluation("e", 4, arm="fallback", status="cancelled"))["exclusions"]

    assert left_out["message"] == "It did not complete (status: cancelled)."
    assert left_out["detail"] == {
        "ts": "2026-08-04T12:00:00+00:00",
        "arm": "fallback",
        "status": "cancelled",
    }


# --------------------------------------------------------------------------- #
# How the cases came out
# --------------------------------------------------------------------------- #


def test_a_failure_an_error_and_a_missing_result_are_three_different_things():
    ids = ["passed", "failed", "never-ran", "not-judged", "no-result"]
    selection = select(
        evaluation(
            "e",
            cases=[case(id_) for id_ in ids],
            results=[
                came_out("passed"),
                came_out("failed", "failed"),
                came_out("never-ran", "error", error={"code": "model_throttled"}, run_ids=[]),
                came_out("not-judged", "judge_error", error={"code": "judge_error"}),
            ],
        )
    )

    (entry,) = selection["compatible"]  # a missing result does not exclude it
    assert {result["id"]: (result["outcome"], result["status"]) for result in entry["cases"]} == {
        "passed": ("passed", "passed"),
        "failed": ("failed", "failed"),
        "never-ran": ("error", "error"),
        "not-judged": ("error", "judge_error"),
        "no-result": ("missing", None),
    }
    assert entry["counts"] == {"passed": 1, "failed": 1, "error": 2, "missing": 1}
    by_id = {result["id"]: result for result in entry["cases"]}
    assert by_id["never-ran"]["error"] == {"code": "model_throttled"}
    # Exactly this: the judge's reasoning, for one, is not copied.
    assert by_id["passed"] == {
        "id": "passed",
        "outcome": "passed",
        "status": "passed",
        "score": 1.0,
        "scores": [1.0],
        "repeats": [{"run_id": "run-passed", "ran": True, "score": 1.0}],
        "run_ids": ["run-passed"],
    }
    assert by_id["no-result"] == {
        "id": "no-result",
        "outcome": "missing",
        "status": None,
        "score": None,
        "scores": [],
        "repeats": [],
        "run_ids": [],
    }


@pytest.mark.parametrize("result", [{}, {"cases": None}, {"cases": []}])
def test_a_result_that_covers_no_case_leaves_every_one_missing(result):
    (entry,) = select(evaluation("e", result=result))["compatible"]

    assert entry["counts"] == {"passed": 0, "failed": 0, "error": 0, "missing": 2}


def test_a_status_this_version_does_not_know_is_no_verdict():
    (entry,) = select(evaluation("e", results=[came_out("a", "skipped"), came_out("b")]))[
        "compatible"
    ]

    assert (entry["cases"][0]["outcome"], entry["cases"][0]["status"]) == ("error", "skipped")


def test_repeats_stay_with_the_evaluation_that_made_them():
    def repeated(evaluation_id: str, ran: int, times: int) -> dict[str, Any]:
        runs = [f"{evaluation_id}-{number}" for number in range(times)]
        repeats = [{"run_id": run, "ran": True, "score": 1.0} for run in runs]
        return evaluation(
            evaluation_id,
            ran,
            arm="base",
            suite={"repeats": times},
            cases=[case("a")],
            results=[came_out("a", repeats=repeats, scores=[1.0] * times, run_ids=runs)],
        )

    selection = select(repeated("first", 1, 2), repeated("second", 2, 3))

    first, second = selection["compatible"]
    assert (first["repeats"], second["repeats"]) == (2, 3)
    assert first["cases"][0]["run_ids"] == ["first-0", "first-1"]
    assert second["cases"][0]["run_ids"] == ["second-0", "second-1", "second-2"]
    assert [repeat["run_id"] for repeat in first["cases"][0]["repeats"]] == ["first-0", "first-1"]
    assert first["cases"][0]["scores"] == [1.0, 1.0]
    assert selection["arms"] == [{"arm": "base", "evaluations": ["first", "second"], "count": 2}]


def test_a_result_from_before_repeats_were_kept_has_none():
    old = came_out("a")
    del old["repeats"]

    (entry,) = select(evaluation("e", cases=[case("a")], results=[old]))["compatible"]

    assert entry["cases"][0]["repeats"] == []
    assert entry["cases"][0]["run_ids"] == ["run-a"]


def test_an_entry_carries_the_evaluation_it_came_from():
    (entry,) = select(evaluation("e", 3, arm="base", suite={"repeats": 4}))["compatible"]

    assert {key: value for key, value in entry.items() if key not in ("cases", "counts")} == {
        "evaluation_id": "e",
        "ts": "2026-08-03T12:00:00+00:00",
        "arm": "base",
        "status": "completed",
        "repeats": 4,
    }


# --------------------------------------------------------------------------- #
# The window
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("since", "until"),
    [
        (day(2), day(4)),
        ("2026-08-02T12:00:00+00:00", "2026-08-04T12:00:00+00:00"),
        ("2026-08-02T12:00:00Z", "2026-08-04T12:00:00.000Z"),
        ("2026-08-02T12:00:00", "2026-08-04T12:00:00"),  # no offset is UTC
        (datetime(2026, 8, 2, 12), datetime(2026, 8, 4, 12)),
        ("2026-08-02T07:00:00-05:00", day(4).astimezone(timezone(timedelta(hours=9)))),
    ],
    ids=["datetimes", "iso", "zulu", "naive-text", "naive-datetimes", "offsets"],
)
def test_the_window_includes_both_of_its_ends(since, until):
    history = [evaluation(f"d{number}", number) for number in range(1, 6)]

    selection = select(*history, since=since, until=until)

    assert compatible(selection) == ["d2", "d3", "d4"]
    assert reasons(selection) == {"d1": "outside_window", "d5": "outside_window"}
    given = [datetime.fromisoformat(selection["window"][end]) for end in ("since", "until")]
    assert given == [day(2), day(4)]


def test_either_end_of_the_window_can_be_left_open():
    history = [evaluation(f"d{number}", number) for number in range(1, 4)]

    assert compatible(select(*history, since=day(2))) == ["d2", "d3"]
    assert compatible(select(*history, until=day(2))) == ["d1", "d2"]


def test_a_date_with_no_time_is_the_whole_of_that_day():
    history = [evaluation("morning", day(2, 0)), evaluation("night", day(3, 23))]

    selection = select(*history, since="2026-08-02", until="2026-08-03")

    assert compatible(selection) == ["morning", "night"]
    assert reasons(select(*history, until="2026-08-02")) == {"night": "outside_window"}


@pytest.mark.parametrize("stored", ["2026-08-02T12:00:00", datetime(2026, 8, 2, 12)])
def test_a_stored_time_with_no_offset_is_utc(stored):
    """SQLite hands times back without one."""
    selection = select(evaluation("e", stored), since=day(2), until=day(2))

    assert compatible(selection) == ["e"]


def test_a_stored_datetime_comes_back_with_its_offset_and_text_as_it_was():
    selection = select(
        evaluation("a", datetime(2026, 8, 1, 12)), evaluation("b", "2026-08-02T12:00:00Z")
    )

    assert [entry["ts"] for entry in selection["compatible"]] == [
        "2026-08-01T12:00:00+00:00",
        "2026-08-02T12:00:00Z",
    ]


def test_a_window_that_ends_before_it_starts_is_refused():
    error = refused(since=day(3), until=day(2))

    assert error.code == "optimize_window_inverted"
    assert error.status_code == 400
    assert error.message == "The window ends before it starts"
    assert error.detail == {
        "since": "2026-08-03T12:00:00+00:00",
        "until": "2026-08-02T12:00:00+00:00",
    }
    assert select(since=day(3), until=day(3))["compatible"] == []


@pytest.mark.parametrize("end", ["since", "until"])
@pytest.mark.parametrize("value", ["yesterday", "", 20260801])
def test_a_window_that_cannot_be_read_is_refused(end, value):
    error = refused(**{end: value})

    assert error.code == "optimize_window_invalid"
    assert f"`{end}`" in error.message
    assert error.detail == {end: str(value)}


# --------------------------------------------------------------------------- #
# Arms, and pairing two of them
# --------------------------------------------------------------------------- #


def test_every_compatible_arm_is_listed_in_the_order_they_first_ran():
    selection = select(
        evaluation("e1", 1, arm="reference"),
        evaluation("e2", 2, arm="candidate"),
        evaluation("e3", 3),
        evaluation("e4", 4, arm="reference"),
        evaluation("e5", 4, arm="left-out", status="error"),
    )

    assert selection["arms"] == [
        {"arm": "reference", "evaluations": ["e1", "e4"], "count": 2},
        {"arm": "candidate", "evaluations": ["e2"], "count": 1},
        {"arm": None, "evaluations": ["e3"], "count": 1},
    ]
    assert "paired" not in selection


def test_two_arms_are_paired_case_by_case():
    base = evaluation("e1", 1, arm="base", results=[came_out("a"), came_out("b", "failed")])
    new = evaluation("e2", 2, arm="new", results=[came_out("a", "failed"), came_out("b")])
    other = evaluation("e3", 3, arm="other")

    selection = select(base, new, other, reference_arm="base", candidate_arm="new")

    paired = selection["paired"]
    assert (paired["reference_arm"], paired["candidate_arm"]) == ("base", "new")
    assert (paired["reference_evaluations"], paired["candidate_evaluations"]) == (["e1"], ["e2"])
    assert paired["paired_cases"] == 2
    first = paired["cases"][0]
    assert first["id"] == "a" and first["paired"] is True
    # Each side is the evaluation's own line for the case, saying whose it is.
    assert first["reference"] == [{"evaluation_id": "e1", **selection["compatible"][0]["cases"][0]}]
    assert first["candidate"][0]["outcome"] == "failed"
    # The arm nobody chose is left out of the pairing and nothing else.
    assert compatible(selection) == ["e1", "e2", "e3"]
    assert [arm["arm"] for arm in selection["arms"]] == ["base", "new", "other"]


@pytest.mark.parametrize(
    "undecided",
    [[came_out("a", "error")], [came_out("a", "judge_error")], []],
    ids=["error", "not-judged", "missing"],
)
@pytest.mark.parametrize("side", ["base", "new"])
def test_a_case_is_paired_only_when_both_sides_decided_it(undecided, side):
    history = [
        evaluation(arm, ran, arm=arm, results=[*undecided, came_out("b")] if arm == side else None)
        for ran, arm in enumerate(("base", "new"), start=1)
    ]

    paired = select(*history, reference_arm="base", candidate_arm="new")["paired"]

    assert {entry["id"]: entry["paired"] for entry in paired["cases"]} == {"a": False, "b": True}
    assert paired["paired_cases"] == 1


def test_nothing_is_paired_while_an_arm_has_more_than_one_evaluation():
    history = [
        evaluation("base-1", 1, arm="base"),
        evaluation("base-2", 2, arm="base", results=[came_out("a", "failed"), came_out("b")]),
        evaluation("new-1", 3, arm="new"),
    ]
    arms = {"reference_arm": "base", "candidate_arm": "new"}

    paired = select(*history, **arms)["paired"]

    assert paired["paired_cases"] == 0
    assert not any(entry["paired"] for entry in paired["cases"])
    # Both results are there to be read, each under its own evaluation.
    assert [(r["evaluation_id"], r["outcome"]) for r in paired["cases"][0]["reference"]] == [
        ("base-1", "passed"),
        ("base-2", "failed"),
    ]
    # A window that holds one of each settles which was meant.
    assert select(*history, since=day(2), **arms)["paired"]["paired_cases"] == 2


def test_the_arms_can_be_paired_either_way_round():
    history = [evaluation("e1", 1, arm="base"), evaluation("e2", 2, arm="new")]

    paired = select(*history, reference_arm="new", candidate_arm="base")["paired"]

    assert (paired["reference_evaluations"], paired["candidate_evaluations"]) == (["e2"], ["e1"])


@pytest.mark.parametrize("chosen", [{"reference_arm": "base"}, {"candidate_arm": "base"}])
def test_one_arm_without_the_other_is_refused(chosen):
    error = refused(evaluation("e", arm="base"), **chosen)

    assert error.code == "optimize_arm_selection_incomplete"
    assert error.detail == {"reference_arm": None, "candidate_arm": None} | chosen


def test_an_arm_cannot_be_paired_with_itself():
    error = refused(evaluation("e", arm="base"), reference_arm="base", candidate_arm="base")

    assert error.code == "optimize_same_arm"
    assert error.detail == {"arm": "base"}


def test_an_arm_with_nothing_compatible_cannot_be_paired():
    history = [
        evaluation("e1", 1, arm="stale", cases=[case("z")]),
        evaluation("e2", 2, arm="base"),
        evaluation("e3", 3),
    ]

    error = refused(*history, reference_arm="base", candidate_arm="stale")

    assert error.code == "optimize_unknown_arm"
    assert error.detail == {"unknown": ["stale"], "arms": ["base"]}
    assert "'stale'" in error.message
    assert refused(reference_arm="a", candidate_arm="b").detail == {
        "unknown": ["a", "b"],
        "arms": [],
    }


# --------------------------------------------------------------------------- #
# Other users' evaluations
# --------------------------------------------------------------------------- #


def test_nothing_is_said_of_another_users_evaluation_but_that_there_is_one():
    theirs = evaluation(
        "their-evaluation",
        5,
        arm="their-arm",
        cases=[case("their-case")],
        results=[came_out("their-case", "failed", reasoning="their-reasoning")],
        config={"user": "them", "user_email": "them@example.com"},
    )

    selection = select(evaluation("mine", 1, config={"user": "me"}), theirs, viewer_user="me")

    assert selection["exclusions"] == [
        {
            "evaluation_id": None,
            "reason": "restricted",
            "message": "It belongs to another user.",
        }
    ]
    assert compatible(selection) == ["mine"]
    assert "them" not in json.dumps(selection) and "their" not in json.dumps(selection)


def test_each_of_another_users_evaluations_is_counted_whatever_else_is_true_of_it():
    theirs = [
        evaluation("t1", 1, config={"user": "them"}, kind="determinism"),
        evaluation("t2", 2, config={"user": "them"}, suite={"name": "other"}),
        evaluation("t3", 3, config={"user": "them"}, status="running"),
    ]

    selection = select(*theirs, viewer_user="me")

    assert [entry["reason"] for entry in selection["exclusions"]] == ["restricted"] * 3
    assert selection["source"] is None


def test_where_another_users_evaluation_stood_in_time_is_not_given_away():
    history = [
        evaluation("before", 1, status="error"),
        evaluation("theirs", 2, config={"user": "them"}),
        evaluation("after", 3, status="error"),
    ]

    ids = [entry["evaluation_id"] for entry in select(*history, viewer_user="me")["exclusions"]]

    assert ids == ["before", "after", None]


def test_an_arm_only_another_user_ran_is_as_good_as_unknown():
    history = [
        evaluation("mine", 1, arm="base"),
        evaluation("theirs", 2, arm="secret", config={"user": "them"}),
    ]

    error = refused(*history, reference_arm="base", candidate_arm="secret", viewer_user="me")

    assert error.code == "optimize_unknown_arm"
    assert error.detail["arms"] == ["base"]


def test_a_viewer_sees_their_own_evaluations_and_ones_recorded_for_nobody():
    history = [evaluation("mine", 1, config={"user": "me"}), evaluation("nobodys", 2)]

    assert compatible(select(*history, viewer_user="me")) == ["mine", "nobodys"]


def test_with_no_viewer_nothing_is_restricted():
    history = [evaluation("e1", 1, config={"user": "me"}), evaluation("e2", 2)]
    history.append(evaluation("e3", 3, config={"user": "them"}))

    assert compatible(select(*history)) == ["e1", "e2", "e3"]


# --------------------------------------------------------------------------- #
# A pure function of the history
# --------------------------------------------------------------------------- #


def test_the_selection_is_json_and_the_history_is_left_as_it_was():
    history = [
        evaluation("e1", 1, arm="base"),
        evaluation("e2", datetime(2026, 8, 2), arm="new", results=[]),
        evaluation("e3", 3, cases=[case("z")]),
        evaluation("e4", 2, status="running"),
    ]
    before = copy.deepcopy(history)

    selection = select(
        *history, until=datetime(2026, 8, 2, 23), reference_arm="base", candidate_arm="new"
    )

    assert json.loads(json.dumps(selection)) == selection
    assert history == before


def test_the_history_can_be_read_as_it_comes():
    rows = (evaluation(f"e{number}", number) for number in range(1, 4))

    selection = select_compatible_history(rows, suite_name=SUITE)

    assert compatible(selection) == ["e1", "e2", "e3"]


# --------------------------------------------------------------------------- #
# The suites there are to choose from
# --------------------------------------------------------------------------- #


def test_the_suites_in_a_history_are_listed_with_the_one_run_last_first():
    history = [
        evaluation("s1", 1),
        evaluation("b1", 9, suite={"name": "billing"}),
        evaluation("s2", datetime(2026, 8, 5), status="running"),
        evaluation("s3", "2026-08-03T12:00:00Z"),
    ]

    assert evaluated_suites(history) == [
        {
            "name": "billing",
            "evaluations": 1,
            "first_ts": "2026-08-09T12:00:00+00:00",
            "last_ts": "2026-08-09T12:00:00+00:00",
        },
        {
            "name": SUITE,
            "evaluations": 3,
            "first_ts": "2026-08-01T12:00:00+00:00",
            "last_ts": "2026-08-05T00:00:00+00:00",
        },
    ]


def test_a_suite_that_could_not_be_selected_is_not_offered():
    history = [
        evaluation("unnamed", suite={"name": None}),
        evaluation("blank", suite={"name": ""}),
        evaluation("not-a-suite", kind="determinism"),
        evaluation("undated", ts=None),
        evaluation("unreadable") | {"config": None},
        evaluation("theirs", suite={"name": "secret"}, config={"user": "them"}),
    ]

    assert evaluated_suites(history, viewer_user="me") == []
    assert [suite["name"] for suite in evaluated_suites(history)] == ["secret"]
