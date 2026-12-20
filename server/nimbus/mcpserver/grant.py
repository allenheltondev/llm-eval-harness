"""What a verified caller may do: the contract between keys and the endpoint (#128).

The endpoint (:mod:`nimbus.mcpserver.endpoint`, #129) asks a :class:`KeyVerifier` for
the :class:`Grant` behind a presented key and a :class:`UserDirectory` whether that
grant's user may still use this stack. Keys (:mod:`nimbus.mcpserver.keys`, #130)
implement both. With auth off, :func:`local_grant` stands in: every scope, no key.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

#: Areas group the tools. ``<area>:write`` reaches every tool in an area; ``<area>:read``
#: only the tools annotated ``readOnlyHint``. ``bench:write`` is the only scope that
#: reaches an Updraft dispatch.
AREAS: tuple[str, ...] = ("runs", "evals", "bench", "suites", "history")
SCOPES: tuple[str, ...] = tuple(f"{area}:{level}" for area in AREAS for level in ("read", "write"))


def expand_scopes(scopes: list[str] | tuple[str, ...]) -> list[str]:
    """``all:read`` / ``all:write`` expand to that level in every area."""
    out: list[str] = []
    for scope in scopes:
        if scope in ("all:read", "all:write"):
            level = scope.split(":", 1)[1]
            out.extend(f"{area}:{level}" for area in AREAS)
        else:
            out.append(scope)
    return out


@dataclass(frozen=True)
class KeyUser:
    """The Cognito user a key acts as."""

    sub: str
    username: str
    email: str | None = None


@dataclass(frozen=True)
class Grant:
    """A verified caller: the key (if any), its scopes, and who it acts as."""

    key_id: str | None
    label: str
    scopes: tuple[str, ...]
    user: KeyUser | None
    expires_at: str | None = None

    def allows(self, area: str, *, read_only: bool) -> bool:
        if f"{area}:write" in self.scopes:
            return True
        return read_only and f"{area}:read" in self.scopes


def local_grant() -> Grant:
    """The caller when auth is off (``make dev``, ``nimbus serve``): every scope."""
    return Grant(key_id=None, label="local", scopes=SCOPES, user=None)


class KeyVerifier(Protocol):
    def verify(self, presented: str) -> Grant | None:
        """The grant of a live key, or ``None`` for anything else (malformed, unknown,
        revoked, expired, wrong secret all look the same). Records last use; failing to
        record it never fails the call."""
        ...


class UserDirectory(Protocol):
    def may_use_stack(self, username: str) -> bool:
        """Whether this user is enabled and in ``NIMBUS_AUTH_REQUIRED_GROUP`` (any enabled
        user when no group is required). Raises if the directory cannot answer: the
        endpoint then refuses with 503 (fail closed)."""
        ...
