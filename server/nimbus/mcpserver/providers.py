"""Where the endpoint gets the key verifier and the user directory for a stack.

Two seams, so the endpoint (:mod:`nimbus.mcpserver.endpoint`) never knows how keys
are stored or how users are looked up (keys, #130), and tests can swap in fakes.
Either returning ``None`` with auth on means this stack cannot check MCP keys, and
the endpoint refuses every request (503) rather than letting one through unchecked.
"""

from __future__ import annotations

from nimbus.config import Settings
from nimbus.mcpserver import directory, keys
from nimbus.mcpserver.grant import KeyVerifier, UserDirectory


def get_key_verifier(settings: Settings) -> KeyVerifier | None:
    """The verifier for this stack's MCP keys: the keys in its table, or ``None`` when
    the stack has no table or no user pool (:func:`nimbus.mcpserver.keys.key_verifier`)."""
    return keys.key_verifier(settings)


def get_user_directory(settings: Settings) -> UserDirectory | None:
    """Whether a key's user may still use this stack, asked of its user pool; ``None``
    without one (:func:`nimbus.mcpserver.directory.user_directory`)."""
    return directory.user_directory(settings)
