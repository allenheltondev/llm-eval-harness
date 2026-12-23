"""Trajectory comparison: choose two attempts and compare the available evidence.

Pure functions over two attempt documents — no reads, no model calls (:issue:`#122`,
part of #114). The router or a test hands the stored documents here; this module
normalizes each side by its own source's rules and decides what the pair can
honestly support.

**Two sources, two rule sets.** A *native run* is one Nimbus run
(``{id,status,config:{user,case_id},model_id,system_prompt,user_prompt,
tool_transcript,metrics,error}``); an *Updraft job* is a finished agent job
(``{id,stack,job_id,tenant_id,repository,issue,kind,status,outcome,
verification_passed,tags,ran,steps,telemetry}``). Each side is normalized by its
own rules into one attempt shape, so a native run and an Updraft job can be put
side by side without pretending they recorded the same things. Top-level
*enriched* native fields (``task_id``, ``arm``, ``trial``, ``base_sha``,
``issue_fingerprint``, ``outcome``) are deliberately **not** read: they are not
part of the native contract, and reading them would let a caller smuggle
identity the run never recorded.

**What the comparison refuses.** A paired conclusion is allowed only when the
two sides are not the same attempt, the task and the starting revision are
*verified*, and both outcomes are decided (``success``/``failure``). Task
identity is verified only by equal non-empty ``task_id``, equal
repository+issue, or equal same-kind fingerprints; a positive mismatch on any
of those means *different task*, and anything short of verification means
*unverifiable*. When either side is an Updraft job, both starting revisions
must be present and equal — two native runs are exempt, because a native run
records no revision at all. Mixed evidence levels are flagged and never
support winner, cost or speed conclusions.

**Redaction.** Values under ``api_key`` and ``Authorization`` keys and
``password=...`` values inside strings are replaced with a marker, recursively,
and a secret value is scrubbed from every string it appears in — a tool call
that echoes its own credential must not leak it through a neighbouring field.
The comparison document's own structural and enum fields (source, evidence
level, outcome class, flag codes, severity, conclusion level) are never
scrubbed, so content that merely looks like a secret cannot corrupt the
verdict. Missing fields stay ``None`` and are named in ``missing_fields``: a
model is never invented and a missing cost is never reported as ``0``.

**Access** is checked on both sides *before* normalization, and a refusal names
only the side ("The left attempt is not available to you"), leaking no marker,
identity or steps.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from nimbus.errors import AppError

#: The two attempt sources this module reads.
NATIVE_RUN = "native_run"
UPDRAFT_JOB = "updraft_job"
SOURCES = (NATIVE_RUN, UPDRAFT_JOB)

#: Evidence levels, most to least informative.
DETAILED = "detailed"
STEP_SUMMARY = "step_summary"
AGGREGATE = "aggregate"
IDENTITY_ONLY = "identity_only"

#: Outcome classes a paired conclusion may rest on.
DECIDED_OUTCOMES = ("success", "failure")

#: Step kinds that write the code, as opposed to reviewing it (matches
#: ``nimbus.agentjobs.store.AUTHOR_STEP_KINDS``; repeated here so this module
#: stays importable without the DynamoDB-backed store).
AUTHOR_STEP_KINDS = ("implement", "revision")
REVIEW_STEP_KIND = "review"

#: The Updraft step fields this module copies. Anything else a newer Updraft
#: adds is ignored rather than passed through unreviewed.
UPDRAFT_STEP_FIELDS = (
    "kind",
    "agent",
    "adapter",
    "model",
    "effort",
    "model_source",
    "usage",
    "outcome",
    "verification_passed",
    "publication",
    "review",
)

#: Dict keys whose values are secrets, compared case-insensitively.
SECRET_KEYS = frozenset({"api_key", "authorization"})
#: The marker a redacted value is replaced with; it contains both ``redact``
#: and ``***`` so either spelling of the contract's marker is recognisable.
REDACTED = "***redacted***"
#: ``password=...`` inside a string. The value may be double-quoted,
#: single-quoted or bare; a bare value stops at the first whitespace or one of
#: ``& ; " ' , }`` so a trailing delimiter is not collected as part of it.
_PASSWORD_VALUE = re.compile(
    r"(?i)(password=)(?:\"([^\"]*)\"|'([^']*)'|([^\s&;\"',}]+))"
)
#: A ``Bearer``/``Basic`` token inside a string stored under a secret key.
_AUTH_TOKEN = re.compile(r"(?i)^\s*[\"']?\s*(?:bearer|basic)\s+([^\s&;\"',}]+)")
#: A collected secret shorter than this is redacted where it sits but not
#: scrubbed everywhere: replacing every occurrence of a two-character string
#: would shred the document rather than protect it.
MIN_SCRUB_LENGTH = 4

#: Runner outcomes that mean the agent's work succeeded or failed, as Updraft
#: records them (``nimbus.agentjobs.compare``).
_SUCCEEDED = "succeeded"
_FAILURE_OUTCOMES = frozenset({"failed", "timed_out"})
#: Runner outcomes that say nothing about the agent -- the job never got a
#: fair run, was stopped by someone, or the infrastructure around it failed.
#: Mirrors ``nimbus.agentjobs.compare.NOT_ATTRIBUTABLE_OUTCOMES``; repeated
#: here so this module stays importable without the DynamoDB-backed store.
_NOT_ATTRIBUTABLE_OUTCOMES = frozenset(
    {
        "launch_failed",
        "throttled",
        "superseded",
        "microvm_gone",
        "released_by_admin",
        "terminated",
        "runner_error",
        "state_not_saved",
    }
)
#: ``updraft run-event`` outcomes under which no agent work was judged, or the
#: agent's work succeeded and only publishing it failed. Mirrors
#: ``nimbus.agentjobs.compare.UPDRAFT_NOT_ATTRIBUTABLE_OUTCOMES``.
_UPDRAFT_NOT_ATTRIBUTABLE_OUTCOMES = frozenset(
    {
        "nothing-to-do",
        "canceled",
        "superseded",
        "deferred",
        "not-started",
        "state-pending",
        "error",
        "publish-failed",
    }
)
#: The ``updraft run-event`` outcome when its agent's work failed.
_UPDRAFT_FAILED = "failed"


class TrajectoryError(AppError):
    """Base class for trajectory-comparison errors."""

    status_code = 400
    code = "trajectory_error"


class TrajectoryRestricted(TrajectoryError):
    """The viewer may not see one side; the message names only the side."""

    status_code = 403
    code = "trajectory_restricted"


class TrajectoryUnknownSource(TrajectoryError):
    """A ``left_source``/``right_source`` that is not a known attempt source."""

    status_code = 400
    code = "trajectory_unknown_source"


# --------------------------------------------------------------------------- #
# Redaction
# --------------------------------------------------------------------------- #


def _is_secret_key(key: Any) -> bool:
    return isinstance(key, str) and key.lower() in SECRET_KEYS


def _strings_of(value: Any):
    """Yield every string in *value*, at any depth."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _strings_of(item)
    elif isinstance(value, Sequence):
        for item in value:
            yield from _strings_of(item)


def _password_secrets(text: str) -> list[str]:
    """The values of the ``password=...`` assignments inside *text*."""
    secrets = []
    for match in _PASSWORD_VALUE.finditer(text):
        secret = next((group for group in match.groups()[1:] if group), "")
        if secret:
            secrets.append(secret)
    return secrets


def _collect_secrets(value: Any, into: set[str]) -> None:
    """Every secret value in *value*: under secret keys, and ``password=`` in strings."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            if _is_secret_key(key):
                # Everything nested under a secret key is secret, not just a
                # direct string: collect all of it, plus any Bearer/Basic token.
                for text in _strings_of(item):
                    if text:
                        into.add(text)
                    match = _AUTH_TOKEN.match(text)
                    if match and match.group(1):
                        into.add(match.group(1))
            else:
                _collect_secrets(item, into)
    elif isinstance(value, Sequence) and not isinstance(value, str):
        for item in value:
            _collect_secrets(item, into)
    elif isinstance(value, str):
        into.update(_password_secrets(value))


def _scrub_string(value: str, secrets: frozenset[str]) -> str:
    """*value* with ``password=`` values and collected secrets replaced."""
    # The password substitution runs first and keeps the ``password=`` key
    # name, so a collected password is replaced where it sits; the collected
    # secrets are then scrubbed longest-first so a short secret that is a
    # substring of a longer one cannot leave the longer one's remainder.
    redacted = _PASSWORD_VALUE.sub(lambda m: m.group(1) + REDACTED, value)
    for secret in sorted(secrets, key=len, reverse=True):
        if len(secret) >= MIN_SCRUB_LENGTH and secret in redacted:
            redacted = redacted.replace(secret, REDACTED)
    return redacted


def _redact(
    value: Any,
    secrets: frozenset[str],
    path: tuple[str, ...] = (),
    protect: frozenset[tuple[str, ...]] = frozenset(),
) -> Any:
    """*value* with secrets replaced by :data:`REDACTED`, recursively.

    Values under ``api_key``/``Authorization`` keys are replaced wholesale;
    ``password=...`` values inside strings are replaced in place; and any
    string containing a collected secret has that secret scrubbed, so a value
    cannot leak through a field that merely echoes it.

    Paths in *protect* are copied verbatim: the comparison document's own
    structural and enum fields (source, evidence level, outcome class, flag
    codes, severity, conclusion level) are never scrubbed, so a tool output
    that happens to contain ``password=detail`` cannot corrupt the verdict.
    Lists add no path segment, so a protected list is protected whole.
    """
    if isinstance(value, Mapping):
        redacted = {}
        for key, item in value.items():
            if _is_secret_key(key):
                redacted[key] = REDACTED
                continue
            child = (*path, key)
            if child in protect and isinstance(item, (str, list)):
                redacted[key] = list(item) if isinstance(item, list) else item
            else:
                redacted[key] = _redact(item, secrets, child, protect)
        return redacted
    if isinstance(value, Sequence) and not isinstance(value, str):
        return [_redact(item, secrets, path, protect) for item in value]
    if isinstance(value, str):
        return _scrub_string(value, secrets)
    return value


def redact(value: Any) -> Any:
    """Redact *value* per this module's rules (see the module docstring)."""
    secrets: set[str] = set()
    _collect_secrets(value, secrets)
    return _redact(value, frozenset(secrets))


#: Paths in the comparison document whose values are the document's own
#: structural and enum fields, never free-form content: they are copied
#: verbatim by the final redaction pass so a tool output that happens to
#: contain ``password=detail`` (or ``password=none``/``password=success``)
#: cannot corrupt an evidence level, outcome class, flag code or the paired
#: conclusion. Paths are matched exactly; lists add no segment, so
#: ``("attempts", "steps", "kind")`` protects every step's ``kind``.
_STRUCTURAL_PATHS = frozenset(
    {
        ("attempts", "source"),
        ("attempts", "evidence_level"),
        ("attempts", "task_fingerprint_kind"),
        ("attempts", "identity", "kind"),
        ("attempts", "outcome", "status"),
        ("attempts", "outcome", "outcome"),
        ("attempts", "outcome", "outcome_class"),
        ("attempts", "credited_step", "kind"),
        ("attempts", "steps", "kind"),
        ("attempts", "steps", "outcome"),
        ("attempts", "steps", "missing_fields"),
        ("attempts", "missing_fields"),
        ("flags", "code"),
        ("flags", "severity"),
        ("paired_conclusion", "level"),
    }
)


# --------------------------------------------------------------------------- #
# Normalization helpers
# --------------------------------------------------------------------------- #


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _text(value: Any) -> str | None:
    """A non-empty string, else ``None`` (an empty string reports nothing)."""
    return value if isinstance(value, str) and value else None


def _prompt_fingerprint(system_prompt: Any, user_prompt: Any) -> str | None:
    """A stable fingerprint of a native run's prompts, or ``None`` when neither was recorded."""
    if not isinstance(system_prompt, str) and not isinstance(user_prompt, str):
        return None
    canonical = json.dumps(
        {"system_prompt": system_prompt, "user_prompt": user_prompt}, sort_keys=True
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _native_outcome_class(status: Any) -> str:
    if status == "completed":
        return "success"
    if status == "error":
        return "failure"
    return "unresolved"


def _updraft_outcome_class(outcome: Any, updraft_outcome: Any = None) -> str:
    """The job's outcome class, from the fields the Updraft contract carries.

    When the stored job carries ``updraft_outcome`` — ``updraft run-event``'s
    own summary of whether the agent ran and how that went — the class follows
    :func:`nimbus.agentjobs.compare.outcome_class`, mapped onto this module's
    three classes: a runner outcome that says nothing about the agent, or an
    Updraft outcome where no agent work was judged, is ``unresolved`` here
    (``not_attributable`` there — counted neither way); the runner's failures,
    or ``succeeded`` from the runner with ``failed`` from Updraft, are a
    ``failure``; ``succeeded`` from both is a ``success``. A runner ``succeeded``
    whose Updraft summary says the agent failed or never ran must not read as
    a success.

    Without ``updraft_outcome`` — inputs carrying only the contract's fields —
    the class rests on the runner's ``outcome`` alone, as before: ``succeeded``
    is a success, the runner's failures are a failure, and anything else — a
    missing or unrecognized outcome — is unresolved rather than counted either
    way.
    """
    if not isinstance(updraft_outcome, str) or not updraft_outcome:
        if outcome == _SUCCEEDED:
            return "success"
        if outcome in _FAILURE_OUTCOMES:
            return "failure"
        return "unresolved"
    if (
        outcome in _NOT_ATTRIBUTABLE_OUTCOMES
        or updraft_outcome in _UPDRAFT_NOT_ATTRIBUTABLE_OUTCOMES
    ):
        return "unresolved"
    if outcome in _FAILURE_OUTCOMES or (
        outcome == _SUCCEEDED and updraft_outcome == _UPDRAFT_FAILED
    ):
        return "failure"
    if outcome == _SUCCEEDED and updraft_outcome == _SUCCEEDED:
        return "success"
    return "unresolved"


#: The attempt-level fields whose absence is named in ``missing_fields``.
_ATTEMPT_FIELDS = (
    "starting_revision",
    "task_fingerprint",
    "task_fingerprint_kind",
    "credited_step",
    "usage",
)


def _missing_of(fields: Mapping[str, Any], names: Sequence[str]) -> list[str]:
    """The names in *names* whose value in *fields* is ``None``."""
    return [name for name in names if fields.get(name) is None]


# --------------------------------------------------------------------------- #
# Native run normalization
# --------------------------------------------------------------------------- #

#: The fields of a native tool call, in stored order.
_NATIVE_CALL_FIELDS = ("tool_use_id", "name", "input", "output", "duration_ms", "error")


def _normalize_native(run: Any) -> dict[str, Any]:
    run = _mapping(run)
    config = _mapping(run.get("config"))
    status = run.get("status") if isinstance(run.get("status"), str) else None

    identity = {
        "attempt_id": _text(run.get("id")),
        "task_id": _text(config.get("case_id")),
        "benchmark_id": None,
        "arm": _text(run.get("model_id")),
        "trial": None,
        "repository": None,
        "issue": None,
        "kind": None,
    }

    transcript = run.get("tool_transcript")
    calls = (
        transcript if isinstance(transcript, Sequence) and not isinstance(transcript, str) else []
    )
    steps: list[dict[str, Any]] = []
    for call in calls:
        call = _mapping(call)
        # Values are copied raw here; compare_attempts redacts the whole
        # document in one pass, so a secret collected on one field is scrubbed
        # from every other field that echoes it.
        step = {
            "source_id": _text(call.get("tool_use_id")),
            "name": _text(call.get("name")),
            "input": call.get("input"),
            "output": call.get("output"),
            "duration_ms": call.get("duration_ms"),
            "error": call.get("error"),
            "credited": False,
        }
        step["missing_fields"] = _missing_of(
            step, ("source_id", "name", "input", "output", "duration_ms", "error")
        )
        steps.append(step)

    metrics = run.get("metrics")
    usage = metrics if isinstance(metrics, Mapping) and metrics else None

    outcome = {
        "status": status,
        "error": run.get("error"),
        "outcome_class": _native_outcome_class(status),
    }

    if steps:
        evidence_level = DETAILED
    elif usage is not None:
        evidence_level = AGGREGATE
    else:
        evidence_level = IDENTITY_ONLY

    fingerprint = _prompt_fingerprint(run.get("system_prompt"), run.get("user_prompt"))

    attempt = {
        "source": NATIVE_RUN,
        "evidence_level": evidence_level,
        "identity": identity,
        "starting_revision": None,
        "task_fingerprint": fingerprint,
        "task_fingerprint_kind": "prompt" if fingerprint is not None else None,
        "outcome": outcome,
        "credited_step": None,
        "steps": steps,
        "usage": usage,
    }
    missing = _missing_of(identity, tuple(identity))
    missing += _missing_of(attempt, _ATTEMPT_FIELDS)
    missing += _missing_of(outcome, ("status", "error"))
    if usage is not None and usage.get("cost_usd") is None:
        missing.append("usage.cost_usd")
    attempt["missing_fields"] = missing
    return attempt


# --------------------------------------------------------------------------- #
# Updraft job normalization
# --------------------------------------------------------------------------- #


def _normalize_updraft(job: Any) -> dict[str, Any]:
    job = _mapping(job)
    tags = _mapping(job.get("tags"))
    ran = _mapping(job.get("ran"))

    attempt_id = _text(job.get("id"))
    if attempt_id is None:
        stack, job_id = _text(job.get("stack")), _text(job.get("job_id"))
        if stack and job_id:
            attempt_id = f"{stack}#{job_id}"

    identity = {
        "attempt_id": attempt_id,
        "task_id": _text(tags.get("task_id")),
        "benchmark_id": _text(tags.get("benchmark_id")),
        "arm": _text(tags.get("team")) or _text(tags.get("arm")),
        "trial": tags.get("trial") if isinstance(tags.get("trial"), int) else None,
        "repository": _text(job.get("repository")),
        "issue": job.get("issue") if isinstance(job.get("issue"), int) else None,
        "kind": _text(job.get("kind")),
    }

    raw_steps = job.get("steps")
    raw_steps = (
        raw_steps if isinstance(raw_steps, Sequence) and not isinstance(raw_steps, str) else []
    )
    steps: list[dict[str, Any]] = []
    for raw in raw_steps:
        raw = _mapping(raw)
        step = {field: raw.get(field) for field in UPDRAFT_STEP_FIELDS}
        step["source_id"] = _text(raw.get("run_id"))
        step["credited"] = False
        step["missing_fields"] = _missing_of(step, (*UPDRAFT_STEP_FIELDS, "source_id"))
        steps.append(step)

    # The credited step: the first step that wrote the code (the first review
    # step for a review job). Reviewer steps inside an implement job's loop
    # judged the work; they did not do it.
    wanted = (REVIEW_STEP_KIND,) if identity["kind"] == "review" else AUTHOR_STEP_KINDS
    credited_step = None
    for index, step in enumerate(steps):
        if step.get("kind") in wanted:
            step["credited"] = True
            credited_step = {
                "index": index,
                "source_id": step.get("source_id"),
                "kind": step.get("kind"),
                "agent": step.get("agent"),
                "model": step.get("model"),
                "effort": step.get("effort"),
            }
            break

    status = job.get("status") if isinstance(job.get("status"), str) else None
    outcome_value = job.get("outcome") if isinstance(job.get("outcome"), str) else None
    verification_passed = job.get("verification_passed")
    if not isinstance(verification_passed, bool):
        verification_passed = None
    outcome = {
        "status": status,
        "outcome": outcome_value,
        "verification_passed": verification_passed,
        "outcome_class": _updraft_outcome_class(outcome_value, job.get("updraft_outcome")),
    }

    telemetry = job.get("telemetry")
    usage = telemetry if isinstance(telemetry, Mapping) and telemetry else None

    if steps:
        evidence_level = STEP_SUMMARY
    elif usage is not None:
        evidence_level = AGGREGATE
    else:
        evidence_level = IDENTITY_ONLY

    fingerprint = _text(ran.get("issue_fingerprint"))
    starting_revision = _text(ran.get("base_sha"))

    attempt = {
        "source": UPDRAFT_JOB,
        "evidence_level": evidence_level,
        "identity": identity,
        "starting_revision": starting_revision,
        "task_fingerprint": fingerprint,
        "task_fingerprint_kind": "issue" if fingerprint is not None else None,
        "outcome": outcome,
        "credited_step": credited_step,
        "steps": steps,
        "usage": usage,
    }
    missing = _missing_of(identity, tuple(identity))
    missing += _missing_of(attempt, _ATTEMPT_FIELDS)
    missing += _missing_of(outcome, ("status", "outcome", "verification_passed"))
    if usage is not None and usage.get("cost_usd") is None:
        missing.append("usage.cost_usd")
    attempt["missing_fields"] = missing
    return attempt


# --------------------------------------------------------------------------- #
# Access control
# --------------------------------------------------------------------------- #


def _check_access(
    side: str,
    source: str,
    document: Any,
    viewer_user: str | None,
    viewer_tenants: Any,
) -> None:
    """Raise :class:`TrajectoryRestricted` when the viewer may not see this side.

    The message names only the side — no marker, identity or steps — so a
    refusal leaks nothing about the attempt it protects. Both checks fail
    closed: an unreported owner or tenant is not evidence of access.
    """
    restricted = False
    if source == NATIVE_RUN:
        if viewer_user is not None:
            owner = _mapping(_mapping(document).get("config")).get("user")
            restricted = owner != viewer_user
    else:
        if viewer_tenants is not None:
            tenant = _mapping(document).get("tenant_id")
            try:
                restricted = tenant not in viewer_tenants
            except TypeError:
                restricted = True
    if restricted:
        raise TrajectoryRestricted(f"The {side} attempt is not available to you")


# --------------------------------------------------------------------------- #
# Comparison
# --------------------------------------------------------------------------- #


def _flag(code: str, severity: str, message: str) -> dict[str, str]:
    return {"code": code, "severity": severity, "message": message}


def _task_verdict(left: Mapping[str, Any], right: Mapping[str, Any]) -> str:
    """``"verified"``, ``"different"`` or ``"unverifiable"`` for the pair's task identity.

    A positive mismatch on any identity signal wins over a verification on
    another: conflicting evidence means the pair cannot be safely compared,
    which is the conservative reading.
    """
    li, ri = left["identity"], right["identity"]
    mismatch = False
    verified = False

    left_task, right_task = li.get("task_id"), ri.get("task_id")
    if left_task and right_task:
        if left_task == right_task:
            verified = True
        else:
            mismatch = True

    left_repo, right_repo = li.get("repository"), ri.get("repository")
    if left_repo is not None and right_repo is not None and left_repo != right_repo:
        mismatch = True
    left_issue, right_issue = li.get("issue"), ri.get("issue")
    if left_issue is not None and right_issue is not None and left_issue != right_issue:
        mismatch = True
    if (
        left_repo
        and right_repo
        and left_issue is not None
        and right_issue is not None
        and left_repo == right_repo
        and left_issue == right_issue
    ):
        verified = True

    left_fp, right_fp = left.get("task_fingerprint"), right.get("task_fingerprint")
    left_kind, right_kind = left.get("task_fingerprint_kind"), right.get("task_fingerprint_kind")
    if left_fp and right_fp and left_kind is not None and left_kind == right_kind:
        if left_fp == right_fp:
            verified = True
        else:
            mismatch = True

    if mismatch:
        return "different"
    if verified:
        return "verified"
    return "unverifiable"


def _revision_verdict(left: Mapping[str, Any], right: Mapping[str, Any]) -> str:
    """``"verified"``, ``"different"``, ``"unverifiable"`` — or ``"exempt"`` for two native runs."""
    if left["source"] == NATIVE_RUN and right["source"] == NATIVE_RUN:
        # A native run records no starting revision; two of them are exempt
        # rather than permanently unverifiable.
        return "exempt"
    left_rev, right_rev = left.get("starting_revision"), right.get("starting_revision")
    if not left_rev or not right_rev:
        return "unverifiable"
    return "verified" if left_rev == right_rev else "different"


def _same_attempt(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    if left["source"] != right["source"]:
        return False
    left_id = left["identity"].get("attempt_id")
    right_id = right["identity"].get("attempt_id")
    return left_id is not None and left_id == right_id


def compare_attempts(
    left: Any,
    right: Any,
    *,
    left_source: str,
    right_source: str,
    viewer_user: str | None = None,
    viewer_tenants: Any = None,
) -> dict[str, Any]:
    """Compare two attempts and report what the pair can honestly support.

    Args:
        left, right: The attempt documents, each shaped by its source's
            contract (see the module docstring).
        left_source, right_source: ``"native_run"`` or ``"updraft_job"``.
        viewer_user: When set, a native run whose ``config.user`` differs is
            refused (:class:`TrajectoryRestricted`).
        viewer_tenants: When given, an Updraft job whose ``tenant_id`` is
            outside it is refused.

    Returns:
        ``{attempts: [left, right], flags, paired_conclusion}`` — itself the
        JSON export document (round-trip identical).

    Raises:
        TrajectoryUnknownSource: A source that is not known.
        TrajectoryRestricted: The viewer may not see one side.
    """
    for side, source in (("left", left_source), ("right", right_source)):
        if source not in SOURCES:
            raise TrajectoryUnknownSource(
                f"Unknown attempt source for the {side} side: {source!r} "
                f"(expected 'native_run' or 'updraft_job')"
            )

    # Access is checked on both sides before anything is normalized, so a
    # refusal cannot leak what normalization would have produced.
    _check_access("left", left_source, left, viewer_user, viewer_tenants)
    _check_access("right", right_source, right, viewer_user, viewer_tenants)

    normalize = {NATIVE_RUN: _normalize_native, UPDRAFT_JOB: _normalize_updraft}
    left_attempt = normalize[left_source](left)
    right_attempt = normalize[right_source](right)

    flags: list[dict[str, str]] = []
    reasons: list[str] = []

    same = _same_attempt(left_attempt, right_attempt)
    if same:
        flags.append(
            _flag(
                "same_attempt",
                "error",
                "Both sides are the same attempt; a comparison needs two different attempts.",
            )
        )
        reasons.append("Both sides are the same attempt.")

    task = _task_verdict(left_attempt, right_attempt)
    if task == "different":
        flags.append(
            _flag(
                "different_task",
                "error",
                "The attempts' task identities differ; they are not the same task.",
            )
        )
        reasons.append("The attempts are different tasks.")
    elif task == "unverifiable":
        flags.append(
            _flag(
                "unverifiable_task",
                "warning",
                "The attempts' task identity could not be verified: no shared task id, "
                "repository+issue, or same-kind fingerprint.",
            )
        )
        reasons.append("The task identity is not verified.")

    revision = _revision_verdict(left_attempt, right_attempt)
    if revision == "different":
        left_rev = left_attempt.get("starting_revision")
        right_rev = right_attempt.get("starting_revision")
        flags.append(
            _flag(
                "different_starting_revision",
                "error",
                f"The starting revisions differ ({left_rev} vs {right_rev}).",
            )
        )
        reasons.append("The starting revisions differ.")
    elif revision == "unverifiable":
        flags.append(
            _flag(
                "unverifiable_starting_revision",
                "warning",
                "A starting revision is missing on one or both sides; comparing against an "
                "Updraft job requires both to be present and equal.",
            )
        )
        reasons.append("The starting revision is not verified.")

    left_level, right_level = left_attempt["evidence_level"], right_attempt["evidence_level"]
    if left_level != right_level:
        flags.append(
            _flag(
                "mixed_evidence_levels",
                "warning",
                f"Evidence levels differ ({left_level} vs {right_level}); mixed evidence "
                "never supports winner, cost or speed conclusions.",
            )
        )

    for side, attempt in (("left", left_attempt), ("right", right_attempt)):
        if attempt["outcome"]["outcome_class"] not in DECIDED_OUTCOMES:
            flags.append(
                _flag(
                    "outcome_unresolved",
                    "warning",
                    f"The {side} attempt's outcome is unresolved; only success/failure "
                    "outcomes support a paired conclusion.",
                )
            )
            reasons.append(f"The {side} attempt's outcome is unresolved.")

    if reasons:
        paired_conclusion = {"level": "none", "allowed": False, "reasons": reasons}
    elif left_level == DETAILED and right_level == DETAILED:
        paired_conclusion = {"level": "detailed", "allowed": True, "reasons": []}
    else:
        paired_conclusion = {
            "level": "outcome_only",
            "allowed": True,
            "reasons": [
                "Evidence levels are "
                f"{left_level} and {right_level}, not both detailed; only outcome-level "
                "comparison is supported."
            ],
        }

    result = {
        "attempts": [left_attempt, right_attempt],
        "flags": flags,
        "paired_conclusion": paired_conclusion,
    }
    # One redaction pass over the whole document, with the secrets collected
    # from both raw inputs: a secret value must not appear anywhere in the
    # output, including a field that merely echoes it or a flag message. The
    # document's own structural and enum fields are protected from the scrub
    # so the verdict cannot be corrupted by content that merely looks like a
    # secret.
    secrets: set[str] = set()
    _collect_secrets(left, secrets)
    _collect_secrets(right, secrets)
    result = _redact(result, frozenset(secrets), protect=_STRUCTURAL_PATHS)
    # The return value is itself the JSON export document: round-trip it so
    # the document is exactly what a JSON consumer will read back.
    return json.loads(json.dumps(result))
