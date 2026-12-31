"""The MCP server, built per request for one verified caller (after ``server.mjs``).

A tool belongs to an area (:data:`nimbus.mcpserver.grant.AREAS`). A grant with
``<area>:write`` gets every tool in it; one with ``<area>:read`` gets only the tools
annotated ``readOnlyHint``, and that annotation is the single source of truth for
it. A tool the caller may not use is never registered: it is absent from
``tools/list``, and calling it is an unknown-tool error. A tool whose dependency
this stack lacks (no Updraft, no deployed table) is not registered either, so the
model is never offered something that can only fail.

Adding an area's tools is a module, ``nimbus/mcpserver/tools/<area>.py``, with::

    def register(registrar: ScopedRegistrar, ctx: ToolContext) -> None:
        registrar.register("list_runs", list_runs, description=..., annotations=READ)

and one line in :data:`TOOL_MODULES`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from types import ModuleType
from typing import Any

from mcp.server.fastmcp.tools import ToolManager
from mcp.server.lowlevel import Server
from mcp.types import CallToolResult, Tool, ToolAnnotations

from nimbus.config import Settings
from nimbus.mcpserver.backend import Backend
from nimbus.mcpserver.grant import AREAS, Grant
from nimbus.mcpserver.shared import (
    READ,
    ToolContext,
    deployed_table,
    guarded,
    updraft_connected,
)
from nimbus.mcpserver.tools import (
    agent_jobs,
    bench_dispatch,
    bench_groupings,
    bench_reports,
    evals,
    history,
    runs,
    suites,
)

logger = logging.getLogger(__name__)

SERVER_NAME = "nimbus"
SERVER_VERSION = "1.0.0"

INSTRUCTIONS = (
    "Operate Nimbus, an LLM evaluation harness, as this key's user. "
    "Start with whats_running for benchmarks and evaluations still in flight. "
    "Run tools list models and toolsets and run one prompt; evaluation tools start an "
    "evaluation (a suite, inline cases, or grading existing runs) and read and compare "
    "results; history tools list and show past runs and evaluations. Bench tools build a "
    "bench (Updraft teams and tasks), preflight it and dispatch it to Updraft as ordinary "
    "jobs tagged with the benchmark, task, team and trial, and read its paired report, graded "
    "by hidden tests where a task has them, else from each job's review and CI. Hidden "
    "tests never run in this server: validate_bench qualifies a bench's and grade_bench grades "
    "its finished jobs on machines the stack starts for them. Suite tools save "
    "and read benchmark suite versions, "
    "the benchmarks launched from them, and whether benchmarks compare. Agent job tools "
    "read the finished Updraft jobs this stack stored, one by Updraft's stack and jobId, "
    "or compared by model over a window. Nimbus measures and never configures Updraft: "
    "change agents, teams, workflows and routing with Updraft's own tools, then measure the "
    "change here, with compare_agent_jobs over the windows before and after it or a "
    "benchmark. compare_bench_arms reads several benchmarks as one result, through the canonical "
    "sets, arm groups and task tags list_bench_groupings shows. "
    "Dispatching spends money on Updraft: run preflight_bench first, show the user its "
    "cost, blockers and warnings, and dispatch only with their confirmation. Starting runs "
    "and evaluations spends money on model calls. Every change goes through the same API "
    "the Nimbus app uses, as this key's user. Long work is resumable: when a tool says to "
    "call again, repeating it is safe. whoami says who this key is and what it may do, and "
    "what this stack has."
)

#: The tool modules, by area: ``(area, module)``, each module with a
#: ``register(registrar, ctx)``. A later issue adds its area with one line here.
TOOL_MODULES: list[tuple[str, ModuleType]] = [
    ("runs", runs),
    ("evals", evals),
    ("history", history),
    ("bench", bench_reports),
    ("bench", bench_groupings),
    ("bench", bench_dispatch),
    ("bench", agent_jobs),
    ("suites", suites),
]

#: Decides whether a tool's dependency is available on this stack.
Requirement = Callable[[ToolContext], bool]


@dataclass(frozen=True)
class ServerDeps:
    """What the endpoint gives the server besides the grant."""

    settings: Settings
    backend: Backend
    correlation_id: str


class NimbusServer:
    """The SDK's low-level server with the tools one caller may use.

    The SDK's ``FastMCP`` would do the same, but configures the root logger every time
    one is constructed, and this server is constructed on every request. Its tool
    manager is used here as it is there: input schemas from the tool's signature,
    arguments validated by pydantic, unknown tools refused.
    """

    def __init__(self, instructions: str) -> None:
        self.lowlevel: Server[Any, Any] = Server(
            SERVER_NAME, version=SERVER_VERSION, instructions=instructions
        )
        self.tools = ToolManager()
        #: Every registered tool's area (``None`` for whoami, which has none).
        self.areas: dict[str, str | None] = {}

        @self.lowlevel.list_tools()
        async def _list_tools() -> list[Tool]:
            return self.list_tools()

        # The tool manager validates arguments with the tool's own model.
        @self.lowlevel.call_tool(validate_input=False)
        async def _call_tool(name: str, arguments: dict[str, Any]) -> Any:
            return await self.tools.call_tool(name, arguments, convert_result=True)

    def add_tool(
        self,
        name: str,
        fn: Callable[..., Any],
        *,
        description: str,
        annotations: ToolAnnotations,
        title: str | None = None,
        area: str | None = None,
    ) -> None:
        if name in self.areas:
            raise ValueError(f"MCP tool {name!r} is registered twice")
        tool = self.tools.add_tool(
            fn, name=name, title=title, description=description, annotations=annotations
        )
        # A refusal names the argument at fault and never quotes what was sent: it may be a
        # hidden test, and this check runs before the tool's own body.
        arguments = tool.fn_metadata.arg_model
        arguments.model_config["hide_input_in_errors"] = True
        arguments.model_rebuild(force=True)
        self.areas[name] = area

    def list_tools(self) -> list[Tool]:
        return [
            Tool(
                name=info.name,
                title=info.title,
                description=info.description,
                inputSchema=info.parameters,
                annotations=info.annotations,
            )
            for info in self.tools.list_tools()
        ]

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        """Call a registered tool directly, as ``tools/call`` would (for tests)."""
        return await self.tools.call_tool(name, arguments, convert_result=True)


def requirement_met(requires: Requirement, ctx: ToolContext) -> bool:
    """Whether a tool's dependency is available. A check that fails counts as no: the
    tool is left out of this request, and the reason is logged."""
    try:
        return bool(requires(ctx))
    except Exception:
        logger.warning(
            "MCP tool requirement %s could not be checked (correlation id %s)",
            getattr(requires, "__name__", requires),
            ctx.correlation_id,
            exc_info=True,
        )
        return False


class ScopedRegistrar:
    """Registers the tools of one area that this caller may use; the rest are
    silently skipped."""

    def __init__(self, server: NimbusServer, area: str, ctx: ToolContext) -> None:
        if area not in AREAS:
            raise ValueError(f"Unknown MCP tool area {area!r}")
        self.area = area
        self._server = server
        self._ctx = ctx

    def allows(self, annotations: ToolAnnotations) -> bool:
        return self._ctx.grant.allows(self.area, read_only=annotations.readOnlyHint is True)

    def register(
        self,
        name: str,
        fn: Callable[..., Any],
        *,
        description: str,
        annotations: ToolAnnotations,
        title: str | None = None,
        requires: Requirement | None = None,
    ) -> bool:
        """Register ``fn`` as tool ``name`` if the grant reaches it and its dependency is
        available. Returns whether it was registered."""
        if not self.allows(annotations):
            return False
        if requires is not None and not requirement_met(requires, self._ctx):
            return False
        self._server.add_tool(
            name,
            guarded(fn, correlation_id=self._ctx.correlation_id),
            title=title,
            description=description,
            annotations=annotations,
            area=self.area,
        )
        return True


def whoami_body(grant: Grant) -> dict[str, Any]:
    if grant.key_id is None:
        return {
            "label": grant.label,
            "scopes": list(grant.scopes),
            "expires_at": None,
            "user": None,
            "server": (
                "This is the local, unauthenticated Nimbus server: no key is needed and "
                "every scope is granted."
            ),
        }
    return {
        "label": grant.label,
        "scopes": list(grant.scopes),
        "expires_at": grant.expires_at,
        "user": {"email": grant.user.email if grant.user else None},
    }


def stack_body(ctx: ToolContext) -> dict[str, Any]:
    """What this stack has, so a missing tool's reason is known: the deployed table
    (benches, suites, agent jobs, cloud evaluations) and a connection to Updraft."""
    table = requirement_met(deployed_table, ctx)
    updraft = requirement_met(updraft_connected, ctx)
    missing = []
    if not table:
        missing.append(
            "No deployed table: the bench, suite and agent job tools and cloud evaluations "
            "are not offered."
        )
    if not updraft:
        missing.append(
            "Updraft is not connected (no URL or API key): the tools that read its catalog "
            "or dispatch are not offered."
        )
    return {"deployed_table": table, "updraft_connected": updraft, "not_offered": missing}


def build_server(grant: Grant, deps: ServerDeps) -> NimbusServer:
    """The server for one request: whoami, and every tool ``grant`` reaches."""
    scopes = ", ".join(grant.scopes) or "nothing"
    server = NimbusServer(f"{INSTRUCTIONS} This key may: {scopes}.")
    ctx = ToolContext(
        grant=grant,
        settings=deps.settings,
        backend=deps.backend,
        correlation_id=deps.correlation_id,
    )

    def whoami() -> dict[str, Any]:
        """This key's label, scopes, expiry, and the user it acts as."""
        return {**whoami_body(grant), "stack": stack_body(ctx)}

    server.add_tool(
        "whoami",
        guarded(whoami, correlation_id=deps.correlation_id),
        title="Who am I",
        description=(
            "This key's label, scopes, expiry and the user it acts as, and what this stack "
            "has (its table, Updraft), which decides the tools offered."
        ),
        annotations=READ,
    )
    for area, module in TOOL_MODULES:
        module.register(ScopedRegistrar(server, area, ctx), ctx)
    return server
