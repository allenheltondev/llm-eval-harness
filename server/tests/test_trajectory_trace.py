"""User-supplied coding traces for a compared attempt (#123)."""

from __future__ import annotations

import json
import time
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
from tests.test_trajectory_compare import BASE_SHA, updraft_job

FLAT = {"job_id": "job-1", "stack": "prod", "case_id": "case-115", "trial": 2, "revision": BASE_SHA}


def trace(events: Any = None, **attempt: Any) -> dict[str, Any]:
    return {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": attempt,
        "events": [{"type": "file_read"}] if events is None else events,
    }


def normalized_attempt() -> dict[str, Any]:
    return {**normalize_updraft_job(updraft_job()), "stack": "prod"}


def refusal(payload: Any, **kwargs: Any) -> str:
    result = validate_trace(payload, **kwargs)
    assert result["ok"] is False
    assert result["trace"] is None
    assert result["event_count"] == 0
    assert result["evidence_label"] == "user-supplied"
    assert len(result["errors"]) == 1
    return result["errors"][0]["code"]


def test_the_contract_constants() -> None:
    assert (TRACE_FORMAT, TRACE_VERSION) == ("nimbus.trajectory-trace", 1)
    assert (MAX_TRACE_BYTES, MAX_EVENTS) == (1048576, 5000)


@pytest.mark.parametrize("encode", [lambda t: t, json.dumps, lambda t: json.dumps(t).encode()])
def test_the_example_is_valid_in_every_payload_form(encode) -> None:
    result = validate_trace(encode(example_trace()))
    assert result["ok"] is True
    assert result["errors"] == []
    assert result["event_count"] == 3
    assert result["trace"] == example_trace()
    # With no attempt given, nothing declared could be checked.
    assert {w["code"] for w in result["warnings"]} == {"unverifiable_identifier"}


def test_a_byte_order_mark_is_tolerated() -> None:
    assert validate_trace(json.dumps(trace()).encode("utf-8-sig"))["ok"] is True


@pytest.mark.parametrize(
    "payload",
    [
        b"\xff\xfe\x00",
        "not json",
        '{"format": NaN}',
        "[" * 100_000,
        None,
        ["a"],
        {"format": {1, 2}},
        {"format": float("inf")},
    ],
)
def test_unparseable_payloads_are_malformed_json(payload: Any) -> None:
    assert refusal(payload) == "malformed_json"


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ("[]", "unsupported_format"),
        ({"version": 1}, "unsupported_format"),
        ({**trace(), "format": "other"}, "unsupported_format"),
        ({**trace(), "attempt": "job-1"}, "unsupported_format"),
        ({**trace(), "version": 2}, "unsupported_version"),
        ({**trace(), "version": True}, "unsupported_version"),
        ({**trace(), "version": "1"}, "unsupported_version"),
    ],
)
def test_wrong_format_or_version(payload: Any, code: str) -> None:
    assert refusal(payload) == code


def test_size_limit_is_in_bytes_and_applies_to_every_payload_form() -> None:
    big = trace([{"type": "x", "summary": "é" * 100}])
    text = json.dumps(big, ensure_ascii=False, separators=(",", ":"))
    size = len(text.encode())
    for payload in (big, text, text.encode()):
        assert validate_trace(payload, max_bytes=size)["ok"] is True
        assert refusal(payload, max_bytes=size - 1) == "oversized"
    assert refusal(b" " * (MAX_TRACE_BYTES + 1)) == "oversized"


def test_event_limit() -> None:
    events = [{"type": "x"}] * 3
    assert validate_trace(trace(events), max_events=3)["ok"] is True
    assert refusal(trace(events), max_events=2) == "too_many_events"
    assert refusal(trace([{"type": "x"}] * (MAX_EVENTS + 1))) == "too_many_events"


@pytest.mark.parametrize(
    "events",
    [
        [],
        {},
        "events",
        ["not an object"],
        [{}],
        [{"type": " "}],
        [{"type": 3}],
        [{"type": "x", "path": ["a"]}],
        [{"type": "x", "summary": {"text": "hi"}}],
        [{"type": "x", "duration_ms": -1}],
        [{"type": "x", "duration_ms": "5"}],
        [{"type": "x", "duration_ms": True}],
        [{"type": "x", "timestamp": "yesterday"}],
        [{"type": "x", "timestamp": "2026-13-01T00:00:00Z"}],
        [{"type": "x", "timestamp": "2026-01-01x10:00"}],
        [{"type": "x", "timestamp": 1760000000}],
        [{"type": "x", "id": ""}],
        [{"type": "x", "id": 1.5}],
        [{"type": "x", "id": "a"}, {"type": "y", "id": "a"}],
        [{"type": "x", "id": 1}, {"type": "y", "id": "1"}],
    ],
)
def test_malformed_events_refuse_the_whole_file(events: Any) -> None:
    assert refusal(trace(events)) == "malformed_event"


def test_an_overflowing_duration_is_refused() -> None:
    body = json.dumps(trace([{"type": "x", "duration_ms": 0}])).replace(": 0}", ": 1e999}")
    assert refusal(body) == "malformed_event"


@pytest.mark.parametrize(
    "timestamp",
    ["2026-01-01", "2026-01-01T10:00Z", "2026-01-01T10:00:00.123456+05:30"],
)
def test_iso_8601_timestamps_are_accepted(timestamp: str) -> None:
    assert validate_trace(trace([{"type": "x", "timestamp": timestamp}]))["ok"] is True


def test_only_display_fields_survive_in_order() -> None:
    result = validate_trace(
        trace(
            [
                {
                    "summary": "second",
                    "action": "run",
                    "id": "b",
                    "input": {"password": "hunter2"},
                    "output": "raw output",
                    "arguments": ["--x"],
                    "command": "rm -rf /",
                    "extra": 1,
                    "status": None,
                },
                {"type": "read", "id": 7, "duration_ms": 0},
            ]
        )
    )
    assert result["trace"]["events"] == [
        {"id": "b", "action": "run", "summary": "second"},
        {"id": "7", "type": "read", "duration_ms": 0},
    ]
    assert "hunter2" not in json.dumps(result)
    assert "rm -rf" not in json.dumps(result)


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("api_key=abc123", "abc123"),
        ("API-KEY: abc123", "abc123"),
        ("password=hunter2&next=1", "hunter2"),
        ('{"password": "two words"}', "two words"),
        ("client_secret='shh'", "shh"),
        ("AWS_SECRET_ACCESS_KEY=wJalrXUtn", "wJalrXUtn"),
        ("access_token = abc.def", "abc.def"),
        ("login --password hunter2", "hunter2"),
        ("Authorization: Bearer abc.def-ghi", "abc.def-ghi"),
        ("Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
        ("sent Bearer eyJhbGciOi", "eyJhbGciOi"),
        ("key sk-proj-abc123XYZ", "sk-proj-abc123XYZ"),
        ("clone https://user:pa55@example.com/r.git", "pa55"),
    ],
)
def test_secrets_are_redacted_from_every_kept_string(text: str, secret: str) -> None:
    event = {field: text for field in ("type", "action", "target", "path", "status", "summary")}
    result = validate_trace(trace([{**event, "id": text}], case_id=text))
    assert result["ok"] is True
    assert secret not in json.dumps(result)
    assert "[redacted]" in result["trace"]["events"][0]["summary"]
    assert "[redacted]" in result["trace"]["attempt"]["case_id"]


def test_ordinary_text_is_left_alone() -> None:
    text = "input_tokens: 500 in the task-runner; see https://example.com/a?b=1"
    result = validate_trace(trace([{"type": "x", "summary": text}]))
    assert result["trace"]["events"][0]["summary"] == text


def test_distinct_ids_that_redact_alike_are_not_duplicates() -> None:
    events = [{"type": "x", "id": "sk-aaaa"}, {"type": "x", "id": "sk-bbbb"}]
    assert validate_trace(trace(events))["ok"] is True


def test_a_long_adversarial_string_is_checked_quickly() -> None:
    text = "token_" * 100_000 + "a://a:" * 20_000
    started = time.monotonic()
    assert validate_trace(trace([{"type": "x", "summary": text}]))["ok"] is True
    assert time.monotonic() - started < 10


def test_a_lone_surrogate_cannot_break_the_response() -> None:
    body = json.dumps(trace([{"type": "x", "summary": "\ud800"}]))
    result = validate_trace(body)
    assert result["ok"] is True
    json.dumps(result, ensure_ascii=False).encode("utf-8")


@pytest.mark.parametrize("attempt", [FLAT, normalized_attempt()], ids=["flat", "normalized"])
def test_matching_identifiers_are_accepted_without_warnings(attempt: dict[str, Any]) -> None:
    before = deepcopy(attempt)
    result = validate_trace(trace(**FLAT), attempt=attempt)
    assert result["ok"] is True
    assert result["warnings"] == []
    assert result["trace"]["attempt"] == FLAT
    assert attempt == before


def test_a_job_attempt_id_names_its_stack_and_job() -> None:
    attempt = normalize_updraft_job(updraft_job())
    for job_id in ("job-1", "prod#job-1"):
        result = validate_trace(trace(job_id=job_id, stack="prod"), attempt=attempt)
        assert result["ok"] is True
        assert result["warnings"] == []


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("job_id", "job-2"),
        ("stack", "staging"),
        ("case_id", "case-999"),
        ("trial", 1),
        ("trial", "2"),
        ("revision", "b" * 40),
        ("revision", BASE_SHA[:7]),
        ("job_id", {"id": "job-1"}),
        ("case_id", ""),
    ],
)
def test_a_mismatched_identifier_refuses(name: str, value: Any) -> None:
    result = validate_trace(trace(**{name: value}), attempt=normalized_attempt())
    assert result["ok"] is False
    assert [(e["code"], e["path"]) for e in result["errors"]] == [
        ("identity_mismatch", f"attempt.{name}")
    ]


def test_identifiers_the_attempt_lacks_only_warn() -> None:
    attempt = normalize_native_run({"id": "run-1", "model_id": "m"})
    result = validate_trace(trace(**{**FLAT, "job_id": "run-1"}), attempt=attempt)
    assert result["ok"] is True
    assert {(w["code"], w["path"]) for w in result["warnings"]} == {
        ("unverifiable_identifier", f"attempt.{name}")
        for name in ("stack", "case_id", "trial", "revision")
    }


def test_a_trace_naming_nothing_says_so() -> None:
    payload = trace()
    del payload["attempt"]
    result = validate_trace(payload, attempt=FLAT)
    assert result["ok"] is True
    assert [w["code"] for w in result["warnings"]] == ["unverifiable_identifier"]


def test_attach_replace_and_remove_are_pure() -> None:
    job = updraft_job()
    attempt = normalize_updraft_job(job)
    originals = deepcopy((job, attempt))
    state: dict[str, Any] = {"left": None, "right": None}
    payload = trace(job_id="job-1")

    first = attach_trace(state, "left", payload, attempt=attempt)
    assert first["ok"] is True
    assert state == {"left": None, "right": None}
    assert first["state"]["right"] is None
    assert first["state"]["left"] == first["attachment"]
    assert {**first["attachment"], "trace": None, "warnings": []} == {
        "evidence_label": "user-supplied",
        "source": "browser_attachment",
        "side": "left",
        "trace": None,
        "event_count": 1,
        "warnings": [],
    }

    replaced = attach_trace(
        first["state"], "left", trace([{"type": "a"}, {"type": "b"}]), attempt=attempt
    )
    assert replaced["state"]["left"]["event_count"] == 2
    assert first["state"]["left"]["event_count"] == 1

    refused = attach_trace(replaced["state"], "left", trace(job_id="nope"), attempt=attempt)
    assert refused["ok"] is False
    assert refused["attachment"] is None
    assert refused["state"] == replaced["state"]

    removed = remove_trace(replaced["state"], "left")
    assert removed == {"left": None, "right": None}
    assert replaced["state"]["left"] is not None
    assert (job, attempt) == originals
    assert payload == trace(job_id="job-1")


def test_an_empty_state_and_an_unknown_side() -> None:
    assert remove_trace(None, "right") == {"left": None, "right": None}
    with pytest.raises(ValueError):
        attach_trace({}, "middle", trace())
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


URL = "/api/v1/agent-jobs/trajectory-trace"
QUERY = {
    "side": "right",
    "attempt_id": "prod#job-1",
    "task_id": "case-115",
    "trial": 2,
    "starting_revision": BASE_SHA,
}


async def test_the_example_route_is_not_taken_for_a_job_id(client: httpx.AsyncClient) -> None:
    response = await client.get(f"{URL}/example")
    assert response.status_code == 200
    assert response.json() == example_trace()


async def test_the_check_route_returns_an_attachment(client: httpx.AsyncClient) -> None:
    response = await client.post(URL, params=QUERY, content=json.dumps(trace(**FLAT)))
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["attachment"]["side"] == "right"
    assert body["attachment"]["evidence_label"] == "user-supplied"
    assert body["warnings"] == []


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (b"{", "malformed_json"),
        (b" " * (MAX_TRACE_BYTES * 2), "oversized"),
        (json.dumps(trace(trial=3)).encode(), "identity_mismatch"),
    ],
    ids=["malformed", "oversized", "mismatched"],
)
async def test_the_check_route_refuses(
    client: httpx.AsyncClient, content: bytes, code: str
) -> None:
    response = await client.post(URL, params=QUERY, content=content)
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["attachment"] is None
    assert body["errors"][0]["code"] == code


async def test_the_check_route_needs_a_side(client: httpx.AsyncClient) -> None:
    response = await client.post(URL, content=b"{}")
    assert response.status_code == 422
