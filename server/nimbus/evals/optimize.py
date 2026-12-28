"""Which stored evaluations of a suite can be compared, and why the rest cannot.

Every run of a suite stays in history, tagged with the arm it was (a model and prompt;
:class:`~nimbus.evals.schemas.ArmTag`). Choosing between two arms can start there, with no
new model calls, but only evaluations that asked the same questions and judged the answers
the same way say anything about each other. :func:`select_compatible_history` finds those,
gives every other evaluation the first reason it was left out, and lines two chosen arms up
case by case. It reads stored evaluations and nothing else, so it means the same thing
whichever lane or store they came from.

What has to match
-----------------
The latest completed evaluation of the suite in the window is the *canonical* one: it sets
the terms, and another evaluation is compatible when it shares all three.

*cases*
    The same case ids, each defined the same way. A definition is every field of the case,
    including ones this version does not know, except ``category``. Order does not matter.
*rubric*
    The same ``rubric``, judge (provider, model and system prompt) and panel.
*pass threshold*
    The same ``pass_threshold``: a score of 0.75 passes at 0.7 and fails at 0.8.

The model, the system prompt and ``repeats`` are what arms are free to vary, and labels (a
case's ``category``, tags) do not change what was asked, so none of them is compared.

What is kept apart
------------------
Nothing is pooled. An arm evaluated three times is three evaluations, each with its own
repeats and run ids, never one evaluation with three times the repeats. A case is therefore
``paired`` only when each chosen arm has exactly one compatible evaluation and that
evaluation passed or failed it. A case that errored (no answer, or an answer nobody judged)
and a case the result says nothing about are neither a pass nor a failure, and each is
reported as what it is.

Other people's evaluations
--------------------------
With a ``viewer_user``, an evaluation that belongs to someone else is ``restricted``. It is
listed as excluded without its id or anything about it, and it never sets the terms.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Any

from nimbus.errors import AppError
from nimbus.evals.compare import suite_fingerprint
from nimbus.providers import DEFAULT_PROVIDER

#: Case outcomes that say how the arm did; ``error`` and ``missing`` do not.
_DECIDED = ("passed", "failed")
#: The parts of how answers were judged, and what a message calls each.
_RUBRIC_PARTS = {"rubric": "rubric", "grader": "judge", "panel": "judge panel"}
#: How many case ids a message names before it counts the rest. ``detail`` has them all.
_NAMED_CASES = 5


class OptimizeError(AppError):
    """A window or a choice of arms that cannot be used, and why."""

    status_code = 400
    code = "optimize_failed"


class _Malformed(ValueError):
    """What makes a stored evaluation impossible to hold against another."""


@dataclass(frozen=True)
class _Candidate:
    """A completed evaluation of the suite, read far enough to be compared."""

    id: str | None
    at: datetime
    ts: str
    arm: str | None
    status: str
    repeats: int | None
    #: Per case id, a fingerprint of the case's definition.
    definitions: dict[str, str]
    pass_threshold: float
    #: How answers were judged, by part (``_RUBRIC_PARTS``).
    rubric: dict[str, Any]
    #: Per case id, what the evaluation's result says about it.
    results: dict[str, dict[str, Any]]


def select_compatible_history(
    evaluations: Iterable[dict[str, Any]],
    *,
    suite_name: str,
    since: datetime | str | None = None,
    until: datetime | str | None = None,
    reference_arm: str | None = None,
    candidate_arm: str | None = None,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """The evaluations of ``suite_name`` that can be compared, and why each other one cannot.

    ``since`` and ``until`` bound an evaluation's ``ts``, both inclusive; a time without an
    offset is UTC, and a bare date is that whole day. ``evaluations`` is read once, so it may
    be a generator.

    Returns ``source`` (the terms the canonical evaluation sets; ``None`` when nothing
    qualifies), ``window``, ``compatible`` (oldest first, with every case's outcome),
    ``exclusions`` and ``arms``. An exclusion's ``reason`` is the first of these that
    applies: ``restricted``, ``not_suite``, ``different_suite``, ``outside_window``,
    ``incomplete``, ``malformed``, ``incompatible_case_definition``,
    ``incompatible_rubric``, ``incompatible_threshold``.

    With both arms named it also returns ``paired``: each case's outcomes in the two arms.
    Raises :class:`OptimizeError` for a window that ends before it starts, one arm without
    the other, the same arm twice, or an arm with no compatible evaluation.
    """
    start, end = _window(since, until)
    _check_arms(reference_arm, candidate_arm)

    exclusions: list[dict[str, Any]] = []
    candidates: list[_Candidate] = []
    for evaluation in evaluations:
        try:
            excluded = _ruled_out(evaluation, suite_name, start, end, viewer_user)
            if excluded is None:
                candidates.append(_read(evaluation))
        except _Malformed as problem:
            excluded = _excluded(
                evaluation.get("id"), "malformed", f"Its record cannot be used: {problem}"
            )
        if excluded is not None:
            exclusions.append(excluded)

    candidates.sort(key=lambda candidate: (candidate.at, str(candidate.id)))
    canonical = candidates[-1] if candidates else None
    compatible: list[_Candidate] = []
    for candidate in candidates:
        excluded = _mismatch(candidate, canonical)
        if excluded is None:
            compatible.append(candidate)
        else:
            exclusions.append(excluded)

    case_ids = list(canonical.definitions) if canonical is not None else []
    entries = [_entry(candidate, case_ids) for candidate in compatible]
    selection: dict[str, Any] = {
        "source": None if canonical is None else _source(suite_name, canonical),
        "window": {
            "since": None if start is None else start.isoformat(),
            "until": None if end is None else end.isoformat(),
        },
        "compatible": entries,
        "exclusions": exclusions,
        "arms": _arms(entries),
    }
    if reference_arm is not None and candidate_arm is not None:
        selection["paired"] = _pair(entries, case_ids, suite_name, reference_arm, candidate_arm)
    return selection


def source_suites(
    evaluations: Iterable[dict[str, Any]], *, viewer_user: str | None = None
) -> list[dict[str, Any]]:
    """The suites there is history of: ``{name, evaluations}``, in the order they first appear.

    ``evaluations`` counts a suite's evaluations whatever became of them. A suite without a
    name cannot be asked for by name, so it is not listed, and neither is one this viewer
    could only see as ``restricted``.
    """
    counts: Counter[str] = Counter()
    for evaluation in evaluations:
        config = _object(evaluation.get("config"))
        name = _object(config.get("suite")).get("name")
        if evaluation.get("kind") != "suite" or _is_restricted(config, viewer_user):
            continue
        if isinstance(name, str) and name:
            counts[name] += 1
    return [{"name": name, "evaluations": count} for name, count in counts.items()]


# --------------------------------------------------------------------------- #
# What was asked for
# --------------------------------------------------------------------------- #


def _moment(value: Any, *, end_of_day: bool = False) -> datetime:
    """A time as an aware datetime; raises ``ValueError`` when it is not one.

    No offset means UTC, which is what the stores write. A bare date is midnight, or with
    ``end_of_day`` the day's last instant, so that a window's end includes the day it names.
    """
    if isinstance(value, str):
        try:
            value = date.fromisoformat(value)
        except ValueError:
            value = datetime.fromisoformat(value)
    if isinstance(value, date) and not isinstance(value, datetime):
        value = datetime.combine(value, time.max if end_of_day else time.min)
    if not isinstance(value, datetime):
        raise ValueError(f"not a time: {value!r}")
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _ran_at(evaluation: dict[str, Any]) -> datetime | None:
    """When an evaluation ran, or ``None`` when its ``ts`` is not a time."""
    try:
        return _moment(evaluation.get("ts"))
    except ValueError:
        return None


def _bound(name: str, value: datetime | str | None) -> datetime | None:
    """One end of the window, or ``None`` when it is open."""
    if value is None:
        return None
    try:
        return _moment(value, end_of_day=name == "until")
    except ValueError:
        raise OptimizeError(
            f"`{name}` is not a date or time: {value!r}",
            detail={name: str(value)},
            code="optimize_window_invalid",
        ) from None


def _window(
    since: datetime | str | None, until: datetime | str | None
) -> tuple[datetime | None, datetime | None]:
    start, end = _bound("since", since), _bound("until", until)
    if start is not None and end is not None and start > end:
        raise OptimizeError(
            "The window ends before it starts: `since` is after `until`",
            detail={"since": start.isoformat(), "until": end.isoformat()},
            code="optimize_window_inverted",
        )
    return start, end


def _check_arms(reference_arm: str | None, candidate_arm: str | None) -> None:
    """Both arms or neither, and not the same one twice."""
    if (reference_arm is None) != (candidate_arm is None):
        raise OptimizeError(
            "Choose both a reference arm and a candidate arm, or neither",
            detail={"reference_arm": reference_arm, "candidate_arm": candidate_arm},
            code="optimize_arm_selection_incomplete",
        )
    if reference_arm is not None and reference_arm == candidate_arm:
        raise OptimizeError(
            f"The reference and the candidate are the same arm: {reference_arm}",
            detail={"arm": reference_arm},
            code="optimize_same_arm",
        )


# --------------------------------------------------------------------------- #
# Leaving evaluations out
# --------------------------------------------------------------------------- #


def _object(value: Any) -> dict[str, Any]:
    """``value`` when it is an object, else an empty one: a corrupt column reads as unset."""
    return value if isinstance(value, dict) else {}


def _excluded(
    evaluation_id: str | None, reason: str, message: str, detail: dict[str, Any] | None = None
) -> dict[str, Any]:
    exclusion: dict[str, Any] = {
        "evaluation_id": evaluation_id,
        "reason": reason,
        "message": message,
    }
    if detail is not None:
        exclusion["detail"] = detail
    return exclusion


def _is_restricted(config: dict[str, Any], viewer_user: str | None) -> bool:
    """Whether the evaluation belongs to someone other than the viewer.

    The lanes record an owner in different places. ``EvaluationRequest.stored_config``
    writes ``config.user``; the cloud lane stores the request itself as ``config``, where
    the owner is ``principal.user``. An evaluation run without sign-in has neither.
    """
    if viewer_user is None:
        return False
    owner = config.get("user")
    if owner is None:
        owner = _object(config.get("principal")).get("user")
    return owner is not None and owner != viewer_user


def _ruled_out(
    evaluation: dict[str, Any],
    suite_name: str,
    start: datetime | None,
    end: datetime | None,
    viewer_user: str | None,
) -> dict[str, Any] | None:
    """The exclusion of an evaluation that is not a finished run of the suite in the window."""
    config = _object(evaluation.get("config"))
    if _is_restricted(config, viewer_user):
        return _excluded(None, "restricted", "It belongs to someone else")

    evaluation_id, kind = evaluation.get("id"), evaluation.get("kind")
    if kind != "suite":
        return _excluded(
            evaluation_id, "not_suite", f"It is not a suite evaluation ({kind})", {"kind": kind}
        )

    name = _object(config.get("suite")).get("name")
    if name != suite_name:
        ran = f"the suite {name}" if name else "a suite without a name"
        return _excluded(evaluation_id, "different_suite", f"It ran {ran}", {"suite_name": name})

    at = _ran_at(evaluation)
    if at is not None:  # a time that cannot be read is malformed, which is checked last
        ran_at = {"ts": at.isoformat()}
        if start is not None and at < start:
            return _excluded(evaluation_id, "outside_window", "It ran before the window", ran_at)
        if end is not None and at > end:
            return _excluded(evaluation_id, "outside_window", "It ran after the window", ran_at)

    status = evaluation.get("status")
    if status != "completed":
        return _excluded(
            evaluation_id, "incomplete", f"It did not complete ({status})", {"status": status}
        )
    if evaluation.get("result") is None:
        return _excluded(
            evaluation_id, "incomplete", "It completed without a result", {"status": status}
        )
    return None


def _read(evaluation: dict[str, Any]) -> _Candidate:
    """What the comparison needs of an evaluation; raises :class:`_Malformed` without it."""
    config = _object(evaluation.get("config"))
    suite = _object(config.get("suite"))
    ts, at = evaluation.get("ts"), _ran_at(evaluation)
    if at is None:
        raise _Malformed("its time cannot be read")

    threshold = suite.get("pass_threshold")
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, int | float)
        or not math.isfinite(threshold)
    ):
        raise _Malformed("its pass threshold is not a number")

    cases = _by_id(suite.get("cases"), "suite")
    if not cases:
        raise _Malformed("its suite has no cases")

    result = evaluation["result"]
    if not isinstance(result, dict):
        raise _Malformed("its result cannot be read")

    arm = _object(config.get("arm")).get("name")
    return _Candidate(
        id=evaluation.get("id"),
        at=at,
        ts=ts if isinstance(ts, str) else at.isoformat(),
        arm=arm if isinstance(arm, str) else None,
        status=evaluation["status"],
        repeats=suite.get("repeats"),
        # Fingerprinted as a comparison and a fallback plan do, one case at a time.
        definitions={
            case_id: suite_fingerprint({"cases": [case]}) for case_id, case in cases.items()
        },
        pass_threshold=threshold,
        rubric=_rubric(config),
        # No list at all leaves every case missing, which is not a reason to drop the rest.
        results=_by_id(result.get("cases") or [], "result"),
    )


def _by_id(cases: Any, where: str) -> dict[str, dict[str, Any]]:
    """Cases keyed by id. Each must have one, and no two may share it."""
    if not isinstance(cases, list):
        raise _Malformed(f"its {where} has no list of cases")
    found: dict[str, dict[str, Any]] = {}
    for case in cases:
        case_id = _object(case).get("id")
        if not isinstance(case_id, str) or not case_id.strip():
            raise _Malformed(f"a case in its {where} has no id")
        if case_id in found:
            raise _Malformed(f"two cases in its {where} have the id {case_id}")
        found[case_id] = case
    return found


def _rubric(config: dict[str, Any]) -> dict[str, Any]:
    """What decides a score: the rubric, the judge and the panel.

    Different ways of storing the same thing read the same: an unset provider is the
    default one, a blank rubric or prompt is the built-in one (as the judge takes it), no
    panel is an empty one, and a panel's order, which its mean score ignores, is dropped.
    """
    grader = _object(config.get("grader"))
    panel = config.get("panel")
    return {
        "rubric": config.get("rubric") or None,
        "grader": {
            "provider": grader.get("provider") or DEFAULT_PROVIDER,
            "model_id": grader.get("model_id"),
            "system_prompt": grader.get("system_prompt") or None,
        },
        "panel": sorted(_canonical_json(judge) for judge in panel)
        if isinstance(panel, list)
        else [],
    }


def _mismatch(candidate: _Candidate, canonical: _Candidate) -> dict[str, Any] | None:
    """The exclusion of an evaluation that does not share the canonical one's terms."""
    if candidate.definitions != canonical.definitions:
        theirs, terms = candidate.definitions, canonical.definitions
        detail = {
            "changed": sorted(
                case_id
                for case_id in theirs.keys() & terms.keys()
                if theirs[case_id] != terms[case_id]
            ),
            "missing": sorted(terms.keys() - theirs.keys()),
            "extra": sorted(theirs.keys() - terms.keys()),
        }
        differences = "; ".join(f"{how} {_named(ids)}" for how, ids in detail.items() if ids)
        return _excluded(
            candidate.id,
            "incompatible_case_definition",
            f"Its cases are not the latest evaluation's: {differences}",
            detail,
        )
    if candidate.rubric != canonical.rubric:
        changed = [p for p in _RUBRIC_PARTS if candidate.rubric[p] != canonical.rubric[p]]
        parts = " and ".join(_RUBRIC_PARTS[part] for part in changed)
        return _excluded(
            candidate.id,
            "incompatible_rubric",
            f"It was judged differently from the latest evaluation: another {parts}",
            {"changed": changed},
        )
    if candidate.pass_threshold != canonical.pass_threshold:
        return _excluded(
            candidate.id,
            "incompatible_threshold",
            f"Its cases pass at {candidate.pass_threshold}, and the latest evaluation's at "
            f"{canonical.pass_threshold}",
            {"pass_threshold": candidate.pass_threshold, "expected": canonical.pass_threshold},
        )
    return None


def _named(case_ids: list[str]) -> str:
    """The first few ids, and how many more there are."""
    more = len(case_ids) - _NAMED_CASES
    return ", ".join(case_ids[:_NAMED_CASES]) + (f" and {more} more" if more > 0 else "")


# --------------------------------------------------------------------------- #
# What is returned
# --------------------------------------------------------------------------- #


def _canonical_json(value: Any) -> str:
    """The same text for the same value, however its keys were ordered."""
    return json.dumps(value, sort_keys=True, default=str)


def _fingerprint(value: Any) -> str:
    """A short stable id for ``value``, the length a suite's fingerprint is."""
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()[:16]


def _source(suite_name: str, canonical: _Candidate) -> dict[str, Any]:
    """The terms every compatible evaluation shares, and the evaluation that set them."""
    return {
        "suite_name": suite_name,
        "definition_fingerprint": _fingerprint(canonical.definitions),
        "case_ids": list(canonical.definitions),
        "pass_threshold": canonical.pass_threshold,
        "rubric_fingerprint": _fingerprint(canonical.rubric),
        "canonical_evaluation_id": canonical.id,
    }


def _entry(candidate: _Candidate, case_ids: list[str]) -> dict[str, Any]:
    """A compatible evaluation: its cases in the canonical order, and how many came out how."""
    cases = [_case(case_id, candidate.results.get(case_id)) for case_id in case_ids]
    counts = Counter(case["outcome"] for case in cases)
    return {
        "evaluation_id": candidate.id,
        "ts": candidate.ts,
        "arm": candidate.arm,
        "status": candidate.status,
        "repeats": candidate.repeats,
        "cases": cases,
        "counts": {outcome: counts[outcome] for outcome in (*_DECIDED, "error", "missing")},
    }


def _case(case_id: str, result: dict[str, Any] | None) -> dict[str, Any]:
    """How one case came out in one evaluation.

    ``passed`` and ``failed`` are the result's own verdicts. Any other status is an
    ``error``: the case has a result and no verdict. ``missing`` is no result at all.
    ``status`` keeps what was stored, so ``judge_error`` can still be told from ``error``.
    """
    if result is None:
        result, outcome = {}, "missing"
    else:
        outcome = result.get("status") if result.get("status") in _DECIDED else "error"
    case = {
        "id": case_id,
        "outcome": outcome,
        "status": result.get("status"),
        "score": result.get("score"),
        "scores": result.get("scores") or [],
        "repeats": result.get("repeats") or [],
        "run_ids": result.get("run_ids") or [],
    }
    if result.get("error") is not None:
        case["error"] = result["error"]
    return case


def _arms(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every arm among the compatible evaluations, in the order each first ran.

    Evaluations that were never tagged with an arm are together under ``None``, which
    cannot be chosen.
    """
    by_arm: dict[str | None, list[str | None]] = {}
    for entry in entries:
        by_arm.setdefault(entry["arm"], []).append(entry["evaluation_id"])
    return [
        {"arm": arm, "evaluations": evaluation_ids, "count": len(evaluation_ids)}
        for arm, evaluation_ids in by_arm.items()
    ]


def _pair(
    entries: list[dict[str, Any]],
    case_ids: list[str],
    suite_name: str,
    reference_arm: str,
    candidate_arm: str,
) -> dict[str, Any]:
    """The two arms' outcomes side by side, one row per case, one entry per evaluation."""
    reference = [entry for entry in entries if entry["arm"] == reference_arm]
    candidate = [entry for entry in entries if entry["arm"] == candidate_arm]
    unknown = [
        arm for arm, ran in ((reference_arm, reference), (candidate_arm, candidate)) if not ran
    ]
    if unknown:
        raise OptimizeError(
            f"No compatible evaluation of {suite_name} in this window ran as: {', '.join(unknown)}",
            detail={
                "unknown": unknown,
                "arms": [arm["arm"] for arm in _arms(entries) if arm["arm"] is not None],
            },
            code="optimize_unknown_arm",
        )

    one_each = len(reference) == 1 and len(candidate) == 1
    cases = []
    for index, case_id in enumerate(case_ids):
        sides = {
            side: [
                {"evaluation_id": entry["evaluation_id"], **entry["cases"][index]} for entry in ran
            ]
            for side, ran in (("reference", reference), ("candidate", candidate))
        }
        decided = all(
            row["outcome"] in _DECIDED for row in (*sides["reference"], *sides["candidate"])
        )
        cases.append({"id": case_id, **sides, "paired": one_each and decided})
    return {
        "reference_arm": reference_arm,
        "candidate_arm": candidate_arm,
        "reference_evaluations": [entry["evaluation_id"] for entry in reference],
        "candidate_evaluations": [entry["evaluation_id"] for entry in candidate],
        "cases": cases,
        "paired_cases": sum(case["paired"] for case in cases),
    }
