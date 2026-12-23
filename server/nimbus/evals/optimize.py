"""Selecting compatible evaluation history for suite optimization.

:func:`select_compatible_history` answers the question the Optimize view asks
before any new run is planned: *which past evaluations of this suite can be
compared with each other?* It is a pure function of the stored evaluations it
is given -- no store, no network, no clock -- so the API, the CLI and tests all
mean the same thing by "compatible".

Compatibility
-------------
After the exclusions below, the latest completed evaluation of the suite in the
window is *canonical*: it fixes the case definitions, the rubric and
``config.suite.pass_threshold`` that every other evaluation is measured against.

* Case identity is the case ``id``; order is irrelevant. A case's *definition*
  is every field except ``category`` (unknown fields included), so a reordered
  or re-categorised suite is still the same suite, and an edited prompt is not.
* Rubric identity is ``config.rubric`` plus the grader's ``provider``,
  ``model_id`` and ``system_prompt``, plus ``panel`` when one is configured.
* Arm identity is ``config.arm.name``. The ``run_config`` model and system
  prompt, ``repeats``, ``category``, tags and holdout labels never affect
  compatibility -- arms are *meant* to differ in model and prompt.
* ``config.schema_version`` and ``config.suite.format_version`` are ignored.

Exclusions, in the order they are applied
-----------------------------------------
``restricted`` (another user's evaluation; reported with ``evaluation_id``
``None`` so nothing about the row leaks), ``not_suite``, ``different_suite``,
``outside_window``, ``incomplete`` (not completed, or no result), ``malformed``
(unreadable/empty/duplicate case ids, non-numeric threshold), then, against the
canonical evaluation, ``incompatible_case_definition``, ``incompatible_rubric``
and ``incompatible_threshold``.

Outcomes
--------
Each compatible evaluation lists every canonical case with an ``outcome``:
``passed``/``failed`` for decided cases, ``error`` for statuses ``error`` and
``judge_error`` (the status itself is preserved), and ``missing`` for a case
absent from ``result.cases`` -- which never excludes the evaluation. Repeats
and run ids stay under their own evaluation; they are never pooled.

Interpretive choices (where the issue text left room)
-----------------------------------------------------
* Naive datetimes are read as UTC; aware ones are converted to UTC for
  comparison. Window bounds and ``ts`` echo back as given (strings) or as
  ``isoformat()`` (datetimes).
* An unreadable or missing ``ts`` excludes the row as ``malformed``; the issue
  enumerates malformed triggers for case ids and threshold only.
* A result that is present but unreadable yields no case entries, so every case
  reports ``missing`` rather than the evaluation being excluded.
* Any case status other than ``passed``/``failed`` buckets as ``error``.
* An empty ``panel`` counts as no panel; a missing ``pass_threshold`` is
  non-numeric and therefore ``malformed``.
* ``arms[].evaluations`` lists the arm's evaluation ids (ascending ``ts``) and
  ``arms[].count`` is their number; ``paired.paired_cases`` counts the cases
  whose ``paired`` flag is true. Case lists follow the canonical evaluation's
  case order (``source.case_ids``).
* Unparseable window bounds raise :class:`OptimizeError` with code
  ``optimize_window_invalid``; the issue names only the four ``optimize_*``
  codes below.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from nimbus.errors import AppError

#: Case statuses that mean the case was decided one way or the other.
_DECIDED = ("passed", "failed")


class OptimizeError(AppError):
    """A history selection that cannot be made, and why."""

    status_code = 400
    code = "optimize_failed"


@dataclass
class _Survivor:
    """One evaluation that passed every pre-canonical exclusion."""

    index: int
    evaluation_id: Any
    ts: datetime
    ts_out: Any
    arm: Any
    status: Any
    repeats: Any
    threshold: Any
    case_order: list[str]
    definitions: dict[str, dict[str, Any]]
    rubric: dict[str, Any]
    result_cases: dict[str, dict[str, Any]]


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
    """Select the stored evaluations of ``suite_name`` that can be compared.

    ``evaluations`` are stored-evaluation dicts (``{id, ts, kind, status,
    config, result}``); the function reads only what it is given. ``since`` and
    ``until`` bound the window on ``ts`` inclusively and may be datetimes or ISO
    strings. ``viewer_user`` hides other users' evaluations (see the module
    docstring). With both ``reference_arm`` and ``candidate_arm``, the result
    gains a ``paired`` block comparing the two arms case by case.

    Returns a JSON-able dict: ``source`` (the canonical definition, or ``None``
    when nothing survived), ``window``, ``compatible`` (ascending ``ts``),
    ``exclusions`` (input order, each with a ``reason``), ``arms`` and, when
    both arms were given, ``paired``.

    Raises :class:`OptimizeError` with ``code`` ``optimize_window_inverted``
    (``since > until``), ``optimize_arm_selection_incomplete`` (exactly one
    arm), ``optimize_same_arm`` (both arms equal) or ``optimize_unknown_arm``
    (a selected arm has no compatible evaluation).
    """
    since_dt, since_out = _window_bound(since, "since")
    until_dt, until_out = _window_bound(until, "until")
    if since_dt is not None and until_dt is not None and since_dt > until_dt:
        raise OptimizeError(
            f"`since` ({since_out!r}) is later than `until` ({until_out!r})",
            detail={"since": since_out, "until": until_out},
            code="optimize_window_inverted",
        )
    if (reference_arm is None) != (candidate_arm is None):
        raise OptimizeError(
            "pass both `reference_arm` and `candidate_arm`, or neither",
            detail={"reference_arm": reference_arm, "candidate_arm": candidate_arm},
            code="optimize_arm_selection_incomplete",
        )
    if reference_arm is not None and reference_arm == candidate_arm:
        raise OptimizeError(
            f"the reference and candidate arms are both {reference_arm!r}",
            detail={"arm": reference_arm},
            code="optimize_same_arm",
        )

    exclusions: list[tuple[int, dict[str, Any]]] = []
    survivors: list[_Survivor] = []
    for index, entry in enumerate(evaluations):
        screened = _screen(
            entry,
            index,
            suite_name=suite_name,
            since=since_dt,
            until=until_dt,
            viewer_user=viewer_user,
        )
        if isinstance(screened, _Survivor):
            survivors.append(screened)
        else:
            exclusions.append((index, screened))

    if survivors:
        canonical = max(survivors, key=lambda s: (s.ts, s.index))
        kept: list[_Survivor] = []
        for survivor in survivors:
            exclusion = _incompatibility(survivor, canonical)
            if exclusion is None:
                kept.append(survivor)
            else:
                exclusions.append((survivor.index, exclusion))
        ordered = sorted(kept, key=lambda s: s.ts)
        compatible = [_compatible_entry(s, canonical) for s in ordered]
        source: dict[str, Any] | None = {
            "suite_name": suite_name,
            "definition_fingerprint": _fingerprint(canonical.definitions),
            "case_ids": list(canonical.case_order),
            "pass_threshold": canonical.threshold,
            "rubric_fingerprint": _fingerprint(canonical.rubric),
            "canonical_evaluation_id": canonical.evaluation_id,
        }
    else:
        compatible = []
        source = None

    paired: dict[str, Any] | None = None
    if reference_arm is not None and candidate_arm is not None:
        case_ids = source["case_ids"] if source is not None else []
        paired = _paired(
            compatible,
            case_ids,
            reference_arm=reference_arm,
            candidate_arm=candidate_arm,
        )

    result: dict[str, Any] = {
        "source": source,
        "window": {"since": since_out, "until": until_out},
        "compatible": compatible,
        "exclusions": [entry for _, entry in sorted(exclusions, key=lambda item: item[0])],
        "arms": _arms(compatible),
    }
    if paired is not None:
        result["paired"] = paired
    return result


def _screen(
    entry: Any,
    index: int,
    *,
    suite_name: str,
    since: datetime | None,
    until: datetime | None,
    viewer_user: str | None,
) -> _Survivor | dict[str, Any]:
    """The survivor record for an evaluation, or its exclusion entry."""
    if not isinstance(entry, dict):
        return _exclusion(None, "malformed", "The evaluation entry is not an object")
    evaluation_id = entry.get("id")
    config = entry.get("config")
    if not isinstance(config, dict):
        config = {}

    if viewer_user is not None:
        owner = config.get("user")
        if owner is not None and owner != viewer_user:
            # Nothing about the row may leak: no id, no kind, no outcome.
            return _exclusion(
                None, "restricted", "This evaluation belongs to a different user"
            )

    kind = entry.get("kind")
    if kind != "suite":
        return _exclusion(evaluation_id, "not_suite", f"Kind is {kind!r}, not 'suite'")

    suite = config.get("suite")
    if not isinstance(suite, dict):
        suite = {}
    name = suite.get("name")
    if name != suite_name:
        return _exclusion(
            evaluation_id, "different_suite", f"Ran suite {name!r}, not {suite_name!r}"
        )

    raw_ts = entry.get("ts")
    try:
        parsed_ts = _coerce_instant(raw_ts)
    except ValueError:
        parsed_ts = None
    if parsed_ts is None:
        return _exclusion(
            evaluation_id, "malformed", "The timestamp is missing or unreadable"
        )
    ts = _as_utc(parsed_ts)
    if (since is not None and ts < since) or (until is not None and ts > until):
        return _exclusion(
            evaluation_id, "outside_window", "The evaluation is outside the requested window"
        )

    status = entry.get("status")
    if status != "completed":
        return _exclusion(
            evaluation_id, "incomplete", f"Status is {status!r}, not 'completed'"
        )
    result = entry.get("result")
    if result is None:
        return _exclusion(evaluation_id, "incomplete", "No result was stored")

    problem = _config_problem(suite)
    if problem is not None:
        return _exclusion(evaluation_id, "malformed", problem)

    definitions: dict[str, dict[str, Any]] = {}
    case_order: list[str] = []
    for case in suite["cases"]:
        case_id = case["id"]
        case_order.append(case_id)
        definitions[case_id] = {
            key: value for key, value in case.items() if key != "category"
        }

    result_cases: dict[str, dict[str, Any]] = {}
    stored_cases = result.get("cases") if isinstance(result, dict) else None
    if isinstance(stored_cases, list):
        for stored in stored_cases:
            if not isinstance(stored, dict):
                continue
            case_id = stored.get("id")
            if isinstance(case_id, str) and case_id and case_id not in result_cases:
                result_cases[case_id] = stored

    arm_tag = config.get("arm")
    arm = arm_tag.get("name") if isinstance(arm_tag, dict) else None
    return _Survivor(
        index=index,
        evaluation_id=evaluation_id,
        ts=ts,
        ts_out=_echo_instant(raw_ts),
        arm=arm,
        status=status,
        repeats=suite.get("repeats"),
        threshold=suite.get("pass_threshold"),
        case_order=case_order,
        definitions=definitions,
        rubric=_rubric_identity(config),
        result_cases=result_cases,
    )


def _config_problem(suite: dict[str, Any]) -> str | None:
    """Why a stored suite config is malformed, or ``None`` when it is readable."""
    cases = suite.get("cases")
    if not isinstance(cases, list) or not cases:
        return "No cases are stored, or the case list is unreadable"
    seen: set[str] = set()
    for case in cases:
        if not isinstance(case, dict):
            return "A case entry is not an object"
        case_id = case.get("id")
        if not isinstance(case_id, str) or not case_id:
            return "A case id is missing or empty"
        if case_id in seen:
            return f"Case id {case_id!r} appears more than once"
        seen.add(case_id)
    threshold = suite.get("pass_threshold")
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
        return "pass_threshold is not a number"
    return None


def _incompatibility(survivor: _Survivor, canonical: _Survivor) -> dict[str, Any] | None:
    """The exclusion entry for a survivor the canonical evaluation rules out."""
    if survivor is canonical:
        return None
    if set(survivor.definitions) != set(canonical.definitions) or any(
        survivor.definitions[case_id] != canonical.definitions[case_id]
        for case_id in canonical.definitions
    ):
        differing = sorted(
            case_id
            for case_id in set(survivor.definitions) | set(canonical.definitions)
            if survivor.definitions.get(case_id) != canonical.definitions.get(case_id)
        )
        return _exclusion(
            survivor.evaluation_id,
            "incompatible_case_definition",
            "Case definitions differ from the canonical evaluation",
            detail={"case_ids": differing},
        )
    if survivor.rubric != canonical.rubric:
        return _exclusion(
            survivor.evaluation_id,
            "incompatible_rubric",
            "The rubric or grader differs from the canonical evaluation",
        )
    if survivor.threshold != canonical.threshold:
        return _exclusion(
            survivor.evaluation_id,
            "incompatible_threshold",
            f"pass_threshold {survivor.threshold!r} differs from the canonical "
            f"{canonical.threshold!r}",
            detail={"canonical": canonical.threshold, "actual": survivor.threshold},
        )
    return None


def _compatible_entry(survivor: _Survivor, canonical: _Survivor) -> dict[str, Any]:
    """One entry of ``compatible``: the evaluation's cases in canonical order."""
    cases: list[dict[str, Any]] = []
    counts = {"passed": 0, "failed": 0, "error": 0, "missing": 0}
    for case_id in canonical.case_order:
        stored = survivor.result_cases.get(case_id)
        if stored is None:
            cases.append(
                {
                    "id": case_id,
                    "outcome": "missing",
                    "status": None,
                    "score": None,
                    "scores": [],
                    "repeats": [],
                    "run_ids": [],
                }
            )
            counts["missing"] += 1
            continue
        status = stored.get("status")
        outcome = status if status in _DECIDED else "error"
        entry: dict[str, Any] = {
            "id": case_id,
            "outcome": outcome,
            "status": status,
            "score": stored.get("score"),
            "scores": _as_list(stored.get("scores")),
            "repeats": _as_list(stored.get("repeats")),
            "run_ids": _as_list(stored.get("run_ids")),
        }
        if stored.get("error") is not None:
            entry["error"] = stored["error"]
        cases.append(entry)
        counts[outcome] += 1
    return {
        "evaluation_id": survivor.evaluation_id,
        "ts": survivor.ts_out,
        "arm": survivor.arm,
        "status": survivor.status,
        "repeats": survivor.repeats,
        "cases": cases,
        "counts": counts,
    }


def _arms(compatible: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every arm with a compatible evaluation; named arms A-Z, unnamed last."""
    groups: dict[Any, list[Any]] = {}
    for entry in compatible:
        groups.setdefault(entry["arm"], []).append(entry["evaluation_id"])
    return [
        {"arm": arm, "evaluations": ids, "count": len(ids)}
        for arm, ids in sorted(groups.items(), key=lambda item: (item[0] is None, str(item[0])))
    ]


def _paired(
    compatible: list[dict[str, Any]],
    case_ids: list[str],
    *,
    reference_arm: str,
    candidate_arm: str,
) -> dict[str, Any]:
    """The ``paired`` block comparing the two selected arms case by case."""
    reference_ids = [e["evaluation_id"] for e in compatible if e["arm"] == reference_arm]
    if not reference_ids:
        raise OptimizeError(
            f"No compatible evaluation carries the reference arm {reference_arm!r}",
            detail={"arm": reference_arm, "role": "reference"},
            code="optimize_unknown_arm",
        )
    candidate_ids = [e["evaluation_id"] for e in compatible if e["arm"] == candidate_arm]
    if not candidate_ids:
        raise OptimizeError(
            f"No compatible evaluation carries the candidate arm {candidate_arm!r}",
            detail={"arm": candidate_arm, "role": "candidate"},
            code="optimize_unknown_arm",
        )
    by_id = {entry["evaluation_id"]: entry for entry in compatible}
    case_maps = {
        evaluation_id: {case["id"]: case for case in by_id[evaluation_id]["cases"]}
        for evaluation_id in reference_ids + candidate_ids
    }
    cases: list[dict[str, Any]] = []
    paired_count = 0
    for case_id in case_ids:
        reference = [
            {"evaluation_id": evaluation_id, **case_maps[evaluation_id][case_id]}
            for evaluation_id in reference_ids
        ]
        candidate = [
            {"evaluation_id": evaluation_id, **case_maps[evaluation_id][case_id]}
            for evaluation_id in candidate_ids
        ]
        is_paired = (
            len(reference) == 1
            and len(candidate) == 1
            and reference[0]["outcome"] in _DECIDED
            and candidate[0]["outcome"] in _DECIDED
        )
        cases.append(
            {"id": case_id, "reference": reference, "candidate": candidate, "paired": is_paired}
        )
        if is_paired:
            paired_count += 1
    return {
        "reference_arm": reference_arm,
        "candidate_arm": candidate_arm,
        "reference_evaluations": reference_ids,
        "candidate_evaluations": candidate_ids,
        "cases": cases,
        "paired_cases": paired_count,
    }


def _rubric_identity(config: dict[str, Any]) -> dict[str, Any]:
    """What makes two evaluations' grading the same: rubric, grader, panel."""
    grader = config.get("grader")
    if not isinstance(grader, dict):
        grader = {}
    identity: dict[str, Any] = {
        "rubric": config.get("rubric"),
        "grader": {
            "provider": grader.get("provider"),
            "model_id": grader.get("model_id"),
            "system_prompt": grader.get("system_prompt"),
        },
    }
    panel = config.get("panel")
    if panel:
        # An empty panel is no panel.
        identity["panel"] = panel
    return identity


def _coerce_instant(value: Any) -> datetime | None:
    """A datetime or ISO string read as a datetime; ``None`` for ``None``.

    Raises :class:`ValueError` for anything else.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return datetime.fromisoformat(value)
    raise ValueError(f"not a datetime or ISO string: {value!r}")


def _as_utc(value: datetime) -> datetime:
    """Aware UTC; a naive datetime is read as UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _echo_instant(value: Any) -> Any:
    """The JSON-able echo of an instant: strings as given, datetimes as ISO."""
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _window_bound(value: Any, name: str) -> tuple[datetime | None, Any]:
    """The comparison form and the output echo of a window bound."""
    if value is None:
        return None, None
    try:
        parsed = _coerce_instant(value)
    except ValueError:
        raise OptimizeError(
            f"`{name}` is not a datetime or ISO string: {value!r}",
            detail={name: str(value)},
            code="optimize_window_invalid",
        ) from None
    return _as_utc(parsed), _echo_instant(value)


def _exclusion(
    evaluation_id: Any, reason: str, message: str, detail: Any = None
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "evaluation_id": evaluation_id,
        "reason": reason,
        "message": message,
    }
    if detail is not None:
        entry["detail"] = detail
    return entry


def _fingerprint(payload: Any) -> str:
    """A stable hash of a JSON-able payload (sorted keys, as ``suite_fingerprint``)."""
    blob = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []
