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

ATTEMPT = {
    "job_id": "job-1",
    "stack": "prod",
    "case_id": "case-1",
    "trial": 1,
    "revision": "a" * 40,
}

#: #122's shape for the same attempt (nimbus.agentjobs.trajectory).
ATTEMPT_122 = {
    "identity": {"attempt_id": "job-1", "task_id": "case-1", "trial": 1},
    "stack": "prod",
    "starting_revision": "a" * 40,
}


def trace(**overrides: Any) -> dict[str, Any]:
    base = example_trace()
    base["attempt"] = dict(ATTEMPT)
    base.update(overrides)
    return base


def codes(result: dict[str, Any]) -> list[str]:
    return [error["code"] for error in result["errors"]]


def warning_codes(result: dict[str, Any]) -> list[str]:
    return [warning["code"] for warning in result["warnings"]]


# --------------------------------------------------------------------------- #
# The format declaration and the example
# --------------------------------------------------------------------------- #


def test_constants() -> None:
    assert TRACE_FORMAT == "nimbus.trajectory-trace"
    assert TRACE_VERSION == 1
    assert MAX_TRACE_BYTES == 1048576
    assert MAX_EVENTS == 5000


def test_example_trace_is_valid() -> None:
    result = validate_trace(example_trace())
    assert result["ok"] is True
    assert result["errors"] == []
    assert result["trace"] is not None
    assert result["evidence_label"] == "user-supplied"
    assert result["event_count"] == len(example_trace()["events"])


def test_example_trace_is_fresh_each_call() -> None:
    first = example_trace()
    first["events"].append({"type": "tool_call"})
    assert len(example_trace()["events"]) == 3


def test_example_trace_validates_against_its_own_identifiers() -> None:
    example = example_trace()
    result = validate_trace(example, attempt=dict(example["attempt"]))
    assert result["ok"] is True
    assert result["warnings"] == []


def test_valid_trace_accepted_as_dict_str_and_bytes() -> None:
    payload = trace()
    for candidate in (payload, json.dumps(payload), json.dumps(payload).encode("utf-8")):
        result = validate_trace(candidate, attempt=dict(ATTEMPT))
        assert result["ok"] is True, result["errors"]
        assert result["event_count"] == 3
        assert result["trace"]["format"] == TRACE_FORMAT
        assert result["trace"]["version"] == TRACE_VERSION


def test_valid_trace_without_an_attempt_warns_per_declared_identifier() -> None:
    result = validate_trace(trace())
    assert result["ok"] is True
    assert warning_codes(result) == ["unverifiable_identifier"] * len(ATTEMPT)


# --------------------------------------------------------------------------- #
# Refusals
# --------------------------------------------------------------------------- #


def test_oversized_bytes_refused() -> None:
    result = validate_trace(b"x" * (MAX_TRACE_BYTES + 1))
    assert result["ok"] is False
    assert result["trace"] is None
    assert codes(result) == ["oversized"]


def test_oversized_str_refused() -> None:
    result = validate_trace("x" * (MAX_TRACE_BYTES + 1))
    assert codes(result) == ["oversized"]


def test_oversized_dict_refused() -> None:
    payload = trace()
    payload["events"] = [
        {"type": "tool_call", "summary": "y" * 1000} for _ in range(2000)
    ]
    result = validate_trace(payload, max_bytes=1000)
    assert codes(result) == ["oversized"]


def test_max_bytes_boundary_is_accepted() -> None:
    payload = json.dumps(trace())
    result = validate_trace(payload, max_bytes=len(payload.encode("utf-8")))
    assert result["ok"] is True


def test_malformed_json_refused() -> None:
    for payload in ("not json", b"\xff\xfe{", "", 42, None):
        result = validate_trace(payload)
        assert result["ok"] is False
        assert result["trace"] is None
        assert codes(result) == ["malformed_json"]


def test_json_array_payload_declares_no_format() -> None:
    # A JSON array parses fine but is not a trace object; a raw list is not
    # one of the accepted payload types (bytes/str/dict) at all.
    assert codes(validate_trace('["a", "list"]')) == ["unsupported_format"]
    assert codes(validate_trace(b'["a", "list"]')) == ["unsupported_format"]
    assert codes(validate_trace(["a", "list"])) == ["malformed_json"]


def test_unsupported_format_refused() -> None:
    result = validate_trace(trace(format="other.format"))
    assert result["ok"] is False
    assert codes(result) == ["unsupported_format"]
    assert result["errors"][0]["path"] == "format"


def test_missing_format_refused() -> None:
    payload = trace()
    del payload["format"]
    assert codes(validate_trace(payload)) == ["unsupported_format"]


def test_unsupported_version_refused() -> None:
    for version in (2, "1", None, True):
        result = validate_trace(trace(version=version))
        assert result["ok"] is False
        assert "unsupported_version" in codes(result)


def test_too_many_events_refused() -> None:
    payload = trace()
    payload["events"] = [{"type": "tool_call"} for _ in range(MAX_EVENTS + 1)]
    result = validate_trace(payload)
    assert result["ok"] is False
    assert codes(result) == ["too_many_events"]


def test_max_events_boundary_is_accepted() -> None:
    payload = trace()
    payload["events"] = [{"type": "tool_call"} for _ in range(3)]
    assert validate_trace(payload, max_events=3)["ok"] is True
    assert codes(validate_trace(payload, max_events=2)) == ["too_many_events"]


@pytest.mark.parametrize(
    "events",
    [
        None,
        [],
        {},
        "events",
        [{"path": "a.py"}],  # no type or action
        [{"type": ""}],  # empty type
        ["not-an-object"],
        [{"type": "tool_call", "duration_ms": -1}],
        [{"type": "tool_call", "duration_ms": "12"}],
        [{"type": "tool_call", "duration_ms": True}],
        [{"type": "tool_call", "timestamp": "not-a-time"}],
        [{"type": "tool_call", "timestamp": 12}],
        [{"type": "tool_call", "id": "dup"}, {"type": "tool_call", "id": "dup"}],
        [{"type": "tool_call", "id": ["unhashable"]}],
    ],
)
def test_malformed_events_refused(events: Any) -> None:
    result = validate_trace(trace(events=events))
    assert result["ok"] is False
    assert result["trace"] is None
    assert "malformed_event" in codes(result)


def test_malformed_event_names_its_path() -> None:
    result = validate_trace(trace(events=[{"type": "tool_call"}, {"duration_ms": -1}]))
    assert result["ok"] is False
    paths = [error.get("path") for error in result["errors"]]
    assert "events[1].duration_ms" in paths


# --------------------------------------------------------------------------- #
# Identity
# --------------------------------------------------------------------------- #


def test_matching_flat_attempt_accepted_without_warnings() -> None:
    result = validate_trace(trace(), attempt=dict(ATTEMPT))
    assert result["ok"] is True
    assert result["warnings"] == []


def test_matching_122_attempt_accepted_without_warnings() -> None:
    result = validate_trace(trace(), attempt=deepcopy(ATTEMPT_122))
    assert result["ok"] is True
    assert result["warnings"] == []


@pytest.mark.parametrize(
    "field, declared, available",
    [
        ("job_id", "job-1", "job-2"),
        ("stack", "prod", "staging"),
        ("case_id", "case-1", "case-2"),
        ("trial", 1, 2),
        ("revision", "a" * 40, "b" * 40),
    ],
)
def test_identity_mismatch_refused(field: str, declared: Any, available: Any) -> None:
    attempt = dict(ATTEMPT)
    attempt[field] = available
    result = validate_trace(trace(), attempt=attempt)
    assert result["ok"] is False
    assert result["trace"] is None
    assert codes(result) == ["identity_mismatch"]
    assert result["errors"][0]["path"] == f"attempt.{field}"


def test_identity_mismatch_against_122_shape_refused() -> None:
    attempt = deepcopy(ATTEMPT_122)
    attempt["identity"]["attempt_id"] = "job-2"
    result = validate_trace(trace(), attempt=attempt)
    assert result["ok"] is False
    assert codes(result) == ["identity_mismatch"]


def test_unavailable_identifier_warns_never_rejects() -> None:
    # A native run records no starting revision (#122): declaring one is
    # unverifiable, not a mismatch.
    attempt = {"job_id": "job-1", "stack": "prod", "case_id": "case-1", "trial": 1}
    result = validate_trace(trace(), attempt=attempt)
    assert result["ok"] is True
    assert warning_codes(result) == ["unverifiable_identifier"]
    assert result["warnings"][0]["path"] == "attempt.revision"


def test_undeclared_identifiers_are_not_checked() -> None:
    payload = trace()
    payload["attempt"] = {"job_id": "job-1"}
    result = validate_trace(payload, attempt=dict(ATTEMPT))
    assert result["ok"] is True
    assert result["warnings"] == []
    assert result["trace"]["attempt"] == {"job_id": "job-1"}


def test_non_object_attempt_block_refused() -> None:
    result = validate_trace(trace(attempt="job-1"), attempt=dict(ATTEMPT))
    assert result["ok"] is False
    assert codes(result) == ["identity_mismatch"]


# --------------------------------------------------------------------------- #
# Normalization: allowlist and redaction
# --------------------------------------------------------------------------- #


def test_raw_and_unknown_fields_are_dropped() -> None:
    payload = trace()
    payload["events"] = [
        {
            "id": "e1",
            "type": "tool_call",
            "input": {"command": "secret stuff"},
            "output": "raw output",
            "arguments": {"x": 1},
            "command": "rm -rf /",
            "unknown_field": "kept?",
            "summary": "display me",
        }
    ]
    result = validate_trace(payload, attempt=dict(ATTEMPT))
    assert result["ok"] is True
    event = result["trace"]["events"][0]
    assert event == {"id": "e1", "type": "tool_call", "summary": "display me"}


def test_event_order_and_field_order_preserved() -> None:
    payload = trace()
    payload["events"] = [
        {"summary": "first", "type": "a"},
        {"summary": "second", "type": "b"},
    ]
    result = validate_trace(payload, attempt=dict(ATTEMPT))
    events = result["trace"]["events"]
    assert [event["summary"] for event in events] == ["first", "second"]
    assert list(events[0].keys()) == ["summary", "type"]


@pytest.mark.parametrize(
    "secret",
    [
        "api_key=abc123",
        "password=hunter2",
        "secret=s3cr3t",
        "token=tok_123",
        "Authorization: Bearer xyz.token.here",
        "Bearer xyz.token.here",
        "sk-abcdef1234567890",
    ],
)
def test_secret_patterns_redacted(secret: str) -> None:
    payload = trace()
    payload["events"] = [{"type": "tool_call", "summary": f"prefix {secret} suffix"}]
    result = validate_trace(payload, attempt=dict(ATTEMPT))
    assert result["ok"] is True
    summary = result["trace"]["events"][0]["summary"]
    assert "[redacted]" in summary
    assert secret not in summary
    assert "prefix" in summary and "suffix" in summary


def test_redaction_applies_to_every_kept_string_field() -> None:
    payload = trace()
    payload["events"] = [
        {
            "type": "tool_call",
            "target": "run token=abc",
            "path": "src/app.py",
            "status": "ok",
            "summary": "done",
        }
    ]
    result = validate_trace(payload, attempt=dict(ATTEMPT))
    event = result["trace"]["events"][0]
    assert event["target"] == "run [redacted]"
    assert event["path"] == "src/app.py"


def test_kept_values_are_not_aliased_to_the_payload() -> None:
    payload = trace()
    result = validate_trace(payload, attempt=dict(ATTEMPT))
    result["trace"]["events"][0]["summary"] = "mutated"
    assert payload["events"][0]["summary"] != "mutated"


# --------------------------------------------------------------------------- #
# Attach and remove
# --------------------------------------------------------------------------- #


def test_attach_trace_builds_a_labelled_attachment() -> None:
    result = attach_trace({}, "left", trace(), attempt=dict(ATTEMPT))
    assert result["ok"] is True
    assert result["errors"] == []
    attachment = result["attachment"]
    assert attachment["evidence_label"] == "user-supplied"
    assert attachment["source"] == "browser_attachment"
    assert attachment["side"] == "left"
    assert attachment["event_count"] == 3
    assert attachment["trace"]["format"] == TRACE_FORMAT
    assert result["state"]["left"] is attachment
    assert "right" not in result["state"]


def test_attach_trace_is_pure() -> None:
    state = {"left": None, "right": None}
    original = deepcopy(state)
    payload = trace()
    payload_original = deepcopy(payload)
    result = attach_trace(state, "left", payload, attempt=dict(ATTEMPT))
    assert state == original
    assert payload == payload_original
    assert result["state"] is not state


def test_invalid_attach_returns_state_unchanged() -> None:
    state = {"left": None, "right": None}
    result = attach_trace(state, "left", "not json", attempt=dict(ATTEMPT))
    assert result["ok"] is False
    assert result["attachment"] is None
    assert result["state"] == state
    assert codes(result) == ["malformed_json"]


def test_reattach_replaces() -> None:
    first = attach_trace({}, "left", trace(), attempt=dict(ATTEMPT))
    payload = trace()
    payload["events"] = [{"type": "tool_call", "summary": "new"}]
    second = attach_trace(first["state"], "left", payload, attempt=dict(ATTEMPT))
    assert second["ok"] is True
    assert second["state"]["left"]["event_count"] == 1
    assert second["state"]["left"]["trace"]["events"][0]["summary"] == "new"
    # The first state is untouched.
    assert first["state"]["left"]["event_count"] == 3


def test_attach_to_one_side_leaves_the_other() -> None:
    left = attach_trace({}, "left", trace(), attempt=dict(ATTEMPT))
    right = attach_trace(left["state"], "right", trace(), attempt=dict(ATTEMPT))
    assert set(right["state"]) == {"left", "right"}
    assert right["state"]["left"] is left["state"]["left"]


def test_attach_identity_mismatch_refused() -> None:
    attempt = dict(ATTEMPT)
    attempt["job_id"] = "job-2"
    result = attach_trace({}, "left", trace(), attempt=attempt)
    assert result["ok"] is False
    assert result["state"] == {}
    assert codes(result) == ["identity_mismatch"]


def test_remove_trace_is_pure_and_clears_the_side() -> None:
    attached = attach_trace({}, "left", trace(), attempt=dict(ATTEMPT))["state"]
    original = deepcopy(attached)
    removed = remove_trace(attached, "left")
    assert attached == original
    assert removed["left"] is None
    assert removed is not attached


def test_remove_trace_keeps_the_other_side() -> None:
    state = attach_trace({}, "left", trace(), attempt=dict(ATTEMPT))["state"]
    state = attach_trace(state, "right", trace(), attempt=dict(ATTEMPT))["state"]
    removed = remove_trace(state, "left")
    assert removed["left"] is None
    assert removed["right"]["side"] == "right"


def test_remove_trace_on_empty_state() -> None:
    assert remove_trace({}, "left") == {}
    assert remove_trace(None, "left") == {}


def test_original_jobs_stay_unchanged() -> None:
    """The attempt a trace is checked against is never mutated (#123)."""
    attempt = deepcopy(ATTEMPT_122)
    original = deepcopy(attempt)
    validate_trace(trace(), attempt=attempt)
    attach_trace({}, "left", trace(), attempt=attempt)
    assert attempt == original


def test_evidence_label_constant() -> None:
    assert EVIDENCE_LABEL == "user-supplied"
    assert ATTACHMENT_SOURCE == "browser_attachment"
