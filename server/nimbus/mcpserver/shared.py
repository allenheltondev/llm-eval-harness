"""Building blocks for the tool modules (after the operator server's ``shared.mjs``).

Annotation presets, the context every tool module is given, and :func:`guarded`,
which turns a tool body into ``structuredContent`` plus the same JSON as text, and
failures into ``isError`` results the model can read and act on. A tool body never
builds a result or catches its own errors: it returns data or raises
:class:`ToolError`, and anything else is a bug the model is not shown.
"""

from __future__ import annotations

import functools
import inspect
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any

from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field
from pydantic_core import to_jsonable_python

from nimbus.config import Settings
from nimbus.mcpserver.grant import Grant

if TYPE_CHECKING:
    from nimbus.mcpserver.backend import Backend

logger = logging.getLogger(__name__)

#: Reads nothing but this stack's own records. The only tools a ``<area>:read`` key gets.
READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
#: Creates or changes something: a dispatch, a draft, a stored bench.
WRITE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False
)
#: Removes or replaces data: cancel, delete, replace a whole list.
DESTRUCTIVE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False
)

#: The message for any failure that is not a :class:`ToolError`. Deliberately says
#: nothing: the stack trace is in the log, under the request's correlation id.
INTERNAL_ERROR = "Internal error. Try again later."

#: An optional tool argument that makes a change safe to retry. Tools pass it to the
#: backend, which sends it to the route as the ``Idempotency-Key`` header.
IdempotencyKey = Annotated[
    str | None,
    Field(
        default=None,
        min_length=8,
        max_length=128,
        pattern=r"^[A-Za-z0-9._:-]+$",
        description=(
            "Optional. Reuse the same value when retrying the same change so it is "
            "applied only once."
        ),
    ),
]


class ToolError(Exception):
    """An expected failure whose message is safe, and useful, to show the model."""


@dataclass(frozen=True)
class ToolContext:
    """What a tool module is given: who is calling, this stack's settings, and the
    backend that reaches the API's routes as that caller."""

    grant: Grant
    settings: Settings
    backend: Backend
    correlation_id: str


def json_result(data: Any) -> CallToolResult:
    """``structuredContent`` must be an object: a list becomes ``{"items": [...]}`` and
    any other non-object ``{"result": ...}``. The text is the same JSON, for clients
    that only read ``content``."""
    plain = to_jsonable_python(data)
    if plain is None:
        structured: dict[str, Any] = {}
    elif isinstance(plain, dict):
        structured = plain
    elif isinstance(plain, list):
        structured = {"items": plain}
    else:
        structured = {"result": plain}
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(structured))],
        structuredContent=structured,
    )


def error_result(message: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=message)], isError=True)


def guarded(
    fn: Callable[..., Any | Awaitable[Any]], *, correlation_id: str | None = None
) -> Callable[..., Awaitable[CallToolResult]]:
    """Wrap a tool body (sync or async) so it always answers with a result.

    The wrapper keeps ``fn``'s parameters, so the SDK still derives the tool's input
    schema from them, and declares :class:`CallToolResult` as its return type, so the
    SDK passes the result through as built here.
    """

    @functools.wraps(fn)
    async def wrapper(**kwargs: Any) -> CallToolResult:
        try:
            result = fn(**kwargs)
            if inspect.isawaitable(result):
                result = await result
            return json_result(result)
        except ToolError as exc:
            return error_result(str(exc))
        except Exception:
            logger.exception(
                "MCP tool %s failed (correlation id %s)",
                getattr(fn, "__name__", "tool"),
                correlation_id,
            )
            return error_result(INTERNAL_ERROR)

    signature = inspect.signature(fn, eval_str=True)
    wrapper.__signature__ = signature.replace(return_annotation=CallToolResult)  # type: ignore[attr-defined]
    wrapper.__annotations__ = {
        **{name: p.annotation for name, p in signature.parameters.items()},
        "return": CallToolResult,
    }
    return wrapper


# -- requirements: a tool whose dependency this stack lacks is not registered -- #


def deployed_table(ctx: ToolContext) -> bool:
    """The stack has its DynamoDB table (benchmarks, agent jobs, cloud evaluations)."""
    return bool(ctx.settings.eval_table)


def updraft_connected(ctx: ToolContext) -> bool:
    """The stack knows Updraft's URL and has a key to send it for the caller's tenant, of an
    installation that tenant owns."""
    from nimbus.agentjobs.updraft import installation_of
    from nimbus.agentjobs.updraft_key import current_key
    from nimbus.tenants import tenant_of

    if not ctx.settings.updraft_url:
        return False
    tenant = tenant_of(ctx.settings, ctx.grant.user.sub if ctx.grant.user else None)
    stored = current_key(ctx.settings, tenant.id)
    return stored is not None and tenant.owns(installation_of(stored.api_key))
