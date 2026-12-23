"""Savings curve and shortlist adjustment for Optimize (#119).

Pure functions over stored comparisons: no reads, no model calls. Cases,
comparisons, the chronological split and budgeted selection keep the semantics
of :mod:`nimbus.evals.optimize_backtest` (#118) -- this module reuses its
helpers so the two can never drift apart.

What the curve is
-----------------
``build_savings_curve`` evaluates every requested budget on the *same*
chronological split: comparisons before ``split_at`` are training data,
comparisons at or after it are held out. Selection for every point uses
training data alone; the held-out side only measures what the selected
shortlist would have detected. A ``full_suite`` point (every case) is always
included as the baseline, and infeasible points are reported with
``feasible: False`` and their reasons -- never dropped.

Each point carries the metrics a cost/runtime-vs-detection chart needs, and
``table`` is the accessible-table projection of ``points``: one row per point,
derived from the point itself, so chart, table and selected cases agree
exactly by construction.

Validation labelling
--------------------
Held-out numbers are historical estimates, never independent validation
(``is_independent_validation`` is always ``False``). When the caller flags
``tuned_on_heldout=True`` -- budgets or pins were chosen by looking at held-out
results -- ``validation_label`` says so explicitly, so exploratory tuning
cannot be mistaken for independent validation.

Stale responses
---------------
``adjust_shortlist`` recomputes one point with changed pins while preserving
the budget, required tags and split, echoes the constraints it used, and flags
``stale`` when its ``request_id`` is older than ``latest_request_id``.
``accept_curve_response`` is the gate a UI applies before showing a response:
it refuses stale request ids with ``{"accepted": False, "reason":
"stale_response"}``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from nimbus.evals.optimize_backtest import (
    _catches,
    _is_regression,
    _redact,
    _select,
    _side,
    _split,
)

#: Label for the always-included baseline point that selects every case.
FULL_SUITE_LABEL = "full_suite"

#: ``validation_label`` when the curve was not tuned on held-out results.
VALIDATION_LABEL = (
    "Held-out historical estimate; selection used training comparisons only. "
    "Not independent validation."
)

#: ``validation_label`` when budgets or pins were tuned on held-out results.
TUNED_VALIDATION_LABEL = (
    "Exploratory tuning on held-out results (tuned_on_heldout); this curve is "
    "not independent validation."
)


def _validation_label(tuned_on_heldout: bool) -> str:
    return TUNED_VALIDATION_LABEL if tuned_on_heldout else VALIDATION_LABEL


def _budget_label(budget: Mapping[str, Any], index: int) -> str:
    """The point label for a budget: its own label, else its position."""
    label = budget.get("label")
    return str(label) if label else f"budget_{index}"


def _normalize_budget(budget: Mapping[str, Any], label: str) -> dict[str, Any]:
    """A budget echoed with every key present, so readers never guess."""
    return {
        "label": label,
        "max_cases": budget.get("max_cases"),
        "max_cost_usd": budget.get("max_cost_usd"),
        "max_runtime_s": budget.get("max_runtime_s"),
    }


def _totals(
    cases_by_id: Mapping[str, Mapping[str, Any]], selected_ids: list[str]
) -> dict[str, Any]:
    """Cost and serial runtime of a selection; None when any value is unknown.

    Unknown cost/runtime is never priced as free: if any selected case lacks
    the number, the total is ``None``. An empty selection totals zero, the
    same convention as #118's ``totals([])``.
    """
    costs = [cases_by_id[i].get("cost_usd") for i in selected_ids]
    runtimes = [cases_by_id[i].get("runtime_s") for i in selected_ids]
    return {
        "case_count": len(selected_ids),
        "cost_usd": (sum(costs) if all(v is not None for v in costs) else None),
        "runtime_s": (sum(runtimes) if all(v is not None for v in runtimes) else None),
    }


def _detection(
    held: list[Mapping[str, Any]], case_ids: list[str], selected_ids: list[str]
) -> dict[str, Any]:
    """Held-out regressions a shortlist detects, misses and the cases behind misses.

    A regression is a held-out comparison where the reference passed and the
    candidate failed for some case (#118 semantics). It is *detected* when a
    selected case catches it. ``missed_case_ids`` lists the cases that catch
    the missed regressions -- none of them can be selected (a selected catcher
    would have detected the regression), so they are exactly the cases whose
    addition would have caught what the shortlist missed.
    """
    regressions = [x for x in held if _is_regression(x, case_ids)]
    detected = [x["id"] for x in regressions if any(_catches(x, c) for c in selected_ids)]
    missed = [x["id"] for x in regressions if x["id"] not in detected]
    missed_case_ids = sorted(
        {c for x in regressions if x["id"] in missed for c in case_ids if _catches(x, c)}
    )
    total = len(regressions)
    return {
        "detection": {
            "detected": len(detected),
            "total": total,
            "rate": (len(detected) / total if total else None),
        },
        "detected_regression_ids": detected,
        "missed_regression_ids": missed,
        "missed_case_ids": missed_case_ids,
    }


def _point(
    *,
    label: str,
    budget: Mapping[str, Any] | None,
    cases_by_id: Mapping[str, Mapping[str, Any]],
    case_ids: list[str],
    training: list[Mapping[str, Any]],
    held: list[Mapping[str, Any]],
    pinned_ids: tuple[str, ...] | list[str],
    required_tags: tuple[str, ...] | list[str],
    full_suite: bool = False,
) -> dict[str, Any]:
    """One curve point: select on training data, measure on held-out data."""
    if full_suite:
        # The baseline selects every case; pins and required tags are trivially
        # satisfied, so it is always feasible.
        selected_ids = list(case_ids)
        feasible, reasons = True, []
    else:
        selection = _select(
            [cases_by_id[i] for i in case_ids],
            training,
            max_cases=budget.get("max_cases"),
            max_cost_usd=budget.get("max_cost_usd"),
            max_runtime_s=budget.get("max_runtime_s"),
            pinned_ids=pinned_ids,
            required_tags=required_tags,
        )
        selected_ids = list(selection["selected_ids"])
        feasible = bool(selection["feasible"])
        reasons = list(selection.get("reasons") or [])
    result = {
        "label": label,
        "budget": budget,
        "feasible": feasible,
        "reasons": reasons,
        "selected_ids": selected_ids,
        **_totals(cases_by_id, selected_ids),
        **_detection(held, case_ids, selected_ids),
    }
    if full_suite:
        result["full_suite"] = True
    return result


def _table_row(point: Mapping[str, Any]) -> dict[str, Any]:
    """The accessible-table projection of one point.

    Every value is copied from the point itself, so the table agrees with the
    chart data (``points``) and the selected cases exactly.
    """
    detection = point["detection"]
    return {
        "label": point["label"],
        "budget": point["budget"],
        "feasible": point["feasible"],
        "reasons": point["reasons"],
        "case_count": point["case_count"],
        "cost_usd": point["cost_usd"],
        "runtime_s": point["runtime_s"],
        "detection": detection,
        "detected": detection["detected"],
        "total": detection["total"],
        "detection_rate": detection["rate"],
        "selected_ids": point["selected_ids"],
        "missed_regression_ids": point["missed_regression_ids"],
        "missed_case_ids": point["missed_case_ids"],
    }


def _no_paired_outcome_exclusions(
    sides: list[tuple[str, list[Mapping[str, Any]]]], case_ids: list[str]
) -> list[dict[str, Any]]:
    """Flag comparisons with no paired outcome for any case (#118 semantics)."""
    exclusions = []
    for side, comps in sides:
        for comp in comps:
            if not any(
                (comp.get(s) or {}).get(c) in ("passed", "failed")
                for s in ("reference", "candidate")
                for c in case_ids
            ):
                exclusions.append(
                    {
                        "evaluation_id": comp["id"],
                        "reason": "no_paired_outcomes",
                        "side": side,
                        "link": f"evaluations/{comp['id']}",
                    }
                )
    return exclusions


def build_savings_curve(
    comparisons: list[Mapping[str, Any]],
    *,
    cases: list[Mapping[str, Any]],
    split_at: Any,
    budgets: list[Mapping[str, Any]],
    pinned_ids: tuple[str, ...] | list[str] = (),
    required_tags: tuple[str, ...] | list[str] = (),
    request_id: int = 0,
    tuned_on_heldout: bool = False,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """Cost/runtime against held-out detection, for every budget plus the full suite.

    The same split is used for every point and selection uses training data
    alone. A ``full_suite`` point (every case) is always included; infeasible
    points are marked ``feasible: False`` with their reasons, never dropped.
    ``table`` is the accessible-table projection of ``points`` and agrees with
    it exactly. ``tuned_on_heldout=True`` labels the curve as exploratory
    tuning on held-out results; ``is_independent_validation`` is always
    ``False``.
    """
    case_ids = [c["id"] for c in cases]
    cases_by_id = {c["id"]: c for c in cases}
    training, held, exclusions = _split(comparisons, split_at, viewer_user)
    exclusions = exclusions + _no_paired_outcome_exclusions(
        [("training", training), ("heldout", held)], case_ids
    )

    points = []
    normalized_budgets = []
    for index, budget in enumerate(budgets):
        label = _budget_label(budget, index)
        normalized = _normalize_budget(budget, label)
        normalized_budgets.append(normalized)
        points.append(
            _point(
                label=label,
                budget=normalized,
                cases_by_id=cases_by_id,
                case_ids=case_ids,
                training=training,
                held=held,
                pinned_ids=pinned_ids,
                required_tags=required_tags,
            )
        )
    full_budget = _normalize_budget({}, FULL_SUITE_LABEL)
    points.append(
        _point(
            label=FULL_SUITE_LABEL,
            budget=full_budget,
            cases_by_id=cases_by_id,
            case_ids=case_ids,
            training=training,
            held=held,
            pinned_ids=pinned_ids,
            required_tags=required_tags,
            full_suite=True,
        )
    )

    return {
        "split_at": str(split_at),
        "training": _side(training),
        "heldout": _side(held),
        "points": points,
        "table": [_table_row(p) for p in points],
        "request_id": request_id,
        "constraints": {
            "pinned_ids": list(pinned_ids),
            "required_tags": list(required_tags),
            "budgets": normalized_budgets,
        },
        "validation_label": _validation_label(tuned_on_heldout),
        "is_independent_validation": False,
        "tuned_on_heldout": bool(tuned_on_heldout),
        "exclusions": _redact(exclusions),
    }


def adjust_shortlist(
    comparisons: list[Mapping[str, Any]],
    *,
    cases: list[Mapping[str, Any]],
    split_at: Any,
    budget: Mapping[str, Any],
    pinned_ids: tuple[str, ...] | list[str] = (),
    required_tags: tuple[str, ...] | list[str] = (),
    request_id: int = 0,
    latest_request_id: int | None = None,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """Recompute one curve point with changed pins.

    The budget, required tags and split are preserved (and echoed back in
    ``constraints``); only the pins change. ``stale`` is true when
    ``request_id`` is older than ``latest_request_id`` -- apply
    :func:`accept_curve_response` before showing the result.
    """
    case_ids = [c["id"] for c in cases]
    cases_by_id = {c["id"]: c for c in cases}
    training, held, exclusions = _split(comparisons, split_at, viewer_user)
    exclusions = exclusions + _no_paired_outcome_exclusions(
        [("training", training), ("heldout", held)], case_ids
    )

    label = _budget_label(budget, 0)
    normalized = _normalize_budget(budget, label)
    point = _point(
        label=label,
        budget=normalized,
        cases_by_id=cases_by_id,
        case_ids=case_ids,
        training=training,
        held=held,
        pinned_ids=pinned_ids,
        required_tags=required_tags,
    )
    stale = (
        latest_request_id is not None
        and request_id is not None
        and request_id < latest_request_id
    )
    return {
        "split_at": str(split_at),
        "training": _side(training),
        "heldout": _side(held),
        "point": point,
        "points": [point],
        "table": [_table_row(point)],
        "request_id": request_id,
        "latest_request_id": latest_request_id,
        "stale": bool(stale),
        "constraints": {
            "split_at": str(split_at),
            "budget": normalized,
            "pinned_ids": list(pinned_ids),
            "required_tags": list(required_tags),
        },
        "validation_label": _validation_label(False),
        "is_independent_validation": False,
        "exclusions": _redact(exclusions),
    }


def accept_curve_response(
    response: Mapping[str, Any], *, latest_request_id: int | None
) -> dict[str, Any]:
    """Gate a curve response before applying it: refuse stale request ids.

    A response is stale when its ``request_id`` is older than
    ``latest_request_id``; stale responses are refused with
    ``{"accepted": False, "reason": "stale_response"}``. A response with no
    readable ``request_id`` cannot be shown to be fresh, so it is refused the
    same way whenever a ``latest_request_id`` is given.
    """
    request_id = response.get("request_id") if isinstance(response, Mapping) else None
    stale = latest_request_id is not None and (
        request_id is None or request_id < latest_request_id
    )
    if stale:
        return {"accepted": False, "reason": "stale_response"}
    return {"accepted": True}
