"""Savings curve: cost or serial runtime against historical detection (#119).

Pure functions over the same comparisons, cases and chronological split as
:func:`nimbus.evals.optimize_backtest.backtest_selection` (#118): every point
uses one split, and each selection is made from the training side alone.
Detection is a historical estimate on the held-out side, never an independent
validation -- least of all once pins or budgets were changed after seeing it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from nimbus.evals.optimize_backtest import (
    _catches,
    _is_regression,
    _split,
    backtest_selection,
)

FULL_SUITE_LABEL = "full_suite"
ESTIMATE_LABEL = "Historical estimate from one held-out split; not independent validation"
EXPLORATORY_LABEL = "Exploratory tuning on held-out results; not independent validation"

_LIMITS = ("max_cases", "max_cost_usd", "max_runtime_s")


def _unique(values: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(values))


def _limits(budget: Mapping[str, Any]) -> dict[str, Any]:
    return {key: budget.get(key) for key in _LIMITS}


def _total(cases: Sequence[Mapping[str, Any]], key: str) -> float | None:
    """The sum of ``key``, or ``None`` when any case's value is unknown."""
    values = [case.get(key) for case in cases]
    return None if any(value is None for value in values) else sum(values)


def _point(
    comparisons: list[dict[str, Any]],
    *,
    cases: list[dict[str, Any]],
    split_at: str,
    label: str,
    budget: Mapping[str, Any],
    pinned_ids: list[str],
    required_tags: list[str],
    viewer_user: str | None,
) -> dict[str, Any]:
    """One budget's selection (from training) and what it catches (held out)."""
    limits = _limits(budget)
    result = backtest_selection(
        comparisons,
        cases=cases,
        split_at=split_at,
        pinned_ids=pinned_ids,
        required_tags=required_tags,
        viewer_user=viewer_user,
        **limits,
    )
    by_id = {case["id"]: case for case in cases}
    reasons = [dict(reason) for reason in result["reasons"]]
    # The backtest refuses a pin of unknown cost under a spend limit but counts an
    # unknown runtime as zero; an unknown is not free under either limit.
    if limits["max_runtime_s"] is not None:
        reasons += [
            {"code": "unknown_runtime_pin", "case_id": pin}
            for pin in pinned_ids
            if pin in by_id and by_id[pin].get("runtime_s") is None
        ]
    feasible = bool(result["feasible"]) and not reasons
    selected = list(result["selection"]["selected_ids"]) if feasible else []
    total = result["heldout_results"]["regressions_total"]
    detected = result["heldout_results"]["detected"] if feasible else 0
    missed_ids = list(result["heldout_results"]["missed_comparison_ids"]) if feasible else []

    _, heldout, _ = _split(comparisons, split_at, viewer_user)
    missed = [
        {
            "comparison_id": comparison["id"],
            "case_ids": [case_id for case_id in by_id if _catches(comparison, case_id)],
            "link": f"evaluations/{comparison['id']}",
        }
        for comparison in heldout
        if comparison["id"] in missed_ids
    ]
    missed_cases = {case_id for entry in missed for case_id in entry["case_ids"]}
    chosen = [by_id[case_id] for case_id in selected]
    return {
        "label": label,
        "budget": limits,
        "is_full_suite": False,
        "feasible": feasible,
        "reasons": reasons,
        "selected_ids": selected,
        "case_count": len(selected),
        "cost_usd": _total(chosen, "cost_usd") if feasible else None,
        "runtime_s": _total(chosen, "runtime_s") if feasible else None,
        "detection": {
            "detected": detected,
            "total": total,
            "rate": detected / total if feasible and total else None,
        },
        "missed_regression_ids": missed_ids,
        "missed_case_ids": [case_id for case_id in by_id if case_id in missed_cases],
        "missed": missed,
    }


def _full_suite_point(
    comparisons: list[dict[str, Any]],
    *,
    cases: list[dict[str, Any]],
    split_at: str,
    viewer_user: str | None,
) -> dict[str, Any]:
    """Every case: the reference point. No budget applies to it."""
    by_id = {case["id"]: case for case in cases}
    _, heldout, _ = _split(comparisons, split_at, viewer_user)
    # A regression is defined by these cases, so running all of them catches all.
    total = sum(_is_regression(comparison, list(by_id)) for comparison in heldout)
    everything = list(by_id.values())
    return {
        "label": FULL_SUITE_LABEL,
        "budget": _limits({}),
        "is_full_suite": True,
        "feasible": True,
        "reasons": [],
        "selected_ids": list(by_id),
        "case_count": len(by_id),
        "cost_usd": _total(everything, "cost_usd"),
        "runtime_s": _total(everything, "runtime_s"),
        "detection": {"detected": total, "total": total, "rate": 1.0 if total else None},
        "missed_regression_ids": [],
        "missed_case_ids": [],
        "missed": [],
    }


def _row(point: Mapping[str, Any]) -> dict[str, Any]:
    """The accessible-table projection of a point: the same values, flattened."""
    return {
        "label": point["label"],
        "feasible": point["feasible"],
        "case_count": point["case_count"],
        "cost_usd": point["cost_usd"],
        "runtime_s": point["runtime_s"],
        **point["detection"],
        "selected_ids": list(point["selected_ids"]),
        "missed_regression_ids": list(point["missed_regression_ids"]),
        "missed_case_ids": list(point["missed_case_ids"]),
        "reasons": [reason["code"] for reason in point["reasons"]],
    }


def _shared(
    comparisons: list[dict[str, Any]],
    *,
    cases: list[dict[str, Any]],
    split_at: str,
    viewer_user: str | None,
) -> dict[str, Any]:
    """The split and exclusions, which no budget or pin changes."""
    base = backtest_selection(comparisons, cases=cases, split_at=split_at, viewer_user=viewer_user)
    return {key: base[key] for key in ("split_at", "training", "heldout", "exclusions")}


def build_savings_curve(
    comparisons: Sequence[dict[str, Any]],
    *,
    cases: Sequence[dict[str, Any]],
    split_at: str,
    budgets: Sequence[Mapping[str, Any]],
    pinned_ids: Sequence[str] = (),
    required_tags: Sequence[str] = (),
    request_id: int = 0,
    tuned_on_heldout: bool = False,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """One point per budget, plus the full suite, all on the same split.

    Budgets that cannot be met stay in ``points`` as infeasible, with reasons.
    Pass ``tuned_on_heldout`` when any setting was chosen after seeing held-out
    results, so the response says so.
    """
    comparisons, cases = list(comparisons), list(cases)
    pins, tags = _unique(pinned_ids), _unique(required_tags)

    points = []
    labels = {FULL_SUITE_LABEL}
    for number, budget in enumerate(budgets, start=1):
        label = str(budget.get("label") or f"budget {number}")
        while label in labels:
            label = f"{label} ({number})"
        labels.add(label)
        points.append(
            _point(
                comparisons,
                cases=cases,
                split_at=split_at,
                label=label,
                budget=budget,
                pinned_ids=pins,
                required_tags=tags,
                viewer_user=viewer_user,
            )
        )
    points.append(
        _full_suite_point(comparisons, cases=cases, split_at=split_at, viewer_user=viewer_user)
    )

    return {
        **_shared(comparisons, cases=cases, split_at=split_at, viewer_user=viewer_user),
        "points": points,
        "table": [_row(point) for point in points],
        "request_id": request_id,
        "constraints": {
            "budgets": [dict(budget) for budget in budgets],
            "pinned_ids": pins,
            "required_tags": tags,
        },
        "tuned_on_heldout": tuned_on_heldout,
        "validation_label": EXPLORATORY_LABEL if tuned_on_heldout else ESTIMATE_LABEL,
        "is_independent_validation": False,
    }


def adjust_shortlist(
    comparisons: Sequence[dict[str, Any]],
    *,
    cases: Sequence[dict[str, Any]],
    split_at: str,
    budget: Mapping[str, Any],
    pinned_ids: Sequence[str] = (),
    required_tags: Sequence[str] = (),
    request_id: int = 0,
    latest_request_id: int | None = None,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """Recompute one point under changed pins, keeping budget, tags and split.

    Adjusting a shortlist after looking at its misses is tuning on held-out
    results, so the response is always labelled exploratory.
    """
    comparisons, cases = list(comparisons), list(cases)
    pins, tags = _unique(pinned_ids), _unique(required_tags)
    point = _point(
        comparisons,
        cases=cases,
        split_at=split_at,
        label=str(budget.get("label") or "adjusted"),
        budget=budget,
        pinned_ids=pins,
        required_tags=tags,
        viewer_user=viewer_user,
    )
    return {
        **_shared(comparisons, cases=cases, split_at=split_at, viewer_user=viewer_user),
        "point": point,
        "table": [_row(point)],
        "request_id": request_id,
        "latest_request_id": latest_request_id,
        "stale": latest_request_id is not None and request_id < latest_request_id,
        "constraints": {
            "budget": dict(budget),
            "pinned_ids": pins,
            "required_tags": tags,
            "split_at": str(split_at),
        },
        "tuned_on_heldout": True,
        "validation_label": EXPLORATORY_LABEL,
        "is_independent_validation": False,
    }


def accept_curve_response(response: Mapping[str, Any], *, latest_request_id: int) -> dict[str, Any]:
    """Refuse a response to anything but the latest request."""
    request_id = response.get("request_id")
    if request_id is None or request_id < latest_request_id or response.get("stale"):
        return {"accepted": False, "reason": "stale_response"}
    return {"accepted": True, "response": dict(response)}
