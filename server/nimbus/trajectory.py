"""Two attempts at a task side by side, and what the pair can support (#122).

An *attempt* is one recorded try at one task. It comes from one of two sources, each read
by its own rules and never by the other's:

* ``native_run`` -- a run Nimbus made (``GET /runs/{id}``). Its steps are the tool calls it
  recorded, in order: what was called, with what, and what came back.
* ``updraft_job`` -- a finished Updraft job (``GET /agent-jobs/{id}``). Its steps are the
  job's own, in order, each a *summary* of one agent run: who ran, on which model, what it
  used and how it ended. Nothing in it says which tools that agent called.

:func:`compare_attempts` gives both one shape so a reader can line them up, and keeps what
sets them apart in view: ``evidence_level`` says how much an attempt recorded, and
``missing_fields`` names what it did not. A field nobody recorded is ``None``: never a
guess (a model, a trial number), and never zero (a cost).

**What a pair can support** (``paired_conclusion``). Two attempts next to each other invite
a conclusion, so the comparison says which one the evidence allows:

* ``none`` -- refused. The two are one attempt, are not shown to have run the same task from
  the same revision, or one of them has no known outcome. ``reasons`` holds the codes of the
  flags that refused it.
* ``outcome_only`` -- how the two ended may be set against each other, and nothing else.
* ``detailed`` -- both recorded every call, so what they did, used and took may be too.

Unequal evidence never gets past ``outcome_only``: a full transcript beside a summary would
compare how much was written down, not how the attempts went.

**What leaves here.** The comparison is also the document people export and share, so it
goes through :func:`nimbus.redaction.export` last: plain JSON, with secrets taken out.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from nimbus import redaction
from nimbus.agentjobs.benchmark import DECIDED, arm_of
from nimbus.agentjobs.compare import outcome_class
from nimbus.agentjobs.store import job_ref, primary_step_index
from nimbus.errors import AppError, BadRequestError

NATIVE_RUN = "native_run"
UPDRAFT_JOB = "updraft_job"

#: Every flag a pair can carry, in the order they are listed, and how serious it is: an
#: ``error`` is a mismatch, a ``warning`` something that cannot be shown or set side by side.
FLAGS = {
    "same_attempt": "error",
    "different_task": "error",
    "unverifiable_task": "warning",
    "different_starting_revision": "error",
    "unverifiable_starting_revision": "warning",
    "mixed_evidence_levels": "warning",
    "outcome_unresolved": "warning",
}
#: The flags that limit a conclusion to the outcomes. Any other flag refuses it.
LIMITING_FLAGS = frozenset({"mixed_evidence_levels"})

#: How each evidence level reads in a message.
EVIDENCE = {
    "detailed": "every tool call",
    "step_summary": "step summaries",
    "aggregate": "totals only",
    "identity_only": "the outcome only",
}
#: How a native run's status reads as an outcome; any other status is unresolved.
NATIVE_OUTCOMES = {"completed": "success", "error": "failure"}
#: What each kind of task fingerprint is taken from.
FINGERPRINTED = {"prompt": "prompts", "issue": "issue texts"}
#: What is kept of an Updraft step beside its run id. Nothing else on it is copied.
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


class UnknownSourceError(BadRequestError):
    """An attempt from a source there are no rules for reading."""

    code = "trajectory_unknown_source"


class AttemptRestrictedError(AppError):
    """The viewer may not see one of the attempts. Names the side, and nothing about it."""

    status_code = 403
    code = "trajectory_restricted"


# --------------------------------------------------------------------------- #
# The comparison
# --------------------------------------------------------------------------- #


def compare_attempts(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    *,
    left_source: str,
    right_source: str,
    viewer_user: str | None = None,
    viewer_tenants: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Compare two attempts: ``{attempts: [left, right], flags, paired_conclusion}``.

    A mismatched pair is flagged, not refused: both sides are still there to read, and
    ``paired_conclusion`` says that nothing may be concluded from them. The result is plain
    JSON and is itself the export document.

    Args:
        left, right: The stored run or job, as its own route serves it.
        left_source, right_source: ``native_run`` or ``updraft_job``.
        viewer_user: Only this user's runs may be compared. A run that names no user is not
            theirs. ``None`` allows any run.
        viewer_tenants: Only these tenants' jobs may be compared. ``None`` allows any job.

    Raises:
        UnknownSourceError: A source is neither of the two.
        AttemptRestrictedError: The viewer may not see one of the attempts. Both are checked
            before anything is read from either.
    """
    sides = (("left", left, left_source), ("right", right, right_source))
    for side, _, source in sides:
        if source not in _READERS:
            raise UnknownSourceError(
                f"The {side} attempt's source must be one of {', '.join(_READERS)}",
                detail={"side": side, "sources": list(_READERS)},
            )
    tenants = None if viewer_tenants is None else tuple(viewer_tenants)
    for side, record, source in sides:
        if source == NATIVE_RUN:
            owner = _mapping(record.get("config")).get("user")
            allowed = viewer_user is None or owner == viewer_user
        else:
            allowed = tenants is None or record.get("tenant_id") in tenants
        if not allowed:
            raise AttemptRestrictedError(
                f"The {side} attempt is not available to you", detail={"side": side}
            )

    a, b = (_READERS[source](record) for _, record, source in sides)
    flags = _flags(a, b)
    comparison = {
        "attempts": [a, b],
        "flags": flags,
        "paired_conclusion": _conclusion(a, b, flags),
    }
    return redaction.export(comparison, sources=(left, right))


def _flags(a: Mapping[str, Any], b: Mapping[str, Any]) -> list[dict[str, str]]:
    """What is mismatched or cannot be verified between two attempts, in :data:`FLAGS` order."""
    found: dict[str, str] = {}
    ids = [(attempt["source"], attempt["identity"]["attempt_id"]) for attempt in (a, b)]
    if ids[0] == ids[1] and ids[0][1] is not None:
        found["same_attempt"] = "Both sides are the same attempt."

    task = _task_evidence(a, b)
    differing = [what for what, same in task.items() if not same]
    if differing:
        found["different_task"] = (
            f"The attempts did not run the same task: their {' and '.join(differing)} differ."
        )
    elif not task:
        found["unverifiable_task"] = (
            "Nothing recorded on both sides shows that the attempts ran the same task."
        )

    # A native run starts from its prompts alone; a job starts from a commit, so a pair with
    # one in it is the same work only from the same commit.
    if UPDRAFT_JOB in (a["source"], b["source"]):
        unrecorded = _sides(a, b, lambda attempt: attempt["starting_revision"] is None)
        if unrecorded:
            found["unverifiable_starting_revision"] = (
                f"No starting revision is recorded for the {unrecorded} attempt."
            )
        elif a["starting_revision"] != b["starting_revision"]:
            found["different_starting_revision"] = "The attempts started from different revisions."

    if a["evidence_level"] != b["evidence_level"]:
        left, right = EVIDENCE[a["evidence_level"]], EVIDENCE[b["evidence_level"]]
        found["mixed_evidence_levels"] = (
            f"The attempts recorded different levels of evidence: {left} on the left, {right} "
            "on the right. What they did, used and took cannot be set against each other."
        )

    unresolved = _sides(a, b, lambda attempt: attempt["outcome"]["outcome_class"] not in DECIDED)
    if unresolved:
        found["outcome_unresolved"] = (
            f"No known success or failure is recorded for the {unresolved} attempt."
        )
    return [
        {"code": code, "severity": severity, "message": found[code]}
        for code, severity in FLAGS.items()
        if code in found
    ]


def _conclusion(
    a: Mapping[str, Any], b: Mapping[str, Any], flags: list[dict[str, str]]
) -> dict[str, Any]:
    """The strongest conclusion the pair can support (module docstring)."""
    refused = [flag["code"] for flag in flags if flag["code"] not in LIMITING_FLAGS]
    if refused:
        return {"level": "none", "allowed": False, "reasons": refused}
    detailed = a["evidence_level"] == b["evidence_level"] == "detailed"
    return {"level": "detailed" if detailed else "outcome_only", "allowed": True, "reasons": []}


def _task_evidence(a: Mapping[str, Any], b: Mapping[str, Any]) -> dict[str, bool]:
    """What *both* attempts recorded of their task, and whether each agrees.

    Any one that agrees verifies the task, and any one that differs disproves it: one task id
    over two issue texts is not one task. Fingerprints are compared only with their own kind.
    """
    recorded = {
        "task ids": (a["identity"]["task_id"], b["identity"]["task_id"]),
        "issues": (_issue(a["identity"]), _issue(b["identity"])),
    }
    kind = a["task_fingerprint_kind"]
    if kind == b["task_fingerprint_kind"]:
        recorded[FINGERPRINTED[kind]] = (a["task_fingerprint"], b["task_fingerprint"])
    return {
        what: left == right
        for what, (left, right) in recorded.items()
        if left is not None and right is not None
    }


def _issue(identity: Mapping[str, Any]) -> tuple[Any, Any] | None:
    """The repository and issue an attempt was for, or ``None`` unless it names both."""
    issue = (identity["repository"], identity["issue"])
    return None if None in issue else issue


def _sides(
    a: Mapping[str, Any], b: Mapping[str, Any], applies: Callable[[Mapping[str, Any]], bool]
) -> str:
    """The sides something applies to, for a message: ``left``, ``left or right``, or empty."""
    return " or ".join(side for side, attempt in (("left", a), ("right", b)) if applies(attempt))


# --------------------------------------------------------------------------- #
# Reading each source
# --------------------------------------------------------------------------- #


def _native_attempt(run: Mapping[str, Any]) -> dict[str, Any]:
    """A run Nimbus made: its recorded tool calls are its steps, and none is credited."""
    status = run.get("status")
    steps = [_native_step(_mapping(call)) for call in _list(run.get("tool_transcript"))]
    return _attempt(
        source=NATIVE_RUN,
        detail="detailed",
        identity={
            "attempt_id": _known(run.get("id")),
            "task_id": _known(_mapping(run.get("config")).get("case_id")),
            "benchmark_id": None,
            "arm": _known(run.get("model_id")),
            "trial": None,
            "repository": None,
            "issue": None,
            "kind": None,
        },
        starting_revision=None,
        fingerprint=("prompt", _prompt_fingerprint(run)),
        outcome={
            "status": _known(status),
            "outcome": None,
            "verification_passed": None,
            "outcome_class": NATIVE_OUTCOMES.get(str(status), "unresolved"),
        },
        credited_step=None,
        steps=steps,
        usage=_usage(run.get("metrics")),
    )


def _native_step(call: Mapping[str, Any]) -> dict[str, Any]:
    step = {
        "source_id": _known(call.get("tool_use_id")),
        "name": _known(call.get("name")),
        "input": call.get("input"),
        "output": call.get("output"),
        "duration_ms": call.get("duration_ms"),
        "error": call.get("error"),
    }
    # A call that worked is recorded with a null error; only a call with none at all lacks it.
    missing = [name for name in _unrecorded(step) if name != "error" or "error" not in call]
    return {**step, "credited": False, "missing_fields": missing}


def _updraft_attempt(job: Mapping[str, Any]) -> dict[str, Any]:
    """An Updraft job: its step summaries, one of them credited with the work."""
    tags, ran = _mapping(job.get("tags")), _mapping(job.get("ran"))
    stack, job_id = job.get("stack"), job.get("job_id")
    credited = primary_step_index(job)
    steps = [
        _updraft_step(_mapping(step), credited=index == credited)
        for index, step in enumerate(_list(job.get("steps")))
    ]
    return _attempt(
        source=UPDRAFT_JOB,
        detail="step_summary",
        identity={
            "attempt_id": _known(job.get("id"))
            or (job_ref(stack, job_id) if stack and job_id else None),
            "task_id": _known(tags.get("task_id")),
            "benchmark_id": _known(tags.get("benchmark_id")),
            "arm": _known(arm_of({"tags": tags})),
            "trial": tags.get("trial"),
            "repository": _known(job.get("repository")),
            "issue": job.get("issue"),
            "kind": _known(job.get("kind")),
        },
        starting_revision=_known(ran.get("base_sha")),
        fingerprint=("issue", _known(ran.get("issue_fingerprint"))),
        outcome={
            "status": _known(job.get("status")),
            "outcome": _known(job.get("outcome")),
            "verification_passed": job.get("verification_passed"),
            "outcome_class": _updraft_outcome_class(job),
        },
        credited_step=_credited_step(steps, credited),
        steps=steps,
        usage=_usage(job.get("telemetry")),
    )


def _updraft_step(step: Mapping[str, Any], *, credited: bool) -> dict[str, Any]:
    kept = {"source_id": _known(step.get("run_id"))}
    kept |= {name: _known(step.get(name)) for name in UPDRAFT_STEP_FIELDS}
    kept["usage"] = _usage(step.get("usage"))
    missing = _unrecorded({**kept, "cost_usd": _cost(kept["usage"])})
    return {**kept, "credited": credited, "missing_fields": missing}


def _credited_step(steps: list[dict[str, Any]], index: int | None) -> dict[str, Any] | None:
    """Which step the job is credited to and who ran it, or ``None`` when no step did its work."""
    if index is None:
        return None
    who = {name: steps[index][name] for name in ("source_id", "kind", "agent", "model", "effort")}
    return {"index": index, **who}


def _updraft_outcome_class(job: Mapping[str, Any]) -> str:
    """A job's outcome as every benchmark report reads it
    (:func:`nimbus.agentjobs.compare.outcome_class`), from the runner's outcome and Updraft's
    own. A record with no ``updraft_outcome`` field at all has only the runner's to go by; one
    where the field is null lost Updraft's, and is unresolved."""
    if "updraft_outcome" not in job:
        job = {**job, "updraft_outcome": job.get("outcome")}
    return outcome_class(job)


_READERS: dict[str, Callable[[Mapping[str, Any]], dict[str, Any]]] = {
    NATIVE_RUN: _native_attempt,
    UPDRAFT_JOB: _updraft_attempt,
}


def _attempt(
    *,
    source: str,
    detail: str,
    identity: dict[str, Any],
    starting_revision: str | None,
    fingerprint: tuple[str, str | None],
    outcome: dict[str, Any],
    credited_step: dict[str, Any] | None,
    steps: list[dict[str, Any]],
    usage: dict[str, Any] | None,
) -> dict[str, Any]:
    """The one shape both sources come out in, naming every field that is ``None``.

    ``detail`` is the evidence level of an attempt of this source that recorded any step.
    """
    kind, task_fingerprint = fingerprint
    evidence = "aggregate" if usage is not None else "identity_only"
    return {
        "source": source,
        "evidence_level": detail if steps else evidence,
        "identity": identity,
        "starting_revision": starting_revision,
        "task_fingerprint": task_fingerprint,
        "task_fingerprint_kind": kind,
        "outcome": outcome,
        "credited_step": credited_step,
        "steps": steps,
        "usage": usage,
        "missing_fields": _unrecorded(
            {
                **identity,
                "starting_revision": starting_revision,
                "task_fingerprint": task_fingerprint,
                **outcome,
                "credited_step": credited_step,
                "steps": steps or None,
                "usage": usage,
                "cost_usd": _cost(usage),
            }
        ),
    }


def _prompt_fingerprint(run: Mapping[str, Any]) -> str | None:
    """A short hash of the prompts a run was given, or ``None`` with no user prompt recorded.

    Both prompts: a run told something else by its system prompt was not given the same input.
    """
    if not run.get("user_prompt"):
        return None
    prompts = json.dumps([run.get("system_prompt") or "", run["user_prompt"]])
    return hashlib.sha256(prompts.encode()).hexdigest()[:16]


def _usage(recorded: Any) -> dict[str, Any] | None:
    """The tokens, cost and time a source recorded, as it recorded them; ``None`` with none.

    A cost it did not report is there as ``None``, so that its absence never reads as free.
    """
    usage = _mapping(recorded)
    if all(value is None for value in usage.values()):
        return None
    return {**usage, "cost_usd": usage.get("cost_usd")}


def _cost(usage: Mapping[str, Any] | None) -> Any:
    return (usage or {}).get("cost_usd")


def _unrecorded(fields: Mapping[str, Any]) -> list[str]:
    return [name for name, value in fields.items() if value is None]


def _known(value: Any) -> Any:
    """``value``, with an empty string read as what it is: nothing recorded."""
    return None if value == "" else value


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list | tuple) else []
