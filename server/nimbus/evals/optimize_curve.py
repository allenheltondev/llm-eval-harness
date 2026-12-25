"""Savings curve and shortlist adjustment for Optimize (#119).

Pure and JSON-able: no reads, no model calls. Every point uses the same
chronological split, selects from training comparisons only (the #118
backtest) and is scored against the held-out comparisons.

Nothing here is independent validation: the held-out results are shown to the
person who then chooses budgets and pins, so anything chosen after looking is
tuning on them, and is labelled as such.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from typing import Any

from nimbus.errors import AppError
from nimbus.evals.optimize_backtest import _catches, _split, backtest_selection

FULL_SUITE_LABEL = "full_suite"
ESTIMATE_LABEL = "historical estimate; not independent validation"
TUNED_LABEL = "exploratory tuning on held-out results; not independent validation"

_LIMITS = ("max_cases", "max_cost_usd", "max_runtime_s")
_MESSAGES = {
    "unknown_pin": "A pinned case is not in the suite.",
    "unknown_cost_pin": "A pinned case has no known cost; unknown is never priced as free.",
    "unknown_runtime_pin": "A pinned case has no known runtime; unknown is never treated as zero.",
    "uncoverable_tag": "No case carries a required tag.",
    "pins_exceed_budget": "The pinned cases alone exceed this budget.",
    "required_coverage_infeasible": "The required tags do not fit within this budget.",
    "insufficient_history": "Both training and held-out comparisons are needed.",
}


class OptimizeCurveError(AppError):
    """A curve request that cannot be answered as asked, and why."""

    status_code = 400
    code = "optimize_curve_failed"


def _budget(raw: Any) -> tuple[str, dict[str, Any]]:
    """One budget's label and limits."""
    if not isinstance(raw, Mapping) or set(raw) - {"label", *_LIMITS}:
        raise OptimizeCurveError(
            "A budget takes only label, max_cases, max_cost_usd and max_runtime_s",
            code="optimize_invalid_budget",
        )
    limits = {key: raw.get(key) for key in _LIMITS}
    for key, value in limits.items():
        kinds = int if key == "max_cases" else (int, float)
        if value is not None and (
            isinstance(value, bool)
            or not isinstance(value, kinds)
            or not math.isfinite(value)
            or value < 0
        ):
            raise OptimizeCurveError(
                f"{key} must be a non-negative number", code="optimize_invalid_budget"
            )
    parts = []
    if limits["max_cases"] is not None:
        parts.append(f"{limits['max_cases']} cases")
    if limits["max_cost_usd"] is not None:
        parts.append(f"${limits['max_cost_usd']:g}")
    if limits["max_runtime_s"] is not None:
        parts.append(f"{limits['max_runtime_s']:g} s")
    generated = "max " + ", ".join(parts) if parts else "no limit"
    return str(raw.get("label") or generated), limits


def _inputs(
    comparisons: Iterable[Mapping[str, Any]], cases: Iterable[Mapping[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    comparisons = [dict(item) for item in comparisons]
    cases = [dict(item) for item in cases]
    if len({case["id"] for case in cases}) != len(cases):
        raise OptimizeCurveError("Case ids must be unique", code="optimize_duplicate_case")
    return comparisons, cases


def _total(cases: list[dict[str, Any]], key: str) -> float | None:
    """The sum over ``cases``; ``None`` as soon as one value is unknown."""
    values = [case.get(key) for case in cases]
    return None if any(value is None for value in values) else math.fsum(values)


def _point(
    label: str,
    budget: dict[str, Any],
    *,
    kind: str,
    cases: list[dict[str, Any]],
    held: list[dict[str, Any]],
    selected_ids: list[str],
    reasons: list[dict[str, Any]],
) -> dict[str, Any]:
    feasible = not reasons
    selected_ids = list(selected_ids) if feasible else []
    chosen = set(selected_ids)
    by_id = {case["id"]: case for case in cases}
    selected = [by_id[case_id] for case_id in selected_ids]
    # An infeasible point has no shortlist, so there is nothing to score.
    regressions = [
        comp for comp in held if feasible and any(_catches(comp, case_id) for case_id in by_id)
    ]
    missed = [comp for comp in regressions if not any(_catches(comp, i) for i in chosen)]
    detected = len(regressions) - len(missed)
    return {
        "label": label,
        "kind": kind,
        "budget": budget,
        "feasible": feasible,
        "reasons": [
            {**reason, "message": _MESSAGES.get(reason["code"], reason["code"])}
            for reason in reasons
        ],
        "selected_ids": selected_ids,
        "case_count": len(selected_ids),
        "cost_usd": _total(selected, "cost_usd") if feasible else None,
        "runtime_s": _total(selected, "runtime_s") if feasible else None,
        "detection": {
            "detected": detected,
            "total": len(regressions),
            "rate": detected / len(regressions) if regressions else None,
        },
        "missed_regression_ids": [comp["id"] for comp in missed],
        # The cases that would have caught something this shortlist missed.
        "missed_case_ids": [
            case_id for case_id in by_id if any(_catches(comp, case_id) for comp in missed)
        ],
    }


def _budget_point(
    comparisons: list[dict[str, Any]],
    held: list[dict[str, Any]],
    *,
    cases: list[dict[str, Any]],
    split_at: Any,
    budget: Any,
    pinned_ids: list[str],
    required_tags: list[str],
    viewer_user: str | None,
) -> dict[str, Any]:
    label, limits = _budget(budget)
    backtest = backtest_selection(
        comparisons,
        cases=cases,
        split_at=split_at,
        pinned_ids=pinned_ids,
        required_tags=required_tags,
        viewer_user=viewer_user,
        **limits,
    )
    reasons = list(backtest.get("reasons") or [])
    # The backtest's selection refuses an unknown-cost pin under a spend limit
    # but not an unknown-runtime pin under a runtime limit; refuse that here.
    if limits["max_runtime_s"] is not None:
        reasons += [
            {"code": "unknown_runtime_pin", "case_id": case["id"]}
            for case in cases
            if case["id"] in pinned_ids and case.get("runtime_s") is None
        ]
    return _point(
        label,
        limits,
        kind="budget",
        cases=cases,
        held=held,
        selected_ids=backtest["selection"]["selected_ids"],
        reasons=reasons,
    )


def _table(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The accessible-table projection: the same values as the points."""
    columns = (
        "label",
        "feasible",
        "reasons",
        "case_count",
        "selected_ids",
        "cost_usd",
        "runtime_s",
        "detection",
        "missed_regression_ids",
        "missed_case_ids",
    )
    return [{column: point[column] for column in columns} for point in points]


def _envelope(
    comparisons: list[dict[str, Any]],
    *,
    cases: list[dict[str, Any]],
    split_at: Any,
    request_id: int,
    tuned: bool,
    viewer_user: str | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The fields every response shares, and the held-out comparisons."""
    base = backtest_selection(comparisons, cases=cases, split_at=split_at, viewer_user=viewer_user)
    _, held, _ = _split(comparisons, split_at, viewer_user)
    shared = {key: base[key] for key in ("split_at", "training", "heldout", "exclusions")}
    shared.update(
        request_id=request_id,
        validation_label=TUNED_LABEL if tuned else ESTIMATE_LABEL,
        is_independent_validation=False,
    )
    return shared, held


def build_savings_curve(
    comparisons: Iterable[Mapping[str, Any]],
    *,
    cases: Iterable[Mapping[str, Any]],
    split_at: Any,
    budgets: Iterable[Mapping[str, Any]],
    pinned_ids: Iterable[str] = (),
    required_tags: Iterable[str] = (),
    request_id: int = 0,
    tuned_on_heldout: bool = False,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """One point per budget, in order, followed by the full suite.

    Infeasible budgets stay in the curve with their reasons.
    """
    comparisons, cases = _inputs(comparisons, cases)
    budgets = list(budgets)
    pinned = list(dict.fromkeys(pinned_ids))
    tags = list(dict.fromkeys(required_tags))
    shared, held = _envelope(
        comparisons,
        cases=cases,
        split_at=split_at,
        request_id=request_id,
        tuned=tuned_on_heldout,
        viewer_user=viewer_user,
    )
    points = [
        _budget_point(
            comparisons,
            held,
            cases=cases,
            split_at=split_at,
            budget=budget,
            pinned_ids=pinned,
            required_tags=tags,
            viewer_user=viewer_user,
        )
        for budget in budgets
    ]
    points.append(
        _point(
            FULL_SUITE_LABEL,
            dict.fromkeys(_LIMITS),
            kind=FULL_SUITE_LABEL,
            cases=cases,
            held=held,
            selected_ids=[case["id"] for case in cases],
            reasons=[],
        )
    )
    return {
        **shared,
        "points": points,
        "table": _table(points),
        "constraints": {
            "budgets": [dict(budget) for budget in budgets],
            "pinned_ids": pinned,
            "required_tags": tags,
        },
    }


def adjust_shortlist(
    comparisons: Iterable[Mapping[str, Any]],
    *,
    cases: Iterable[Mapping[str, Any]],
    split_at: Any,
    budget: Mapping[str, Any],
    pinned_ids: Iterable[str] = (),
    required_tags: Iterable[str] = (),
    request_id: int = 0,
    latest_request_id: int | None = None,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """Recompute one budget's point with changed pins.

    Changing pins is what someone does after reading the held-out misses, so
    the result is always labelled exploratory.
    """
    comparisons, cases = _inputs(comparisons, cases)
    pinned = list(dict.fromkeys(pinned_ids))
    tags = list(dict.fromkeys(required_tags))
    shared, held = _envelope(
        comparisons,
        cases=cases,
        split_at=split_at,
        request_id=request_id,
        tuned=True,
        viewer_user=viewer_user,
    )
    point = _budget_point(
        comparisons,
        held,
        cases=cases,
        split_at=split_at,
        budget=budget,
        pinned_ids=pinned,
        required_tags=tags,
        viewer_user=viewer_user,
    )
    return {
        **shared,
        "point": point,
        "table": _table([point]),
        "stale": latest_request_id is not None and request_id < latest_request_id,
        "constraints": {**point["budget"], "pinned_ids": pinned, "required_tags": tags},
    }


def accept_curve_response(response: Mapping[str, Any], *, latest_request_id: int) -> dict[str, Any]:
    """Refuse a response to a request that a newer one has replaced."""
    request_id = response.get("request_id")
    if request_id is None or request_id < latest_request_id:
        return {"accepted": False, "reason": "stale_response"}
    return {"accepted": True, "reason": None, "response": dict(response)}
