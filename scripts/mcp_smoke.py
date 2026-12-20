#!/usr/bin/env python3
"""Smoke-check a stack's MCP server with a real key (docs/mcp-server.md).

``deploy_smoke.py`` proves anonymously that the endpoint is reachable and refuses a
caller without a key. This one goes further with a key, so it is run by hand, not on
every deploy: it connects with the official MCP client exactly as Claude Code does,
calls ``whoami`` and ``whats_running``, and lists the tools. Give it a **read-only**
key (``nimbus keys create ... --scope all:read --days 1``) and it also checks that no
tool which spends on Updraft or a model is offered; it never calls one either way.

Usage::

    NIMBUS_MCP_URL=https://<your-stack>/api/v1/mcp NIMBUS_MCP_KEY=nimbusmcp_... \\
      uv run --project server python scripts/mcp_smoke.py

The key is read from the environment only, never a flag, so it stays out of shell
history and process listings. Exit code is 0 only if every check passes.
"""

from __future__ import annotations

import asyncio
import os
import sys
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

#: Tools that start work someone pays for. A read-only key must never be offered one.
SPENDING = frozenset(
    {
        "dispatch_bench",
        "dispatch_bench_suite",
        "validate_bench_case",
        "start_run",
        "start_evaluation",
    }
)


async def smoke(url: str, key: str) -> list[str]:
    """Run the checks; return the names of those that failed."""
    failed: list[str] = []

    def check(name: str, ok: bool, detail: Any = "") -> None:
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))
        if not ok:
            failed.append(name)

    http = httpx.AsyncClient(headers={"authorization": f"Bearer {key}"}, timeout=60)
    async with (
        http,
        streamable_http_client(url, http_client=http) as (read, write, _),
        ClientSession(read, write) as client,
    ):
        init = await client.initialize()
        check("initialize", init.serverInfo.name == "nimbus", init.serverInfo.name)

        me = await client.call_tool("whoami", {})
        scopes = (me.structuredContent or {}).get("scopes") or []
        check("whoami", not me.isError, f"label={(me.structuredContent or {}).get('label')!r}")

        names = {tool.name for tool in (await client.list_tools()).tools}
        check("tools/list", "whoami" in names, f"{len(names)} tools")
        if scopes and all(scope.endswith(":read") for scope in scopes):
            offered = sorted(names & SPENDING)
            check("a read-only key is offered nothing that spends", not offered, offered or "")
        else:
            print("SKIP  read-only check: this key can write; use an all:read key for it")

        if "whats_running" in names:
            running = await client.call_tool("whats_running", {})
            skipped = (running.structuredContent or {}).get("skipped")
            check("whats_running", not running.isError, f"skipped={skipped!r}")
    return failed


def main() -> int:
    url, key = os.environ.get("NIMBUS_MCP_URL"), os.environ.get("NIMBUS_MCP_KEY")
    if not url or not key:
        print("mcp_smoke: set NIMBUS_MCP_URL and NIMBUS_MCP_KEY", file=sys.stderr)
        return 2
    print(f"Smoking {url}\n")
    failed = asyncio.run(smoke(url, key))
    print(f"\n{'Failed: ' + ', '.join(failed) if failed else 'All checks passed'}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
