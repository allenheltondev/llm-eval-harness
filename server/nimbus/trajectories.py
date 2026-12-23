"""Trajectory comparison: choose two recorded attempts and compare their evidence (#122).

``compare_attempts`` normalizes one native run and/or one Updraft job into a common
attempt document, flags mismatched or unverifiable inputs, and refuses paired
conclusions the evidence cannot support. The returned dict *is* the JSON export
document: ``json.loads(json.dumps(result)) == result``.

Interpretation calls the issue text leaves open, recorded here so they are
auditable rather than silent:

* **Access is per source.** ``viewer_user`` is checked against a native run's
  ``config.user``; ``viewer_tenants`` against an Updraft job's ``tenant_id``.
  The contract names ``config.user`` only for native runs and ``tenant_id``
  only for jobs, so each viewer rule applies to the side that carries the
  field. Both checks fail closed (an absent owner/tenant never matches a
  viewer) and run on both sides, left first, before any normalization.
* **Redaction marker** is ``***redacted***``: it contains both ``redact`` and
  ``***``, so either substring check in the contract matches. Redaction runs in
  two passes: first every secret value is collected (values under
  ``api_key``/``Authorization``/``password`` keys, matched case-insensitively
  on the whole key, plus ``password=...`` values inside strings), then those
  exact values are replaced wherever they appear -- the contract requires that
  secret values not appear *anywhere* in the output, so a secret echoed inside
  an ordinary tool output or error string is scrubbed too. A secret key whose
  value is ``None`` stays ``None`` so ``missing_fields`` stays truthful.
* **``missing_fields`` is the literal None-rule**: every canonical field whose
  normalized value is ``None`` is named, in canonical order. For a native run
  that includes the fields the contract itself fixes at ``None``
  (``trial``, ``starting_revision``, ``credited_step``, ...): they are absent
  evidence, and the UI must not draw conclusions from them.
* **Updraft ``outcome_class``** derives from the job's ``outcome`` only
  (``succeeded`` -> success, ``failed``/``timed_out`` -> failure, else
  unresolved). The repo's ``agentjobs.compare.outcome_class`` also reads
  ``updraft_outcome``, which is not part of this contract's input shape.
* **Task comparison: any differing signal wins.** Differing non-empty
  ``task_id``s, differing repository+issue pairs, or differing same-kind
  fingerprints yield ``different_task`` even when another signal agrees;
  otherwise any equal signal verifies the task, else ``unverifiable_task``.
* **Fingerprint** for a native run is the first 16 hex chars of the SHA-256 of
  the JSON-encoded ``[system_prompt, user_prompt]`` pair; it is ``None`` when
  both prompts are absent (nothing to fingerprint).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Mapping
from typing import Any

from fastapi import status

from nimbus.errors import AppError

#: Source identifiers accepted for each side of a comparison.
NATIVE_RUN = "native_run"
UPDRAFT_JOB = "updraft_job"
SOURCES = (NATIVE_RUN, UPDRAFT_JOB)

#: Replacement marker for redacted values. Contains both "redact" and "***".
REDACTED = "***redacted***"

#: Keys whose values are always secret material, matched case-insensitively on
#: the whole key. ``api_key`` and ``Authorization`` are named in the contract;
#: ``password`` is included because a value under a key literally named
#: "password" is unambiguously a secret and the contract requires that secret
#: values not appear anywhere in the output.
_SECRET_KEYS = frozenset({"api_key", "authorization", "password"})
#: ``password=...`` inside a string. The value may be double- or single-quoted,
#: or run until a delimiter (whitespace, ``,`` ``;`` ``&`` or a quote) -- the
#: delimiters cover command lines, URLs and log lines.
_PASSWORD_RE = re.compile(
    r"(\bpassword\s*=\s*)(\"[^\"]*\"|'[^']*'|[^\s,;&'\"]+)",
    re.IGNORECASE,
)

#: Outcome vocabulary, mirroring ``nimbus.agentjobs.compare``. Defined locally
#: so this module stays importable without the agentjobs store's boto3 chain.
SUCCEEDED = "succeeded"
FAILURE_OUTCOMES = frozenset({"failed", "timed_out"})

_AUTHOR_STEP_KINDS = ("implement", "revision")
_REVIEW_STEP_KINDS = ("review",)

#: Step fields copied out of a recorded native tool call, in order.
_NATIVE_STEP_FIELDS = ("source_id", "name", "input", "output", "duration_ms", "error")
#: Step fields copied out of a stored Updraft step, in order. Unknown extra
#: fields on a stored step are deliberately not copied.
_UPDRAFT_STEP_FIELDS = (
    "source_id",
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

#: Identity subfields, named flat in ``missing_fields``.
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
#: Canonical attempt-level field order for ``missing_fields``.
_ATTEMPT_FIELDS = _IDENTITY_FIELDS + (
    "starting_revision",
    "task_fingerprint",
    "task_fingerprint_kind",
    "outcome",
    "credited_step",
    "steps",
    "usage",
)


class TrajectoryRestrictedError(AppError):
    """One side of the comparison is not available to the viewing user."""

    status_code = status.HTTP_403_FORBIDDEN
    code = "trajectory_restricted"


class TrajectoryUnknownSourceError(AppError):
    """A side was declared with a source this module does not normalize."""

    status_code = status.HTTP_400_BAD_REQUEST
    code = "trajectory_unknown_source"


def _is_secret_key(key: Any) -> bool:
    return isinstance(key, str) and key.lower() in _SECRET_KEYS


def _unquote(value: str) -> str:
    """Strip one layer of matching surrounding quotes from a captured value."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _collect_secrets(value: Any, secrets: set[str], inside_secret: bool = False) -> None:
    """Gather every secret value in the document, so they can be scrubbed anywhere.

    Values under secret keys are collected wholesale (the whole subtree is
    withheld), and ``password=...`` values are collected out of any string.
    """
    if isinstance(value, Mapping):
        for key, item in value.items():
            _collect_secrets(item, secrets, inside_secret or _is_secret_key(key))
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_secrets(item, secrets, inside_secret)
    elif isinstance(value, str):
        if inside_secret and value:
            secrets.add(value)
        for match in _PASSWORD_RE.finditer(value):
            candidate = _unquote(match.group(2))
            if candidate:
                secrets.add(candidate)


def _scrub_string(value: str, secrets: list[str]) -> str:
    scrubbed = _PASSWORD_RE.sub(lambda match: match.group(1) + REDACTED, value)
    for secret in secrets:
        if secret in scrubbed:
            scrubbed = scrubbed.replace(secret, REDACTED)
    return scrubbed


def _scrub(value: Any, secrets: list[str]) -> Any:
    """Rebuild the document with secret positions and values replaced.

    Container shape and None-ness are preserved, so ``missing_fields``
    computed before redaction stays truthful.
    """
    if isinstance(value, Mapping):
        redacted = {}
        for key, item in value.items():
            if _is_secret_key(key) and item is not None:
                redacted[key] = REDACTED
            else:
                redacted[key] = _scrub(item, secrets)
        return redacted
    if isinstance(value, (list, tuple)):
        return [_scrub(item, secrets) for item in value]
    if isinstance(value, str):
        return _scrub_string(value, secrets)
    return value


def _redact(value: Any) -> Any:
    """Two passes: collect secret values, then scrub them wherever they appear.

    The contract requires that secret values not appear *anywhere* in the
    output, so a value recorded under a secret key is also replaced when it is
    echoed inside an ordinary string (a tool output, an error message).
    """
    secrets: set[str] = set()
    _collect_secrets(value, secrets)
    # Longest first, ties broken by the value itself: deterministic output even
    # when one secret is a substring of another.
    ordered = sorted(secrets, key=lambda secret: (-len(secret), secret))
    return _scrub(value, ordered)


def _entries(value: Any) -> list[Mapping[str, Any]]:
    """The mapping entries of a stored list, in order; anything else is no entries."""
    if not isinstance(value, (list, tuple)):
        return []
    return [item if isinstance(item, Mapping) else {} for item in value]


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _native_outcome_class(status_value: Any) -> str:
    if status_value == "completed":
        return "success"
    if status_value == "error":
        return "failure"
    return "unresolved"


def _updraft_outcome_class(job: Mapping[str, Any]) -> str:
    outcome = job.get("outcome")
    if outcome == SUCCEEDED:
        return "success"
    if outcome in FAILURE_OUTCOMES:
        return "failure"
    return "unresolved"


def _prompt_fingerprint(system_prompt: Any, user_prompt: Any) -> str | None:
    if system_prompt is None and user_prompt is None:
        return None
    payload = json.dumps([system_prompt, user_prompt])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _native_step(call: Mapping[str, Any]) -> dict[str, Any]:
    step = {
        "source_id": call.get("tool_use_id"),
        "name": call.get("name"),
        "input": call.get("input"),
        "output": call.get("output"),
        "duration_ms": call.get("duration_ms"),
        "error": call.get("error"),
        "credited": False,
    }
    step["missing_fields"] = [f for f in _NATIVE_STEP_FIELDS if step[f] is None]
    return step


def _updraft_step(raw: Mapping[str, Any]) -> dict[str, Any]:
    step = {
        "source_id": raw.get("run_id"),
        "kind": raw.get("kind"),
        "agent": raw.get("agent"),
        "adapter": raw.get("adapter"),
        "model": raw.get("model"),
        "effort": raw.get("effort"),
        "model_source": raw.get("model_source"),
        "usage": raw.get("usage"),
        "outcome": raw.get("outcome"),
        "verification_passed": raw.get("verification_passed"),
        "publication": raw.get("publication"),
        "review": raw.get("review"),
        "credited": False,
    }
    step["missing_fields"] = [f for f in _UPDRAFT_STEP_FIELDS if step[f] is None]
    return step


def _credited_index(steps: list[dict[str, Any]], kind: Any) -> int | None:
    wanted = _REVIEW_STEP_KINDS if kind == "review" else _AUTHOR_STEP_KINDS
    for index, step in enumerate(steps):
        if step.get("kind") in wanted:
            return index
    return None


def _updraft_attempt_id(job: Mapping[str, Any]) -> Any:
    attempt_id = job.get("id")
    if attempt_id:
        return attempt_id
    stack, job_id = job.get("stack"), job.get("job_id")
    if stack and job_id:
        return f"{stack}#{job_id}"
    return job_id


def _missing_fields(attempt: Mapping[str, Any]) -> list[str]:
    """Canonical fields whose normalized value is None, in canonical order."""
    identity = _mapping(attempt.get("identity"))
    values = {}
    for name in _ATTEMPT_FIELDS:
        values[name] = identity.get(name) if name in _IDENTITY_FIELDS else attempt.get(name)
    return [name for name, value in values.items() if value is None]


def _native_evidence_level(calls: Any, metrics: Any) -> str:
    if isinstance(calls, (list, tuple)) and len(calls) > 0:
        return "detailed"
    if isinstance(metrics, Mapping) and len(metrics) > 0:
        return "aggregate"
    return "identity_only"


def _updraft_evidence_level(steps: Any, telemetry: Any) -> str:
    if isinstance(steps, (list, tuple)) and len(steps) > 0:
        return "step_summary"
    if isinstance(telemetry, Mapping) and len(telemetry) > 0:
        return "aggregate"
    return "identity_only"


def _native_attempt(run: Mapping[str, Any]) -> dict[str, Any]:
    config = _mapping(run.get("config"))
    status_value = run.get("status")
    calls = run.get("tool_transcript")
    metrics = run.get("metrics")
    attempt = {
        "source": NATIVE_RUN,
        "evidence_level": _native_evidence_level(calls, metrics),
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
        "task_fingerprint": _prompt_fingerprint(
            run.get("system_prompt"), run.get("user_prompt")
        ),
        "task_fingerprint_kind": "prompt",
        "outcome": {
            "status": status_value,
            "error": run.get("error"),
            "outcome_class": _native_outcome_class(status_value),
        },
        "credited_step": None,
        "steps": [_native_step(call) for call in _entries(calls)],
        "usage": dict(metrics) if isinstance(metrics, Mapping) else None,
    }
    attempt["missing_fields"] = _missing_fields(attempt)
    return attempt


def _updraft_attempt(job: Mapping[str, Any]) -> dict[str, Any]:
    tags = _mapping(job.get("tags"))
    ran = _mapping(job.get("ran"))
    kind = job.get("kind")
    steps = [_updraft_step(step) for step in _entries(job.get("steps"))]
    credited_index = _credited_index(steps, kind)
    credited_step = None
    if credited_index is not None:
        steps[credited_index]["credited"] = True
        credited = steps[credited_index]
        credited_step = {
            "index": credited_index,
            "source_id": credited["source_id"],
            "kind": credited["kind"],
            "agent": credited["agent"],
            "model": credited["model"],
            "effort": credited["effort"],
        }
    telemetry = job.get("telemetry")
    attempt = {
        "source": UPDRAFT_JOB,
        "evidence_level": _updraft_evidence_level(job.get("steps"), telemetry),
        "identity": {
            "attempt_id": _updraft_attempt_id(job),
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
            "outcome": job.get("outcome"),
            "verification_passed": job.get("verification_passed"),
            "outcome_class": _updraft_outcome_class(job),
        },
        "credited_step": credited_step,
        "steps": steps,
        "usage": dict(telemetry) if isinstance(telemetry, Mapping) else None,
    }
    attempt["missing_fields"] = _missing_fields(attempt)
    return attempt


def _check_access(
    side: str,
    source: str,
    record: Any,
    viewer_user: str | None,
    viewer_tenants: Collection[str] | None,
) -> None:
    """Fail-closed access check for one side, before any normalization."""
    record = _mapping(record)
    if source == NATIVE_RUN:
        if viewer_user is not None:
            owner = _mapping(record.get("config")).get("user")
            if owner != viewer_user:
                raise TrajectoryRestrictedError(f"The {side} attempt is not available to you")
    elif viewer_tenants is not None and record.get("tenant_id") not in viewer_tenants:
        raise TrajectoryRestrictedError(f"The {side} attempt is not available to you")


def _flag(code: str, severity: str, message: str) -> dict[str, str]:
    return {"code": code, "severity": severity, "message": message}


def _same_attempt(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    if left.get("source") != right.get("source"):
        return False
    left_id = _mapping(left.get("identity")).get("attempt_id")
    right_id = _mapping(right.get("identity")).get("attempt_id")
    return bool(left_id) and bool(right_id) and left_id == right_id


def _task_status(left: Mapping[str, Any], right: Mapping[str, Any]) -> str:
    """'verified' | 'different' | 'unverifiable'; any differing signal wins."""
    left_identity = _mapping(left.get("identity"))
    right_identity = _mapping(right.get("identity"))
    different = False
    verified = False

    left_task = left_identity.get("task_id")
    right_task = right_identity.get("task_id")
    if left_task and right_task:
        if left_task == right_task:
            verified = True
        else:
            different = True

    left_repo = left_identity.get("repository")
    right_repo = right_identity.get("repository")
    left_issue = left_identity.get("issue")
    right_issue = right_identity.get("issue")
    if left_repo and right_repo and left_issue and right_issue:
        if left_repo == right_repo and left_issue == right_issue:
            verified = True
        else:
            different = True

    left_fp = left.get("task_fingerprint")
    right_fp = right.get("task_fingerprint")
    left_kind = left.get("task_fingerprint_kind")
    right_kind = right.get("task_fingerprint_kind")
    if left_fp and right_fp and left_kind is not None and left_kind == right_kind:
        if left_fp == right_fp:
            verified = True
        else:
            different = True

    if different:
        return "different"
    if verified:
        return "verified"
    return "unverifiable"


def _revision_status(left: Mapping[str, Any], right: Mapping[str, Any]) -> str:
    """'verified' | 'different' | 'unverifiable' | 'exempt' (two native runs)."""
    if left.get("source") == NATIVE_RUN and right.get("source") == NATIVE_RUN:
        return "exempt"
    left_revision = left.get("starting_revision")
    right_revision = right.get("starting_revision")
    if left_revision and right_revision:
        return "verified" if left_revision == right_revision else "different"
    return "unverifiable"


def _decided(attempt: Mapping[str, Any]) -> bool:
    outcome = _mapping(attempt.get("outcome"))
    return outcome.get("outcome_class") in ("success", "failure")


def _flags(left: Mapping[str, Any], right: Mapping[str, Any]) -> list[dict[str, str]]:
    flags = []
    if _same_attempt(left, right):
        flags.append(
            _flag(
                "same_attempt",
                "warning",
                "Both sides are the same attempt; choose two different attempts to compare.",
            )
        )
    task = _task_status(left, right)
    if task == "different":
        flags.append(
            _flag(
                "different_task",
                "warning",
                "The two attempts are recorded as different tasks.",
            )
        )
    elif task == "unverifiable":
        flags.append(
            _flag(
                "unverifiable_task",
                "warning",
                "The attempts' task identity could not be verified from the recorded evidence.",
            )
        )
    revision = _revision_status(left, right)
    if revision == "different":
        flags.append(
            _flag(
                "different_starting_revision",
                "warning",
                "The two attempts started from different revisions.",
            )
        )
    elif revision == "unverifiable":
        flags.append(
            _flag(
                "unverifiable_starting_revision",
                "warning",
                "The attempts' starting revisions are missing or could not be compared.",
            )
        )
    if left.get("evidence_level") != right.get("evidence_level"):
        flags.append(
            _flag(
                "mixed_evidence_levels",
                "info",
                "The two attempts carry different evidence levels; "
                "only outcome-level comparison is supported.",
            )
        )
    if not _decided(left) or not _decided(right):
        flags.append(
            _flag(
                "outcome_unresolved",
                "warning",
                "At least one attempt's outcome is unresolved.",
            )
        )
    return flags


def _paired_conclusion(
    left: Mapping[str, Any], right: Mapping[str, Any]
) -> dict[str, Any]:
    reasons = []
    if _same_attempt(left, right):
        reasons.append("Both sides are the same attempt.")
    task = _task_status(left, right)
    if task == "different":
        reasons.append("The attempts are recorded as different tasks.")
    elif task == "unverifiable":
        reasons.append("The attempts' task identity could not be verified.")
    revision = _revision_status(left, right)
    if revision == "different":
        reasons.append("The attempts started from different revisions.")
    elif revision == "unverifiable":
        reasons.append("The attempts' starting revisions could not be verified.")
    if not _decided(left) or not _decided(right):
        reasons.append("At least one attempt's outcome is unresolved.")

    allowed = not reasons
    if not allowed:
        level = "none"
    elif left.get("evidence_level") == "detailed" and right.get("evidence_level") == "detailed":
        level = "detailed"
    else:
        level = "outcome_only"
    return {"level": level, "allowed": allowed, "reasons": reasons}


def compare_attempts(
    left: Mapping[str, Any] | None,
    right: Mapping[str, Any] | None,
    *,
    left_source: str,
    right_source: str,
    viewer_user: str | None = None,
    viewer_tenants: Collection[str] | None = None,
) -> dict[str, Any]:
    """Normalize two attempts and compare the evidence they carry (#122).

    Access is checked on both sides, left first, before any normalization;
    mismatches between the two attempts never raise -- they are reported as
    flags and, where the evidence cannot support a paired conclusion, as a
    refused ``paired_conclusion``.
    """
    sides = (("left", left, left_source), ("right", right, right_source))
    for side, record, source in sides:
        if source not in SOURCES:
            raise TrajectoryUnknownSourceError(f"Unknown attempt source: {source!r}")
        _check_access(side, source, record, viewer_user, viewer_tenants)

    attempts = []
    for _side, record, source in sides:
        record = _mapping(record)
        attempt = (
            _native_attempt(record) if source == NATIVE_RUN else _updraft_attempt(record)
        )
        attempts.append(_redact(attempt))

    left_attempt, right_attempt = attempts
    return {
        "attempts": attempts,
        "flags": _flags(left_attempt, right_attempt),
        "paired_conclusion": _paired_conclusion(left_attempt, right_attempt),
    }
