"""Two attempts compared on the evidence each one recorded (#122)."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from nimbus import trajectory
from nimbus.agentjobs.schemas import JobFinished
from nimbus.agentjobs.store import build_item, primary_step, record_of
from nimbus.trajectory import NATIVE_RUN, UPDRAFT_JOB, compare_attempts
from tests.test_agentjobs import RECEIVED, detail

BASE_SHA = "b" * 40
ISSUE = "d" * 16

SEARCH = {
    "tool_use_id": "tu-2",
    "name": "search",
    "input": {"query": "refund window"},
    "output": {"hits": 3},
    "duration_ms": 120,
    "error": None,
}
LOOKUP = {
    "tool_use_id": "tu-1",
    "name": "lookup",
    "input": {"id": 7},
    "output": "30 days",
    "duration_ms": 45,
    "error": None,
}


def native(run_id: str = "run-1", **overrides: Any) -> dict[str, Any]:
    """A run as the history store serves it, with every tool call recorded."""
    run: dict[str, Any] = {
        "id": run_id,
        "status": "completed",
        "config": {"user": "alice", "case_id": "refund-window", "toolset": "support"},
        "model_id": "model-a",
        "system_prompt": "You are support.",
        "user_prompt": "Can I return shoes after 45 days?",
        "tool_transcript": [SEARCH, LOOKUP],
        "metrics": {"input_tokens": 900, "output_tokens": 80, "cost_usd": 0.012},
        "error": None,
    }
    return {**run, **overrides}


def job(job_id: str = "job-1", **overrides: Any) -> dict[str, Any]:
    """An Updraft benchmark job: implemented, reviewed, revised."""
    record: dict[str, Any] = {
        "id": f"prod#{job_id}",
        "stack": "prod",
        "job_id": job_id,
        "tenant_id": "tenant-1",
        "repository": "acme/app",
        "issue": 12,
        "kind": "implement",
        "status": "finished",
        "outcome": "succeeded",
        "verification_passed": True,
        "tags": {"benchmark_id": "pilot", "task_id": "t-1", "team": "flash", "trial": 1},
        "ran": {"base_sha": BASE_SHA, "issue_fingerprint": ISSUE},
        "steps": [
            {
                "kind": "implement",
                "agent": "builder",
                "adapter": "claude",
                "model": "model-a",
                "effort": "high",
                "model_source": "response",
                "run_id": "ur-1",
                "usage": {"input_tokens": 1000, "output_tokens": 200, "cost_usd": 1.1},
                "outcome": "succeeded",
                "verification_passed": True,
                "publication": "opened",
            },
            {
                "kind": "review",
                "agent": "rev",
                "adapter": "codex",
                "model": "reviewer-x",
                "effort": "low",
                "model_source": "configured",
                "run_id": "ur-2",
                "usage": {"input_tokens": 300, "output_tokens": 50, "cost_usd": 0.2},
                "outcome": "succeeded",
                "verification_passed": None,
                "publication": "commented",
                "review": {
                    "pull_request": 34,
                    "head_sha": "e" * 40,
                    "verdict": "changes-requested",
                },
            },
            {"kind": "revision", "agent": "builder", "model": "model-a", "run_id": "ur-3"},
        ],
        "telemetry": {"input_tokens": 1300, "output_tokens": 250, "cost_usd": 1.5},
    }
    return {**record, **overrides}


def compare(left: dict[str, Any], right: dict[str, Any], **viewer: Any) -> dict[str, Any]:
    """The pair compared, each side by the source its shape says it is."""
    sources = [UPDRAFT_JOB if "tenant_id" in side else NATIVE_RUN for side in (left, right)]
    return compare_attempts(left, right, left_source=sources[0], right_source=sources[1], **viewer)


def codes(result: dict[str, Any]) -> list[str]:
    return [flag["code"] for flag in result["flags"]]


def assert_refused(result: dict[str, Any]) -> None:
    conclusion = result["paired_conclusion"]
    assert (conclusion["level"], conclusion["allowed"]) == ("none", False)
    assert conclusion["reasons"]


# --------------------------------------------------------------------------- #
# A native run
# --------------------------------------------------------------------------- #


def test_a_run_is_identified_by_its_case_and_model_and_says_what_it_never_records():
    attempt = compare(native(), native("run-2"))["attempts"][0]

    assert attempt["source"] == "native_run"
    assert attempt["identity"] == {
        "attempt_id": "run-1",
        "task_id": "refund-window",
        "benchmark_id": None,
        "arm": "model-a",
        "trial": None,
        "repository": None,
        "issue": None,
        "kind": None,
    }
    assert attempt["starting_revision"] is None
    assert attempt["credited_step"] is None
    assert attempt["task_fingerprint_kind"] == "prompt"
    assert attempt["usage"] == native()["metrics"]
    assert {"trial", "starting_revision", "benchmark_id"} <= set(attempt["missing_fields"])
    assert not {"task_id", "arm", "usage", "cost_usd", "steps"} & set(attempt["missing_fields"])


def test_a_runs_calls_keep_their_stored_order_ids_and_contents():
    steps = compare(native(), native("run-2"))["attempts"][0]["steps"]

    # Stored order, though the ids would sort the other way.
    assert [step["source_id"] for step in steps] == ["tu-2", "tu-1"]
    assert steps[0] == {
        "source_id": "tu-2",
        "name": "search",
        "input": {"query": "refund window"},
        "output": {"hits": 3},
        "duration_ms": 120,
        "error": None,
        "credited": False,
        "missing_fields": [],
    }


def test_a_call_names_what_it_did_not_record_and_a_null_error_is_an_answer():
    calls = [
        {"tool_use_id": "", "name": "ping", "input": {}, "error": {"message": "timed out"}},
        {**LOOKUP, "output": None},
        {key: value for key, value in LOOKUP.items() if key != "error"},
    ]
    steps = compare(native(tool_transcript=calls), native("run-2"))["attempts"][0]["steps"]

    assert steps[0]["source_id"] is None
    assert steps[0]["duration_ms"] is None
    assert steps[0]["missing_fields"] == ["source_id", "output", "duration_ms"]
    assert steps[1]["missing_fields"] == ["output"]
    assert steps[2]["missing_fields"] == ["error"]


@pytest.mark.parametrize(
    ("status", "outcome_class"),
    [
        ("completed", "success"),
        ("error", "failure"),
        ("cancelled", "unresolved"),
        ("running", "unresolved"),
        (None, "unresolved"),
    ],
)
def test_a_runs_status_is_its_outcome(status, outcome_class):
    outcome = compare(native(status=status), native("run-2"))["attempts"][0]["outcome"]
    assert (outcome["status"], outcome["outcome_class"]) == (status, outcome_class)


def test_a_run_is_not_read_from_fields_outside_its_contract():
    enriched = native(
        task_id="planted",
        arm="planted",
        trial=9,
        base_sha="planted",
        issue_fingerprint="planted",
        outcome="planted",
    )
    result = compare(enriched, native("run-2"))
    assert result["attempts"][0] == compare(native(), native("run-2"))["attempts"][0]
    assert "planted" not in json.dumps(result)


# --------------------------------------------------------------------------- #
# An Updraft job
# --------------------------------------------------------------------------- #


def test_a_job_is_identified_by_its_tags_and_what_it_ran():
    attempt = compare(job(), job("job-2"))["attempts"][0]

    assert attempt["source"] == "updraft_job"
    assert attempt["identity"] == {
        "attempt_id": "prod#job-1",
        "task_id": "t-1",
        "benchmark_id": "pilot",
        "arm": "flash",
        "trial": 1,
        "repository": "acme/app",
        "issue": 12,
        "kind": "implement",
    }
    assert attempt["starting_revision"] == BASE_SHA
    assert (attempt["task_fingerprint"], attempt["task_fingerprint_kind"]) == (ISSUE, "issue")
    assert attempt["outcome"] == {
        "status": "finished",
        "outcome": "succeeded",
        "verification_passed": True,
        "outcome_class": "success",
    }
    assert attempt["usage"] == job()["telemetry"]
    assert attempt["missing_fields"] == []


def test_a_job_of_the_older_per_agent_dispatch_names_its_arm():
    older = job(tags={"benchmark_id": "pilot", "task_id": "t-1", "arm": "nano", "trial": 1})
    assert compare(older, job("job-2"))["attempts"][0]["identity"]["arm"] == "nano"


def test_a_jobs_steps_keep_their_order_and_only_the_work_is_credited():
    attempt = compare(job(), job("job-2"))["attempts"][0]

    assert [step["source_id"] for step in attempt["steps"]] == ["ur-1", "ur-2", "ur-3"]
    assert [step["credited"] for step in attempt["steps"]] == [True, False, False]
    assert attempt["credited_step"] == {
        "index": 0,
        "source_id": "ur-1",
        "kind": "implement",
        "agent": "builder",
        "model": "model-a",
        "effort": "high",
    }


def test_the_credited_step_is_the_first_of_its_kind_wherever_it_is():
    reviewed_first = job(steps=list(reversed(job()["steps"])))
    attempt = compare(reviewed_first, job("job-2"))["attempts"][0]
    assert (attempt["credited_step"]["index"], attempt["credited_step"]["source_id"]) == (0, "ur-3")

    review = compare(job(kind="review"), job("job-2"))["attempts"][0]
    assert review["credited_step"]["source_id"] == "ur-2"
    assert [step["credited"] for step in review["steps"]] == [False, True, False]


def test_a_reviewer_is_never_credited_with_work_nobody_reported():
    attempt = compare(job(steps=[job()["steps"][1]]), job("job-2"))["attempts"][0]
    assert attempt["credited_step"] is None
    assert "credited_step" in attempt["missing_fields"]
    assert [step["credited"] for step in attempt["steps"]] == [False]


def test_the_credited_step_is_the_one_every_other_report_credits():
    for kind in ("implement", "revision", "review"):
        record = job(kind=kind)
        credited = compare(record, job("job-2"))["attempts"][0]["credited_step"]
        assert credited["source_id"] == primary_step(record)["run_id"]


def test_a_step_never_gains_a_model_or_a_zero_cost():
    revision = compare(job(), job("job-2"))["attempts"][0]["steps"][2]
    assert revision["adapter"] is None
    assert revision["usage"] is None
    assert {"adapter", "effort", "usage"} <= set(revision["missing_fields"])
    assert "review" not in revision["missing_fields"]  # only a review step has one

    unnamed = {"kind": "implement", "adapter": "claude", "usage": {"input_tokens": 5}}
    attempt = compare(job(steps=[unnamed], telemetry={"input_tokens": 5}), job("job-2"))[
        "attempts"
    ][0]
    assert attempt["steps"][0]["model"] is None
    assert attempt["credited_step"]["model"] is None
    assert attempt["steps"][0]["usage"]["cost_usd"] is None
    assert {"model", "cost_usd"} <= set(attempt["steps"][0]["missing_fields"])
    assert attempt["usage"] == {"input_tokens": 5, "cost_usd": None}
    assert attempt["missing_fields"] == ["cost_usd"]


def test_a_review_step_without_a_verdict_is_missing_one():
    review = {**job()["steps"][1], "review": None}
    step = compare(job(steps=[review]), job("job-2"))["attempts"][0]["steps"][0]
    assert "review" in step["missing_fields"]


def test_fields_a_step_is_not_known_to_have_are_not_copied():
    noted = {**job()["steps"][0], "scratchpad": "planted-note", "prompt": "planted-prompt"}
    result = compare(job(steps=[noted]), job("job-2", notes="planted-job"))
    assert "planted" not in json.dumps(result)


def test_a_job_that_reported_only_its_identity_names_everything_else():
    bare = {"id": "prod#job-9", "stack": "prod", "job_id": "job-9", "tenant_id": "tenant-1"}
    attempt = compare(bare, job())["attempts"][0]
    assert attempt["evidence_level"] == "identity_only"
    assert attempt["usage"] is None
    assert attempt["steps"] == []
    assert attempt["missing_fields"] == [
        "task_id",
        "benchmark_id",
        "arm",
        "trial",
        "repository",
        "issue",
        "kind",
        "starting_revision",
        "task_fingerprint",
        "status",
        "outcome",
        "verification_passed",
        "credited_step",
        "steps",
        "usage",
    ]


@pytest.mark.parametrize(
    ("reported", "outcome_class"),
    [
        ({"outcome": "succeeded"}, "success"),
        ({"outcome": "failed"}, "failure"),
        ({"outcome": "timed_out"}, "failure"),
        ({"outcome": "success"}, "success"),
        ({"outcome": "failure"}, "failure"),
        ({"outcome": "launch_failed"}, "unresolved"),
        ({"outcome": "something-new"}, "unresolved"),
        ({"outcome": None}, "unresolved"),
        # With Updraft's own outcome recorded, both are read, as in every report.
        ({"outcome": "succeeded", "updraft_outcome": "succeeded"}, "success"),
        ({"outcome": "succeeded", "updraft_outcome": "failed"}, "failure"),
        ({"outcome": "succeeded", "updraft_outcome": "nothing-to-do"}, "unresolved"),
        ({"outcome": "succeeded", "updraft_outcome": None}, "unresolved"),
    ],
)
def test_a_jobs_outcome_is_read_as_every_report_reads_it(reported, outcome_class):
    outcome = compare(job(**reported), job("job-2"))["attempts"][0]["outcome"]
    assert outcome["outcome"] == reported["outcome"]
    assert outcome["outcome_class"] == outcome_class


def test_failed_checks_are_reported_beside_the_outcome_not_folded_into_it():
    outcome = compare(job(verification_passed=False), job("job-2"))["attempts"][0]["outcome"]
    assert outcome["verification_passed"] is False
    assert outcome["outcome_class"] == "success"


# --------------------------------------------------------------------------- #
# Evidence levels
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("record", "level"),
    [
        (native(), "detailed"),
        (native(tool_transcript=None), "aggregate"),
        (native(tool_transcript=[]), "aggregate"),
        (native(tool_transcript=None, metrics=None), "identity_only"),
        (native(tool_transcript=None, metrics={"cost_usd": None}), "identity_only"),
        (job(), "step_summary"),
        (job(steps=[]), "aggregate"),
        (job(steps=[], telemetry=None), "identity_only"),
        (job(steps=None, telemetry={}), "identity_only"),
    ],
)
def test_the_evidence_level_is_the_most_an_attempt_recorded(record, level):
    assert compare(record, native("other"))["attempts"][0]["evidence_level"] == level


# --------------------------------------------------------------------------- #
# What compares
# --------------------------------------------------------------------------- #


def test_repeated_trials_of_one_arm_are_two_attempts():
    again = job("job-2", tags={**job()["tags"], "trial": 2}, outcome="failed")
    result = compare(job(), again)

    assert [a["identity"]["trial"] for a in result["attempts"]] == [1, 2]
    assert [a["identity"]["arm"] for a in result["attempts"]] == ["flash", "flash"]
    assert result["flags"] == []
    assert result["paired_conclusion"] == {"level": "outcome_only", "allowed": True, "reasons": []}


def test_two_runs_of_a_case_with_every_call_recorded_compare_in_detail():
    result = compare(native(), native("run-2", model_id="model-b", status="error"))
    # Neither has a starting commit, and neither needs one.
    assert result["flags"] == []
    assert result["paired_conclusion"] == {"level": "detailed", "allowed": True, "reasons": []}


def test_the_same_attempt_is_not_two_observations():
    for attempt in (native(), job()):
        result = compare(attempt, copy.deepcopy(attempt))
        assert codes(result) == ["same_attempt"]
        assert_refused(result)


def test_one_id_from_two_sources_is_two_attempts():
    result = compare(native("same"), {**job(), "id": "same"})
    assert "same_attempt" not in codes(result)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        # Another task id, whatever else agrees.
        (job(), job("job-2", tags={**job()["tags"], "task_id": "t-2"})),
        (native(), native("run-2", config={"case_id": "other"})),
        # One task id, but its issue was rewritten between the two jobs.
        (job(), job("job-2", ran={"base_sha": BASE_SHA, "issue_fingerprint": "9" * 16})),
        # Task ids are unique only within a benchmark: another issue or repository is another task.
        (job(ran={"base_sha": BASE_SHA}), job("job-2", issue=13, ran={"base_sha": BASE_SHA})),
        (job(issue=None), job("job-2", repository="acme/other", issue=None)),
        # One case id, but the runs were given different prompts.
        (native(), native("run-2", user_prompt="Can I return a hat?")),
        (native(), native("run-2", system_prompt="You are a pirate.")),
    ],
)
def test_any_sign_of_another_task_refuses_a_conclusion(left, right):
    result = compare(left, right)
    assert codes(result) == ["different_task"]
    assert result["flags"][0]["severity"] == "error"
    assert_refused(result)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        # By task id alone.
        (
            job(repository=None, issue=None, ran={"base_sha": BASE_SHA}),
            job("job-2", ran={"base_sha": BASE_SHA}),
        ),
        # By repository and issue alone.
        (job(tags=None, ran={"base_sha": BASE_SHA}), job("job-2", ran={"base_sha": BASE_SHA})),
        # By fingerprint alone.
        (job(tags=None, issue=None), job("job-2")),
        (native(config={}), native("run-2", config=None)),
    ],
)
def test_one_matching_sign_verifies_the_task(left, right):
    result = compare(left, right)
    assert result["flags"] == []
    assert result["paired_conclusion"]["allowed"] is True


def test_a_run_without_a_system_prompt_was_given_an_empty_one():
    result = compare(
        native(config={}, system_prompt=None), native("run-2", config={}, system_prompt="")
    )
    assert result["flags"] == []


def test_a_task_nothing_vouches_for_is_unverifiable():
    unnamed = job("job-2", tags=None, repository="acme/app", issue=None, ran={"base_sha": BASE_SHA})
    result = compare(job(), unnamed)
    assert codes(result) == ["unverifiable_task"]
    assert_refused(result)

    # Empty ids and prompts are not evidence of a match.
    blank = {"config": {"case_id": ""}, "user_prompt": "", "system_prompt": ""}
    result = compare(native(**blank), native("run-2", **blank))
    assert codes(result) == ["unverifiable_task"]
    assert result["attempts"][0]["task_fingerprint"] is None
    assert result["attempts"][0]["identity"]["task_id"] is None


def test_jobs_must_start_from_one_recorded_commit():
    moved = job("job-2", ran={"base_sha": "c" * 40, "issue_fingerprint": ISSUE})
    result = compare(job(), moved)
    assert codes(result) == ["different_starting_revision"]
    assert_refused(result)

    unreported = job("job-2", ran={"issue_fingerprint": ISSUE})
    result = compare(job(), unreported)
    assert codes(result) == ["unverifiable_starting_revision"]
    assert result["paired_conclusion"]["reasons"] == [
        "No starting commit is recorded for the right attempt."
    ]
    result = compare({**unreported, "id": "prod#job-1"}, unreported)
    assert result["paired_conclusion"]["reasons"] == [
        "No starting commit is recorded for either attempt."
    ]


def test_an_outcome_nobody_knows_refuses_a_conclusion():
    result = compare(job(outcome=None), job("job-2"))
    assert codes(result) == ["outcome_unresolved"]
    assert "the left attempt" in result["flags"][0]["message"]
    assert_refused(result)

    result = compare(native(status="running"), native("run-2", status="cancelled"))
    assert codes(result) == ["outcome_unresolved"]
    assert "either attempt" in result["flags"][0]["message"]
    assert_refused(result)


@pytest.mark.parametrize(
    ("left", "right", "code", "severity", "message"),
    [
        (job(), job(), "same_attempt", "error", "Both sides are the same attempt."),
        (
            job(),
            job("job-2", issue=13, tags={**job()["tags"], "task_id": "t-2"}),
            "different_task",
            "error",
            "The attempts were not given the same task: their task ids and issues differ.",
        ),
        (
            job(),
            job("job-2", ran={"base_sha": BASE_SHA, "issue_fingerprint": "9" * 16}),
            "different_task",
            "error",
            "The attempts were not given the same task: their issue texts differ.",
        ),
        (
            native(),
            native("run-2", user_prompt="Another question?"),
            "different_task",
            "error",
            "The attempts were not given the same task: their prompts differ.",
        ),
        (
            job(tags=None, issue=None, ran={"base_sha": BASE_SHA}),
            job("job-2"),
            "unverifiable_task",
            "warning",
            "Nothing recorded on both sides shows that they were given the same task.",
        ),
        (
            job(),
            job("job-2", ran={"base_sha": "c" * 40, "issue_fingerprint": ISSUE}),
            "different_starting_revision",
            "error",
            "The attempts started from different commits.",
        ),
        (
            job(ran={"issue_fingerprint": ISSUE}),
            job("job-2"),
            "unverifiable_starting_revision",
            "warning",
            "No starting commit is recorded for the left attempt.",
        ),
        (
            job(),
            job("job-2", steps=[]),
            "mixed_evidence_levels",
            "warning",
            "The left attempt recorded a summary of each step and the right totals only, so their "
            "cost, time and steps are not like for like.",
        ),
        (
            native(),
            native("run-2", tool_transcript=None, metrics=None),
            "mixed_evidence_levels",
            "warning",
            "The left attempt recorded every tool call and the right no steps or totals, so their "
            "cost, time and steps are not like for like.",
        ),
        (
            native(),
            native("run-2", status="cancelled"),
            "outcome_unresolved",
            "warning",
            "What is recorded does not say whether the work of the right attempt succeeded or "
            "failed.",
        ),
    ],
)
def test_each_flag_says_what_is_wrong_and_how_sure_that_is(left, right, code, severity, message):
    result = compare(left, right)
    assert result["flags"] == [{"code": code, "severity": severity, "message": message}]
    refusing = [] if code == "mixed_evidence_levels" else [message]
    assert result["paired_conclusion"]["reasons"] == refusing


# --------------------------------------------------------------------------- #
# Mixed evidence
# --------------------------------------------------------------------------- #


def test_a_run_and_a_job_are_each_shown_by_their_own_rules_but_never_paired():
    result = compare(native(config={"case_id": "t-1"}), job())

    assert [a["source"] for a in result["attempts"]] == ["native_run", "updraft_job"]
    assert [a["evidence_level"] for a in result["attempts"]] == ["detailed", "step_summary"]
    # One task id on both, but a prompt's fingerprint is not an issue's, and a run has no commit.
    assert codes(result) == ["unverifiable_starting_revision", "mixed_evidence_levels"]
    assert_refused(result)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (job(), job("job-2", steps=[])),
        (native(), native("run-2", tool_transcript=None)),
    ],
)
def test_uneven_evidence_stops_at_the_outcomes(left, right):
    for pair in ((left, right), (right, left)):
        result = compare(*pair)
        assert codes(result) == ["mixed_evidence_levels"]
        assert result["flags"][0]["severity"] == "warning"
        assert result["paired_conclusion"] == {
            "level": "outcome_only",
            "allowed": True,
            "reasons": [],
        }


def test_no_result_names_a_winner_or_a_saving():
    pairs = [
        (native(), native("run-2")),
        (native(), native("run-2", tool_transcript=None, metrics={"cost_usd": 9.0})),
        (job(), job("job-2", outcome="failed", telemetry={"cost_usd": 0.1})),
        (native(), job()),
    ]
    for pair in pairs:
        result = compare(*pair)
        assert set(result) == {"attempts", "flags", "paired_conclusion"}
        assert set(result["paired_conclusion"]) == {"level", "allowed", "reasons"}
        said = json.dumps([result["flags"], result["paired_conclusion"]]).lower()
        for claim in ("winner", "better", "cheaper", "faster", "slower"):
            assert claim not in said


# --------------------------------------------------------------------------- #
# Access
# --------------------------------------------------------------------------- #

MARKER = "marker-4711"


@pytest.mark.parametrize(
    ("left", "right", "viewer", "side"),
    [
        (native(MARKER), native("run-2"), {"viewer_user": "bob"}, "left"),
        (
            native(),
            native("run-2", config={"user": MARKER}),
            {"viewer_user": "alice"},
            "right",
        ),
        # A run that names no owner cannot be shown to be the viewer's.
        (native(), native(MARKER, config=None), {"viewer_user": "alice"}, "right"),
        (job(tenant_id=MARKER), job("job-2"), {"viewer_tenants": ["tenant-1"]}, "left"),
        (job(), job("job-2", tenant_id=MARKER), {"viewer_tenants": {"tenant-1"}}, "right"),
        (job(), job(MARKER, tenant_id=None), {"viewer_tenants": ["tenant-1"]}, "right"),
        (job(MARKER), job("job-2"), {"viewer_tenants": []}, "left"),
        (
            native(),
            job(tenant_id=MARKER),
            {"viewer_user": "alice", "viewer_tenants": ["tenant-1"]},
            "right",
        ),
        (
            job(),
            native(MARKER, config={"user": "bob"}),
            {"viewer_user": "alice", "viewer_tenants": ["tenant-1"]},
            "right",
        ),
    ],
)
def test_either_side_may_be_off_limits_and_only_the_side_is_said(left, right, viewer, side):
    with pytest.raises(trajectory.TrajectoryRestrictedError) as raised:
        compare(left, right, **viewer)
    error = raised.value
    assert error.code == "trajectory_restricted"
    assert error.status_code == 403
    assert str(error) == f"The {side} attempt is not available to you"
    assert error.detail == {"side": side}
    assert MARKER not in repr(vars(error)) + repr(error.args)
    assert error.__cause__ is None and error.__context__ is None


def test_both_sides_are_checked_before_either_is_read(monkeypatch):
    def unreachable(*_: Any) -> None:
        raise AssertionError("normalized an attempt before both sides were cleared")

    monkeypatch.setattr(trajectory, "Redactor", unreachable)
    with pytest.raises(trajectory.TrajectoryRestrictedError):
        compare(native(), native("run-2", config={"user": "bob"}), viewer_user="alice")


def test_a_viewer_sees_what_is_theirs_and_each_rule_covers_its_own_source():
    viewer = {"viewer_user": "alice", "viewer_tenants": iter(["tenant-1", "tenant-2"])}
    assert compare(native(), job(tenant_id="tenant-2"), **viewer)["attempts"]
    # A run has no tenant and a job no owner: neither is refused for lacking the other's.
    assert compare(native(), native("run-2"), viewer_tenants=[])["attempts"]
    assert compare(job(), job("job-2"), viewer_user="alice")["attempts"]


@pytest.mark.parametrize("side", ["left", "right"])
def test_a_source_nothing_comes_from_is_refused(side):
    sources = {"left_source": NATIVE_RUN, "right_source": NATIVE_RUN, f"{side}_source": "elsewhere"}
    with pytest.raises(trajectory.UnknownSourceError) as raised:
        compare_attempts(native(), native("run-2"), **sources, viewer_user="nobody")
    error = raised.value
    assert error.code == "trajectory_unknown_source"
    assert error.status_code == 400
    assert str(error) == f"The {side} attempt's source must be native_run or updraft_job"
    assert error.detail == {"side": side, "sources": ["native_run", "updraft_job"]}


# --------------------------------------------------------------------------- #
# The document
# --------------------------------------------------------------------------- #


def test_secrets_are_removed_wherever_an_attempt_kept_them():
    secret = "s3cr3t-Value"
    leaky = native(
        tool_transcript=[
            {
                **SEARCH,
                "input": {"api_key": secret, "headers": [{"Authorization": f"Bearer {secret}"}]},
                # The tool answers with the key it was sent, under no telling name.
                "output": f"401 for {secret}: connect with password={secret}",
                "error": {"message": f"Authorization: Bearer {secret}"},
            }
        ],
        error={"message": f"login failed: password={secret}&user=alice"},
        status="error",
    )
    review = {**job()["steps"][1], "review": {"verdict": f"password={secret}"}}
    for result in (
        compare(leaky, native("run-2")),
        compare(native("run-2"), leaky),
        # What one side names a secret is one on the other side too.
        compare(leaky, native("run-2", tool_transcript=[{**LOOKUP, "output": f"key {secret}"}])),
        compare(leaky, job(steps=[review])),
    ):
        text = json.dumps(result)
        assert secret not in text
        assert "[redacted]" in text
    first = compare(leaky, native("run-2"))["attempts"][0]
    assert first["steps"][0]["input"] == {
        "api_key": "[redacted]",
        "headers": [{"Authorization": "[redacted]"}],
    }
    assert first["outcome"]["error"]["message"] == "login failed: password=[redacted]&user=alice"


def test_prompts_are_fingerprinted_not_exported():
    result = compare(native(), native("run-2"))
    assert "return shoes" not in json.dumps(result)
    left, right = result["attempts"]
    assert left["task_fingerprint"] == right["task_fingerprint"]
    assert len(left["task_fingerprint"]) == len(ISSUE)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (native(), native("run-2")),
        (job(), job("job-2")),
        (native(), job()),
        (
            native(
                tool_transcript=[
                    {
                        **SEARCH,
                        "input": {1: ("a", "b"), "at": RECEIVED},
                        "output": [float("nan"), float("inf"), 1.5, None, True],
                    }
                ]
            ),
            job(steps=[], telemetry=None),
        ),
    ],
)
def test_the_result_is_its_own_json_export(left, right):
    result = compare(left, right)
    assert json.loads(json.dumps(result, allow_nan=False)) == result


def test_the_records_compared_are_left_as_they_were():
    left, right = native(), job()
    before = copy.deepcopy((left, right))
    compare(left, right)
    assert (left, right) == before


def test_a_job_as_the_store_serves_it_compares():
    def stored(job_id: str, trial: int) -> dict[str, Any]:
        body = detail(
            jobId=job_id,
            tags={"benchmarkId": "pilot", "taskId": "t-1", "team": "flash", "trial": trial},
            ran={"baseSha": BASE_SHA, "issueFingerprint": ISSUE},
        )
        return record_of(build_item(JobFinished.model_validate(body), received_at=RECEIVED))

    result = compare(stored("a", 1), stored("b", 2))
    assert result["flags"] == []
    assert result["paired_conclusion"]["level"] == "outcome_only"
    assert result["attempts"][1]["identity"]["attempt_id"] == "updraft-prod#b"
    assert result["attempts"][1]["credited_step"]["agent"] == "main"
