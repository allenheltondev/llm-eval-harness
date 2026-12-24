"""A user-supplied trace attached to a compared attempt (#123)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from copy import deepcopy
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.agentjobs.trajectory import normalize_native_run, normalize_updraft_job
from nimbus.agentjobs.trajectory_trace import (
    MAX_EVENTS,
    MAX_TRACE_BYTES,
    TRACE_FORMAT,
    TRACE_VERSION,
    attach_trace,
    example_trace,
    remove_trace,
    validate_trace,
)
from nimbus.errors import register_exception_handlers
from nimbus.routers import agent_jobs

BASE_SHA = "a" * 40
#: What a flat attempt records.
ATTEMPT = {
    "job_id": "job-1",
    "stack": "prod",
    "case_id": "case-1",
    "trial": 2,
    "revision": BASE_SHA,
}


def trace(events: list[Any] | None = None, **attempt: Any) -> dict[str, Any]:
    return {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": attempt,
        "events": [{"type": "command"}] if events is None else events,
    }


def codes(problems: list[dict[str, str]]) -> set[str]:
    return {problem["code"] for problem in problems}


def assert_refused(result: dict[str, Any], code: str) -> None:
    assert result["ok"] is False
    assert result["trace"] is None
    assert result["event_count"] == 0
    assert result["evidence_label"] == "user-supplied"
    assert code in codes(result["errors"])


def test_contract_constants() -> None:
    assert (TRACE_FORMAT, TRACE_VERSION) == ("nimbus.trajectory-trace", 1)
    assert (MAX_TRACE_BYTES, MAX_EVENTS) == (1048576, 5000)


@pytest.mark.parametrize("encode", [lambda t: t, json.dumps, lambda t: json.dumps(t).encode()])
def test_the_example_is_valid_as_dict_text_or_bytes(encode) -> None:
    result = validate_trace(encode(example_trace()), attempt=ATTEMPT)
    assert result["ok"] is True
    assert result["errors"] == [] and result["warnings"] == []
    assert result["event_count"] == len(example_trace()["events"])
    assert result["trace"] == example_trace()
    assert result["evidence_label"] == "user-supplied"


def test_only_display_fields_are_kept_in_event_order() -> None:
    events = [
        {
            "id": "b",
            "action": "edit",
            "path": "a.py",
            "input": {"token": "in"},
            "output": "out",
            "arguments": ["args"],
            "command": "rm -rf /",
            "extra": "unknown",
        },
        {"id": "a", "type": "read", "duration_ms": 0, "timestamp": "2026-01-02T03:04:05.5+01:00"},
    ]
    payload = trace(events)
    before = deepcopy(payload)
    result = validate_trace(payload)
    assert result["trace"]["events"] == [
        {"id": "b", "action": "edit", "path": "a.py"},
        {"id": "a", "type": "read", "timestamp": "2026-01-02T03:04:05.5+01:00", "duration_ms": 0},
    ]
    assert payload == before


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("api_key=abc123", "abc123"),
        ("password: 'two words'", "words"),
        ("set secret=Bearer qrs789", "qrs789"),
        ("token=ab,cd;ef", "cd;ef"),
        ("AWS_SECRET_ACCESS_KEY=wJal/x+y", "wJal"),
        ('{"api_key": "xyz"}', "xyz"),
        ('password="unterminated', "unterminated"),
        ("Authorization: Bearer eyJ.a.b", "eyJ"),
        ("Authorization: token ghp_abc", "ghp_abc"),
        ("sent Bearer qrs789 along", "qrs789"),
        ("used sk-proj-AbC_123", "AbC_123"),
    ],
)
def test_secrets_in_kept_text_are_redacted(text: str, secret: str) -> None:
    event = {field: text for field in ("id", "type", "action", "target", "path", "status")}
    result = validate_trace(trace([{**event, "summary": text}]))
    assert result["ok"] is True
    for value in result["trace"]["events"][0].values():
        assert secret not in value
        assert "[redacted]" in value


def test_ordinary_text_is_not_redacted() -> None:
    summary = "task-runner counted input_tokens=5 and found no risk-free path"
    result = validate_trace(trace([{"type": "note", "summary": summary}]))
    assert result["trace"]["events"][0]["summary"] == summary


@pytest.mark.parametrize(
    "payload",
    [b"{not json", "", b"\xff\xfe", "[" * 100_000, '{"a": NaN}', 42, None, {"a": {1, 2}}],
)
def test_unreadable_payloads(payload: Any) -> None:
    assert_refused(validate_trace(payload), "malformed_json")


@pytest.mark.parametrize("payload", ["[]", '"text"', {}, {"format": "other", "version": 1}])
def test_unsupported_format(payload: Any) -> None:
    assert_refused(validate_trace(payload), "unsupported_format")


@pytest.mark.parametrize("version", [2, 0, "1", 1.0, True, None])
def test_unsupported_version(version: Any) -> None:
    assert_refused(validate_trace({**trace(), "version": version}), "unsupported_version")


def test_size_limit_is_in_bytes_for_every_payload_kind() -> None:
    payload = trace([{"type": "note", "summary": "é" * 100}])
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    size = len(text.encode())
    for form in (payload, text, text.encode()):
        assert validate_trace(form, max_bytes=size)["ok"] is True
        assert_refused(validate_trace(form, max_bytes=size - 1), "oversized")
    assert_refused(validate_trace(b" " * (MAX_TRACE_BYTES + 1)), "oversized")


def test_event_count_limit() -> None:
    events = [{"type": "a"}] * 3
    assert validate_trace(trace(events), max_events=3)["ok"] is True
    assert_refused(validate_trace(trace(events), max_events=2), "too_many_events")


@pytest.mark.parametrize(
    "events",
    [
        [],
        "events",
        {"type": "a"},
        ["text"],
        [{"path": "a.py"}],
        [{"type": "  "}],
        [{"type": 3}],
        [{"type": "a", "summary": {"nested": True}}],
        [{"type": "a", "summary": "\ud800"}],
        [{"type": "a", "id": ["x"]}],
        [{"type": "a", "id": "x"}, {"type": "b", "id": "x"}],
        [{"type": "a", "id": 1}, {"type": "b", "id": "1"}],
        [{"type": "a", "duration_ms": -1}],
        [{"type": "a", "duration_ms": "5"}],
        [{"type": "a", "duration_ms": True}],
        [{"type": "a", "timestamp": "yesterday"}],
        [{"type": "a", "timestamp": "2026-13-01T00:00:00Z"}],
        [{"type": "a", "timestamp": "2026-01-01x10:00"}],
        [{"type": "a", "timestamp": 1760000000}],
    ],
)
def test_malformed_events(events: Any) -> None:
    # As file text, so a lone surrogate arrives the way a file would spell it.
    assert_refused(validate_trace(json.dumps({**trace(), "events": events})), "malformed_event")


def test_non_finite_durations_are_refused() -> None:
    text = json.dumps(trace([{"type": "a", "duration_ms": 5}])).replace(": 5", ": 1e999")
    assert_refused(validate_trace(text), "malformed_event")


def test_a_long_list_of_problems_is_cut_short() -> None:
    result = validate_trace(trace([{}] * 100))
    assert len(result["errors"]) == 20


def test_matching_identifiers_are_kept() -> None:
    result = validate_trace(trace(**ATTEMPT, other="dropped"), attempt=ATTEMPT)
    assert result["ok"] is True and result["warnings"] == []
    assert result["trace"]["attempt"] == ATTEMPT


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("job_id", "job-2"),
        ("stack", "staging"),
        ("case_id", "case-2"),
        ("trial", 3),
        ("revision", "b" * 40),
        ("trial", True),
        ("case_id", ["case-1"]),
        ("stack", ""),
    ],
)
def test_a_contradicting_identifier_rejects(field: str, value: Any) -> None:
    result = validate_trace(trace(**{field: value}), attempt=ATTEMPT)
    assert_refused(result, "identity_mismatch")
    assert result["errors"][0]["path"] == f"attempt.{field}"


def test_attempt_block_must_be_an_object() -> None:
    assert_refused(validate_trace({**trace(), "attempt": []}), "identity_mismatch")
    assert validate_trace({**trace(), "attempt": None})["ok"] is True


def test_identifiers_the_attempt_lacks_warn_and_never_reject() -> None:
    for attempt in (None, {}):
        result = validate_trace(trace(**ATTEMPT), attempt=attempt)
        assert result["ok"] is True
        assert codes(result["warnings"]) == {"unverifiable_identifier"}
        assert len(result["warnings"]) == 5


def test_identity_of_a_normalized_job_attempt() -> None:
    job = {
        "id": "prod#job-1",
        "stack": "prod",
        "tags": {"task_id": "case-1", "trial": 2},
        "ran": {"base_sha": BASE_SHA},
    }
    normalized = normalize_updraft_job(job)
    for attempt in (normalized, {**normalized, "stack": "prod"}):
        assert validate_trace(trace(**ATTEMPT), attempt=attempt)["warnings"] == []
        assert validate_trace(trace(job_id="prod#job-1"), attempt=attempt)["ok"] is True
        assert_refused(
            validate_trace(trace(stack="other"), attempt=attempt), "identity_mismatch"
        )


def test_identity_of_a_native_run_attempt() -> None:
    normalized = normalize_native_run({"id": "run-1", "config": {}})
    result = validate_trace(trace(job_id="run-1", stack="prod", trial=1), attempt=normalized)
    assert result["ok"] is True
    assert [w["path"] for w in result["warnings"]] == ["attempt.stack", "attempt.trial"]


def test_attach_replace_and_remove_leave_inputs_unchanged() -> None:
    empty = {"left": None, "right": None}
    attempt = deepcopy(ATTEMPT)
    payload = trace([{"type": "first"}], job_id="job-1")
    first = attach_trace(empty, "left", payload, attempt=attempt)
    assert first["ok"] is True
    assert first["attachment"] == {
        "evidence_label": "user-supplied",
        "source": "browser_attachment",
        "side": "left",
        "trace": validate_trace(payload, attempt=attempt)["trace"],
        "event_count": 1,
        "warnings": [],
    }
    assert first["state"] == {"left": first["attachment"], "right": None}
    assert empty == {"left": None, "right": None}
    assert attempt == ATTEMPT

    held = deepcopy(first["state"])
    second = attach_trace(first["state"], "left", trace([{"type": "second"}]))
    assert second["state"]["left"]["trace"]["events"] == [{"type": "second"}]
    assert first["state"] == held

    refused = attach_trace(second["state"], "left", trace(job_id="job-9"), attempt=attempt)
    assert refused["ok"] is False and refused["attachment"] is None
    assert refused["state"] == second["state"]
    assert codes(refused["errors"]) == {"identity_mismatch"}

    removed = remove_trace(second["state"], "left")
    assert removed == {"left": None, "right": None}
    assert second["state"]["left"] is not None


def test_an_unknown_side_is_a_programming_error() -> None:
    with pytest.raises(ValueError):
        attach_trace({}, "middle", example_trace())
    with pytest.raises(ValueError):
        remove_trace({}, "middle")


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(agent_jobs.router, prefix="/api/v1")
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


async def test_routes_offer_the_example_and_check_a_file(client: httpx.AsyncClient) -> None:
    example = await client.get("/api/v1/agent-jobs/trajectory-trace/example")
    assert example.status_code == 200
    assert example.json() == example_trace()

    query = {"attempt_id": "prod#job-1", "case_id": "case-1", "trial": "2", "revision": BASE_SHA}
    response = await client.post(
        "/api/v1/agent-jobs/trajectory-trace",
        params=query,
        content=json.dumps(trace(**ATTEMPT)).encode(),
    )
    assert response.status_code == 200
    assert response.json()["ok"] is True and response.json()["warnings"] == []

    response = await client.post(
        "/api/v1/agent-jobs/trajectory-trace",
        params={**query, "trial": "1"},
        content=json.dumps(trace(**ATTEMPT)).encode(),
    )
    assert_refused(response.json(), "identity_mismatch")


async def test_route_stops_reading_an_oversized_file(client: httpx.AsyncClient) -> None:
    sent: list[int] = []

    async def chunks() -> AsyncIterator[bytes]:
        for index in range(100):
            sent.append(index)
            yield b" " * 65536

    response = await client.post("/api/v1/agent-jobs/trajectory-trace", content=chunks())
    assert_refused(response.json(), "oversized")
