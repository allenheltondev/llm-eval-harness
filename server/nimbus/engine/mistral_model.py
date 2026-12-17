"""Strands' ``MistralModel``, with the two gaps a reasoning model exposes closed.

The upstream adapter (strands-agents 1.51) assumes every streamed ``delta.content``
is a string. A reasoning model such as Mistral 5 streams a *list* of typed chunks
instead -- ``thinking`` then ``text`` -- which the upstream loop cannot concatenate,
so the run fails on its first reasoning token. It also never reports cached input
tokens, so a mostly cached prompt would be priced at the full input rate.

:class:`NimbusMistralModel` replaces only the streaming path:

* a string delta is text, as before;
* a ``text`` chunk is text, and a ``thinking`` chunk becomes a ``reasoningContent``
  block (closed before any text block opens, as Strands expects);
* tool calls are buffered by id and emitted after the content, as upstream does;
* usage reports ``cacheReadInputTokens`` from whichever of Mistral's cached-token
  fields the response carries.

and replaces how history is sent back: upstream drops ``reasoningContent``
blocks, but Mistral asks for the whole assistant message to be replayed, thinking
chunks included (https://docs.mistral.ai/inference/conversations/reasoning), so
an assistant turn that reasoned is sent as its ordered ``thinking``/``text``
chunks, with the chunk's signature when the response carried one. Turns without
reasoning are sent exactly as upstream sends them.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from typing import Any, override

from mistralai.client import Mistral
from strands.models._validation import _has_location_source, warn_on_tool_choice_not_supported
from strands.models.mistral import MistralModel
from strands.types.content import ContentBlock, Messages
from strands.types.exceptions import ContextWindowOverflowException, ModelThrottledException
from strands.types.streaming import StreamEvent
from strands.types.tools import ToolChoice, ToolSpec

logger = logging.getLogger(__name__)


def _field(obj: Any, name: str) -> Any:
    """``obj.name`` or ``obj[name]``: SDK models and their pydantic extras (plain dicts) alike."""
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(name)
    value = getattr(obj, name, None)
    if value is None:
        extra = getattr(obj, "__pydantic_extra__", None) or {}
        value = extra.get(name)
    return value


def cached_input_tokens(usage: Any) -> int:
    """Cached prompt tokens, from ``prompt_tokens_details.cached_tokens`` or its variants."""
    for details in ("prompt_tokens_details", "prompt_token_details"):
        cached = _field(_field(usage, details), "cached_tokens")
        if isinstance(cached, int) and cached > 0:
            return cached
    cached = _field(usage, "num_cached_tokens")
    return cached if isinstance(cached, int) and cached > 0 else 0


def _parts(content: Any) -> list[tuple[str, str, str | None]]:
    """A delta's content as ``(kind, text, signature)``, ``kind`` being ``text`` or ``reasoning``.

    ``signature`` is a ``thinking`` chunk's own, when it carries one (``None`` otherwise).
    """
    if isinstance(content, str):
        return [("text", content, None)] if content else []
    parts: list[tuple[str, str, str | None]] = []
    for chunk in content or []:
        kind = _field(chunk, "type")
        if kind == "text":
            text = _field(chunk, "text")
            if text:
                parts.append(("text", text, None))
        elif kind == "thinking":
            signature = _field(chunk, "signature")
            signature = signature if isinstance(signature, str) and signature else None
            texts = [_field(inner, "text") for inner in _field(chunk, "thinking") or []]
            text = "".join(t for t in texts if t)
            if text or signature:
                parts.append(("reasoning", text, signature))
        # Reference chunks and anything newer carry no readable text.
    return parts


def _thinking_chunk(content: ContentBlock) -> dict[str, Any] | None:
    """A ``reasoningContent`` block as the ``thinking`` chunk it was streamed as."""
    reasoning = content["reasoningContent"].get("reasoningText") or {}
    text = reasoning.get("text") or ""
    if not text:
        return None
    chunk: dict[str, Any] = {"type": "thinking", "thinking": [{"type": "text", "text": text}]}
    if reasoning.get("signature"):
        chunk["signature"] = reasoning["signature"]
    return chunk


class NimbusMistralModel(MistralModel):
    """``MistralModel`` that streams and replays reasoning chunks and reports cached tokens."""

    @override
    def _format_request_messages(
        self, messages: Messages, system_prompt: str | None = None
    ) -> list[dict[str, Any]]:
        """Upstream's formatting, except that a turn that reasoned keeps its thinking chunks."""
        formatted = super()._format_request_messages(messages, system_prompt)
        # Upstream emits one assistant/user message per input message that has text or tool
        # calls (in order), after the system prompt, with tool messages after their turn. So
        # its formatted messages can be matched back to the input in order, by role.
        cursor = 1 if system_prompt else 0
        for message in messages:
            contents = [c for c in message["content"] if not _has_location_source(c)]
            has_turn = any("text" in c or "toolUse" in c for c in contents)
            if not has_turn:
                cursor += sum(1 for c in contents if "toolResult" in c)
                continue
            target = formatted[cursor]
            cursor += 1 + sum(1 for c in contents if "toolResult" in c)
            if message["role"] != "assistant" or not any("reasoningContent" in c for c in contents):
                continue
            chunks: list[dict[str, Any]] = []
            for content in contents:
                if "reasoningContent" in content:
                    thinking = _thinking_chunk(content)
                    if thinking:
                        chunks.append(thinking)
                elif "text" in content and content["text"]:
                    chunks.append({"type": "text", "text": content["text"]})
            if any(chunk["type"] == "thinking" for chunk in chunks):
                target["content"] = chunks
        return formatted

    @override
    def format_chunk(self, event: dict[str, Any]) -> StreamEvent:
        chunk = super().format_chunk(event)
        if event["chunk_type"] == "metadata":
            cached = cached_input_tokens(event["data"])
            if cached:
                chunk["metadata"]["usage"]["cacheReadInputTokens"] = cached
        return chunk

    @override
    async def stream(
        self,
        messages: Messages,
        tool_specs: list[ToolSpec] | None = None,
        system_prompt: str | None = None,
        *,
        tool_choice: ToolChoice | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[StreamEvent, None]:
        warn_on_tool_choice_not_supported(tool_choice)
        request = self.format_request(messages, tool_specs, system_prompt)
        request["stream"] = True

        try:
            async with Mistral(**self.client_args) as client:
                stream_response = await client.chat.stream_async(**request)
                yield self.format_chunk({"chunk_type": "message_start"})

                #: The kind of the content block currently open, if any.
                open_block: str | None = None
                last_signature: str | None = None
                tool_calls: dict[str, list[Any]] = {}

                async for event in stream_response:
                    data = _field(event, "data")
                    choices = _field(data, "choices")
                    if not choices:
                        continue
                    choice = choices[0]
                    delta = _field(choice, "delta")

                    for kind, text, signature in _parts(_field(delta, "content")):
                        if open_block != kind:
                            if open_block is not None:
                                yield {"contentBlockStop": {}}
                            yield {"contentBlockStart": {"start": {}}}
                            open_block = kind
                            last_signature = None
                        if kind == "reasoning":
                            if text:
                                yield {
                                    "contentBlockDelta": {
                                        "delta": {"reasoningContent": {"text": text}}
                                    }
                                }
                            # Strands appends signature deltas; a chunk repeating the one
                            # already sent must not double it.
                            if signature and signature != last_signature:
                                yield {
                                    "contentBlockDelta": {
                                        "delta": {"reasoningContent": {"signature": signature}}
                                    }
                                }
                                last_signature = signature
                        else:
                            yield self.format_chunk(
                                {"chunk_type": "content_delta", "data_type": "text", "data": text}
                            )

                    for tool_call in _field(delta, "tool_calls") or []:
                        tool_calls.setdefault(tool_call.id, []).append(tool_call)

                    finish_reason = _field(choice, "finish_reason")
                    if not finish_reason:
                        continue

                    if open_block is not None:
                        yield {"contentBlockStop": {}}
                        open_block = None

                    for deltas in tool_calls.values():
                        yield self.format_chunk(
                            {"chunk_type": "content_start", "data_type": "tool", "data": deltas[0]}
                        )
                        for tool_delta in deltas:
                            arguments = _field(_field(tool_delta, "function"), "arguments")
                            if arguments:
                                yield self.format_chunk(
                                    {
                                        "chunk_type": "content_delta",
                                        "data_type": "tool",
                                        "data": arguments,
                                    }
                                )
                        yield self.format_chunk({"chunk_type": "content_stop", "data_type": "tool"})

                    yield self.format_chunk({"chunk_type": "message_stop", "data": finish_reason})

                    usage = _field(data, "usage")
                    if usage:
                        yield self.format_chunk({"chunk_type": "metadata", "data": usage})

        except Exception as e:
            if any(message in str(e).lower() for message in self.OVERFLOW_MESSAGES):
                raise ContextWindowOverflowException(str(e)) from e
            if "rate" in str(e).lower() or "429" in str(e):
                raise ModelThrottledException(str(e)) from e
            raise
