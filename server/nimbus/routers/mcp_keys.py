"""``/mcp-keys``: the Settings page's AI assistant keys (#131).

Lists, mints and revokes the personal keys an AI assistant presents to this stack's MCP
server (:mod:`nimbus.mcpserver.keys`, #130). Not ``/mcp-servers``: that is the other
direction, the MCP servers a *run* connects to.

Only a signed-in person reaches these, never a key:

- **A Cognito session.** The request must carry the verified claims
  :func:`nimbus.auth.require_auth` leaves on ``request.state.user``. A tool call the MCP
  endpoint makes in-process, as a key's user, is refused outright
  (:func:`refuse_mcp_grant`), so a key can never mint, list or revoke a key.
- **A recent sign-in to mint.** A key outlives the session that makes it, so only a
  token whose ``auth_time`` is within :data:`REAUTH_WINDOW` may mint; any other gets
  ``403 reauth_required`` and the page offers to sign in again.
- **Only as yourself.** The key acts as the caller: sub and username from the token,
  email from the token or the user pool. The body names a label, scopes and a lifetime,
  and nothing else is accepted.
- **Still a user of the stack.** The user pool is asked, as the MCP endpoint asks it on
  every request, and a pool that cannot answer refuses (503), never waves through.

With auth off (``make dev``, ``nimbus serve``) there are no keys to manage: the MCP
server is open on localhost with every scope, and these answer ``400 keys_unavailable``.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from fastapi import APIRouter, Body, Depends, Request, Response, status

from nimbus.auth import ForbiddenError, UnauthorizedError, auth_enabled
from nimbus.config import Settings, get_settings
from nimbus.errors import AppError, BadRequestError, ConflictError, NotFoundError
from nimbus.evals.ddb_reader import build_table
from nimbus.mcpserver.directory import user_directory
from nimbus.mcpserver.grant import AREAS, KeyUser
from nimbus.mcpserver.key_store import (
    MAX_LIVE_KEYS_PER_USER,
    DynamoKeyStore,
    KeyLimitError,
    KeyRecord,
    KeyStore,
    now_utc,
)
from nimbus.mcpserver.keys import DEFAULT_KEY_DAYS, MAX_KEY_DAYS, list_keys, mint_key, revoke_key

logger = logging.getLogger(__name__)

router = APIRouter(tags=["mcp-keys"])

#: How recent a sign-in must be to mint a key.
REAUTH_WINDOW = timedelta(minutes=15)

#: The ASGI scope key the MCP endpoint sets on a tool call it makes in-process as a
#: key's user (#129). A request carrying it came from an MCP key, not a person.
MCP_GRANT_SCOPE_KEY = "nimbus.mcp_grant"

_BODY_FIELDS = frozenset({"label", "scopes", "days"})


class KeysUnavailableError(AppError):
    """This server has no keys: auth is off, or it has no table or user pool."""

    status_code = status.HTTP_400_BAD_REQUEST
    code = "keys_unavailable"


class ReauthRequiredError(AppError):
    """The session signed in too long ago to mint a key."""

    status_code = status.HTTP_403_FORBIDDEN
    code = "reauth_required"


class DirectoryUnavailableError(AppError):
    """The user pool could not say whether the caller may use the stack."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    code = "unavailable"


class KeyDirectory(Protocol):
    """What these routes ask the user pool (:class:`CognitoUserDirectory`)."""

    def may_use_stack(self, username: str) -> bool: ...

    def email_of(self, username: str) -> str | None: ...


def get_key_store(settings: Settings = Depends(get_settings)) -> KeyStore | None:
    """The stack's keys, or ``None`` where there are none (no table or no pool)."""
    if not settings.eval_table or not settings.auth_user_pool_id:
        return None
    return DynamoKeyStore(build_table(settings.eval_table, settings.aws_region))


def get_key_directory(settings: Settings = Depends(get_settings)) -> KeyDirectory | None:
    """The stack's user pool, or ``None`` under the same condition as the store."""
    return user_directory(settings)  # type: ignore[return-value]


# --------------------------------------------------------------------------- #
# Who is asking
# --------------------------------------------------------------------------- #


def refuse_mcp_grant(request: Request) -> None:
    """Refuse a request the MCP endpoint made in-process as a key's user.

    The one place that knows how such a request is marked (:data:`MCP_GRANT_SCOPE_KEY`
    in the ASGI scope); whatever it carries, a key never manages keys.
    """
    if request.scope.get(MCP_GRANT_SCOPE_KEY) is not None:
        raise ForbiddenError("An MCP key cannot list, create or revoke MCP keys.")


class Caller:
    """The signed-in person, from their verified token."""

    def __init__(self, claims: dict[str, Any]) -> None:
        sub = claims.get("sub")
        # `cognito:username` on an ID token, `username` on an access token.
        username = claims.get("cognito:username") or claims.get("username")
        if not isinstance(sub, str) or not sub or not isinstance(username, str) or not username:
            raise UnauthorizedError("A valid bearer token is required")
        self.sub = sub.lower()
        self.username = username
        email = claims.get("email")
        self.email = email if isinstance(email, str) and email else None
        auth_time = claims.get("auth_time")
        valid = isinstance(auth_time, int | float) and not isinstance(auth_time, bool)
        self.auth_time = datetime.fromtimestamp(auth_time, UTC) if valid else None

    def mint_allowed_until(self, now: datetime) -> datetime | None:
        """Until when this session may mint; ``None`` once it must sign in again."""
        if self.auth_time is None:
            return None
        until = self.auth_time + REAUTH_WINDOW
        return until if until > now else None


def _caller(
    request: Request,
    settings: Settings,
    store: KeyStore | None,
    directory: KeyDirectory | None,
) -> tuple[Caller, KeyStore, KeyDirectory]:
    refuse_mcp_grant(request)
    if not auth_enabled(settings):
        raise KeysUnavailableError(
            "MCP keys are for a deployed stack. Here sign-in is off, and the MCP server "
            "is open on localhost with every scope: connect without a key."
        )
    if store is None or directory is None:
        raise KeysUnavailableError(
            "This server has no table or user pool to keep MCP keys in.",
        )
    claims = getattr(request.state, "user", None)
    if not isinstance(claims, dict):
        raise UnauthorizedError("A valid bearer token is required")
    caller = Caller(claims)
    try:
        allowed = directory.may_use_stack(caller.username)
    except Exception as exc:
        logger.warning("Could not ask the user pool about %s", caller.sub, exc_info=True)
        raise DirectoryUnavailableError(
            "Could not confirm this account may use the stack. Try again shortly."
        ) from exc
    if not allowed:
        raise ForbiddenError("This account has not been granted access to this Nimbus stack")
    return caller, store, directory


# --------------------------------------------------------------------------- #
# Views
# --------------------------------------------------------------------------- #


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment else None


def _view(record: KeyRecord, caller: Caller, now: datetime) -> dict[str, Any]:
    """A key as the page shows it: never the key or its hash, nor anyone's Cognito ids."""
    return {
        "id": record.id,
        "label": record.label,
        "scopes": list(record.scopes),
        "owner_email": record.user.email,
        "mine": record.user.sub == caller.sub,
        "created_at": record.created_at,
        "expires_at": record.expires_at,
        "last_used_at": record.last_used_at,
        "expired": record.expired(now),
    }


def _server_url(request: Request) -> str:
    """Where this stack's MCP server answers, as this request reached the API: a hint.

    The page derives the address from the API base it already uses; this is for any
    other client of these routes.
    """
    base = str(request.base_url).rstrip("/")
    path = request.url.path
    prefix = path[: -len("/mcp-keys")] if path.endswith("/mcp-keys") else ""
    return f"{base}{prefix}/mcp"


def _body(body: Any) -> tuple[str, list[str], int]:
    if not isinstance(body, dict):
        raise BadRequestError(
            "Send a JSON object: {label, scopes, days}.", code="invalid_key_request"
        )
    extra = sorted(set(body) - _BODY_FIELDS)
    if extra:
        raise BadRequestError(
            f"Unexpected field {', '.join(extra)}: a key always acts as you, and takes "
            "only a label, scopes and days.",
            code="invalid_key_request",
        )
    label = body.get("label")
    if not isinstance(label, str):
        raise BadRequestError("A label says who holds the key.", code="invalid_key_request")
    scopes = body.get("scopes")
    if not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes):
        raise BadRequestError("Scopes are a list of names.", code="invalid_key_request")
    days = body.get("days", DEFAULT_KEY_DAYS)
    if isinstance(days, bool) or not isinstance(days, int):
        raise BadRequestError(f"A key lives 1 to {MAX_KEY_DAYS} days.", code="invalid_key_request")
    return label, scopes, days


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #


@router.get("/mcp-keys")
def get_keys(
    request: Request,
    settings: Settings = Depends(get_settings),
    store: KeyStore | None = Depends(get_key_store),
    directory: KeyDirectory | None = Depends(get_key_directory),
) -> dict[str, Any]:
    """Every key (newest first), and what the page needs to make one."""
    caller, store, _ = _caller(request, settings, store, directory)
    now = now_utc()
    return {
        "keys": [_view(record, caller, now) for record in reversed(list_keys(store))],
        "server_url": _server_url(request),
        "areas": list(AREAS),
        "max_live_keys": MAX_LIVE_KEYS_PER_USER,
        "default_days": DEFAULT_KEY_DAYS,
        "max_days": MAX_KEY_DAYS,
        "mint_allowed_until": _iso(caller.mint_allowed_until(now)),
    }


@router.post("/mcp-keys", status_code=status.HTTP_201_CREATED)
def create_key(
    request: Request,
    body: Any = Body(default=None),
    settings: Settings = Depends(get_settings),
    store: KeyStore | None = Depends(get_key_store),
    directory: KeyDirectory | None = Depends(get_key_directory),
) -> dict[str, Any]:
    """Mint a key acting as the caller. The key is in this response and nowhere else."""
    caller, store, directory = _caller(request, settings, store, directory)
    now = now_utc()
    if caller.mint_allowed_until(now) is None:
        raise ReauthRequiredError(
            "For your security, sign in again to create an MCP key: keys can only be made "
            "within 15 minutes of signing in."
        )
    label, scopes, days = _body(body)
    email = caller.email
    if email is None:
        try:
            email = directory.email_of(caller.username)
        except Exception as exc:
            logger.warning("Could not look up the email of %s", caller.sub, exc_info=True)
            raise DirectoryUnavailableError(
                "Could not look up your account. Try again shortly."
            ) from exc
    user = KeyUser(sub=caller.sub, username=caller.username, email=email)
    try:
        minted = mint_key(store, label=label, scopes=scopes, user=user, days=days, now=now)
    except KeyLimitError as exc:
        raise ConflictError(
            f"You already hold {MAX_LIVE_KEYS_PER_USER} live MCP keys, the most one person "
            "may. Revoke one you no longer use first.",
            detail={"limit": MAX_LIVE_KEYS_PER_USER},
            code="key_limit",
        ) from exc
    record = minted.record
    logger.info(
        "MCP key %s (%s) minted from the app by %s: %s, expires %s",
        record.id,
        record.label,
        caller.sub,
        ",".join(record.scopes),
        record.expires_at,
    )
    return {"key": minted.key, "info": _view(record, caller, now)}


@router.delete("/mcp-keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_key(
    key_id: str,
    request: Request,
    settings: Settings = Depends(get_settings),
    store: KeyStore | None = Depends(get_key_store),
    directory: KeyDirectory | None = Depends(get_key_directory),
) -> Response:
    """Revoke a key, anyone's: its next request is refused. Already gone is fine too."""
    caller, store, _ = _caller(request, settings, store, directory)
    try:
        revoke_key(store, key_id)
        logger.info("MCP key %s revoked from the app by %s", key_id, caller.sub)
    except NotFoundError:
        pass
    return Response(status_code=status.HTTP_204_NO_CONTENT)
