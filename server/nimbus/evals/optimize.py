"""Which past evaluations of a suite can be read together, and two arms paired on them.

A suite keeps its name while its cases, its rubric and its bar change, so "every
evaluation of `support`" is not one body of evidence. :func:`select_compatible_history`
picks out the evaluations that asked the same questions and judged them the same
way, and says of every other one why it was left out. It only reads stored
evaluations -- no I/O, no clock -- so it means the same thing whichever lane ran
them.

What the suite is
-----------------
The newest completed evaluation in the window fixes it (``source``). Another
evaluation is compatible when all three of these match:

*cases*
    The same case ids, in any order, each with the same definition. A definition
    is every field of the case, fields this version has never heard of included,
    except ``category``, which labels a case without changing it
    (:func:`nimbus.evals.compare.suite_fingerprint`).
*rubric*
    The rubric's text, the judge's provider, model and system prompt, and the
    panel beside it.
*threshold*
    The score a case passes at.

The model, the system prompt, the repeats and the tags are free to differ: those
are what an optimization varies.

Nothing is pooled
-----------------
A repeat belongs to the evaluation that made it. Two evaluations of one arm are
two results for a case, never one with twice the repeats, so a case is *paired*
only when each arm has exactly one evaluation and that evaluation decided it.

Four outcomes, not two
----------------------
``passed`` and ``failed`` are verdicts. ``error`` is a result without one: the
case never answered, or its answer was never judged (``status`` says which).
``missing`` is no result at all. The last two are absent evidence, not failures,
so they are counted apart and never paired.

Other users' evaluations
------------------------
One that belongs to somebody else is counted as ``restricted`` and that is all
that is said of it: not its id, its time, its arm or how it came out. It never
fixes what the suite is, either.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Any, Literal

from nimbus.errors import AppError
from nimbus.evals.compare import suite_fingerprint
from nimbus.providers import DEFAULT_PROVIDER

#: Why an evaluation is left out, in the order the reasons are checked: the first that
#: holds is the one reported.
Reason = Literal[
    "restricted",
    "not_suite",
    "different_suite",
    "outside_window",
    "incomplete",
    "malformed",
    "incompatible_case_definition",
    "incompatible_rubric",
    "incompatible_threshold",
]

#: How a case can come out, in the order they are counted.
OUTCOMES = ("passed", "failed", "error", "missing")
#: The outcomes that are verdicts: the only ones a pair can be made of.
_DECIDED = ("passed", "failed")

#: What each part of :func:`_rubric` is called in a sentence.
_RUBRIC_PARTS = {
    "rubric": "rubric",
    "grader.provider": "judge provider",
    "grader.model_id": "judge model",
    "grader.system_prompt": "judge system prompt",
    "panel": "judge panel",
}

#: Case ids an exclusion's message names before it counts the rest; ``detail`` has them all.
_CASES_NAMED = 5


class OptimizeError(AppError):
    """A selection that cannot be made, and why (``code``)."""

    status_code = 400
    code = "optimize_failed"


class _Excluded(Exception):
    """Why one evaluation is left out: the reason, the words for it, and what differed."""

    def __init__(self, reason: Reason, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.detail = detail


@dataclass(frozen=True)
class _Evaluation:
    """A finished evaluation of the suite, read far enough to be held against another."""

    #: The evaluation as it was stored.
    stored: Mapping[str, Any]
    #: When it ran, comparable with any other.
    at: datetime
    #: The suite's cases, by id, in the suite's order.
    cases: dict[str, Mapping[str, Any]]
    #: Per case id, a fingerprint of the case's definition.
    definitions: dict[str, str]
    #: What judged it (see :func:`_rubric`).
    rubric: dict[str, Any]
    pass_threshold: float
    #: The result's cases, by id. A case with no result has no entry.
    results: dict[str, Mapping[str, Any]]

    @property
    def id(self) -> str:
        return str(self.stored.get("id"))


def select_compatible_history(
    evaluations: Iterable[Mapping[str, Any]],
    *,
    suite_name: str,
    since: datetime | str | None = None,
    until: datetime | str | None = None,
    reference_arm: str | None = None,
    candidate_arm: str | None = None,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """The evaluations of ``suite_name`` that can be read together, and why the others cannot.

    ``evaluations`` are stored evaluations as dicts, in any order; they are read once, so a
    generator will do. The window includes both of its ends (see :func:`_bound`).
    ``viewer_user`` is who is asking: with it, an evaluation recorded for another user is
    ``restricted``; without it, nothing is.

    Returns plain JSON values: ``source`` (what the suite is, or ``None`` when nothing in the
    window can say), ``window``, ``compatible`` (oldest first), ``exclusions`` and ``arms``
    (every compatible arm; ``arm`` is ``None`` for evaluations not tagged with one). With both
    arms it adds ``paired``, their results side by side for every case.

    Raises :class:`OptimizeError` for a window that ends before it starts, one arm without the
    other, the same arm twice, or an arm with no compatible evaluation. No arms and no history
    is an empty selection, not an error.
    """
    start, end = _window(since, until)
    _check_arm_selection(reference_arm, candidate_arm)

    usable: list[_Evaluation] = []
    exclusions: list[dict[str, Any]] = []
    for stored in evaluations:
        try:
            usable.append(_read(stored, suite_name, start, end, viewer_user))
        except _Excluded as excluded:
            exclusions.append(_exclusion(stored, excluded))

    # The id settles a tie, as it does in the history's own order.
    usable.sort(key=lambda evaluation: (evaluation.at, evaluation.id))
    canonical = usable[-1] if usable else None
    case_ids = list(canonical.cases) if canonical is not None else []
    compatible: list[dict[str, Any]] = []
    for evaluation in usable:
        try:
            _require_compatible(evaluation, canonical)
        except _Excluded as excluded:
            exclusions.append(_exclusion(evaluation.stored, excluded))
        else:
            compatible.append(_compatible(evaluation, case_ids))

    selection: dict[str, Any] = {
        "source": _source(suite_name, canonical) if canonical is not None else None,
        "window": {
            "since": start.isoformat() if start is not None else None,
            "until": end.isoformat() if end is not None else None,
        },
        "compatible": compatible,
        "exclusions": sorted(exclusions, key=_exclusion_order),
        "arms": _arms(compatible),
    }
    if reference_arm is not None and candidate_arm is not None:
        selection["paired"] = _pair(compatible, case_ids, reference_arm, candidate_arm)
    return selection


def evaluated_suites(
    evaluations: Iterable[Mapping[str, Any]], *, viewer_user: str | None = None
) -> list[dict[str, Any]]:
    """The suites a selection can start from: ``{name, evaluations, first_ts, last_ts}`` each.

    Most recently evaluated first, counting every evaluation of the suite, finished or not.
    A suite with no ``name`` cannot be asked for by one, so it is not listed; nor is one that
    only other users ran.
    """
    ran: dict[str, list[datetime]] = {}
    for stored in evaluations:
        config = _mapping(stored.get("config"))
        if stored.get("kind") != "suite" or _is_restricted(config, viewer_user):
            continue
        name = _mapping(config.get("suite")).get("name")
        try:
            at = _instant(stored.get("ts"))
        except (TypeError, ValueError):
            continue
        if isinstance(name, str) and name:
            ran.setdefault(name, []).append(at)
    return [
        {
            "name": name,
            "evaluations": len(times),
            "first_ts": min(times).isoformat(),
            "last_ts": max(times).isoformat(),
        }
        for name, times in sorted(ran.items(), key=lambda item: max(item[1]), reverse=True)
    ]


# --------------------------------------------------------------------------- #
# What was asked for
# --------------------------------------------------------------------------- #


def _instant(value: Any) -> datetime:
    """A ``datetime`` or ISO 8601 text, comparable with any other: no offset means UTC.

    Raises ``TypeError`` or ``ValueError`` for anything else.
    """
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _bound(value: datetime | str | None, name: str) -> datetime | None:
    """One end of the window. A date without a time is that whole day, in UTC: an ``until``
    of ``2026-12-24`` includes what ran on the 24th."""
    if value is None:
        return None
    try:
        if isinstance(value, str) and (day := _date_only(value)) is not None:
            return datetime.combine(day, time.min if name == "since" else time.max, tzinfo=UTC)
        return _instant(value)
    except (TypeError, ValueError):
        raise OptimizeError(
            f"`{name}` is not an ISO 8601 date or time: {value!r}",
            detail={name: str(value)},
            code="optimize_window_invalid",
        ) from None


def _date_only(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _window(
    since: datetime | str | None, until: datetime | str | None
) -> tuple[datetime | None, datetime | None]:
    start, end = _bound(since, "since"), _bound(until, "until")
    if start is not None and end is not None and start > end:
        raise OptimizeError(
            "The window ends before it starts",
            detail={"since": start.isoformat(), "until": end.isoformat()},
            code="optimize_window_inverted",
        )
    return start, end


def _check_arm_selection(reference: str | None, candidate: str | None) -> None:
    """Two different arms, or none at all."""
    if (reference is None) != (candidate is None):
        raise OptimizeError(
            "Choose both a reference arm and a candidate arm, or neither",
            detail={"reference_arm": reference, "candidate_arm": candidate},
            code="optimize_arm_selection_incomplete",
        )
    if reference is not None and reference == candidate:
        raise OptimizeError(
            f"The reference and the candidate are the same arm: {reference!r}",
            detail={"arm": reference},
            code="optimize_same_arm",
        )


# --------------------------------------------------------------------------- #
# Reading one stored evaluation
# --------------------------------------------------------------------------- #


def _mapping(value: Any) -> Mapping[str, Any]:
    """``value`` when it is a mapping, else an empty one: a row's JSON is only as good as
    whatever wrote it, and one odd row must not take the others down with it."""
    return value if isinstance(value, Mapping) else {}


def _is_restricted(config: Mapping[str, Any], viewer_user: str | None) -> bool:
    """Whether the evaluation is recorded as somebody else's. One recorded as nobody's (no
    sign-in, or from before users were recorded) is not."""
    owner = config.get("user")
    return viewer_user is not None and owner is not None and owner != viewer_user


def _read(
    stored: Mapping[str, Any],
    suite_name: str,
    start: datetime | None,
    end: datetime | None,
    viewer_user: str | None,
) -> _Evaluation:
    """One evaluation, read; raises :class:`_Excluded` when it is not evidence about the suite.

    Whose it is comes first: nothing else about an evaluation the viewer may not see is
    looked at, so nothing else about it can be said.
    """
    config = _mapping(stored.get("config"))
    if _is_restricted(config, viewer_user):
        raise _Excluded("restricted", "It belongs to another user.")

    kind = stored.get("kind")
    if kind != "suite":
        raise _Excluded("not_suite", f"It is a {kind} evaluation, not a suite.", kind=kind)
    suite = _mapping(config.get("suite"))
    name = suite.get("name")
    if name != suite_name:
        ran = f"the suite {name!r}" if name else "a suite with no name"
        raise _Excluded("different_suite", f"It ran {ran}.", suite_name=name)

    try:
        at = _instant(stored.get("ts"))
    except (TypeError, ValueError):
        raise _Excluded("malformed", "Its time cannot be read.") from None
    if (start is not None and at < start) or (end is not None and at > end):
        raise _Excluded("outside_window", "It ran outside the window.")

    status, result = stored.get("status"), stored.get("result")
    if status != "completed":
        raise _Excluded("incomplete", f"It did not complete (status: {status}).", status=status)
    if result is None:
        raise _Excluded("incomplete", "It completed without a result.", status=status)

    cases = _cases_by_id(suite.get("cases"), "suite")
    if not cases:
        raise _Excluded("malformed", "Its suite has no cases.")
    threshold = suite.get("pass_threshold")
    if not _is_number(threshold):
        raise _Excluded("malformed", "Its pass threshold is not a number.")
    if not isinstance(result, Mapping):
        raise _Excluded("malformed", "Its result cannot be read.")
    return _Evaluation(
        stored=stored,
        at=at,
        cases=cases,
        definitions={
            case_id: suite_fingerprint({"cases": [case]}) for case_id, case in cases.items()
        },
        rubric=_rubric(config),
        pass_threshold=threshold,
        # No list at all is a result for none of the cases: every one is missing.
        results=_cases_by_id(result.get("cases") or [], "result"),
    )


def _cases_by_id(cases: Any, where: str) -> dict[str, Mapping[str, Any]]:
    """Cases keyed by id, in order; raises :class:`_Excluded` when an id cannot be relied on.

    An id is all that says two evaluations are talking about the same case, so one that is
    unreadable or used twice spoils the evaluation, not just the case.
    """
    if not isinstance(cases, list):
        raise _Excluded("malformed", f"The cases in its {where} cannot be read.")
    by_id: dict[str, Mapping[str, Any]] = {}
    for case in cases:
        case_id = _mapping(case).get("id")
        if not isinstance(case_id, str) or not case_id.strip():
            raise _Excluded("malformed", f"A case in its {where} has no id.")
        if case_id in by_id:
            raise _Excluded("malformed", f"Two cases in its {where} have the id {case_id!r}.")
        by_id[case_id] = case
    return by_id


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _rubric(config: Mapping[str, Any]) -> dict[str, Any]:
    """What judged an evaluation, part by part, so that a difference can be named.

    Read as the judge reads it (:mod:`nimbus.evals.grader`): an empty rubric or system prompt
    is the built-in one, and a judge stored without a provider ran on the default. A panel's
    order means nothing, since a score is the mean of its judges.
    """
    grader = _mapping(config.get("grader"))
    return {
        "rubric": config.get("rubric") or None,
        "grader.provider": grader.get("provider") or DEFAULT_PROVIDER,
        "grader.model_id": grader.get("model_id"),
        "grader.system_prompt": grader.get("system_prompt") or None,
        "panel": sorted(_canonical(judge) for judge in config.get("panel") or []),
    }


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def _arm_name(stored: Mapping[str, Any]) -> str | None:
    return _mapping(_mapping(stored.get("config")).get("arm")).get("name")


def _stored_time(stored: Mapping[str, Any]) -> str | None:
    """When an evaluation ran, as JSON: text as it was stored, a ``datetime`` with its offset
    (SQLite hands one back without, and a browser would take that for local time)."""
    ts = stored.get("ts")
    if isinstance(ts, datetime):
        return _instant(ts).isoformat()
    return ts if isinstance(ts, str) else None


# --------------------------------------------------------------------------- #
# Holding evaluations against the newest one
# --------------------------------------------------------------------------- #


def _source(suite_name: str, canonical: _Evaluation) -> dict[str, Any]:
    """What the suite is: the newest evaluation's cases, rubric and threshold."""
    in_any_order = [canonical.cases[case_id] for case_id in sorted(canonical.cases)]
    rubric = _canonical(canonical.rubric).encode("utf-8")
    return {
        "suite_name": suite_name,
        "definition_fingerprint": suite_fingerprint({"cases": in_any_order}),
        "case_ids": list(canonical.cases),
        "pass_threshold": canonical.pass_threshold,
        "rubric_fingerprint": hashlib.sha256(rubric).hexdigest()[:16],
        "canonical_evaluation_id": canonical.id,
    }


def _require_compatible(evaluation: _Evaluation, canonical: _Evaluation) -> None:
    """Raise :class:`_Excluded` unless both asked the same questions and judged them alike."""
    theirs, wanted = evaluation.definitions, canonical.definitions
    changes = {
        "changed": [id_ for id_ in wanted if id_ in theirs and theirs[id_] != wanted[id_]],
        "missing": [id_ for id_ in wanted if id_ not in theirs],
        "added": [id_ for id_ in theirs if id_ not in wanted],
    }
    if any(changes.values()):
        said = "; ".join(f"{how} {_named(ids)}" for how, ids in changes.items() if ids)
        raise _Excluded(
            "incompatible_case_definition",
            f"Its cases are not the newest evaluation's: {said}.",
            **changes,
        )

    differs = [part for part in _RUBRIC_PARTS if evaluation.rubric[part] != canonical.rubric[part]]
    if differs:
        *others, last = [_RUBRIC_PARTS[part] for part in differs]
        parts = f"{', '.join(others)} and {last}" if others else last
        raise _Excluded(
            "incompatible_rubric",
            f"It was graded with a different {parts} than the newest evaluation.",
            differs=differs,
        )

    if evaluation.pass_threshold != canonical.pass_threshold:
        raise _Excluded(
            "incompatible_threshold",
            f"Its cases pass at {evaluation.pass_threshold:g}; the newest evaluation's pass "
            f"at {canonical.pass_threshold:g}.",
            pass_threshold=evaluation.pass_threshold,
            expected=canonical.pass_threshold,
        )


def _named(case_ids: list[str]) -> str:
    """The case ids as a list for a sentence, the first few by name."""
    rest = len(case_ids) - _CASES_NAMED
    return ", ".join(case_ids[:_CASES_NAMED]) + (f" and {rest} more" if rest > 0 else "")


# --------------------------------------------------------------------------- #
# What comes back
# --------------------------------------------------------------------------- #


def _exclusion(stored: Mapping[str, Any], excluded: _Excluded) -> dict[str, Any]:
    if excluded.reason == "restricted":
        # Nothing is copied from the evaluation here, and there is nothing else to say.
        return {"evaluation_id": None, "reason": "restricted", "message": excluded.message}
    return {
        "evaluation_id": stored.get("id"),
        "reason": excluded.reason,
        "message": excluded.message,
        "detail": {"ts": _stored_time(stored), "arm": _arm_name(stored), **excluded.detail},
    }


def _exclusion_order(entry: dict[str, Any]) -> tuple[bool, datetime, str]:
    """Oldest first, as ``compatible`` is. Other users' come last, together: where one stood
    among the rest would say when it ran."""
    try:
        at = _instant(entry["detail"]["ts"])
    except (KeyError, TypeError, ValueError):
        at = datetime.max.replace(tzinfo=UTC)
    return entry["reason"] == "restricted", at, str(entry["evaluation_id"])


def _compatible(evaluation: _Evaluation, case_ids: list[str]) -> dict[str, Any]:
    """One compatible evaluation, its cases in the suite's order whatever its own was."""
    cases = [_case(case_id, evaluation.results.get(case_id)) for case_id in case_ids]
    outcomes = [case["outcome"] for case in cases]
    return {
        "evaluation_id": evaluation.id,
        "ts": _stored_time(evaluation.stored),
        "arm": _arm_name(evaluation.stored),
        "status": evaluation.stored["status"],
        "repeats": evaluation.stored["config"]["suite"].get("repeats"),
        "cases": cases,
        "counts": {outcome: outcomes.count(outcome) for outcome in OUTCOMES},
    }


def _case(case_id: str, result: Mapping[str, Any] | None) -> dict[str, Any]:
    """How a case came out in one evaluation, with the repeats that evaluation made of it."""
    missing = result is None
    found = _mapping(result)
    status = found.get("status")
    # A status that is no verdict, one this version does not know included, is an error.
    outcome = status if status in _DECIDED else "error"
    case = {
        "id": case_id,
        "outcome": "missing" if missing else outcome,
        "status": status,
        "score": found.get("score"),
        "scores": list(found.get("scores") or []),
        "repeats": list(found.get("repeats") or []),
        "run_ids": list(found.get("run_ids") or []),
    }
    if found.get("error") is not None:
        case["error"] = found["error"]
    return case


def _arms(compatible: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every arm among the compatible evaluations, in the order they first ran."""
    evaluations: dict[str | None, list[str]] = {}
    for entry in compatible:
        evaluations.setdefault(entry["arm"], []).append(entry["evaluation_id"])
    return [{"arm": arm, "evaluations": ids, "count": len(ids)} for arm, ids in evaluations.items()]


def _pair(
    compatible: list[dict[str, Any]], case_ids: list[str], reference: str, candidate: str
) -> dict[str, Any]:
    """The two arms' results for every case, side by side.

    Each arm keeps one entry per evaluation. With more than one, which of them to pair is not
    this function's to guess, so no case is paired until the window holds one of each.
    """
    ran = {
        arm: [entry for entry in compatible if entry["arm"] == arm]
        for arm in (reference, candidate)
    }
    unknown = [arm for arm, entries in ran.items() if not entries]
    if unknown:
        raise OptimizeError(
            f"No compatible evaluation of {' or '.join(repr(arm) for arm in unknown)} "
            "in this window",
            detail={
                "unknown": unknown,
                "arms": [arm["arm"] for arm in _arms(compatible) if arm["arm"] is not None],
            },
            code="optimize_unknown_arm",
        )

    one_each = all(len(entries) == 1 for entries in ran.values())
    cases = []
    for index, case_id in enumerate(case_ids):
        # Every entry lists the same cases in the same order (:func:`_compatible`).
        sides = {
            arm: [
                {"evaluation_id": entry["evaluation_id"], **entry["cases"][index]}
                for entry in entries
            ]
            for arm, entries in ran.items()
        }
        decided = all(
            result["outcome"] in _DECIDED for results in sides.values() for result in results
        )
        cases.append(
            {
                "id": case_id,
                "reference": sides[reference],
                "candidate": sides[candidate],
                "paired": one_each and decided,
            }
        )
    return {
        "reference_arm": reference,
        "candidate_arm": candidate,
        "reference_evaluations": [entry["evaluation_id"] for entry in ran[reference]],
        "candidate_evaluations": [entry["evaluation_id"] for entry in ran[candidate]],
        "cases": cases,
        "paired_cases": sum(1 for case in cases if case["paired"]),
    }
