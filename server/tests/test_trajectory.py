"""Two attempts compared on the evidence each one left (nimbus.trajectory)."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from nimbus import trajectory
from nimbus.trajectory import NATIVE_RUN, UPDRAFT_JOB, compare_attempts
from tests.test_agentjobs import stored

BASE = "a" * 40
ISSUE = "f" * 16


def call(tool_use_id: str = "t-1", **fields: Any) -> dict[str, Any]:
    """One recorded tool call, as the run engine stores it."""
    return {
        "tool_use_id": tool_use_id,
        "name": "lookup_order",
        "input": {"order": 7},
        "output": {"status": "shipped"},
        "duration_ms": 12,
        "error": None,
        **fields,
    }


def run(
    run_id: str = "run-1", *, user: str | None = "ada", case: str | None = "refund-1", **fields
):
    """A stored native run."""
    config = {name: value for name, value in (("user", user), ("case_id", case)) if value}
    return {
        "id": run_id,
        "status": "completed",
        "config": config,
        "model_id": "model-a",
        "system_prompt": "Be brief.",
        "user_prompt": "Where is order 7?",
        "tool_transcript": [call()],
        "metrics": {"input_tokens": 10, "output_tokens": 5, "latency_ms": 900, "cost_usd": 0.02},
        "error": None,
        **fields,
    }


def step(kind: str = "implement", **fields: Any) -> dict[str, Any]:
    """One step of an Updraft job, as Nimbus stores it."""
    return {
        "kind": kind,
        "agent": "builder",
        "adapter": "claude",
        "model": "model-a",
        "effort": "high",
        "model_source": "response",
        "run_id": f"run_{kind}",
        "usage": {"input_tokens": 100, "cost_usd": 0.5},
        "outcome": "succeeded",
        "verification_passed": True,
        "publication": "opened",
        "review": None,
        **fields,
    }


REVIEW = step("review", agent="judge", model="model-r", run_id="run_review")


def job(job_id: str = "job-1", *, arm: str = "flash", trial: int = 1, **fields: Any):
    """A finished Updraft job."""
    return {
        "id": f"updraft-prod#{job_id}",
        "stack": "updraft-prod",
        "job_id": job_id,
        "tenant_id": "t-1",
        "repository": "acme/app",
        "issue": 12,
        "kind": "implement",
        "status": "finished",
        "outcome": "succeeded",
        "verification_passed": True,
        "tags": {"benchmark_id": "pilot", "task_id": "checkout", "team": arm, "trial": trial},
        "ran": {"base_sha": BASE, "issue_fingerprint": ISSUE},
        "steps": [step(), REVIEW],
        "telemetry": {"input_tokens": 300, "output_tokens": 40, "cost_usd": 1.5},
        **fields,
    }


def source_of(record: dict[str, Any]) -> str:
    return UPDRAFT_JOB if "tenant_id" in record else NATIVE_RUN


def compare(left: dict[str, Any], right: dict[str, Any], **viewer: Any) -> dict[str, Any]:
    """The comparison, checked for what holds of every one: plain JSON, inputs untouched."""
    before = copy.deepcopy((left, right))
    result = compare_attempts(
        left, right, left_source=source_of(left), right_source=source_of(right), **viewer
    )
    assert (left, right) == before
    assert json.loads(json.dumps(result)) == result
    assert list(result) == ["attempts", "flags", "paired_conclusion"]
    return result


def attempt(record: dict[str, Any]) -> dict[str, Any]:
    """One record, normalized."""
    return compare(record, run("other"))["attempts"][0]


def codes(result: dict[str, Any]) -> list[str]:
    return [flag["code"] for flag in result["flags"]]


# --------------------------------------------------------------------------- #
# A native run
# --------------------------------------------------------------------------- #


def test_a_run_is_identified_by_its_case_and_model():
    side = attempt(run())
    assert side["source"] == "native_run"
    assert side["identity"] == {
        "attempt_id": "run-1",
        "task_id": "refund-1",
        "benchmark_id": None,
        "arm": "model-a",
        "trial": None,
        "repository": None,
        "issue": None,
        "kind": None,
    }
    assert side["starting_revision"] is None
    assert side["task_fingerprint_kind"] == "prompt"
    assert side["credited_step"] is None
    assert side["outcome"] == {"status": "completed", "outcome_class": "success"}
    assert side["usage"]["cost_usd"] == 0.02
    assert side["missing_fields"] == [
        "benchmark_id",
        "trial",
        "repository",
        "issue",
        "kind",
        "starting_revision",
        "credited_step",
    ]


def test_a_runs_calls_keep_their_stored_order_and_ids():
    side = attempt(
        run(
            tool_transcript=[
                call("t-9"),
                call("t-2", name="refund", error={"type": "Timeout", "message": "slow"}),
                call("t-5"),
            ]
        )
    )
    assert [s["source_id"] for s in side["steps"]] == ["t-9", "t-2", "t-5"]
    assert side["steps"][0] == {
        "source_id": "t-9",
        "name": "lookup_order",
        "input": {"order": 7},
        "output": {"status": "shipped"},
        "duration_ms": 12,
        "error": None,
        "credited": False,
        "missing_fields": [],
    }
    assert side["steps"][1]["error"] == {"type": "Timeout", "message": "slow"}


def test_what_a_call_did_not_record_is_none_and_named():
    bare, blank, silent = attempt(
        run(tool_transcript=[{"tool_use_id": "t-1"}, call("", name=""), call(output=None)])
    )["steps"]
    assert (bare["name"], bare["input"], bare["output"], bare["duration_ms"]) == (None,) * 4
    assert bare["missing_fields"] == ["name", "input", "output", "duration_ms", "error"]
    # The engine stores "" for an id or a name the model's provider never gave.
    assert (blank["source_id"], blank["name"]) == (None, None)
    assert blank["missing_fields"] == ["source_id", "name"]
    # ``error: null`` is a call that went well: it is known, and not missing.
    assert silent["missing_fields"] == ["output"]


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        ("completed", "success"),
        ("error", "failure"),
        ("cancelled", "unresolved"),
        ("running", "unresolved"),
        (None, "unresolved"),
    ],
)
def test_a_runs_status_is_its_outcome(status, outcome):
    assert attempt(run(status=status))["outcome"]["outcome_class"] == outcome


def test_a_failed_run_says_why():
    error = {"code": "model_throttled", "message": "Slow down", "retryable": True}
    assert attempt(run(status="error", error=error))["outcome"] == {
        "status": "error",
        "error": error,
        "outcome_class": "failure",
    }


def test_job_fields_on_a_run_are_not_read():
    """A run's case is in its config. These would name another task, arm and start."""
    enriched = run(
        task_id="other",
        arm="other",
        trial=3,
        base_sha=BASE,
        issue_fingerprint=ISSUE,
        outcome="failed",
        repository="acme/app",
        issue=12,
    )
    assert attempt(enriched) == attempt(run())


# --------------------------------------------------------------------------- #
# An Updraft job
# --------------------------------------------------------------------------- #


def test_a_job_is_identified_by_its_tags_and_issue():
    side = attempt(job(trial=2))
    assert side["source"] == "updraft_job"
    assert side["identity"] == {
        "attempt_id": "updraft-prod#job-1",
        "task_id": "checkout",
        "benchmark_id": "pilot",
        "arm": "flash",
        "trial": 2,
        "repository": "acme/app",
        "issue": 12,
        "kind": "implement",
    }
    assert side["starting_revision"] == BASE
    assert (side["task_fingerprint"], side["task_fingerprint_kind"]) == (ISSUE, "issue")
    assert side["outcome"] == {
        "status": "finished",
        "outcome": "succeeded",
        "verification_passed": True,
        "outcome_class": "success",
    }
    assert side["usage"] == {"input_tokens": 300, "output_tokens": 40, "cost_usd": 1.5}
    assert side["missing_fields"] == []


def test_a_job_of_the_older_dispatch_is_the_arm_it_names():
    tags = {"benchmark_id": "pilot", "task_id": "checkout", "arm": "nano", "trial": 1}
    assert attempt(job(tags=tags))["identity"]["arm"] == "nano"


def test_a_job_is_known_by_its_stack_and_id_when_no_id_was_given():
    assert attempt(job(id=None))["identity"]["attempt_id"] == "updraft-prod#job-1"
    assert attempt(job(id=None, stack=None))["identity"]["attempt_id"] == "job-1"


def test_a_jobs_steps_keep_their_order_ids_and_only_the_fields_that_are_known():
    noisy = step(prompt="EXTRA-PROMPT", transcript=["EXTRA-LOG"], usage={"cost_usd": 0.5})
    side = attempt(job(steps=[noisy, REVIEW, step("revision")]))
    assert [s["source_id"] for s in side["steps"]] == [
        "run_implement",
        "run_review",
        "run_revision",
    ]
    assert side["steps"][0] == {
        "source_id": "run_implement",
        "kind": "implement",
        "agent": "builder",
        "adapter": "claude",
        "model": "model-a",
        "effort": "high",
        "model_source": "response",
        "usage": {"cost_usd": 0.5},
        "outcome": "succeeded",
        "verification_passed": True,
        "publication": "opened",
        "review": None,
        "credited": True,
        "missing_fields": ["review"],
    }
    assert "EXTRA" not in json.dumps(side)


@pytest.mark.parametrize(
    ("kind", "steps", "index"),
    [
        # The reviewer inside an implement job's loop judged the work; it did not do it.
        ("implement", [REVIEW, step(), step("revision")], 1),
        ("revision", [REVIEW, step("revision"), step()], 1),
        ("review", [step(), REVIEW, step("review", run_id="run_second")], 1),
    ],
)
def test_the_credited_step_is_the_first_that_did_the_jobs_work(kind, steps, index):
    side = attempt(job(kind=kind, steps=steps))
    credited = side["credited_step"]
    assert credited == {
        "index": index,
        "source_id": steps[index]["run_id"],
        "kind": steps[index]["kind"],
        "agent": steps[index]["agent"],
        "model": steps[index]["model"],
        "effort": "high",
    }
    assert [s["credited"] for s in side["steps"]] == [i == index for i in range(len(steps))]


def test_no_step_is_credited_when_none_did_the_work():
    side = attempt(job(steps=[REVIEW]))
    assert side["credited_step"] is None
    assert "credited_step" in side["missing_fields"]
    assert [s["credited"] for s in side["steps"]] == [False]


def test_a_model_or_cost_no_one_reported_is_never_filled_in():
    """Not from the reviewer's model, the agent's name, the other step's cost or a zero."""
    side = attempt(
        job(
            steps=[step(model=None, usage={"input_tokens": 9}), REVIEW],
            telemetry={"input_tokens": 300},
        )
    )
    credited = side["steps"][0]
    assert side["credited_step"]["model"] is None and credited["model"] is None
    assert credited["usage"] == {"input_tokens": 9, "cost_usd": None}
    assert credited["missing_fields"] == ["model", "review", "cost_usd"]
    assert side["usage"] == {"input_tokens": 300, "cost_usd": None}
    assert side["missing_fields"] == ["model", "cost_usd"]

    silent = attempt(job(telemetry=None, steps=[step(usage=None)]))
    assert silent["usage"] is None and silent["steps"][0]["usage"] is None
    assert silent["missing_fields"] == ["usage", "cost_usd"]
    # A cost that *was* reported as nothing is a cost.
    free = attempt(job(telemetry={"cost_usd": 0}))
    assert free["usage"]["cost_usd"] == 0 and free["missing_fields"] == []


def test_a_job_that_reported_only_its_identity_names_everything_else_as_missing():
    """What an event from before steps, tags and ``ran`` holds."""
    side = attempt({"id": "s#j", "stack": "s", "job_id": "j", "tenant_id": "t", "steps": []})
    assert side["evidence_level"] == "identity_only"
    assert side["steps"] == []
    assert side["outcome"]["outcome_class"] == "unresolved"
    assert side["missing_fields"] == [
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
        "cost_usd",
    ]


@pytest.mark.parametrize(
    ("fields", "outcome"),
    [
        ({"outcome": "failed", "verification_passed": False}, "failure"),
        ({"outcome": "timed_out"}, "failure"),
        ({"outcome": None}, "unresolved"),
        ({"outcome": "something-new"}, "unresolved"),
        ({"outcome": "launch_failed"}, "not_attributable"),
        # The runner also exits 0 when no agent did any work: without Updraft's own outcome,
        # its success takes the job's verification or its credited step to stand on.
        ({"verification_passed": None}, "success"),
        ({"verification_passed": None, "steps": [step(outcome=None)]}, "unresolved"),
        ({"verification_passed": None, "steps": []}, "unresolved"),
        ({"verification_passed": False}, "unresolved"),
        # Where Updraft did report one, it decides, as in every other comparison of jobs.
        ({"updraft_outcome": "succeeded", "verification_passed": None, "steps": []}, "success"),
        ({"updraft_outcome": "failed"}, "failure"),
        ({"updraft_outcome": "nothing-to-do"}, "not_attributable"),
    ],
)
def test_a_jobs_outcome_is_classified_from_all_it_reported(fields, outcome):
    side = attempt(job(**fields))
    assert side["outcome"]["outcome_class"] == outcome
    assert side["outcome"].get("updraft_outcome") == fields.get("updraft_outcome")


def test_a_job_as_it_is_ingested_compares():
    """The stored form of a real event, not this module's idea of one."""
    ran = {"baseSha": BASE, "issueFingerprint": ISSUE}
    left = stored(jobId="a", ran=ran, tags={"taskId": "t", "team": "x", "trial": 1})
    right = stored(jobId="b", ran=ran, tags={"taskId": "t", "team": "y", "trial": 1})
    result = compare(left, right)
    assert codes(result) == []
    assert result["paired_conclusion"]["level"] == "outcome_only"
    assert [a["identity"]["arm"] for a in result["attempts"]] == ["x", "y"]
    assert [s["credited"] for s in result["attempts"][0]["steps"]] == [True, False]


@pytest.mark.parametrize(
    ("record", "level"),
    [
        (run(), "detailed"),
        (run(tool_transcript=None), "aggregate"),
        (run(tool_transcript=[]), "aggregate"),
        (run(tool_transcript=None, metrics=None), "identity_only"),
        (run(tool_transcript=None, metrics={"cost_usd": None}), "identity_only"),
        (job(), "step_summary"),
        (job(telemetry=None), "step_summary"),
        (job(steps=[]), "aggregate"),
        (job(steps=[], telemetry={}), "identity_only"),
    ],
)
def test_the_evidence_level_is_the_most_the_record_shows(record, level):
    assert attempt(record)["evidence_level"] == level


# --------------------------------------------------------------------------- #
# Redaction
# --------------------------------------------------------------------------- #


def test_no_secret_is_left_anywhere_in_the_document():
    secrets = ("sk-left-1", "abc-123", "hunter2", "sk-right-1", "pw-in-error")
    left = run(
        tool_transcript=[
            call(
                input={"api_key": "sk-left-1", "headers": {"Authorization": "Bearer abc-123"}},
                output="connected with password=hunter2 for sk-left-1",
            ),
            # The other side's secret, and this side's under no name at all.
            call("t-2", input=["sk-right-1"], output={"hunter2": "abc-123"}),
        ],
        status="error",
        error={"code": "x", "message": "login failed: password=pw-in-error"},
    )
    right = run("run-2", tool_transcript=[call(input={"nested": [{"api_key": "sk-right-1"}]})])
    result = compare(left, right)
    text = json.dumps(result)
    assert not [secret for secret in secrets if secret in text]
    first = result["attempts"][0]["steps"][0]
    assert first["input"] == {
        "api_key": "[redacted]",
        "headers": {"Authorization": "[redacted]"},
    }
    assert first["output"] == "connected with password=[redacted] for [redacted]"


def test_a_secret_in_a_name_is_removed_too():
    """What was used is named by the record, as a tool's own input and output are."""
    metrics = {"password=hunter2": 1, "token=abc-123": None, "cost_usd": 0.5}
    side = attempt(run(metrics=metrics, tool_transcript=[call(output={"api_key=xyz-789": 1})]))
    assert side["usage"] == {"password=[redacted]": 1, "token=[redacted]": None, "cost_usd": 0.5}
    assert side["steps"][0]["output"] == {"api_key=[redacted]": 1}
    assert "token=[redacted]" in side["missing_fields"]
    assert not any(secret in json.dumps(side) for secret in ("hunter2", "abc-123", "xyz-789"))


def test_redaction_does_not_make_two_tasks_look_like_one():
    """Ids that are only alike once their secrets are gone still name two tasks."""
    left = run(case="secret-case-1", tool_transcript=[call(input={"api_key": "secret-case-1"})])
    right = run(
        "run-2", case="secret-case-2", tool_transcript=[call(input={"api_key": "secret-case-2"})]
    )
    result = compare(left, right)
    assert [a["identity"]["task_id"] for a in result["attempts"]] == ["[redacted]"] * 2
    assert "different_task" in codes(result)
    assert result["paired_conclusion"]["allowed"] is False


def test_a_secret_that_is_also_a_word_of_the_document_leaves_its_shape_alone():
    side = attempt(run(tool_transcript=[call(input={"password": "output"}), call("t-2")]))
    assert side["steps"][1]["output"] == {"status": "shipped"}
    assert attempt(run(tool_transcript=[call(input={"password": "success"})]))["outcome"] == {
        "status": "completed",
        "outcome_class": "success",
    }


def test_values_json_does_not_have_still_make_a_document():
    side = attempt(
        run(tool_transcript=[call(output={"at": datetime(2026, 1, 2, tzinfo=UTC), "n": (1, 2)})])
    )
    assert side["steps"][0]["output"] == {"at": "2026-01-02 00:00:00+00:00", "n": [1, 2]}


# --------------------------------------------------------------------------- #
# Who may see what
# --------------------------------------------------------------------------- #

MARKED = {
    "native": lambda: run("MARK-id", user="MARK-owner", case="MARK-case", model_id="MARK-model"),
    "updraft": lambda: job("MARK-job", arm="MARK-arm", tenant_id="MARK-tenant"),
}


@pytest.mark.parametrize("side", ["left", "right"])
@pytest.mark.parametrize("kind", ["native", "updraft"])
@pytest.mark.parametrize("beside", ["native", "updraft"])
def test_either_side_the_viewer_may_not_see_is_refused_without_saying_what_it_is(
    side, kind, beside
):
    hidden = MARKED[kind]()
    allowed = run() if beside == "native" else job()
    left, right = (hidden, allowed) if side == "left" else (allowed, hidden)
    with pytest.raises(trajectory.TrajectoryRestrictedError) as raised:
        compare(left, right, viewer_user="ada", viewer_tenants=["t-1"])
    error = raised.value
    assert error.code == "trajectory_restricted"
    assert error.status_code == 403
    assert error.message == f"The {side} attempt is not available to you"
    assert error.detail == {"side": side}
    assert "MARK" not in f"{error} {error.detail} {error.args}"


@pytest.mark.parametrize("tenants", [["t-1"], {"t-1", "t-2"}, "t-1", iter(["t-1"])])
def test_both_sides_are_shown_to_a_viewer_who_may_see_them(tenants):
    result = compare(job(), job("job-2", trial=2), viewer_user="ada", viewer_tenants=tenants)
    assert result["paired_conclusion"]["allowed"] is True
    assert compare(run(), run("run-2"), viewer_user="ada")["paired_conclusion"]["allowed"] is True


@pytest.mark.parametrize(
    ("record", "viewer"),
    [
        (run(user=None), {"viewer_user": "ada"}),
        (run(config=None), {"viewer_user": "ada"}),
        (run(), {"viewer_user": ""}),
        (job(tenant_id=None), {"viewer_tenants": ["t-1"]}),
        (job(), {"viewer_tenants": []}),
    ],
)
def test_an_owner_that_cannot_be_shown_to_be_the_viewer_is_refused(record, viewer):
    with pytest.raises(trajectory.TrajectoryRestrictedError):
        compare(record, copy.deepcopy(record), **viewer)


def test_each_kind_of_attempt_is_checked_by_its_own_rule():
    """A run has no tenant and a job no owner: neither is refused for the other's rule."""
    assert compare(run(user=None), job(), viewer_tenants=["t-1"])["attempts"]
    assert compare(run(), job(tenant_id=None), viewer_user="ada")["attempts"]


def test_access_is_checked_on_both_sides_before_either_is_read(monkeypatch):
    def unread(record, clean):
        raise AssertionError("normalized before both sides were checked")

    monkeypatch.setitem(trajectory._NORMALIZE, NATIVE_RUN, unread)
    with pytest.raises(trajectory.TrajectoryRestrictedError, match="right"):
        compare(run(), run("run-2", user="grace"), viewer_user="ada")


@pytest.mark.parametrize(
    ("left_source", "right_source", "side"),
    [("evaluation", NATIVE_RUN, "left"), (NATIVE_RUN, "", "right"), (None, NATIVE_RUN, "left")],
)
def test_a_source_there_are_no_rules_for_is_refused(left_source, right_source, side):
    with pytest.raises(trajectory.UnknownTrajectorySourceError) as raised:
        compare_attempts(run(), run("run-2"), left_source=left_source, right_source=right_source)
    assert raised.value.code == "trajectory_unknown_source"
    assert raised.value.status_code == 400
    assert raised.value.detail["side"] == side


# --------------------------------------------------------------------------- #
# Whether they are a pair
# --------------------------------------------------------------------------- #

NO_RAN = {"ran": None}
#: Jobs with nothing to say which benchmark task they are: a production job's.
UNTAGGED = {"tags": None, "ran": {"base_sha": BASE}}


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        # The same case run twice, by one model or by two.
        (run(), run("run-2"), []),
        (run(), run("run-2", model_id="model-b"), []),
        # No case, but the very same prompts: one task.
        (run(case=None), run("run-2", case=None), []),
        (run(case=None, system_prompt=None), run("run-2", case=None, system_prompt=""), []),
        (run(), run("run-2", case="refund-2"), ["different_task"]),
        # One case whose prompts were changed in between is not one task.
        (run(), run("run-2", user_prompt="Where is order 8?"), ["different_task"]),
        (run(), run("run-2", system_prompt="Be thorough."), ["different_task"]),
        (run(case=None), run("run-2", case=None, user_prompt=""), ["unverifiable_task"]),
        (run(), run(), ["same_attempt"]),
        (run(status="cancelled"), run("run-2"), ["outcome_unresolved"]),
        # Trials of one arm, and arms of one trial.
        (job(), job("job-2", trial=2), []),
        (job(), job("job-2", arm="nano"), []),
        (job(), job(), ["same_attempt"]),
        # One issue is one task however it was tagged, unless its text changed.
        (job(**UNTAGGED), job("job-2", **UNTAGGED), []),
        (job(**UNTAGGED), job("job-2", **UNTAGGED, issue=13), ["different_task"]),
        (job(**UNTAGGED), job("job-2", **UNTAGGED, repository="acme/api"), ["different_task"]),
        (job(**UNTAGGED), job("job-2", **UNTAGGED, issue=None), ["unverifiable_task"]),
        (
            job(),
            job("job-2", ran={"base_sha": BASE, "issue_fingerprint": "e" * 16}),
            ["different_task"],
        ),
        # Another benchmark's name for a task, though the issue is the same.
        (job(), job("job-2", tags={"task_id": "basket"}), ["different_task"]),
        (
            job(),
            job("job-2", ran={"base_sha": "b" * 40, "issue_fingerprint": ISSUE}),
            ["different_starting_revision"],
        ),
        (job(), job("job-2", **NO_RAN), ["unverifiable_starting_revision"]),
        (job(**NO_RAN), job("job-2", **NO_RAN), ["unverifiable_starting_revision"]),
        (job(), job("job-2", outcome="throttled"), ["outcome_unresolved"]),
    ],
)
def test_what_keeps_two_attempts_from_being_a_pair_is_flagged(left, right, expected):
    result = compare(left, right)
    assert codes(result) == expected
    conclusion = result["paired_conclusion"]
    if expected:
        assert (conclusion["level"], conclusion["allowed"]) == ("none", False)
        assert conclusion["reasons"] == [flag["message"] for flag in result["flags"]]
    else:
        assert conclusion["allowed"] is True and conclusion["reasons"] == []
    # It is the same pair from either side.
    assert codes(compare(right, left)) == expected


def test_a_flag_says_what_is_wrong_how_badly_and_on_which_side():
    result = compare(job(outcome=None, **UNTAGGED), job("job-2", **UNTAGGED, issue=13))
    assert result["flags"] == [
        {
            "code": "different_task",
            "severity": "error",
            "message": "The attempts were given different tasks: their task ids, issues or "
            "prompts differ.",
        },
        {
            "code": "outcome_unresolved",
            "severity": "warning",
            "message": "The left attempt has no success or failure to compare: unfinished, "
            "stopped, or ended by something other than the work.",
        },
    ]
    both = compare(job(**NO_RAN), job("job-2", **NO_RAN))["flags"][0]["message"]
    assert both.startswith("Both attempts have no recorded starting commit")
    right = compare(job(), job("job-2", **NO_RAN))["flags"][0]["message"]
    assert right.startswith("The right attempt has no recorded starting commit")


@pytest.mark.parametrize(
    ("left", "right", "level"),
    [
        (run(), run("run-2"), "detailed"),
        (run(), run("run-2", status="error"), "detailed"),
        (run(), run("run-2", tool_transcript=None), "outcome_only"),
        (run(tool_transcript=None), run("run-2", tool_transcript=None), "outcome_only"),
        (job(), job("job-2"), "outcome_only"),
        (job(), job("job-2", outcome="failed", steps=[]), "outcome_only"),
    ],
)
def test_a_pair_supports_no_more_than_the_evidence_both_sides_have(left, right, level):
    result = compare(left, right)
    assert result["paired_conclusion"] == {"level": level, "allowed": True, "reasons": []}


def test_mixed_evidence_is_flagged_and_never_supports_more_than_the_outcome():
    result = compare(run(), run("run-2", tool_transcript=None))
    assert codes(result) == ["mixed_evidence_levels"]
    assert result["flags"][0]["severity"] == "warning"
    assert result["flags"][0]["message"] == (
        "The left attempt recorded every call and the right only totals: their cost, speed and "
        "steps do not compare."
    )
    assert result["paired_conclusion"]["level"] == "outcome_only"


def test_a_run_and_a_job_are_never_a_pair():
    """Even of one case: a run starts from no commit, so nothing shows a common start."""
    result = compare(run(case="checkout"), job())
    assert codes(result) == ["unverifiable_starting_revision", "mixed_evidence_levels"]
    assert [a["evidence_level"] for a in result["attempts"]] == ["detailed", "step_summary"]
    assert result["paired_conclusion"]["level"] == "none"
    # Their fingerprints are of different things, so they neither match nor differ.
    assert codes(compare(run(case=None), job()))[0] == "unverifiable_task"


def test_jobs_of_different_kinds_support_no_conclusion():
    """A review succeeds by another standard than the change it reviewed."""
    result = compare(job(), job("job-2", kind="review"))
    assert codes(result) == []
    assert result["paired_conclusion"]["level"] == "none"
    assert result["paired_conclusion"]["reasons"] == [
        "The attempts are different kinds of job, which succeed by different standards."
    ]


def test_every_flag_is_one_of_the_documented_codes():
    worst = compare(
        run(case="a", status="running", tool_transcript=None), job(tags={"task_id": "b"})
    )
    assert codes(worst) == [
        "different_task",
        "unverifiable_starting_revision",
        "mixed_evidence_levels",
        "outcome_unresolved",
    ]


def test_records_that_are_not_what_they_should_be_are_read_as_saying_nothing():
    odd = {"id": "r", "config": "x", "tool_transcript": {"a": 1}, "metrics": [], "error": None}
    side = attempt(odd)
    assert (side["steps"], side["usage"], side["evidence_level"]) == ([], None, "identity_only")
    steps = attempt(job(steps=[None, step()], tags="x", telemetry="y"))["steps"]
    assert [s["source_id"] for s in steps] == [None, "run_implement"]
    assert [s["credited"] for s in steps] == [False, True]
    assert attempt(job(steps={"kind": "implement"}))["credited_step"] is None
