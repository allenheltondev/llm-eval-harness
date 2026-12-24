"""Trajectory comparison: pick two attempts and compare the evidence each carries.

Part of #114/#122. A *native run* (this harness's own history) and an *Updraft
job* (a coding agent's finished work) are normalized separately -- each by its
own rules -- into one attempt shape, then compared. The comparison refuses to
draw a paired conclusion whenever the two sides cannot be shown to be the same
task at the same starting revision, or when either side's outcome is
unresolved.

**Normalization is per source.** Native runs carry a recorded tool transcript;
Updraft jobs carry step summaries. Neither is translated into the other's
vocabulary: each side keeps its own source ids, ordering and credited step, and
the fields a source does not record are reported as missing rather than
invented.

**Access is checked before normalization.** A viewer who may not see one side
gets an error that names only the side, never its identity, steps or markers.

**A paired conclusion is earned, not assumed.** Task identity and starting
revision must be *verified* -- by equal non-empty task ids, equal
repository+issue, or equal same-kind fingerprints -- before any conclusion is
allowed. Mixed evidence levels are flagged and never support winner, cost or
speed conclusions.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any, Literal

from nimbus.agentjobs.compare import outcome_class as _updraft_outcome_class
from nimbus.errors import AppError

#: The sources an attempt can come from.
Source = Literal["native_run", "updraft_job"]

#: Evidence levels, most to least detailed.
EvidenceLevel = Literal["detailed", "step_summary", "aggregate", "identity_only"]

#: Outcome classes the comparison reasons about.
OutcomeClass = Literal["success", "failure", "unresolved"]

#: Pairing conclusion levels.
ConclusionLevel = Literal["detailed", "outcome_only", "none"]

#: Step kinds that write the code, as opposed to reviewing it.
AUTHOR_STEP_KINDS = ("implement", "revision")

#: The marker a redacted value is replaced with. Contains both "redact" and
#: "***" so a scan for either finds it.
REDACTED = "***redacted***"

#: Keys whose values are always redacted, whatever they hold.
_SECRET_KEYS = frozenset({"api_key", "apikey", "authorization", "password", "secret", "token"})

#: `password=...` (and similar) inside a string: the value runs to the next
#: whitespace or end of string.
_PASSWORD_IN_STRING = re.compile(r"(password=)[^\s]+", re.IGNORECASE)


class TrajectoryRestrictedError(AppError):
    """The viewer may not see one side of the comparison."""

    status_code = 403
    code = "trajectory_restricted"


class TrajectoryUnknownSourceError(AppError):
    """A side's source is not one this comparison knows how to normalize."""

    status_code = 400
    code = "trajectory_unknown_source"


# --------------------------------------------------------------------------- #
# Redaction
# --------------------------------------------------------------------------- #


def _redact(value: Any, key: str | None = None) -> Any:
    """Recursively redact secret values.

    Values under a secret key (``api_key``, ``Authorization``, ...) are
    replaced wholesale; ``password=...`` inside a string has its value
    replaced. Everything else is copied unchanged.
    """
    if key is not None and isinstance(key, str) and key.lower() in _SECRET_KEYS:
        return REDACTED
    if isinstance(value, Mapping):
        return {k: _redact(v, key=k) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        return _PASSWORD_IN_STRING.sub(r"\g<1>" + REDACTED, value)
    return value


# --------------------------------------------------------------------------- #
# Access checks
# --------------------------------------------------------------------------- #


def _check_access(
    side: Mapping[str, Any],
    source: Source,
    side_name: str,
    viewer_user: str | None,
    viewer_tenants: Any,
) -> None:
    """Raise :class:`TrajectoryRestrictedError` when the viewer may not see this side.

    The message names only the side -- never the attempt's identity, steps or
    any marker from the payload.
    """
    if source == "native_run":
        config = side.get("config")
        owner = config.get("user") if isinstance(config, Mapping) else None
        if viewer_user is not None and owner is not None and owner != viewer_user:
            raise TrajectoryRestrictedError(f"The {side_name} attempt is not available to you")
    else:
        tenant_id = side.get("tenant_id")
        if viewer_tenants is not None and tenant_id is not None:
            tenants = (
                set(viewer_tenants)
                if isinstance(viewer_tenants, (list, tuple, set, frozenset))
                else {viewer_tenants}
            )
            if tenant_id not in tenants:
                raise TrajectoryRestrictedError(f"The {side_name} attempt is not available to you")


# --------------------------------------------------------------------------- #
# Fingerprints
# --------------------------------------------------------------------------- #


def _prompt_fingerprint(system_prompt: Any, user_prompt: Any) -> str | None:
    """A fingerprint of a native run's prompts, for task identity.

    ``None`` when neither prompt is present: there is nothing to fingerprint.
    """
    if not system_prompt and not user_prompt:
        return None
    content = json.dumps(
        {"system": system_prompt or "", "user": user_prompt or ""}, sort_keys=True
    )
    return hashlib.sha256(content.encode()).hexdigest()[:16]


# --------------------------------------------------------------------------- #
# Native run normalization
# --------------------------------------------------------------------------- #


def _native_outcome_class(status: Any) -> OutcomeClass:
    if status == "completed":
        return "success"
    if status == "error":
        return "failure"
    return "unresolved"


def _normalize_native(run: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a native run into the attempt shape."""
    config = run.get("config")
    config = config if isinstance(config, Mapping) else {}
    status = run.get("status")
    model_id = run.get("model_id")
    transcript = run.get("tool_transcript")
    metrics = run.get("metrics")

    missing: list[str] = []

    # Identity
    attempt_id = run.get("id")
    if attempt_id is None:
        missing.append("id")
    task_id = config.get("case_id")
    if task_id is None:
        missing.append("task_id")
    if model_id is None:
        missing.append("arm")

    identity = {
        "attempt_id": attempt_id,
        "task_id": task_id,
        "benchmark_id": None,
        "arm": model_id,
        "trial": None,
        "repository": None,
        "issue": None,
        "kind": None,
    }

    # Steps from the recorded tool transcript, in stored order
    steps: list[dict[str, Any]] = []
    if isinstance(transcript, list):
        for entry in transcript:
            if not isinstance(entry, Mapping):
                continue
            step_missing: list[str] = []
            source_id = entry.get("tool_use_id")
            name = entry.get("name")
            duration_ms = entry.get("duration_ms")
            if source_id is None:
                step_missing.append("tool_use_id")
            if name is None:
                step_missing.append("name")
            if duration_ms is None:
                step_missing.append("duration_ms")
            steps.append(
                {
                    "source_id": source_id,
                    "name": name,
                    "input": _redact(entry.get("input")),
                    "output": _redact(entry.get("output")),
                    "duration_ms": duration_ms,
                    "error": _redact(entry.get("error")),
                    "credited": False,
                    "missing_fields": step_missing,
                }
            )

    # Evidence level
    if steps:
        evidence_level: EvidenceLevel = "detailed"
    elif isinstance(metrics, Mapping) and metrics:
        evidence_level = "aggregate"
    else:
        evidence_level = "identity_only"

    # Fingerprint from the prompts
    system_prompt = run.get("system_prompt")
    user_prompt = run.get("user_prompt")
    fingerprint = _prompt_fingerprint(system_prompt, user_prompt)
    if fingerprint is None:
        missing.append("task_fingerprint")

    # Usage from metrics; never report a missing cost as 0
    usage = dict(metrics) if isinstance(metrics, Mapping) else None
    if usage is None:
        missing.append("usage")

    return {
        "source": "native_run",
        "evidence_level": evidence_level,
        "identity": identity,
        "starting_revision": None,
        "task_fingerprint": fingerprint,
        "task_fingerprint_kind": "prompt",
        "outcome": {
            "status": status,
            "outcome_class": _native_outcome_class(status),
        },
        "credited_step": None,
        "steps": steps,
        "usage": usage,
        "missing_fields": missing,
    }


# --------------------------------------------------------------------------- #
# Updraft job normalization
# --------------------------------------------------------------------------- #

#: The step fields copied from a stored Updraft step. Unknown extra fields are
#: not copied.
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


def _updraft_outcome(job: Mapping[str, Any]) -> OutcomeClass:
    """The job's outcome class, in this comparison's three-value vocabulary.

    The agent-jobs comparison's ``not_attributable`` -- the job never got a
    fair run -- is ``unresolved`` here: it is neither a success nor a failure
    of the attempt.

    A job whose event carried no ``updraft_outcome`` (the contract's job shape
    has only ``status``/``outcome``/``verification_passed``) is classified by
    its runner outcome alone: the runner outcome stands in for the missing
    Updraft one, so ``outcome="succeeded"`` is a ``success`` rather than an
    unresolved loss of the agent's summary.
    """
    reading = dict(job)
    if reading.get("updraft_outcome") is None:
        reading["updraft_outcome"] = reading.get("outcome")
    raw = _updraft_outcome_class(reading)
    if raw == "success":
        return "success"
    if raw == "failure":
        return "failure"
    return "unresolved"


def _normalize_updraft(job: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize an Updraft job into the attempt shape."""
    tags = job.get("tags")
    tags = tags if isinstance(tags, Mapping) else {}
    ran = job.get("ran")
    ran = ran if isinstance(ran, Mapping) else {}
    raw_steps = job.get("steps")
    telemetry = job.get("telemetry")

    missing: list[str] = []

    # Identity
    attempt_id = job.get("id") or job.get("job_id")
    if attempt_id is None:
        missing.append("id")
    task_id = tags.get("task_id")
    if task_id is None:
        missing.append("task_id")
    benchmark_id = tags.get("benchmark_id")
    arm = tags.get("team") or tags.get("arm")
    trial = tags.get("trial")
    repository = job.get("repository")
    issue = job.get("issue")
    kind = job.get("kind")

    identity = {
        "attempt_id": attempt_id,
        "task_id": task_id,
        "benchmark_id": benchmark_id,
        "arm": arm,
        "trial": trial,
        "repository": repository,
        "issue": issue,
        "kind": kind,
    }

    # Starting revision and fingerprint from `ran`
    starting_revision = ran.get("base_sha")
    if starting_revision is None:
        missing.append("starting_revision")
    fingerprint = ran.get("issue_fingerprint")
    if fingerprint is None:
        missing.append("task_fingerprint")

    # Steps in stored order; unknown extra fields are not copied
    steps: list[dict[str, Any]] = []
    credited_index: int | None = None
    wanted = ("review",) if kind == "review" else AUTHOR_STEP_KINDS
    if isinstance(raw_steps, list):
        for raw_step in raw_steps:
            if not isinstance(raw_step, Mapping):
                continue
            step = {field: raw_step.get(field) for field in _UPDRAFT_STEP_FIELDS}
            step["source_id"] = raw_step.get("run_id")
            step_missing = [
                field for field in ("kind", "run_id") if raw_step.get(field) is None
            ]
            is_credited = credited_index is None and raw_step.get("kind") in wanted
            if is_credited:
                credited_index = len(steps)
            step["credited"] = is_credited
            step["missing_fields"] = step_missing
            # Redact usage and review payloads
            if isinstance(step.get("usage"), Mapping):
                step["usage"] = _redact(step["usage"])
            if isinstance(step.get("review"), Mapping):
                step["review"] = _redact(step["review"])
            steps.append(step)

    # Credited step summary
    credited_step: dict[str, Any] | None = None
    if credited_index is not None:
        credited = steps[credited_index]
        credited_step = {
            "index": credited_index,
            "source_id": credited.get("source_id"),
            "kind": credited.get("kind"),
            "agent": credited.get("agent"),
            "model": credited.get("model"),
            "effort": credited.get("effort"),
        }
    else:
        missing.append("credited_step")

    # Evidence level
    if steps:
        evidence_level: EvidenceLevel = "step_summary"
    elif isinstance(telemetry, Mapping) and telemetry:
        evidence_level = "aggregate"
    else:
        evidence_level = "identity_only"

    # Usage from telemetry; never report a missing cost as 0
    usage = _redact(telemetry) if isinstance(telemetry, Mapping) else None
    if usage is None:
        missing.append("usage")

    return {
        "source": "updraft_job",
        "evidence_level": evidence_level,
        "identity": identity,
        "starting_revision": starting_revision,
        "task_fingerprint": fingerprint,
        "task_fingerprint_kind": "issue",
        "outcome": {
            "status": job.get("status"),
            "outcome": job.get("outcome"),
            "verification_passed": job.get("verification_passed"),
            "outcome_class": _updraft_outcome(job),
        },
        "credited_step": credited_step,
        "steps": steps,
        "usage": usage,
        "missing_fields": missing,
    }


# --------------------------------------------------------------------------- #
# Flags
# --------------------------------------------------------------------------- #


def _flag(code: str, severity: str, message: str) -> dict[str, str]:
    return {"code": code, "severity": severity, "message": message}


def _same_attempt(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """Whether both sides are the same attempt (same source, same id)."""
    if left.get("source") != right.get("source"):
        return False
    left_id = (left.get("identity") or {}).get("attempt_id")
    right_id = (right.get("identity") or {}).get("attempt_id")
    return left_id is not None and left_id == right_id


def _task_verified(left: Mapping[str, Any], right: Mapping[str, Any]) -> str:
    """How the two sides' task identity compares.

    Returns ``"verified"``, ``"different"`` or ``"unverifiable"``.
    """
    left_id = (left.get("identity") or {}).get("task_id")
    right_id = (right.get("identity") or {}).get("task_id")
    left_fp = left.get("task_fingerprint")
    right_fp = right.get("task_fingerprint")
    left_fp_kind = left.get("task_fingerprint_kind")
    right_fp_kind = right.get("task_fingerprint_kind")
    left_repo = (left.get("identity") or {}).get("repository")
    right_repo = (right.get("identity") or {}).get("repository")
    left_issue = (left.get("identity") or {}).get("issue")
    right_issue = (right.get("identity") or {}).get("issue")

    # Differing ids or differing same-kind fingerprints mean different tasks.
    # These are checked first: any evidence of difference flags the pair, even
    # when another field (e.g. task_id) happens to match.
    if left_id and right_id and left_id != right_id:
        return "different"
    if left_fp and right_fp and left_fp_kind == right_fp_kind and left_fp != right_fp:
        return "different"

    # Equal non-empty task ids verify the task
    if left_id and right_id and left_id == right_id:
        return "verified"

    # Equal repository+issue verify the task
    if (
        left_repo
        and right_repo
        and left_issue is not None
        and right_issue is not None
        and left_repo == right_repo
        and left_issue == right_issue
    ):
        return "verified"

    # Equal same-kind fingerprints verify the task
    if left_fp and right_fp and left_fp_kind == right_fp_kind and left_fp == right_fp:
        return "verified"

    return "unverifiable"


def _build_flags(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    left_source: Source,
    right_source: Source,
) -> tuple[list[dict[str, str]], dict[str, bool]]:
    """Build the flags and the verification state they rest on."""
    flags: list[dict[str, str]] = []
    state = {
        "same_attempt": False,
        "task_verified": False,
        "revision_verified": False,
        "outcomes_resolved": False,
        "mixed_evidence": False,
    }

    # Same attempt
    if _same_attempt(left, right):
        state["same_attempt"] = True
        flags.append(
            _flag(
                "same_attempt",
                "error",
                "Both sides are the same attempt; there is nothing to compare.",
            )
        )

    # Task identity
    task_state = _task_verified(left, right)
    if task_state == "verified":
        state["task_verified"] = True
    elif task_state == "different":
        flags.append(
            _flag(
                "different_task",
                "error",
                "The two attempts are not the same task; pairing them would mislead.",
            )
        )
    else:
        flags.append(
            _flag(
                "unverifiable_task",
                "warning",
                "The two attempts cannot be shown to be the same task from the "
                "recorded evidence.",
            )
        )

    # Starting revision: required when either side is an Updraft job
    if left_source == "updraft_job" or right_source == "updraft_job":
        left_rev = left.get("starting_revision")
        right_rev = right.get("starting_revision")
        if left_rev is None or right_rev is None:
            flags.append(
                _flag(
                    "unverifiable_starting_revision",
                    "warning",
                    "A starting revision is missing on at least one side; the "
                    "attempts cannot be shown to have started from the same revision.",
                )
            )
        elif left_rev != right_rev:
            flags.append(
                _flag(
                    "different_starting_revision",
                    "error",
                    "The two attempts started from different revisions; pairing "
                    "them would mislead.",
                )
            )
        else:
            state["revision_verified"] = True
    else:
        # Two native runs carry no starting revision; they are exempt.
        state["revision_verified"] = True

    # Evidence levels
    left_level = left.get("evidence_level")
    right_level = right.get("evidence_level")
    if left_level != right_level:
        state["mixed_evidence"] = True
        flags.append(
            _flag(
                "mixed_evidence_levels",
                "warning",
                f"The two sides carry different evidence levels ({left_level} vs "
                f"{right_level}); no winner, cost or speed conclusion is supported.",
            )
        )

    # Outcomes
    left_class = (left.get("outcome") or {}).get("outcome_class")
    right_class = (right.get("outcome") or {}).get("outcome_class")
    if left_class in ("success", "failure") and right_class in ("success", "failure"):
        state["outcomes_resolved"] = True
    else:
        flags.append(
            _flag(
                "outcome_unresolved",
                "warning",
                "At least one side's outcome is unresolved; it is neither counted "
                "as a success nor as a failure.",
            )
        )

    return flags, state


# --------------------------------------------------------------------------- #
# Paired conclusion
# --------------------------------------------------------------------------- #


def _paired_conclusion(
    state: Mapping[str, bool],
    left: Mapping[str, Any],
    right: Mapping[str, Any],
) -> dict[str, Any]:
    """The paired conclusion: what, if anything, the two sides support."""
    reasons: list[str] = []

    if state["same_attempt"]:
        reasons.append("Both sides are the same attempt.")
    if not state["task_verified"]:
        reasons.append("The two attempts are not verified as the same task.")
    if not state["revision_verified"]:
        reasons.append("The two attempts are not verified as starting from the same revision.")
    if not state["outcomes_resolved"]:
        reasons.append("At least one side's outcome is unresolved.")

    if reasons:
        return {"level": "none", "allowed": False, "reasons": reasons}

    left_level = left.get("evidence_level")
    right_level = right.get("evidence_level")
    if left_level == "detailed" and right_level == "detailed":
        return {"level": "detailed", "allowed": True, "reasons": []}

    conclusion_reasons: list[str] = []
    if state["mixed_evidence"]:
        conclusion_reasons.append(
            "Evidence levels are mixed; only outcome-level comparison is supported."
        )
    else:
        conclusion_reasons.append(
            "Evidence is not detailed on both sides; only outcome-level comparison "
            "is supported."
        )
    return {"level": "outcome_only", "allowed": True, "reasons": conclusion_reasons}


# --------------------------------------------------------------------------- #
# The comparison
# --------------------------------------------------------------------------- #

#: Sources this comparison knows how to normalize.
_SOURCES = ("native_run", "updraft_job")


def _normalize(side: Mapping[str, Any], source: str, side_name: str) -> dict[str, Any]:
    if source == "native_run":
        return _normalize_native(side)
    if source == "updraft_job":
        return _normalize_updraft(side)
    raise TrajectoryUnknownSourceError(
        f"Unknown source {source!r} for the {side_name} attempt",
        detail={"source": source, "side": side_name},
    )


def compare_attempts(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    *,
    left_source: str,
    right_source: str,
    viewer_user: str | None = None,
    viewer_tenants: Any = None,
) -> dict[str, Any]:
    """Compare two attempts, each normalized by its own source's rules.

    Args:
        left, right: The two attempts, as stored by their source.
        left_source, right_source: ``"native_run"`` or ``"updraft_job"``.
        viewer_user: The viewer's user id; a native run owned by someone else
            is refused.
        viewer_tenants: The tenants the viewer may see; an Updraft job outside
            them is refused.

    Returns:
        A JSON-able document ``{attempts: [left, right], flags,
        paired_conclusion}``. This return value is itself the JSON export
        document (round-trip identical).

    Raises:
        TrajectoryRestrictedError: The viewer may not see one side.
        TrajectoryUnknownSourceError: A source is not recognized.
    """
    # Validate sources first, then check access on both sides before any
    # normalization -- a refused side leaks nothing about itself.
    for source, side_name in ((left_source, "left"), (right_source, "right")):
        if source not in _SOURCES:
            raise TrajectoryUnknownSourceError(
                f"Unknown source {source!r} for the {side_name} attempt",
                detail={"source": source, "side": side_name},
            )

    _check_access(left, left_source, "left", viewer_user, viewer_tenants)
    _check_access(right, right_source, "right", viewer_user, viewer_tenants)

    left_attempt = _normalize(left, left_source, "left")
    right_attempt = _normalize(right, right_source, "right")

    flags, state = _build_flags(left_attempt, right_attempt, left_source, right_source)
    conclusion = _paired_conclusion(state, left_attempt, right_attempt)

    return {
        "attempts": [left_attempt, right_attempt],
        "flags": flags,
        "paired_conclusion": conclusion,
    }
