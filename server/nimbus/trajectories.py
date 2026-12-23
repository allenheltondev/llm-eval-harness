"""Trajectory comparison: pick two attempts and compare the evidence they carry.

:func:`compare_attempts` takes one attempt from each of two sources -- a
native run (this harness's own recorded run) or an Updraft job (a benchmark
team run as :mod:`nimbus.agentjobs` stores it) -- normalizes each side by
its own rules, and reports what the pair may and may not conclude.

**Each side keeps its own evidence scale.** A native run's evidence is its
recorded tool calls; an Updraft job's is its step summaries. The attempt
reports its ``source`` and ``evidence_level`` (``detailed`` / ``step_summary``
/ ``aggregate`` / ``identity_only``) instead of merging the two into one
scale, and a pair whose levels differ is flagged ``mixed_evidence_levels``:
mixed evidence never supports a winner, cost or speed conclusion.

**Nothing is invented.** A field the source did not record stays ``None``
and is named in ``missing_fields``; a missing model is never guessed and a
missing cost is never reported as ``0``. Top-level fields a caller may have
enriched a native run with (``task_id``, ``arm``, ``trial``, ``base_sha``,
``issue_fingerprint``, ``outcome``) are deliberately not read: the native
contract derives identity from ``config.case_id`` and ``model_id`` only.

**Secrets never leave.** The whole document passes through one recursive
redaction pass before it is returned: values under ``api_key`` and
``Authorization`` keys, and ``password=...`` values inside strings, are
replaced by a marker, so a recorded secret cannot appear anywhere in the
output. The same pass coerces the document to plain JSON types, which is
what makes the return value round-trip through ``json.dumps`` /
``json.loads`` unchanged -- the document is itself the JSON export.

**Access is checked on both sides before anything is normalized.** A viewer
named by ``viewer_user`` may only see native runs whose ``config.user``
matches; a viewer limited by ``viewer_tenants`` may only see Updraft jobs
whose ``tenant_id`` is one of theirs. A restricted side raises
:class:`TrajectoryRestricted` naming only which side -- no identity, no
steps, no marker.

**Mismatches are flagged, never raised.** Differing tasks, revisions or
outcomes produce ``flags`` entries and, when the evidence cannot support a
paired conclusion, a refusal in ``paired_conclusion`` -- exactly
``level="none"``, ``allowed=False``, with the reasons.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from typing import Any

from fastapi import status

from nimbus.errors import AppError

#: The attempt sources :func:`compare_attempts` accepts.
NATIVE_RUN = "native_run"
UPDRAFT_JOB = "updraft_job"
_SOURCES = (NATIVE_RUN, UPDRAFT_JOB)

#: The outcome classes both sources normalize to.
SUCCESS = "success"
FAILURE = "failure"
UNRESOLVED = "unresolved"
_DECIDED = (SUCCESS, FAILURE)

#: Step kinds that write the code rather than review it -- the same rule
#: :func:`nimbus.agentjobs.store.primary_step` credits a job by.
_AUTHOR_STEP_KINDS = ("implement", "revision")
_REVIEW_STEP_KINDS = ("review",)

#: The Updraft step fields this contract copies; anything else a step
#: carries is not copied.
_UPDRAFT_STEP_FIELDS = (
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

#: The native recorded-call fields each normalized step reports.
_NATIVE_STEP_FIELDS = ("source_id", "name", "input", "output", "duration_ms", "error")

#: The identity fields every attempt reports, in order.
_IDENTITY_FIELDS = (
    "attempt_id",
    "task_id",
    "benchmark_id",
    "arm",
    "trial",
    "repository",
    "issue",
    "kind",
)

#: Attempt-level fields named in ``missing_fields`` when they are ``None``.
_MISSING_ATTEMPT_FIELDS = ("starting_revision", "task_fingerprint", "credited_step", "usage")

#: Redaction marker: contains both ``redact`` and ``***``.
_REDACTED = "***redacted***"
_SECRET_KEYS = frozenset({"api_key", "authorization"})
_PASSWORD_RE = re.compile(r"(password\s*=\s*)(\S+)", re.IGNORECASE)


class TrajectoryRestricted(AppError):
    """One side of the comparison is not available to the viewer.

    The message names only which side; no identity, steps or marker ride
    along, so a restricted record cannot be probed through the error.
    """

    status_code = status.HTTP_403_FORBIDDEN
    code = "trajectory_restricted"


class TrajectoryUnknownSource(AppError):
    """A ``left_source`` / ``right_source`` this function does not know."""

    status_code = status.HTTP_400_BAD_REQUEST
    code = "trajectory_unknown_source"


def _mapping(value: Any) -> Mapping[str, Any]:
    """``value`` as a mapping, or an empty one when it is not one."""
    return value if isinstance(value, Mapping) else {}


def _present(value: Any) -> bool:
    """Whether a recorded scalar counts as present: not ``None``, not ``""``."""
    return value is not None and value != ""


def _clean(value: Any) -> Any:
    """``value`` as plain JSON data with secrets redacted.

    Recursive over the whole document: mapping keys named ``api_key`` or
    ``Authorization`` (any case) have their value replaced by the marker,
    ``password=...`` values inside strings are replaced by the marker, and
    anything that is not a JSON type is coerced (tuples become lists,
    non-string keys become strings, other objects become their ``str``).
    """
    if isinstance(value, Mapping):
        cleaned = {}
        for key, item in value.items():
            name = key if isinstance(key, str) else str(key)
            if name.lower() in _SECRET_KEYS:
                cleaned[name] = _REDACTED
            else:
                cleaned[name] = _clean(item)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    if isinstance(value, str):
        return _PASSWORD_RE.sub(lambda match: match.group(1) + _REDACTED, value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)


def _prompt_fingerprint(system_prompt: Any, user_prompt: Any) -> str | None:
    """A fingerprint of a native run's prompts, or ``None`` when it has none.

    The kind is ``"prompt"``; two native runs compare as the same task when
    their fingerprints are equal. Only the hash leaves this module, never
    the prompts themselves.
    """
    parts = [p for p in (system_prompt, user_prompt) if isinstance(p, str) and p]
    if not parts:
        return None
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]


def _missing_fields(attempt: Mapping[str, Any]) -> list[str]:
    """The attempt's contract fields that are ``None`` -- named, never invented."""
    identity = attempt["identity"]
    missing = [name for name in _IDENTITY_FIELDS if identity.get(name) is None]
    missing.extend(name for name in _MISSING_ATTEMPT_FIELDS if attempt.get(name) is None)
    return missing


def _native_attempt(run: Mapping[str, Any]) -> dict[str, Any]:
    """A native run normalized by the native rules (see the module docstring)."""
    config = _mapping(run.get("config"))
    status_value = run.get("status")
    outcome_class = UNRESOLVED
    if status_value == "completed":
        outcome_class = SUCCESS
    elif status_value == "error":
        outcome_class = FAILURE

    steps = []
    transcript = run.get("tool_transcript")
    if isinstance(transcript, list):
        for entry in transcript:
            if not isinstance(entry, Mapping):
                continue
            step = {
                "source_id": entry.get("tool_use_id"),
                "name": entry.get("name"),
                "input": entry.get("input"),
                "output": entry.get("output"),
                "duration_ms": entry.get("duration_ms"),
                "error": entry.get("error"),
                "credited": False,
            }
            step["missing_fields"] = [name for name in _NATIVE_STEP_FIELDS if step[name] is None]
            steps.append(step)

    metrics = run.get("metrics")
    usage = dict(metrics) if isinstance(metrics, Mapping) and metrics else None

    if steps:
        evidence_level = "detailed"
    elif usage is not None:
        evidence_level = "aggregate"
    else:
        evidence_level = "identity_only"

    attempt = {
        "source": NATIVE_RUN,
        "evidence_level": evidence_level,
        "identity": {
            "attempt_id": run.get("id"),
            "task_id": config.get("case_id"),
            "benchmark_id": None,
            "arm": run.get("model_id"),
            "trial": None,
            "repository": None,
            "issue": None,
            "kind": None,
        },
        "starting_revision": None,
        "task_fingerprint": _prompt_fingerprint(run.get("system_prompt"), run.get("user_prompt")),
        "task_fingerprint_kind": "prompt",
        "outcome": {
            "status": status_value,
            "error": run.get("error"),
            "outcome_class": outcome_class,
        },
        "credited_step": None,
        "steps": steps,
        "usage": usage,
    }
    attempt["missing_fields"] = _missing_fields(attempt)
    return attempt


def _updraft_attempt(job: Mapping[str, Any]) -> dict[str, Any]:
    """An Updraft job normalized by the Updraft rules (see the module docstring)."""
    tags = _mapping(job.get("tags"))
    ran = _mapping(job.get("ran"))
    kind = job.get("kind")

    steps = []
    recorded = job.get("steps")
    if isinstance(recorded, list):
        for entry in recorded:
            if not isinstance(entry, Mapping):
                continue
            step = {"source_id": entry.get("run_id")}
            for name in _UPDRAFT_STEP_FIELDS:
                step[name] = entry.get(name)
            step["credited"] = False
            step["missing_fields"] = [
                name for name in ("source_id", *_UPDRAFT_STEP_FIELDS) if step[name] is None
            ]
            steps.append(step)

    wanted = _REVIEW_STEP_KINDS if kind == "review" else _AUTHOR_STEP_KINDS
    credited_step = None
    for index, step in enumerate(steps):
        if step["kind"] in wanted:
            credited_step = {
                "index": index,
                "source_id": step["source_id"],
                "kind": step["kind"],
                "agent": step["agent"],
                "model": step["model"],
                "effort": step["effort"],
            }
            step["credited"] = True
            break

    outcome = job.get("outcome")
    outcome_class = UNRESOLVED
    if outcome == "succeeded":
        outcome_class = SUCCESS
    elif outcome in ("failed", "timed_out"):
        outcome_class = FAILURE

    telemetry = job.get("telemetry")
    usage = dict(telemetry) if isinstance(telemetry, Mapping) and telemetry else None

    if steps:
        evidence_level = "step_summary"
    elif usage is not None:
        evidence_level = "aggregate"
    else:
        evidence_level = "identity_only"

    attempt = {
        "source": UPDRAFT_JOB,
        "evidence_level": evidence_level,
        "identity": {
            "attempt_id": job.get("id") or job.get("job_id"),
            "task_id": tags.get("task_id"),
            "benchmark_id": tags.get("benchmark_id"),
            "arm": tags.get("team") or tags.get("arm"),
            "trial": tags.get("trial"),
            "repository": job.get("repository"),
            "issue": job.get("issue"),
            "kind": kind,
        },
        "starting_revision": ran.get("base_sha"),
        "task_fingerprint": ran.get("issue_fingerprint"),
        "task_fingerprint_kind": "issue",
        "outcome": {
            "status": job.get("status"),
            "outcome": outcome,
            "verification_passed": job.get("verification_passed"),
            "outcome_class": outcome_class,
        },
        "credited_step": credited_step,
        "steps": steps,
        "usage": usage,
    }
    attempt["missing_fields"] = _missing_fields(attempt)
    return attempt


def _tenants(viewer_tenants: Any) -> tuple[Any, ...]:
    """The viewer's tenants as a tuple, however they were passed.

    A tuple rather than a set: membership stays equality-based, so even an
    unhashable recorded ``tenant_id`` fails closed instead of raising.
    """
    if isinstance(viewer_tenants, str):
        return (viewer_tenants,)
    try:
        return tuple(viewer_tenants)
    except TypeError:
        return (viewer_tenants,)


def _check_access(
    side: str,
    source: str,
    record: Mapping[str, Any],
    viewer_user: str | None,
    viewer_tenants: Iterable[str] | None,
) -> None:
    """Raise :class:`TrajectoryRestricted` when the viewer may not see this side.

    Checked on the raw record, before normalization, and the error names
    only the side: a missing owner or tenant counts as different (fail
    closed), so an unattributed record is never shown to a named viewer.
    """
    if source == NATIVE_RUN:
        if viewer_user is not None and _mapping(record.get("config")).get("user") != viewer_user:
            raise TrajectoryRestricted(f"The {side} attempt is not available to you")
    elif viewer_tenants is not None and record.get("tenant_id") not in _tenants(viewer_tenants):
        raise TrajectoryRestricted(f"The {side} attempt is not available to you")


def _flag(code: str, severity: str, message: str) -> dict[str, str]:
    return {"code": code, "severity": severity, "message": message}


def _task_verdict(left: Mapping[str, Any], right: Mapping[str, Any]) -> str:
    """``"verified"``, ``"different"`` or ``"unverifiable"`` for the task identity.

    A channel is compared only when both sides carry it: equal non-empty
    ``task_id``, equal repository+issue, or equal same-kind fingerprints.
    Any channel that differs means different tasks; otherwise any channel
    that matches verifies the task; with no channel to compare the task is
    unverifiable.
    """
    channels: list[bool] = []
    left_identity = left["identity"]
    right_identity = right["identity"]

    left_task = left_identity.get("task_id")
    right_task = right_identity.get("task_id")
    if _present(left_task) and _present(right_task):
        channels.append(left_task == right_task)

    left_repo = left_identity.get("repository")
    right_repo = right_identity.get("repository")
    left_issue = left_identity.get("issue")
    right_issue = right_identity.get("issue")
    if (
        _present(left_repo)
        and _present(right_repo)
        and left_issue is not None
        and right_issue is not None
    ):
        channels.append((left_repo, left_issue) == (right_repo, right_issue))

    left_fp = left.get("task_fingerprint")
    right_fp = right.get("task_fingerprint")
    left_kind = left.get("task_fingerprint_kind")
    if (
        _present(left_fp)
        and _present(right_fp)
        and left_kind is not None
        and left_kind == right.get("task_fingerprint_kind")
    ):
        channels.append(left_fp == right_fp)

    if not channels:
        return "unverifiable"
    if any(not equal for equal in channels):
        return "different"
    return "verified"


def _revision_verdict(left: Mapping[str, Any], right: Mapping[str, Any]) -> str:
    """``"verified"``, ``"different"``, ``"unverifiable"`` -- or ``"exempt"``.

    Two native runs carry no starting revision and are exempt; any pair
    involving an Updraft job needs both revisions present and equal.
    """
    if left["source"] == NATIVE_RUN and right["source"] == NATIVE_RUN:
        return "exempt"
    left_revision = left.get("starting_revision")
    right_revision = right.get("starting_revision")
    if not _present(left_revision) or not _present(right_revision):
        return "unverifiable"
    return "verified" if left_revision == right_revision else "different"


def compare_attempts(
    left: Mapping[str, Any] | None,
    right: Mapping[str, Any] | None,
    *,
    left_source: str,
    right_source: str,
    viewer_user: str | None = None,
    viewer_tenants: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Normalize two attempts and report what their pair may conclude.

    ``left`` / ``right`` are the raw records: a native run
    (``{id, status, config: {user, case_id}, model_id, system_prompt,
    user_prompt, tool_transcript, metrics, error}``) when the matching
    source is ``"native_run"``, or an Updraft job (``{id, stack, job_id,
    tenant_id, repository, issue, kind, status, outcome,
    verification_passed, tags, ran, steps, telemetry}``) when it is
    ``"updraft_job"``. Each side is normalized by its own rules; see the
    module docstring for the contract.

    Access is checked on both sides before normalization and raises
    :class:`TrajectoryRestricted` (``code == "trajectory_restricted"``)
    naming only the side; an unknown source raises
    :class:`TrajectoryUnknownSource` (``code == "trajectory_unknown_source"``).
    Mismatches never raise -- they are reported in ``flags``.

    Returns the JSON export document ``{attempts: [left, right], flags,
    paired_conclusion}``; it round-trips through ``json.dumps`` /
    ``json.loads`` unchanged. ``paired_conclusion`` is ``{level, allowed,
    reasons}`` with ``level`` one of ``"detailed"``, ``"outcome_only"`` or
    ``"none"``; a refusal is exactly ``level="none"``, ``allowed=False``
    with the reasons listed.
    """
    for side, source in (("left", left_source), ("right", right_source)):
        if source not in _SOURCES:
            raise TrajectoryUnknownSource(f"The {side} attempt source {source!r} is not recognized")

    left_record = _mapping(left)
    right_record = _mapping(right)
    _check_access("left", left_source, left_record, viewer_user, viewer_tenants)
    _check_access("right", right_source, right_record, viewer_user, viewer_tenants)

    normalizers = {NATIVE_RUN: _native_attempt, UPDRAFT_JOB: _updraft_attempt}
    left_attempt = normalizers[left_source](left_record)
    right_attempt = normalizers[right_source](right_record)

    flags: list[dict[str, str]] = []
    reasons: list[str] = []

    left_id = left_attempt["identity"].get("attempt_id")
    right_id = right_attempt["identity"].get("attempt_id")
    same_attempt = (
        left_attempt["source"] == right_attempt["source"]
        and _present(left_id)
        and left_id == right_id
    )
    if same_attempt:
        flags.append(
            _flag(
                "same_attempt",
                "error",
                "Both sides are the same attempt; an attempt cannot be compared with itself.",
            )
        )
        reasons.append("Both sides are the same attempt.")

    task = _task_verdict(left_attempt, right_attempt)
    if task == "different":
        flags.append(
            _flag("different_task", "error", "The two attempts are recorded as different tasks.")
        )
        reasons.append("The two attempts are recorded as different tasks.")
    elif task == "unverifiable":
        flags.append(
            _flag(
                "unverifiable_task",
                "warning",
                "The recorded evidence cannot verify the two attempts as the same task.",
            )
        )
        reasons.append("The task identity is not verified.")

    revision = _revision_verdict(left_attempt, right_attempt)
    if revision == "different":
        flags.append(
            _flag(
                "different_starting_revision",
                "error",
                "The two attempts started from different revisions.",
            )
        )
        reasons.append("The starting revisions differ.")
    elif revision == "unverifiable":
        flags.append(
            _flag(
                "unverifiable_starting_revision",
                "warning",
                "A starting revision is missing on at least one side, so the starting "
                "revisions cannot be verified equal.",
            )
        )
        reasons.append("The starting revisions cannot be verified equal.")

    left_evidence = left_attempt["evidence_level"]
    right_evidence = right_attempt["evidence_level"]
    if left_evidence != right_evidence:
        flags.append(
            _flag(
                "mixed_evidence_levels",
                "warning",
                f"The two sides carry different evidence levels ({left_evidence} vs "
                f"{right_evidence}); mixed evidence never supports winner, cost or speed "
                "conclusions.",
            )
        )

    left_class = left_attempt["outcome"]["outcome_class"]
    right_class = right_attempt["outcome"]["outcome_class"]
    if left_class not in _DECIDED or right_class not in _DECIDED:
        flags.append(
            _flag("outcome_unresolved", "warning", "At least one side's outcome is unresolved.")
        )
        reasons.append("At least one side's outcome is unresolved.")

    allowed = not reasons
    if allowed:
        level = (
            "detailed"
            if left_evidence == "detailed" and right_evidence == "detailed"
            else "outcome_only"
        )
    else:
        level = "none"
    paired_conclusion = {"level": level, "allowed": allowed, "reasons": reasons}

    return _clean(
        {
            "attempts": [left_attempt, right_attempt],
            "flags": flags,
            "paired_conclusion": paired_conclusion,
        }
    )
