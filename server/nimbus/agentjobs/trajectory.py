"""Compare two attempts at the same task from the evidence each left (#122).

Two kinds of attempt exist, and they are normalized *separately* because they
do not record the same thing:

* a **native run** records its tool calls (``tool_transcript``): detailed
  evidence, one entry per call, in the order they finished;
* an **Updraft job** records its steps (Job Finished v1): a step summary with
  aggregate usage, no tool transcript. One step is the *credited* step
  (:func:`nimbus.agentjobs.store.primary_step`) -- the model whose work the
  outcome describes -- and it is marked, never inferred from position alone.

Normalization preserves ordering, source ids (``tool_use_id`` / step
``run_id``) and missing fields: a field the source did not record is ``null``
and named in ``missing_fields``, never filled in from the other side or from
a default. Each attempt states its ``evidence_level`` so a reader can tell a
detailed transcript from an identity-only event before drawing conclusions.

:func:`compare_attempts` flags mismatched or unverifiable inputs -- different
tasks, different or unknown starting revisions, unresolved outcomes, mixed
evidence -- and says what paired conclusion the pair can support
(``detailed``, ``outcome_only`` or ``none``) instead of letting two columns
side by side imply one.

Access is checked on both sides before anything is normalized: a native run
that records another owner (``config.user``) and a job outside the viewer's
tenants are refused without detail. Stack-level auth (``nimbus.auth``) remains
the outer boundary; local history has no viewer and restricts nothing.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from typing import Any

from nimbus.agentjobs.compare import outcome_class
from nimbus.agentjobs.schemas import is_synthetic
from nimbus.agentjobs.store import AUTHOR_STEP_KINDS, primary_step
from nimbus.agentjobs.trajectory_metrics import compare_metrics
from nimbus.errors import AppError


class TrajectoryError(AppError):
    """An attempt selection that cannot be answered as asked, and why."""

    status_code = 400
    code = "trajectory_compare_failed"


class TrajectoryAccessError(AppError):
    """An attempt the viewer may not see. Names the side, nothing else."""

    status_code = 403
    code = "trajectory_restricted"


def _missing(record: Mapping[str, Any], fields: tuple[str, ...]) -> list[str]:
    return [field for field in fields if record.get(field) is None]


def _fingerprint(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:16]

#: Keys whose values never leave the server in a comparison/export (#122
#: redaction ruling, Dec 21): native tool input/output is recorded verbatim
#: by the runner, so secrets a tool was handed must not be echoed back.
_SECRET_KEYS = frozenset({"api_key", "authorization"})
_PASSWORD_RE = re.compile(r"(password=)[^\s\"']+", re.IGNORECASE)


def _redact(value: Any) -> Any:
    """Recursively redact secret values: ``api_key``/``Authorization`` keys
    and ``password=...`` substrings. Everything else is copied unchanged."""
    if isinstance(value, Mapping):
        return {
            key: "[redacted]" if str(key).lower() in _SECRET_KEYS else _redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        return _PASSWORD_RE.sub(r"\1[redacted]", value)
    return value


# --------------------------------------------------------------------------- #
# Native runs: recorded tool calls
# --------------------------------------------------------------------------- #

_NATIVE_CALL_FIELDS = ("tool_use_id", "name", "input", "output", "duration_ms", "error")


def normalize_native_run(run: Mapping[str, Any]) -> dict[str, Any]:
    """One native run as an attempt: its recorded calls, in order, as stored."""
    transcript = run.get("tool_transcript") or []
    steps = []
    for index, entry in enumerate(transcript):
        entry = entry if isinstance(entry, Mapping) else {}
        steps.append(
            {
                "index": index,
                "kind": "tool_call",
                "source_id": entry.get("tool_use_id"),
                "name": entry.get("name"),
                "input": _redact(entry.get("input")),
                "output": _redact(entry.get("output")),
                "duration_ms": entry.get("duration_ms"),
                "error": entry.get("error"),
                "credited": False,
                "missing_fields": _missing(entry, _NATIVE_CALL_FIELDS),
            }
        )
    config = run.get("config") or {}
    status = run.get("status")
    evidence = "detailed" if steps else ("aggregate" if run.get("metrics") else "identity_only")
    return {
        "source": "native_run",
        "evidence_level": evidence,
        "identity": {
            "attempt_id": run.get("id"),
            "task_id": config.get("case_id") if isinstance(config, Mapping) else None,
            "benchmark_id": None,
            "arm": run.get("model_id"),
            "trial": None,
            "repository": None,
            "issue": None,
            "kind": None,
        },
        # A native run has no starting revision; saying so beats implying one.
        "starting_revision": None,
        "task_fingerprint": _fingerprint(
            str(run.get("system_prompt") or ""), str(run.get("user_prompt") or "")
        ),
        "task_fingerprint_kind": "prompt",
        "outcome": {
            "status": status,
            "outcome_class": (
                "success"
                if status == "completed"
                else "failure"
                if status == "error"
                else "unresolved"
            ),
            "verification_passed": None,
            "error": run.get("error"),
        },
        # Recorded calls are not steps; no call is credited with the outcome.
        "credited_step": None,
        "steps": steps,
        "usage": run.get("metrics"),
        "missing_fields": _missing(
            {
                "starting_revision": None,
                "usage": run.get("metrics"),
                "tool_transcript": transcript or None,
            },
            ("starting_revision", "usage", "tool_transcript"),
        ),
    }


# --------------------------------------------------------------------------- #
# Updraft jobs: step summary
# --------------------------------------------------------------------------- #

_JOB_STEP_FIELDS = (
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
)


def _credited_index(job: Mapping[str, Any]) -> int | None:
    """Index of the credited step, by the same rule that credits it."""
    wanted = ("review",) if job.get("kind") == "review" else AUTHOR_STEP_KINDS
    for index, step in enumerate(job.get("steps") or []):
        if isinstance(step, Mapping) and step.get("kind") in wanted:
            return index
    return None


def normalize_updraft_job(job: Mapping[str, Any]) -> dict[str, Any]:
    """One Updraft job as an attempt: its steps, in order, credited one marked."""
    credited_at = _credited_index(job)
    steps = []
    for index, raw in enumerate(job.get("steps") or []):
        step = raw if isinstance(raw, Mapping) else {}
        steps.append(
            {
                "index": index,
                "kind": step.get("kind"),
                "source_id": step.get("run_id"),
                "agent": step.get("agent"),
                "adapter": step.get("adapter"),
                "model": step.get("model"),
                "effort": step.get("effort"),
                "model_source": step.get("model_source"),
                "outcome": step.get("outcome"),
                "verification_passed": step.get("verification_passed"),
                "publication": step.get("publication"),
                "review": step.get("review"),
                "usage": step.get("usage"),
                "credited": index == credited_at,
                "missing_fields": _missing(step, _JOB_STEP_FIELDS),
            }
        )
    tags = job.get("tags") or {}
    ran = job.get("ran") or {}
    credited = primary_step(job)
    evidence = (
        "step_summary" if steps else ("aggregate" if job.get("telemetry") else "identity_only")
    )
    return {
        "source": "updraft_job",
        "evidence_level": evidence,
        "identity": {
            "attempt_id": job.get("id")
            or (f"{job.get('stack')}#{job.get('job_id')}" if job.get("job_id") else None),
            "task_id": tags.get("task_id"),
            "benchmark_id": tags.get("benchmark_id"),
            "arm": tags.get("team") or tags.get("arm"),
            "trial": tags.get("trial"),
            "repository": job.get("repository"),
            "issue": job.get("issue"),
            "kind": job.get("kind"),
        },
        "starting_revision": ran.get("base_sha"),
        "task_fingerprint": ran.get("issue_fingerprint"),
        "task_fingerprint_kind": "issue" if ran.get("issue_fingerprint") else None,
        "outcome": {
            "status": job.get("status"),
            "outcome": job.get("outcome"),
            "updraft_outcome": job.get("updraft_outcome"),
            "outcome_class": outcome_class(job),
            "verification_passed": job.get("verification_passed"),
            "error": None,
        },
        "credited_step": (
            None
            if credited is None
            else {
                "index": credited_at,
                "source_id": credited.get("run_id"),
                "kind": credited.get("kind"),
                "agent": credited.get("agent"),
                "model": credited.get("model"),
                "effort": credited.get("effort"),
            }
        ),
        "steps": steps,
        "usage": job.get("telemetry"),
        "missing_fields": _missing(
            {
                "starting_revision": ran.get("base_sha"),
                "task_fingerprint": ran.get("issue_fingerprint"),
                "usage": job.get("telemetry"),
                "steps": steps or None,
                "credited_step": credited,
            },
            ("starting_revision", "task_fingerprint", "usage", "steps", "credited_step"),
        ),
    }


# --------------------------------------------------------------------------- #
# Selection by case, arm and trial
# --------------------------------------------------------------------------- #


def select_benchmark_attempt(
    jobs: list[dict[str, Any]],
    *,
    benchmark_id: str,
    case_id: str,
    arm: str,
    trial: int | None = None,
) -> dict[str, Any]:
    """The one job of a benchmark cell: case x arm x trial.

    Repeated trials are distinct attempts: with several trials and none named
    this refuses and lists them, rather than picking one silently. Two jobs
    claiming the same cell are ambiguous for the same reason.
    """
    matches = []
    for job in jobs:
        tags = job.get("tags") or {}
        if (
            tags.get("benchmark_id") == benchmark_id
            and tags.get("task_id") == case_id
            and (tags.get("team") or tags.get("arm")) == arm
        ):
            matches.append(job)
    if trial is not None:
        matches = [job for job in matches if (job.get("tags") or {}).get("trial") == trial]
    if not matches:
        raise TrajectoryError(
            f"No attempt of case {case_id!r} by arm {arm!r} in benchmark "
            f"{benchmark_id!r}" + (f", trial {trial}" if trial is not None else ""),
            detail={"benchmark_id": benchmark_id, "case_id": case_id, "arm": arm, "trial": trial},
            code="trajectory_attempt_not_found",
        )
    if len(matches) > 1:
        trials = sorted(
            {(job.get("tags") or {}).get("trial") for job in matches},
            key=lambda value: (value is None, value),
        )
        raise TrajectoryError(
            "Several attempts match; name a trial to pick one"
            if trial is None and len(trials) > 1
            else "Several jobs claim the same case, arm and trial",
            detail={"trials": trials, "attempt_ids": [job.get("id") for job in matches]},
            code="trajectory_attempt_ambiguous",
        )
    return matches[0]


# --------------------------------------------------------------------------- #
# The comparison
# --------------------------------------------------------------------------- #


def _check_access(
    side: str,
    record: Mapping[str, Any],
    *,
    viewer_user: str | None,
    viewer_tenants: frozenset[str] | None,
) -> None:
    config = record.get("config") or {}
    owner = config.get("user") if isinstance(config, Mapping) else None
    if viewer_user is not None and owner is not None and owner != viewer_user:
        raise TrajectoryAccessError(f"The {side} attempt is not available to you")
    tenant = record.get("tenant_id")
    if viewer_tenants and tenant is not None and str(tenant) not in viewer_tenants:
        raise TrajectoryAccessError(f"The {side} attempt is not available to you")
    if is_synthetic(record.get("stack")):
        raise TrajectoryAccessError(f"The {side} attempt is not available to you")


def compare_attempts(
    left: dict[str, Any],
    right: dict[str, Any],
    *,
    left_source: str,
    right_source: str,
    viewer_user: str | None = None,
    viewer_tenants: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Two attempts side by side, with what their pairing can and cannot claim.

    ``left_source``/``right_source`` are ``"native_run"`` or ``"updraft_job"``;
    each side is normalized by its own rules. Access is checked on both sides
    first, so a restricted attempt leaks neither its identity nor its steps.
    """
    _check_access("left", left, viewer_user=viewer_user, viewer_tenants=viewer_tenants)
    _check_access("right", right, viewer_user=viewer_user, viewer_tenants=viewer_tenants)
    normalize = {"native_run": normalize_native_run, "updraft_job": normalize_updraft_job}
    if left_source not in normalize or right_source not in normalize:
        raise TrajectoryError(
            "An attempt is a native run or an Updraft job",
            detail={"left_source": left_source, "right_source": right_source},
            code="trajectory_unknown_source",
        )
    attempts = [normalize[left_source](left), normalize[right_source](right)]
    a, b = attempts
    flags: list[dict[str, str]] = []

    def flag(code: str, severity: str, message: str) -> None:
        flags.append({"code": code, "severity": severity, "message": message})

    same_attempt = (
        a["source"] == b["source"]
        and a["identity"]["attempt_id"] is not None
        and a["identity"]["attempt_id"] == b["identity"]["attempt_id"]
    )
    if same_attempt:
        flag("same_attempt", "mismatch", "Both sides are the same attempt.")

    # Task identity: verified only when both sides name the same task the
    # same way (same case id, same repository issue, or same fingerprint).
    task_verified = False
    task_mismatch = False
    a_id, b_id = a["identity"], b["identity"]
    if a_id["task_id"] and b_id["task_id"]:
        task_verified = a_id["task_id"] == b_id["task_id"]
        task_mismatch = not task_verified
    elif a_id["repository"] and a_id["issue"] is not None and b_id["repository"]:
        task_verified = (a_id["repository"], a_id["issue"]) == (b_id["repository"], b_id["issue"])
        task_mismatch = not task_verified
    if (
        a["task_fingerprint"]
        and b["task_fingerprint"]
        and a["task_fingerprint_kind"] == b["task_fingerprint_kind"]
    ):
        if a["task_fingerprint"] == b["task_fingerprint"]:
            task_verified = True
        else:
            task_mismatch = True
            task_verified = False
    if task_mismatch:
        flag("different_task", "mismatch", "The attempts are not of the same task.")
    elif not task_verified:
        flag(
            "unverifiable_task",
            "unverifiable",
            "Nothing recorded proves both attempts were given the same task.",
        )

    # Starting revision matters whenever a job is involved; two native runs
    # have no revision to compare and are judged on their prompt instead.
    revision_verified = a["source"] == b["source"] == "native_run"
    if not revision_verified:
        if a["starting_revision"] and b["starting_revision"]:
            revision_verified = a["starting_revision"] == b["starting_revision"]
            if not revision_verified:
                flag(
                    "different_starting_revision",
                    "mismatch",
                    "The attempts started from different revisions.",
                )
        else:
            flag(
                "unverifiable_starting_revision",
                "unverifiable",
                "A starting revision is missing, so the attempts may not have "
                "started from the same code.",
            )

    if a["evidence_level"] != b["evidence_level"]:
        flag(
            "mixed_evidence_levels",
            "unverifiable",
            f"Evidence differs ({a['evidence_level']} vs {b['evidence_level']}): "
            "outcomes can be compared, step-by-step behaviour cannot.",
        )
    for side, attempt in (("left", a), ("right", b)):
        if attempt["outcome"]["outcome_class"] in ("unresolved", "not_attributable"):
            flag(
                "outcome_unresolved",
                "unverifiable",
                f"The {side} attempt's outcome is "
                f"{attempt['outcome']['outcome_class']}, not a verdict.",
            )

    decidable = (
        not same_attempt
        and task_verified
        and revision_verified
        and all(
            attempt["outcome"]["outcome_class"] in ("success", "failure") for attempt in attempts
        )
    )
    if decidable and a["evidence_level"] == b["evidence_level"] == "detailed":
        conclusion = "detailed"
    elif decidable:
        conclusion = "outcome_only"
    else:
        conclusion = "none"
    return {
        "attempts": attempts,
        "flags": flags,
        "paired_conclusion": {
            "level": conclusion,
            "allowed": conclusion != "none",
            "reasons": [entry["message"] for entry in flags if entry["severity"] != "info"],
        },
        # Effort, cost and recovery side by side (#124). Browser-attached traces
        # are not stored, so detail here comes from the attempts' own steps.
        "metrics": compare_metrics(a, b),
    }
