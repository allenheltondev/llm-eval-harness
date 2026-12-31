"""Two attempts side by side: what each recorded, how they match, what may be concluded (#122)."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from nimbus.errors import AppError
from nimbus.trajectory import FLAGS, NATIVE_RUN, UPDRAFT_JOB, compare_attempts

BASE = "a" * 40
OTHER_BASE = "b" * 40
ISSUE_TEXT = "c" * 16


def call(call_id: str, name: str = "read_file", **overrides: Any) -> dict[str, Any]:
    """One recorded tool call, complete: a call that worked has a null error."""
    return {
        "tool_use_id": call_id,
        "name": name,
        "input": {"path": "src/app.py"},
        "output": "ok",
        "duration_ms": 12,
        "error": None,
        **overrides,
    }


def run(**overrides: Any) -> dict[str, Any]:
    """A native run as ``GET /runs/{id}`` serves it."""
    return {
        "id": "run-1",
        "status": "completed",
        "config": {"user": "alice", "case_id": "refund-1"},
        "model_id": "model-a",
        "system_prompt": "You are careful.",
        "user_prompt": "Refund order 42.",
        "tool_transcript": [call("call-1"), call("call-2", "issue_refund")],
        "metrics": {"input_tokens": 100, "output_tokens": 20, "latency_ms": 900, "cost_usd": 0.01},
        "error": None,
        **overrides,
    }


def step(kind: str, run_id: str, **overrides: Any) -> dict[str, Any]:
    return {
        "kind": kind,
        "agent": "builder",
        "adapter": "claude",
        "model": "model-a",
        "effort": "high",
        "model_source": "response",
        "run_id": run_id,
        "usage": {"input_tokens": 1000, "cost_usd": 1.0},
        "outcome": "succeeded",
        "verification_passed": True,
        "publication": "published",
        "review": {"verdict": "ready-to-merge"},
        **overrides,
    }


def job(**overrides: Any) -> dict[str, Any]:
    """A finished Updraft job as ``GET /agent-jobs/{id}`` serves it. ``tags`` and ``ran`` are
    merged over the defaults."""
    tags = {"benchmark_id": "bench-1", "task_id": "auth-fix", "team": "flash", "trial": 1}
    ran = {"base_sha": BASE, "issue_fingerprint": ISSUE_TEXT}
    return {
        "id": "updraft-prod#job-1",
        "stack": "updraft-prod",
        "job_id": "job-1",
        "tenant_id": "t-1",
        "repository": "acme/app",
        "issue": 12,
        "kind": "implement",
        "status": "finished",
        "outcome": "succeeded",
        "updraft_outcome": "succeeded",
        "verification_passed": True,
        "steps": [
            step("implement", "run_impl"),
            step("review", "run_review", agent="critic", model="model-r"),
        ],
        "telemetry": {"input_tokens": 1500, "output_tokens": 300, "cost_usd": 1.5},
        **overrides,
        "tags": {**tags, **overrides.get("tags", {})},
        "ran": {**ran, **overrides.get("ran", {})},
    }


def compare(left: dict[str, Any], right: dict[str, Any], **viewer: Any) -> dict[str, Any]:
    """Compare two records, telling a job from a run by its ``job_id``."""

    def source(record: dict[str, Any]) -> str:
        return UPDRAFT_JOB if "job_id" in record else NATIVE_RUN

    return compare_attempts(
        left, right, left_source=source(left), right_source=source(right), **viewer
    )


def read(record: dict[str, Any]) -> dict[str, Any]:
    """One record as an attempt."""
    return compare(record, record)["attempts"][0]


def codes(result: dict[str, Any]) -> list[str]:
    return [flag["code"] for flag in result["flags"]]


REFUSED = {"level": "none", "allowed": False}


def without_reasons(result: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in result["paired_conclusion"].items() if k != "reasons"}


# --------------------------------------------------------------------------- #
# Reading a native run
# --------------------------------------------------------------------------- #


def test_a_native_run_is_read_from_its_recorded_calls():
    attempt = read(run())

    assert attempt["source"] == "native_run"
    assert attempt["evidence_level"] == "detailed"
    assert attempt["identity"] == {
        "attempt_id": "run-1",
        "task_id": "refund-1",
        "benchmark_id": None,
        "arm": "model-a",
        "trial": None,
        "repository": None,
        "issue": None,
        "kind": None,
    }
    assert attempt["starting_revision"] is None
    assert attempt["task_fingerprint_kind"] == "prompt"
    assert attempt["credited_step"] is None
    assert attempt["usage"] == run()["metrics"]
    assert attempt["steps"][1] == {
        "source_id": "call-2",
        "name": "issue_refund",
        "input": {"path": "src/app.py"},
        "output": "ok",
        "duration_ms": 12,
        "error": None,
        "credited": False,
        "missing_fields": [],
    }


def test_calls_keep_their_recorded_order_and_ids_even_when_an_id_repeats():
    ids = ["call-9", "call-1", "call-9", "call-3"]
    attempt = read(run(tool_transcript=[call(i) for i in ids]))
    assert [s["source_id"] for s in attempt["steps"]] == ids


def test_a_call_that_failed_keeps_its_error():
    error = {"type": "ValueError", "message": "no such order"}
    [failed] = read(run(tool_transcript=[call("call-1", output=None, error=error)]))["steps"]
    assert failed["error"] == error
    assert failed["missing_fields"] == ["output"]


def test_fields_enriched_onto_a_run_are_not_part_of_its_contract():
    """Only what a run records is read: anything else set beside it is somebody's guess."""
    enriched = run(
        config={"user": "alice"},
        task_id="t",
        arm="x",
        trial=3,
        base_sha=BASE,
        issue_fingerprint=ISSUE_TEXT,
        outcome="succeeded",
    )
    attempt = read(enriched)
    assert attempt["identity"]["task_id"] is None
    assert attempt["identity"]["arm"] == "model-a"
    assert attempt["identity"]["trial"] is None
    assert attempt["starting_revision"] is None
    assert attempt["outcome"]["outcome"] is None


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
def test_a_native_status_is_its_outcome(status, outcome):
    found = read(run(status=status))["outcome"]
    assert (found["status"], found["outcome_class"]) == (status, outcome)


def test_a_call_names_what_was_not_recorded_of_it():
    transcript = [
        {"tool_use_id": "call-1", "name": "read_file", "error": None},
        {"name": "", "output": None, "duration_ms": 0},
        "not a call",
    ]
    steps = read(run(tool_transcript=transcript))["steps"]

    assert steps[0]["missing_fields"] == ["input", "output", "duration_ms"]
    assert steps[0]["output"] is None and steps[0]["duration_ms"] is None
    # Zero is a recorded duration; no error field at all is not the same as "no error".
    assert steps[1]["duration_ms"] == 0
    assert steps[1]["missing_fields"] == ["source_id", "name", "input", "output", "error"]
    # An unreadable entry keeps its place, so the others keep theirs.
    assert len(steps) == 3 and steps[2]["source_id"] is None


# --------------------------------------------------------------------------- #
# Reading an Updraft job
# --------------------------------------------------------------------------- #


def test_an_updraft_job_is_read_from_its_step_summaries():
    attempt = read(job())

    assert attempt["source"] == "updraft_job"
    assert attempt["evidence_level"] == "step_summary"
    assert attempt["identity"] == {
        "attempt_id": "updraft-prod#job-1",
        "task_id": "auth-fix",
        "benchmark_id": "bench-1",
        "arm": "flash",
        "trial": 1,
        "repository": "acme/app",
        "issue": 12,
        "kind": "implement",
    }
    assert attempt["starting_revision"] == BASE
    assert (attempt["task_fingerprint"], attempt["task_fingerprint_kind"]) == (ISSUE_TEXT, "issue")
    assert attempt["outcome"] == {
        "status": "finished",
        "outcome": "succeeded",
        "verification_passed": True,
        "outcome_class": "success",
    }
    assert attempt["usage"] == job()["telemetry"]
    assert attempt["missing_fields"] == []
    expected = step("implement", "run_impl")
    expected["source_id"] = expected.pop("run_id")
    assert attempt["steps"][0] == {**expected, "credited": True, "missing_fields": []}
    assert attempt["steps"][1]["credited"] is False


def test_an_older_jobs_arm_is_its_arm_tag_and_never_its_model():
    assert read(job(tags={"team": None, "arm": "nano"}))["identity"]["arm"] == "nano"
    unnamed = read(job(tags={"team": None}))
    assert unnamed["identity"]["arm"] is None
    assert "arm" in unnamed["missing_fields"]


def test_a_job_is_known_by_its_id_or_else_by_its_stack_and_job():
    assert read(job(id="served-as"))["identity"]["attempt_id"] == "served-as"
    assert read(job(id=None))["identity"]["attempt_id"] == "updraft-prod#job-1"
    # A job id is only one job's within its stack: alone, it names none.
    assert read(job(id=None, stack=None))["identity"]["attempt_id"] is None


@pytest.mark.parametrize(
    ("kind", "steps", "credited"),
    [
        ("implement", ["review", "implement", "revision"], 1),
        ("implement", ["review", "revision", "implement"], 1),
        ("revision", ["revision", "review"], 0),
        ("review", ["implement", "review", "review"], 1),
        # A reviewer judged the work: it is not credited for want of another step.
        ("implement", ["review"], None),
        ("review", ["implement"], None),
        ("implement", [], None),
    ],
)
def test_the_credited_step_is_the_one_that_did_the_jobs_work(kind, steps, credited):
    record = job(kind=kind, steps=[step(k, f"run_{i}") for i, k in enumerate(steps)])
    attempt = read(record)

    assert [s["source_id"] for s in attempt["steps"]] == [f"run_{i}" for i in range(len(steps))]
    assert [i for i, s in enumerate(attempt["steps"]) if s["credited"]] == (
        [] if credited is None else [credited]
    )
    if credited is None:
        assert attempt["credited_step"] is None
        assert "credited_step" in attempt["missing_fields"]
    else:
        assert attempt["credited_step"] == {
            "index": credited,
            "source_id": f"run_{credited}",
            "kind": steps[credited],
            "agent": "builder",
            "model": "model-a",
            "effort": "high",
        }


def test_a_step_keeps_no_field_it_is_not_known_to_have():
    record = job(steps=[step("implement", "run_1", raw_log="everything", internal={"a": 1})])
    assert "everything" not in json.dumps(read(record))
    assert set(read(record)["steps"][0]) == {
        *step("implement", "run_1"),
        "source_id",
        "credited",
        "missing_fields",
    } - {"run_id"}


def test_a_model_nobody_named_is_missing_not_borrowed():
    """The step that did the work named no model: the reviewer's is right there, and not its."""
    record = job(steps=[{"kind": "implement"}, step("review", "run_review", model="model-r")])
    attempt = read(record)
    assert attempt["credited_step"]["model"] is None
    assert attempt["steps"][0]["model"] is None
    assert {"source_id", "agent", "model", "usage", "cost_usd"} <= set(
        attempt["steps"][0]["missing_fields"]
    )


@pytest.mark.parametrize(
    ("outcomes", "expected"),
    [
        ({"outcome": "succeeded", "updraft_outcome": "succeeded"}, "success"),
        ({"outcome": "succeeded", "updraft_outcome": "failed"}, "failure"),
        ({"outcome": "timed_out", "updraft_outcome": None}, "failure"),
        ({"outcome": "succeeded", "updraft_outcome": "nothing-to-do"}, "not_attributable"),
        # The runner exited 0 and Updraft's own word is lost: unresolved, as in the reports.
        ({"outcome": "succeeded", "updraft_outcome": None}, "unresolved"),
        ({"outcome": None, "updraft_outcome": None}, "unresolved"),
    ],
)
def test_a_jobs_outcome_is_the_one_its_reports_give(outcomes, expected):
    found = read(job(**outcomes))["outcome"]
    assert found["outcome_class"] == expected
    assert found["outcome"] == outcomes["outcome"]


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [("succeeded", "success"), ("failed", "failure"), ("throttled", "not_attributable")],
)
def test_a_record_that_only_carries_the_runners_outcome_is_judged_on_it(outcome, expected):
    record = job(outcome=outcome)
    del record["updraft_outcome"]
    assert read(record)["outcome"]["outcome_class"] == expected


# --------------------------------------------------------------------------- #
# How much each recorded
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("record", "level"),
    [
        (run(), "detailed"),
        (run(tool_transcript=None), "aggregate"),
        (run(tool_transcript=[]), "aggregate"),
        (run(tool_transcript=None, metrics=None), "identity_only"),
        (run(tool_transcript=None, metrics={"cost_usd": None}), "identity_only"),
        (job(), "step_summary"),
        (job(steps=[]), "aggregate"),
        (job(steps=None, telemetry={}), "identity_only"),
    ],
)
def test_evidence_level_is_what_was_recorded(record, level):
    assert read(record)["evidence_level"] == level


def test_a_run_names_everything_it_does_not_record():
    attempt = read(run(tool_transcript=None, metrics=None, user_prompt=None, config={}))
    assert attempt["steps"] == []
    assert attempt["usage"] is None
    assert attempt["task_fingerprint"] is None
    assert attempt["missing_fields"] == [
        "task_id",
        "benchmark_id",
        "trial",
        "repository",
        "issue",
        "kind",
        "starting_revision",
        "task_fingerprint",
        "outcome",
        "verification_passed",
        "credited_step",
        "steps",
        "usage",
        "cost_usd",
    ]


@pytest.mark.parametrize(
    "record", [run(metrics={"input_tokens": 5}), job(telemetry={"input_tokens": 5})]
)
def test_a_cost_nobody_reported_is_unknown_and_not_zero(record):
    attempt = read(record)
    assert attempt["usage"] == {"input_tokens": 5, "cost_usd": None}
    assert "cost_usd" in attempt["missing_fields"]


def test_a_reported_cost_of_zero_is_kept():
    attempt = read(job(telemetry={"cost_usd": 0}))
    assert attempt["usage"] == {"cost_usd": 0}
    assert "cost_usd" not in attempt["missing_fields"]


# --------------------------------------------------------------------------- #
# Whether they match
# --------------------------------------------------------------------------- #


def second(**overrides: Any) -> dict[str, Any]:
    """The same task's attempt by another arm."""
    record = job(id="updraft-prod#job-2", job_id="job-2", **overrides)
    record["tags"]["team"] = "baseline"
    return record


def test_repeated_trials_of_one_task_match_and_keep_their_trials():
    first, again = job(), job(id="updraft-prod#job-9", job_id="job-9", tags={"trial": 2})
    result = compare(first, again)
    assert codes(result) == []
    assert [a["identity"]["trial"] for a in result["attempts"]] == [1, 2]
    assert [a["identity"]["arm"] for a in result["attempts"]] == ["flash", "flash"]
    assert result["paired_conclusion"] == {"level": "outcome_only", "allowed": True, "reasons": []}


def test_an_attempt_is_not_compared_with_itself():
    result = compare(run(), run())
    assert codes(result) == ["same_attempt"]
    assert without_reasons(result) == REFUSED
    # An id is only one attempt's within its own source.
    assert "same_attempt" not in codes(compare(run(id="x"), job(id="x")))
    # Two records with no id are not known to be the same one.
    assert "same_attempt" not in codes(compare(run(id=None), run(id=None)))


UNTAGGED = {"task_id": None}
UNFINGERPRINTED = {"issue_fingerprint": None}


@pytest.mark.parametrize(
    "shared",
    [
        # Each is enough on its own.
        {"repository": None, "ran": UNFINGERPRINTED},
        {"tags": UNTAGGED, "ran": UNFINGERPRINTED},
        {"tags": UNTAGGED, "issue": None},
    ],
    ids=["task id", "repository and issue", "issue text"],
)
def test_any_one_thing_recorded_on_both_sides_verifies_the_task(shared):
    assert codes(compare(job(**shared), second(**shared))) == []


@pytest.mark.parametrize(
    ("changed", "what"),
    [
        ({"tags": {"task_id": "other"}}, "task ids"),
        ({"issue": 13}, "issues"),
        ({"repository": "acme/other"}, "issues"),
        ({"ran": {"issue_fingerprint": "d" * 16}}, "issue texts"),
    ],
)
def test_anything_that_differs_makes_it_another_task_whatever_else_agrees(changed, what):
    result = compare(job(), second(**changed))
    assert codes(result) == ["different_task"]
    assert f"their {what} differ" in result["flags"][0]["message"]
    assert result["paired_conclusion"] == {**REFUSED, "reasons": ["different_task"]}


def test_everything_that_differs_about_a_task_is_named():
    result = compare(job(), second(issue=13, tags={"task_id": "other"}))
    assert "their task ids and issues differ" in result["flags"][0]["message"]


def test_a_task_nothing_identifies_on_both_sides_is_unverifiable():
    # Each records something of its task, but never the same thing.
    left = job(repository=None, ran=UNFINGERPRINTED)
    right = second(tags=UNTAGGED, ran=UNFINGERPRINTED)
    result = compare(left, right)
    assert codes(result) == ["unverifiable_task"]
    assert without_reasons(result) == REFUSED


def test_empty_ids_verify_nothing():
    blank = {"repository": "", "tags": {"task_id": ""}, "ran": {"issue_fingerprint": ""}}
    assert codes(compare(job(**blank), second(**blank))) == ["unverifiable_task"]


def test_native_runs_are_matched_by_case_and_by_both_prompts():
    plain = {"config": {}}
    assert codes(compare(run(**plain), run(id="run-2", **plain))) == []
    for changed in ({"user_prompt": "Refund order 43."}, {"system_prompt": "Be bold."}):
        result = compare(run(), run(id="run-2", **changed))  # the same case id notwithstanding
        assert codes(result) == ["different_task"]
        assert "their prompts differ" in result["flags"][0]["message"]
    other_case = run(id="run-2", config={"case_id": "refund-2"})
    assert codes(compare(run(), other_case)) == ["different_task"]
    # No system prompt is no system prompt, however it was recorded.
    unset, empty = {**plain, "system_prompt": None}, {**plain, "system_prompt": ""}
    assert codes(compare(run(**unset), run(id="run-2", **empty))) == []
    unprompted = {"config": {}, "user_prompt": None}
    assert codes(compare(run(**unprompted), run(id="run-2", **unprompted))) == ["unverifiable_task"]


def test_fingerprints_of_different_kinds_are_never_compared():
    """A run's prompts and a job's issue text are not the same thing hashed twice."""
    matched = compare(run(config={"case_id": "auth-fix"}), job())
    assert "different_task" not in codes(matched) and "unverifiable_task" not in codes(matched)
    unmatched = compare(run(config={}), job())
    assert "unverifiable_task" in codes(unmatched) and "different_task" not in codes(unmatched)


@pytest.mark.parametrize(
    ("left", "right", "flag"),
    [
        (BASE, BASE, None),
        (BASE, OTHER_BASE, "different_starting_revision"),
        (BASE, None, "unverifiable_starting_revision"),
        (None, None, "unverifiable_starting_revision"),
    ],
)
def test_jobs_have_to_start_from_one_known_revision(left, right, flag):
    result = compare(job(ran={"base_sha": left}), second(ran={"base_sha": right}))
    assert codes(result) == ([flag] if flag else [])
    assert result["paired_conclusion"]["allowed"] is (flag is None)


def test_a_revision_is_not_asked_of_two_native_runs_but_is_of_a_mixed_pair():
    assert codes(compare(run(), run(id="run-2"))) == []
    result = compare(run(config={"case_id": "auth-fix"}), job())
    assert codes(result) == ["unverifiable_starting_revision", "mixed_evidence_levels"]
    assert "left attempt" in result["flags"][0]["message"]


def test_every_flag_says_how_serious_it_is_and_why():
    pairs = [
        (job(), job()),
        (run(status="running"), second(outcome="unknown", ran={"base_sha": None})),
        (run(config={}), job()),
        (job(), second(ran={"base_sha": OTHER_BASE})),
    ]
    results = [compare(*pair) for pair in pairs]
    assert [codes(result) for result in results] == [
        ["same_attempt"],
        [
            "different_task",
            "unverifiable_starting_revision",
            "mixed_evidence_levels",
            "outcome_unresolved",
        ],
        ["unverifiable_task", "unverifiable_starting_revision", "mixed_evidence_levels"],
        ["different_starting_revision"],
    ]
    flags = {flag["code"]: flag for result in results for flag in result["flags"]}
    assert {code: flag["severity"] for code, flag in flags.items()} == FLAGS
    for flag in flags.values():
        assert set(flag) == {"code", "severity", "message"}
        assert flag["message"][0].isupper() and flag["message"].endswith(".")
    assert "left or right attempt" in results[1]["flags"][1]["message"]


# --------------------------------------------------------------------------- #
# What may be concluded
# --------------------------------------------------------------------------- #


def test_two_full_transcripts_support_a_detailed_conclusion():
    result = compare(run(), run(id="run-2", model_id="model-b", status="error"))
    assert result["flags"] == []
    assert result["paired_conclusion"] == {"level": "detailed", "allowed": True, "reasons": []}


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (run(tool_transcript=None), run(id="run-2", tool_transcript=None)),
        (job(), second()),
        (job(steps=[], telemetry=None), second(steps=[], telemetry=None)),
    ],
    ids=["totals", "step summaries", "outcomes alone"],
)
def test_less_than_full_transcripts_support_only_the_outcomes(left, right):
    result = compare(left, right)
    assert result["flags"] == []
    assert result["paired_conclusion"] == {"level": "outcome_only", "allowed": True, "reasons": []}


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (run(), run(id="run-2", tool_transcript=None)),
        (job(steps=[]), second()),
    ],
    ids=["native", "updraft"],
)
def test_mixed_evidence_is_flagged_and_never_supports_more_than_the_outcomes(left, right):
    for pair in ((left, right), (right, left)):
        result = compare(*pair)
        assert codes(result) == ["mixed_evidence_levels"]
        assert "totals only" in result["flags"][0]["message"]
        assert result["paired_conclusion"]["level"] == "outcome_only"


@pytest.mark.parametrize(
    "right",
    [
        run(id="run-2", status="cancelled"),
        run(id="run-2", user_prompt="Something else."),
        job(tags={"task_id": "refund-1"}),
    ],
    ids=["unresolved", "another task", "no revision"],
)
def test_a_refused_conclusion_gives_its_reasons_and_nothing_else(right):
    result = compare(run(), right)
    assert without_reasons(result) == REFUSED
    refusing = [code for code in codes(result) if code != "mixed_evidence_levels"]
    assert result["paired_conclusion"]["reasons"] == refusing != []


# --------------------------------------------------------------------------- #
# Who may compare
# --------------------------------------------------------------------------- #

MARKER = "MARKER-7731"


def marked(record: dict[str, Any]) -> dict[str, Any]:
    """The record with something recognisable in everything it carries."""
    if "job_id" in record:
        return {**record, "id": MARKER, "repository": MARKER, "steps": [step(MARKER, MARKER)]}
    return {**record, "id": MARKER, "user_prompt": MARKER, "tool_transcript": [call(MARKER)]}


@pytest.mark.parametrize("side", ["left", "right"])
@pytest.mark.parametrize(
    "restricted",
    [
        run(config={"user": "bob", "case_id": "refund-1"}),
        # Nobody's run is not everybody's.
        run(config={"case_id": "refund-1"}),
        run(config=None),
        job(tenant_id="t-9"),
        job(tenant_id=None),
    ],
    ids=["another user's", "no user's", "no config", "another tenant's", "no tenant's"],
)
def test_an_attempt_the_viewer_may_not_see_is_refused_on_either_side(side, restricted):
    allowed = run(id="run-2") if "job_id" in restricted else second()
    pair = (marked(restricted), allowed) if side == "left" else (allowed, marked(restricted))

    with pytest.raises(AppError) as raised:
        compare(*pair, viewer_user="alice", viewer_tenants={"t-1"})

    assert raised.value.code == "trajectory_restricted"
    assert raised.value.message == f"The {side} attempt is not available to you"
    assert raised.value.detail == {"side": side}
    assert MARKER not in repr(raised.value) + str(raised.value.detail)


def test_both_sides_are_checked_before_either_is_read():
    """What is wrong with a readable side says something about it, so access comes first."""

    class Unreadable(dict):
        def get(self, key: str, default: Any = None) -> Any:
            if key == "config":
                return {"user": "alice"}
            raise AssertionError(f"{key} was read before access was checked")

    with pytest.raises(AppError) as raised:
        compare(Unreadable(), run(config={"user": "bob"}), viewer_user="alice")
    assert raised.value.message == "The right attempt is not available to you"


def test_a_viewer_compares_what_is_theirs_and_no_viewer_means_no_restriction():
    mine = {"viewer_user": "alice", "viewer_tenants": iter(["t-0", "t-1"])}
    assert compare(job(), second(), **mine)["paired_conclusion"]["allowed"] is True
    assert compare(run(), run(id="run-2"), viewer_user="alice")["flags"] == []
    assert compare(run(config={"user": "bob"}), job(tenant_id="t-9"))["attempts"]
    # Each rule is about its own source: a user does not restrict jobs, nor tenants runs.
    assert compare(run(), job(tenant_id="t-9"), viewer_user="alice")["attempts"]
    assert compare(run(config={"user": "bob"}), job(), viewer_tenants=["t-1"])["attempts"]
    with pytest.raises(AppError):
        compare(job(), second(), viewer_tenants=[])


@pytest.mark.parametrize("side", ["left", "right"])
def test_an_unknown_source_is_refused(side):
    sources = {"left_source": NATIVE_RUN, "right_source": NATIVE_RUN, f"{side}_source": "zip"}
    with pytest.raises(AppError) as raised:
        compare_attempts(run(), run(), **sources)
    assert raised.value.code == "trajectory_unknown_source"
    assert raised.value.message.startswith(f"The {side} attempt's source must be one of ")
    assert raised.value.detail == {"side": side, "sources": [NATIVE_RUN, UPDRAFT_JOB]}


# --------------------------------------------------------------------------- #
# What leaves
# --------------------------------------------------------------------------- #


def test_secrets_are_taken_out_of_every_part_of_an_attempt():
    native = run(
        tool_transcript=[
            call(
                "call-1",
                "http",
                input={"headers": {"Authorization": "Bearer sk-aaa-111"}, "url": "https://x.dev"},
                output=[{"api_key": "sk-bbb-222", "ok": True}, "dsn: password=ccc333 host=db"],
                error={"message": "refused sk-aaa-111: password=ddd444"},
            )
        ],
        metrics={"input_tokens": 5, "api_key": "sk-eee-555"},
    )
    updraft = job(
        outcome="failed: password=fff666",
        steps=[
            step(
                "implement",
                "run_1",
                usage={"cost_usd": 1, "api_key": "sk-ggg-777"},
                review={"notes": [{"Authorization": "sk-hhh-888"}]},
                # Not copied, but it names a secret that is repeated in a field that is.
                environment={"API_KEY": "sk-iii-999"},
                publication="pushed with sk-iii-999",
            )
        ],
        telemetry={"cost_usd": 1, "nested": {"Authorization": "sk-jjj-000"}},
    )
    result = compare(native, updraft)
    text = json.dumps(result)

    planted = "sk-aaa-111 sk-bbb-222 ccc333 ddd444 sk-eee-555 fff666 sk-ggg-777 sk-hhh-888"
    for secret in f"{planted} sk-iii-999 sk-jjj-000".split():
        assert secret not in text
    first = result["attempts"][0]["steps"][0]
    assert first["input"] == {"headers": {"Authorization": "[redacted]"}, "url": "https://x.dev"}
    assert first["output"] == [
        {"api_key": "[redacted]", "ok": True},
        "dsn: password=[redacted] host=db",
    ]
    assert result["attempts"][0]["usage"]["input_tokens"] == 5


def test_the_comparison_is_its_own_export_document():
    odd = run(tool_transcript=[call("call-1", output={1: float("nan"), "t": (1, 2)})])
    for pair in ((run(), job()), (odd, run(id="run-2")), (job(steps=None), second())):
        result = compare(*pair)
        assert set(result) == {"attempts", "flags", "paired_conclusion"}
        assert json.loads(json.dumps(result, allow_nan=False)) == result


def test_comparing_changes_neither_record_and_shares_nothing_with_them():
    left, right = run(), job()
    before = copy.deepcopy((left, right))
    result = compare(left, right)
    result["attempts"][0]["steps"][0]["input"]["path"] = "changed"
    result["attempts"][1]["usage"]["cost_usd"] = -1
    assert (left, right) == before
