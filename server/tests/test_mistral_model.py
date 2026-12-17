"""The Mistral provider's stream, end to end through the run engine.

The Mistral SDK client is replaced by a scripted one that yields real
``mistralai`` chunk models, so these exercise what a Mistral 5 response looks
like on the wire: typed ``thinking``/``text`` content chunks, a tool call that
the agent executes and continues after, and usage with cached prompt tokens.
Nothing reaches the network.
"""

import json
from types import SimpleNamespace
from typing import Any

import pytest
from mistralai.client.models import TextChunk, ThinkChunk, UsageInfo

from nimbus.engine import mistral_model, runner
from nimbus.engine.events import (
    MetricsEvent,
    ReasoningDeltaEvent,
    RunCompleteEvent,
    TextDeltaEvent,
    ToolResultEvent,
    ToolUseStartEvent,
)
from nimbus.engine.mistral_model import NimbusMistralModel, cached_input_tokens
from nimbus.engine.schemas import RunRequest
from nimbus.store import db

MODEL_ID = "mistral-5-0-flash"

FREEZE_INPUT = {
    "account_id": "A1234",
    "transaction_ids": ["T1", "T2"],
    "reason": "velocity spike",
    "severity": "high",
    "freeze_duration": "temporary",
}


def event(content: Any = None, *, tool_calls=None, finish_reason=None, usage=None):
    """One streamed ``CompletionEvent``: ``.data.choices[0].delta`` and ``.data.usage``."""
    delta = SimpleNamespace(content=content, tool_calls=tool_calls)
    choice = SimpleNamespace(delta=delta, finish_reason=finish_reason)
    return SimpleNamespace(data=SimpleNamespace(choices=[choice], usage=usage))


def thinking(text: str, signature: str | None = None) -> ThinkChunk:
    if signature is None:
        return ThinkChunk(thinking=[TextChunk(text=text)])
    return ThinkChunk(thinking=[TextChunk(text=text)], signature=signature)


def usage(prompt: int, completion: int, cached: int) -> UsageInfo:
    return UsageInfo.model_validate(
        {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
            "prompt_tokens_details": {"cached_tokens": cached},
        }
    )


def tool_call(call_id: str, name: str, arguments: dict) -> SimpleNamespace:
    return SimpleNamespace(
        id=call_id, function=SimpleNamespace(name=name, arguments=json.dumps(arguments))
    )


#: First call: reason, then call the tool. Second call: reason, then answer.
TURNS = [
    [
        event([thinking("Signals look anomalous, ")]),
        event([thinking("so freeze it.", signature="sig-1")]),
        event([thinking("", signature="sig-1")]),
        event(tool_calls=[tool_call("call1", "freeze_account", FREEZE_INPUT)]),
        event(finish_reason="tool_calls", usage=usage(1_000, 40, 800)),
    ],
    [
        event([thinking("Frozen; report back.")]),
        event([TextChunk(text="Account A1234 ")]),
        event("is frozen."),
        event(finish_reason="stop", usage=usage(1_200, 20, 1_000)),
    ],
]


class ScriptedMistral:
    """Stands in for ``mistralai.client.Mistral``: one scripted stream per call."""

    requests: list[dict[str, Any]] = []

    def __init__(self, **_client_args: Any) -> None:
        self.chat = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def stream_async(self, **request: Any):
        turn = TURNS[len(ScriptedMistral.requests)]
        ScriptedMistral.requests.append(request)

        async def chunks():
            for chunk in turn:
                yield chunk

        return chunks()


@pytest.fixture
def scripted(monkeypatch):
    ScriptedMistral.requests = []
    monkeypatch.setattr(mistral_model, "Mistral", ScriptedMistral)
    return ScriptedMistral


@pytest.fixture
def initialized_db(tmp_path):
    return db.init_db(str(tmp_path / "mistral.db"))


async def run(request: RunRequest) -> list:
    model = NimbusMistralModel(api_key="mistral-test", model_id=MODEL_ID)
    return [event async for event in runner.execute_run(request, model_factory=lambda _r: model)]


async def test_a_reasoning_run_with_a_tool_call_completes(scripted, initialized_db):
    request = RunRequest(
        model_id=MODEL_ID, provider="mistral", user_prompt="freeze A1234", toolset="fraud-detection"
    )

    events = await run(request)

    reasoning = "".join(e.text for e in events if isinstance(e, ReasoningDeltaEvent))
    assert reasoning == "Signals look anomalous, so freeze it.Frozen; report back."
    assert "".join(e.text for e in events if isinstance(e, TextDeltaEvent)) == (
        "Account A1234 is frozen."
    )
    assert [e.name for e in events if isinstance(e, ToolUseStartEvent)] == ["freeze_account"]
    results = [e for e in events if isinstance(e, ToolResultEvent)]
    assert [(e.name, e.input, e.error) for e in results] == [("freeze_account", FREEZE_INPUT, None)]

    complete = events[-1]
    assert isinstance(complete, RunCompleteEvent)
    assert complete.status == "completed"
    assert complete.final_text == "Account A1234 is frozen."


async def test_the_continuation_replays_the_reasoning_with_the_tool_call_and_result(
    scripted, initialized_db
):
    request = RunRequest(
        model_id=MODEL_ID, provider="mistral", user_prompt="freeze A1234", toolset="fraud-detection"
    )

    await run(request)

    assert len(scripted.requests) == 2
    history = scripted.requests[1]["messages"]
    assistant = next(m for m in history if m["role"] == "assistant")
    assert assistant["tool_calls"][0]["function"]["name"] == "freeze_account"
    # Mistral asks for the whole assistant message back, thinking included; the
    # signature is sent once though the stream repeated it.
    assert assistant["content"] == [
        {
            "type": "thinking",
            "thinking": [{"type": "text", "text": "Signals look anomalous, so freeze it."}],
            "signature": "sig-1",
        }
    ]
    assert any(m["role"] == "tool" and m["tool_call_id"] == "call1" for m in history)


def test_only_turns_that_reasoned_are_sent_as_chunks_in_their_original_order():
    model = NimbusMistralModel(api_key="k", model_id=MODEL_ID)
    reasoning = {"reasoningContent": {"reasoningText": {"text": "think"}}}
    tool_use = {"toolUse": {"toolUseId": "t1", "name": "lookup", "input": {"q": 1}}}
    tool_result = {
        "toolResult": {"toolUseId": "t1", "status": "success", "content": [{"text": "r"}]}
    }
    messages = [
        {"role": "user", "content": [{"text": "hi"}]},
        {"role": "assistant", "content": [reasoning, tool_use]},
        {"role": "user", "content": [tool_result]},
        {"role": "assistant", "content": [reasoning, {"text": "answer"}]},
        {"role": "user", "content": [{"text": "again"}]},
        {"role": "assistant", "content": [{"text": "plain"}]},
    ]

    formatted = model._format_request_messages(messages, system_prompt="sys")

    assert [m["role"] for m in formatted] == [
        "system",
        "user",
        "assistant",
        "tool",
        "assistant",
        "user",
        "assistant",
    ]
    thought = {"type": "thinking", "thinking": [{"type": "text", "text": "think"}]}
    assert formatted[2]["content"] == [thought]
    assert formatted[2]["tool_calls"][0]["id"] == "t1"
    assert formatted[4]["content"] == [thought, {"type": "text", "text": "answer"}]
    # Turns without reasoning are exactly what upstream sends.
    assert formatted[1]["content"] == "hi"
    assert formatted[6]["content"] == "plain"


async def test_cached_prompt_tokens_reach_the_run_metrics_and_its_cost(scripted, initialized_db):
    request = RunRequest(
        model_id=MODEL_ID, provider="mistral", user_prompt="freeze A1234", toolset="fraud-detection"
    )

    events = await run(request)

    metrics = next(e for e in events if isinstance(e, MetricsEvent))
    assert (metrics.input_tokens, metrics.output_tokens) == (2_200, 60)
    assert metrics.cache_read_input_tokens == 1_800
    # 400 uncached input at $0.21, 1,800 cached at $0.025, 60 output at $0.60 (per 1M).
    expected = (400 * 0.21 + 1_800 * 0.025 + 60 * 0.6) / 1_000_000
    assert metrics.cost_usd == pytest.approx(expected)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"prompt_tokens_details": {"cached_tokens": 7}}, 7),
        ({"prompt_token_details": {"cached_tokens": 5}}, 5),
        ({"num_cached_tokens": 3}, 3),
        ({"prompt_tokens_details": None}, 0),
        ({}, 0),
    ],
)
def test_cached_tokens_are_read_from_any_of_mistrals_fields(raw, expected):
    info = UsageInfo.model_validate({"prompt_tokens": 10, "completion_tokens": 1, **raw})
    assert cached_input_tokens(info) == expected
