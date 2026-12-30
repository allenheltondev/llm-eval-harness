"""Two attempts side by side, on the evidence each one recorded (#122).

An *attempt* is one try at a task: a run Nimbus executed itself (``native_run``) or a
coding-agent job Updraft ran and reported (``updraft_job``). They record different things, so
each is read by its own rules and neither is padded out to look like the other:

==================  ===========================  ================================
What is read        Native run                   Updraft job
==================  ===========================  ================================
Task                ``config.case_id``           ``tags.task_id``
Arm                 ``model_id``                 ``tags.team`` (once ``tags.arm``)
Trial               not recorded                 ``tags.trial``
Started from        not recorded                 ``ran.base_sha``
Task fingerprint    of its prompts               of its issue's text
Steps               each recorded tool call      each agent's step, summarized
Credited step       none                         the step that did the work
==================  ===========================  ================================

A field the record does not have is ``None`` and named in ``missing_fields``: a missing model
is never guessed from the adapter, nor a missing cost reported as ``0``.

**What may be concluded from the pair** is decided here, not left to whoever displays it.
``flags`` says what does not match or cannot be checked, and ``paired_conclusion.level`` how
far a comparison may go:

* ``none`` -- refused, with the reasons: the same attempt twice, another task or starting
  commit (or no record that they are the same), or an outcome nobody knows;
* ``outcome_only`` -- the two outcomes may be set against each other, and nothing else;
* ``detailed`` -- both sides recorded every tool call, so how each got there may be too.

Two sides with different kinds of evidence are flagged and never get past ``outcome_only``:
a total on one side and a call-by-call record on the other support no conclusion about cost
or speed.

Pure functions over stored records: no reads, and the caller's records are not changed. The
result is plain JSON, and is the export document as it stands. Secrets are taken out of it
(:mod:`nimbus.redaction`).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from nimbus.agentjobs.benchmark import DECIDED, arm_of
from nimbus.agentjobs.compare import outcome_class
from nimbus.agentjobs.store import primary_step_index
from nimbus.errors import AppError, BadRequestError
from nimbus.redaction import Redactor

Record = Mapping[str, Any]
Attempt = dict[str, Any]
Flag = dict[str, str]

#: The two kinds of attempt, each with its own normalizer.
NATIVE_RUN = "native_run"
UPDRAFT_JOB = "updraft_job"

#: How much an attempt recorded, most first: every tool call, a summary of each agent's step,
#: totals alone, or no more than what it was.
DETAILED = "detailed"
STEP_SUMMARY = "step_summary"
AGGREGATE = "aggregate"
IDENTITY_ONLY = "identity_only"
_EVIDENCE = {
    DETAILED: "every tool call",
    STEP_SUMMARY: "a summary of each step",
    AGGREGATE: "totals only",
    IDENTITY_ONLY: "no steps or totals",
}

UNRESOLVED = "unresolved"
#: A native run's terminal statuses that decide it. A cancelled or running one is unresolved.
_RUN_OUTCOMES = {"completed": "success", "error": "failure"}
#: What each kind of task fingerprint is taken of.
_FINGERPRINT_OF = {"prompt": "prompts", "issue": "issue texts"}

#: The fields read from each record: nothing else it holds reaches the result.
_RUN_FIELDS = ("id", "status", "config", "model_id", "tool_transcript", "metrics", "error")
_JOB_FIELDS = (
    "id",
    "repository",
    "issue",
    "kind",
    "status",
    "outcome",
    "verification_passed",
    "tags",
    "ran",
    "steps",
    "telemetry",
)
_CALL_FIELDS = ("name", "input", "output", "duration_ms", "error")
_STEP_FIELDS = (
    "kind",
    "agent",
    "adapter",
    "model",
    "effort",
    "model_source",
    "outcome",
    "verification_passed",
    "publication",
    "review",
)
#: What names an attempt, in the order it is reported.
_IDENTITY = (
    "attempt_id",
    "task_id",
    "benchmark_id",
    "arm",
    "trial",
    "repository",
    "issue",
    "kind",
)
#: The one flag that limits a conclusion without refusing it.
MIXED_EVIDENCE = "mixed_evidence_levels"


class UnknownSourceError(BadRequestError):
    """A side names a source no attempt comes from."""

    code = "trajectory_unknown_source"

    def __init__(self, side: str) -> None:
        super().__init__(
            f"The {side} attempt's source must be {NATIVE_RUN} or {UPDRAFT_JOB}",
            detail={"side": side, "sources": [NATIVE_RUN, UPDRAFT_JOB]},
        )


class TrajectoryRestrictedError(AppError):
    """The viewer may not see one of the attempts. Names the side and nothing about it."""

    status_code = 403
    code = "trajectory_restricted"

    def __init__(self, side: str) -> None:
        super().__init__(f"The {side} attempt is not available to you", detail={"side": side})


def compare_attempts(
    left: Record,
    right: Record,
    *,
    left_source: str,
    right_source: str,
    viewer_user: str | None = None,
    viewer_tenants: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Normalize two attempts and say what may be concluded from the pair (module docstring).

    Args:
        left, right: The stored records: a run (the fields of
            :class:`nimbus.store.history.RunRecord`) or an Updraft job
            (:func:`nimbus.agentjobs.store.record_of` shape).
        left_source, right_source: Which each one is, :data:`NATIVE_RUN` or
            :data:`UPDRAFT_JOB`.
        viewer_user: Who is asking. Given, a run must be recorded as theirs (``config.user``):
            one that names nobody is refused too.
        viewer_tenants: The Updraft tenants they may see. Given, a job must be of one of them.

    Returns:
        ``{"attempts": [left, right], "flags": [...], "paired_conclusion": {...}}``.

    Raises:
        UnknownSourceError: A source is neither of the two.
        TrajectoryRestrictedError: The viewer may not see a side. Both sides are checked
            before either is read any further.
    """
    sides = (("left", left, left_source), ("right", right, right_source))
    for side, _, source in sides:
        if source not in _NORMALIZERS:
            raise UnknownSourceError(side)
    tenants = None if viewer_tenants is None else frozenset(viewer_tenants)
    for side, record, source in sides:
        if not _may_see(record, source, viewer_user, tenants):
            raise TrajectoryRestrictedError(side)

    clean = Redactor(left, right)
    attempts = [_NORMALIZERS[source](record, clean) for _, record, source in sides]
    flags = _flags(*attempts)
    return {
        "attempts": attempts,
        "flags": flags,
        "paired_conclusion": _conclusion(attempts, flags),
    }


def _may_see(record: Record, source: str, user: str | None, tenants: frozenset[str] | None) -> bool:
    if source == NATIVE_RUN:
        return user is None or _mapping(record.get("config")).get("user") == user
    return tenants is None or record.get("tenant_id") in tenants


# --------------------------------------------------------------------------- #
# One attempt
# --------------------------------------------------------------------------- #


def _native_run(record: Record, clean: Redactor) -> Attempt:
    """A run Nimbus executed: one model's recorded tool calls, so no step to credit."""
    run = clean({field: record.get(field) for field in _RUN_FIELDS})
    calls = _mappings(run["tool_transcript"])
    usage = _usage(run["metrics"])
    return _attempt(
        source=NATIVE_RUN,
        evidence_level=DETAILED if calls else _without_steps(usage),
        identity=_identity(
            attempt_id=run["id"],
            task_id=_mapping(run["config"]).get("case_id"),
            arm=run["model_id"],
        ),
        starting_revision=None,
        task_fingerprint=_prompt_fingerprint(record),
        task_fingerprint_kind="prompt",
        outcome={
            "status": run["status"],
            "outcome": None,
            "verification_passed": None,
            "outcome_class": _RUN_OUTCOMES.get(run["status"], UNRESOLVED),
            "error": run["error"],
        },
        credited_step=None,
        steps=[_tool_call(call) for call in calls],
        usage=usage,
    )


def _updraft_job(record: Record, clean: Redactor) -> Attempt:
    """A job Updraft reported: its agents' steps, one of them credited with the work by the
    rule every other report of these jobs uses (:func:`primary_step_index`)."""
    job = clean({field: record.get(field) for field in _JOB_FIELDS})
    job["steps"] = _mappings(job["steps"])
    tags, ran = _mapping(job["tags"]), _mapping(job["ran"])
    steps = [_job_step(step) for step in job["steps"]]
    credited = None
    if (index := primary_step_index(job)) is not None:
        steps[index]["credited"] = True
        named = ("source_id", "kind", "agent", "model", "effort")
        credited = {"index": index, **{key: steps[index][key] for key in named}}
    usage = _usage(job["telemetry"])
    return _attempt(
        source=UPDRAFT_JOB,
        evidence_level=STEP_SUMMARY if steps else _without_steps(usage),
        identity=_identity(
            attempt_id=job["id"],
            task_id=tags.get("task_id"),
            benchmark_id=tags.get("benchmark_id"),
            arm=arm_of(job),
            trial=tags.get("trial"),
            repository=job["repository"],
            issue=job["issue"],
            kind=job["kind"],
        ),
        starting_revision=ran.get("base_sha"),
        task_fingerprint=ran.get("issue_fingerprint"),
        task_fingerprint_kind="issue",
        outcome={
            "status": job["status"],
            "outcome": job["outcome"],
            "verification_passed": job["verification_passed"],
            "outcome_class": _job_outcome_class(record),
        },
        credited_step=credited,
        steps=steps,
        usage=usage,
    )


_NORMALIZERS: dict[str, Callable[[Record, Redactor], Attempt]] = {
    NATIVE_RUN: _native_run,
    UPDRAFT_JOB: _updraft_job,
}


def _identity(**known: Any) -> dict[str, Any]:
    return {field: _given(known.get(field)) for field in _IDENTITY}


def _attempt(**attempt: Any) -> Attempt:
    """``attempt`` with every field it lacks named."""
    outcome = attempt["outcome"]
    missing = _missing(
        {
            **attempt["identity"],
            "starting_revision": attempt["starting_revision"],
            "task_fingerprint": attempt["task_fingerprint"],
            **{key: outcome[key] for key in ("status", "outcome", "verification_passed")},
            "credited_step": attempt["credited_step"],
            "steps": attempt["steps"] or None,
            "usage": attempt["usage"],
        }
    )
    return {**attempt, "missing_fields": missing}


def _tool_call(call: Record) -> dict[str, Any]:
    step = {
        "source_id": _given(call.get("tool_use_id")),
        **{field: call.get(field) for field in _CALL_FIELDS},
    }
    # A recorded ``error: null`` is an answer (the call did not fail), not a gap.
    missing = _missing(step, *(["error"] if "error" in call else []))
    return {**step, "credited": False, "missing_fields": missing}


def _job_step(reported: Record) -> dict[str, Any]:
    """One agent's step. Only the fields Nimbus knows: what else an event carried is not copied."""
    step = {
        "source_id": _given(reported.get("run_id")),
        **{field: reported.get(field) for field in _STEP_FIELDS},
        "usage": _usage(reported.get("usage")),
    }
    # Only a review step has a verdict to report.
    missing = _missing(step, *([] if step["kind"] == "review" else ["review"]))
    return {**step, "credited": False, "missing_fields": missing}


def _missing(fields: Record, *answered: str) -> list[str]:
    """The names of ``fields`` that are ``None``, but for those ``answered`` with it; and
    ``cost_usd``, when usage was reported without a cost."""
    missing = [name for name, value in fields.items() if value is None and name not in answered]
    usage = fields.get("usage")
    if usage is not None and usage["cost_usd"] is None:
        missing.append("cost_usd")
    return missing


def _usage(reported: Any) -> dict[str, Any] | None:
    """What was reported used, as it was reported; a cost left out is unknown, not free."""
    return {"cost_usd": None, **reported} if _mapping(reported) else None


def _without_steps(usage: Record | None) -> str:
    """The evidence level of an attempt that recorded no steps."""
    measured = usage is not None and any(value is not None for value in usage.values())
    return AGGREGATE if measured else IDENTITY_ONLY


def _prompt_fingerprint(run: Record) -> str | None:
    """A fingerprint of what the model was asked: both prompts, since a run under other
    instructions was not given the same task. ``None`` for a run with no user prompt."""
    user_prompt = run.get("user_prompt")
    if not isinstance(user_prompt, str) or not user_prompt:
        return None
    prompts = json.dumps([run.get("system_prompt") or "", user_prompt])
    return hashlib.sha256(prompts.encode()).hexdigest()[:16]


def _job_outcome_class(job: Record) -> str:
    """What a job's outcome says of its agent, by the rule every report of these jobs uses
    (:func:`nimbus.agentjobs.compare.outcome_class`), narrowed to whether it is decided.

    That rule reads two outcomes: the runner's, and Updraft's own (``updraft_outcome``), which
    says whether an agent's work was judged at all. A record with no such field is read on
    the one outcome it has; one that has it empty lost it, and stays unresolved.
    """
    outcome = job.get("outcome")
    if outcome in DECIDED:  # said in a report's words for the two, not Updraft's
        return outcome
    verdict = outcome_class({"updraft_outcome": outcome, **job})
    return verdict if verdict in DECIDED else UNRESOLVED


def _given(value: Any) -> Any:
    """``value``, with an empty id read as none given (how a run keeps a call it got no id for)."""
    return None if value == "" else value


def _mapping(value: Any) -> Record:
    return value if isinstance(value, Mapping) else {}


def _mappings(value: Any) -> list[Record]:
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


# --------------------------------------------------------------------------- #
# The pair
# --------------------------------------------------------------------------- #


def _same(left: Any, right: Any) -> bool | None:
    """Whether two recorded values agree; ``None`` when either side has none."""
    return left == right if left and right else None


def _same_issue(left: Record, right: Record) -> bool | None:
    """Whether two identities name one issue of one repository. Two repositories are never the
    same task, whatever the issue; one repository with an issue unnamed says nothing."""
    same_repository = _same(left["repository"], right["repository"])
    if not same_repository:
        return same_repository
    if None in (left["issue"], right["issue"]):
        return None
    return left["issue"] == right["issue"]


def _flag(code: str, severity: str, message: str) -> Flag:
    """An ``error`` is a known mismatch; a ``warning`` something the records cannot vouch for,
    or that limits what the pair shows."""
    return {"code": code, "severity": severity, "message": message}


def _flags(left: Attempt, right: Attempt) -> list[Flag]:
    """What does not match, or cannot be checked, between two attempts."""
    found = (
        _attempt_flag(left, right),
        _task_flag(left, right),
        _start_flag(left, right),
        _evidence_flag(left, right),
        _outcome_flag(left, right),
    )
    return [flag for flag in found if flag is not None]


def _attempt_flag(left: Attempt, right: Attempt) -> Flag | None:
    ids = (left["identity"]["attempt_id"], right["identity"]["attempt_id"])
    if left["source"] == right["source"] and _same(*ids):
        return _flag("same_attempt", "error", "Both sides are the same attempt.")
    return None


def _task_flag(left: Attempt, right: Attempt) -> Flag | None:
    """Any sign of a different task outweighs every sign of the same one: a task id is unique
    only within its benchmark or suite, and an issue can be rewritten between two jobs.
    Fingerprints of different kinds are of different things, so they say nothing."""
    checks = {
        "task ids": _same(left["identity"]["task_id"], right["identity"]["task_id"]),
        "issues": _same_issue(left["identity"], right["identity"]),
    }
    if (kind := left["task_fingerprint_kind"]) == right["task_fingerprint_kind"]:
        checks[_FINGERPRINT_OF[kind]] = _same(left["task_fingerprint"], right["task_fingerprint"])
    if differing := [name for name, same in checks.items() if same is False]:
        return _flag(
            "different_task",
            "error",
            f"The attempts were not given the same task: their {' and '.join(differing)} differ.",
        )
    if True not in checks.values():
        return _flag(
            "unverifiable_task",
            "warning",
            "Nothing recorded on both sides shows that they were given the same task.",
        )
    return None


def _start_flag(left: Attempt, right: Attempt) -> Flag | None:
    """Two native runs are exempt: they start from their prompts alone, not from a commit."""
    if left["source"] == right["source"] == NATIVE_RUN:
        return None
    same = _same(left["starting_revision"], right["starting_revision"])
    if same is None:
        unknown = _whose(left, right, lambda attempt: not attempt["starting_revision"])
        return _flag(
            "unverifiable_starting_revision",
            "warning",
            f"No starting commit is recorded for {unknown}.",
        )
    if not same:
        return _flag(
            "different_starting_revision", "error", "The attempts started from different commits."
        )
    return None


def _evidence_flag(left: Attempt, right: Attempt) -> Flag | None:
    levels = (left["evidence_level"], right["evidence_level"])
    if levels[0] == levels[1]:
        return None
    return _flag(
        MIXED_EVIDENCE,
        "warning",
        f"The left attempt recorded {_EVIDENCE[levels[0]]} and the right {_EVIDENCE[levels[1]]}, "
        "so their cost, time and steps are not like for like.",
    )


def _outcome_flag(left: Attempt, right: Attempt) -> Flag | None:
    undecided = _whose(
        left, right, lambda attempt: attempt["outcome"]["outcome_class"] not in DECIDED
    )
    if undecided is None:
        return None
    return _flag(
        "outcome_unresolved",
        "warning",
        f"What is recorded does not say whether the work of {undecided} succeeded or failed.",
    )


def _whose(left: Attempt, right: Attempt, lacking: Callable[[Attempt], bool]) -> str | None:
    """Which side ``lacking`` is true of, as a sentence names it; ``None`` for neither."""
    match lacking(left), lacking(right):
        case True, True:
            return "either attempt"
        case True, False:
            return "the left attempt"
        case False, True:
            return "the right attempt"
    return None


def _conclusion(attempts: list[Attempt], flags: list[Flag]) -> dict[str, Any]:
    """How far the pair may be compared: every flag but :data:`MIXED_EVIDENCE` refuses it."""
    if reasons := [flag["message"] for flag in flags if flag["code"] != MIXED_EVIDENCE]:
        return {"level": "none", "allowed": False, "reasons": reasons}
    detailed = all(attempt["evidence_level"] == DETAILED for attempt in attempts)
    return {"level": "detailed" if detailed else "outcome_only", "allowed": True, "reasons": []}
