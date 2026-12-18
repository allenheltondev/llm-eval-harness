"""Updraft's benchmark API contract, as Nimbus calls it: one place for the header, paths
and scopes (software-factory-cli #241).

Updraft serves its benchmark routes at its well-known host, ``https://updraft.<domain>``
(CloudFront forwards ``/api/*``), behind per-installation API keys sent as
:data:`API_KEY_HEADER`. A missing, unknown or revoked key is ``401``; a key without the
route's scope (:data:`SCOPES`) is ``403``. Both are turned into
:class:`UpdraftKeyRejectedError` / :class:`UpdraftScopeMissingError` here, for the server
and the CLI alike, so neither is mistaken for Updraft refusing the request itself.

Before #241 the same routes were reached SigV4-signed on Updraft's execute-api URL
(``UpdraftApiId``); that stays as a fallback, for one release, when no key is configured.

A key is a secret: nothing here logs it or puts it in an error. :func:`key_prefix` is the
most of one that is ever shown.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

from nimbus.errors import AppError

#: The header Updraft reads the API key from.
API_KEY_HEADER = "x-api-key"

#: The benchmark routes, relative to Updraft's base URL.
CATALOG_PATH = "/api/benchmark/catalog"
JOBS_PATH = "/api/benchmark/jobs"
VALIDATIONS_PATH = "/api/benchmark/validations"

#: The scope a key needs for each route (a validation is read with the scope that starts it).
SCOPE_READ = "benchmark:read"
SCOPE_DISPATCH = "benchmark:dispatch"
SCOPE_VALIDATE = "benchmark:validate"
SCOPES = {CATALOG_PATH: SCOPE_READ, JOBS_PATH: SCOPE_DISPATCH, VALIDATIONS_PATH: SCOPE_VALIDATE}

#: How many leading characters of a key are shown (the Settings screen, ``nimbus`` output).
KEY_PREFIX_LENGTH = 8
#: The longest key accepted; anything longer is not one.
MAX_KEY_LENGTH = 512


class UpdraftKeyRejectedError(AppError):
    """Updraft answered ``401``: the key is missing, unknown or revoked.

    Never ``401`` here: that status means *this* caller's session, and the app signs out
    on it. The upstream refused this server's credential, so it is a bad gateway."""

    status_code = 502
    code = "updraft_key_rejected"


class UpdraftScopeMissingError(AppError):
    """Updraft answered ``403``: the key is valid but lacks the route's scope."""

    status_code = 502
    code = "updraft_scope_missing"


def validation_path(validation_id: str) -> str:
    return f"{VALIDATIONS_PATH}/{validation_id}"


def scope_for(path: str) -> str | None:
    """The scope a key needs to call ``path`` (one of the paths above)."""
    for prefix, scope in SCOPES.items():
        if path == prefix or path.startswith(prefix + "/"):
            return scope
    return None


def base_url(url: str) -> str:
    """Updraft's base URL from ``url``: either the base itself (``https://updraft.<domain>``)
    or, as suite files written before #241 name it, the full jobs route."""
    url = url.strip().rstrip("/")
    for path in (JOBS_PATH, CATALOG_PATH):
        if url.endswith(path):
            return url[: -len(path)]
    return url


#: Hosts a key may be sent to over plain ``http``: this machine, for local development.
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def checked_base_url(url: str) -> str:
    """:func:`base_url`, checked: ``https`` (or ``http`` to exactly a loopback host), with a
    host and no user info, query or fragment -- a key is only ever sent there.

    Raises:
        ValueError: naming what is wrong, never echoing the URL's user info.
    """
    base = base_url(url)
    try:
        parts = urlsplit(base)
        port = parts.port  # raises on a malformed port
    except ValueError:
        raise ValueError("Updraft's URL is not a valid URL") from None
    del port
    if not parts.hostname:
        raise ValueError("Updraft's URL must name a host")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("Updraft's URL must not carry user info")
    if parts.query or parts.fragment or "?" in base or "#" in base:
        raise ValueError("Updraft's URL must not carry a query or fragment")
    if parts.scheme == "https":
        return base
    if parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS:
        return base
    raise ValueError("Updraft's URL must start with https:// (http only to localhost)")


def same_updraft(a: str, b: str) -> bool:
    """Whether two URLs name the same Updraft: scheme, host, port and base path equal."""
    try:
        one, two = urlsplit(base_url(a)), urlsplit(base_url(b))
        return (
            one.scheme.lower() == two.scheme.lower()
            and (one.hostname or "") == (two.hostname or "")
            and (one.port or _default_port(one.scheme)) == (two.port or _default_port(two.scheme))
            and one.path.rstrip("/") == two.path.rstrip("/")
            and not (one.username or two.username or one.password or two.password)
        )
    except ValueError:
        return False


def _default_port(scheme: str) -> int | None:
    return {"https": 443, "http": 80}.get(scheme.lower())


#: An Updraft API key: one URL-safe ASCII token (letters, digits and ``_.~+/=-``) of
#: :data:`MIN_KEY_LENGTH`-:data:`MAX_KEY_LENGTH` characters -- what a header can carry
#: as-is. Adjust here if Updraft's key format (software-factory-cli #241) differs.
KEY_PATTERN = re.compile(r"[A-Za-z0-9_.~+/=-]+")
#: The shortest key accepted: long enough that its shown prefix is at most half of it.
MIN_KEY_LENGTH = 2 * KEY_PREFIX_LENGTH


def key_ok(key: Any) -> bool:
    """Whether ``key`` can be an Updraft API key (:data:`KEY_PATTERN`)."""
    return (
        isinstance(key, str)
        and MIN_KEY_LENGTH <= len(key) <= MAX_KEY_LENGTH
        and KEY_PATTERN.fullmatch(key) is not None
    )


def key_prefix(key: str | None) -> str | None:
    """The first :data:`KEY_PREFIX_LENGTH` characters of a valid key, for recognising it;
    ``None`` for anything else, so no part of an invalid value is ever shown."""
    if not key_ok(key):
        return None
    return key[:KEY_PREFIX_LENGTH]


class UpdraftKeyInvalidError(AppError):
    """The configured key is not an Updraft API key: it is never sent."""

    status_code = 400
    code = "updraft_key_invalid"


def require_key(key: Any, source: str) -> str:
    """``key``, if it can be one; else :class:`UpdraftKeyInvalidError` naming ``source``
    (never the value)."""
    if not key_ok(key):
        raise UpdraftKeyInvalidError(
            f"The Updraft API key in {source} is not a valid key: set it again",
            detail={"source": source},
        )
    return key


def headers(api_key: str, *, json_body: bool = False) -> dict[str, str]:
    """The headers of one keyed call; the key is checked first, so an invalid value never
    reaches the HTTP client."""
    out = {API_KEY_HEADER: require_key(api_key, "this request")}
    if json_body:
        out["Content-Type"] = "application/json"
    return out


#: Updraft's ``403`` for a valid key of an installation not enabled for benchmarks.
WRONG_INSTALLATION = "installation_not_enabled"


def _disposition(body: Any) -> str | None:
    disposition = body.get("disposition") if isinstance(body, dict) else None
    return str(disposition) if disposition else None


def _names_scope(body: Any) -> bool:
    """Whether a ``403``'s body is the scope check's: it names no disposition (an
    authorizer's deny), or one about the key's scope. Any other disposition -- an actor
    not allowed, another installation's repository -- is Updraft refusing the request,
    not the key."""
    disposition = body.get("disposition") if isinstance(body, dict) else None
    if not disposition:
        return True
    return "scope" in str(disposition).lower() or str(disposition).lower() == "forbidden"


def auth_error(status: int, path: str, body: Any = None) -> AppError | None:
    """The error for Updraft's ``401``, or a scope ``403`` (:func:`_names_scope`), to a
    keyed call of ``path``; ``None`` for anything else."""
    if status == 401:
        return UpdraftKeyRejectedError(
            "Updraft rejected the API key (missing, unknown or revoked): set a current "
            "key for this installation",
            detail={"status": 401},
        )
    if status == 403 and _disposition(body) == WRONG_INSTALLATION:
        return UpdraftKeyRejectedError(
            "Updraft's API key belongs to an installation that is not enabled for "
            "benchmarks: issue a key from the benchmark installation",
            detail={"status": 403, "disposition": WRONG_INSTALLATION},
        )
    if status == 403 and _names_scope(body):
        scope = scope_for(path)
        return UpdraftScopeMissingError(
            f"Updraft's API key lacks the {scope or 'required'} scope: issue this "
            "installation a key with it in Updraft",
            detail={"status": 403, "scope": scope},
        )
    return None
