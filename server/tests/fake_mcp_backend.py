"""A fake :class:`nimbus.mcpserver.backend.Backend` for MCP tool tests.

A tool test says what each route answers and checks what the tool sent, without an
app, a table or Updraft::

    backend = FakeBackend().on("GET", "/api/v1/runs", {"items": []})
    result = await call(server, "list_runs", {})
    assert backend.calls[0].path == "/api/v1/runs"

An answer may be a value (returned), an exception (raised, e.g. ``ToolError("...")``
for a route's 4xx) or a callable given the :class:`Call` (its return value is the
answer). A route nobody set up fails the test loudly.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from nimbus.config import Settings
from nimbus.mcpserver.grant import Grant, local_grant
from nimbus.mcpserver.shared import ToolContext


@dataclass(frozen=True)
class Call:
    method: str
    path: str
    query: Mapping[str, Any] | None
    json: Any
    idempotency_key: str | None


class FakeBackend:
    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], Any] = {}
        self.calls: list[Call] = []

    def on(self, method: str, path: str, answer: Any) -> FakeBackend:
        self.routes[(method.upper(), path)] = answer
        return self

    async def request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, Any] | None = None,
        json: Any = None,
        idempotency_key: str | None = None,
    ) -> Any:
        call = Call(method.upper(), path, query, json, idempotency_key)
        self.calls.append(call)
        key = (call.method, path)
        if key not in self.routes:
            raise AssertionError(f"FakeBackend: no answer set up for {method} {path}")
        answer = self.routes[key]
        if isinstance(answer, BaseException):
            raise answer
        if callable(answer):
            return answer(call)
        return answer


def tool_context(
    *,
    grant: Grant | None = None,
    settings: Settings | None = None,
    backend: Any = None,
    correlation_id: str = "test-correlation-id",
) -> ToolContext:
    """A :class:`ToolContext` with local defaults, for calling a tool module directly."""
    return ToolContext(
        grant=grant or local_grant(),
        settings=settings or Settings(),
        backend=backend or FakeBackend(),
        correlation_id=correlation_id,
    )
