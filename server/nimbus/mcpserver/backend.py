"""How tools reach Nimbus: the API's own routes, called in-process as the key's user.

A tool holds no business logic. ``dispatch_bench`` is ``POST
/benches/{benchmark_id}/dispatch``, with that route's validation, idempotency, records
and errors, because it *is* that route. The call never leaves the process: the ASGI app
is invoked directly, so there is no network hop, no second key check and no header
that could carry an identity.

The identity rides in the ASGI scope under :data:`nimbus.auth.MCP_GRANT_SCOPE_KEY`,
a key no ASGI server ever sets from a request (uvicorn, and the Lambda Web Adapter's
proxy to it, build the scope from fixed fields). :func:`nimbus.auth.require_auth`
accepts such a call as the grant's user.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Protocol

import httpx
from starlette.types import ASGIApp, Receive, Scope, Send

from nimbus.auth import MCP_GRANT_SCOPE_KEY
from nimbus.mcpserver.grant import Grant
from nimbus.mcpserver.shared import ToolError

logger = logging.getLogger(__name__)

#: Where every in-process call is addressed. Never resolved: there is no network.
_BASE_URL = "http://nimbus.in-process"

#: Validation problems listed in a tool error; the model needs the first few, not all.
_MAX_PROBLEMS = 5

#: 5xx answers whose message is relayed: Updraft refusing this stack's API key is a 502
#: (the upstream's fault, not the caller's), but retrying never helps and the route's
#: message says what does. Their messages name no secret.
RELAYED_UPSTREAM_CODES = frozenset({"updraft_key_rejected", "updraft_scope_missing"})


class Backend(Protocol):
    async def request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, Any] | None = None,
        json: Any = None,
        idempotency_key: str | None = None,
    ) -> Any:
        """The route's parsed JSON for a 2xx; :class:`ToolError` for anything else."""
        ...


def _problems(detail: Any) -> str:
    """``body.cases.0.prompt: Field required`` lines from a 422's detail."""
    if not isinstance(detail, list):
        return ""
    lines = []
    for problem in detail[:_MAX_PROBLEMS]:
        if not isinstance(problem, dict):
            continue
        loc = ".".join(str(part) for part in problem.get("loc", ()))
        msg = problem.get("msg") or "invalid"
        lines.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(lines)


def error_message(response: httpx.Response, method: str, path: str) -> str:
    """What the model is told when a route refuses: the route's own message.

    4xx answers are the caller's to fix and say how (``nimbus.errors``' envelope);
    5xx answers are the server's, and their detail stays in the server's log, except
    the few in :data:`RELAYED_UPSTREAM_CODES`.
    """
    try:
        error = response.json().get("error") or {}
    except (ValueError, AttributeError):
        error = {}
    if response.status_code >= 500:
        code = error.get("code") if isinstance(error, dict) else None
        message = error.get("message") if isinstance(error, dict) else None
        if code in RELAYED_UPSTREAM_CODES and isinstance(message, str) and message:
            return message
        return f"{method} {path} failed ({response.status_code}). Try again later."
    message = error.get("message") if isinstance(error, dict) else None
    if not isinstance(message, str) or not message:
        return f"{method} {path} was refused ({response.status_code})."
    problems = _problems(error.get("detail"))
    return f"{message}: {problems}" if problems else message


class InProcessBackend:
    """Calls the app's routes in-process, as ``grant``'s user."""

    def __init__(self, app: ASGIApp, grant: Grant, correlation_id: str) -> None:
        self._grant = grant
        self._correlation_id = correlation_id

        async def as_grant(scope: Scope, receive: Receive, send: Send) -> None:
            await app({**scope, MCP_GRANT_SCOPE_KEY: grant}, receive, send)

        # raise_app_exceptions=False: an unhandled error in a route comes back as the
        # app's own 500 answer, like it would over HTTP, not as an exception here.
        self._transport = httpx.ASGITransport(app=as_grant, raise_app_exceptions=False)

    async def request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, Any] | None = None,
        json: Any = None,
        idempotency_key: str | None = None,
    ) -> Any:
        headers = {"x-correlation-id": self._correlation_id}
        if idempotency_key is not None:
            headers["idempotency-key"] = idempotency_key
        params = {k: v for k, v in (query or {}).items() if v is not None}
        async with httpx.AsyncClient(transport=self._transport, base_url=_BASE_URL) as client:
            response = await client.request(method, path, params=params, json=json, headers=headers)
        if response.is_success:
            return response.json() if response.content else None
        if response.status_code >= 500:
            logger.error(
                "In-process %s %s answered %s (correlation id %s)",
                method,
                path,
                response.status_code,
                self._correlation_id,
            )
        raise ToolError(error_message(response, method, path))
