"""Savings curve and shortlist adjustment (#119). Historical results are estimates.

Every point is one :func:`nimbus.evals.optimize_backtest.backtest_selection`
over the same split, so selection sees training data alone. Nothing here is
independent validation: budgets and pins are chosen while looking at held-out
results.

:func:`curve_inputs_from_history` turns compatible suite history (#115) into the
comparisons and cases the backtest takes.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from typing import Any

from nimbus.evals.optimize_backtest import _is_regression, _split, backtest_selection
from nimbus.evals.optimize_history import OptimizeHistoryError, _parse_ts

LIMITS = ("max_cases", "max_cost_usd", "max_runtime_s")
FULL_SUITE = "full_suite"
ESTIMATE_LABEL = "Historical estimate on a chronological split; not independent validation."
TUNED_LABEL = (
    "Exploratory tuning on held-out results; not independent validation. Budgets or pins "
    "were chosen after seeing the held-out detections."
)

_MESSAGES = {
    "insufficient_history": "need training and held-out comparisons",
    "unknown_pin": "pinned case is not in the suite",
    "unknown_cost_pin": "pinned case cost is unknown; unknowns are never priced as free",
    "unknown_runtime_pin": "pinned case runtime is unknown",
    "uncoverable_tag": "no case carries the required tag",
    "required_coverage_infeasible": "required tag coverage does not fit the combined limits",
    "pins_exceed_budget": "pinned cases exceed the budget",
}

#: How many of the latest training candidate evaluations estimate case cost and runtime.
MAX_ESTIMATE_EVALUATIONS = 5


def _limits(budget: Mapping[str, Any]) -> dict[str, Any]:
    return {key: budget.get(key) for key in LIMITS}


def _label(budget: Mapping[str, Any]) -> str:
    if budget.get("label"):
        return str(budget["label"])
    parts = []
    if budget.get("max_cases") is not None:
        parts.append(f"≤{budget['max_cases']} cases")
    if budget.get("max_cost_usd") is not None:
        parts.append(f"≤${budget['max_cost_usd']}")
    if budget.get("max_runtime_s") is not None:
        parts.append(f"≤{budget['max_runtime_s']}s")
    return ", ".join(parts) or "no limit"


def _total(cases: list[Mapping[str, Any]], key: str) -> float | None:
    values = [case.get(key) for case in cases]
    return None if any(value is None for value in values) else sum(values)


def _make_point(
    label: str,
    budget: dict[str, Any],
    by_id: Mapping[str, Mapping[str, Any]],
    regressions: list[Mapping[str, Any]],
    selected: list[str],
    reasons: list[dict[str, Any]],
) -> dict[str, Any]:
    """One point; an infeasible one selects nothing and claims no cost or rate."""
    feasible = not reasons
    selected = list(selected) if feasible else []
    missed: list[dict[str, Any]] = []
    detected = 0
    if feasible:
        for comparison in regressions:
            caught_by = [cid for cid in by_id if _is_regression(comparison, [cid])]
            if set(caught_by) & set(selected):
                detected += 1
            else:
                missed.append(
                    {
                        "comparison_id": comparison["id"],
                        "case_ids": caught_by,
                        "link": f"evaluations/{comparison['id']}",
                    }
                )
    total = len(regressions)
    chosen = [by_id[cid] for cid in selected]
    return {
        "label": label,
        "budget": budget,
        "feasible": feasible,
        "reasons": [{"message": _MESSAGES.get(r["code"], r["code"]), **r} for r in reasons],
        "selected_ids": selected,
        "case_count": len(selected),
        "cost_usd": _total(chosen, "cost_usd") if feasible else None,
        "runtime_s": _total(chosen, "runtime_s") if feasible else None,
        "detection": {
            "detected": detected,
            "total": total,
            "rate": detected / total if feasible and total else None,
        },
        "missed_regression_ids": [entry["comparison_id"] for entry in missed],
        "missed_case_ids": sorted({cid for entry in missed for cid in entry["case_ids"]}),
        "missed": missed,
    }


def _prepare(
    comparisons: list[dict[str, Any]],
    cases: list[dict[str, Any]],
    split_at: Any,
    viewer_user: str | None,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Cases by id, the held-out regressions and the split metadata every point shares."""
    by_id = {case["id"]: case for case in cases}
    if len(by_id) != len(cases):
        raise ValueError("duplicate case id")
    _, heldout, _ = _split(comparisons, split_at, viewer_user)
    regressions = [comp for comp in heldout if _is_regression(comp, by_id)]
    unbounded = backtest_selection(
        comparisons, cases=cases, split_at=split_at, viewer_user=viewer_user
    )
    shared = {key: unbounded[key] for key in ("split_at", "training", "heldout", "exclusions")}
    return by_id, regressions, shared


def _budget_point(
    comparisons: list[dict[str, Any]],
    cases: list[dict[str, Any]],
    split_at: Any,
    budget: Mapping[str, Any],
    pinned: list[str],
    required: list[str],
    viewer_user: str | None,
    by_id: Mapping[str, Mapping[str, Any]],
    regressions: list[Mapping[str, Any]],
) -> dict[str, Any]:
    limits = _limits(budget)
    result = backtest_selection(
        comparisons,
        cases=cases,
        split_at=split_at,
        pinned_ids=pinned,
        required_tags=required,
        viewer_user=viewer_user,
        **limits,
    )
    reasons = list(result["reasons"])
    # The backtest only refuses unknown-cost pins; an unknown runtime is not free either.
    if limits["max_runtime_s"] is not None:
        reasons += [
            {"code": "unknown_runtime_pin", "case_id": pin}
            for pin in pinned
            if pin in by_id and by_id[pin].get("runtime_s") is None
        ]
    return _make_point(
        _label(budget),
        limits,
        by_id,
        regressions,
        result["selection"]["selected_ids"],
        reasons,
    )


def _table(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The points as flat rows: the same values, so a table cannot disagree with them."""
    rows = []
    for point in points:
        row = copy.deepcopy(point)
        row["detected"] = row["detection"]["detected"]
        row["total"] = row["detection"]["total"]
        row["detection_rate"] = row["detection"]["rate"]
        rows.append(row)
    return rows


def build_savings_curve(
    comparisons: list[dict[str, Any]],
    *,
    cases: list[dict[str, Any]],
    split_at: Any,
    budgets: list[Mapping[str, Any]],
    pinned_ids: Any = (),
    required_tags: Any = (),
    request_id: int = 0,
    tuned_on_heldout: bool = False,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """One point per budget, then the full suite, all on the same split."""
    pinned = list(dict.fromkeys(pinned_ids))
    required = list(dict.fromkeys(required_tags))
    by_id, regressions, shared = _prepare(comparisons, cases, split_at, viewer_user)
    points = [
        _budget_point(
            comparisons,
            cases,
            split_at,
            budget,
            pinned,
            required,
            viewer_user,
            by_id,
            regressions,
        )
        for budget in budgets
    ]
    points.append(_make_point(FULL_SUITE, _limits({}), by_id, regressions, list(by_id), reasons=[]))
    return {
        **shared,
        "points": points,
        "table": _table(points),
        "request_id": request_id,
        "constraints": {
            "budgets": [dict(budget) for budget in budgets],
            "pinned_ids": pinned,
            "required_tags": required,
        },
        "validation_label": TUNED_LABEL if tuned_on_heldout else ESTIMATE_LABEL,
        "is_independent_validation": False,
    }


def adjust_shortlist(
    comparisons: list[dict[str, Any]],
    *,
    cases: list[dict[str, Any]],
    split_at: Any,
    budget: Mapping[str, Any],
    pinned_ids: Any = (),
    required_tags: Any = (),
    request_id: int = 0,
    latest_request_id: int | None = None,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """Recompute one point with changed pins, keeping its budget, tags and split.

    Adjusting a shortlist after inspecting its held-out misses is exploratory
    tuning, so the result is always labelled as that.
    """
    pinned = list(dict.fromkeys(pinned_ids))
    required = list(dict.fromkeys(required_tags))
    by_id, regressions, shared = _prepare(comparisons, cases, split_at, viewer_user)
    point = _budget_point(
        comparisons, cases, split_at, budget, pinned, required, viewer_user, by_id, regressions
    )
    return {
        **shared,
        **point,
        "point": point,
        "request_id": request_id,
        "stale": latest_request_id is not None and request_id < latest_request_id,
        "constraints": {
            "budget": dict(budget),
            **_limits(budget),
            "pinned_ids": pinned,
            "required_tags": required,
        },
        "validation_label": TUNED_LABEL,
        "is_independent_validation": False,
    }


def accept_curve_response(response: Mapping[str, Any], *, latest_request_id: int) -> dict[str, Any]:
    """Refuse a response to a request that a newer one has superseded."""
    request_id = response.get("request_id")
    if request_id is None or request_id < latest_request_id:
        return {"accepted": False, "reason": "stale_response"}
    return {"accepted": True, "response": response}


def _run_totals(
    case: Mapping[str, Any], load_metrics: Callable[[str], Mapping[str, Any] | None]
) -> tuple[float | None, float | None]:
    """Mean cost and runtime of one repeat of a case; ``None`` if any repeat lacks it."""
    repeats = case.get("repeats") or []
    run_ids = [r.get("run_id") for r in repeats] if repeats else list(case.get("run_ids") or [])
    if not run_ids:
        return None, None
    metrics = [(load_metrics(run_id) if run_id else None) or {} for run_id in run_ids]
    costs = [m.get("cost_usd") for m in metrics]
    latencies = [m.get("latency_ms") for m in metrics]
    return (
        None if None in costs else sum(costs) / len(costs),
        None if None in latencies else sum(latencies) / len(latencies) / 1000,
    )


def curve_inputs_from_history(
    history: Mapping[str, Any],
    *,
    split_at: Any,
    reference_arm: str,
    candidate_arm: str,
    categories: Mapping[str, str | None],
    load_metrics: Callable[[str], Mapping[str, Any] | None],
) -> dict[str, Any]:
    """Comparisons and cases from :func:`select_compatible_history`'s result.

    Each candidate evaluation is one comparison, against the latest reference
    evaluation at or before it (so training never sees a later run); one with
    no such reference is excluded. A case's cost and runtime are what its
    repeats took in the latest *training* candidate evaluations, serially, so
    held-out data cannot steer selection. Judge spend is not included. The
    returned ``split_at`` is in the same UTC form as the comparisons' ``ts``, so
    the two order correctly; pass it on to the curve.
    """
    split_at = _iso(split_at)
    entries = sorted(
        ({**entry, "ts": _iso(entry["ts"])} for entry in history["compatible"]),
        key=lambda entry: (entry["ts"], str(entry["evaluation_id"])),
    )
    references = [entry for entry in entries if entry["arm"] == reference_arm]
    candidates = [entry for entry in entries if entry["arm"] == candidate_arm]

    def outcomes(entry: Mapping[str, Any]) -> dict[str, str]:
        return {case["id"]: case["outcome"] for case in entry["cases"]}

    comparisons: list[dict[str, Any]] = []
    exclusions: list[dict[str, Any]] = []
    for candidate in candidates:
        earlier = [entry for entry in references if entry["ts"] <= candidate["ts"]]
        if not earlier:
            exclusions.append(
                {
                    "evaluation_id": candidate["evaluation_id"],
                    "reason": "no_reference_before",
                    "message": "No reference-arm evaluation ran at or before it.",
                }
            )
            continue
        comparisons.append(
            {
                "id": candidate["evaluation_id"],
                "ts": candidate["ts"],
                "reference_evaluation_id": earlier[-1]["evaluation_id"],
                "reference": outcomes(earlier[-1]),
                "candidate": outcomes(candidate),
            }
        )

    training = [entry for entry in candidates if entry["ts"] < split_at]
    training = training[-MAX_ESTIMATE_EVALUATIONS:]
    case_ids = (history.get("source") or {}).get("case_ids") or []
    repeats = training[-1]["repeats"] if training else 1
    costs: dict[str, list[float]] = {cid: [] for cid in case_ids}
    runtimes: dict[str, list[float]] = {cid: [] for cid in case_ids}
    for entry in training:
        for case in entry["cases"]:
            cost, runtime = _run_totals(case, load_metrics)
            if cost is not None:
                costs[case["id"]].append(cost)
            if runtime is not None:
                runtimes[case["id"]].append(runtime)

    def estimate(values: list[float]) -> float | None:
        return sum(values) / len(values) * repeats if values else None

    cases = [
        {
            "id": cid,
            "tags": [categories[cid]] if categories.get(cid) else [],
            "cost_usd": estimate(costs[cid]),
            "runtime_s": estimate(runtimes[cid]),
        }
        for cid in case_ids
    ]
    return {
        "comparisons": comparisons,
        "cases": cases,
        "split_at": split_at,
        "exclusions": exclusions,
    }


def _iso(value: Any) -> str:
    parsed = _parse_ts(value)
    if parsed is None:
        raise OptimizeHistoryError(
            f"{value!r} is not an ISO date or timestamp", code="optimize_bad_timestamp"
        )
    return parsed.isoformat()
