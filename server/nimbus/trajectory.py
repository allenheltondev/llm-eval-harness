"""Normalize and compare two recorded attempts (native runs or Updraft jobs).

``compare_attempts`` is pure: it reads two attempt documents, checks the viewer's
access to each, normalizes each by its own source rules, and returns a JSON-able
document that doubles as the export. It never invents missing data and refuses a
paired conclusion when the inputs cannot be shown to be comparable.
"""

import hashlib
import re
from typing import Any

from nimbus.errors import AppError

NATIVE = "native_run"
UPDRAFT = "updraft_job"

_REDACTED = "[redacted]"
_SECRET_KEYS = {"api_key", "authorization"}
_PASSWORD_RE = re.compile(r"(?i)(password\s*=\s*)[^\s&;,\"']+")

_SUCCESS = {"success", "succeeded", "passed", "completed", "complete", "merged", "resolved"}
_FAILURE = {"failure", "failed", "fail", "error", "errored", "timeout", "timed_out", "cancelled"}

_STEP_FIELDS = (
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


class TrajectoryError(AppError):
    status_code = 400
    code = "trajectory_error"


def _err(code: str, message: str, status: int) -> TrajectoryError:
    exc = TrajectoryError(message, code=code)
    exc.status_code = status
    return exc


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: (_REDACTED if isinstance(k, str) and k.lower() in _SECRET_KEYS else _redact(v))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact(v) for v in value]
    if isinstance(value, str):
        return _PASSWORD_RE.sub(r"\1" + _REDACTED, value)
    return value


def _check_access(side: str, source: str, doc: dict, viewer_user, viewer_tenants) -> None:
    denied = False
    if source == NATIVE:
        owner = (doc.get("config") or {}).get("user")
        denied = viewer_user is not None and owner != viewer_user
    elif viewer_tenants is not None:
        denied = doc.get("tenant_id") not in set(viewer_tenants)
    if denied:
        raise _err("trajectory_restricted", f"The {side} attempt is not available to you", 403)


def _class_from(*values: Any) -> str:
    for v in values:
        if isinstance(v, str):
            s = v.strip().lower()
            if s in _SUCCESS:
                return "success"
            if s in _FAILURE:
                return "failure"
    return "unresolved"


def _missing(d: dict, names) -> list[str]:
    return [n for n in names if d.get(n) is None]


def _native(doc: dict) -> dict:
    cfg = doc.get("config") or {}
    transcript = doc.get("tool_transcript")
    metrics = doc.get("metrics")
    status = doc.get("status")
    steps = []
    for i, call in enumerate(transcript or []):
        call = call or {}
        step = {
            "index": i,
            "source_id": call.get("tool_use_id"),
            "name": call.get("name"),
            "input": _redact(call.get("input")),
            "output": _redact(call.get("output")),
            "duration_ms": call.get("duration_ms"),
            "error": _redact(call.get("error")),
            "credited": False,
        }
        # A null error is a clean call, not a missing field.
        step["missing_fields"] = _missing(
            step, ("source_id", "name", "input", "output", "duration_ms")
        )
        steps.append(step)
    prompts = [doc.get("system_prompt"), doc.get("user_prompt")]
    fingerprint = None
    if any(prompts):
        fingerprint = hashlib.sha256("\x1f".join(p or "" for p in prompts).encode()).hexdigest()
    if steps:
        level = "detailed"
    elif metrics:
        level = "aggregate"
    else:
        level = "identity_only"
    err = _redact(doc.get("error"))
    out = {
        "source": NATIVE,
        "evidence_level": level,
        "identity": {
            "attempt_id": doc.get("id"),
            "task_id": cfg.get("case_id"),
            "benchmark_id": None,
            "arm": doc.get("model_id"),
            "trial": None,
            "repository": None,
            "issue": None,
            "kind": None,
        },
        "starting_revision": None,
        "task_fingerprint": fingerprint,
        "task_fingerprint_kind": "prompt",
        "outcome": {
            "status": status,
            "outcome_class": "success"
            if status == "completed"
            else "failure"
            if status == "error"
            else "unresolved",
            "error": err,
        },
        "credited_step": None,
        "steps": steps,
        "usage": _redact(metrics) if metrics else None,
    }
    return _finish(out, ("starting_revision", "task_fingerprint", "usage"))


def _updraft(doc: dict) -> dict:
    tags = doc.get("tags") or {}
    ran = doc.get("ran") or {}
    kind = doc.get("kind")
    raw_steps = doc.get("steps") or []
    steps = []
    for i, raw in enumerate(raw_steps):
        raw = raw or {}
        step: dict[str, Any] = {"index": i, "source_id": raw.get("run_id")}
        for f in _STEP_FIELDS:
            if f != "run_id":
                step[f] = _redact(raw.get(f))
        step["credited"] = False
        step["missing_fields"] = _missing(
            step,
            (
                "source_id",
                "kind",
                "agent",
                "adapter",
                "model",
                "effort",
                "model_source",
                "usage",
                "outcome",
            ),
        )
        steps.append(step)
    wanted = {"review"} if kind == "review" else {"implement", "revision"}
    credited = None
    for s in steps:
        if s["kind"] in wanted:
            s["credited"] = True
            credited = {k: s[k] for k in ("index", "source_id", "kind", "agent", "model", "effort")}
            break
    telemetry = doc.get("telemetry")
    level = "step_summary" if steps else "aggregate" if telemetry else "identity_only"
    out = {
        "source": UPDRAFT,
        "evidence_level": level,
        "identity": {
            "attempt_id": doc.get("id"),
            "task_id": tags.get("task_id"),
            "benchmark_id": tags.get("benchmark_id"),
            "arm": tags.get("arm") if tags.get("arm") is not None else tags.get("team"),
            "trial": tags.get("trial"),
            "repository": doc.get("repository"),
            "issue": doc.get("issue"),
            "kind": kind,
        },
        "starting_revision": ran.get("base_sha"),
        "task_fingerprint": ran.get("issue_fingerprint"),
        "task_fingerprint_kind": "issue",
        "outcome": {
            "status": doc.get("status"),
            "outcome": doc.get("outcome"),
            "verification_passed": doc.get("verification_passed"),
            "outcome_class": _class_from(doc.get("outcome"), doc.get("status")),
        },
        "credited_step": credited,
        "steps": steps,
        "usage": _redact(telemetry) if telemetry else None,
    }
    return _finish(out, ("starting_revision", "task_fingerprint", "usage", "credited_step"))


def _finish(out: dict, top: tuple) -> dict:
    missing = [f"identity.{k}" for k, v in out["identity"].items() if v is None]
    missing += [f for f in top if out[f] is None]
    missing += [f"outcome.{k}" for k, v in out["outcome"].items() if v is None and k != "error"]
    if not out["steps"]:
        missing.append("steps")
    out["missing_fields"] = missing
    return out


def _flag(code: str, severity: str, message: str) -> dict:
    return {"code": code, "severity": severity, "message": message}


def _ne(v: Any) -> bool:
    return v is not None and v != ""


def compare_attempts(
    left,
    right,
    *,
    left_source: str,
    right_source: str,
    viewer_user: str | None = None,
    viewer_tenants=None,
) -> dict:
    for side, src in (("left", left_source), ("right", right_source)):
        if src not in (NATIVE, UPDRAFT):
            raise _err("trajectory_unknown_source", f"Unknown source for the {side} attempt", 400)
    left = left or {}
    right = right or {}
    _check_access("left", left_source, left, viewer_user, viewer_tenants)
    _check_access("right", right_source, right, viewer_user, viewer_tenants)
    a = (_native if left_source == NATIVE else _updraft)(left)
    b = (_native if right_source == NATIVE else _updraft)(right)

    flags: list[dict] = []
    ia, ib = a["identity"], b["identity"]
    same = (
        left_source == right_source
        and _ne(ia["attempt_id"])
        and ia["attempt_id"] == ib["attempt_id"]
    )
    if same:
        flags.append(_flag("same_attempt", "error", "Both sides are the same attempt"))

    different = (_ne(ia["task_id"]) and _ne(ib["task_id"]) and ia["task_id"] != ib["task_id"]) or (
        a["task_fingerprint_kind"] == b["task_fingerprint_kind"]
        and _ne(a["task_fingerprint"])
        and _ne(b["task_fingerprint"])
        and a["task_fingerprint"] != b["task_fingerprint"]
    )
    verified = (
        (_ne(ia["task_id"]) and ia["task_id"] == ib["task_id"])
        or (
            _ne(ia["repository"])
            and _ne(ia["issue"])
            and ia["repository"] == ib["repository"]
            and ia["issue"] == ib["issue"]
        )
        or (
            a["task_fingerprint_kind"] == b["task_fingerprint_kind"]
            and _ne(a["task_fingerprint"])
            and a["task_fingerprint"] == b["task_fingerprint"]
        )
    )
    if different:
        flags.append(_flag("different_task", "error", "The attempts are for different tasks"))
    elif not verified:
        flags.append(
            _flag(
                "unverifiable_task",
                "error",
                "Cannot verify that both attempts are for the same task",
            )
        )
    task_ok = verified and not different

    revision_ok = True
    if UPDRAFT in (left_source, right_source):
        ra, rb = a["starting_revision"], b["starting_revision"]
        if not (_ne(ra) and _ne(rb)):
            revision_ok = False
            flags.append(
                _flag(
                    "unverifiable_starting_revision",
                    "error",
                    "A starting revision is missing, so a shared starting point is unverifiable",
                )
            )
        elif ra != rb:
            revision_ok = False
            flags.append(
                _flag(
                    "different_starting_revision",
                    "error",
                    "The attempts started from different revisions",
                )
            )

    if a["evidence_level"] != b["evidence_level"]:
        flags.append(
            _flag(
                "mixed_evidence_levels",
                "warning",
                "Evidence levels differ; winner, cost and speed conclusions are unsupported",
            )
        )
    classes = (a["outcome"]["outcome_class"], b["outcome"]["outcome_class"])
    if "unresolved" in classes:
        flags.append(
            _flag("outcome_unresolved", "error", "At least one attempt has no resolved outcome")
        )

    reasons = [f["message"] for f in flags if f["severity"] == "error"]
    allowed = not same and task_ok and revision_ok and "unresolved" not in classes
    if allowed:
        detailed = a["evidence_level"] == b["evidence_level"] == "detailed"
        paired = {
            "level": "detailed" if detailed else "outcome_only",
            "allowed": True,
            "reasons": [],
        }
        if not detailed:
            paired["reasons"] = [
                "Evidence is not detailed on both sides; only outcomes can be compared"
            ]
    else:
        paired = {
            "level": "none",
            "allowed": False,
            "reasons": reasons or ["Attempts are not comparable"],
        }
    return {"attempts": [a, b], "flags": flags, "paired_conclusion": paired}
