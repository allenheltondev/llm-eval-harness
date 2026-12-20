"""The MCP endpoint (epic #128): ``POST /api/v1/mcp``, after the operator server's handler.

Streamable HTTP served statelessly by the official SDK: one fresh server per request,
bound to the caller's grant, answering in plain JSON (no event stream, which a Lambda
behind CloudFront could not hold open anyway). In stateless mode the SDK treats every
request as already initialized, so a client that opens with ``initialize`` and one
that goes straight to ``tools/list`` both work.

It lives under ``/api/`` because that is the only path CloudFront forwards to the
server (``infra/template.yaml``, the ``/api/*`` cache behavior); everything else is
the SPA's bucket. The Lambda Function URL serves every path, so this one works
through both doors, as the rest of the API does.

Every request is checked here, in this order, with auth on:

1. a bearer key that the :class:`~nimbus.mcpserver.grant.KeyVerifier` accepts, else 401;
2. its user still allowed on this stack by the
   :class:`~nimbus.mcpserver.grant.UserDirectory`, else 403, and 503 when the directory
   cannot say (fail closed: a revoked user must not get in because Cognito blinked);
3. no browser ``Origin``, or one on ``NIMBUS_MCP_ALLOWED_ORIGINS``, else 403.

With auth off (``make dev``, ``nimbus serve``) the caller is
:func:`~nimbus.mcpserver.grant.local_grant`, every scope and no key, as the rest of a
local API is open; the origin check still applies, so a web page cannot drive a
localhost server through the user's browser.
"""

from __future__ import annotations

import logging
import re
import uuid

from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import Message, Receive, Scope, Send

from nimbus.auth import auth_enabled, bearer_token
from nimbus.config import Settings, get_settings
from nimbus.mcpserver import providers
from nimbus.mcpserver.backend import InProcessBackend
from nimbus.mcpserver.grant import Grant, local_grant
from nimbus.mcpserver.server import ServerDeps, build_server

logger = logging.getLogger(__name__)

CORRELATION_HEADER = "x-correlation-id"

#: A caller's correlation id is echoed only when it looks like one; anything else is
#: replaced, so a log line can never carry what a caller chose to put in it.
_CORRELATION_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def correlation_id(presented: str | None) -> str:
    if presented and _CORRELATION_ID.match(presented):
        return presented
    return str(uuid.uuid4())


def refusal(
    status: int, message: str, cid: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    """A JSON-RPC error answered before any MCP server is built."""
    return JSONResponse(
        {"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": message}},
        status_code=status,
        headers={CORRELATION_HEADER: cid, **(headers or {})},
    )


def origin_allowed(origin: str | None, allowed: list[str]) -> bool:
    """Agents send no ``Origin``; a browser always does, and must be on the list."""
    if origin is None:
        return True
    return origin.rstrip("/") in {entry.rstrip("/") for entry in allowed}


async def authorize(request: Request, settings: Settings, cid: str) -> Grant | Response:
    """The caller's grant, or the refusal to answer with."""
    if not auth_enabled(settings):
        return local_grant()
    verifier = providers.get_key_verifier(settings)
    directory = providers.get_user_directory(settings)
    if verifier is None or directory is None:
        return refusal(503, "MCP keys are not configured on this stack", cid)

    presented = bearer_token(request)
    try:
        grant = await run_in_threadpool(verifier.verify, presented) if presented else None
    except Exception:
        logger.exception("MCP key check failed (correlation id %s)", cid)
        return refusal(503, "Could not check the MCP key. Try again shortly.", cid)
    if grant is None or grant.user is None:
        return refusal(
            401,
            "A live MCP key is required (Authorization: Bearer nimbusmcp_...).",
            cid,
            {"www-authenticate": "Bearer"},
        )

    try:
        allowed = await run_in_threadpool(directory.may_use_stack, grant.user.username)
    except Exception:
        logger.exception("MCP user check failed for key %s (correlation id %s)", grant.key_id, cid)
        return refusal(
            503, "Could not confirm this key's user may use this stack. Try again shortly.", cid
        )
    if not allowed:
        logger.warning(
            "MCP key %s refused: its user may no longer use this stack (correlation id %s)",
            grant.key_id,
            cid,
        )
        return refusal(403, "This key's user may no longer use this Nimbus stack.", cid)
    return grant


def _with_correlation_id(send: Send, cid: str) -> Send:
    async def sending(message: Message) -> None:
        if message["type"] == "http.response.start":
            headers = [
                (name, value)
                for name, value in message.get("headers", [])
                if name.lower() != CORRELATION_HEADER.encode()
            ]
            headers.append((CORRELATION_HEADER.encode(), cid.encode()))
            message = {**message, "headers": headers}
        await send(message)

    return sending


class McpEndpoint:
    """The ASGI app mounted at the MCP path (a class, so Starlette routes the raw
    request to it rather than wrapping it as a request/response function)."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        cid = correlation_id(request.headers.get(CORRELATION_HEADER))
        settings = get_settings()

        outcome = await authorize(request, settings, cid)
        if isinstance(outcome, Response):
            await outcome(scope, receive, send)
            return
        grant = outcome

        origin = request.headers.get("origin")
        if not origin_allowed(origin, settings.mcp_allowed_origins):
            logger.warning("MCP request from origin %s refused (correlation id %s)", origin, cid)
            await refusal(403, "Browser origin not allowed.", cid)(scope, receive, send)
            return

        if request.method != "POST":
            # Stateless: there is no session to stream to (GET) or to end (DELETE).
            await refusal(
                405, "Method not allowed: send MCP messages with POST.", cid, {"allow": "POST"}
            )(scope, receive, send)
            return

        logger.info("MCP request (key %s, %s, correlation id %s)", grant.key_id, grant.label, cid)
        backend = InProcessBackend(scope["app"], grant, cid)
        server = build_server(grant, ServerDeps(settings, backend, cid))
        manager = StreamableHTTPSessionManager(
            app=server.lowlevel, json_response=True, stateless=True
        )
        async with manager.run():
            await manager.handle_request(scope, receive, _with_correlation_id(send, cid))
