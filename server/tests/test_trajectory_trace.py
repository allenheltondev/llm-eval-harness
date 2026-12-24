"""User-supplied trajectory traces attached to a comparison (#123)."""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

import pytest

from nimbus.agentjobs.trajectory_trace import (
    ATTACHMENT_SOURCE,
    EVIDENCE_LABEL,
    MAX_EVENTS,
    MAX_TRACE_BYTES,
    TRACE_FORMAT,
    TRACE_VERSION,
    attach_trace,
    example_trace,
    remove_trace,
    validate_trace,
)

BASE_SHA = "a" * 40


def trace(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": {
            "job_id": "prod#job-1",
            "stack": "prod",
            "case_id": "case-115",
            "trial": 2,
            "revision": BASE_SHA,
        },
        "events": [
            {
                "id": "ev-1",
                "type": "file_read",
                "path": "a.py",
                "status": "ok",
                "timestamp": "2025-01-01T00:00:00Z",
                "duration_ms": 12,
                "summary": "Read the module.",
            },
            {
                "id": "ev-2",
                "action": "run_tests",
                "status": "passed",
                "timestamp": "2025-01-01T00:00:01+00:00",
                "duration_ms": 0,
            },
        ],
    }
    payload.update(overrides)
    return payload


def flat_attempt(**overrides: Any) -> dict[str, Any]:
    attempt: dict[str, Any] = {
        "job_id": "prod#job-1",
        "stack": "prod",
        "case_id": "case-115",
        "trial": 2,
        "revision": BASE_SHA,
    }
    attempt.update(overrides)
    return attempt


def normalized_attempt(**overrides: Any) -> dict[str, Any]:
    """The #122 normalized shape: identity{...} + stack + starting_revision."""
    attempt: dict[str, Any] = {
        "source": "updraft_job",
        "identity": {
            "attempt_id": "prod#job-1",
            "task_id": "case-115",
            "trial": 2,
        },
        "stack": "prod",
        "starting_revision": BASE_SHA,
    }
    attempt.update(overrides)
    return attempt


def raw_job(**overrides: Any) -> dict[str, Any]:
    job: dict[str, Any] = {
        "id": "prod#job-1",
        "stack": "prod",
        "tags": {"task_id": "case-115", "trial": 2},
        "ran": {"base_sha": BASE_SHA},
        "steps": [{"kind": "implement", "run_id": "step-1"}],
    }
    job.update(overrides)
    return job


def codes(result: dict[str, Any]) -> set[str]:
    return {error["code"] for error in result["errors"]}


def warning_codes(result: dict[str, Any]) -> set[str]:
    return {warning["code"] for warning in result["warnings"]}


# --------------------------------------------------------------------------- #
# Constants and the example
# --------------------------------------------------------------------------- #


def test_constants() -> None:
    assert TRACE_FORMAT == "nimbus.trajectory-trace"
    assert TRACE_VERSION == 1
    assert MAX_TRACE_BYTES == 1048576
    assert MAX_EVENTS == 5000


def test_example_trace_is_valid() -> None:
    example = example_trace()
    result = validate_trace(example)
    assert result["ok"] is True
    assert result["errors"] == []
    assert result["trace"] is not None
    assert result["event_count"] == len(example["events"])
    assert result["evidence_label"] == "user-supplied"


def test_example_trace_matches_its_own_attempt() -> None:
    example = example_trace()
    result = validate_trace(example, attempt=example["attempt"])
    assert result["ok"] is True
    assert result["warnings"] == []


def test_example_trace_round_trips_through_json() -> None:
    result = validate_trace(json.dumps(example_trace()))
    assert result["ok"] is True


# --------------------------------------------------------------------------- #
# Valid traces: payload kinds, normalization, allowlist
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(trace(), id="dict"),
        pytest.param(json.dumps(trace()), id="str"),
        pytest.param(json.dumps(trace()).encode("utf-8"), id="bytes"),
    ],
)
def test_valid_trace_accepted_in_every_payload_kind(payload: Any) -> None:
    result = validate_trace(payload, attempt=flat_attempt())
    assert result["ok"] is True
    assert result["errors"] == []
    assert result["warnings"] == []
    assert result["event_count"] == 2
    assert result["evidence_label"] == EVIDENCE_LABEL == "user-supplied"


def test_normalized_events_keep_allowlisted_fields_in_order() -> None:
    payload = trace()
    payload["events"][0]["input"] = {"path": "a.py", "api_key": "secret"}
    payload["events"][0]["output"] = "file contents"
    payload["events"][0]["arguments"] = "--raw"
    payload["events"][0]["command"] = "cat a.py"
    payload["events"][0]["unknown_field"] = "dropped"
    result = validate_trace(payload, attempt=flat_attempt())
    assert result["ok"] is True
    events = result["trace"]["events"]
    assert [event["id"] for event in events] == ["ev-1", "ev-2"]
    first = events[0]
    assert set(first) <= {
        "id",
        "type",
        "action",
        "target",
        "path",
        "status",
        "timestamp",
        "duration_ms",
        "summary",
    }
    assert "input" not in first
    assert "output" not in first
    assert "arguments" not in first
    assert "command" not in first
    assert "unknown_field" not in first
    assert first["path"] == "a.py"
    assert first["duration_ms"] == 12


def test_normalized_trace_keeps_declared_attempt_fields_only() -> None:
    payload = trace()
    payload["attempt"]["extra"] = "dropped"
    result = validate_trace(payload, attempt=flat_attempt())
    assert result["ok"] is True
    assert result["trace"]["attempt"] == {
        "job_id": "prod#job-1",
        "stack": "prod",
        "case_id": "case-115",
        "trial": 2,
        "revision": BASE_SHA,
    }
    assert result["trace"]["format"] == TRACE_FORMAT
    assert result["trace"]["version"] == TRACE_VERSION


def test_event_with_only_action_is_valid() -> None:
    payload = trace(events=[{"action": "run_tests", "status": "passed"}])
    result = validate_trace(payload, attempt=flat_attempt())
    assert result["ok"] is True
    assert result["trace"]["events"][0]["action"] == "run_tests"


def test_non_scalar_display_field_values_are_dropped() -> None:
    payload = trace(
        events=[
            {
                "type": "file_read",
                "summary": {"output": "smuggled raw output"},
                "status": ["nested"],
            }
        ]
    )
    result = validate_trace(payload, attempt=flat_attempt())
    assert result["ok"] is True
    event = result["trace"]["events"][0]
    assert "summary" not in event
    assert "status" not in event


# --------------------------------------------------------------------------- #
# Refusals
# --------------------------------------------------------------------------- #


def test_oversized_bytes() -> None:
    result = validate_trace(b"x" * (MAX_TRACE_BYTES + 1))
    assert result["ok"] is False
    assert result["trace"] is None
    assert codes(result) == {"oversized"}


def test_oversized_str_and_dict() -> None:
    big = "x" * (MAX_TRACE_BYTES + 1)
    assert codes(validate_trace(big)) == {"oversized"}
    assert codes(validate_trace({"format": TRACE_FORMAT, "pad": big})) == {"oversized"}


def test_oversized_respects_max_bytes_parameter() -> None:
    payload = json.dumps(trace())
    result = validate_trace(payload, max_bytes=10)
    assert result["ok"] is False
    assert codes(result) == {"oversized"}
    assert validate_trace(payload, max_bytes=len(payload))["ok"] is True


def test_malformed_json() -> None:
    assert codes(validate_trace("{not json")) == {"malformed_json"}
    assert codes(validate_trace(b"\xff\xfe\x00bad")) == {"malformed_json"}
    assert codes(validate_trace('["just", "a", "list"]')) == {"malformed_json"}
    assert codes(validate_trace(12345)) == {"malformed_json"}
    assert codes(validate_trace({"set": {1, 2}})) == {"malformed_json"}


def test_unsupported_format() -> None:
    result = validate_trace(trace(format="other.format"), attempt=flat_attempt())
    assert result["ok"] is False
    assert result["trace"] is None
    assert codes(result) == {"unsupported_format"}
    assert codes(validate_trace(trace(format=None))) == {"unsupported_format"}


@pytest.mark.parametrize("version", [2, 0, "1", True, None, 1.5])
def test_unsupported_version(version: Any) -> None:
    result = validate_trace(trace(version=version), attempt=flat_attempt())
    assert result["ok"] is False
    assert codes(result) == {"unsupported_version"}


@pytest.mark.parametrize(
    "events",
    [
        pytest.param(None, id="missing"),
        pytest.param([], id="empty"),
        pytest.param("not-a-list", id="non-list"),
        pytest.param({}, id="object"),
    ],
)
def test_empty_or_non_list_events_are_malformed(events: Any) -> None:
    payload = trace()
    if events is None:
        del payload["events"]
    else:
        payload["events"] = events
    result = validate_trace(payload, attempt=flat_attempt())
    assert result["ok"] is False
    assert codes(result) == {"malformed_event"}


def test_too_many_events() -> None:
    payload = trace(events=[{"type": "step"} for _ in range(11)])
    result = validate_trace(payload, attempt=flat_attempt(), max_events=10)
    assert result["ok"] is False
    assert codes(result) == {"too_many_events"}
    assert result["event_count"] == 11
    assert validate_trace(payload, attempt=flat_attempt(), max_events=11)["ok"] is True


def test_event_missing_type_and_action() -> None:
    result = validate_trace(trace(events=[{"path": "a.py"}]), attempt=flat_attempt())
    assert result["ok"] is False
    assert codes(result) == {"malformed_event"}
    assert result["errors"][0]["path"] == "events[0]"


@pytest.mark.parametrize("bad", [123, "", "   ", None, ["x"]])
def test_event_with_bad_type(bad: Any) -> None:
    event = {"type": bad} if bad is not None else {}
    result = validate_trace(trace(events=[event]), attempt=flat_attempt())
    assert result["ok"] is False
    assert codes(result) == {"malformed_event"}


@pytest.mark.parametrize("duration", [-1, -0.5, "12", True, float("nan")])
def test_event_with_bad_duration(duration: Any) -> None:
    payload = trace(events=[{"type": "step", "duration_ms": duration}])
    result = validate_trace(payload, attempt=flat_attempt())
    assert result["ok"] is False
    assert codes(result) == {"malformed_event"}
    assert result["errors"][0]["path"] == "events[0].duration_ms"


@pytest.mark.parametrize(
    "timestamp", ["yesterday", "2025-13-01T00:00:00Z", 1234567890, ""]
)
def test_event_with_bad_timestamp(timestamp: Any) -> None:
    payload = trace(events=[{"type": "step", "timestamp": timestamp}])
    result = validate_trace(payload, attempt=flat_attempt())
    assert result["ok"] is False
    assert codes(result) == {"malformed_event"}
    assert result["errors"][0]["path"] == "events[0].timestamp"


def test_non_object_event_is_malformed() -> None:
    result = validate_trace(trace(events=["not-an-object"]), attempt=flat_attempt())
    assert result["ok"] is False
    assert codes(result) == {"malformed_event"}


def test_duplicate_event_ids_are_malformed() -> None:
    payload = trace(
        events=[{"id": "ev-1", "type": "a"}, {"id": "ev-1", "type": "b"}]
    )
    result = validate_trace(payload, attempt=flat_attempt())
    assert result["ok"] is False
    assert codes(result) == {"malformed_event"}
    assert result["errors"][0]["path"] == "events[1].id"


def test_refusal_reports_event_count_when_parseable() -> None:
    result = validate_trace(trace(events=[{"type": "a"}, {}]), attempt=flat_attempt())
    assert result["ok"] is False
    assert result["event_count"] == 2
    assert result["trace"] is None


# --------------------------------------------------------------------------- #
# Identity checking
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "attempt",
    [
        pytest.param(flat_attempt(), id="flat"),
        pytest.param(normalized_attempt(), id="normalized-#122"),
        pytest.param(raw_job(), id="raw-job"),
    ],
)
def test_matching_identity_accepted(attempt: dict[str, Any]) -> None:
    result = validate_trace(trace(), attempt=attempt)
    assert result["ok"] is True
    assert result["errors"] == []
    assert result["warnings"] == []


@pytest.mark.parametrize(
    ("field", "declared"),
    [
        ("job_id", "prod#job-2"),
        ("stack", "staging"),
        ("case_id", "case-999"),
        ("trial", 3),
        ("revision", "b" * 40),
    ],
)
def test_identity_mismatch_rejects(field: str, declared: Any) -> None:
    payload = trace()
    payload["attempt"][field] = declared
    result = validate_trace(payload, attempt=flat_attempt())
    assert result["ok"] is False
    assert result["trace"] is None
    assert codes(result) == {"identity_mismatch"}
    assert result["errors"][0]["path"] == f"attempt.{field}"


def test_trial_compared_across_int_and_str() -> None:
    payload = trace()
    payload["attempt"]["trial"] = "2"
    result = validate_trace(payload, attempt=flat_attempt(trial=2))
    assert result["ok"] is True


def test_unavailable_identifier_warns_but_never_rejects() -> None:
    attempt = flat_attempt()
    del attempt["stack"]
    del attempt["revision"]
    result = validate_trace(trace(), attempt=attempt)
    assert result["ok"] is True
    assert warning_codes(result) == {"unverifiable_identifier"}
    paths = {warning["path"] for warning in result["warnings"]}
    assert paths == {"attempt.stack", "attempt.revision"}


def test_no_attempt_means_every_declared_identifier_is_unverifiable() -> None:
    result = validate_trace(trace())
    assert result["ok"] is True
    assert warning_codes(result) == {"unverifiable_identifier"}
    assert len(result["warnings"]) == 5


def test_undeclared_identifiers_are_not_checked() -> None:
    payload = trace()
    del payload["attempt"]
    result = validate_trace(payload, attempt=flat_attempt())
    assert result["ok"] is True
    assert result["warnings"] == []
    assert result["trace"]["attempt"] == {}


# --------------------------------------------------------------------------- #
# Secret redaction
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("api_key=abc123", "api_key=[redacted]"),
        ("password=hunter2", "password=[redacted]"),
        ("secret=s3cr3t", "secret=[redacted]"),
        ("token=tok123", "token=[redacted]"),
        ("API_KEY = abc123", "API_KEY = [redacted]"),
        (
            "Authorization: Bearer xyz789",
            "Authorization: Bearer [redacted]",
        ),
        ("Bearer xyz789", "Bearer [redacted]"),
        ("key sk-abcdef123456", "key [redacted]"),
    ],
)
def test_secret_patterns_redacted_in_kept_strings(raw: str, expected: str) -> None:
    payload = trace(events=[{"type": "step", "summary": raw}])
    result = validate_trace(payload, attempt=flat_attempt())
    assert result["ok"] is True
    assert result["trace"]["events"][0]["summary"] == expected


def test_redaction_applies_to_all_kept_string_fields() -> None:
    payload = trace(
        events=[
            {
                "type": "step",
                "path": "a.py?token=tok123",
                "target": "Bearer abc",
                "status": "ok",
                "summary": "password=hunter2",
            }
        ]
    )
    result = validate_trace(payload, attempt=flat_attempt())
    event = result["trace"]["events"][0]
    assert event["path"] == "a.py?token=[redacted]"
    assert event["target"] == "Bearer [redacted]"
    assert event["summary"] == "password=[redacted]"


def test_raw_fields_are_dropped_not_redacted() -> None:
    payload = trace(
        events=[
            {
                "type": "step",
                "input": {"api_key": "abc123"},
                "output": "Bearer xyz",
                "command": "curl -H 'Authorization: Bearer xyz'",
            }
        ]
    )
    result = validate_trace(payload, attempt=flat_attempt())
    event = result["trace"]["events"][0]
    assert "input" not in event
    assert "output" not in event
    assert "command" not in event
    # Nothing raw survives anywhere in the normalized trace.
    assert "abc123" not in json.dumps(result["trace"])
    assert "xyz" not in json.dumps(result["trace"])


# --------------------------------------------------------------------------- #
# attach_trace / remove_trace
# --------------------------------------------------------------------------- #


def test_attach_valid_trace() -> None:
    result = attach_trace({}, "left", trace(), attempt=flat_attempt())
    assert result["ok"] is True
    assert result["errors"] == []
    attachment = result["attachment"]
    assert attachment["evidence_label"] == "user-supplied"
    assert attachment["source"] == ATTACHMENT_SOURCE == "browser_attachment"
    assert attachment["side"] == "left"
    assert attachment["event_count"] == 2
    assert attachment["trace"]["events"][0]["id"] == "ev-1"
    assert result["state"]["left"] is attachment
    assert result["state"]["right"] is None


def test_attach_invalid_trace_leaves_state_unchanged() -> None:
    state = {"left": None, "right": {"existing": True}}
    result = attach_trace(state, "left", "{not json")
    assert result["ok"] is False
    assert result["attachment"] is None
    assert result["state"] == state
    assert codes(result) == {"malformed_json"}


def test_attach_invalid_side() -> None:
    state = {"left": None, "right": None}
    result = attach_trace(state, "middle", trace())
    assert result["ok"] is False
    assert result["state"] == state
    assert result["attachment"] is None


def test_reattach_replaces() -> None:
    first = attach_trace({}, "left", trace(), attempt=flat_attempt())
    second_payload = trace(events=[{"id": "ev-9", "type": "only"}])
    second = attach_trace(first["state"], "left", second_payload, attempt=flat_attempt())
    assert second["ok"] is True
    assert second["state"]["left"]["trace"]["events"] == [{"id": "ev-9", "type": "only"}]
    assert second["state"]["left"]["event_count"] == 1


def test_attach_is_pure() -> None:
    state = {"left": None, "right": None}
    payload = trace()
    attempt = raw_job()
    snapshot = (deepcopy(state), deepcopy(payload), deepcopy(attempt))
    result = attach_trace(state, "right", payload, attempt=attempt)
    assert result["ok"] is True
    assert (state, payload, attempt) == snapshot
    # The returned state is a new object; the input state is untouched.
    assert result["state"] is not state
    assert state == {"left": None, "right": None}


def test_attach_does_not_mutate_original_job() -> None:
    job = raw_job()
    snapshot = deepcopy(job)
    attach_trace({}, "left", trace(), attempt=job)
    assert job == snapshot


def test_remove_trace() -> None:
    attached = attach_trace({}, "left", trace(), attempt=flat_attempt())
    state = attached["state"]
    removed = remove_trace(state, "left")
    assert removed["left"] is None
    assert removed["right"] is None
    assert state["left"] is not None  # input state unmutated
    assert removed is not state


def test_remove_trace_keeps_the_other_side() -> None:
    left = attach_trace({}, "left", trace(), attempt=flat_attempt())
    both = attach_trace(left["state"], "right", trace(), attempt=flat_attempt())
    removed = remove_trace(both["state"], "left")
    assert removed["left"] is None
    assert removed["right"] is not None
    assert removed["right"]["side"] == "right"


def test_remove_trace_unknown_side_leaves_state_unchanged() -> None:
    state = {"left": {"some": "attachment"}, "right": None}
    assert remove_trace(state, "middle") == state


def test_attachment_warnings_carried() -> None:
    result = attach_trace({}, "left", trace())  # no attempt: unverifiable
    assert result["ok"] is True
    assert result["attachment"]["warnings"] == result["warnings"]
    assert warning_codes(result) == {"unverifiable_identifier"}
