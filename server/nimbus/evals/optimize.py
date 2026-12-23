"""Suite optimization: selecting compatible evaluation history for paired comparison.

Part of #113/#115. Given a suite name and a date window, this module picks the
stored evaluations whose results can be compared side by side: same case
definitions, same rubric and grader, same pass threshold. The latest completed
evaluation in the window fixes the canonical definition; everything else is
checked against it and excluded with a reason when it differs.

Compatibility
-------------
Case identity is ``id``, order irrelevant. A case's *definition* is every field
except ``category`` (including fields this harness does not know about), and
two evaluations are case-compatible only when their case-id sets match exactly
and every definition is equal. Rubric identity is ``config.rubric`` plus the
grader's ``provider``/``model_id``/``system_prompt`` and ``panel`` when present.
Arm identity is ``config.arm.name``; the run config's model and system prompt,
``repeats``, ``category``, tags and holdout labels do not affect compatibility,
and ``config.schema_version`` / ``config.suite.format_version`` are ignored.

What is never pooled
--------------------
Repeats and run ids stay under their own evaluation. A case absent from an
evaluation's ``result.cases`` is ``missing`` -- it does not exclude the
evaluation, and it is not an error or a failure.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from nimbus.errors import AppError


class OptimizeError(AppError):
    """A history selection that cannot be made, and why."""

    status_code = 400
    code = "optimize_failed"


#: Case statuses that mean the case produced a scored verdict.
_DECIDED = ("passed", "failed")


def _parse_ts(value: Any) -> datetime | None:
    """A datetime from a datetime or an ISO string; ``None`` when unparseable.

    Naive datetimes are read as UTC, matching the store, so a naive ``ts``
    and an aware ``since`` still compare instead of raising ``TypeError``.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _iso(value: datetime | None) -> str | None:
    """ISO string form of a datetime, for JSON output."""
    return value.isoformat() if value is not None else None


def _fingerprint(value: Any) -> str:
    """A short stable hash of a JSON-able value."""
    text = json.dumps(value, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _config_of(evaluation: dict[str, Any]) -> dict[str, Any]:
    config = evaluation.get("config")
    return config if isinstance(config, dict) else {}


def _suite_of(evaluation: dict[str, Any]) -> dict[str, Any]:
    suite = _config_of(evaluation).get("suite")
    return suite if isinstance(suite, dict) else {}


def _arm_name(evaluation: dict[str, Any]) -> str | None:
    arm = _config_of(evaluation).get("arm")
    if not isinstance(arm, dict):
        return None
    name = arm.get("name")
    return name if isinstance(name, str) and name else None


def _case_definitions(evaluation: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Map of case id to its definition: every field except ``category``.

    Unknown fields are included -- a definition is the whole case minus its
    category label, so a field this harness adds later still distinguishes
    definitions. Order is irrelevant: the map is keyed by case id.
    """
    definitions: dict[str, dict[str, Any]] = {}
    for case in _suite_of(evaluation).get("cases") or []:
        if not isinstance(case, dict):
            continue
        case_id = case.get("id")
        if not isinstance(case_id, str) or not case_id:
            continue
        definitions[case_id] = {k: v for k, v in case.items() if k != "category"}
    return definitions


def _rubric_identity(evaluation: dict[str, Any]) -> dict[str, Any]:
    """What grades the cases: the rubric, the grader, and the panel if present."""
    config = _config_of(evaluation)
    grader = config.get("grader")
    grader = grader if isinstance(grader, dict) else {}
    identity: dict[str, Any] = {
        "rubric": config.get("rubric"),
        "grader": {
            "provider": grader.get("provider"),
            "model_id": grader.get("model_id"),
            "system_prompt": grader.get("system_prompt"),
        },
    }
    if config.get("panel") is not None:
        identity["panel"] = config["panel"]
    return identity


def _pass_threshold(evaluation: dict[str, Any]) -> float | None:
    """The suite's pass threshold as a float, or ``None`` when not numeric."""
    value = _suite_of(evaluation).get("pass_threshold")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _malformed_message(evaluation: dict[str, Any]) -> str | None:
    """Why this evaluation's suite definition is unreadable, or ``None``."""
    config = evaluation.get("config")
    if not isinstance(config, dict):
        return "config is not an object"
    suite = config.get("suite")
    if not isinstance(suite, dict):
        return "config.suite is not an object"
    cases = suite.get("cases")
    if not isinstance(cases, list) or not cases:
        return "config.suite.cases is empty or not a list"
    seen: set[str] = set()
    for case in cases:
        if not isinstance(case, dict):
            return "a case is not an object"
        case_id = case.get("id")
        if not isinstance(case_id, str) or not case_id:
            return "a case has an unreadable or empty id"
        if case_id in seen:
            return f"duplicate case id {case_id!r}"
        seen.add(case_id)
    if _pass_threshold(evaluation) is None:
        return "config.suite.pass_threshold is not numeric"
    return None


def _in_window(ts: datetime | None, since: datetime | None, until: datetime | None) -> bool:
    """Whether ``ts`` falls inside the inclusive ``[since, until]`` window."""
    if ts is None:
        return False
    try:
        if since is not None and ts < since:
            return False
        if until is not None and ts > until:
            return False
    except TypeError:
        # Naive and aware datetimes cannot be compared; treat as outside.
        return False
    return True


def _exclusion(evaluation_id: Any, reason: str, message: str, detail: Any = None) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "evaluation_id": evaluation_id,
        "reason": reason,
        "message": message,
    }
    if detail is not None:
        entry["detail"] = detail
    return entry


def _case_outcome(status: Any) -> str:
    """The outcome bucket for a result case's status.

    ``passed`` and ``failed`` keep their name; ``error``, ``judge_error`` and
    anything unexpected are all ``error`` -- the status itself is preserved
    alongside the outcome so nothing is lost.
    """
    if status in _DECIDED:
        return str(status)
    return "error"


def _result_cases_by_id(result: Any) -> dict[str, dict[str, Any]]:
    """The result's case entries keyed by case id."""
    if not isinstance(result, dict):
        return {}
    cases = result.get("cases")
    if not isinstance(cases, list):
        return {}
    by_id: dict[str, dict[str, Any]] = {}
    for case in cases:
        if not isinstance(case, dict):
            continue
        case_id = case.get("id")
        if isinstance(case_id, str) and case_id:
            by_id[case_id] = case
    return by_id


def _compatible_entry(evaluation: dict[str, Any]) -> dict[str, Any]:
    """One evaluation's line in the ``compatible`` list."""
    ts = _parse_ts(evaluation.get("ts"))
    result = evaluation.get("result")
    by_id = _result_cases_by_id(result)
    definitions = _case_definitions(evaluation)

    cases: list[dict[str, Any]] = []
    counts = {"passed": 0, "failed": 0, "error": 0, "missing": 0}
    for case_id in sorted(definitions):
        found = by_id.get(case_id)
        if found is None:
            outcome = "missing"
            entry: dict[str, Any] = {
                "id": case_id,
                "outcome": outcome,
                "status": None,
                "score": None,
                "scores": None,
                "repeats": None,
                "run_ids": None,
            }
        else:
            status = found.get("status")
            outcome = _case_outcome(status)
            entry = {
                "id": case_id,
                "outcome": outcome,
                "status": status,
                "score": found.get("score"),
                "scores": found.get("scores"),
                "repeats": found.get("repeats"),
                "run_ids": found.get("run_ids"),
            }
            if found.get("error") is not None:
                entry["error"] = found["error"]
        counts[outcome] += 1
        cases.append(entry)

    # Result cases the definition does not know about still appear, so no
    # outcome is hidden; they are not part of the canonical case set.
    for case_id in sorted(set(by_id) - set(definitions)):
        found = by_id[case_id]
        status = found.get("status")
        outcome = _case_outcome(status)
        entry = {
            "id": case_id,
            "outcome": outcome,
            "status": status,
            "score": found.get("score"),
            "scores": found.get("scores"),
            "repeats": found.get("repeats"),
            "run_ids": found.get("run_ids"),
        }
        if found.get("error") is not None:
            entry["error"] = found["error"]
        counts[outcome] += 1
        cases.append(entry)

    return {
        "evaluation_id": evaluation.get("id"),
        "ts": _iso(ts),
        "arm": _arm_name(evaluation),
        "status": evaluation.get("status"),
        "repeats": _suite_of(evaluation).get("repeats"),
        "cases": cases,
        "counts": counts,
    }


def select_compatible_history(
    evaluations: list[dict[str, Any]],
    *,
    suite_name: str,
    since: Any = None,
    until: Any = None,
    reference_arm: str | None = None,
    candidate_arm: str | None = None,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """Select the stored evaluations of ``suite_name`` whose results compare.

    The latest completed evaluation in the window fixes the canonical case
    definitions, rubric and pass threshold. Every other evaluation is either
    compatible with that canonical definition or excluded with a reason.

    Raises :class:`OptimizeError` with a machine-readable ``code`` for an
    inverted window, an incomplete or ambiguous arm selection, or a selected
    arm with no compatible evaluation.
    """
    since_dt = _parse_ts(since)
    until_dt = _parse_ts(until)

    if since_dt is not None and until_dt is not None and since_dt > until_dt:
        raise OptimizeError(
            "The window's start is after its end",
            detail={"since": _iso(since_dt), "until": _iso(until_dt)},
            code="optimize_window_inverted",
        )

    if (reference_arm is None) != (candidate_arm is None):
        raise OptimizeError(
            "Pick both a reference arm and a candidate arm, or neither",
            detail={"reference_arm": reference_arm, "candidate_arm": candidate_arm},
            code="optimize_arm_selection_incomplete",
        )
    if reference_arm is not None and reference_arm == candidate_arm:
        raise OptimizeError(
            f"The reference and candidate arms are both {reference_arm!r}",
            detail={"arm": reference_arm},
            code="optimize_same_arm",
        )

    # First pass: the exclusions that do not depend on the canonical definition.
    survivors: list[dict[str, Any]] = []
    exclusions: list[dict[str, Any]] = []
    for evaluation in evaluations:
        if not isinstance(evaluation, dict):
            exclusions.append(_exclusion(None, "malformed", "An evaluation is not an object"))
            continue
        evaluation_id = evaluation.get("id")
        config = _config_of(evaluation)

        # Restricted: another user's evaluation is hidden without leaking its id.
        if viewer_user is not None:
            owner = config.get("user")
            if owner is not None and owner != viewer_user:
                exclusions.append(
                    _exclusion(
                        None,
                        "restricted",
                        "An evaluation belongs to a different user and is hidden",
                    )
                )
                continue

        if evaluation.get("kind") != "suite":
            exclusions.append(
                _exclusion(
                    evaluation_id,
                    "not_suite",
                    f"Kind {evaluation.get('kind')!r} is not a suite evaluation",
                )
            )
            continue

        suite = _suite_of(evaluation)
        if suite.get("name") != suite_name:
            exclusions.append(
                _exclusion(
                    evaluation_id,
                    "different_suite",
                    f"Suite {suite.get('name')!r} is not {suite_name!r}",
                )
            )
            continue

        ts = _parse_ts(evaluation.get("ts"))
        if not _in_window(ts, since_dt, until_dt):
            exclusions.append(
                _exclusion(
                    evaluation_id,
                    "outside_window",
                    "The evaluation's timestamp is outside the window",
                    detail={"ts": _iso(ts)},
                )
            )
            continue

        if evaluation.get("status") != "completed" or evaluation.get("result") is None:
            exclusions.append(
                _exclusion(
                    evaluation_id,
                    "incomplete",
                    f"Status {evaluation.get('status')!r} with no result to compare",
                )
            )
            continue

        malformed = _malformed_message(evaluation)
        if malformed is not None:
            exclusions.append(_exclusion(evaluation_id, "malformed", malformed))
            continue

        survivors.append(evaluation)

    # The canonical definition: the latest survivor fixes what others must match.
    def _sort_key(evaluation: dict[str, Any]) -> tuple[datetime, str]:
        ts = _parse_ts(evaluation.get("ts"))
        return (ts or datetime.min, str(evaluation.get("id") or ""))

    canonical = max(survivors, key=_sort_key) if survivors else None

    compatible: list[dict[str, Any]] = []
    if canonical is not None:
        canonical_definitions = _case_definitions(canonical)
        canonical_rubric = _rubric_identity(canonical)
        canonical_threshold = _pass_threshold(canonical)

        for evaluation in survivors:
            if evaluation is canonical:
                compatible.append(evaluation)
                continue
            evaluation_id = evaluation.get("id")
            if _case_definitions(evaluation) != canonical_definitions:
                exclusions.append(
                    _exclusion(
                        evaluation_id,
                        "incompatible_case_definition",
                        "The case definitions differ from the canonical evaluation",
                    )
                )
                continue
            if _rubric_identity(evaluation) != canonical_rubric:
                exclusions.append(
                    _exclusion(
                        evaluation_id,
                        "incompatible_rubric",
                        "The rubric or grader differs from the canonical evaluation",
                    )
                )
                continue
            if _pass_threshold(evaluation) != canonical_threshold:
                exclusions.append(
                    _exclusion(
                        evaluation_id,
                        "incompatible_threshold",
                        "The pass threshold differs from the canonical evaluation",
                        detail={
                            "threshold": _pass_threshold(evaluation),
                            "canonical": canonical_threshold,
                        },
                    )
                )
                continue
            compatible.append(evaluation)

    compatible.sort(key=_sort_key)

    # Build the output.
    source = None
    if canonical is not None:
        source = {
            "suite_name": suite_name,
            "definition_fingerprint": _fingerprint(_case_definitions(canonical)),
            "case_ids": sorted(_case_definitions(canonical)),
            "pass_threshold": _pass_threshold(canonical),
            "rubric_fingerprint": _fingerprint(_rubric_identity(canonical)),
            "canonical_evaluation_id": canonical.get("id"),
        }

    entries = [_compatible_entry(evaluation) for evaluation in compatible]

    arms: dict[str | None, list[str]] = {}
    for entry in entries:
        arms.setdefault(entry["arm"], []).append(entry["evaluation_id"])
    arms_list = [
        {"arm": arm, "evaluations": ids, "count": len(ids)}
        for arm, ids in sorted(arms.items(), key=lambda item: (item[0] is not None, item[0]))
    ]

    result: dict[str, Any] = {
        "source": source,
        "window": {"since": _iso(since_dt), "until": _iso(until_dt)},
        "compatible": entries,
        "exclusions": exclusions,
        "arms": arms_list,
    }

    if reference_arm is not None and candidate_arm is not None:
        result["paired"] = _build_paired(
            entries, reference_arm=reference_arm, candidate_arm=candidate_arm
        )

    return result


def _build_paired(
    entries: list[dict[str, Any]], *, reference_arm: str, candidate_arm: str
) -> dict[str, Any]:
    """The paired view: reference and candidate arms side by side per case."""
    reference_entries = [e for e in entries if e["arm"] == reference_arm]
    candidate_entries = [e for e in entries if e["arm"] == candidate_arm]

    if not reference_entries:
        raise OptimizeError(
            f"No compatible evaluation for reference arm {reference_arm!r}",
            detail={"arm": reference_arm},
            code="optimize_unknown_arm",
        )
    if not candidate_entries:
        raise OptimizeError(
            f"No compatible evaluation for candidate arm {candidate_arm!r}",
            detail={"arm": candidate_arm},
            code="optimize_unknown_arm",
        )

    reference_ids = [e["evaluation_id"] for e in reference_entries]
    candidate_ids = [e["evaluation_id"] for e in candidate_entries]

    # Every case id that appears on either side.
    case_ids: set[str] = set()
    for entry in reference_entries + candidate_entries:
        case_ids.update(case["id"] for case in entry["cases"])

    def _side(entry: dict[str, Any], case_id: str) -> dict[str, Any] | None:
        for case in entry["cases"]:
            if case["id"] == case_id:
                return {"evaluation_id": entry["evaluation_id"], **case}
        return None

    exactly_one_each = len(reference_entries) == 1 and len(candidate_entries) == 1
    paired_cases = 0
    cases: list[dict[str, Any]] = []
    for case_id in sorted(case_ids):
        reference = [
            found for entry in reference_entries if (found := _side(entry, case_id)) is not None
        ]
        candidate = [
            found for entry in candidate_entries if (found := _side(entry, case_id)) is not None
        ]
        paired = (
            exactly_one_each
            and len(reference) == 1
            and len(candidate) == 1
            and reference[0]["outcome"] in _DECIDED
            and candidate[0]["outcome"] in _DECIDED
        )
        if paired:
            paired_cases += 1
        cases.append(
            {
                "id": case_id,
                "reference": reference,
                "candidate": candidate,
                "paired": paired,
            }
        )

    return {
        "reference_arm": reference_arm,
        "candidate_arm": candidate_arm,
        "reference_evaluations": reference_ids,
        "candidate_evaluations": candidate_ids,
        "cases": cases,
        "paired_cases": paired_cases,
    }
