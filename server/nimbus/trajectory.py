"""Compare two attempts at a task on the evidence each one left.

An *attempt* is a native run (Nimbus called the model itself and stored every tool call) or an
Updraft job (a coding agent ran elsewhere and reported a summary of each step). They record
different things, so each side is normalized by its own rules into one shape. What a record
does not say stays ``None`` and is named in ``missing_fields``: no model, cost or starting
commit is ever filled in from somewhere else.

:func:`compare_attempts` returns the two side by side, ``flags`` for whatever keeps them from
being a pair, and a ``paired_conclusion``: the most that may be concluded from them.

``none``
    Nothing (``allowed`` is false, and ``reasons`` says why). They are not shown to have done
    the same task from the same start, or one of them has no success or failure to compare.
``outcome_only``
    Which of them succeeded, but not which was cheaper, faster or took better steps: at least
    one side recorded less than its calls.
``detailed``
    Their recorded calls too: both sides have them.

``docs/attempt-comparison.md`` describes the document field by field.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from nimbus.agentjobs.benchmark import arm_of
from nimbus.agentjobs.compare import SUCCEEDED, outcome_class
from nimbus.agentjobs.store import job_ref, primary_step, primary_step_index
from nimbus.errors import AppError, BadRequestError
from nimbus.redaction import Redactor

NATIVE_RUN = "native_run"
UPDRAFT_JOB = "updraft_job"
SOURCES = (NATIVE_RUN, UPDRAFT_JOB)

IDENTITY_FIELDS = (
    "attempt_id",
    "task_id",
    "benchmark_id",
    "arm",
    "trial",
    "repository",
    "issue",
    "kind",
)
#: What a comparison shows of an Updraft step (:class:`nimbus.agentjobs.schemas.JobStep`),
#: beside its run id. Anything else on a step is left out.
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
#: What ``credited_step`` repeats of the step a job is credited to.
_CREDITED_FIELDS = ("source_id", "kind", "agent", "model", "effort")
#: A native run's status, as the outcome it stands for. Any other status is none yet.
_RUN_OUTCOMES = {"completed": "success", "error": "failure"}
#: The outcomes a pair can be decided on.
_DECIDED = ("success", "failure")
#: The one flag that limits a paired conclusion rather than refusing it.
_LIMITS_ONLY = "mixed_evidence_levels"
#: What a side of each evidence level recorded, in a flag's words.
_EVIDENCE = {
    "detailed": "every call",
    "step_summary": "a summary of each step",
    "aggregate": "only totals",
    "identity_only": "nothing beyond its identity",
}

Clean = Callable[[Any], Any]
Attempt = dict[str, Any]


class TrajectoryRestrictedError(AppError):
    """The viewer may not see one of the attempts. Says which side, and nothing about it."""

    status_code = 403
    code = "trajectory_restricted"


class UnknownTrajectorySourceError(BadRequestError):
    code = "trajectory_unknown_source"


def compare_attempts(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    *,
    left_source: str,
    right_source: str,
    viewer_user: str | None = None,
    viewer_tenants: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Compare two attempts (module docstring). Reads both records and changes neither.

    Args:
        left, right: A stored run (:class:`nimbus.schemas.runs.RunDetail`) or agent job
            (:func:`nimbus.agentjobs.store.record_of`), as a mapping.
        left_source, right_source: Which of the two each is: ``native_run`` or
            ``updraft_job``.
        viewer_user: Who is asking. When given, a run must be recorded as theirs
            (``config.user``).
        viewer_tenants: The Updraft tenants they may see. When given, a job must be of one.

    Returns:
        ``{"attempts": [left, right], "flags": [...], "paired_conclusion": {...}}``: plain
        JSON, and itself the document a comparison is exported as.

    Raises:
        UnknownTrajectorySourceError: A source is neither of the two.
        TrajectoryRestrictedError: The viewer may not see one of the sides. Both are checked
            before either is normalized.
    """
    sides = (("left", _mapping(left), left_source), ("right", _mapping(right), right_source))
    for side, _, source in sides:
        check_source(source, side)
    if isinstance(viewer_tenants, str):
        viewer_tenants = [viewer_tenants]
    tenants = None if viewer_tenants is None else list(viewer_tenants)
    for side, record, source in sides:
        _check_access(record, source, side, viewer_user, tenants)

    # Matched on what was recorded, not on what redaction left of it: two ids that differ
    # must not both read "[redacted]" and pass for one task.
    flags = _flags(*(_NORMALIZE[source](record, _as_recorded) for _, record, source in sides))
    clean = Redactor(left, right).clean
    attempts = [_NORMALIZE[source](record, clean) for _, record, source in sides]
    return {
        "attempts": attempts,
        "flags": flags,
        "paired_conclusion": _paired_conclusion(attempts, flags),
    }


def check_source(source: str, side: str) -> None:
    """Refuse a source :func:`compare_attempts` has no rules for."""
    if source not in SOURCES:
        raise UnknownTrajectorySourceError(
            f"The {side} attempt's source must be one of: {', '.join(SOURCES)}",
            detail={"side": side, "sources": list(SOURCES)},
        )


def _check_access(
    record: Mapping[str, Any],
    source: str,
    side: str,
    viewer_user: str | None,
    viewer_tenants: Sequence[str] | None,
) -> None:
    """Refuse a side the viewer may not see. One whose owner or tenant was never recorded
    cannot be shown to be theirs, so it is refused too."""
    if source == NATIVE_RUN:
        owner = _mapping(record.get("config")).get("user")
        allowed = viewer_user is None or owner == viewer_user
    else:
        allowed = viewer_tenants is None or record.get("tenant_id") in viewer_tenants
    if not allowed:
        raise TrajectoryRestrictedError(
            f"The {side} attempt is not available to you", detail={"side": side}
        )


# --------------------------------------------------------------------------- #
# One side
# --------------------------------------------------------------------------- #


def _native_attempt(run: Mapping[str, Any], clean: Clean) -> Attempt:
    """A stored run: its recorded calls, in stored order."""
    config = _mapping(run.get("config"))
    outcome = {"status": run.get("status")}
    if run.get("error") is not None:
        outcome["error"] = run["error"]
    return _attempt(
        clean,
        source=NATIVE_RUN,
        steps_level="detailed",
        identity={
            "attempt_id": run.get("id"),
            "task_id": config.get("case_id"),
            "arm": run.get("model_id"),
        },
        # A run starts from its prompts, not from a commit.
        starting_revision=None,
        fingerprint=(prompt_fingerprint(run), "prompt"),
        outcome=outcome,
        outcome_class=_RUN_OUTCOMES.get(str(run.get("status")), "unresolved"),
        credited_step=None,
        steps=[_native_step(_mapping(call), clean) for call in _items(run.get("tool_transcript"))],
        usage=run.get("metrics"),
    )


def _native_step(call: Mapping[str, Any], clean: Clean) -> dict[str, Any]:
    fields = {
        "source_id": _known(call.get("tool_use_id")),
        "name": _known(call.get("name")),
        "input": call.get("input"),
        "output": call.get("output"),
        "duration_ms": call.get("duration_ms"),
        "error": call.get("error"),
    }
    missing = _missing(fields)
    if "error" in missing and "error" in call:
        missing.remove("error")  # Recorded as null: the call went well.
    return {**_cleaned(fields, clean), "credited": False, "missing_fields": missing}


def _updraft_attempt(job: Mapping[str, Any], clean: Clean) -> Attempt:
    """A finished job: each step's summary, and the step the job is credited to."""
    job = {**job, "steps": _items(job.get("steps"))}
    tags, ran = _mapping(job.get("tags")), _mapping(job.get("ran"))
    credited = primary_step_index(job)
    steps = [
        _updraft_step(_mapping(step), index == credited, clean)
        for index, step in enumerate(job["steps"])
    ]
    outcome = {
        "status": job.get("status"),
        "outcome": job.get("outcome"),
        "verification_passed": job.get("verification_passed"),
    }
    if job.get("updraft_outcome") is not None:
        # The other half of the class: a runner can succeed at a job whose agent failed.
        outcome["updraft_outcome"] = job["updraft_outcome"]
    return _attempt(
        clean,
        source=UPDRAFT_JOB,
        steps_level="step_summary",
        identity={
            "attempt_id": _job_id(job),
            "task_id": tags.get("task_id"),
            "benchmark_id": tags.get("benchmark_id"),
            "arm": arm_of({"tags": tags}),
            "trial": tags.get("trial"),
            "repository": job.get("repository"),
            "issue": job.get("issue"),
            "kind": job.get("kind"),
        },
        starting_revision=ran.get("base_sha"),
        fingerprint=(ran.get("issue_fingerprint"), "issue"),
        outcome=outcome,
        outcome_class=_job_outcome_class(job),
        credited_step=None
        if credited is None
        else {"index": credited, **{key: steps[credited][key] for key in _CREDITED_FIELDS}},
        steps=steps,
        usage=job.get("telemetry"),
    )


def _updraft_step(step: Mapping[str, Any], credited: bool, clean: Clean) -> dict[str, Any]:
    fields = {field: _known(step.get(field)) for field in UPDRAFT_STEP_FIELDS}
    shown = {
        "source_id": clean(_known(step.get("run_id"))),
        **_cleaned(fields, clean),
        "usage": _usage(step.get("usage"), clean),
    }
    return {**shown, "credited": credited, "missing_fields": _missing(shown)}


def _job_id(job: Mapping[str, Any]) -> Any:
    """The id the API serves a job under, or what can be said of it."""
    stack, job_id = job.get("stack"), job.get("job_id")
    return job.get("id") or (job_ref(stack, job_id) if stack and job_id else job_id)


def _job_outcome_class(job: Mapping[str, Any]) -> str:
    """How a job came out, by :func:`nimbus.agentjobs.compare.outcome_class`.

    That reads the runner's outcome *and* Updraft's own, because the runner also succeeds when
    no agent did any work. Where Updraft's was not reported, the runner's success counts only
    if the job itself shows the work was done: its verification passed or, with none reported,
    its credited step succeeded.
    """
    verdict = outcome_class(job)
    if job.get("outcome") != SUCCEEDED or job.get("updraft_outcome") is not None:
        return verdict
    verified = job.get("verification_passed")
    if verified is None:
        verified = (primary_step(job) or {}).get("outcome") == SUCCEEDED
    return "success" if verified else verdict


def prompt_fingerprint(run: Mapping[str, Any]) -> str | None:
    """A short id of the prompts a run was given, to tell whether two were given the same;
    ``None`` with no user prompt. An empty system prompt and none are the same: the engine
    treats them alike."""
    user_prompt = run.get("user_prompt")
    if not user_prompt:
        return None
    prompts = json.dumps([run.get("system_prompt") or "", user_prompt])
    return hashlib.sha256(prompts.encode()).hexdigest()[:16]


def _attempt(
    clean: Clean,
    *,
    source: str,
    steps_level: str,
    identity: Mapping[str, Any],
    starting_revision: Any,
    fingerprint: tuple[Any, str],
    outcome: Mapping[str, Any],
    outcome_class: str,
    credited_step: Mapping[str, Any] | None,
    steps: list[dict[str, Any]],
    usage: Any,
) -> Attempt:
    """One side, in the shape both share. ``steps`` and ``credited_step`` are clean already."""
    identity = {field: _known(identity.get(field)) for field in IDENTITY_FIELDS}
    revision, task_fingerprint = _known(starting_revision), _known(fingerprint[0])
    used = _usage(usage, clean)
    missing = [
        *_missing(identity),
        *_missing({"starting_revision": revision, "task_fingerprint": task_fingerprint}),
        *_missing(outcome),
        *_missing(credited_step or {"credited_step": None}),
        *_missing({"steps": steps or None, "usage": used}),
    ]
    return {
        "source": source,
        "evidence_level": steps_level if steps else "aggregate" if used else "identity_only",
        "identity": _cleaned(identity, clean),
        "starting_revision": clean(revision),
        "task_fingerprint": clean(task_fingerprint),
        "task_fingerprint_kind": fingerprint[1],
        "outcome": {**_cleaned(outcome, clean), "outcome_class": outcome_class},
        "credited_step": credited_step,
        "steps": steps,
        "usage": used,
        "missing_fields": list(dict.fromkeys(missing)),
    }


def _usage(reported: Any, clean: Clean) -> dict[str, Any] | None:
    """What was used, as reported; ``None`` when nothing was. ``cost_usd`` is always there, and
    ``None`` when no cost was reported: unknown, which is not ``0``."""
    usage = _mapping(reported)
    if all(value is None for value in usage.values()):
        return None
    # Its other names are the record's, not the document's, and are cleaned like its values.
    return {**clean(usage), "cost_usd": clean(usage.get("cost_usd"))}


def _missing(fields: Mapping[str, Any]) -> list[str]:
    """The names of the ``fields`` nothing was recorded for, those of the usage included. With
    no usage at all the cost is named too, so that no one looking for it takes it for free."""
    names = [name for name, value in fields.items() if value is None]
    if "usage" in fields:
        usage = fields["usage"] or {"cost_usd": None}
        names += [name for name, value in usage.items() if value is None]
    return names


def _cleaned(fields: Mapping[str, Any], clean: Clean) -> dict[str, Any]:
    """``fields`` with their values cleaned. Their names are the document's own."""
    return {name: clean(value) for name, value in fields.items()}


def _known(value: Any) -> Any:
    """``value``, or ``None`` for a blank string: an empty id or model names nothing."""
    return None if isinstance(value, str) and not value.strip() else value


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _items(value: Any) -> Sequence[Any]:
    return value if isinstance(value, (list, tuple)) else ()


def _as_recorded(value: Any) -> Any:
    return value


_NORMALIZE: dict[str, Callable[[Mapping[str, Any], Clean], Attempt]] = {
    NATIVE_RUN: _native_attempt,
    UPDRAFT_JOB: _updraft_attempt,
}


# --------------------------------------------------------------------------- #
# The two together
# --------------------------------------------------------------------------- #


def _flags(left: Attempt, right: Attempt) -> list[dict[str, str]]:
    """What keeps two attempts from being a pair. ``severity`` is ``error`` where the two are
    known not to match and ``warning`` where they cannot be shown to, or show too little."""
    flags: list[dict[str, str]] = []

    def flag(code: str, severity: str, message: str) -> None:
        flags.append({"code": code, "severity": severity, "message": message})

    # Two records of one source with no id at all cannot be told apart either.
    if (left["source"], left["identity"]["attempt_id"]) == (
        right["source"],
        right["identity"]["attempt_id"],
    ):
        flag("same_attempt", "error", "Both sides are the same attempt.")

    same_task = _same_task(left, right)
    if same_task is False:
        flag(
            "different_task",
            "error",
            "The attempts were given different tasks: their task ids, issues or prompts differ.",
        )
    elif same_task is None:
        flag(
            "unverifiable_task",
            "warning",
            "Nothing recorded on both sides shows that the attempts were given the same task.",
        )

    if UPDRAFT_JOB in (left["source"], right["source"]):
        unknown = _which(left["starting_revision"] is None, right["starting_revision"] is None)
        if unknown:
            flag(
                "unverifiable_starting_revision",
                "warning",
                f"{unknown} no recorded starting commit, so nothing shows that both started "
                "from the same code.",
            )
        elif left["starting_revision"] != right["starting_revision"]:
            flag(
                "different_starting_revision",
                "error",
                "The attempts started from different commits.",
            )

    if left["evidence_level"] != right["evidence_level"]:
        flag(
            _LIMITS_ONLY,
            "warning",
            f"The left attempt recorded {_EVIDENCE[left['evidence_level']]} and the right "
            f"{_EVIDENCE[right['evidence_level']]}: their cost, speed and steps do not compare.",
        )

    undecided = _which(*(a["outcome"]["outcome_class"] not in _DECIDED for a in (left, right)))
    if undecided:
        flag(
            "outcome_unresolved",
            "warning",
            f"{undecided} no success or failure to compare: unfinished, stopped, or ended by "
            "something other than the work.",
        )
    return flags


def _same_task(left: Attempt, right: Attempt) -> bool | None:
    """Whether both sides were given one task: ``False`` when anything that names it differs,
    ``True`` when a task id, a repository and issue, or the text they were given is the same,
    and ``None`` when neither can be shown."""
    names = {
        field: (left["identity"][field], right["identity"][field])
        for field in ("task_id", "repository", "issue")
    }
    if left["task_fingerprint_kind"] == right["task_fingerprint_kind"]:
        names["fingerprint"] = (left["task_fingerprint"], right["task_fingerprint"])
    known = {name: pair for name, pair in names.items() if None not in pair}
    if any(a != b for a, b in known.values()):
        return False
    if "task_id" in known or "fingerprint" in known or {"repository", "issue"} <= known.keys():
        return True
    return None


def _which(left: bool, right: bool) -> str:
    """The sides given as true, as the subject of a sentence; ``""`` for neither."""
    if left and right:
        return "Both attempts have"
    return "The left attempt has" if left else "The right attempt has" if right else ""


def _paired_conclusion(attempts: list[Attempt], flags: list[dict[str, str]]) -> dict[str, Any]:
    """The most the two together may support (module docstring)."""
    refusals = [flag["message"] for flag in flags if flag["code"] != _LIMITS_ONLY]
    kinds = {attempt["identity"]["kind"] for attempt in attempts} - {None}
    if len(kinds) > 1:
        refusals.append(
            "The attempts are different kinds of job, which succeed by different standards."
        )
    if refusals:
        return {"level": "none", "allowed": False, "reasons": refusals}
    detailed = all(attempt["evidence_level"] == "detailed" for attempt in attempts)
    return {"level": "detailed" if detailed else "outcome_only", "allowed": True, "reasons": []}
