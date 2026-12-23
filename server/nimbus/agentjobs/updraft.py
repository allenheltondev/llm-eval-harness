"""Updraft's team run API contract, as Nimbus calls it: one place for the header, paths
and scopes (software-factory-cli #241).

Updraft has no notion of a benchmark. It starts *team runs*: one job per team on the same
issue, from the same commit, each stamped with the tags Nimbus sends. The benchmark, its
tasks and its trials are Nimbus's, carried in those tags.

Updraft serves its team run routes at its well-known host, ``https://updraft.<domain>``
(CloudFront forwards ``/api/*``), behind per-installation API keys sent as
:data:`API_KEY_HEADER`. A missing, unknown or revoked key is ``401``; a key without the
route's scope (:data:`SCOPES`) is ``403``. Both are turned into
:class:`UpdraftKeyRejectedError` / :class:`UpdraftScopeMissingError` here, for the server
and the CLI alike, so neither is mistaken for Updraft refusing the request itself.

The key is the only way in: Updraft's routes no longer accept SigV4 (software-factory-cli
#242), so Nimbus has no fallback without one.

A key is a secret: nothing here logs it or puts it in an error. :func:`key_prefix` is the
most of one that is ever shown.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from nimbus.errors import AppError

#: The header Updraft reads the API key from.
API_KEY_HEADER = "x-api-key"

#: The team run routes, relative to Updraft's base URL.
CATALOG_PATH = "/api/team-runs/catalog"
RUNS_PATH = "/api/team-runs"
#: One job of a team run: ``{JOBS_PATH}/{jobId}``.
JOBS_PATH = "/api/team-runs/jobs"

#: The scope a key needs for each route. The runs path comes last: the
#: others begin with it (:func:`scope_for`, :func:`base_url`).
SCOPE_READ = "team-runs:read"
SCOPE_DISPATCH = "team-runs:start"
SCOPES = {CATALOG_PATH: SCOPE_READ, JOBS_PATH: SCOPE_READ, RUNS_PATH: SCOPE_DISPATCH}

#: The label an issue must carry, applied by the run's actor, for Updraft to start a team
#: run on it.
TEAM_RUN_LABEL = "updraft:team-run"


#: How a benchmark's cells reach Updraft, recorded with each dispatch. A record made before
#: team runs has none: Updraft named those jobs and pinned their commits under other keys, so
#: sending their cells again would start every job a second time.
TRANSPORT = "team-runs"
LEGACY_RESUME = (
    "this benchmark is from before team runs replaced Updraft's benchmark routes, and "
    "nothing on record shows it was never sent. Updraft no longer recognises jobs started "
    "that way, so sending it again could start them all a second time. Its finished jobs "
    "stay in its report; run what is left under a new benchmark id."
)


#: Why Updraft throttles a team's job (its ``reason``), in words. It keeps nothing of a
#: throttled job: the job starts only when it is sent again.
THROTTLE_REASONS = {
    "concurrent_jobs": "the installation is running as many jobs as it may",
    "platform_concurrency": "Updraft is running as many jobs as it can",
    "agent_concurrency": "a team's agents are running as many jobs as they may",
    "jobs_per_day": "the installation's jobs for today are used up (resets at 00:00 UTC)",
    "microvm_minutes": "the installation's compute minutes for the month are taken "
    "(running jobs give back what they do not use)",
    # Nimbus's own, not Updraft's: a request that got no answer, or a 5xx.
    "updraft_unavailable": "Updraft is not answering",
}
#: Why nothing starts when it is Updraft that is down.
UNAVAILABLE = "updraft_unavailable"
#: The one reason that is about the team asked for; any other holds for every team.
TEAM_REASON = "agent_concurrency"
#: Another request is starting the job at this moment: it is sent again shortly.
IN_PROGRESS = "team_run_in_progress"


def waits(run: Mapping[str, Any]) -> bool:
    """Whether a team's job did not start only for now, and starts by being sent again."""
    return run.get("status") == 429 or run.get("disposition") == IN_PROGRESS


def throttle_words(reason: str | None) -> str:
    return THROTTLE_REASONS.get(reason or "", "Updraft has no room for more jobs now")


def run_key(benchmark_id: str, task_id: str, trial: int, attempt: int = 0) -> str:
    """Updraft's name for one task and trial of a benchmark: it starts one job per run key
    and team, and pins the commit and config of the run to the key's first request. So a
    retry (``attempt`` 1 and up) is a run of its own, ``...:retry1``. Updraft takes letters,
    digits and ``_.:-``, at most 200 of them; no id holds a ``:``, so no two runs share a key."""
    return f"{benchmark_id}:{task_id}:{trial}" + (f":retry{attempt}" if attempt else "")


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


def scope_for(path: str) -> str | None:
    """The scope a key needs to call ``path`` (one of the paths above)."""
    for prefix, scope in SCOPES.items():
        if path == prefix or path.startswith(prefix + "/"):
            return scope
    return None


def base_url(url: str) -> str:
    """Updraft's base URL from ``url``: either the base itself (``https://updraft.<domain>``)
    or the full route of one of the paths above."""
    url = url.strip().rstrip("/")
    for path in (CATALOG_PATH, RUNS_PATH):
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


#: The keys Updraft issues: ``updraft_tr_<installation>_<key id>_<secret>``.
ISSUED_KEY = re.compile(r"updraft_tr_([1-9][0-9]{0,15})_[0-9a-f]{16}_[0-9a-f]{64}")


def installation_of(key: str) -> str | None:
    """The installation a key is for; ``None`` when it does not say. Updraft looks a key up
    under the installation it names, so one naming another than its own is no key at all."""
    named = ISSUED_KEY.fullmatch(key)
    return named.group(1) if named else None


class UpdraftInstallationError(AppError):
    """The key is for an installation whose jobs are not this tenant's. Not ``403``: the app
    takes that to mean the account has no access to this stack at all."""

    status_code = 409
    code = "updraft_installation_not_owned"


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
    if status == 403 and _names_scope(body):
        scope = scope_for(path)
        return UpdraftScopeMissingError(
            f"Updraft's API key lacks the {scope or 'required'} scope: issue this "
            "installation a key with it in Updraft",
            detail={"status": 403, "scope": scope},
        )
    return None
