"""Compare two attempts -- a native run or an Updraft job -- side by side (#122).

Pure functions over stored records: no reads, no model calls. The router reads
the attempts and hands them here.

**Two sources, normalized separately.** A *native run* is one Nimbus executed
(:mod:`nimbus.store.history`); an *Updraft job* is one Updraft ran and reported
through its ``Job Finished`` event (:mod:`nimbus.agentjobs.schemas`). Each side
is normalized by its own rules -- a native run has no tags, no ``ran``, no
steps; an Updraft job has no tool transcript -- and the comparison then decides
what can honestly be claimed across the two.

**Access is checked before normalization.** A viewer may only compare attempts
they can see: a native run belongs to the user in its ``config.user``, an
Updraft job to the tenant in its ``tenant_id``. A side the viewer cannot see
raises :class:`TrajectoryRestrictedError` naming only which side -- no
identity, no steps, no marker of what was there.

**Redaction.** Tool inputs and outputs can carry secrets. Values under
``api_key`` and ``Authorization`` keys, and ``password=...`` values inside
strings, are replaced with a marker before anything is returned; the original
never appears anywhere in the output.

**What the comparison claims.** ``flags`` name everything that keeps the two
sides from being cleanly paired -- different tasks, different starting
revisions, mixed evidence levels, unresolved outcomes. ``paired_conclusion``
says what a reader may conclude: ``"detailed"`` (both sides have full
transcripts), ``"outcome_only"`` (only the outcomes can be compared), or
``"none"`` (the pair is refused, with reasons). Mixed evidence never supports
a winner, cost or speed conclusion.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from nimbus.agentjobs.compare import outcome_class as _job_outcome_class
from nimbus.errors import AppError

Source = Literal["native_run", "updraft_job"]
EvidenceLevel = Literal["detailed", "step_summary", "aggregate", "identity_only"]
OutcomeClass = Literal["success", "failure", "unresolved"]
ConclusionLevel = Literal["detailed", "outcome_only", "none"]

#: The redaction marker. Contains "redact" so a scan for the marker finds it.
REDACTED = "[redacted]"

#: Keys whose values are always redacted, at any depth (case-insensitive).
_SECRET_KEYS = frozenset({"api_key", "authorization"})

#: `password=...` (any casing) inside a string, up to whitespace or a separator.
_PASSWORD_IN_STRING = re.compile(r"(?i)(password=)([^\s,;]+)")

#: Step fields copied from an Updraft job's step. Unknown extra fields are not.
_UPDRAFT_STEP_FIELDS = (
    "kind",
    "agent",
    "adapter",
    "model",
    "effort",
    "model_source",
    "run_id",
    "usage",
    "outcome",
    "verification_passed",
    "publication",
    "review",
)

#: Step kinds that write the code, as opposed to reviewing it.
_AUTHOR_STEP_KINDS = ("implement", "revision")

#: Identity fields every attempt reports; missing ones are named in `missing_fields`.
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

#: Attempt-level fields whose absence is named in `missing_fields`.
_ATTEMPT_FIELDS = ("starting_revision", "task_fingerprint", "usage", "credited_step")


class TrajectoryRestrictedError(AppError):
    """A side of the comparison the viewer may not see."""

    status_code = 403
    code = "trajectory_restricted"


class TrajectoryUnknownSourceError(AppError):
    """A ``left_source``/``right_source`` that is not a known source."""

    status_code = 400
    code = "trajectory_unknown_source"


def _redact(value: Any, *, _key: str | None = None) -> Any:
    """Redact secrets from ``value``, recursively.

    Values under ``api_key``/``Authorization`` keys are replaced wholesale;
    ``password=...`` values inside strings are replaced in place. Everything
    else is returned as-is (mappings and lists rebuilt, so the input is never
    mutated).
    """
    if _key is not None and _key.lower() in _SECRET_KEYS:
        return REDACTED
    if isinstance(value, str):
        return _PASSWORD_IN_STRING.sub(lambda m: m.group(1) + REDACTED, value)
    if isinstance(value, Mapping):
        return {str(k): _redact(v, _key=str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    return value


def _fingerprint(*parts: Any) -> str:
    """A short deterministic fingerprint of the given values."""
    digest = hashlib.sha256()
    for part in parts:
        digest.update(repr(part).encode())
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def _check_source(source: str, side: str) -> Source:
    if source not in ("native_run", "updraft_job"):
        raise TrajectoryUnknownSourceError(
            f"Unknown {side} source: {source!r}",
            detail={"side": side, "source": source},
        )
    return source  # type: ignore[return-value]


def _check_access(
    record: Mapping[str, Any],
    source: Source,
    side: str,
    viewer_user: str | None,
    viewer_tenants: Sequence[str] | None,
) -> None:
    """Raise :class:`TrajectoryRestrictedError` when the viewer may not see this side.

    The message names only the side -- nothing about the record itself leaks.
    """
    restricted = False
    if source == "native_run":
        config = record.get("config")
        owner = config.get("user") if isinstance(config, Mapping) else None
        if viewer_user is not None and owner is not None and owner != viewer_user:
            restricted = True
    else:
        tenant_id = record.get("tenant_id")
        if (
            viewer_tenants is not None
            and tenant_id is not None
            and tenant_id not in viewer_tenants
        ):
            restricted = True
    if restricted:
        raise TrajectoryRestrictedError(f"The {side} attempt is not available to you")


def _native_outcome_class(status: Any) -> OutcomeClass:
    if status == "completed":
        return "success"
    if status == "error":
        return "failure"
    return "unresolved"


def _updraft_outcome_class(job: Mapping[str, Any]) -> OutcomeClass:
    """The job's outcome class, mapped to the three values a pair can be judged on.

    ``not_attributable`` (infrastructure failures, superseded jobs) is not the
    agent's result either way, so it reads as ``unresolved`` here -- the full
    detail is preserved in the attempt's ``outcome`` dict.
    """
    verdict = _job_outcome_class(job)
    if verdict == "success":
        return "success"
    if verdict == "failure":
        return "failure"
    return "unresolved"


def _normalize_native(run: Mapping[str, Any]) -> dict[str, Any]:
    """A native run as a normalized attempt."""
    config = run.get("config")
    config = config if isinstance(config, Mapping) else {}
    transcript = run.get("tool_transcript")
    transcript = transcript if isinstance(transcript, list) else []
    metrics = run.get("metrics")
    metrics = metrics if isinstance(metrics, Mapping) else None

    steps: list[dict[str, Any]] = []
    for entry in transcript:
        if not isinstance(entry, Mapping):
            continue
        step = {
            "source_id": entry.get("tool_use_id"),
            "name": entry.get("name"),
            "input": _redact(entry.get("input")),
            "output": _redact(entry.get("output")),
            "duration_ms": entry.get("duration_ms"),
            "error": _redact(entry.get("error")),
            "credited": False,
        }
        step["missing_fields"] = [k for k, v in step.items() if v is None and k != "missing_fields"]
        steps.append(step)

    if steps:
        evidence_level: EvidenceLevel = "detailed"
    elif metrics:
        evidence_level = "aggregate"
    else:
        evidence_level = "identity_only"

    system_prompt = run.get("system_prompt")
    user_prompt = run.get("user_prompt")
    task_fingerprint = (
        _fingerprint(system_prompt, user_prompt)
        if system_prompt is not None or user_prompt is not None
        else None
    )

    identity = {
        "attempt_id": run.get("id"),
        "task_id": config.get("case_id"),
        "benchmark_id": None,
        "arm": run.get("model_id"),
        "trial": None,
        "repository": None,
        "issue": None,
        "kind": None,
    }
    status = run.get("status")
    outcome = {
        "status": status,
        "outcome_class": _native_outcome_class(status),
    }
    error = run.get("error")
    if error is not None:
        outcome["error"] = _redact(error)

    usage = dict(metrics) if metrics else None
    if usage is not None:
        usage = _redact(usage)

    attempt: dict[str, Any] = {
        "source": "native_run",
        "evidence_level": evidence_level,
        "identity": identity,
        "starting_revision": None,
        "task_fingerprint": task_fingerprint,
        "task_fingerprint_kind": "prompt",
        "outcome": outcome,
        "credited_step": None,
        "steps": steps,
        "usage": usage,
    }
    missing = [k for k in _IDENTITY_FIELDS if identity.get(k) is None]
    missing += [k for k in _ATTEMPT_FIELDS if attempt.get(k) is None]
    attempt["missing_fields"] = missing
    return attempt


def _normalize_updraft(job: Mapping[str, Any]) -> dict[str, Any]:
    """An Updraft job as a normalized attempt."""
    tags = job.get("tags")
    tags = tags if isinstance(tags, Mapping) else {}
    ran = job.get("ran")
    ran = ran if isinstance(ran, Mapping) else {}
    raw_steps = job.get("steps")
    raw_steps = raw_steps if isinstance(raw_steps, list) else []
    telemetry = job.get("telemetry")
    telemetry = telemetry if isinstance(telemetry, Mapping) else None

    kind = job.get("kind")
    wanted = ("review",) if kind == "review" else _AUTHOR_STEP_KINDS

    steps: list[dict[str, Any]] = []
    credited_index: int | None = None
    for raw in raw_steps:
        if not isinstance(raw, Mapping):
            continue
        step: dict[str, Any] = {"source_id": raw.get("run_id")}
        for field in _UPDRAFT_STEP_FIELDS:
            if field == "run_id":
                continue
            value = raw.get(field)
            if field in ("usage", "review") and value is not None:
                value = _redact(value)
            step[field] = value
        step["credited"] = False
        if credited_index is None and step.get("kind") in wanted:
            credited_index = len(steps)
            step["credited"] = True
        step["missing_fields"] = [
            k for k, v in step.items() if v is None and k not in ("missing_fields", "credited")
        ]
        steps.append(step)

    credited_step = None
    if credited_index is not None:
        step = steps[credited_index]
        credited_step = {
            "index": credited_index,
            "source_id": step.get("source_id"),
            "kind": step.get("kind"),
            "agent": step.get("agent"),
            "model": step.get("model"),
            "effort": step.get("effort"),
        }

    if steps:
        evidence_level: EvidenceLevel = "step_summary"
    elif telemetry:
        evidence_level = "aggregate"
    else:
        evidence_level = "identity_only"

    identity = {
        "attempt_id": job.get("id"),
        "task_id": tags.get("task_id"),
        "benchmark_id": tags.get("benchmark_id"),
        "arm": tags.get("team") or tags.get("arm"),
        "trial": tags.get("trial"),
        "repository": job.get("repository"),
        "issue": job.get("issue"),
        "kind": kind,
    }
    outcome: dict[str, Any] = {
        "status": job.get("status"),
        "outcome": job.get("outcome"),
        "verification_passed": job.get("verification_passed"),
        "outcome_class": _updraft_outcome_class(job),
    }

    usage = _redact(dict(telemetry)) if telemetry else None

    attempt: dict[str, Any] = {
        "source": "updraft_job",
        "evidence_level": evidence_level,
        "identity": identity,
        "starting_revision": ran.get("base_sha"),
        "task_fingerprint": ran.get("issue_fingerprint"),
        "task_fingerprint_kind": "issue",
        "outcome": outcome,
        "credited_step": credited_step,
        "steps": steps,
        "usage": usage,
    }
    missing = [k for k in _IDENTITY_FIELDS if identity.get(k) is None]
    missing += [k for k in _ATTEMPT_FIELDS if attempt.get(k) is None]
    attempt["missing_fields"] = missing
    return attempt


def _flag(code: str, severity: str, message: str) -> dict[str, str]:
    return {"code": code, "severity": severity, "message": message}


def _same_attempt(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """Whether both sides are the same attempt (same source and id)."""
    if left.get("source") != right.get("source"):
        return False
    left_id = (left.get("identity") or {}).get("attempt_id")
    right_id = (right.get("identity") or {}).get("attempt_id")
    return left_id is not None and left_id == right_id


def _task_verified(left: Mapping[str, Any], right: Mapping[str, Any]) -> str:
    """How the two sides' task identity compares.

    Returns ``"same"`` when verified as the same task, ``"different"`` when
    they are known to differ, ``"unverifiable"`` when neither can be said.
    """
    li = left.get("identity") or {}
    ri = right.get("identity") or {}

    # Equal non-empty task ids verify the task; differing ones refute it.
    l_task, r_task = li.get("task_id"), ri.get("task_id")
    if l_task and r_task:
        return "same" if l_task == r_task else "different"

    # Equal repository+issue verify the task; differing ones refute it.
    l_repo, r_repo = li.get("repository"), ri.get("repository")
    l_issue, r_issue = li.get("issue"), ri.get("issue")
    if l_repo and r_repo and l_issue is not None and r_issue is not None:
        if l_repo == r_repo and l_issue == r_issue:
            return "same"
        return "different"

    # Equal same-kind fingerprints verify the task; differing ones refute it.
    l_fp, r_fp = left.get("task_fingerprint"), right.get("task_fingerprint")
    l_kind = left.get("task_fingerprint_kind")
    r_kind = right.get("task_fingerprint_kind")
    if l_fp and r_fp and l_kind is not None and l_kind == r_kind:
        return "same" if l_fp == r_fp else "different"

    return "unverifiable"


def _flags_for(left: Mapping[str, Any], right: Mapping[str, Any]) -> list[dict[str, str]]:
    flags: list[dict[str, str]] = []

    if _same_attempt(left, right):
        flags.append(
            _flag(
                "same_attempt",
                "error",
                "Both sides are the same attempt; there is nothing to compare.",
            )
        )

    task = _task_verified(left, right)
    if task == "different":
        flags.append(
            _flag(
                "different_task",
                "error",
                "The two attempts ran different tasks; their outcomes are not paired.",
            )
        )
    elif task == "unverifiable":
        flags.append(
            _flag(
                "unverifiable_task",
                "warning",
                "The two attempts' task identity could not be verified as the same.",
            )
        )

    # Starting revision: if either side is an Updraft job, both must report one
    # and they must agree. Two native runs carry none and are exempt.
    if left.get("source") == "updraft_job" or right.get("source") == "updraft_job":
        l_rev = left.get("starting_revision")
        r_rev = right.get("starting_revision")
        if l_rev is None or r_rev is None:
            flags.append(
                _flag(
                    "unverifiable_starting_revision",
                    "warning",
                    "A starting revision is missing on at least one side; the pair "
                    "cannot be verified as starting from the same commit.",
                )
            )
        elif l_rev != r_rev:
            flags.append(
                _flag(
                    "different_starting_revision",
                    "error",
                    "The two attempts started from different revisions.",
                )
            )

    if left.get("evidence_level") != right.get("evidence_level"):
        flags.append(
            _flag(
                "mixed_evidence_levels",
                "warning",
                "The two sides carry different evidence levels; no winner, cost or "
                "speed conclusion is supported.",
            )
        )

    for side, attempt in (("left", left), ("right", right)):
        outcome = attempt.get("outcome") or {}
        if outcome.get("outcome_class") == "unresolved":
            flags.append(
                _flag(
                    "outcome_unresolved",
                    "warning",
                    f"The {side} attempt's outcome is unresolved; it cannot be counted "
                    "as a success or a failure.",
                )
            )

    return flags


def _paired_conclusion(
    left: Mapping[str, Any], right: Mapping[str, Any], flags: list[dict[str, str]]
) -> dict[str, Any]:
    """What a reader may conclude from the pair, and why not more."""
    reasons: list[str] = []
    flag_codes = {f["code"] for f in flags}

    if "same_attempt" in flag_codes:
        reasons.append("Both sides are the same attempt.")
    if "different_task" in flag_codes:
        reasons.append("The attempts ran different tasks.")
    if "unverifiable_task" in flag_codes:
        reasons.append("The attempts' task identity could not be verified.")
    if "different_starting_revision" in flag_codes:
        reasons.append("The attempts started from different revisions.")
    if "unverifiable_starting_revision" in flag_codes:
        reasons.append("A starting revision is missing on at least one side.")

    for side, attempt in (("left", left), ("right", right)):
        outcome = attempt.get("outcome") or {}
        if outcome.get("outcome_class") not in ("success", "failure"):
            reasons.append(f"The {side} attempt's outcome is not decided.")

    if reasons:
        return {"level": "none", "allowed": False, "reasons": reasons}

    if left.get("evidence_level") == "detailed" and right.get("evidence_level") == "detailed":
        return {"level": "detailed", "allowed": True, "reasons": []}
    return {
        "level": "outcome_only",
        "allowed": True,
        "reasons": [
            "Both sides do not carry detailed transcripts; only outcomes can be compared."
        ],
    }


def compare_attempts(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    *,
    left_source: str,
    right_source: str,
    viewer_user: str | None = None,
    viewer_tenants: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Compare two attempts -- native runs or Updraft jobs -- side by side.

    Args:
        left, right: The stored records, each in its own source's shape.
        left_source, right_source: ``"native_run"`` or ``"updraft_job"``.
        viewer_user: The user asking; a native run whose ``config.user``
            differs is refused.
        viewer_tenants: The tenants the viewer may see; an Updraft job whose
            ``tenant_id`` is outside them is refused.

    Returns:
        A JSON-able ``{attempts, flags, paired_conclusion}`` document -- the
        return value is itself the JSON export (round-trip identical).

    Raises:
        TrajectoryUnknownSourceError: A source is not a known one.
        TrajectoryRestrictedError: The viewer may not see one side.
    """
    left_src = _check_source(left_source, "left")
    right_src = _check_source(right_source, "right")

    _check_access(left, left_src, "left", viewer_user, viewer_tenants)
    _check_access(right, right_src, "right", viewer_user, viewer_tenants)

    left_attempt = (
        _normalize_native(left) if left_src == "native_run" else _normalize_updraft(left)
    )
    right_attempt = (
        _normalize_native(right) if right_src == "native_run" else _normalize_updraft(right)
    )

    flags = _flags_for(left_attempt, right_attempt)
    conclusion = _paired_conclusion(left_attempt, right_attempt, flags)

    return {
        "attempts": [left_attempt, right_attempt],
        "flags": flags,
        "paired_conclusion": conclusion,
    }
