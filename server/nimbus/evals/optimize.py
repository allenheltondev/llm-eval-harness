"""A suite's compatible history: the stored evaluations whose outcomes can be read together.

Optimizing a suite starts from what already ran, and two evaluations only say something
about each other when they asked the same cases, judged them by the same rubric and
passed them at the same score. :func:`select_compatible_history` sorts stored evaluations
into those that did and those that did not, gives a reason for each one left out, and
lines up two arms' outcomes case by case. It is a pure function of stored evaluations, so
a preview makes no model calls and means the same thing whichever lane ran them.

What has to match
-----------------
The latest completed evaluation of the suite in the window, the *canonical* one, fixes:

* **the cases**: the same ids, in any order, each defined the same way. A case's
  definition is every field it was stored with, including any this code has never heard
  of, except ``category``, which labels a case without changing it.
* **the rubric**: its text, the judge (provider, model and system prompt) and the panel.
* **the pass threshold**.

Everything else may differ. The model and the system prompt are what an arm varies;
``repeats``, tags and version markers do not change what a case asked.

What is kept apart
------------------
**Repeats stay in their evaluation.** An arm with two evaluations has two results for a
case, never one result with the runs of both.

**No result, an error and a failure are different.** A case that failed was answered and
fell short; an ``error`` was asked and never decided; a ``missing`` one has no result at
all. Only a decided case says anything about an arm, so only those pair.

**Someone else's evaluation is counted, not described.** See :func:`is_restricted`.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Any, Literal

from nimbus.errors import AppError
from nimbus.providers import DEFAULT_PROVIDER

#: Why an evaluation is not in the compatible history, in the order they are checked.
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

#: The case statuses that are a verdict, and so an outcome of their own.
_DECIDED = ("passed", "failed")
#: Every outcome a case can have. ``error`` is any other status a result carries
#: (``error``, ``judge_error``); ``missing`` is a case its result does not mention.
OUTCOMES = (*_DECIDED, "error", "missing")

#: The most ids a message names before it counts the rest; ``detail`` has them all.
_MAX_NAMED = 5


class OptimizeError(AppError):
    """A selection that cannot be made, and why."""

    status_code = 400
    code = "optimize_failed"


class _MalformedError(ValueError):
    """An evaluation whose stored suite or result cannot be read; the message says how."""


@dataclass(frozen=True)
class _Evaluation:
    """A completed evaluation of the suite, read as far as comparing it needs."""

    stored: Mapping[str, Any]
    config: Mapping[str, Any]
    at: datetime
    #: Each case as it was asked, by id, in the suite's order.
    definitions: dict[str, dict[str, Any]]
    #: What judged it (:func:`_rubric_identity`).
    rubric: dict[str, Any]
    pass_threshold: float
    #: Each case's stored result, by id; a case may have none.
    results: dict[str, Mapping[str, Any]]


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
    """Sort stored evaluations into ``suite_name``'s compatible history and the rest.

    ``evaluations`` are stored evaluations as dicts, in any order. ``since`` and
    ``until`` bound ``ts``, both inclusive (:func:`read_window`). ``viewer_user`` is who
    is asking, when that is known: other people's evaluations are then ``restricted``.

    Returns, ready for JSON:

    ``source``
        What the canonical evaluation fixed: ``suite_name``, ``case_ids``,
        ``pass_threshold``, a fingerprint of the cases and one of the rubric, and
        ``canonical_evaluation_id``. ``None`` when nothing in the window qualifies.
    ``compatible``
        The evaluations that match it (itself included), oldest first, each with its
        ``arm``, its ``cases`` in the canonical order and its ``counts`` per outcome.
    ``exclusions``
        Every other evaluation, in the order given: ``evaluation_id``, ``reason`` and a
        ``message``, with the differences as ``detail`` when it did not match.
    ``arms``
        The compatible evaluations by arm name; those run without one are under ``None``.
    ``paired``
        With both arms named, their outcomes side by side for every case. A case is
        ``paired`` only when each arm has exactly one evaluation and it decided the case:
        with more than one, nothing says which should stand for the arm.
        ``paired_cases`` counts them.

    Raises :class:`OptimizeError` for a window that ends before it starts, or arms that
    cannot be paired: only one named, the same one twice, or one with no compatible
    evaluation. History with nothing compatible in it is an empty answer, not an error.
    """
    start, end = read_window(since, until)
    _check_arms(reference_arm, candidate_arm)

    read = [_read(entry, suite_name, start, end, viewer_user) for entry in evaluations]
    usable = [entry for entry in read if isinstance(entry, _Evaluation)]
    canonical = max(usable, key=_recency, default=None)

    matching: list[_Evaluation] = []
    exclusions: list[dict[str, Any]] = []
    for entry in read:
        if not isinstance(entry, _Evaluation):
            exclusions.append(entry)
        elif canonical is not None and (mismatch := _mismatch(entry, canonical)) is not None:
            exclusions.append(mismatch)
        else:
            matching.append(entry)
    matching.sort(key=_recency)

    case_ids = list(canonical.definitions) if canonical is not None else []
    compatible = [_compatible_entry(entry, case_ids) for entry in matching]
    selection: dict[str, Any] = {
        "source": None if canonical is None else _source(canonical, suite_name),
        "window": {"since": _iso(since), "until": _iso(until)},
        "compatible": compatible,
        "exclusions": exclusions,
        "arms": _arms(compatible),
    }
    if reference_arm is not None and candidate_arm is not None:
        selection["paired"] = _pair(compatible, case_ids, reference_arm, candidate_arm)
    return selection


def stored_suites(
    evaluations: Iterable[Mapping[str, Any]], *, viewer_user: str | None = None
) -> list[dict[str, Any]]:
    """The named suites ``evaluations`` ran, the most recently run first.

    ``{name, evaluations, last_ts}`` each. ``evaluations`` come newest first, as the
    history lists them. A suite without a name cannot be asked for, so it is not listed,
    and neither is one only other people ran (:func:`is_restricted`).
    """
    suites: dict[str, dict[str, Any]] = {}
    for evaluation in evaluations:
        config = _mapping(evaluation.get("config"))
        name = _mapping(config.get("suite")).get("name")
        if evaluation.get("kind") != "suite" or not isinstance(name, str) or not name:
            continue
        if is_restricted(config, viewer_user):
            continue
        suite = suites.setdefault(
            name, {"name": name, "evaluations": 0, "last_ts": _iso(evaluation.get("ts"))}
        )
        suite["evaluations"] += 1
    return list(suites.values())


def is_restricted(config: Mapping[str, Any], viewer_user: str | None) -> bool:
    """Whether an evaluation belongs to someone other than ``viewer_user``.

    ``config.user`` is the verified caller who started it. One with no owner on record
    (sign-in was off, or it predates attribution) is nobody else's, and ``None`` for the
    viewer means there is no identity to hold anything against.
    """
    owner = config.get("user")
    return viewer_user is not None and owner is not None and owner != viewer_user


# --------------------------------------------------------------------------- #
# The request
# --------------------------------------------------------------------------- #


def read_window(
    since: datetime | str | None, until: datetime | str | None
) -> tuple[datetime | None, datetime | None]:
    """The window's ends as instants; ``None`` leaves that end open.

    Each is a datetime or ISO 8601 text, UTC when it names no offset. A date alone is the
    whole day, so ``until="2026-08-31"`` includes the 31st. Raises :class:`OptimizeError`
    for text that is not a date, or a ``since`` after ``until``.
    """
    start, end = _bound("since", since), _bound("until", until)
    if start is not None and end is not None and start > end:
        raise OptimizeError(
            "The window ends before it starts: `since` is after `until`",
            detail={"since": start.isoformat(), "until": end.isoformat()},
            code="optimize_window_inverted",
        )
    return start, end


def _bound(name: str, value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    moment = _instant(value, end_of_day=name == "until")
    if moment is None:
        raise OptimizeError(
            f"`{name}` is not an ISO 8601 date or time: {value!r}", code="optimize_window_invalid"
        )
    return moment


def _check_arms(reference_arm: str | None, candidate_arm: str | None) -> None:
    """Both arms or neither, and two different ones."""
    if (reference_arm is None) != (candidate_arm is None):
        raise OptimizeError(
            "Pairing outcomes takes a reference arm and a candidate arm; only one was given",
            code="optimize_arm_selection_incomplete",
        )
    if reference_arm is not None and reference_arm == candidate_arm:
        raise OptimizeError(
            f"The reference and the candidate are the same arm: {reference_arm}",
            code="optimize_same_arm",
        )


# --------------------------------------------------------------------------- #
# Reading one stored evaluation
# --------------------------------------------------------------------------- #


def _read(
    stored: Mapping[str, Any],
    suite_name: str,
    start: datetime | None,
    end: datetime | None,
    viewer_user: str | None,
) -> _Evaluation | dict[str, Any]:
    """The evaluation, ready to compare, or its exclusion.

    The order matters. Whose it is comes first, so nothing about someone else's
    evaluation is reported, not even which suite it ran. Whether it can be read comes
    last, so a record is only called malformed when it would otherwise have counted.
    """
    if not isinstance(stored, Mapping):
        return _exclusion(None, "malformed", "This record is not an evaluation")
    config = _mapping(stored.get("config"))
    if is_restricted(config, viewer_user):
        return _exclusion(None, "restricted", "This evaluation belongs to someone else")

    evaluation_id, suite = stored.get("id"), _mapping(config.get("suite"))
    if stored.get("kind") != "suite":
        message = f"It is not a suite evaluation: its kind is {stored.get('kind')}"
        return _exclusion(evaluation_id, "not_suite", message)
    if suite.get("name") != suite_name:
        name = suite.get("name")
        message = f"It ran the suite {name}" if name else "It ran a suite that has no name"
        return _exclusion(evaluation_id, "different_suite", message)
    at = _instant(stored.get("ts"))
    if at is not None and ((start and at < start) or (end and at > end)):
        message = f"It ran {'before' if start and at < start else 'after'} the window"
        return _exclusion(evaluation_id, "outside_window", message)
    if stored.get("status") != "completed":
        message = f"It did not complete: its status is {stored.get('status')}"
        return _exclusion(evaluation_id, "incomplete", message)
    if stored.get("result") is None:
        return _exclusion(evaluation_id, "incomplete", "It completed without a result")
    try:
        if at is None:
            raise _MalformedError("Its timestamp is not a date")
        return _Evaluation(
            stored=stored,
            config=config,
            at=at,
            definitions=_definitions(suite),
            rubric=_rubric_identity(config),
            pass_threshold=_pass_threshold(suite),
            results=_results(stored["result"]),
        )
    except _MalformedError as problem:
        return _exclusion(evaluation_id, "malformed", str(problem))


def _definitions(suite: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """What each of the suite's cases asked, by id."""
    cases = _by_id(suite.get("cases"), "suite")
    if not cases:
        raise _MalformedError("Its suite has no cases")
    return {
        case_id: {field: value for field, value in case.items() if field != "category"}
        for case_id, case in cases.items()
    }


def _results(result: Any) -> dict[str, Mapping[str, Any]]:
    """The result's cases by id; empty when it holds none, which is every case missing."""
    if not isinstance(result, Mapping):
        raise _MalformedError("Its result cannot be read")
    cases = result.get("cases")
    return {} if cases is None else _by_id(cases, "result")


def _by_id(cases: Any, owner: str) -> dict[str, Mapping[str, Any]]:
    """``cases`` by id, in their order; refused unless every one has an id of its own."""
    if not isinstance(cases, list):
        raise _MalformedError(f"The cases of its {owner} cannot be read")
    found: dict[str, Mapping[str, Any]] = {}
    for case in cases:
        case_id = case.get("id") if isinstance(case, Mapping) else None
        if not isinstance(case_id, str) or not case_id.strip():
            raise _MalformedError(f"A case of its {owner} has no id")
        if case_id in found:
            raise _MalformedError(f"Its {owner} has more than one case called {case_id}")
        found[case_id] = case
    return found


def _pass_threshold(suite: Mapping[str, Any]) -> float:
    value = suite.get("pass_threshold")
    # ``True`` is an ``int`` to Python, and ``nan`` a ``float``; neither is a threshold.
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise _MalformedError("Its pass threshold is not a number")
    return value


def _rubric_identity(config: Mapping[str, Any]) -> dict[str, Any]:
    """What scored the answers, by the config field that says so.

    Blank text means the built-in rubric or prompt, as it does to the judge
    (:mod:`nimbus.evals.grader`), and a judge stored with no provider ran on the default.
    """
    grader = _mapping(config.get("grader"))
    return {
        "rubric": config.get("rubric") or None,
        "grader.provider": grader.get("provider") or DEFAULT_PROVIDER,
        "grader.model_id": grader.get("model_id"),
        "grader.system_prompt": grader.get("system_prompt") or None,
        "panel": config.get("panel") or None,
    }


# --------------------------------------------------------------------------- #
# Against the canonical evaluation
# --------------------------------------------------------------------------- #


def _recency(evaluation: _Evaluation) -> tuple[datetime, str]:
    """Orders by time, then by id as the history does, so a tie is always settled one way."""
    return evaluation.at, str(evaluation.stored.get("id"))


def _mismatch(evaluation: _Evaluation, canonical: _Evaluation) -> dict[str, Any] | None:
    """Why the evaluation cannot be read beside the canonical one, or ``None``."""
    evaluation_id = evaluation.stored.get("id")
    cases = _case_differences(evaluation.definitions, canonical.definitions)
    if any(cases.values()):
        return _exclusion(
            evaluation_id,
            "incompatible_case_definition",
            f"Its cases differ from the latest evaluation's: {_describe_differences(cases)}",
            cases,
        )
    differs = [
        field for field, value in canonical.rubric.items() if evaluation.rubric[field] != value
    ]
    if differs:
        return _exclusion(
            evaluation_id,
            "incompatible_rubric",
            f"It was judged differently from the latest evaluation: {', '.join(differs)}",
            {"differs": differs},
        )
    if evaluation.pass_threshold != canonical.pass_threshold:
        return _exclusion(
            evaluation_id,
            "incompatible_threshold",
            f"Its cases passed at {evaluation.pass_threshold}, "
            f"the latest evaluation's at {canonical.pass_threshold}",
            {
                "pass_threshold": evaluation.pass_threshold,
                "canonical_pass_threshold": canonical.pass_threshold,
            },
        )
    return None


def _case_differences(
    theirs: dict[str, dict[str, Any]], canonical: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """How a suite's cases differ from the canonical ones: ``changed`` (each case's
    differing fields), ``missing`` (canonical cases it lacks) and ``extra`` (its own)."""
    changed: dict[str, list[str]] = {}
    for case_id, asked in canonical.items():
        if case_id in theirs and (fields := _changed_fields(theirs[case_id], asked)):
            changed[case_id] = fields
    return {
        "changed": changed,
        "missing": [case_id for case_id in canonical if case_id not in theirs],
        "extra": [case_id for case_id in theirs if case_id not in canonical],
    }


def _describe_differences(differences: dict[str, Any]) -> str:
    """``changed refund-window (input); missing sunday-hours``, naming the first few."""
    listed = {
        "changed": [
            f"{case_id} ({', '.join(fields)})" for case_id, fields in differences["changed"].items()
        ],
        "missing": differences["missing"],
        "extra": differences["extra"],
    }
    return "; ".join(f"{how} {_named(names)}" for how, names in listed.items() if names)


def _changed_fields(one: dict[str, Any], other: dict[str, Any]) -> list[str]:
    """The fields only one of them has, or both have with different values."""
    return sorted(
        field
        for field in one.keys() | other.keys()
        if field not in one or field not in other or one[field] != other[field]
    )


# --------------------------------------------------------------------------- #
# The answer
# --------------------------------------------------------------------------- #


def _source(canonical: _Evaluation, suite_name: str) -> dict[str, Any]:
    # Sorted by id: the order cases were written in is not part of what they asked.
    asked = [canonical.definitions[case_id] for case_id in sorted(canonical.definitions)]
    return {
        "suite_name": suite_name,
        "definition_fingerprint": _fingerprint(asked),
        "case_ids": list(canonical.definitions),
        "pass_threshold": canonical.pass_threshold,
        "rubric_fingerprint": _fingerprint(canonical.rubric),
        "canonical_evaluation_id": canonical.stored.get("id"),
    }


def _compatible_entry(evaluation: _Evaluation, case_ids: list[str]) -> dict[str, Any]:
    """One compatible evaluation, its cases in the canonical order."""
    cases = [_case_entry(case_id, evaluation.results.get(case_id)) for case_id in case_ids]
    tally = Counter(case["outcome"] for case in cases)
    arm = _mapping(evaluation.config.get("arm")).get("name")
    return {
        "evaluation_id": evaluation.stored.get("id"),
        "ts": _iso(evaluation.stored.get("ts")),
        "arm": arm if isinstance(arm, str) and arm else None,
        "status": evaluation.stored.get("status"),
        "repeats": _mapping(evaluation.config.get("suite")).get("repeats"),
        "cases": cases,
        "counts": {outcome: tally[outcome] for outcome in OUTCOMES},
    }


def _case_entry(case_id: str, result: Mapping[str, Any] | None) -> dict[str, Any]:
    """How one case came out in one evaluation, with that evaluation's own repeats."""
    if result is None:
        outcome, result = "missing", {}
    else:
        status = result.get("status")
        outcome = status if status in _DECIDED else "error"
    entry: dict[str, Any] = {
        "id": case_id,
        "outcome": outcome,
        "status": result.get("status"),
        "score": result.get("score"),
        "scores": _list(result.get("scores")),
        "repeats": _list(result.get("repeats")),
        "run_ids": _list(result.get("run_ids")),
    }
    if result.get("error") is not None:
        entry["error"] = result["error"]
    return entry


def _arms(compatible: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The compatible evaluations' ids by arm, in the order the arms first ran."""
    by_arm: dict[str | None, list[Any]] = {}
    for entry in compatible:
        by_arm.setdefault(entry["arm"], []).append(entry["evaluation_id"])
    return [
        {"arm": arm, "evaluations": evaluation_ids, "count": len(evaluation_ids)}
        for arm, evaluation_ids in by_arm.items()
    ]


def _pair(
    compatible: list[dict[str, Any]], case_ids: list[str], reference_arm: str, candidate_arm: str
) -> dict[str, Any]:
    """Both arms' outcomes for every case, each still under the evaluation it came from."""
    reference = [entry for entry in compatible if entry["arm"] == reference_arm]
    candidate = [entry for entry in compatible if entry["arm"] == candidate_arm]
    sides = ((reference_arm, reference), (candidate_arm, candidate))
    unknown = [arm for arm, entries in sides if not entries]
    if unknown:
        raise OptimizeError(
            f"No compatible evaluation ran as {' or '.join(unknown)}",
            detail={
                "unknown": unknown,
                "arms": [entry["arm"] for entry in _arms(compatible) if entry["arm"] is not None],
            },
            code="optimize_unknown_arm",
        )

    one_each = len(reference) == len(candidate) == 1
    rows: list[dict[str, Any]] = []
    for index, case_id in enumerate(case_ids):  # every entry's cases are in this order
        row: dict[str, Any] = {"id": case_id}
        for side, entries in (("reference", reference), ("candidate", candidate)):
            row[side] = [
                {"evaluation_id": entry["evaluation_id"], **entry["cases"][index]}
                for entry in entries
            ]
        row["paired"] = one_each and all(
            case["outcome"] in _DECIDED for case in (*row["reference"], *row["candidate"])
        )
        rows.append(row)
    return {
        "reference_arm": reference_arm,
        "candidate_arm": candidate_arm,
        "reference_evaluations": [entry["evaluation_id"] for entry in reference],
        "candidate_evaluations": [entry["evaluation_id"] for entry in candidate],
        "cases": rows,
        "paired_cases": sum(1 for row in rows if row["paired"]),
    }


def _exclusion(
    evaluation_id: Any, reason: Reason, message: str, detail: dict[str, Any] | None = None
) -> dict[str, Any]:
    exclusion = {"evaluation_id": evaluation_id, "reason": reason, "message": message}
    return exclusion if detail is None else {**exclusion, "detail": detail}


# --------------------------------------------------------------------------- #
# Values
# --------------------------------------------------------------------------- #


def _mapping(value: Any) -> Mapping[str, Any]:
    """``value`` when it is a mapping, else an empty one: a stored blob may be anything."""
    return value if isinstance(value, Mapping) else {}


def _list(value: Any) -> list[Any]:
    """A copy of ``value`` when it is a list, else an empty one."""
    return list(value) if isinstance(value, list) else []


def _instant(value: Any, *, end_of_day: bool = False) -> datetime | None:
    """A datetime, or ISO 8601 text, as an instant; ``None`` when it is neither.

    UTC when it names no offset, which is how the history file stores its times. With
    ``end_of_day`` a date alone is that day's last instant rather than its first.
    """
    if isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            return None
        whole_day = end_of_day and _is_date(value)
        value = datetime.combine(moment, time.max) if whole_day else moment
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _is_date(text: str) -> bool:
    """Whether ISO 8601 ``text`` is a date alone, with no time."""
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _iso(value: Any) -> str | None:
    """A time for JSON: text just as it was given, a datetime with its offset."""
    moment = _instant(value)
    return value if moment is None or isinstance(value, str) else moment.isoformat()


def _named(names: list[str]) -> str:
    """The first few names, and how many more there are."""
    rest = len(names) - _MAX_NAMED
    return ", ".join(names[:_MAX_NAMED]) + (f" and {rest} more" if rest > 0 else "")


def _fingerprint(value: Any) -> str:
    """A short stable id for a stored value: the same content gives the same id."""
    content = json.dumps(value, sort_keys=True, default=str)
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
