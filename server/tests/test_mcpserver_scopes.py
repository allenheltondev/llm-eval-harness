"""Scopes (#132): which tools a grant gets, decided by area and ``readOnlyHint`` alone.

The first test iterates every tool every area module registers, so each tool a later
issue adds is covered without touching this file.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest
from mcp.server.fastmcp.exceptions import ToolError as SdkToolError

from nimbus.config import Settings
from nimbus.mcpserver import server as server_module
from nimbus.mcpserver.grant import AREAS, SCOPES, Grant, KeyUser, expand_scopes, local_grant
from nimbus.mcpserver.server import (
    INSTRUCTIONS,
    TOOL_MODULES,
    ScopedRegistrar,
    ServerDeps,
    build_server,
)
from nimbus.mcpserver.shared import DESTRUCTIVE, READ, WRITE
from nimbus.mcpserver.tools.bench_dispatch import EVIDENCE_TOOLS, SPENDING_TOOLS
from tests.fake_mcp_backend import FakeBackend, tool_context

USER = KeyUser(sub="sub-1", username="ada", email="ada@example.com")


def key_grant(*scopes: str, label: str = "laptop") -> Grant:
    return Grant(
        key_id="k1",
        label=label,
        scopes=tuple(expand_scopes(list(scopes))),
        user=USER,
        expires_at="2027-01-01T00:00:00Z",
    )


def deps(settings: Settings | None = None) -> ServerDeps:
    return ServerDeps(settings or Settings(), FakeBackend(), "cid")


def tools_of(server) -> dict:
    return {tool.name: tool for tool in server.list_tools()}


def every_tool(monkeypatch) -> dict:
    """Every tool every area registers, with each tool's dependency taken as available."""
    monkeypatch.setattr(server_module, "requirement_met", lambda requires, ctx: True)
    catalog = build_server(key_grant("all:write"), deps())
    return {
        name: (catalog.areas[name], tool.annotations)
        for name, tool in tools_of(catalog).items()
        if name != "whoami"
    }


@pytest.mark.parametrize("scope", SCOPES)
def test_each_scope_reaches_exactly_its_areas_tools(monkeypatch, scope):
    catalog = every_tool(monkeypatch)
    area, level = scope.split(":")
    expected = {
        name
        for name, (tool_area, annotations) in catalog.items()
        if tool_area == area and (level == "write" or annotations.readOnlyHint is True)
    }
    seen = set(tools_of(build_server(key_grant(scope), deps())))
    assert seen == expected | {"whoami"}


def test_read_scopes_never_reach_a_tool_that_changes_anything(monkeypatch):
    every_tool(monkeypatch)
    server = build_server(key_grant("all:read"), deps())
    for tool in server.list_tools():
        assert tool.annotations.readOnlyHint is True, tool.name
        assert not tool.annotations.destructiveHint, tool.name


def test_every_area_module_is_in_a_known_area():
    for area, module in TOOL_MODULES:
        assert area in AREAS
        assert callable(module.register)


def test_local_registers_every_available_tool(monkeypatch):
    catalog = set(every_tool(monkeypatch))
    local = set(tools_of(build_server(local_grant(), deps())))
    assert local == catalog | {"whoami"}


@pytest.mark.parametrize(
    "guarded", [SPENDING_TOOLS, EVIDENCE_TOOLS], ids=["spends-on-updraft", "writes-evidence"]
)
def test_only_bench_write_reaches_a_tool_that_spends_or_writes_evidence(monkeypatch, guarded):
    """A dispatch runs jobs on Updraft, and recorded validations and grades are what a
    ranking rests on: no scope but ``bench:write`` (alone or in ``all:write``) registers
    any of them."""
    catalog = every_tool(monkeypatch)
    assert guarded and set(guarded) <= set(catalog)
    for name in guarded:
        assert catalog[name] == ("bench", WRITE), name
    for scope in SCOPES:
        seen = set(tools_of(build_server(key_grant(scope), deps())))
        if scope == "bench:write":
            assert set(guarded) <= seen
        else:
            assert not seen & set(guarded), scope
    everything_else = [s for s in SCOPES if s != "bench:write"]
    seen = set(tools_of(build_server(key_grant(*everything_else), deps())))
    assert not seen & set(guarded)
    # A read-only key never sees them registered.
    assert not set(tools_of(build_server(key_grant("all:read"), deps()))) & set(guarded)


# -- the registrar, with a demonstration area ----------------------------------- #


def _list_benches() -> list:
    return []


def _dispatch() -> dict:
    return {"dispatched": True}


def _cancel() -> dict:
    return {"cancelled": True}


def _register_demo(registrar: ScopedRegistrar, ctx) -> None:
    registrar.register("list_benches", _list_benches, description="List.", annotations=READ)
    registrar.register("dispatch_bench", _dispatch, description="Dispatch.", annotations=WRITE)
    registrar.register("cancel_bench", _cancel, description="Cancel.", annotations=DESTRUCTIVE)
    registrar.register(
        "needs_updraft",
        _list_benches,
        description="Needs Updraft.",
        annotations=READ,
        requires=lambda ctx: ctx.settings.updraft_url is not None,
    )


@pytest.fixture
def demo_area(monkeypatch):
    module = SimpleNamespace(register=_register_demo)
    monkeypatch.setattr(server_module, "TOOL_MODULES", [("bench", module)])


@pytest.mark.usefixtures("demo_area")
@pytest.mark.parametrize(
    ("scopes", "expected"),
    [
        (("bench:read",), {"list_benches"}),
        (("bench:write",), {"list_benches", "dispatch_bench", "cancel_bench"}),
        (("bench:read", "bench:write"), {"list_benches", "dispatch_bench", "cancel_bench"}),
        (("all:read",), {"list_benches"}),
        (("runs:write",), set()),
        ((), set()),
    ],
)
def test_write_reaches_every_tool_and_read_only_the_read_only_ones(scopes, expected):
    server = build_server(key_grant(*scopes), deps())
    assert set(tools_of(server)) == expected | {"whoami"}


@pytest.mark.usefixtures("demo_area")
def test_a_tool_whose_dependency_is_missing_is_not_registered():
    without = build_server(key_grant("bench:read"), deps())
    assert "needs_updraft" not in tools_of(without)
    configured = Settings(updraft_url="https://updraft.example.com")
    assert "needs_updraft" in tools_of(build_server(key_grant("bench:read"), deps(configured)))


@pytest.mark.usefixtures("demo_area")
async def test_calling_a_tool_the_key_may_not_use_is_an_unknown_tool():
    server = build_server(key_grant("bench:read"), deps())
    with pytest.raises(SdkToolError, match="Unknown tool: dispatch_bench"):
        await server.call_tool("dispatch_bench", {})


@pytest.mark.usefixtures("demo_area")
async def test_registered_tools_are_guarded():
    server = build_server(key_grant("bench:write"), deps())
    result = await server.call_tool("dispatch_bench", {})
    assert result.structuredContent == {"dispatched": True}


def test_a_requirement_that_cannot_be_checked_counts_as_unavailable(caplog):
    def broken(ctx):
        raise RuntimeError("Secrets Manager unreachable")

    with caplog.at_level(logging.WARNING, logger="nimbus.mcpserver.server"):
        assert server_module.requirement_met(broken, tool_context()) is False
    assert "broken" in caplog.records[-1].getMessage()


def test_an_unknown_area_is_a_bug():
    with pytest.raises(ValueError, match="Unknown MCP tool area"):
        ScopedRegistrar(build_server(local_grant(), deps()), "billing", tool_context())


def test_a_tool_name_is_registered_once():
    server = build_server(local_grant(), deps())
    with pytest.raises(ValueError, match="registered twice"):
        server.add_tool("whoami", _dispatch, description="again", annotations=READ)


# -- whoami and the instructions ------------------------------------------------- #


async def test_whoami_says_who_the_key_is_and_what_it_may_do():
    server = build_server(key_grant("runs:read", "bench:write"), deps())
    result = await server.call_tool("whoami", {})
    assert result.structuredContent == {
        "label": "laptop",
        "scopes": ["runs:read", "bench:write"],
        "expires_at": "2027-01-01T00:00:00Z",
        "user": {"email": "ada@example.com"},
        "stack": {
            "deployed_table": False,
            "updraft_connected": False,
            "not_offered": [
                "No deployed table: the bench, suite and agent job tools and cloud "
                "evaluations are not offered.",
                "Updraft is not connected (no URL or API key): the tools that read its "
                "catalog or dispatch are not offered.",
            ],
        },
    }


async def test_whoami_says_when_the_stack_has_everything(monkeypatch):
    monkeypatch.setattr(server_module, "requirement_met", lambda requires, ctx: True)
    result = await build_server(key_grant("all:read"), deps()).call_tool("whoami", {})
    assert result.structuredContent["stack"] == {
        "deployed_table": True,
        "updraft_connected": True,
        "not_offered": [],
    }


async def test_whoami_locally_says_it_is_the_local_unauthenticated_server():
    result = await build_server(local_grant(), deps()).call_tool("whoami", {})
    body = result.structuredContent
    assert body["label"] == "local"
    assert body["scopes"] == list(SCOPES)
    assert body["user"] is None
    assert "local, unauthenticated" in body["server"]


async def test_whoami_for_a_grant_without_a_user():
    grant = Grant(key_id="k1", label="orphan", scopes=(), user=None)
    result = await build_server(grant, deps()).call_tool("whoami", {})
    assert result.structuredContent["user"] == {"email": None}


def test_the_instructions_name_the_first_tool_and_end_with_the_scopes():
    assert "whats_running" in INSTRUCTIONS
    # Beside Updraft's own server: configure there, measure here.
    assert "Updraft's own tools" in INSTRUCTIONS and "compare_agent_jobs" in INSTRUCTIONS
    server = build_server(key_grant("runs:read", "bench:write"), deps())
    assert server.lowlevel.instructions.endswith("This key may: runs:read, bench:write.")
    nothing = build_server(key_grant(), deps())
    assert nothing.lowlevel.instructions.endswith("This key may: nothing.")
