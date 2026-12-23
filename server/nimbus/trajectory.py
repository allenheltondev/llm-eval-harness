"""Normalize and compare two attempts (native runs or Updraft jobs).

``compare_attempts`` returns a JSON-able document that is also the export
format. Each side is normalized by its own source rules, mismatches are flagged,
and a paired conclusion is refused unless the evidence supports it.
"""

import hashlib
import re
from typing import Any

from nimbus.errors import AppError

NATIVE = "native_run"
UPDRAFT = "updraft_job"
REDACTED = "[redacted]"
_SECRET_KEYS = {"api_key", "authorization"}
_PASSWORD_RE = re.compile(r"(?i)(password\s*=\s*)[^\s&;,\"']+")
_SUCCESS = {"success", "succeeded", "passed", "resolved", "completed"}
_FAILURE = {"failure", "failed", "error", "errored"}
_STEP_FIELDS = (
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
_CREDIT_KINDS = ("implement", "revision")


class TrajectoryError(AppError):
    status_code = 400
    code = "trajectory_error"


def _restricted(side: str) -> TrajectoryError:
    return TrajectoryError(
        f"The {side} attempt is not available to you", code="trajectory_restricted"
    )


def redact(value: Any) -> Any:
    """Recursively redact secret keys and ``password=...`` strings."""
    if isinstance(value, dict):
        return {
            k: REDACTED if isinstance(k, str) and k.lower() in _SECRET_KEYS else redact(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if isinstance(value, str):
        return _PASSWORD_RE.sub(lambda m: m.group(1) + REDACTED, value)
    return value


def _check_access(raw: dict, source: str, side: str, viewer_user, viewer_tenants) -> None:
    if source == NATIVE:
        owner = (raw.get("config") or {}).get("user")
        if viewer_user is not None and owner != viewer_user:
            raise _restricted(side)
    elif viewer_tenants is not None and raw.get("tenant_id") not in set(viewer_tenants):
        raise _restricted(side)


def _missing(pairs: dict[str, Any]) -> list[str]:
    return [k for k, v in pairs.items() if v is None]


def _empty_to_none(v: Any) -> Any:
    return None if v == "" else v


def _outcome_class(status: Any, outcome: Any, verified: Any) -> str:
    s = str(status).lower() if status is not None else ""
    o = str(outcome).lower() if outcome is not None else ""
    if s in {"queued", "pending", "running", "in_progress", "cancelled", "canceled"}:
        return "unresolved"
    if o in _FAILURE or verified is False or (not o and s in _FAILURE):
        return "failure"
    if o in _SUCCESS or (not o and s in _SUCCESS):
        return "success" if verified is not False else "failure"
    if verified is True and not o:
        return "success"
    return "unresolved"


def _normalize_native(raw: dict) -> dict:
    cfg = raw.get("config") or {}
    transcript = raw.get("tool_transcript")
    calls = transcript if isinstance(transcript, list) else []
    steps = []
    for i, c in enumerate(calls):
        c = c if isinstance(c, dict) else {}
        step = {
            "index": i,
            "source_id": c.get("tool_use_id"),
            "name": c.get("name"),
            "input": redact(c.get("input")),
            "output": redact(c.get("output")),
            "duration_ms": c.get("duration_ms"),
            "error": redact(c.get("error")),
            "credited": False,
        }
        step["missing_fields"] = _missing(
            {k: c.get(k) for k in ("tool_use_id", "name", "input", "output", "duration_ms")}
        )
        steps.append(step)
    status = raw.get("status")
    cls = "success" if status == "completed" else "failure" if status == "error" else "unresolved"
    prompt = raw.get("user_prompt")
    fp = hashlib.sha256(prompt.encode()).hexdigest() if isinstance(prompt, str) and prompt else None
    metrics = raw.get("metrics")
    if steps:
        level = "detailed"
    elif metrics:
        level = "aggregate"
    else:
        level = "identity_only"
    identity = {
        "attempt_id": raw.get("id"),
        "task_id": _empty_to_none(cfg.get("case_id")),
        "benchmark_id": None,
        "arm": raw.get("model_id"),
        "trial": None,
        "repository": None,
        "issue": None,
        "kind": None,
    }
    return {
        "source": NATIVE,
        "evidence_level": level,
        "identity": identity,
        "starting_revision": None,
        "task_fingerprint": fp,
        "task_fingerprint_kind": "prompt",
        "outcome": {
            "status": status,
            "error": redact(raw.get("error")),
            "outcome_class": cls,
        },
        "credited_step": None,
        "steps": steps,
        "usage": redact(metrics),
        "missing_fields": _missing(
            {
                "attempt_id": identity["attempt_id"],
                "task_id": identity["task_id"],
                "arm": identity["arm"],
                "task_fingerprint": fp,
                "usage": metrics,
            }
        ),
    }


def _normalize_updraft(raw: dict) -> dict:
    tags = raw.get("tags") or {}
    ran = raw.get("ran") or {}
    raw_steps = raw.get("steps")
    raw_steps = raw_steps if isinstance(raw_steps, list) else []
    kind = raw.get("kind")
    steps = []
    for i, s in enumerate(raw_steps):
        s = s if isinstance(s, dict) else {}
        step = {"index": i, "source_id": s.get("run_id")}
        for f in _STEP_FIELDS:
            step[f] = redact(s.get(f))
        step["credited"] = False
        step["missing_fields"] = _missing(
            {k: s.get(k) for k in ("run_id", "kind", "agent", "model", "usage", "outcome")}
        )
        steps.append(step)
    credit_kinds = ("review",) if kind == "review" else _CREDIT_KINDS
    credited = None
    for st in steps:
        if st["kind"] in credit_kinds:
            st["credited"] = True
            credited = {
                k: st[k] for k in ("index", "source_id", "kind", "agent", "model", "effort")
            }
            break
    status, outcome, verified = (
        raw.get("status"),
        raw.get("outcome"),
        raw.get("verification_passed"),
    )
    telemetry = raw.get("telemetry")
    level = "step_summary" if steps else "aggregate" if telemetry else "identity_only"
    identity = {
        "attempt_id": raw.get("id") if raw.get("id") is not None else raw.get("job_id"),
        "task_id": _empty_to_none(tags.get("task_id")),
        "benchmark_id": tags.get("benchmark_id"),
        "arm": tags.get("arm") if tags.get("arm") is not None else tags.get("team"),
        "trial": tags.get("trial"),
        "repository": raw.get("repository"),
        "issue": raw.get("issue"),
        "kind": kind,
    }
    base_sha = _empty_to_none(ran.get("base_sha"))
    fp = _empty_to_none(ran.get("issue_fingerprint"))
    return {
        "source": UPDRAFT,
        "evidence_level": level,
        "identity": identity,
        "starting_revision": base_sha,
        "task_fingerprint": fp,
        "task_fingerprint_kind": "issue",
        "outcome": {
            "status": status,
            "outcome": outcome,
            "verification_passed": verified,
            "outcome_class": _outcome_class(status, outcome, verified),
        },
        "credited_step": credited,
        "steps": steps,
        "usage": redact(telemetry),
        "missing_fields": _missing(
            {
                "attempt_id": identity["attempt_id"],
                "task_id": identity["task_id"],
                "arm": identity["arm"],
                "trial": identity["trial"],
                "starting_revision": base_sha,
                "task_fingerprint": fp,
                "outcome": outcome,
                "verification_passed": verified,
                "usage": telemetry,
                "credited_step": credited,
            }
        ),
    }


def _flag(code: str, severity: str, message: str) -> dict:
    return {"code": code, "severity": severity, "message": message}


def _task_check(a: dict, b: dict) -> tuple[bool, bool]:
    """Return (verified, different)."""
    ia, ib = a["identity"], b["identity"]
    different = bool(ia["task_id"] and ib["task_id"] and ia["task_id"] != ib["task_id"])
    same_kind = (
        a["task_fingerprint"]
        and b["task_fingerprint"]
        and a["task_fingerprint_kind"] == b["task_fingerprint_kind"]
    )
    if same_kind and a["task_fingerprint"] != b["task_fingerprint"]:
        different = True
    verified = bool(
        (ia["task_id"] and ia["task_id"] == ib["task_id"])
        or (
            ia["repository"]
            and ia["issue"] is not None
            and ia["repository"] == ib["repository"]
            and ia["issue"] == ib["issue"]
        )
        or (same_kind and a["task_fingerprint"] == b["task_fingerprint"])
    )
    return verified and not different, different


def compare_attempts(
    left,
    right,
    *,
    left_source: str,
    right_source: str,
    viewer_user: str | None = None,
    viewer_tenants=None,
) -> dict:
    for src in (left_source, right_source):
        if src not in (NATIVE, UPDRAFT):
            raise TrajectoryError("Unknown attempt source", code="trajectory_unknown_source")
    left, right = left or {}, right or {}
    _check_access(left, left_source, "left", viewer_user, viewer_tenants)
    _check_access(right, right_source, "right", viewer_user, viewer_tenants)
    a = (_normalize_native if left_source == NATIVE else _normalize_updraft)(left)
    b = (_normalize_native if right_source == NATIVE else _normalize_updraft)(right)

    flags: list[dict] = []
    reasons: list[str] = []
    same = bool(
        a["source"] == b["source"]
        and a["identity"]["attempt_id"] is not None
        and a["identity"]["attempt_id"] == b["identity"]["attempt_id"]
    )
    if same:
        flags.append(_flag("same_attempt", "error", "Both sides are the same attempt"))
        reasons.append("Both sides are the same attempt.")

    task_ok, task_diff = _task_check(a, b)
    if task_diff:
        flags.append(_flag("different_task", "error", "The attempts are for different tasks"))
        reasons.append("The attempts are for different tasks.")
    elif not task_ok:
        flags.append(
            _flag(
                "unverifiable_task", "warning", "The attempts cannot be verified as the same task"
            )
        )
        reasons.append("The attempts cannot be verified as the same task.")

    rev_ok = True
    if UPDRAFT in (a["source"], b["source"]):
        ra, rb = a["starting_revision"], b["starting_revision"]
        if not ra or not rb:
            rev_ok = False
            flags.append(
                _flag(
                    "unverifiable_starting_revision",
                    "warning",
                    "A starting revision is missing; same-code start cannot be verified",
                )
            )
            reasons.append("A starting revision is missing.")
        elif ra != rb:
            rev_ok = False
            flags.append(
                _flag(
                    "different_starting_revision",
                    "error",
                    "The attempts started from different revisions",
                )
            )
            reasons.append("The attempts started from different revisions.")

    if a["evidence_level"] != b["evidence_level"]:
        flags.append(
            _flag(
                "mixed_evidence_levels",
                "warning",
                "Evidence levels differ; no winner, cost or speed conclusions",
            )
        )
    classes = [a["outcome"]["outcome_class"], b["outcome"]["outcome_class"]]
    if "unresolved" in classes:
        flags.append(
            _flag("outcome_unresolved", "warning", "At least one attempt has no resolved outcome")
        )
        reasons.append("At least one outcome is unresolved.")

    allowed = not same and task_ok and rev_ok and "unresolved" not in classes
    if allowed:
        level = (
            "detailed"
            if a["evidence_level"] == b["evidence_level"] == "detailed"
            else "outcome_only"
        )
        if level == "outcome_only":
            reasons.append("Only outcomes are comparable; evidence is not detailed on both sides.")
        else:
            reasons.append("Both attempts have detailed evidence for the same verified task.")
    else:
        level = "none"
    conclusion = {"level": level, "allowed": allowed, "reasons": reasons}
    return redact({"attempts": [a, b], "flags": flags, "paired_conclusion": conclusion})
