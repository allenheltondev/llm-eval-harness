"""Compare two attempts (native recorded runs or Updraft jobs) on the evidence each has.

Pure functions: no reads, no model calls. Each side is normalized by its own source's
rules, access is checked on both sides first, and mismatched or unverifiable inputs
are flagged so a paired conclusion is refused rather than misleading. The returned
document is JSON-able and is itself the JSON export.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

from nimbus.errors import AppError

NATIVE = "native_run"
UPDRAFT = "updraft_job"
SOURCES = (NATIVE, UPDRAFT)

REDACTED = "[redacted]"
_SECRET_KEYS = {"api_key", "authorization"}
_PASSWORD = re.compile(r"(password\s*=\s*)[^\s&;,\"']+", re.IGNORECASE)

_CREDITED_KINDS = ("implement", "revision")
_FAILURE_OUTCOMES = {"failed", "timed_out"}
_SUCCESS_OUTCOMES = {"succeeded", "success", "completed"}


class TrajectoryError(AppError):
    status_code = 400
    code = "trajectory_error"


class TrajectoryRestricted(TrajectoryError):
    status_code = 403
    code = "trajectory_restricted"


class TrajectoryUnknownSource(TrajectoryError):
    status_code = 400
    code = "trajectory_unknown_source"


# --------------------------------------------------------------------------- #
# Redaction
# --------------------------------------------------------------------------- #


def _redact(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(k): REDACTED if str(k).lower() in _SECRET_KEYS else _redact(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact(v) for v in value]
    if isinstance(value, str):
        return _PASSWORD.sub(lambda m: m.group(1) + REDACTED, value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _redact(str(value))


def _missing(pairs: list[tuple[str, Any]]) -> list[str]:
    return [name for name, value in pairs if value is None]


# --------------------------------------------------------------------------- #
# Access
# --------------------------------------------------------------------------- #


def _check_access(
    side: str, source: str, data: Mapping[str, Any], viewer_user: str | None, viewer_tenants: Any
) -> None:
    denied = False
    if source == NATIVE:
        config = data.get("config")
        owner = config.get("user") if isinstance(config, Mapping) else None
        denied = viewer_user is not None and owner != viewer_user
    elif viewer_tenants is not None:
        denied = data.get("tenant_id") not in set(viewer_tenants)
    if denied:
        raise TrajectoryRestricted(f"The {side} attempt is not available to you")


# --------------------------------------------------------------------------- #
# Normalization
# --------------------------------------------------------------------------- #


def _native_steps(transcript: Any) -> list[dict[str, Any]]:
    steps = []
    for index, call in enumerate(transcript if isinstance(transcript, list) else []):
        call = call if isinstance(call, Mapping) else {}
        step = {
            "index": index,
            "source_id": call.get("tool_use_id"),
            "name": call.get("name"),
            "input": _redact(call.get("input")),
            "output": _redact(call.get("output")),
            "duration_ms": call.get("duration_ms"),
            "error": _redact(call.get("error")),
            "credited": False,
        }
        step["missing_fields"] = _missing(
            [(k, step[k]) for k in ("source_id", "name", "input", "output", "duration_ms")]
        )
        steps.append(step)
    return steps


def _native(data: Mapping[str, Any]) -> dict[str, Any]:
    config = data.get("config") if isinstance(data.get("config"), Mapping) else {}
    transcript = data.get("tool_transcript")
    metrics = data.get("metrics")
    status = data.get("status")
    prompts = (data.get("system_prompt"), data.get("user_prompt"))
    fingerprint = (
        hashlib.sha256("\0".join(p or "" for p in prompts).encode()).hexdigest()
        if any(prompts)
        else None
    )
    if isinstance(transcript, list):
        level = "detailed"
    elif metrics:
        level = "aggregate"
    else:
        level = "identity_only"
    outcome_class = (
        "success" if status == "completed" else "failure" if status == "error" else "unresolved"
    )
    identity = {
        "attempt_id": data.get("id"),
        "task_id": config.get("case_id"),
        "benchmark_id": None,
        "arm": data.get("model_id"),
        "trial": None,
        "repository": None,
        "issue": None,
        "kind": None,
    }
    return _finish(
        NATIVE,
        level,
        identity,
        None,
        fingerprint,
        "prompt",
        {"status": status, "error": _redact(data.get("error")), "outcome_class": outcome_class},
        None,
        _native_steps(transcript),
        _redact(metrics) if metrics else None,
    )


def _updraft_class(job: Mapping[str, Any]) -> str:
    outcome = job.get("outcome")
    verified = job.get("verification_passed")
    if outcome in _FAILURE_OUTCOMES or verified is False:
        return "failure"
    if outcome in _SUCCESS_OUTCOMES and verified is True:
        return "success"
    if outcome is None and job.get("status") in _FAILURE_OUTCOMES:
        return "failure"
    return "unresolved"


def _updraft_steps(raw: Any, job_kind: Any) -> tuple[list[dict[str, Any]], dict | None]:
    steps = []
    for index, item in enumerate(raw if isinstance(raw, list) else []):
        item = item if isinstance(item, Mapping) else {}
        step: dict[str, Any] = {"index": index, "source_id": item.get("run_id")}
        for key in ("kind", "agent", "adapter", "model", "effort", "model_source"):
            step[key] = item.get(key)
        for key in ("usage", "outcome", "verification_passed", "publication", "review"):
            step[key] = _redact(item.get(key))
        step["credited"] = False
        step["missing_fields"] = _missing(
            [
                (k, step[k])
                for k in ("source_id", "kind", "agent", "model", "effort", "usage", "outcome")
            ]
        )
        steps.append(step)
    wanted = ("review",) if job_kind == "review" else _CREDITED_KINDS
    credited = next((s for s in steps if s["kind"] in wanted), None)
    summary = None
    if credited is not None:
        credited["credited"] = True
        summary = {
            k: credited[k] for k in ("index", "source_id", "kind", "agent", "model", "effort")
        }
    return steps, summary


def _updraft(data: Mapping[str, Any]) -> dict[str, Any]:
    tags = data.get("tags") if isinstance(data.get("tags"), Mapping) else {}
    ran = data.get("ran") if isinstance(data.get("ran"), Mapping) else {}
    steps, credited = _updraft_steps(data.get("steps"), data.get("kind"))
    telemetry = data.get("telemetry")
    level = "step_summary" if steps else "aggregate" if telemetry else "identity_only"
    identity = {
        "attempt_id": data.get("id"),
        "task_id": tags.get("task_id"),
        "benchmark_id": tags.get("benchmark_id"),
        "arm": tags.get("team") if tags.get("team") is not None else tags.get("arm"),
        "trial": tags.get("trial"),
        "repository": data.get("repository"),
        "issue": data.get("issue"),
        "kind": data.get("kind"),
    }
    return _finish(
        UPDRAFT,
        level,
        identity,
        ran.get("base_sha"),
        ran.get("issue_fingerprint"),
        "issue",
        {
            "status": data.get("status"),
            "outcome": data.get("outcome"),
            "verification_passed": data.get("verification_passed"),
            "outcome_class": _updraft_class(data),
        },
        credited,
        steps,
        _redact(telemetry) if telemetry else None,
    )


def _finish(
    source, level, identity, revision, fingerprint, fp_kind, outcome, credited, steps, usage
) -> dict[str, Any]:
    attempt = {
        "source": source,
        "evidence_level": level,
        "identity": _redact(identity),
        "starting_revision": revision,
        "task_fingerprint": fingerprint,
        "task_fingerprint_kind": fp_kind,
        "outcome": outcome,
        "credited_step": credited,
        "steps": steps,
        "usage": usage,
    }
    missing = [f"identity.{k}" for k, v in attempt["identity"].items() if v is None]
    missing += _missing(
        [
            ("starting_revision", revision),
            ("task_fingerprint", fingerprint),
            ("usage", usage),
            ("credited_step", credited),
        ]
    )
    attempt["missing_fields"] = missing
    return attempt


# --------------------------------------------------------------------------- #
# Comparison
# --------------------------------------------------------------------------- #


def _flag(code: str, severity: str, message: str) -> dict[str, str]:
    return {"code": code, "severity": severity, "message": message}


def _filled(value: Any) -> bool:
    return value is not None and value != ""


def _task_flag(left: dict[str, Any], right: dict[str, Any]) -> dict[str, str] | None:
    li, ri = left["identity"], right["identity"]
    verified = False
    if _filled(li["task_id"]) and _filled(ri["task_id"]):
        if li["task_id"] != ri["task_id"]:
            return _flag("different_task", "error", "The attempts have different task ids.")
        verified = True
    if (
        left["task_fingerprint_kind"] == right["task_fingerprint_kind"]
        and _filled(left["task_fingerprint"])
        and _filled(right["task_fingerprint"])
    ):
        if left["task_fingerprint"] != right["task_fingerprint"]:
            return _flag(
                "different_task",
                "error",
                f"The {left['task_fingerprint_kind']} fingerprints differ.",
            )
        verified = True
    pairs = (li["repository"], li["issue"], ri["repository"], ri["issue"])
    if all(_filled(x) for x in pairs) and pairs[:2] == pairs[2:]:
        verified = True
    if verified:
        return None
    return _flag(
        "unverifiable_task", "error", "Nothing shows that both attempts were given the same task."
    )


def _revision_flag(left: dict[str, Any], right: dict[str, Any]) -> dict[str, str] | None:
    if NATIVE == left["source"] == right["source"]:
        return None
    a, b = left["starting_revision"], right["starting_revision"]
    if not _filled(a) or not _filled(b):
        return _flag(
            "unverifiable_starting_revision",
            "error",
            "A starting revision is missing, so the attempts may have started from different code.",
        )
    if a != b:
        return _flag(
            "different_starting_revision", "error", "The attempts started from different revisions."
        )
    return None


def _conclusion(left, right, flags) -> dict[str, Any]:
    codes = {f["code"] for f in flags}
    reasons = []
    if "same_attempt" in codes:
        reasons.append("Both sides are the same attempt.")
    for code, text in (
        ("different_task", "The attempts are for different tasks."),
        ("unverifiable_task", "The attempts cannot be verified as the same task."),
        ("different_starting_revision", "The attempts started from different revisions."),
        ("unverifiable_starting_revision", "The starting revisions cannot be verified."),
    ):
        if code in codes:
            reasons.append(text)
    for side, att in (("left", left), ("right", right)):
        if att["outcome"]["outcome_class"] not in ("success", "failure"):
            reasons.append(f"The {side} attempt has no resolved success or failure outcome.")
    if reasons:
        return {"level": "none", "allowed": False, "reasons": reasons}
    if left["evidence_level"] == right["evidence_level"] == "detailed":
        return {
            "level": "detailed",
            "allowed": True,
            "reasons": ["Both attempts have detailed evidence for the same task and revision."],
        }
    return {
        "level": "outcome_only",
        "allowed": True,
        "reasons": [
            "Only outcomes can be compared. Evidence levels are not both detailed, so no "
            "winner, cost or speed conclusion is supported."
        ],
    }


def compare_attempts(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    *,
    left_source: str,
    right_source: str,
    viewer_user: str | None = None,
    viewer_tenants: Any = None,
) -> dict[str, Any]:
    """Normalize two attempts and report what can honestly be concluded from them."""
    for source in (left_source, right_source):
        if source not in SOURCES:
            raise TrajectoryUnknownSource(f"Unknown attempt source: {source!r}")
    sides = (("left", left, left_source), ("right", right, right_source))
    for side, data, source in sides:
        _check_access(side, source, data or {}, viewer_user, viewer_tenants)
    attempts = [
        (_native if source == NATIVE else _updraft)(data or {}) for _, data, source in sides
    ]
    a, b = attempts

    flags = []
    same_id = _filled(a["identity"]["attempt_id"]) and (
        a["identity"]["attempt_id"] == b["identity"]["attempt_id"]
    )
    if a["source"] == b["source"] and same_id:
        flags.append(_flag("same_attempt", "error", "Both sides are the same attempt."))
    for flag in (_task_flag(a, b), _revision_flag(a, b)):
        if flag:
            flags.append(flag)
    if a["evidence_level"] != b["evidence_level"]:
        flags.append(
            _flag(
                "mixed_evidence_levels",
                "warning",
                "The attempts have different evidence levels, so winner, cost and speed "
                "conclusions are not supported.",
            )
        )
    if any(x["outcome"]["outcome_class"] == "unresolved" for x in attempts):
        flags.append(_flag("outcome_unresolved", "warning", "An attempt has no resolved outcome."))
    result = {"attempts": attempts, "flags": flags, "paired_conclusion": _conclusion(a, b, flags)}
    return json.loads(json.dumps(result))
