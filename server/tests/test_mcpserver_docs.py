"""docs/mcp-server.md keeps up with the server (#136): every tool any key can be offered
is in its tool table, with the scope that reaches it, and nothing there is stale."""

from __future__ import annotations

import re
from pathlib import Path

from nimbus.config import Settings
from nimbus.mcpserver import server as server_module
from nimbus.mcpserver.grant import Grant, KeyUser, expand_scopes
from nimbus.mcpserver.server import ServerDeps, build_server
from tests.fake_mcp_backend import FakeBackend


def _find_doc(start: Path) -> Path:
    """The nearest ``docs/mcp-server.md`` above ``start``. Searched for, not counted:
    mutmut runs these tests from a copy one level deeper (``server/mutants/tests``)."""
    for directory in start.parents:
        candidate = directory / "docs" / "mcp-server.md"
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f"docs/mcp-server.md is not above {start}")


DOC = _find_doc(Path(__file__).resolve())


def documented() -> dict[str, str]:
    """``{tool: scope cell}`` from the tool table's rows."""
    section = DOC.read_text().split("## Tools", 1)[1].split("\n## ", 1)[0]
    rows: dict[str, str] = {}
    for line in section.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 3 or not cells[0].startswith("`"):
            continue
        for name in re.findall(r"`([a-z_]+)`", cells[0]):
            rows[name] = cells[1]
    return rows


def registered(monkeypatch) -> dict[str, str]:
    """``{tool: the scope that reaches it}`` with every dependency taken as available."""
    monkeypatch.setattr(server_module, "requirement_met", lambda requires, ctx: True)
    grant = Grant("k", "docs", tuple(expand_scopes(["all:write"])), KeyUser("s", "u"))
    server = build_server(grant, ServerDeps(Settings(), FakeBackend(), "cid"))
    out = {}
    for tool in server.list_tools():
        area = server.areas.get(tool.name)
        if area is None:
            out[tool.name] = "every key"
        else:
            read = tool.annotations is not None and tool.annotations.readOnlyHint is True
            out[tool.name] = f"`{area}:{'read' if read else 'write'}`"
    return out


def test_every_tool_is_documented_with_its_scope(monkeypatch):
    docs, tools = documented(), registered(monkeypatch)
    assert sorted(set(tools) - set(docs)) == [], "registered but not in docs/mcp-server.md"
    assert sorted(set(docs) - set(tools)) == [], "in docs/mcp-server.md but not registered"
    wrong = {name: (docs[name], scope) for name, scope in tools.items() if docs[name] != scope}
    assert wrong == {}, "documented scope differs from the one that reaches the tool"


def test_the_doc_is_found_from_where_mutmut_runs_the_tests():
    repo = DOC.parents[1]
    for where in ("server/tests", "server/mutants/tests"):
        assert _find_doc(repo / where / "test_mcpserver_docs.py") == DOC
    try:
        _find_doc(Path("/test_mcpserver_docs.py"))
    except FileNotFoundError as exc:
        assert "is not above" in str(exc)
    else:  # pragma: no cover - the assertion is the point
        raise AssertionError("expected FileNotFoundError")
