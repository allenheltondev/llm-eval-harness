"""Run tools (#135): the models and toolsets a run may use, and starting one run.

``start_run`` is ``POST /runs`` with ``stream: false``: the route runs the prompt to
completion and answers with the finished run. Nothing bounds how long that takes (a
long answer, a slow provider, a tool loop of up to 100 turns), and one MCP request
cannot outlive the deployment's request limit (CloudFront gives the server 60
seconds to answer, and the client's own timeout is often shorter). So the call is
given :data:`RUN_BUDGET_SECONDS`; past that it is cancelled, which the engine
records on the run as ``cancelled`` with whatever it had produced (the same path a
streaming client that disconnects takes), and the tool says how to make it fit.
Letting the run go on after answering is not an option: on Lambda the process is
frozen once the response is sent, so the run would be left ``running`` forever.
Work that needs longer is an evaluation (``start_evaluation``), which runs in the
background.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import Field

from nimbus.mcpserver.shared import READ, WRITE, ToolContext, ToolError
from nimbus.providers import Provider

if TYPE_CHECKING:
    from nimbus.mcpserver.server import ScopedRegistrar

API = "/api/v1"

#: How long ``start_run`` waits for the run before stopping it. Under the 30 seconds
#: an MCP client or a proxy commonly allows one request, and well under CloudFront's
#: 60, with room for the key check and the answer.
RUN_BUDGET_SECONDS = 25.0


def _without_none(values: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in values.items() if value is not None}


def register(registrar: ScopedRegistrar, ctx: ToolContext) -> None:
    backend = ctx.backend

    async def list_models() -> Any:
        return await backend.request("GET", f"{API}/models")

    async def list_toolsets() -> Any:
        return await backend.request("GET", f"{API}/tools")

    async def start_run(
        model_id: Annotated[str, Field(min_length=1, description="A model_id from list_models.")],
        user_prompt: Annotated[str, Field(min_length=1, description="The prompt to send.")],
        provider: Annotated[
            Provider | None,
            Field(description="The model's `source` from list_models. Default bedrock."),
        ] = None,
        system_prompt: Annotated[str | None, Field(description="Optional system prompt.")] = None,
        max_tokens: Annotated[
            int | None,
            Field(ge=1, description="Cap on the answer's length; keeps a run inside the limit."),
        ] = None,
        temperature: Annotated[float | None, Field(ge=0.0, le=1.0)] = None,
        top_p: Annotated[float | None, Field(ge=0.0, le=1.0)] = None,
        toolset: Annotated[
            str | None, Field(description="A toolset name from list_toolsets the model may call.")
        ] = None,
        mcp_servers: Annotated[
            list[str] | None,
            Field(max_length=5, description="Ids of saved MCP servers the model may call."),
        ] = None,
        max_tool_iterations: Annotated[
            int | None, Field(ge=1, le=100, description="Agent loop turns allowed. Default 10.")
        ] = None,
    ) -> Any:
        inference = _without_none(
            {"max_tokens": max_tokens, "temperature": temperature, "top_p": top_p}
        )
        body = _without_none(
            {
                "model_id": model_id,
                "user_prompt": user_prompt,
                "provider": provider,
                "system_prompt": system_prompt,
                "inference": inference or None,
                "toolset": toolset,
                "mcp_servers": mcp_servers,
                "max_tool_iterations": max_tool_iterations,
                "stream": False,
            }
        )
        try:
            async with asyncio.timeout(RUN_BUDGET_SECONDS):
                return await backend.request("POST", f"{API}/runs", json=body)
        except TimeoutError:
            raise ToolError(
                f"The run did not finish within {RUN_BUDGET_SECONDS:g} seconds, the limit "
                "for one MCP call, so it was stopped and recorded as cancelled with what it "
                "had produced so far. Retry with a smaller max_tokens or max_tool_iterations, "
                "or use start_evaluation, which runs in the background."
            ) from None

    registrar.register(
        "list_models",
        list_models,
        title="List models",
        description=(
            "Every model this stack can run, across providers, and which providers are "
            "configured. Use it before start_run or start_evaluation: pass a model's "
            "model_id, and its source as provider."
        ),
        annotations=READ,
    )
    registrar.register(
        "list_toolsets",
        list_toolsets,
        title="List toolsets",
        description=(
            "The toolsets a run may name (start_run's toolset, a suite's run_config.toolset), "
            "each with the tool names it gives the model."
        ),
        annotations=READ,
    )
    registrar.register(
        "start_run",
        start_run,
        title="Start a run",
        description=(
            "Run one prompt against one model and return the finished run (output, tool "
            "calls, tokens, cost, latency). Spends money on a model call. A run must finish "
            f"within {RUN_BUDGET_SECONDS:g} seconds or it is stopped; for longer or repeated "
            "work use start_evaluation."
        ),
        annotations=WRITE,
    )
