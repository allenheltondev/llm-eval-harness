"""The MCP server's tools, one module per area (``runs.py``, ``bench.py``, ...).

Each module has ``register(registrar, ctx)`` and is listed in
:data:`nimbus.mcpserver.server.TOOL_MODULES`; the registrar decides which of its
tools the caller gets (:mod:`nimbus.mcpserver.server`).
"""
