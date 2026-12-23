"""Backtest a suite selection against unseen historical comparisons (#118).

Pure functions over stored comparisons (as produced for #116): no reads, no
model calls. The router lists comparisons and hands them here, so the UI, the
API and any CLI caller mean the same thing by "held out".

What the backtest does
----------------------
A chronological split control (``split_at``) divides the comparisons: ``ts``
before ``split_at`` is *training*, ``ts`` at or after it is *held out*
(boundary ties go held out). A comparison and all its repeats stay on one
side -- repeats are never split across the boundary.

All ranking, overlap and estimate inputs are recomputed from the training
comparisons alone. Selection then runs with the #117 semantics (pins,
required tags, distinct detections, unknown cost never free) on those training
inputs, so changing a held-out outcome cannot change the selection.

The held-out comparisons are then scored against that selection: a held-out
regression (a comparison where the reference passed and the candidate failed
for at least one case) is *detected* when a selected case catches it in that
comparison, else *missed*. Every detection, miss and exclusion links to the
affected evaluation. Results are labelled as a historical estimate.

Restricted history: when the viewer is a signed-in user (``viewer_user``) and
a comparison records a different owner (``user``), it is excluded as
``restricted`` with no id or detail leaked. Comparisons with no paired
outcomes are excluded as ``no_paired_outcomes``.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from nimbus.evals.optimize_selection import select_budgeted_cases

#: Outcome values that count as a verdict either way.
VALID = {"passed", "failed"}

#: Link prefix for one evaluation in the web UI (app/src/routing.ts).
EVALUATION_LINK = "#/evals/"


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _evaluation_link(evaluation_id: str) -> str:
    return EVALUATION_LINK + quote(evaluation_id, safe="")


def _outcome(comparison: Mapping[str, Any], side: str, case_id: str) -> Any:
    return (comparison.get(side) or {}).get(case_id)


def _catches(comparison: Mapping[str, Any], case_id: str) -> bool:
    """A regression caught: the reference passed and the candidate failed."""
    return (
        _outcome(comparison, "reference", case_id) == "passed"
        and _outcome(comparison, "candidate", case_id) == "failed"
    )


def _has_paired_outcomes(comparison: Mapping[str, Any], case_ids: list[str]) -> bool:
    """Any case with a verdict on both sides (passed or failed, not error/missing)."""
    return any(
        _outcome(comparison, "reference", case_id) in VALID
        and _outcome(comparison, "candidate", case_id) in VALID
        for case_id in case_ids
    )


def _regression_cases(comparison: Mapping[str, Any], case_ids: list[str]) -> list[str]:
    """Case ids where this comparison caught a regression (reference passed, candidate failed)."""
    return [case_id for case_id in case_ids if _catches(comparison, case_id)]


def _side_summary(comparisons: list[Mapping[str, Any]]) -> dict[str, Any]:
    timestamps = sorted(
        ts for ts in (_parse_ts(c.get("ts")) for c in comparisons) if ts is not None
    )
    return {
        "count": len(comparisons),
        "comparison_ids": [c.get("id") for c in comparisons],
        "from": timestamps[0].isoformat() if timestamps else None,
        "to": timestamps[-1].isoformat() if timestamps else None,
    }


def backtest_selection(
    comparisons: list[dict[str, Any]],
    *,
    cases: list[dict[str, Any]],
    split_at: Any,
    max_cases: int | None = None,
    max_cost_usd: float | None = None,
    max_runtime_s: float | None = None,
    pinned_ids: tuple[str, ...] = (),
    required_tags: tuple[str, ...] = (),
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """Backtest a budgeted case selection against held-out comparisons (#118).

    Splits ``comparisons`` at ``split_at`` (``ts`` before it trains, ``ts`` at
    or after it is held out; boundary ties go held out, and a comparison with
    all its repeats stays on one side). Selection inputs -- each case's
    detections -- are recomputed from the training comparisons alone, so
    changing a held-out outcome leaves the selection unchanged. The selection
    then runs with the #117 semantics via
    :func:`nimbus.evals.optimize_selection.select_budgeted_cases`.

    Returns the split (with each side's count, comparison ids and date range),
    the selection result, exclusions (restricted comparisons leak no id;
    comparisons with no paired outcomes are named), and ``heldout_results``:
    how many held-out regressions the selection would have detected, missed,
    and the detection rate (``None`` when there were no held-out regressions --
    a zero denominator). Everything is labelled as a historical estimate.
    """
    split = _parse_ts(split_at)
    if split is None:
        raise ValueError(f"split_at is not a readable timestamp: {split_at!r}")

    case_ids = [str(c["id"]) for c in cases]
    constraints = {
        "max_cases": max_cases,
        "max_cost_usd": max_cost_usd,
        "max_runtime_s": max_runtime_s,
        "pinned_ids": list(dict.fromkeys(pinned_ids)),
        "required_tags": list(dict.fromkeys(required_tags)),
    }

    exclusions: list[dict[str, Any]] = []
    usable: list[Mapping[str, Any]] = []
    for comparison in comparisons:
        owner = comparison.get("user") or (comparison.get("config") or {}).get("user")
        if viewer_user is not None and owner is not None and owner != viewer_user:
            # No id, no dates, no outcomes: existence is all that is reported.
            exclusions.append(
                {
                    "evaluation_id": None,
                    "reason": "restricted",
                    "message": "Recorded by another user; its history is not shown.",
                }
            )
            continue
        if not _has_paired_outcomes(comparison, case_ids):
            evaluation_id = comparison.get("id")
            exclusions.append(
                {
                    "evaluation_id": evaluation_id,
                    "reason": "no_paired_outcomes",
                    "message": "No case has a verdict on both the reference and candidate sides.",
                    "link": _evaluation_link(str(evaluation_id)) if evaluation_id else None,
                }
            )
            continue
        usable.append(comparison)

    # Boundary ties (ts == split_at) go held out, so training is strictly before.
    # A comparison and all its repeats stay on one side: the split is per
    # comparison, never per repeat.
    def side_of(comparison: Mapping[str, Any]) -> str:
        ts = _parse_ts(comparison.get("ts"))
        if ts is None:
            return "training"
        return "training" if ts < split else "heldout"

    training = [c for c in usable if side_of(c) == "training"]
    heldout = [c for c in usable if side_of(c) == "heldout"]

    result: dict[str, Any] = {
        "split_at": split.isoformat(),
        "training": _side_summary(training),
        "heldout": _side_summary(heldout),
        "constraints": constraints,
        "exclusions": exclusions,
        "label": "historical estimate",
        "is_estimate": True,
    }

    if not training or not heldout:
        result.update(
            {
                "feasible": False,
                "selection": {"feasible": False, "selected_ids": [], "selected": [], "omitted": []},
                "reasons": [
                    {
                        "code": "insufficient_history",
                        "message": (
                            "Backtest needs at least one training and one held-out comparison."
                        ),
                        "training_count": len(training),
                        "heldout_count": len(heldout),
                    }
                ],
                "heldout_results": {
                    "regressions_total": 0,
                    "detected": 0,
                    "missed": 0,
                    "detection_rate": None,
                    "detected_comparison_ids": [],
                    "missed_comparison_ids": [],
                    "missed_links": [],
                },
            }
        )
        return result

    # Selection inputs from training alone: each case's detections are the
    # training comparisons where it caught a regression (reference passed,
    # candidate failed). Held-out outcomes never enter this.
    candidates = []
    for case in cases:
        case_id = str(case["id"])
        detections = sorted(str(c.get("id")) for c in training if _catches(c, case_id))
        tags = case.get("tags") or ([case["category"]] if case.get("category") else [])
        candidates.append(
            {
                "id": case_id,
                "tags": list(tags),
                "cost_usd": case.get("cost_usd"),
                "runtime_s": case.get("runtime_s", case.get("duration_s")),
                "detections": detections,
            }
        )

    selection = select_budgeted_cases(
        candidates,
        max_cases=max_cases,
        max_cost_usd=max_cost_usd,
        max_runtime_s=max_runtime_s,
        pinned_ids=pinned_ids,
        required_tags=required_tags,
    )
    selected_ids = selection.get("selected_ids") or []

    # Held-out scoring: a regression is a held-out comparison where at least
    # one case caught a regression; it is detected when a selected case
    # catches it there, else missed.
    detected_ids: list[str] = []
    missed_ids: list[str] = []
    missed_links: list[dict[str, Any]] = []
    for comparison in heldout:
        regression_cases = _regression_cases(comparison, case_ids)
        if not regression_cases:
            continue
        comparison_id = str(comparison.get("id"))
        if any(case_id in selected_ids for case_id in regression_cases):
            detected_ids.append(comparison_id)
        else:
            missed_ids.append(comparison_id)
            evaluation_id = comparison.get("id")
            missed_links.append(
                {
                    "evaluation_id": evaluation_id,
                    "link": _evaluation_link(str(evaluation_id)) if evaluation_id else None,
                }
            )

    regressions_total = len(detected_ids) + len(missed_ids)
    result.update(
        {
            "feasible": selection.get("feasible", False),
            "selection": selection,
            "reasons": selection.get("reasons") or [],
            "heldout_results": {
                "regressions_total": regressions_total,
                "detected": len(detected_ids),
                "missed": len(missed_ids),
                # Zero held-out regressions is a zero denominator, not a rate of 1.
                "detection_rate": (
                    len(detected_ids) / regressions_total if regressions_total else None
                ),
                "detected_comparison_ids": detected_ids,
                "missed_comparison_ids": missed_ids,
                "missed_links": missed_links,
            },
        }
    )
    return result
