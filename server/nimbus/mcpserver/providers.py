"""Where the endpoint gets the key verifier and the user directory for a stack.

Two seams, so the endpoint (:mod:`nimbus.mcpserver.endpoint`) never knows how keys
are stored or how users are looked up (keys, #130), and tests can swap in fakes.
Either returning ``None`` with auth on means this stack cannot check MCP keys, and
the endpoint refuses every request (503) rather than letting one through unchecked.
"""

from __future__ import annotations

from nimbus.config import Settings
from nimbus.mcpserver.grant import KeyVerifier, UserDirectory


def get_key_verifier(settings: Settings) -> KeyVerifier | None:
    """The verifier for this stack's MCP keys; ``None`` until keys exist (#130)."""
    return None


def get_user_directory(settings: Settings) -> UserDirectory | None:
    """The directory that says whether a key's user may still use this stack;
    ``None`` until keys exist (#130)."""
    return None
