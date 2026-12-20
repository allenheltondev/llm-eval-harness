"""Bearer-token authentication against a Cognito user pool.

The deployed server is the *only* gate between the internet and the AWS
account's Bedrock bill: its Lambda Function URL is ``AuthType: NONE`` and the
CloudFront distribution in front of it is a second unauthenticated door
(``docs/serverless-deploy-infra.md`` explains why CloudFront OAC cannot close
either one for a browser that POSTs). So the gate lives here, in the
application, where it works identically through both doors.

The pattern is the one ``readysetcloud/rsc-core`` uses: a Cognito user pool
plus an app client with ``USER_PASSWORD_AUTH``; the browser talks to
``cognito-idp`` directly (no Hosted UI, no SDK) and sends the resulting **ID
token** as ``Authorization: Bearer <jwt>``. Access tokens are accepted too, so
a non-browser client that prefers them is not locked out.

Configuration
-------------
Two settings switch the whole thing on; both come from the stack in a deployed
server and are simply absent locally::

    NIMBUS_AUTH_USER_POOL_ID   e.g. us-east-1_AbCdEfGhI
    NIMBUS_AUTH_CLIENT_ID      the app client id

A third, optional setting authorizes as well as authenticates::

    NIMBUS_AUTH_REQUIRED_GROUP   e.g. nimbus

With it set, a valid token is not enough: its ``cognito:groups`` must include
this group, or the request is refused with ``403 forbidden``. That is what
makes a *shared* pool safe -- one that several apps use and that anyone can
sign up to -- because signing up proves who someone is, not that they may run
evaluations on this stack's AWS bill.

With either of the first two unset :func:`auth_enabled` is false and :func:`require_auth` is a
no-op -- ``make dev``, the fake-model mode and the E2E suite run exactly as
before. With both set every router except ``/health`` requires a valid token
(``/health`` is where the SPA learns *that* auth is required, and which pool
to sign in against, so it has to stay reachable signed out).

Verification
------------
Signature and claims are checked with PyJWT against the pool's JWKS
(``https://cognito-idp.<region>.amazonaws.com/<pool>/.well-known/jwks.json``),
which is fetched once per process and re-fetched when a token names a key id
the cache has not seen (Cognito rotates keys). Beyond the signature and
``exp``, the checks are the ones Cognito documents for verifying its tokens:
``iss`` must be the pool, ``token_use`` must be ``id`` or ``access``, and the
client must match -- ``aud`` on an ID token, ``client_id`` on an access token.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

import httpx
import jwt
from fastapi import Depends, Request, status
from jwt import PyJWK, PyJWTError

from nimbus.config import Settings, get_settings
from nimbus.errors import AppError, UpstreamError
from nimbus.mcpserver.grant import Grant, KeyUser

logger = logging.getLogger(__name__)

#: The only signature algorithm Cognito user pools use.
_ALGORITHMS = ["RS256"]

#: The ASGI scope key an MCP tool's in-process call carries its verified grant under
#: (:mod:`nimbus.mcpserver.backend`). No ASGI server sets it from a request: uvicorn,
#: and the Lambda Web Adapter's proxy to it, build the scope from fixed fields, and a
#: header of the same name lands in ``scope["headers"]``, not here.
MCP_GRANT_SCOPE_KEY = "nimbus.mcp_grant"

#: The ``token_use`` values a Cognito pool mints, and the claim each one
#: carries the app client id in.
_CLIENT_CLAIM_BY_TOKEN_USE = {"id": "aud", "access": "client_id"}


class ForbiddenError(AppError):
    """A valid token for someone who has not been granted this stack."""

    status_code = status.HTTP_403_FORBIDDEN
    code = "forbidden"


class UnauthorizedError(AppError):
    """The request carried no usable bearer token.

    One status, one code: which check failed is logged, not disclosed -- a
    caller probing the API learns nothing from the message beyond "sign in".
    """

    status_code = status.HTTP_401_UNAUTHORIZED
    code = "unauthorized"


@dataclass(frozen=True)
class AuthConfig:
    """Everything the SPA needs to sign in, and the server needs to verify."""

    region: str
    user_pool_id: str
    client_id: str
    #: The group a token must carry in ``cognito:groups``; ``None`` for any.
    required_group: str | None = None

    @property
    def issuer(self) -> str:
        return f"https://cognito-idp.{self.region}.amazonaws.com/{self.user_pool_id}"

    @property
    def jwks_url(self) -> str:
        return f"{self.issuer}/.well-known/jwks.json"


def auth_config(settings: Settings) -> AuthConfig | None:
    """The pool this server verifies against, or ``None`` when auth is off."""
    if not settings.auth_user_pool_id or not settings.auth_client_id:
        return None
    return AuthConfig(
        region=settings.aws_region,
        user_pool_id=settings.auth_user_pool_id,
        client_id=settings.auth_client_id,
        required_group=settings.auth_required_group,
    )


def auth_enabled(settings: Settings) -> bool:
    """Whether every non-health route requires a bearer token."""
    return auth_config(settings) is not None


def health_block(settings: Settings) -> dict[str, Any]:
    """The ``auth`` object ``GET /health`` publishes.

    ``required`` tells the SPA whether to show a sign-in screen at all; the
    pool fields are exactly the inputs its Cognito calls need, and
    ``required_group`` names the group access takes. None of them is a secret --
    a user pool id and a public app client id are visible to every browser that
    signs in anyway.

    ``supports_required_group`` says this server *enforces* a required group
    when one is configured. A deploy that moves the stack to a shared pool
    checks it on the live server first (scripts/check-deploy-prerequisites.sh):
    code that predates the check would accept any account in that pool.
    """
    config = auth_config(settings)
    if config is None:
        return {"required": False, "supports_required_group": True}
    return {
        "required": True,
        "provider": "cognito",
        "region": config.region,
        "user_pool_id": config.user_pool_id,
        "client_id": config.client_id,
        "required_group": config.required_group,
        "supports_required_group": True,
    }


class JwksCache:
    """Process-lifetime cache of a pool's signing keys, keyed by ``kid``.

    A miss on a *known* pool re-fetches once (key rotation); a miss after a
    fresh fetch is a token this pool did not sign. Concurrent first requests
    share one fetch through the lock rather than each hitting Cognito.
    """

    def __init__(self) -> None:
        self._keys: dict[str, dict[str, PyJWK]] = {}
        self._lock = asyncio.Lock()

    def clear(self) -> None:
        self._keys.clear()

    async def key_for(self, config: AuthConfig, kid: str) -> PyJWK | None:
        keys = self._keys.get(config.jwks_url)
        if keys is not None and kid in keys:
            return keys[kid]
        async with self._lock:
            keys = self._keys.get(config.jwks_url)
            if keys is None or kid not in keys:
                keys = await self._fetch(config.jwks_url)
                self._keys[config.jwks_url] = keys
        return keys.get(kid)

    async def _fetch(self, url: str) -> dict[str, PyJWK]:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(url)
                response.raise_for_status()
                document = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            # Nothing can be verified without the keys, and that is the
            # server's problem, not the caller's: a 502, not a 401.
            raise UpstreamError(
                "Could not fetch the user pool's signing keys",
                detail={"jwks_url": url},
            ) from exc
        keys: dict[str, PyJWK] = {}
        for entry in document.get("keys", []):
            kid = entry.get("kid")
            if not isinstance(kid, str):
                continue
            try:
                keys[kid] = PyJWK(entry, algorithm=entry.get("alg") or _ALGORITHMS[0])
            except PyJWTError:
                logger.warning("Skipping unusable JWK %s from %s", kid, url)
        return keys


#: The one cache the dependency below reads. Tests reset it between cases.
jwks_cache = JwksCache()


def bearer_token(request: Request) -> str | None:
    """The token from ``Authorization: Bearer <token>``, or ``None``."""
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer":
        return None
    token = token.strip()
    return token or None


async def verify_token(token: str, config: AuthConfig) -> dict[str, Any]:
    """Return the verified claims of ``token`` or raise :class:`UnauthorizedError`."""
    try:
        header = jwt.get_unverified_header(token)
    except PyJWTError as exc:
        raise UnauthorizedError("A valid bearer token is required") from exc
    kid = header.get("kid")
    if not isinstance(kid, str):
        raise UnauthorizedError("A valid bearer token is required")

    key = await jwks_cache.key_for(config, kid)
    if key is None:
        logger.info("Rejected token signed by unknown key id %s", kid)
        raise UnauthorizedError("A valid bearer token is required")

    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=_ALGORITHMS,
            issuer=config.issuer,
            # `aud` is only present on ID tokens; the client check below
            # covers both token kinds explicitly instead.
            options={"verify_aud": False, "require": ["exp", "iss", "token_use"]},
        )
    except PyJWTError as exc:
        logger.info("Rejected bearer token: %s", exc)
        raise UnauthorizedError("A valid bearer token is required") from exc

    token_use = claims.get("token_use")
    client_claim = _CLIENT_CLAIM_BY_TOKEN_USE.get(token_use)
    if client_claim is None or claims.get(client_claim) != config.client_id:
        logger.info("Rejected %s token issued for another client", token_use)
        raise UnauthorizedError("A valid bearer token is required")
    return claims


async def require_auth(request: Request, settings: Settings = Depends(get_settings)) -> None:
    """Router-level dependency: reject the request unless it carries a valid token.

    A no-op when auth is not configured. With a required group, a valid token
    whose ``cognito:groups`` lacks it is ``403`` -- signed in, but not granted
    this stack. On success the verified claims are left on
    ``request.state.user`` for any handler that wants the caller's identity
    (spend is counted per ``sub``).

    An MCP tool's in-process call (:mod:`nimbus.mcpserver.backend`) is already
    authenticated: the endpoint verified its key and checked its user against the
    directory before any tool ran. It carries that grant in the ASGI scope, and is
    accepted as the grant's user, with claims shaped like a token's.
    """
    config = auth_config(settings)
    if config is None:
        return
    grant = request.scope.get(MCP_GRANT_SCOPE_KEY)
    if isinstance(grant, Grant) and grant.user is not None:
        request.state.user = mcp_claims(grant, grant.user)
        return
    token = bearer_token(request)
    if token is None:
        raise UnauthorizedError("A valid bearer token is required")
    claims = await verify_token(token, config)
    if config.required_group is not None:
        groups = claims.get("cognito:groups")
        if not isinstance(groups, list) or config.required_group not in groups:
            logger.info("Refused %s: not in group %s", claims.get("sub"), config.required_group)
            raise ForbiddenError(
                "This account has not been granted access to this Nimbus stack",
                detail={"required_group": config.required_group},
            )
    request.state.user = claims


def mcp_claims(grant: Grant, user: KeyUser) -> dict[str, Any]:
    """Token-shaped claims for an MCP key's user, so whatever reads ``request.state.user``
    (spend, for one) treats a tool's call as that person's."""
    claims: dict[str, Any] = {
        "sub": user.sub,
        "cognito:username": user.username,
        "token_use": "mcp_key",
        "nimbus:mcp_key_id": grant.key_id,
    }
    if user.email:
        claims["email"] = user.email
    return claims
