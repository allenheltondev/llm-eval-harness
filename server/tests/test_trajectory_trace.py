"""User-supplied trajectory traces (#123)."""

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

BASE_SHA = "a" * 40

JOB: dict[str, Any] = {
    "id": "prod#job-1",
    "stack": "prod",
    "job_id": "job-1",
    "kind": "implement",
    "tags": {"benchmark_id": "bench-1", "task_id": "case-115", "team": "claude", "trial": 2},
    "ran": {"base_sha": BASE_SHA},
}

IDENTIFIERS = {
    "job_id": "job-1",
    "stack": "prod",
    "case_id": "case-115",
    "trial": 2,
    "revision": BASE_SHA,
}


def trace(events: list[Any] | None = None, **attempt: Any) -> dict[str, Any]:
    return {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": attempt,
        "events": [{"type": "file_read"}] if events is None else events,
    }


def codes(entries: list[dict[str, str]]) -> list[str]:
    return [entry["code"] for entry in entries]


def refused(result: dict[str, Any], code: str) -> None:
    assert result["ok"] is False
    assert result["trace"] is None
    assert result["event_count"] == 0
    assert result["evidence_label"] == "user-supplied"
    assert code in codes(result["errors"])


def test_the_example_is_valid_as_data_text_and_bytes() -> None:
    example = example_trace()
    text = json.dumps(example)
    for payload in (example, text, text.encode(), b"\xef\xbb\xbf" + text.encode()):
        result = validate_trace(payload, attempt=normalize_updraft_job(JOB))
        assert result["ok"] and not result["errors"] and not result["warnings"]
        assert result["trace"] == example
        assert result["event_count"] == len(example["events"])


def test_only_allowlisted_fields_survive_in_order_and_the_input_is_untouched() -> None:
    payload = trace(
        [
            {
                "id": 2,
                "type": "tool",
                "path": "a.py",
                "duration_ms": 0,
                "input": {"q": 1},
                "output": "raw output",
                "arguments": ["--x"],
                "command": "rm -rf /",
                "extra": True,
                "status": None,
            },
            {"id": 1, "action": "edit", "target": "b.py"},
        ]
    )
    payload["extra"] = "dropped"
    before = deepcopy(payload)
    result = validate_trace(payload)
    assert result["trace"]["events"] == [
        {"id": 2, "type": "tool", "path": "a.py", "duration_ms": 0},
        {"id": 1, "action": "edit", "target": "b.py"},
    ]
    assert "extra" not in result["trace"]
    assert payload == before


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("api_key=abc123", "api_key=[redacted]"),
        ("API-KEY: abc123 next", "API-KEY: [redacted] next"),
        ("db password='two words' ok", "db password=[redacted] ok"),
        ('password="unterminated value', "password=[redacted]"),
        ('{"client_secret": "shh"}', '{"client_secret": [redacted]}'),
        ("GITHUB_TOKEN=abc,def&x", "GITHUB_TOKEN=[redacted]"),
        ("Authorization: Bearer abc.def", "Authorization: Bearer [redacted]"),
        ("Authorization: Basic dXNlcg==", "Authorization: Basic [redacted]"),
        ("sent Bearer abc.def-ghi", "sent Bearer [redacted]"),
        ("key sk-proj-abc123 used", "key [redacted] used"),
        ("ghp_" + "a1" * 18, "[redacted]"),
        ("AKIAABCDEFGHIJKLMNOP", "[redacted]"),
        ("risk-free task-force change", "risk-free task-force change"),
        ("input_tokens=1200", "input_tokens=1200"),
    ],
)
def test_secrets_in_kept_strings_are_redacted(text: str, expected: str) -> None:
    result = validate_trace(trace([{"type": "note", "summary": text}]))
    assert result["trace"]["events"][0]["summary"] == expected


def test_every_kept_string_is_redacted_and_servable() -> None:
    event = {
        name: "sk-abcdef123"
        for name in ("id", "type", "action", "target", "path", "status", "summary")
    }
    result = validate_trace(trace([event], job_id="password=hunter2"))
    assert "sk-abc" not in json.dumps(result) and "hunter2" not in json.dumps(result)
    surrogate = trace([{"type": "\ud800"}])
    lone = validate_trace(json.dumps(surrogate))
    json.dumps(lone, ensure_ascii=False).encode("utf-8")


def test_redaction_of_a_hostile_string_stays_linear() -> None:
    hostile = "token" * 20_000 + " " * 100_000 + "authorization " * 20_000
    start = time.monotonic()
    assert validate_trace(trace([{"type": "note", "summary": hostile}]))["ok"]
    assert time.monotonic() - start < 5


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        b"\xff\xfe",
        '{"a": NaN}',
        "[" * 100_000,
        "1" * 5000,
        {"format": object()},
        {"format": float("inf")},
        None,
        7,
    ],
)
def test_unreadable_payloads_are_malformed_json(payload: Any) -> None:
    refused(validate_trace(payload), "malformed_json")


def test_oversized_payloads_are_refused_before_parsing() -> None:
    refused(validate_trace(b"{" * (MAX_TRACE_BYTES + 1)), "oversized")
    refused(validate_trace("x" * (MAX_TRACE_BYTES + 1)), "oversized")
    # Fewer characters than the limit, more bytes.
    refused(validate_trace("é" * 6, max_bytes=10), "oversized")
    refused(validate_trace(trace(), max_bytes=10), "oversized")
    exact = json.dumps(trace()).encode()
    assert validate_trace(exact, max_bytes=len(exact))["ok"]


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"format": "other"}, "unsupported_format"),
        ({"version": 2}, "unsupported_version"),
        ({"version": "1"}, "unsupported_version"),
        ({"version": True}, "unsupported_version"),
        ({"attempt": []}, "unsupported_format"),
        ({"attempt": {"trial": {"n": 1}}}, "unsupported_format"),
        ({"events": []}, "malformed_event"),
        ({"events": {}}, "malformed_event"),
    ],
)
def test_unsupported_shapes(change: dict[str, Any], code: str) -> None:
    refused(validate_trace({**trace(), **change}), code)


def test_a_top_level_list_is_not_the_format() -> None:
    refused(validate_trace("[]"), "unsupported_format")


@pytest.mark.parametrize(
    "event",
    [
        "text",
        {},
        {"type": ""},
        {"type": 3},
        {"type": "a", "summary": {"output": "raw"}},
        {"type": "a", "duration_ms": -1},
        {"type": "a", "duration_ms": "5"},
        {"type": "a", "duration_ms": True},
        {"type": "a", "timestamp": "yesterday"},
        {"type": "a", "timestamp": "2026-13-01T00:00:00Z"},
        {"type": "a", "timestamp": "2026-01-01x10:00"},
        {"type": "a", "timestamp": 1700000000},
        {"type": "a", "id": [1]},
    ],
)
def test_malformed_events_refuse_the_whole_file(event: Any) -> None:
    result = validate_trace(trace([{"type": "fine"}, event]))
    refused(result, "malformed_event")
    assert result["errors"][0]["path"].startswith("events[1]")


def test_an_infinite_duration_is_refused() -> None:
    text = json.dumps(trace([{"type": "a", "duration_ms": 5}])).replace("5}", "1e999}")
    refused(validate_trace(text), "malformed_event")


def test_duplicate_ids_and_event_limits() -> None:
    refused(
        validate_trace(trace([{"id": "1", "type": "a"}, {"id": 1, "type": "b"}])), "malformed_event"
    )
    refused(validate_trace(trace([{"type": "a"}] * (MAX_EVENTS + 1))), "too_many_events")
    assert validate_trace(trace([{"type": "a"}] * MAX_EVENTS))["event_count"] == MAX_EVENTS
    refused(validate_trace(trace([{"type": "a"}] * 3), max_events=2), "too_many_events")
    assert len(validate_trace(trace([{}] * 500))["errors"]) == 50


@pytest.mark.parametrize(
    "attempt",
    [
        normalize_updraft_job(JOB),
        {**IDENTIFIERS},
        {
            "identity": {"attempt_id": "prod#job-1", "task_id": "case-115", "trial": 2},
            "stack": "prod",
            "starting_revision": BASE_SHA,
        },
    ],
    ids=["normalized", "flat", "identity"],
)
def test_identifiers_are_checked_against_the_attempt(attempt: dict[str, Any]) -> None:
    accepted = validate_trace(trace(**IDENTIFIERS), attempt=attempt)
    assert accepted["ok"] and accepted["warnings"] == []
    assert accepted["trace"]["attempt"] == IDENTIFIERS
    for name, other in {
        "job_id": "job-2",
        "stack": "staging",
        "case_id": "case-9",
        "trial": 1,
        "revision": "b" * 40,
    }.items():
        result = validate_trace(trace(**{**IDENTIFIERS, name: other}), attempt=attempt)
        refused(result, "identity_mismatch")
        assert result["errors"][0]["path"] == f"attempt.{name}"


def test_a_job_may_be_named_by_its_full_reference_or_a_bare_attempt_id() -> None:
    attempt = normalize_updraft_job(JOB)
    assert validate_trace(trace(job_id="prod#job-1"), attempt=attempt)["ok"]
    bare = {"identity": {"attempt_id": "job-1"}}
    assert validate_trace(trace(job_id="job-1"), attempt=bare)["ok"]
    refused(validate_trace(trace(job_id="job-2"), attempt=bare), "identity_mismatch")


def test_identifiers_the_attempt_does_not_record_only_warn() -> None:
    native = normalize_native_run({"id": "run-1", "status": "completed"})
    for attempt in (native, None):
        result = validate_trace(trace(**IDENTIFIERS), attempt=attempt)
        assert result["ok"]
        assert codes(result["warnings"]) == ["unverifiable_identifier"] * 5


def test_attach_replace_and_remove_are_pure() -> None:
    job = deepcopy(JOB)
    attempt = normalize_updraft_job(job)
    empty: dict[str, Any] = {"left": None, "right": None}
    payload = trace(job_id="job-1")

    attached = attach_trace(empty, "left", payload, attempt=attempt)
    assert attached["ok"] and empty == {"left": None, "right": None}
    assert attached["state"]["left"] == attached["attachment"]
    assert attached["attachment"] == {
        "evidence_label": "user-supplied",
        "source": "browser_attachment",
        "side": "left",
        "trace": validate_trace(payload)["trace"],
        "event_count": 1,
        "warnings": [],
    }

    before = deepcopy(attached["state"])
    rejected = attach_trace(before, "left", trace(job_id="job-2"), attempt=attempt)
    assert not rejected["ok"] and rejected["attachment"] is None
    assert rejected["state"] == before

    replaced = attach_trace(before, "left", trace([{"type": "b"}, {"type": "c"}]))
    assert replaced["state"]["left"]["event_count"] == 2
    removed = remove_trace(replaced["state"], "left")
    assert removed == {"left": None, "right": None}
    assert replaced["state"]["left"] is not None and before == attached["state"]
    assert job == JOB


def test_only_the_two_sides_exist() -> None:
    with pytest.raises(ValueError):
        attach_trace({}, "middle", trace())
    with pytest.raises(ValueError):
        remove_trace({}, "middle")


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(agent_jobs.router, prefix="/api/v1")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


async def test_the_api_serves_the_example_and_checks_files(client: httpx.AsyncClient) -> None:
    example = await client.get("/api/v1/agent-jobs/trajectory-trace/example")
    assert example.json() == example_trace()

    url = "/api/v1/agent-jobs/trajectory-trace/validate"
    attempt = normalize_updraft_job(JOB)
    accepted = await client.post(url, json={"content": example.text, "attempt": attempt})
    assert accepted.status_code == 200 and accepted.json()["ok"]
    rejected = await client.post(
        url, json={"content": json.dumps(trace(trial=9)), "attempt": attempt}
    )
    assert rejected.status_code == 200
    refused(rejected.json(), "identity_mismatch")
    assert (await client.post(url, json={})).status_code == 422
