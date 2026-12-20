"""The MCP server's building blocks (nimbus.mcpserver.shared): results, errors, requirements."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

import pytest
from mcp.server.fastmcp.tools import ToolManager
from pydantic import TypeAdapter, ValidationError

from nimbus.config import Settings
from nimbus.mcpserver import shared
from nimbus.mcpserver.shared import (
    DESTRUCTIVE,
    INTERNAL_ERROR,
    READ,
    WRITE,
    IdempotencyKey,
    ToolError,
    guarded,
    json_result,
)
from tests.fake_mcp_backend import tool_context


def test_the_presets_say_what_a_tool_does():
    assert READ.readOnlyHint is True
    assert WRITE.readOnlyHint is False and WRITE.destructiveHint is False
    assert DESTRUCTIVE.readOnlyHint is False and DESTRUCTIVE.destructiveHint is True


@pytest.mark.parametrize(
    ("data", "structured"),
    [
        ({"a": 1}, {"a": 1}),
        ([1, 2], {"items": [1, 2]}),
        (None, {}),
        ("done", {"result": "done"}),
        ({"at": datetime(2026, 1, 2, tzinfo=UTC)}, {"at": "2026-01-02T00:00:00Z"}),
    ],
)
def test_a_result_is_structured_content_and_the_same_json_as_text(data, structured):
    result = json_result(data)
    assert result.isError is False
    assert result.structuredContent == structured
    assert json.loads(result.content[0].text) == structured


async def test_guarded_answers_for_sync_and_async_bodies():
    def sync_body(name: str) -> dict:
        return {"hello": name}

    async def async_body(name: str) -> list:
        return [name]

    assert (await guarded(sync_body)(name="a")).structuredContent == {"hello": "a"}
    assert (await guarded(async_body)(name="b")).structuredContent == {"items": ["b"]}


async def test_a_tool_error_is_shown_to_the_model():
    def body() -> None:
        raise ToolError("Bench not found: pick one from list_benches")

    result = await guarded(body)()
    assert result.isError is True
    assert result.content[0].text == "Bench not found: pick one from list_benches"
    assert result.structuredContent is None


async def test_anything_else_is_logged_with_the_correlation_id_and_hidden(caplog):
    def body() -> None:
        raise RuntimeError("secret detail: arn:aws:secretsmanager:...")

    with caplog.at_level(logging.ERROR, logger="nimbus.mcpserver.shared"):
        result = await guarded(body, correlation_id="cid-123")()
    assert result.isError is True
    assert result.content[0].text == INTERNAL_ERROR
    assert "secret detail" not in result.content[0].text
    record = caplog.records[-1]
    assert "cid-123" in record.getMessage()
    assert record.exc_info is not None


async def test_guarded_keeps_the_parameters_the_sdk_derives_a_schema_from():
    async def body(run_id: str, limit: int = 10, idempotency_key: IdempotencyKey = None) -> dict:
        """Read a run."""
        return {"run_id": run_id, "limit": limit, "key": idempotency_key}

    manager = ToolManager()
    tool = manager.add_tool(guarded(body), name="read_run")
    schema = tool.parameters
    assert schema["required"] == ["run_id"]
    assert set(schema["properties"]) == {"run_id", "limit", "idempotency_key"}
    assert tool.description == "Read a run."
    assert tool.output_schema is None  # the result passes through as built

    result = await manager.call_tool("read_run", {"run_id": "r1"}, convert_result=True)
    assert result.structuredContent == {"run_id": "r1", "limit": 10, "key": None}


def test_an_idempotency_key_is_optional_and_constrained():
    adapter = TypeAdapter(IdempotencyKey)
    assert adapter.validate_python(None) is None
    assert adapter.validate_python("retry-0001") == "retry-0001"
    for bad in ("short", "has spaces in it", "x" * 129):
        with pytest.raises(ValidationError):
            adapter.validate_python(bad)


def test_deployed_table_requires_the_stacks_table():
    assert shared.deployed_table(tool_context(settings=Settings())) is False
    assert shared.deployed_table(tool_context(settings=Settings(eval_table="t"))) is True


def test_updraft_connected_requires_a_url_and_a_key():
    url = "https://updraft.example.com"
    assert shared.updraft_connected(tool_context(settings=Settings())) is False
    assert shared.updraft_connected(tool_context(settings=Settings(updraft_url=url))) is False
    connected = Settings(updraft_url=url, updraft_api_key="k-123")
    assert shared.updraft_connected(tool_context(settings=connected)) is True
