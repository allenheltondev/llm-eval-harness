"""A suite's compatible history: what matches, what is left out and why, and pairing.

Every rule is pinned on hand-built stored evaluations. That real ones have this shape is
``tests/test_optimize_api.py``'s to show: it runs suites through the engine.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from nimbus.evals.optimize import (
    OUTCOMES,
    OptimizeError,
    read_window,
    select_compatible_history,
    stored_suites,
)

SUITE = "support"
CASES = [
    {"id": "refund", "input": "Can I return these?", "expected": "Store credit", "criteria": None},
    {"id": "hours", "input": "When do you open?", "expected": None, "criteria": "Says 10am"},
]


def day(number: int, hour: int = 12) -> str:
    return datetime(2026, 8, number, hour, tzinfo=UTC).isoformat()


def result_case(case_id: str, status: str = "passed", **fields: Any) -> dict[str, Any]:
    score = {"passed": 1.0, "failed": 0.2}.get(status)
    return {
        "id": case_id,
        "status": status,
        "score": score,
        "scores": [score],
        "repeats": [{"run_id": f"run-{case_id}", "ran": True, "score": score}],
        "run_ids": [f"run-{case_id}"],
        "error": None,
        **fields,
    }


def evaluation(
    evaluation_id: str,
    *,
    ts: Any = None,
    arm: str | None = "primary",
    statuses: dict[str, str] | None = None,
    suite: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """A completed evaluation of ``CASES``; ``suite``/``config``/``fields`` override it."""
    statuses = statuses if statuses is not None else {"refund": "passed", "hours": "passed"}
    return {
        "id": evaluation_id,
        "ts": ts or day(10),
        "kind": "suite",
        "status": "completed",
        "config": {
            "suite": {
                "name": SUITE,
                "cases": copy.deepcopy(CASES),
                "repeats": 1,
                "pass_threshold": 0.7,
                "run_config": {"model_id": "m", "provider": "bedrock", "system_prompt": "Be kind"},
                **(suite or {}),
            },
            "rubric": "Grade strictly",
            "grader": {"provider": "bedrock", "model_id": "judge", "system_prompt": None},
            **({"arm": {"name": arm}} if arm else {}),
            **(config or {}),
        },
        "result": {"cases": [result_case(case, status) for case, status in statuses.items()]},
        **fields,
    }


def select(*evaluations: Any, **options: Any) -> dict[str, Any]:
    return select_compatible_history(evaluations, **{"suite_name": SUITE, **options})


def ids(selection: dict[str, Any]) -> list[str]:
    return [entry["evaluation_id"] for entry in selection["compatible"]]


def reasons(selection: dict[str, Any]) -> dict[str | None, str]:
    return {entry["evaluation_id"]: entry["reason"] for entry in selection["exclusions"]}


def changed_cases(**change: Any) -> dict[str, Any]:
    """The suite with its first case changed."""
    return {"cases": [{**CASES[0], **change}, CASES[1]]}


# --------------------------------------------------------------------------- #
# The canonical evaluation
# --------------------------------------------------------------------------- #


def test_one_evaluation_is_its_own_compatible_history():
    selection = select(evaluation("e1", statuses={"refund": "passed", "hours": "failed"}))

    source = selection["source"]
    assert {key: source[key] for key in source if "fingerprint" not in key} == {
        "suite_name": SUITE,
        "case_ids": ["refund", "hours"],
        "pass_threshold": 0.7,
        "canonical_evaluation_id": "e1",
    }
    assert source["definition_fingerprint"] and source["rubric_fingerprint"]
    assert selection["window"] == {"since": None, "until": None}
    assert selection["exclusions"] == []
    assert "paired" not in selection
    assert selection["arms"] == [{"arm": "primary", "evaluations": ["e1"], "count": 1}]
    (entry,) = selection["compatible"]
    assert entry == {
        "evaluation_id": "e1",
        "ts": day(10),
        "arm": "primary",
        "status": "completed",
        "repeats": 1,
        "cases": [
            {
                "id": "refund",
                "outcome": "passed",
                "status": "passed",
                "score": 1.0,
                "scores": [1.0],
                "repeats": [{"run_id": "run-refund", "ran": True, "score": 1.0}],
                "run_ids": ["run-refund"],
            },
            {
                "id": "hours",
                "outcome": "failed",
                "status": "failed",
                "score": 0.2,
                "scores": [0.2],
                "repeats": [{"run_id": "run-hours", "ran": True, "score": 0.2}],
                "run_ids": ["run-hours"],
            },
        ],
        "counts": {"passed": 1, "failed": 1, "error": 0, "missing": 0},
    }


def test_no_history_is_an_empty_preview_not_an_error():
    assert select() == {
        "source": None,
        "window": {"since": None, "until": None},
        "compatible": [],
        "exclusions": [],
        "arms": [],
    }


def test_the_latest_evaluation_decides_and_history_reads_oldest_first():
    """Given out of order: the newest cases win, and an older version is what is left out."""
    selection = select(
        evaluation("new", ts=day(20)),
        evaluation("old-version", ts=day(1), suite=changed_cases(input="Old wording")),
        evaluation("older", ts=day(5)),
    )

    assert selection["source"]["canonical_evaluation_id"] == "new"
    assert ids(selection) == ["older", "new"]
    assert reasons(selection) == {"old-version": "incompatible_case_definition"}


def test_latest_means_the_instant_not_the_text():
    """11:00 at +02:00 is before 10:00 UTC, though it sorts after it as text."""
    selection = select(
        evaluation("utc", ts="2026-08-10T10:00:00+00:00"),
        evaluation("paris", ts="2026-08-10T11:00:00+02:00"),
    )

    assert ids(selection) == ["paris", "utc"]
    assert selection["source"]["canonical_evaluation_id"] == "utc"


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_evaluations_at_the_same_instant_are_settled_by_id(order):
    selection = select(*(evaluation(evaluation_id) for evaluation_id in order))

    assert ids(selection) == ["a", "b"]
    assert selection["source"]["canonical_evaluation_id"] == "b"


@pytest.mark.parametrize(
    "newer",
    [
        evaluation("newer", ts=day(20), suite=changed_cases(input="?"), status="running"),
        evaluation("newer", ts=day(20), suite=changed_cases(input="?"), result=None),
        evaluation("newer", ts=day(20), suite={**changed_cases(input="?"), "pass_threshold": None}),
        evaluation("newer", ts=day(20), suite=changed_cases(input="?"), config={"user": "other"}),
        evaluation("newer", ts=day(29), suite=changed_cases(input="?")),
    ],
    ids=["running", "no-result", "malformed", "restricted", "outside-window"],
)
def test_an_evaluation_left_out_never_decides_what_matches(newer):
    selection = select(evaluation("e1"), newer, viewer_user="me", until=day(25))

    assert ids(selection) == ["e1"]
    assert selection["source"]["canonical_evaluation_id"] == "e1"


# --------------------------------------------------------------------------- #
# What has to match, and what does not
# --------------------------------------------------------------------------- #


def test_reordered_cases_are_the_same_suite_and_read_in_the_canonical_order():
    selection = select(
        evaluation("e1", ts=day(1), statuses={"refund": "failed", "hours": "passed"}),
        evaluation("e2", ts=day(2), suite={"cases": CASES[::-1]}),
    )

    assert ids(selection) == ["e1", "e2"]
    assert selection["source"]["case_ids"] == ["hours", "refund"]
    older = selection["compatible"][0]["cases"]
    assert [(case["id"], case["outcome"]) for case in older] == [
        ("hours", "passed"),
        ("refund", "failed"),
    ]


def test_the_definition_fingerprint_follows_what_was_asked_not_its_order_or_category():
    def fingerprint(cases: list[dict[str, Any]]) -> str:
        return select(evaluation("e", suite={"cases": cases}))["source"]["definition_fingerprint"]

    labelled = [{**case, "category": "writing"} for case in CASES]
    rewritten = [dict(reversed(case.items())) for case in CASES]

    assert fingerprint(CASES) == fingerprint(CASES[::-1])
    assert fingerprint(CASES) == fingerprint(labelled) == fingerprint(rewritten)
    assert fingerprint(CASES) != fingerprint([{**CASES[0], "input": "Other"}, CASES[1]])
    assert fingerprint(CASES) != fingerprint(CASES[:1])


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("input", "Can I return THESE?"),
        ("expected", "A refund"),
        ("expected", None),
        ("criteria", "Mentions 30 days"),
        ("assert", [{"type": "contains", "value": "credit", "case_sensitive": True}]),
        ("judge", False),
        ("critical", True),
        ("added_by_a_later_version", {"weight": 2}),
    ],
)
def test_a_changed_case_is_a_different_question(field, value):
    selection = select(
        evaluation("changed", ts=day(1), suite=changed_cases(**{field: value})),
        evaluation("latest", ts=day(2)),
    )

    assert ids(selection) == ["latest"]
    (exclusion,) = selection["exclusions"]
    assert exclusion["reason"] == "incompatible_case_definition"
    assert exclusion["detail"] == {"changed": {"refund": [field]}, "missing": [], "extra": []}
    assert f"changed refund ({field})" in exclusion["message"]


def test_the_case_ids_have_to_be_exactly_the_same():
    extra = {"id": "late", "input": "Is it too late?"}
    selection = select(
        evaluation("fewer", ts=day(1), suite={"cases": CASES[:1]}),
        evaluation("more", ts=day(2), suite={"cases": [*CASES, extra]}),
        evaluation("latest", ts=day(3)),
    )

    assert ids(selection) == ["latest"]
    details = {entry["evaluation_id"]: entry["detail"] for entry in selection["exclusions"]}
    assert details == {
        "fewer": {"changed": {}, "missing": ["hours"], "extra": []},
        "more": {"changed": {}, "missing": [], "extra": ["late"]},
    }


def test_a_long_list_of_changes_is_cut_short_in_the_message_and_whole_in_the_detail():
    cases = [{"id": f"c{n}", "input": "q"} for n in range(8)]
    selection = select(
        evaluation("old", ts=day(1), suite={"cases": [{**c, "input": "?"} for c in cases]}),
        evaluation("latest", ts=day(2), suite={"cases": cases}),
    )

    (exclusion,) = selection["exclusions"]
    assert exclusion["message"].endswith("c4 (input) and 3 more")
    assert list(exclusion["detail"]["changed"]) == [f"c{n}" for n in range(8)]


@pytest.mark.parametrize(
    "older",
    [
        evaluation("older", ts=day(1), suite={"run_config": {"model_id": "other"}}),
        evaluation(
            "older", ts=day(1), suite={"run_config": {"model_id": "m", "system_prompt": "Be curt"}}
        ),
        evaluation("older", ts=day(1), suite={"repeats": 5}),
        evaluation("older", ts=day(1), suite=changed_cases(category="writing")),
        evaluation("older", ts=day(1), suite={"tags": ["nightly"], "holdout": ["refund"]}),
        evaluation("older", ts=day(1), config={"tags": ["nightly", "holdout"], "n": 40}),
        evaluation("older", ts=day(1), config={"schema_version": 1}),
        evaluation("older", ts=day(1), suite={"format_version": 9}),
        evaluation("older", ts=day(1), arm="fallback"),
    ],
    ids=[
        "model",
        "system-prompt",
        "repeats",
        "category",
        "suite-labels",
        "tags",
        "schema-version",
        "format-version",
        "arm",
    ],
)
def test_what_an_arm_varies_and_what_only_labels_do_not_matter(older):
    selection = select(older, evaluation("latest", ts=day(2), config={"schema_version": 2}))

    assert ids(selection) == ["older", "latest"]


@pytest.mark.parametrize(
    ("config", "differs"),
    [
        ({"rubric": "Grade kindly"}, "rubric"),
        ({"rubric": None}, "rubric"),
        ({"grader": {"provider": "openai", "model_id": "judge"}}, "grader.provider"),
        ({"grader": {"provider": "bedrock", "model_id": "other"}}, "grader.model_id"),
        (
            {"grader": {"provider": "bedrock", "model_id": "judge", "system_prompt": "Be harsh"}},
            "grader.system_prompt",
        ),
        ({"panel": [{"provider": "openai", "model_id": "gpt"}]}, "panel"),
    ],
)
def test_a_different_rubric_or_judge_does_not_mix(config, differs):
    selection = select(
        evaluation("other", ts=day(1), config=config), evaluation("latest", ts=day(2))
    )

    (exclusion,) = selection["exclusions"]
    assert (exclusion["evaluation_id"], exclusion["reason"]) == ("other", "incompatible_rubric")
    assert exclusion["detail"] == {"differs": [differs]}
    assert differs in exclusion["message"]


def test_the_rubric_fingerprint_is_the_rubrics_and_the_judges():
    def fingerprint(**config: Any) -> str:
        return select(evaluation("e", config=config))["source"]["rubric_fingerprint"]

    assert fingerprint() == fingerprint(tags=["x"])
    assert len({fingerprint(), fingerprint(rubric="Other"), fingerprint(panel=[{"a": 1}])}) == 3


def test_a_judge_stored_without_a_provider_ran_on_the_default_and_blank_means_built_in():
    """The same judge, written the way older rows and blank form fields leave it."""
    selection = select(
        evaluation(
            "older",
            ts=day(1),
            config={"rubric": "", "grader": {"model_id": "judge", "system_prompt": ""}},
        ),
        evaluation("latest", ts=day(2), config={"rubric": None, "panel": []}),
    )

    assert ids(selection) == ["older", "latest"]


def test_a_different_pass_threshold_does_not_mix():
    selection = select(
        evaluation("lenient", ts=day(1), suite={"pass_threshold": 0.5}),
        evaluation("latest", ts=day(2)),
    )

    (exclusion,) = selection["exclusions"]
    assert exclusion["reason"] == "incompatible_threshold"
    assert exclusion["detail"] == {"pass_threshold": 0.5, "canonical_pass_threshold": 0.7}


def test_a_threshold_is_compared_as_a_number():
    selection = select(
        evaluation("int", ts=day(1), suite={"pass_threshold": 1}),
        evaluation("float", ts=day(2), suite={"pass_threshold": 1.0}),
    )

    assert ids(selection) == ["int", "float"]


def test_the_first_thing_that_does_not_match_is_the_reason():
    """Cases, then rubric, then threshold: one evaluation gives one reason."""
    everything = {
        "suite": {**changed_cases(input="?"), "pass_threshold": 0.1},
        "config": {"rubric": "Other"},
    }
    latest = evaluation("latest", ts=day(2))

    selection = select(evaluation("e", ts=day(1), **everything), latest)
    assert reasons(selection) == {"e": "incompatible_case_definition"}
    everything["suite"] = {"pass_threshold": 0.1}
    selection = select(evaluation("e", ts=day(1), **everything), latest)
    assert reasons(selection) == {"e": "incompatible_rubric"}


# --------------------------------------------------------------------------- #
# The window
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("as_given", [str, datetime.fromisoformat], ids=["text", "datetime"])
def test_the_window_includes_both_its_ends(as_given):
    dates = {f"d{number}": day(number) for number in range(1, 6)}
    selection = select(
        *(evaluation(name, ts=as_given(ts)) for name, ts in dates.items()),
        since=as_given(day(2)),
        until=as_given(day(4)),
    )

    assert ids(selection) == ["d2", "d3", "d4"]
    assert reasons(selection) == {"d1": "outside_window", "d5": "outside_window"}
    messages = [entry["message"] for entry in selection["exclusions"]]
    assert messages == ["It ran before the window", "It ran after the window"]
    assert selection["window"] == {"since": day(2), "until": day(4)}
    assert [entry["ts"] for entry in selection["compatible"]] == [day(2), day(3), day(4)]


def test_a_time_without_an_offset_is_utc():
    """The history file stores UTC and reads it back without saying so."""
    selection = select(
        evaluation("naive", ts=datetime(2026, 8, 10, 12)),
        since=datetime(2026, 8, 10, 14, tzinfo=timezone(timedelta(hours=2))),
        until="2026-08-10T12:00:00",
    )

    assert ids(selection) == ["naive"]
    assert selection["compatible"][0]["ts"] == "2026-08-10T12:00:00+00:00"


def test_a_date_alone_is_the_whole_day():
    evening = evaluation("evening", ts=day(31, hour=23))

    assert ids(select(evening, since="2026-08-31", until="2026-08-31")) == ["evening"]
    assert ids(select(evening, until="2026-08-30")) == []
    # With a time it is that time, however it is written: this is the 28th at 23:00.
    assert read_window(None, "2026W53T23")[1] == datetime(2026, 12, 28, 23, tzinfo=UTC)


def test_one_open_end_bounds_only_the_other():
    early, late = evaluation("early", ts=day(1)), evaluation("late", ts=day(20))

    assert ids(select(early, late, since=day(10))) == ["late"]
    assert ids(select(early, late, until=day(10))) == ["early"]


def test_a_window_that_ends_before_it_starts_is_refused():
    with pytest.raises(OptimizeError) as refused:
        select(evaluation("e1"), since=day(10), until=day(9))
    assert refused.value.code == "optimize_window_inverted"
    assert refused.value.status_code == 400
    assert refused.value.detail == {"since": day(10), "until": day(9)}

    # Compared as instants: 13:00 at +02:00 is 11:00 UTC, which is not after noon.
    select(since="2026-08-10T13:00:00+02:00", until=day(10))
    select(since=day(10), until=day(10))


@pytest.mark.parametrize("bound", ["since", "until"])
def test_a_window_bound_that_is_not_a_date_is_refused(bound):
    with pytest.raises(OptimizeError) as refused:
        select(**{bound: "last tuesday"})
    assert refused.value.code == "optimize_window_invalid"
    assert bound in refused.value.message


# --------------------------------------------------------------------------- #
# What is left out, and why
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("entry", "reason", "says"),
    [
        (evaluation("e", kind="determinism"), "not_suite", "determinism"),
        (evaluation("e", suite={"name": "billing"}), "different_suite", "billing"),
        (evaluation("e", suite={"name": None}), "different_suite", "no name"),
        (evaluation("e", suite={"name": "Support"}), "different_suite", "Support"),
        ({**evaluation("e"), "config": None}, "different_suite", "no name"),
        (evaluation("e", ts=day(1)), "outside_window", "before"),
        (evaluation("e", status="running"), "incomplete", "running"),
        (evaluation("e", status="error"), "incomplete", "error"),
        (evaluation("e", status="cancelled", result=None), "incomplete", "cancelled"),
        (evaluation("e", result=None), "incomplete", "without a result"),
    ],
)
def test_each_evaluation_left_out_says_why(entry, reason, says):
    selection = select(entry, since=day(5))

    (exclusion,) = selection["exclusions"]
    assert exclusion == {"evaluation_id": "e", "reason": reason, "message": exclusion["message"]}
    assert says in exclusion["message"]
    assert selection["compatible"] == [] and selection["source"] is None


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"suite": {"cases": None}}, "cannot be read"),
        ({"suite": {"cases": "refund"}}, "cannot be read"),
        ({"suite": {"cases": []}}, "no cases"),
        ({"suite": {"cases": ["refund"]}}, "has no id"),
        ({"suite": {"cases": [{"input": "q"}]}}, "has no id"),
        ({"suite": {"cases": [{"id": "", "input": "q"}]}}, "has no id"),
        ({"suite": {"cases": [{"id": 7, "input": "q"}]}}, "has no id"),
        ({"suite": {"cases": [*CASES, CASES[0]]}}, "more than one case called refund"),
        ({"suite": {"pass_threshold": None}}, "threshold"),
        ({"suite": {"pass_threshold": "0.7"}}, "threshold"),
        ({"suite": {"pass_threshold": True}}, "threshold"),
        ({"suite": {"pass_threshold": float("nan")}}, "threshold"),
        ({"result": "passed"}, "result cannot be read"),
        ({"result": {"cases": "passed"}}, "cannot be read"),
        ({"result": {"cases": [None]}}, "has no id"),
        ({"result": {"cases": [result_case("refund")] * 2}}, "more than one case called refund"),
        ({"ts": "yesterday"}, "timestamp"),
    ],
)
def test_an_evaluation_that_cannot_be_read_is_malformed(change, says):
    selection = select(evaluation("bad", **change), evaluation("good"))

    assert ids(selection) == ["good"]
    assert reasons(selection) == {"bad": "malformed"}
    assert says in selection["exclusions"][0]["message"]


def test_a_record_that_is_not_an_evaluation_is_malformed():
    assert (
        select("what?", None)["exclusions"]
        == [
            {
                "evaluation_id": None,
                "reason": "malformed",
                "message": "This record is not an evaluation",
            }
        ]
        * 2
    )


def test_reasons_are_checked_in_order():
    """One record with everything wrong, put right one thing at a time."""
    record = evaluation(
        "e",
        kind="grade",
        ts=day(1),
        status="error",
        suite={"name": "billing", "cases": []},
        config={"user": "someone-else"},
    )
    fixes = [
        ("restricted", lambda: record["config"].pop("user")),
        ("not_suite", lambda: record.update(kind="suite")),
        ("different_suite", lambda: record["config"]["suite"].update(name=SUITE)),
        ("outside_window", lambda: record.update(ts=day(10))),
        ("incomplete", lambda: record.update(status="completed")),
        ("malformed", lambda: record["config"]["suite"].update(cases=CASES)),
    ]
    for reason, fix in fixes:
        selection = select(record, since=day(5), viewer_user="me")
        assert [entry["reason"] for entry in selection["exclusions"]] == [reason]
        fix()
    assert ids(select(record, since=day(5), viewer_user="me")) == ["e"]


def test_every_evaluation_is_accounted_for_and_none_is_changed():
    evaluations = [
        evaluation("a", ts=day(1), config={"user": "other"}),
        evaluation("b", ts=day(2), suite=changed_cases(input="?")),
        evaluation("c", ts=day(3), kind="grade"),
        evaluation("d", ts=day(4)),
    ]
    before = copy.deepcopy(evaluations)

    selection = select(*evaluations, viewer_user="me")

    assert evaluations == before
    # In the order given, whichever pass left them out.
    assert [entry["evaluation_id"] for entry in selection["exclusions"]] == [None, "b", "c"]
    assert ids(selection) == ["d"]
    json.dumps(selection)


# --------------------------------------------------------------------------- #
# Restricted history
# --------------------------------------------------------------------------- #


def test_someone_elses_evaluation_is_counted_and_nothing_more():
    secret = evaluation(
        "secret-id",
        ts=day(20),
        arm="secret-arm",
        suite={"name": "secret-suite"},
        config={"user": "someone-else", "user_email": "them@example.com"},
        result={"cases": [result_case("refund", reasoning="secret-reasoning")]},
    )
    selection = select(secret, evaluation("mine", config={"user": "me"}), viewer_user="me")

    assert selection["exclusions"] == [
        {
            "evaluation_id": None,
            "reason": "restricted",
            "message": "This evaluation belongs to someone else",
        }
    ]
    assert ids(selection) == ["mine"]
    written = json.dumps(selection)
    for leaked in ("secret", "someone-else", "them@example.com", day(20)):
        assert leaked not in written


def test_an_arm_only_someone_else_ran_is_unknown_and_not_named():
    theirs = evaluation("theirs", arm="hidden-arm", config={"user": "someone-else"})

    with pytest.raises(OptimizeError) as refused:
        select(
            theirs,
            evaluation("mine", config={"user": "me"}),
            viewer_user="me",
            reference_arm="primary",
            candidate_arm="fallback",
        )

    assert refused.value.code == "optimize_unknown_arm"
    assert refused.value.detail == {"unknown": ["fallback"], "arms": ["primary"]}


def test_without_an_identity_nothing_is_restricted():
    owned = evaluation("owned", config={"user": "someone"})

    assert ids(select(owned)) == ["owned"]


def test_your_own_evaluations_and_those_with_no_owner_are_yours_to_read():
    selection = select(
        evaluation("mine", ts=day(1), config={"user": "me"}),
        evaluation("unowned", ts=day(2)),
        evaluation("recorded-as-null", ts=day(3), config={"user": None}),
        viewer_user="me",
    )

    assert ids(selection) == ["mine", "unowned", "recorded-as-null"]


# --------------------------------------------------------------------------- #
# How a case came out
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        ("passed", "passed"),
        ("failed", "failed"),
        ("error", "error"),
        ("judge_error", "error"),
        ("a_later_status", "error"),
        (None, "error"),
    ],
)
def test_a_result_is_a_verdict_or_an_error_and_keeps_its_own_status(status, outcome):
    selection = select(evaluation("e", statuses={"refund": status, "hours": "passed"}))

    case = selection["compatible"][0]["cases"][0]
    assert (case["outcome"], case["status"]) == (outcome, status)


def test_a_case_with_no_result_is_missing_not_failed_and_the_evaluation_still_counts():
    selection = select(evaluation("e", statuses={"hours": "passed"}))

    (entry,) = selection["compatible"]
    assert entry["cases"][0] == {
        "id": "refund",
        "outcome": "missing",
        "status": None,
        "score": None,
        "scores": [],
        "repeats": [],
        "run_ids": [],
    }
    assert entry["counts"] == {"passed": 1, "failed": 0, "error": 0, "missing": 1}


@pytest.mark.parametrize("result", [{}, {"cases": None}, {"cases": []}])
def test_a_result_that_lists_no_cases_is_every_case_missing(result):
    selection = select(evaluation("e", result=result))

    assert selection["compatible"][0]["counts"]["missing"] == 2


def test_counts_tell_missing_errored_and_failed_apart():
    cases = [{"id": case_id, "input": "q"} for case_id in "abcde"]
    statuses = {"a": "passed", "b": "failed", "c": "error", "d": "judge_error"}
    selection = select(evaluation("e", suite={"cases": cases}, statuses=statuses))

    counts = selection["compatible"][0]["counts"]
    assert counts == {"passed": 1, "failed": 1, "error": 2, "missing": 1}
    assert tuple(counts) == OUTCOMES
    assert sum(counts.values()) == len(cases)


def test_an_error_comes_with_the_case_that_had_one():
    error = {"code": "model_throttled", "message": "slow down"}
    selection = select(
        evaluation(
            "e",
            result={"cases": [result_case("refund", "error", error=error), result_case("hours")]},
        )
    )

    refund, hours = selection["compatible"][0]["cases"]
    assert refund["error"] == error
    assert "error" not in hours


def test_a_result_stored_before_repeats_existed_still_reads():
    old = {"id": "refund", "status": "passed", "score": 1.0, "scores": "corrupt"}
    selection = select(evaluation("e", result={"cases": [old]}))

    case = selection["compatible"][0]["cases"][0]
    assert (case["scores"], case["repeats"], case["run_ids"]) == ([], [], [])


def test_repeats_stay_with_the_evaluation_that_ran_them():
    def repeated(evaluation_id: str, ts: str, scores: list[float]) -> dict[str, Any]:
        runs = [f"{evaluation_id}-run-{n}" for n in range(len(scores))]
        repeats = [
            {"run_id": run, "ran": True, "score": s} for run, s in zip(runs, scores, strict=True)
        ]
        case = result_case("refund", scores=scores, repeats=repeats, run_ids=runs)
        return evaluation(
            evaluation_id, ts=ts, suite={"repeats": len(scores)}, result={"cases": [case]}
        )

    selection = select(
        repeated("first", day(1), [1.0, 0.0, 1.0]),
        repeated("second", day(2), [0.5]),
        evaluation("other-arm", ts=day(3), arm="fallback"),
        reference_arm="primary",
        candidate_arm="fallback",
    )

    first, second, _ = selection["compatible"]
    assert (first["repeats"], first["cases"][0]["scores"]) == (3, [1.0, 0.0, 1.0])
    assert (second["repeats"], second["cases"][0]["scores"]) == (1, [0.5])
    # Paired by case, the arm's two evaluations are still two results.
    refund = selection["paired"]["cases"][0]
    assert [(side["evaluation_id"], side["run_ids"]) for side in refund["reference"]] == [
        ("first", ["first-run-0", "first-run-1", "first-run-2"]),
        ("second", ["second-run-0"]),
    ]


# --------------------------------------------------------------------------- #
# Arms, and pairing two of them
# --------------------------------------------------------------------------- #


def pair(*evaluations: Any, **options: Any) -> dict[str, Any]:
    return select(
        *evaluations, **{"reference_arm": "primary", "candidate_arm": "fallback", **options}
    )


def test_arms_are_the_names_the_compatible_evaluations_ran_as():
    selection = select(
        evaluation("p1", ts=day(1)),
        evaluation("f1", ts=day(2), arm="fallback"),
        evaluation("p2", ts=day(3)),
        evaluation("none", ts=day(4), arm=None),
        evaluation("gone", ts=day(5), arm="retired", status="error"),
    )

    assert selection["arms"] == [
        {"arm": "primary", "evaluations": ["p1", "p2"], "count": 2},
        {"arm": "fallback", "evaluations": ["f1"], "count": 1},
        {"arm": None, "evaluations": ["none"], "count": 1},
    ]
    assert selection["compatible"][-1]["arm"] is None


def test_two_arms_are_lined_up_case_by_case():
    selection = pair(
        evaluation("p", ts=day(1), statuses={"refund": "passed", "hours": "failed"}),
        evaluation(
            "f", ts=day(2), arm="fallback", statuses={"refund": "failed", "hours": "failed"}
        ),
        evaluation("t", ts=day(3), arm="third"),
    )

    paired = selection["paired"]
    assert {key: paired[key] for key in paired if key != "cases"} == {
        "reference_arm": "primary",
        "candidate_arm": "fallback",
        "reference_evaluations": ["p"],
        "candidate_evaluations": ["f"],
        "paired_cases": 2,
    }
    assert [
        (row["id"], row["reference"][0]["outcome"], row["candidate"][0]["outcome"], row["paired"])
        for row in paired["cases"]
    ] == [("refund", "passed", "failed", True), ("hours", "failed", "failed", True)]
    reference = paired["cases"][0]["reference"][0]
    assert reference == {"evaluation_id": "p", **selection["compatible"][0]["cases"][0]}
    # The third arm is only left out of the pair.
    assert ids(selection) == ["p", "f", "t"]
    assert [entry["arm"] for entry in selection["arms"]] == ["primary", "fallback", "third"]


@pytest.mark.parametrize("undecided", ["error", "judge_error", "missing"])
@pytest.mark.parametrize("side", ["primary", "fallback"])
def test_a_case_pairs_only_when_both_sides_decided_it(side, undecided):
    statuses = {"refund": undecided, "hours": "passed"}
    if undecided == "missing":
        del statuses["refund"]
    results = {arm: statuses if arm == side else None for arm in ("primary", "fallback")}
    selection = pair(*(evaluation(arm, arm=arm, statuses=results[arm]) for arm in results))

    assert [(row["id"], row["paired"]) for row in selection["paired"]["cases"]] == [
        ("refund", False),
        ("hours", True),
    ]
    assert selection["paired"]["paired_cases"] == 1


@pytest.mark.parametrize("doubled", ["primary", "fallback"])
def test_an_arm_with_two_evaluations_pairs_nothing_but_shows_both(doubled):
    selection = pair(
        evaluation("p", ts=day(1)),
        evaluation("f", ts=day(2), arm="fallback"),
        evaluation("again", ts=day(3), arm=doubled),
    )

    paired = selection["paired"]
    assert paired["paired_cases"] == 0
    assert not any(row["paired"] for row in paired["cases"])
    side = "reference" if doubled == "primary" else "candidate"
    first = "p" if doubled == "primary" else "f"
    assert paired[f"{side}_evaluations"] == [first, "again"]
    assert [entry["evaluation_id"] for entry in paired["cases"][0][side]] == [first, "again"]


@pytest.mark.parametrize(
    ("arms", "code"),
    [
        ({"reference_arm": "primary"}, "optimize_arm_selection_incomplete"),
        ({"candidate_arm": "primary"}, "optimize_arm_selection_incomplete"),
        ({"reference_arm": "primary", "candidate_arm": "primary"}, "optimize_same_arm"),
        ({"reference_arm": "primary", "candidate_arm": "nope"}, "optimize_unknown_arm"),
        ({"reference_arm": "nope", "candidate_arm": "primary"}, "optimize_unknown_arm"),
    ],
)
def test_arms_that_cannot_be_paired_are_refused(arms, code):
    with pytest.raises(OptimizeError) as refused:
        select(evaluation("e1"), **arms)
    assert refused.value.code == code
    assert refused.value.status_code == 400


def test_an_arm_whose_only_evaluation_was_left_out_is_unknown():
    with pytest.raises(OptimizeError) as refused:
        pair(
            evaluation("p", ts=day(2)),
            evaluation("f", ts=day(1), arm="fallback", suite=changed_cases(input="?")),
            evaluation("unnamed", ts=day(1), arm=None),
        )
    assert refused.value.code == "optimize_unknown_arm"
    assert refused.value.detail == {"unknown": ["fallback"], "arms": ["primary"]}


def test_naming_arms_with_no_history_is_an_error_where_naming_none_is_not():
    with pytest.raises(OptimizeError) as refused:
        pair()
    assert refused.value.code == "optimize_unknown_arm"
    assert refused.value.detail == {"unknown": ["primary", "fallback"], "arms": []}


# --------------------------------------------------------------------------- #
# The suites there are to choose from
# --------------------------------------------------------------------------- #


def test_the_suites_are_named_newest_first_with_how_much_history_each_has():
    assert stored_suites(
        [
            evaluation("e4", ts=datetime(2026, 8, 4), suite={"name": "billing"}),
            evaluation("e3", ts=day(3), status="running"),
            evaluation("e2", ts=day(2), suite={"name": "billing"}),
            evaluation("e1", ts=day(1)),
        ]
    ) == [
        {"name": "billing", "evaluations": 2, "last_ts": "2026-08-04T00:00:00+00:00"},
        {"name": SUITE, "evaluations": 2, "last_ts": day(3)},
    ]


def test_only_a_named_suite_someone_may_see_is_listed():
    history = [
        evaluation("unnamed", suite={"name": None}),
        evaluation("blank", suite={"name": ""}),
        evaluation("not-a-suite", kind="grade"),
        {**evaluation("no-config"), "config": None},
        evaluation("theirs", suite={"name": "secret"}, config={"user": "someone-else"}),
        evaluation("mine", config={"user": "me"}),
    ]

    assert [suite["name"] for suite in stored_suites(history, viewer_user="me")] == [SUITE]
    assert [suite["name"] for suite in stored_suites(history)] == ["secret", SUITE]
