"""Savings curve and shortlist adjustment for suite optimization (#119).

Pure functions over stored comparisons (no reads, no model calls). They turn
the #118 backtest into an explorable curve -- cost or serial runtime against
historical detection across budgets -- plus a single-point recompute when
pins change.

Case, comparison, split and selection semantics are #118's
(:mod:`nimbus.evals.optimize_backtest`), imported here so the two modules
cannot drift:

* a comparison *catches* a case when the reference arm passed and the
  candidate arm failed that case; a comparison is a *regression* when any
  suite case catches it;
* the split at ``split_at`` puts comparisons whose ``ts`` sorts before it in
  *training*, the rest in *held-out*; history owned by someone other than
  ``viewer_user`` is excluded as ``restricted`` without leaking ids;
* selection runs on **training data alone**: pinned cases first, then
  required-tag coverage, then greedy marginal detections, with unknown
  cost/runtime never priced as free when that budget is set.

On top of #118:

* **One split for every point.** The curve computes the split once; all
  points, the table and the side summaries share it.
* **Detection is measured on the held-out split**, like #118's
  ``heldout_results``: ``total`` is the number of held-out regressions and
  ``detected`` how many the point's selection catches. Because the plotted
  numbers come from held-out results, a caller that has been tuning pins
  against those numbers must say so (``tuned_on_heldout``); the response then
  carries an exploratory label. ``is_independent_validation`` is always
  ``False``: historical results are estimates, never independent validation.
* **A ``full_suite`` point (every case) is always present**, first in
  ``points``, as the curve's reference point. It applies no budget limits and
  is always feasible; constraint problems (unknown pins, uncoverable required
  tags) are reported on the budget points.
* **Infeasible points are kept**: marked ``feasible: False`` with their
  ``reasons``, never dropped from ``points`` or ``table``. An infeasible point
  selects nothing, so its cost/runtime are 0 and it detects nothing.
* **``table`` is the accessible-table projection of ``points``**: one row per
  point, each field copied from the point, so chart, table and selected cases
  agree exactly by construction.
* ``missed_regression_ids`` are the held-out regressions no selected case
  catches; ``missed_case_ids`` are the cases that catch at least one of those
  missed regressions. Any case catching a missed regression is necessarily
  unselected, so these are exactly the cases a user would inspect and
  possibly pin next.

``adjust_shortlist`` recomputes one point with changed pins while preserving
the budget, required tags and split, echoes the constraints it applied, and
flags ``stale`` when ``request_id < latest_request_id``. Changing pins after
inspecting held-out misses *is* tuning on held-out results, so its response
carries the exploratory validation label. ``accept_curve_response`` refuses
stale responses (``{accepted: False, reason: "stale_response"}``) so a late
answer cannot overwrite a newer one.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from nimbus.evals.optimize_backtest import (
    _catches,
    _is_regression,
    _redact,
    _select,
    _side,
    _split,
)

#: Label of the always-present reference point that selects every case.
FULL_SUITE_LABEL = "full_suite"

#: Validation labels. Both disclaim independent validation; the exploratory
#: one additionally names the tuning that contaminated the held-out split.
ESTIMATE_LABEL = "held-out historical estimate"
EXPLORATORY_LABEL = "exploratory tuning on held-out results; not independent validation"

#: Fields each accessible-table row carries, copied from its point.
_TABLE_COLUMNS = (
    "label",
    "budget",
    "feasible",
    "reasons",
    "selected_ids",
    "case_count",
    "cost_usd",
    "runtime_s",
    "detection",
    "missed_regression_ids",
    "missed_case_ids",
)

_BUDGET_KEYS = ("max_cases", "max_cost_usd", "max_runtime_s")


def _auto_label(budget: dict[str, Any], index: int) -> str:
    parts = [f"{key}={budget[key]}" for key in _BUDGET_KEYS if budget.get(key) is not None]
    return ",".join(parts) if parts else f"budget_{index + 1}"


def _normalize_budget(budget: dict[str, Any] | None, index: int) -> dict[str, Any]:
    normalized = dict(budget or {})
    normalized["label"] = normalized.get("label") or _auto_label(normalized, index)
    for key in _BUDGET_KEYS:
        normalized.setdefault(key, None)
    return normalized


def _split_once(
    comparisons: list[dict[str, Any]],
    cases: list[dict[str, Any]],
    split_at: Any,
    viewer_user: str | None,
) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """The one split every point shares, with #118's exclusion reporting."""
    ids = [c["id"] for c in cases]
    training, held, exclusions = _split(comparisons, split_at, viewer_user)
    for side, comps in (("training", training), ("heldout", held)):
        for comp in comps:
            if not any(
                (comp.get(s) or {}).get(c) in ("passed", "failed")
                for s in ("reference", "candidate")
                for c in ids
            ):
                exclusions.append(
                    {
                        "evaluation_id": comp["id"],
                        "reason": "no_paired_outcomes",
                        "side": side,
                        "link": f"evaluations/{comp['id']}",
                    }
                )
    return ids, training, held, exclusions


def _totals(cases_by_id: dict[str, Any], selected: list[str]) -> dict[str, Any]:
    """Cost/runtime of a selection; unknown is never priced as free."""
    costs = [cases_by_id[i].get("cost_usd") for i in selected]
    runtimes = [cases_by_id[i].get("runtime_s") for i in selected]
    return {
        "case_count": len(selected),
        "cost_usd": (sum(costs) if all(v is not None for v in costs) else None),
        "runtime_s": (sum(runtimes) if all(v is not None for v in runtimes) else None),
    }


def _detection(
    held: list[dict[str, Any]], ids: list[str], selected: list[str]
) -> dict[str, Any]:
    """Held-out detection of a selection, plus what it missed and by which cases."""
    chosen = set(selected)
    regressions = [x for x in held if _is_regression(x, ids)]
    missed = [x for x in regressions if not any(_catches(x, c) for c in chosen)]
    total = len(regressions)
    detected = total - len(missed)
    return {
        "detection": {
            "detected": detected,
            "total": total,
            "rate": (detected / total if total else None),
        },
        "missed_regression_ids": [x["id"] for x in missed],
        "missed_case_ids": sorted({c for x in missed for c in ids if _catches(x, c)}),
    }


def _point(
    label: str,
    budget: dict[str, Any],
    selection: dict[str, Any],
    cases_by_id: dict[str, Any],
    held: list[dict[str, Any]],
    ids: list[str],
) -> dict[str, Any]:
    selected = list(selection.get("selected_ids") or [])
    point = {
        "label": label,
        "budget": budget,
        "feasible": bool(selection.get("feasible")),
        "reasons": deepcopy(selection.get("reasons") or []),
        "selected_ids": selected,
    }
    point.update(_totals(cases_by_id, selected))
    point.update(_detection(held, ids, selected))
    return point


def _budget_point(
    cases: list[dict[str, Any]],
    cases_by_id: dict[str, Any],
    training: list[dict[str, Any]],
    held: list[dict[str, Any]],
    ids: list[str],
    budget: dict[str, Any] | None,
    index: int,
    pinned_ids: tuple[str, ...] | list[str],
    required_tags: tuple[str, ...] | list[str],
) -> dict[str, Any]:
    normalized = _normalize_budget(budget, index)
    selection = _select(
        cases,
        training,
        max_cases=normalized["max_cases"],
        max_cost_usd=normalized["max_cost_usd"],
        max_runtime_s=normalized["max_runtime_s"],
        pinned_ids=pinned_ids,
        required_tags=required_tags,
    )
    return _point(normalized["label"], normalized, selection, cases_by_id, held, ids)


def _full_suite_point(
    cases_by_id: dict[str, Any], held: list[dict[str, Any]], ids: list[str]
) -> dict[str, Any]:
    budget = {
        "label": FULL_SUITE_LABEL,
        "max_cases": None,
        "max_cost_usd": None,
        "max_runtime_s": None,
    }
    selection = {"feasible": True, "selected_ids": list(ids), "reasons": []}
    return _point(FULL_SUITE_LABEL, budget, selection, cases_by_id, held, ids)


def _table(points: list[dict[str, Any]]) -> dict[str, Any]:
    """Accessible-table projection: one row per point, copied field by field."""
    return {
        "caption": "Savings curve: cost/runtime against held-out detection, one row per point",
        "columns": list(_TABLE_COLUMNS),
        "rows": [{key: deepcopy(point[key]) for key in _TABLE_COLUMNS} for point in points],
    }


def _envelope(
    *,
    split_at: Any,
    training: list[dict[str, Any]],
    held: list[dict[str, Any]],
    exclusions: list[dict[str, Any]],
    points: list[dict[str, Any]],
    request_id: int,
    constraints: dict[str, Any],
    validation_label: str,
    tuned_on_heldout: bool,
) -> dict[str, Any]:
    return {
        "split_at": str(split_at),
        "training": _side(training),
        "heldout": _side(held),
        "points": points,
        "table": _table(points),
        "request_id": request_id,
        "constraints": constraints,
        "validation_label": validation_label,
        "is_independent_validation": False,
        "exclusions": _redact(exclusions),
        "tuned_on_heldout": bool(tuned_on_heldout),
    }


def _is_stale(request_id: Any, latest_request_id: Any) -> bool:
    if latest_request_id is None:
        return False
    try:
        return bool(request_id < latest_request_id)
    except TypeError:
        # An uncomparable request id cannot prove freshness; treat it as stale.
        return True


def build_savings_curve(
    comparisons: list[dict[str, Any]],
    *,
    cases: list[dict[str, Any]],
    split_at: Any,
    budgets: list[dict[str, Any]] | None,
    pinned_ids: tuple[str, ...] | list[str] = (),
    required_tags: tuple[str, ...] | list[str] = (),
    request_id: int = 0,
    tuned_on_heldout: bool = False,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """The savings curve: one point per budget plus the full-suite reference.

    Every point uses the same split; selection uses training data alone and
    detection is measured on the held-out split. ``tuned_on_heldout=True``
    marks the curve as exploratory tuning on held-out results rather than
    independent validation.
    """
    ids, training, held, exclusions = _split_once(comparisons, cases, split_at, viewer_user)
    cases_by_id = {c["id"]: c for c in cases}
    points = [_full_suite_point(cases_by_id, held, ids)]
    for index, budget in enumerate(budgets or []):
        points.append(
            _budget_point(
                cases, cases_by_id, training, held, ids, budget, index, pinned_ids, required_tags
            )
        )
    constraints = {
        "pinned_ids": list(pinned_ids),
        "required_tags": list(required_tags),
        "budgets": [point["budget"] for point in points[1:]],
    }
    return _envelope(
        split_at=split_at,
        training=training,
        held=held,
        exclusions=exclusions,
        points=points,
        request_id=request_id,
        constraints=constraints,
        validation_label=EXPLORATORY_LABEL if tuned_on_heldout else ESTIMATE_LABEL,
        tuned_on_heldout=tuned_on_heldout,
    )


def adjust_shortlist(
    comparisons: list[dict[str, Any]],
    *,
    cases: list[dict[str, Any]],
    split_at: Any,
    budget: dict[str, Any] | None,
    pinned_ids: tuple[str, ...] | list[str] = (),
    required_tags: tuple[str, ...] | list[str] = (),
    request_id: int = 0,
    latest_request_id: int | None = None,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """Recompute one point with changed pins, preserving budget/tags/split.

    The response echoes the constraints it applied and flags ``stale`` when
    ``request_id < latest_request_id``. Because changing pins after inspecting
    held-out misses is tuning on held-out results, the response carries the
    exploratory validation label.
    """
    ids, training, held, exclusions = _split_once(comparisons, cases, split_at, viewer_user)
    cases_by_id = {c["id"]: c for c in cases}
    point = _budget_point(
        cases, cases_by_id, training, held, ids, budget, 0, pinned_ids, required_tags
    )
    response = _envelope(
        split_at=split_at,
        training=training,
        held=held,
        exclusions=exclusions,
        points=[point],
        request_id=request_id,
        constraints={
            "pinned_ids": list(pinned_ids),
            "required_tags": list(required_tags),
            "budget": point["budget"],
        },
        validation_label=EXPLORATORY_LABEL,
        tuned_on_heldout=True,
    )
    response["stale"] = _is_stale(request_id, latest_request_id)
    return response


def accept_curve_response(response: dict[str, Any], *, latest_request_id: Any) -> dict[str, Any]:
    """Accept a curve response only when it is not stale.

    A response is stale when its ``request_id`` is older than
    ``latest_request_id``; stale responses are refused with
    ``{accepted: False, reason: "stale_response"}`` so a late answer cannot
    overwrite a newer one.
    """
    if not isinstance(response, dict):
        response = {}
    request_id = response.get("request_id", 0)
    if _is_stale(request_id, latest_request_id):
        return {
            "accepted": False,
            "reason": "stale_response",
            "request_id": request_id,
            "latest_request_id": latest_request_id,
        }
    return {"accepted": True, "request_id": request_id}
