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

REVISION = "0123456789abcdef0123456789abcdef01234567"


def trace(**overrides: Any) -> dict[str, Any]:
    """A valid trace, with overrides merged at the top level."""
    payload = example_trace()
    payload.update(overrides)
    return payload


def codes(result: dict[str, Any]) -> list[str]:
    return [error["code"] for error in result["errors"]]


def warning_codes(result: dict[str, Any]) -> list[str]:
    return [warning["code"] for warning in result["warnings"]]


# --------------------------------------------------------------------------- #
# The example
# --------------------------------------------------------------------------- #


def test_example_trace_is_valid_and_round_trips_unchanged():
    example = example_trace()
    result = validate_trace(example)
    assert result["ok"] is True
    assert result["errors"] == []
    assert result["warnings"] == []
    assert result["trace"] == example
    assert result["event_count"] == len(example["events"])
    assert result["evidence_label"] == "user-supplied"


def test_example_trace_declares_the_format_and_version():
    example = example_trace()
    assert example["format"] == TRACE_FORMAT == "nimbus.trajectory-trace"
    assert example["version"] == TRACE_VERSION == 1


def test_example_trace_is_a_fresh_dict_each_call():
    first = example_trace()
    first["events"].clear()
    assert example_trace()["events"]


# --------------------------------------------------------------------------- #
# Payload shapes
# --------------------------------------------------------------------------- #


def test_bytes_and_str_payloads_validate_like_dicts():
    example = example_trace()
    assert validate_trace(json.dumps(example).encode("utf-8"))["ok"] is True
    assert validate_trace(json.dumps(example))["ok"] is True
    assert validate_trace(bytearray(json.dumps(example).encode("utf-8")))["ok"] is True


def test_a_dict_payload_is_never_aliased_or_mutated():
    example = example_trace()
    snapshot = deepcopy(example)
    result = validate_trace(example)
    assert example == snapshot
    result["trace"]["events"].clear()
    assert example == snapshot


# --------------------------------------------------------------------------- #
# Refusals
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "payload",
    [
        b"x" * (MAX_TRACE_BYTES + 1),
        "x" * (MAX_TRACE_BYTES + 1),
    ],
)
def test_oversized_payloads_are_refused(payload):
    result = validate_trace(payload)
    assert result["ok"] is False
    assert result["trace"] is None
    assert codes(result) == ["oversized"]


def test_oversized_dict_payload_is_refused():
    result = validate_trace(trace(events=[{"type": "t", "summary": "x" * MAX_TRACE_BYTES}]))
    assert codes(result) == ["oversized"]


def test_the_byte_limit_is_adjustable():
    result = validate_trace(json.dumps(example_trace()), max_bytes=10)
    assert codes(result) == ["oversized"]


@pytest.mark.parametrize(
    "payload",
    [
        "{not json",
        b"\xff\xfe{}",
        "[1, 2, 3]",
        '"just a string"',
        42,
        None,
        {"format": TRACE_FORMAT, "version": 1, "events": [{"type": "t"}], "bad": {1, 2}},
    ],
)
def test_malformed_json_is_refused(payload):
    result = validate_trace(payload)
    assert result["ok"] is False
    assert result["trace"] is None
    assert codes(result) == ["malformed_json"]


def test_wrong_format_is_refused():
    result = validate_trace(trace(format="some.other-format"))
    assert codes(result) == ["unsupported_format"]
    assert result["trace"] is None


def test_missing_format_is_refused():
    payload = trace()
    del payload["format"]
    assert codes(validate_trace(payload)) == ["unsupported_format"]


@pytest.mark.parametrize("version", [2, 0, "1", 1.0, True, None])
def test_unsupported_versions_are_refused(version):
    result = validate_trace(trace(version=version))
    assert codes(result) == ["unsupported_version"]
    assert result["trace"] is None


@pytest.mark.parametrize("events", [[], {}, "events", None, 5])
def test_empty_or_non_list_events_are_malformed(events):
    result = validate_trace(trace(events=events))
    assert codes(result) == ["malformed_event"]
    assert result["trace"] is None


def test_too_many_events_are_refused():
    result = validate_trace(trace(events=[{"type": "t"}] * (MAX_EVENTS + 1)))
    assert codes(result) == ["too_many_events"]
    assert result["trace"] is None
    assert result["event_count"] == MAX_EVENTS + 1


def test_the_event_limit_is_adjustable():
    result = validate_trace(trace(), max_events=2)
    assert codes(result) == ["too_many_events"]


@pytest.mark.parametrize(
    "event",
    [
        "not an object",
        42,
        [],
        {"id": "ev-1"},
        {"type": ""},
        {"type": 42},
        {"action": None},
        {"type": "t", "duration_ms": -1},
        {"type": "t", "duration_ms": "12"},
        {"type": "t", "duration_ms": True},
        {"type": "t", "timestamp": "yesterday"},
        {"type": "t", "timestamp": 1710000000},
        {"type": "t", "timestamp": ""},
    ],
)
def test_malformed_events_are_refused(event):
    result = validate_trace(trace(events=[event]))
    assert result["ok"] is False
    assert result["trace"] is None
    assert codes(result) == ["malformed_event"]
    assert result["errors"][0]["path"].startswith("events[0]")


def test_duplicate_event_ids_are_refused():
    result = validate_trace(trace(events=[{"type": "t", "id": "ev"}, {"action": "a", "id": "ev"}]))
    assert codes(result) == ["malformed_event"]
    assert "events[1]" in result["errors"][0]["path"]


def test_distinct_ids_and_missing_ids_are_fine():
    result = validate_trace(
        trace(events=[{"type": "t", "id": "a"}, {"type": "t"}, {"type": "t", "id": "b"}])
    )
    assert result["ok"] is True


def test_several_bad_events_are_all_reported():
    result = validate_trace(
        trace(
            events=[
                {"type": "t", "duration_ms": -1},
                {"type": "t", "timestamp": "nope"},
            ]
        )
    )
    assert codes(result) == ["malformed_event", "malformed_event"]
    assert [error["path"] for error in result["errors"]] == [
        "events[0].duration_ms",
        "events[1].timestamp",
    ]


def test_a_non_object_attempt_declaration_is_refused():
    result = validate_trace(trace(attempt="job-1"))
    assert result["ok"] is False
    assert result["trace"] is None


# --------------------------------------------------------------------------- #
# Identity checking
# --------------------------------------------------------------------------- #


def attempt_context(**overrides: Any) -> dict[str, Any]:
    """The #122 shape: identity beside stack and starting_revision."""
    context = {
        "identity": {
            "attempt_id": "example-job-1",
            "task_id": "example-case-1",
            "trial": 1,
        },
        "stack": "example-stack",
        "starting_revision": REVISION,
    }
    context.update(overrides)
    return context


def test_matching_identators_pass_without_warnings():
    result = validate_trace(example_trace(), attempt=attempt_context())
    assert result["ok"] is True
    assert result["warnings"] == []


def test_flat_attempt_context_is_checked():
    flat = {
        "job_id": "example-job-1",
        "stack": "example-stack",
        "case_id": "example-case-1",
        "trial": 1,
        "revision": REVISION,
    }
    assert validate_trace(example_trace(), attempt=flat)["ok"] is True


@pytest.mark.parametrize(
    ("field", "declared", "available"),
    [
        ("job_id", "example-job-1", "other-job"),
        ("stack", "example-stack", "other-stack"),
        ("case_id", "example-case-1", "other-case"),
        ("trial", 1, 2),
        ("revision", REVISION, "f" * 40),
    ],
)
def test_mismatched_identifiers_are_refused(field, declared, available):
    payload = trace(attempt={field: declared})
    result = validate_trace(payload, attempt={field: available})
    assert result["ok"] is False
    assert result["trace"] is None
    assert codes(result) == ["identity_mismatch"]
    assert result["errors"][0]["path"] == f"attempt.{field}"


def test_mismatch_in_the_122_shape_is_refused():
    context = attempt_context()
    context["identity"]["attempt_id"] = "other-job"
    result = validate_trace(trace(attempt={"job_id": "example-job-1"}), attempt=context)
    assert codes(result) == ["identity_mismatch"]


def test_unavailable_identifiers_warn_but_never_refuse():
    # A native run records no starting revision and no stack.
    context = {"identity": {"attempt_id": "run-1", "task_id": None, "trial": None}}
    result = validate_trace(
        trace(attempt={"job_id": "run-1", "stack": "s", "revision": REVISION}),
        attempt=context,
    )
    assert result["ok"] is True
    assert result["trace"] is not None
    assert warning_codes(result) == ["unverifiable_identifier", "unverifiable_identifier"]
    paths = [warning["path"] for warning in result["warnings"]]
    assert paths == ["attempt.stack", "attempt.revision"]


def test_no_attempt_context_means_no_identity_checking():
    result = validate_trace(trace(attempt={"job_id": "anything"}))
    assert result["ok"] is True
    assert result["warnings"] == []


def test_undeclared_identifiers_are_not_checked():
    result = validate_trace(trace(attempt={}), attempt={"job_id": "other"})
    assert result["ok"] is True
    assert result["warnings"] == []


def test_trial_compares_across_int_and_str():
    result = validate_trace(trace(attempt={"trial": "1"}), attempt={"trial": 1})
    assert result["ok"] is True


# --------------------------------------------------------------------------- #
# Normalization: allowlist, order, redaction
# --------------------------------------------------------------------------- #


def test_normalized_events_keep_only_allowlisted_fields_in_original_order():
    event = {
        "summary": "did a thing",
        "type": "tool_call",
        "id": "ev-1",
        "input": {"path": "a.py"},
        "output": "raw output",
        "arguments": {"x": 1},
        "command": "rm -rf /",
        "unknown": "dropped",
        "duration_ms": 5,
    }
    result = validate_trace(trace(events=[event]))
    assert result["ok"] is True
    normalized = result["trace"]["events"][0]
    assert list(normalized.keys()) == ["summary", "type", "id", "duration_ms"]
    assert normalized["summary"] == "did a thing"


def test_event_order_is_preserved():
    events = [{"type": "t", "id": f"ev-{index}"} for index in range(5)]
    result = validate_trace(trace(events=events))
    assert [event["id"] for event in result["trace"]["events"]] == [
        f"ev-{index}" for index in range(5)
    ]


def test_nested_values_are_dropped_from_kept_fields():
    result = validate_trace(trace(events=[{"type": "t", "summary": {"text": "sk-hidden"}}]))
    assert result["ok"] is True
    assert result["trace"]["events"][0] == {"type": "t"}


@pytest.mark.parametrize(
    ("raw", "kept"),
    [
        ("password=hunter2", "password=[redacted]"),
        ("api_key=abc123", "api_key=[redacted]"),
        ("secret=s3cr3t", "secret=[redacted]"),
        ("token=tok123", "token=[redacted]"),
        ("Authorization: Bearer qwe123", "Authorization: Bearer [redacted]"),
        ("Bearer qwe123", "Bearer [redacted]"),
        ("sk-abc123", "[redacted]"),
        ("key sk-proj-abc123 done", "key [redacted] done"),
    ],
)
def test_secret_patterns_are_redacted_in_kept_strings(raw, kept):
    result = validate_trace(trace(events=[{"type": "t", "summary": raw}]))
    assert result["ok"] is True
    summary = result["trace"]["events"][0]["summary"]
    assert summary == kept
    assert "[redacted]" in summary


def test_no_secret_survives_anywhere_in_the_normalized_trace():
    payload = trace(
        attempt={"job_id": "example-job-1"},
        events=[
            {
                "type": "t",
                "summary": "token=abc password=hunter2",
                "target": "Bearer xyz",
                "path": "sk-abc123",
                "status": "Authorization: Bearer qwe",
            }
        ],
    )
    result = validate_trace(payload)
    assert result["ok"] is True
    serialized = json.dumps(result["trace"])
    for secret in ("abc", "hunter2", "xyz", "qwe", "sk-abc123"):
        assert secret not in serialized
    assert "[redacted]" in serialized


def test_normalized_trace_keeps_declared_attempt_identifiers():
    result = validate_trace(example_trace())
    assert result["trace"]["attempt"] == example_trace()["attempt"]
    assert result["trace"]["format"] == TRACE_FORMAT
    assert result["trace"]["version"] == TRACE_VERSION


def test_content_is_never_executed():
    # A payload that would do damage if evaluated is inert data.
    payload = trace(
        events=[
            {
                "type": "__import__('os').system('rm -rf /')",
                "summary": "${7*7}",
            }
        ]
    )
    result = validate_trace(payload)
    assert result["ok"] is True
    assert result["trace"]["events"][0]["type"] == "__import__('os').system('rm -rf /')"


# --------------------------------------------------------------------------- #
# Attachment state
# --------------------------------------------------------------------------- #


def test_attach_labels_the_attachment_user_supplied():
    result = attach_trace({"left": None, "right": None}, "left", example_trace())
    assert result["ok"] is True
    attachment = result["attachment"]
    assert attachment["evidence_label"] == EVIDENCE_LABEL == "user-supplied"
    assert attachment["source"] == ATTACHMENT_SOURCE == "browser_attachment"
    assert attachment["side"] == "left"
    assert attachment["event_count"] == len(example_trace()["events"])
    assert attachment["trace"]["format"] == TRACE_FORMAT
    assert attachment["warnings"] == []
    assert result["state"]["left"] == attachment
    assert result["state"]["right"] is None


def test_attach_is_pure_and_the_original_state_is_unchanged():
    state = {"left": None, "right": None}
    result = attach_trace(state, "right", example_trace())
    assert result["ok"] is True
    assert state == {"left": None, "right": None}
    result["state"]["right"]["trace"]["events"].clear()
    assert state == {"left": None, "right": None}


def test_attach_checks_identity_against_the_side_attempt():
    context = attempt_context()
    good = attach_trace({"left": None, "right": None}, "left", example_trace(), attempt=context)
    assert good["ok"] is True
    bad = attach_trace(
        {"left": None, "right": None},
        "left",
        trace(attempt={"job_id": "other-job"}),
        attempt=context,
    )
    assert bad["ok"] is False
    assert codes(bad) == ["identity_mismatch"]
    assert bad["attachment"] is None
    assert bad["state"] == {"left": None, "right": None}


def test_invalid_attach_returns_the_state_unchanged():
    state = {"left": None, "right": None}
    attached = attach_trace(state, "left", example_trace())
    before = deepcopy(attached["state"])
    result = attach_trace(attached["state"], "left", "{not json")
    assert result["ok"] is False
    assert result["attachment"] is None
    assert result["state"] == before
    assert codes(result) == ["malformed_json"]


def test_reattach_replaces_the_previous_attachment():
    state = attach_trace({"left": None, "right": None}, "left", example_trace())["state"]
    other = trace(events=[{"type": "t", "id": "only"}])
    result = attach_trace(state, "left", other)
    assert result["ok"] is True
    assert result["state"]["left"]["event_count"] == 1
    assert result["state"]["left"]["trace"]["events"][0]["id"] == "only"
    # The replaced state is untouched.
    assert state["left"]["event_count"] == len(example_trace()["events"])


def test_attach_rejects_an_unknown_side():
    state = {"left": None, "right": None}
    result = attach_trace(state, "middle", example_trace())
    assert result["ok"] is False
    assert result["attachment"] is None
    assert result["state"] is state


def test_attach_keeps_warnings_with_the_attachment():
    context = {"identity": {"attempt_id": "example-job-1"}}
    result = attach_trace({"left": None, "right": None}, "left", example_trace(), attempt=context)
    assert result["ok"] is True
    assert warning_codes(result) == ["unverifiable_identifier"] * 4
    assert result["attachment"]["warnings"] == result["warnings"]


def test_remove_trace_clears_one_side_purely():
    state = attach_trace({"left": None, "right": None}, "left", example_trace())["state"]
    state = attach_trace(state, "right", example_trace())["state"]
    removed = remove_trace(state, "left")
    assert removed["left"] is None
    assert removed["right"] is not None
    # The input state is unchanged.
    assert state["left"] is not None


def test_remove_trace_with_an_unknown_side_returns_the_state_unchanged():
    state = {"left": None, "right": None}
    assert remove_trace(state, "middle") is state
