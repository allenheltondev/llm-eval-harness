"""Selecting the evaluation history an optimization can build on.

An optimization compares a *reference* arm against a *candidate* arm over the
same suite, so it may only read evaluations that asked the same questions and
were graded the same way. :func:`select_compatible_history` is the pure
selector: given stored evaluations, a suite name and a date window, it returns
the compatible history, every exclusion with its reason, the arms present, and
-- when both arms are named -- the per-case pairing.

What makes two evaluations compatible
--------------------------------------
After the exclusions below, the **latest** completed evaluation of the suite in
the window is *canonical*: it fixes the case definitions, the rubric and
``config.suite.pass_threshold`` every other evaluation is measured against.

- **Case identity** is the case ``id``; order is irrelevant. A case's
  *definition* is every field it carries except ``category`` -- including
  fields this module does not know -- and the case-id sets must match exactly.
- **Rubric identity** is ``config.rubric`` plus the grader's ``provider``,
  ``model_id`` and ``system_prompt``, plus ``panel`` when present.
- **Arm identity** is ``config.arm.name``. The run config's model and system
  prompt, ``repeats``, case ``category`` and tags/holdout labels are meant to
  differ between arms and never affect compatibility; ``config.schema_version``
  and ``config.suite.format_version`` are ignored.

Exclusions, in the order they are tested (the first match wins, one entry per
evaluation): ``restricted`` (another user's evaluation, hidden without leaking
its id), ``not_suite``, ``different_suite``, ``outside_window`` (window bounds
are inclusive), ``incomplete`` (status not ``completed`` or no result),
``malformed`` (unreadable, empty or duplicate case ids, or a non-numeric
threshold), then ``incompatible_case_definition``, ``incompatible_rubric`` and
``incompatible_threshold`` against the canonical evaluation. The returned
``exclusions`` list follows the order the evaluations were given in.

Interpretation calls the contract leaves open, settled here:

- An evaluation whose ``ts`` is missing or unparseable cannot be placed in the
  window or ordered, so it is excluded as ``malformed``.
- A ``config`` or ``config.suite`` that is not a mapping reads as absent, so
  the evaluation is excluded as ``different_suite``: the suite-name check
  precedes the ``malformed`` checks.
- ``malformed`` reads the *definition* side (``config.suite.cases`` and
  ``config.suite.pass_threshold``); irregular entries in ``result.cases``
  degrade to ``missing`` outcomes rather than excluding the evaluation.
- A missing case reports ``status``/``score`` as ``None`` and empty
  ``scores``/``repeats``/``run_ids``; ``error`` appears only when the stored
  case carries one.
- ``ts`` and the window bounds are echoed as given (a datetime as its ISO
  string, a string unchanged); comparisons happen in UTC, naive datetimes
  read as UTC.
- Ties on ``ts`` break by evaluation id, for canonical selection and ordering
  alike.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from nimbus.errors import AppError

#: Outcomes that count as decided, on either side of a pairing.
_DECIDED = ("passed", "failed")


class OptimizeError(AppError):
    """A history selection that cannot be made, and why."""

    status_code = 400
    code = "optimize_failed"


# --------------------------------------------------------------------------- #
# Reading stored values defensively
# --------------------------------------------------------------------------- #


def _mapping(value: Any) -> dict[str, Any]:
    """``value`` as a dict, or ``{}`` when it is not one."""
    return value if isinstance(value, dict) else {}


def _parse_when(value: Any, *, bound: bool) -> datetime | None:
    """A window bound or a timestamp as an aware UTC datetime; ``None`` stays ``None``.

    A *bound* that is neither a datetime nor an ISO string raises
    :class:`OptimizeError`; a *timestamp* that will not parse returns ``None``
    so the caller can exclude the evaluation as malformed. Naive datetimes read
    as UTC so naive and aware values compare cleanly.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            if bound:
                raise OptimizeError(
                    f"The window bound {value!r} is not an ISO datetime",
                    code="optimize_window_invalid",
                ) from None
            return None
    elif bound:
        raise OptimizeError(
            f"The window bound {value!r} is not a datetime or ISO string",
            code="optimize_window_invalid",
        )
    else:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _echo_when(value: Any) -> Any:
    """A datetime or ISO string as it appears in the JSON-able result."""
    return value.isoformat() if isinstance(value, datetime) else value


def _arm_name(config: dict[str, Any]) -> Any:
    """The evaluation's arm identity: ``config.arm.name``, ``None`` when untagged."""
    return _mapping(config.get("arm")).get("name")


# --------------------------------------------------------------------------- #
# The canonical definition
# --------------------------------------------------------------------------- #


def _case_definition(case: dict[str, Any]) -> dict[str, Any]:
    """Every field a case carries except ``category`` -- unknown fields included."""
    return {key: value for key, value in case.items() if key != "category"}


def _definitions(suite: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Per case id, the case's definition, from a validated ``config.suite``."""
    return {case["id"]: _case_definition(case) for case in suite["cases"] if isinstance(case, dict)}


def _rubric_identity(config: dict[str, Any]) -> dict[str, Any]:
    """What grading looked like: the rubric, the grader, and the panel if present."""
    grader = _mapping(config.get("grader"))
    return {
        "rubric": config.get("rubric"),
        "grader": {
            "provider": grader.get("provider"),
            "model_id": grader.get("model_id"),
            "system_prompt": grader.get("system_prompt"),
        },
        "panel": config.get("panel"),
    }


def _fingerprint(payload: Any) -> str:
    """A short stable id for a JSON payload, key order and case order aside."""
    raw = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _malformed_problem(suite: dict[str, Any]) -> str | None:
    """Why a suite's stored definition is unusable, or ``None`` when it is sound.

    Case ids must be readable, non-empty and distinct, the case list non-empty,
    and ``pass_threshold`` numeric (a boolean is not a number here).
    """
    cases = suite.get("cases")
    if not isinstance(cases, list) or not cases:
        return "the suite's cases are missing or empty"
    ids: list[Any] = []
    for case in cases:
        case_id = case.get("id") if isinstance(case, dict) else None
        if not isinstance(case_id, str) or not case_id:
            return f"a case id is unreadable or empty: {case_id!r}"
        ids.append(case_id)
    duplicates = sorted({case_id for case_id in ids if ids.count(case_id) > 1})
    if duplicates:
        return "duplicate case ids: " + ", ".join(duplicates)
    threshold = suite.get("pass_threshold")
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
        return f"pass_threshold is not numeric: {threshold!r}"
    return None


# --------------------------------------------------------------------------- #
# One evaluation's line in the preview
# --------------------------------------------------------------------------- #


def _outcome(status: Any) -> str:
    """The outcome a stored case status means; anything undecided is an error."""
    if status == "passed":
        return "passed"
    if status == "failed":
        return "failed"
    return "error"


def _case_entry(case_id: str, stored: dict[str, Any] | None) -> dict[str, Any]:
    """One case's line: its outcome, the stored status preserved, its own repeats.

    ``stored`` is the case's entry in ``result.cases``; ``None`` means the
    result never mentioned the case, which is a ``missing`` outcome and does
    not exclude the evaluation.
    """
    if stored is None:
        return {
            "id": case_id,
            "outcome": "missing",
            "status": None,
            "score": None,
            "scores": [],
            "repeats": [],
            "run_ids": [],
        }
    entry: dict[str, Any] = {
        "id": case_id,
        "outcome": _outcome(stored.get("status")),
        "status": stored.get("status"),
        "score": stored.get("score"),
        "scores": stored.get("scores"),
        "repeats": stored.get("repeats"),
        "run_ids": stored.get("run_ids"),
    }
    if stored.get("error") is not None:
        entry["error"] = stored["error"]
    return entry


def _result_cases(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The result's cases by id; irregular entries are skipped, first wins."""
    cases = result.get("cases")
    if not isinstance(cases, list):
        return {}
    by_id: dict[str, dict[str, Any]] = {}
    for case in cases:
        if isinstance(case, dict) and isinstance(case.get("id"), str):
            by_id.setdefault(case["id"], case)
    return by_id


def _compatible_entry(
    evaluation: dict[str, Any], *, case_ids: list[str], config: dict[str, Any]
) -> dict[str, Any]:
    """One compatible evaluation: its arm, its cases in canonical order, its counts."""
    suite = _mapping(config.get("suite"))
    stored = _result_cases(_mapping(evaluation.get("result")))
    cases = [_case_entry(case_id, stored.get(case_id)) for case_id in case_ids]
    counts = {"passed": 0, "failed": 0, "error": 0, "missing": 0}
    for case in cases:
        counts[case["outcome"]] += 1
    return {
        "evaluation_id": evaluation.get("id"),
        "ts": _echo_when(evaluation.get("ts")),
        "arm": _arm_name(config),
        "status": evaluation.get("status"),
        "repeats": suite.get("repeats"),
        "cases": cases,
        "counts": counts,
    }


# --------------------------------------------------------------------------- #
# The selection
# --------------------------------------------------------------------------- #


def select_compatible_history(
    evaluations: list[dict[str, Any]] | None,
    *,
    suite_name: str,
    since: Any = None,
    until: Any = None,
    reference_arm: str | None = None,
    candidate_arm: str | None = None,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """The stored history of ``suite_name`` an optimization may build on.

    Returns a JSON-able preview: ``source`` (the canonical definition, or
    ``None`` when nothing is compatible), ``window``, ``compatible`` (ascending
    by ``ts``), ``exclusions`` (one entry per excluded evaluation, with its
    reason, in the order the evaluations were given), ``arms`` (every compatible
    arm) and, when both arms are named, ``paired``. Raises
    :class:`OptimizeError` -- with ``.code`` one of ``optimize_window_inverted``,
    ``optimize_window_invalid``, ``optimize_arm_selection_incomplete``,
    ``optimize_same_arm`` or ``optimize_unknown_arm`` -- for a request that
    cannot be answered. With neither arm named and no compatible history the
    preview is empty, which is not an error.
    """
    since_ts = _parse_when(since, bound=True)
    until_ts = _parse_when(until, bound=True)
    if since_ts is not None and until_ts is not None and since_ts > until_ts:
        raise OptimizeError(
            f"The window is inverted: since {since!r} is after until {until!r}",
            code="optimize_window_inverted",
        )
    if (reference_arm is None) != (candidate_arm is None):
        raise OptimizeError(
            "Name both a reference arm and a candidate arm, or neither",
            code="optimize_arm_selection_incomplete",
        )
    if reference_arm is not None and reference_arm == candidate_arm:
        raise OptimizeError(
            f"The reference and candidate arms are both {reference_arm!r}",
            code="optimize_same_arm",
        )

    # One exclusion entry per evaluation, kept by input position so the
    # returned list follows the order the evaluations were given in.
    exclusions: dict[int, dict[str, Any]] = {}
    survivors: list[dict[str, Any]] = []

    def exclude(
        position: int, evaluation_id: Any, reason: str, message: str, detail: Any = None
    ) -> None:
        entry: dict[str, Any] = {
            "evaluation_id": evaluation_id,
            "reason": reason,
            "message": message,
        }
        if detail is not None:
            entry["detail"] = detail
        exclusions[position] = entry

    for position, evaluation in enumerate(evaluations or []):
        if not isinstance(evaluation, dict):
            exclude(position, None, "malformed", "The stored evaluation is not a mapping")
            continue
        evaluation_id = evaluation.get("id")
        config = _mapping(evaluation.get("config"))

        # Restricted first: another user's evaluation leaks nothing, not even
        # which of the other reasons would have applied to it.
        owner = config.get("user")
        if viewer_user is not None and owner is not None and owner != viewer_user:
            exclude(
                position,
                None,
                "restricted",
                "An evaluation in this window belongs to another user; "
                "its id and results are hidden",
            )
            continue

        kind = evaluation.get("kind")
        if kind != "suite":
            exclude(
                position,
                evaluation_id,
                "not_suite",
                f"Not a suite evaluation (kind: {kind!r})",
                {"kind": kind},
            )
            continue

        suite = _mapping(config.get("suite"))
        name = suite.get("name")
        if name != suite_name:
            exclude(
                position,
                evaluation_id,
                "different_suite",
                f"Belongs to suite {name!r}, not {suite_name!r}",
                {"suite_name": name},
            )
            continue

        ts = _parse_when(evaluation.get("ts"), bound=False)
        if ts is None:
            exclude(
                position,
                evaluation_id,
                "malformed",
                f"The evaluation has no readable timestamp: {evaluation.get('ts')!r}",
            )
            continue
        if (since_ts is not None and ts < since_ts) or (until_ts is not None and ts > until_ts):
            exclude(
                position,
                evaluation_id,
                "outside_window",
                f"Finished at {_echo_when(evaluation.get('ts'))}, outside the window",
                {"ts": _echo_when(evaluation.get("ts"))},
            )
            continue

        status = evaluation.get("status")
        if status != "completed":
            exclude(
                position,
                evaluation_id,
                "incomplete",
                f"Status is {status!r}, not 'completed'",
                {"status": status},
            )
            continue
        if not isinstance(evaluation.get("result"), dict):
            exclude(position, evaluation_id, "incomplete", "Completed but stored no result")
            continue

        problem = _malformed_problem(suite)
        if problem is not None:
            exclude(position, evaluation_id, "malformed", f"Malformed suite definition: {problem}")
            continue

        survivors.append(
            {
                "position": position,
                "evaluation": evaluation,
                "id": evaluation_id,
                "ts": ts,
                "config": config,
                "suite": suite,
            }
        )

    window = {"since": _echo_when(since), "until": _echo_when(until)}

    if not survivors:
        if reference_arm is not None:
            raise OptimizeError(
                f"No compatible evaluation of {suite_name!r} carries the arm {reference_arm!r}",
                detail={"arm": reference_arm},
                code="optimize_unknown_arm",
            )
        return {
            "source": None,
            "window": window,
            "compatible": [],
            "exclusions": [exclusions[position] for position in sorted(exclusions)],
            "arms": [],
        }

    # The latest survivor fixes the canonical definition; ties break by id.
    survivors.sort(key=lambda item: (item["ts"], str(item["id"])))
    canonical = survivors[-1]
    canonical_config = canonical["config"]
    canonical_suite = canonical["suite"]
    case_ids = [case["id"] for case in canonical_suite["cases"]]
    canonical_definitions = _definitions(canonical_suite)
    canonical_rubric = _rubric_identity(canonical_config)
    canonical_threshold = canonical_suite.get("pass_threshold")

    compatible: list[dict[str, Any]] = []
    for item in survivors:
        evaluation, config, suite = item["evaluation"], item["config"], item["suite"]
        if item is not canonical:
            definitions = _definitions(suite)
            if set(definitions) != set(canonical_definitions) or any(
                definitions[case_id] != canonical_definitions[case_id] for case_id in definitions
            ):
                differing = sorted(
                    case_id
                    for case_id in set(definitions) | set(canonical_definitions)
                    if definitions.get(case_id) != canonical_definitions.get(case_id)
                )
                exclude(
                    item["position"],
                    item["id"],
                    "incompatible_case_definition",
                    "Its case definitions differ from the canonical evaluation "
                    f"{canonical['id']!r}",
                    {"cases": differing},
                )
                continue
            rubric = _rubric_identity(config)
            if rubric != canonical_rubric:
                differing = sorted(
                    part for part in rubric if rubric[part] != canonical_rubric[part]
                )
                exclude(
                    item["position"],
                    item["id"],
                    "incompatible_rubric",
                    "Its rubric or grader differs from the canonical evaluation "
                    f"{canonical['id']!r}",
                    {"differing": differing},
                )
                continue
            threshold = suite.get("pass_threshold")
            if threshold != canonical_threshold:
                exclude(
                    item["position"],
                    item["id"],
                    "incompatible_threshold",
                    f"pass_threshold {threshold!r} differs from the canonical "
                    f"{canonical_threshold!r}",
                    {
                        "pass_threshold": threshold,
                        "canonical_pass_threshold": canonical_threshold,
                    },
                )
                continue
        compatible.append(_compatible_entry(evaluation, case_ids=case_ids, config=config))

    source = {
        "suite_name": suite_name,
        "definition_fingerprint": _fingerprint(canonical_definitions),
        "case_ids": case_ids,
        "pass_threshold": canonical_threshold,
        "rubric_fingerprint": _fingerprint(canonical_rubric),
        "canonical_evaluation_id": canonical["id"],
    }

    by_arm: dict[Any, list[dict[str, Any]]] = {}
    for entry in compatible:
        by_arm.setdefault(entry["arm"], []).append(entry)
    arms = [
        {
            "arm": arm,
            "evaluations": [entry["evaluation_id"] for entry in entries],
            "count": len(entries),
        }
        for arm, entries in sorted(by_arm.items(), key=lambda pair: (pair[0] is None, str(pair[0])))
    ]

    preview: dict[str, Any] = {
        "source": source,
        "window": window,
        "compatible": compatible,
        "exclusions": [exclusions[position] for position in sorted(exclusions)],
        "arms": arms,
    }

    if reference_arm is None:
        return preview

    for arm in (reference_arm, candidate_arm):
        if arm not in by_arm:
            raise OptimizeError(
                f"No compatible evaluation of {suite_name!r} carries the arm {arm!r}",
                detail={"arm": arm},
                code="optimize_unknown_arm",
            )

    reference_entries = by_arm[reference_arm]
    candidate_entries = by_arm[candidate_arm]

    def side(entries: list[dict[str, Any]], case_id: str) -> list[dict[str, Any]]:
        """One arm's case lines for a case, each under its own evaluation."""
        lines: list[dict[str, Any]] = []
        for entry in entries:
            case = next(case for case in entry["cases"] if case["id"] == case_id)
            lines.append({"evaluation_id": entry["evaluation_id"], **case})
        return lines

    paired_cases: list[dict[str, Any]] = []
    paired_ids: list[str] = []
    for case_id in case_ids:
        reference = side(reference_entries, case_id)
        candidate = side(candidate_entries, case_id)
        paired = (
            len(reference) == 1
            and len(candidate) == 1
            and reference[0]["outcome"] in _DECIDED
            and candidate[0]["outcome"] in _DECIDED
        )
        paired_cases.append(
            {"id": case_id, "reference": reference, "candidate": candidate, "paired": paired}
        )
        if paired:
            paired_ids.append(case_id)

    preview["paired"] = {
        "reference_arm": reference_arm,
        "candidate_arm": candidate_arm,
        "reference_evaluations": [entry["evaluation_id"] for entry in reference_entries],
        "candidate_evaluations": [entry["evaluation_id"] for entry in candidate_entries],
        "cases": paired_cases,
        "paired_cases": paired_ids,
    }
    return preview
