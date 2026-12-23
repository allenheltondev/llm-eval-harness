"""Compare two attempts (native recorded runs or Updraft jobs) on the evidence they carry.

``compare_attempts`` returns the JSON export document itself: normalized attempts, flags
and a paired conclusion that is refused (``level="none"``) whenever the inputs cannot
support a like-for-like comparison.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

from nimbus.errors import AppError

SOURCES = ("native_run", "updraft_job")
REDACTED = "[redacted]"
_SECRET_KEYS = {"api_key", "authorization"}
_PASSWORD = re.compile(r"""(password\s*=\s*)("[^"]*"|'[^']*'|[^\s&;,]+)""", re.IGNORECASE)
_STEP_FIELDS = ("kind", "agent", "adapter", "model", "effort", "model_source", "run_id", "usage",
                "outcome", "verification_passed", "publication", "review")


class TrajectoryError(AppError):
    status_code = 400
    code = "trajectory_error"


def redact(value: Any) -> Any:
    """Copy of ``value`` with secrets replaced by a marker."""
    if isinstance(value, Mapping):
        return {
            k: REDACTED if isinstance(k, str) and k.lower() in _SECRET_KEYS else redact(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if isinstance(value, str):
        return _PASSWORD.sub(lambda m: m.group(1) + REDACTED, value)
    return value


def _restricted(side: str) -> TrajectoryError:
    return TrajectoryError(
        f"The {side} attempt is not available to you", code="trajectory_restricted"
    )


def _check_access(record: Any, source: str, side: str, viewer_user, viewer_tenants) -> None:
    if source not in SOURCES:
        raise TrajectoryError(
            f"Unknown attempt source {source!r}", code="trajectory_unknown_source"
        )
    if not isinstance(record, Mapping):
        raise TrajectoryError(f"The {side} attempt is malformed", code="trajectory_invalid")
    if source == "native_run":
        owner = (record.get("config") or {}).get("user")
        if viewer_user is not None and owner != viewer_user:
            raise _restricted(side)
    elif viewer_tenants is not None and record.get("tenant_id") not in set(viewer_tenants):
        raise _restricted(side)


def _fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _missing(pairs: dict[str, Any]) -> list[str]:
    return [k for k, v in pairs.items() if v is None]


def _native(rec: Mapping[str, Any]) -> dict[str, Any]:
    cfg = rec.get("config") or {}
    calls = rec.get("tool_transcript")
    metrics = rec.get("metrics")
    status = rec.get("status")
    steps = []
    for call in calls or []:
        call = call if isinstance(call, Mapping) else {}
        step = {
            "index": len(steps),
            "source_id": call.get("tool_use_id"),
            "kind": "tool_call",
            "name": call.get("name"),
            "input": redact(call.get("input")),
            "output": redact(call.get("output")),
            "duration_ms": call.get("duration_ms"),
            "error": redact(call.get("error")),
            "credited": False,
        }
        step["missing_fields"] = _missing(
            {k: step[k] for k in ("source_id", "name", "input", "output", "duration_ms")}
        )
        steps.append(step)
    sp, up = rec.get("system_prompt"), rec.get("user_prompt")
    fp = None
    if sp is not None or up is not None:
        fp = _fingerprint(json.dumps([redact(sp), redact(up)]))
    outcome_class = (
        "success" if status == "completed" else "failure" if status == "error" else "unresolved"
    )
    level = (
        "detailed" if calls else "aggregate" if metrics else "identity_only"
    )
    attempt = {
        "source": "native_run",
        "evidence_level": level,
        "identity": {
            "attempt_id": rec.get("id"),
            "task_id": cfg.get("case_id"),
            "benchmark_id": None,
            "arm": rec.get("model_id"),
            "trial": None,
            "repository": None,
            "issue": None,
            "kind": None,
        },
        "starting_revision": None,
        "task_fingerprint": fp,
        "task_fingerprint_kind": "prompt",
        "outcome": {
            "status": status,
            "outcome": None,
            "verification_passed": None,
            "outcome_class": outcome_class,
            "error": redact(rec.get("error")),
        },
        "credited_step": None,
        "steps": steps,
        "usage": redact(metrics),
    }
    attempt["missing_fields"] = _missing(
        {
            "task_id": cfg.get("case_id"),
            "arm": rec.get("model_id"),
            "trial": None,
            "starting_revision": None,
            "task_fingerprint": fp,
            "usage": metrics,
            "steps": calls,
        }
    )
    return attempt


def _updraft_class(rec: Mapping[str, Any]) -> str:
    outcome, status = rec.get("outcome"), rec.get("status")
    if outcome in ("success", "failure"):
        return outcome
    if outcome is None:
        if status in ("succeeded", "completed", "success"):
            return "success"
        if status in ("failed", "error", "failure"):
            return "failure"
    return "unresolved"


def _updraft(rec: Mapping[str, Any]) -> dict[str, Any]:
    tags = rec.get("tags") or {}
    ran = rec.get("ran") or {}
    raw_steps = rec.get("steps")
    steps = []
    for raw in raw_steps or []:
        raw = raw if isinstance(raw, Mapping) else {}
        step = {"index": len(steps), "source_id": raw.get("run_id")}
        for f in _STEP_FIELDS:
            step[f] = redact(raw.get(f))
        step["credited"] = False
        step["missing_fields"] = _missing(
            {k: step[k] for k in ("kind", "agent", "model", "effort", "run_id")}
        )
        steps.append(step)
    kind = rec.get("kind")
    wanted = ("review",) if kind == "review" else ("implement", "revision")
    credited = None
    for step in steps:
        if step["kind"] in wanted:
            step["credited"] = True
            credited = {
                "index": step["index"],
                "source_id": step["source_id"],
                "kind": step["kind"],
                "agent": step["agent"],
                "model": step["model"],
                "effort": step["effort"],
            }
            break
    telemetry = rec.get("telemetry")
    level = "step_summary" if steps else "aggregate" if telemetry else "identity_only"
    task_id = tags.get("task_id")
    arm = tags.get("team", tags.get("arm"))
    if tags.get("arm") is not None and tags.get("team") is not None:
        arm = tags["arm"]
    fp = ran.get("issue_fingerprint")
    base = ran.get("base_sha")
    attempt = {
        "source": "updraft_job",
        "evidence_level": level,
        "identity": {
            "attempt_id": rec.get("id"),
            "task_id": task_id,
            "benchmark_id": tags.get("benchmark_id"),
            "arm": arm,
            "trial": tags.get("trial"),
            "repository": rec.get("repository"),
            "issue": rec.get("issue"),
            "kind": kind,
        },
        "starting_revision": base,
        "task_fingerprint": fp,
        "task_fingerprint_kind": "issue",
        "outcome": {
            "status": rec.get("status"),
            "outcome": rec.get("outcome"),
            "verification_passed": rec.get("verification_passed"),
            "outcome_class": _updraft_class(rec),
        },
        "credited_step": credited,
        "steps": steps,
        "usage": redact(telemetry),
    }
    attempt["missing_fields"] = _missing(
        {
            "task_id": task_id,
            "arm": arm,
            "trial": tags.get("trial"),
            "starting_revision": base,
            "task_fingerprint": fp,
            "usage": telemetry,
            "steps": raw_steps,
            "credited_step": credited,
        }
    )
    return attempt


def _flag(code: str, severity: str, message: str) -> dict[str, str]:
    return {"code": code, "severity": severity, "message": message}


def _present(v: Any) -> bool:
    return v is not None and v != ""


def _task_state(a: dict, b: dict) -> str:
    ia, ib = a["identity"], b["identity"]
    if _present(ia["task_id"]) and _present(ib["task_id"]):
        if ia["task_id"] != ib["task_id"]:
            return "different"
        return "same"
    if all(_present(i[k]) for i in (ia, ib) for k in ("repository", "issue")):
        if (ia["repository"], ia["issue"]) == (ib["repository"], ib["issue"]):
            return "same"
        return "different"
    if (
        _present(a["task_fingerprint"])
        and _present(b["task_fingerprint"])
        and a["task_fingerprint_kind"] == b["task_fingerprint_kind"]
    ):
        return "same" if a["task_fingerprint"] == b["task_fingerprint"] else "different"
    return "unverified"


def compare_attempts(
    left, right, *, left_source: str, right_source: str,
    viewer_user: str | None = None, viewer_tenants=None,
) -> dict:
    for rec, src, side in ((left, left_source, "left"), (right, right_source, "right")):
        _check_access(rec, src, side, viewer_user, viewer_tenants)
    norm = {"native_run": _native, "updraft_job": _updraft}
    a = norm[left_source](copy.deepcopy(left))
    b = norm[right_source](copy.deepcopy(right))

    flags: list[dict[str, str]] = []
    reasons: list[str] = []
    ida, idb = a["identity"]["attempt_id"], b["identity"]["attempt_id"]
    same_attempt = left_source == right_source and _present(ida) and ida == idb
    if same_attempt:
        flags.append(_flag("same_attempt", "error", "Both sides are the same attempt"))
        reasons.append("Both sides are the same attempt.")

    task = _task_state(a, b)
    if task == "different":
        flags.append(_flag("different_task", "error", "The attempts are for different tasks"))
        reasons.append("The attempts are for different tasks.")
    elif task == "unverified":
        flags.append(
            _flag("unverifiable_task", "warning", "The attempts cannot be verified as the same task")
        )
        reasons.append("The attempts cannot be verified as the same task.")

    rev_ok = True
    if "updraft_job" in (left_source, right_source):
        ra, rb = a["starting_revision"], b["starting_revision"]
        if not _present(ra) or not _present(rb):
            rev_ok = False
            flags.append(
                _flag("unverifiable_starting_revision", "warning",
                      "A starting revision is missing, so the revisions cannot be compared")
            )
            reasons.append("A starting revision is missing.")
        elif ra != rb:
            rev_ok = False
            flags.append(
                _flag("different_starting_revision", "error",
                      "The attempts started from different revisions")
            )
            reasons.append("The attempts started from different revisions.")

    if a["evidence_level"] != b["evidence_level"]:
        flags.append(
            _flag("mixed_evidence_levels", "warning",
                  "The attempts carry different evidence levels; no winner, cost or speed "
                  "conclusion is supported")
        )
    classes = (a["outcome"]["outcome_class"], b["outcome"]["outcome_class"])
    if any(c not in ("success", "failure") for c in classes):
        flags.append(_flag("outcome_unresolved", "warning", "An attempt has no resolved outcome"))
        reasons.append("An attempt has no resolved outcome.")

    allowed = not reasons
    if allowed:
        detailed = a["evidence_level"] == b["evidence_level"] == "detailed"
        conclusion = {"level": "detailed" if detailed else "outcome_only", "allowed": True,
                      "reasons": []}
        if not detailed:
            conclusion["reasons"] = ["Only outcomes can be compared; evidence is not detailed "
                                     "on both sides."]
    else:
        conclusion = {"level": "none", "allowed": False, "reasons": reasons}
    return {"attempts": [a, b], "flags": flags, "paired_conclusion": conclusion}
