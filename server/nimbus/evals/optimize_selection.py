"""Budgeted case selection with protected coverage for Optimize (#117).

Pure functions over candidate case dicts: no reads, no model calls. The
router, the UI and any CLI caller hand the same candidates here, so they mean
the same thing by "selected".

What a candidate is
-------------------
One suite case, as :func:`nimbus.evals.optimize_reliability.summarize_case_reliability`
(#116) reports it, plus what one run of it would cost::

    {"id": str, "tags": [str] | None, "category": str | None,
     "cost_usd": float | None, "runtime_s": float | None,
     "detections": [comparison_id, ...]}

``detections`` are the historical regressions the case catches (reference
passed, candidate failed) -- the comparison ids from #116. ``tags`` falls back
to ``[category]`` when absent, the same rule #116 uses. ``cost_usd`` and
``runtime_s`` are per-run estimates; ``None`` means unknown.

How selection works
-------------------
1. **Pins first.** Every ``pinned_ids`` entry is selected, in id order.
2. **Required-tag coverage next.** A greedy set cover picks, one at a time,
   the selectable case that covers the most still-uncovered required tags.
3. **Greedy distinct detections last.** One at a time, the case that adds the
   most *new* detections (not already covered by the selection) is added,
   while it fits the remaining budgets.

Ties always break the same way -- lower cost, then lower runtime, then case
id -- so the result is deterministic regardless of input order. A cheaper
case covering the same failures therefore wins. Unknown cost or runtime sorts
*after* any known value in a tie (never priced as free), and under a matching
budget an unknown makes the case unselectable at all.

Limits (``max_cases``, ``max_cost_usd``, ``max_runtime_s``) are all enforced
together, whenever set, as upper bounds on the selection's totals. A limit of
exactly zero therefore blocks any additional selection that would consume that
dimension; with no pins and no required tags that yields a feasible empty
selection.

Refusals
--------
The request is refused (``feasible`` False, ``selected_ids`` empty) when: a
pin names an unknown case; the pins alone exceed any set limit or carry an
unknown cost/runtime under that budget; a required tag has no candidate, or
only candidates that are unselectable under the set budgets; or the required
coverage cannot fit within the limits. ``constraints`` is echoed back
unchanged in every case -- constraints are never silently dropped -- and
``reasons`` lists one ``{code, message, ...}`` entry per refusal.
"""

from __future__ import annotations

from typing import Any

#: Refusal reason codes, in the order they are decided.
REASONS = (
    "unknown_pin",
    "pins_exceed_max_cases",
    "pin_unknown_cost",
    "pin_unknown_runtime",
    "pins_exceed_max_cost",
    "pins_exceed_max_runtime",
    "uncoverable_tag",
    "unknown_cost_only_tag",
    "unknown_runtime_only_tag",
    "required_coverage_exceeds_max_cases",
    "required_coverage_exceeds_max_cost",
    "required_coverage_exceeds_max_runtime",
    "required_coverage_exceeds_limits",
)

#: Omission reason codes for candidates left out of the selection, in the
#: order they are decided for one candidate.
OMITTED_REASONS = (
    "unknown_cost",
    "unknown_runtime",
    "no_new_detections",
    "over_max_cases",
    "over_max_cost",
    "over_max_runtime",
)

#: Selection reason codes for chosen candidates.
SELECTED_REASONS = (
    "pinned",
    "required_tag",
    "distinct_detections",
)

#: How the heuristic is explained in the result's ``heuristic`` field.
HEURISTIC = (
    "Greedy set cover over distinct regression detections. Pinned cases are "
    "selected first, then a greedy cover of the required tags, then cases are "
    "added one at a time for the most additional distinct detections they "
    "contribute within the remaining budgets. Ties break by lower cost, then "
    "lower runtime, then case id, so the selection is deterministic regardless "
    "of input order; a cheaper case covering the same failures wins. A case "
    "whose detections are all already covered adds nothing and is omitted. "
    "Unknown cost or runtime is never priced as free: under a matching budget "
    "such a case is unselectable, and without one the totals report that "
    "dimension as null with an unknown_* count."
)

_UNKNOWN = float("inf")  # sort key for an unknown cost/runtime in a tie


def _tags_of(candidate: dict[str, Any]) -> list[str]:
    """The candidate's tags: ``tags``, else ``[category]``, else none (#116's rule)."""
    tags = candidate.get("tags")
    if tags:
        return [str(t) for t in tags]
    category = candidate.get("category")
    return [str(category)] if category else []


def _num(value: Any) -> float | None:
    """Coerce a cost/runtime/limit to float, treating None and non-numbers as unknown."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _tie_key(case: dict[str, Any]) -> tuple:
    """Tie-break: lower cost, lower runtime, case id; unknowns sort last."""
    cost = case["cost_usd"]
    runtime = case["runtime_s"]
    return (
        cost if cost is not None else _UNKNOWN,
        runtime if runtime is not None else _UNKNOWN,
        case["id"],
    )


def select_budgeted_cases(
    candidates: list[dict[str, Any]],
    *,
    max_cases: int | None = None,
    max_cost_usd: float | None = None,
    max_runtime_s: float | None = None,
    pinned_ids: tuple[str, ...] | list[str] = (),
    required_tags: tuple[str, ...] | list[str] = (),
) -> dict[str, Any]:
    """Select a budgeted subset of cases with protected coverage (#117).

    ``candidates`` is a list of case dicts (see the module docstring). All set
    limits are enforced together. Returns a JSON-able dict with ``feasible``,
    ``selected_ids``, ``selected``, ``omitted``, ``reasons``, ``constraints``
    (echoed unchanged), ``totals``, ``covered_tags`` and ``heuristic``.
    """
    constraints: dict[str, Any] = {
        "max_cases": max_cases,
        "max_cost_usd": max_cost_usd,
        "max_runtime_s": max_runtime_s,
        "pinned_ids": list(pinned_ids),
        "required_tags": list(required_tags),
    }

    # Normalise candidates; a duplicate id keeps the last occurrence.
    cases: dict[str, dict[str, Any]] = {}
    for raw in candidates:
        cid = str(raw.get("id"))
        cases[cid] = {
            "id": cid,
            "tags": _tags_of(raw),
            "cost_usd": _num(raw.get("cost_usd")),
            "runtime_s": _num(raw.get("runtime_s")),
            "detections": [str(d) for d in (raw.get("detections") or [])],
        }
    ordered_ids = sorted(cases)

    pins = sorted({str(p) for p in pinned_ids})
    req_tags = sorted({str(t) for t in required_tags})
    case_budget = max_cases
    cost_budget = _num(max_cost_usd)
    runtime_budget = _num(max_runtime_s)

    reasons: list[dict[str, Any]] = []

    def infeasible() -> dict[str, Any]:
        return _result(
            feasible=False,
            selected=[],
            selected_order=[],
            omitted=[],
            reasons=reasons,
            constraints=constraints,
            covered_tags=[],
            cases=cases,
        )

    def refuse(code: str, message: str, **extra: Any) -> dict[str, Any]:
        reasons.append({"code": code, "message": message, **extra})
        return infeasible()

    # -- Phase 0: validate the pins ----------------------------------------
    unknown_pins = [p for p in pins if p not in cases]
    if unknown_pins:
        return refuse(
            "unknown_pin",
            "Pinned case(s) not among the candidates: " + ", ".join(unknown_pins) + ".",
            pins=unknown_pins,
        )
    if case_budget is not None and len(pins) > case_budget:
        return refuse(
            "pins_exceed_max_cases",
            f"{len(pins)} pinned cases exceed max_cases={case_budget}.",
            pins=pins,
        )
    # A pin under a set budget must be selectable: an unknown cost/runtime can
    # never be confirmed to fit, and unknowns are never priced as free.
    if cost_budget is not None:
        bad = [p for p in pins if cases[p]["cost_usd"] is None]
        if bad:
            return refuse(
                "pin_unknown_cost",
                "Pinned case(s) have unknown cost under max_cost_usd: " + ", ".join(bad) + ".",
                pins=bad,
            )
    if runtime_budget is not None:
        bad = [p for p in pins if cases[p]["runtime_s"] is None]
        if bad:
            return refuse(
                "pin_unknown_runtime",
                "Pinned case(s) have unknown runtime under max_runtime_s: "
                + ", ".join(bad)
                + ".",
                pins=bad,
            )
    if cost_budget is not None:
        pin_cost = sum(cases[p]["cost_usd"] for p in pins)
        if pin_cost > cost_budget:
            return refuse(
                "pins_exceed_max_cost",
                f"Pinned cost {pin_cost} exceeds max_cost_usd={cost_budget}.",
                cost_usd=pin_cost,
            )
    if runtime_budget is not None:
        pin_runtime = sum(cases[p]["runtime_s"] for p in pins)
        if pin_runtime > runtime_budget:
            return refuse(
                "pins_exceed_max_runtime",
                f"Pinned runtime {pin_runtime} exceeds max_runtime_s={runtime_budget}.",
                runtime_s=pin_runtime,
            )

    # -- Phase 1: validate the required tags --------------------------------
    def selectable(case: dict[str, Any]) -> bool:
        """Whether the case can ever be selected under the set budgets."""
        return not (
            (cost_budget is not None and case["cost_usd"] is None)
            or (runtime_budget is not None and case["runtime_s"] is None)
        )

    for tag in req_tags:
        carriers = [cid for cid in ordered_ids if tag in cases[cid]["tags"]]
        if not carriers:
            return refuse(
                "uncoverable_tag",
                f"No candidate carries required tag {tag!r}.",
                tag=tag,
            )
        if not any(selectable(cases[cid]) for cid in carriers):
            if cost_budget is not None and all(
                cases[cid]["cost_usd"] is None for cid in carriers
            ):
                return refuse(
                    "unknown_cost_only_tag",
                    f"Every carrier of required tag {tag!r} has unknown cost "
                    "under max_cost_usd.",
                    tag=tag,
                )
            return refuse(
                "unknown_runtime_only_tag",
                f"Every carrier of required tag {tag!r} has unknown runtime "
                "under max_runtime_s.",
                tag=tag,
            )

    # -- Phase 2: pins, then required coverage, then distinct detections ----
    selected_order: list[str] = []
    selected_reasons: dict[str, dict[str, Any]] = {}
    covered_detections: set[str] = set()
    covered_tags: set[str] = set()

    def spent_cost() -> float:
        return sum(cases[s]["cost_usd"] for s in selected_order)

    def spent_runtime() -> float:
        return sum(cases[s]["runtime_s"] for s in selected_order)

    def fits(cid: str) -> bool:
        """Whether adding cid now stays within every set limit."""
        case = cases[cid]
        return not (
            (case_budget is not None and len(selected_order) + 1 > case_budget)
            or (cost_budget is not None and spent_cost() + case["cost_usd"] > cost_budget)
            or (
                runtime_budget is not None
                and spent_runtime() + case["runtime_s"] > runtime_budget
            )
        )

    def add(cid: str, reason: str, **extra: Any) -> None:
        selected_order.append(cid)
        selected_reasons[cid] = {"reason": reason, **extra}
        covered_detections.update(cases[cid]["detections"])
        covered_tags.update(cases[cid]["tags"])

    # Pins first, in id order (validated above, so they always fit).
    for pid in pins:
        add(pid, "pinned")

    # Required-tag coverage: greedy set cover over still-uncovered tags.
    uncovered = [t for t in req_tags if t not in covered_tags]
    while uncovered:
        best: str | None = None
        best_key: tuple | None = None
        for cid in ordered_ids:
            if cid in selected_reasons or not selectable(cases[cid]) or not fits(cid):
                continue
            newly = [t for t in cases[cid]["tags"] if t in uncovered]
            if not newly:
                continue
            key = (-len(newly),) + _tie_key(cases[cid])
            if best_key is None or key < best_key:
                best, best_key = cid, key
        if best is None:
            # Selectable carriers exist (phase 1) but none fits the limits.
            remaining = [
                cid
                for cid in ordered_ids
                if cid not in selected_reasons
                and selectable(cases[cid])
                and any(t in uncovered for t in cases[cid]["tags"])
            ]
            binding: list[tuple[str, str]] = []
            if case_budget is not None and len(selected_order) >= case_budget:
                binding.append(
                    (
                        "required_coverage_exceeds_max_cases",
                        f"Required tag coverage needs more than max_cases={case_budget} cases.",
                    )
                )
            if cost_budget is not None and all(
                spent_cost() + cases[cid]["cost_usd"] > cost_budget for cid in remaining
            ):
                binding.append(
                    (
                        "required_coverage_exceeds_max_cost",
                        f"Required tag coverage cannot fit within max_cost_usd={cost_budget}.",
                    )
                )
            if runtime_budget is not None and all(
                spent_runtime() + cases[cid]["runtime_s"] > runtime_budget for cid in remaining
            ):
                binding.append(
                    (
                        "required_coverage_exceeds_max_runtime",
                        f"Required tag coverage cannot fit within max_runtime_s={runtime_budget}.",
                    )
                )
            if not binding:
                binding.append(
                    (
                        "required_coverage_exceeds_limits",
                        "Required tag coverage cannot fit within the combined limits.",
                    )
                )
            for code, message in binding:
                reasons.append({"code": code, "message": message, "tags": uncovered})
            return infeasible()
        add(best, "required_tag", covers=[t for t in cases[best]["tags"] if t in uncovered])
        uncovered = [t for t in req_tags if t not in covered_tags]

    # Greedy additional distinct detections.
    while True:
        best = None
        best_key = None
        for cid in ordered_ids:
            if cid in selected_reasons or not selectable(cases[cid]) or not fits(cid):
                continue
            new_det = [d for d in cases[cid]["detections"] if d not in covered_detections]
            if not new_det:
                continue
            key = (-len(new_det),) + _tie_key(cases[cid])
            if best_key is None or key < best_key:
                best, best_key = cid, key
        if best is None:
            break
        add(
            best,
            "distinct_detections",
            new_detections=[d for d in cases[best]["detections"] if d not in covered_detections],
        )

    # -- Phase 3: omissions and the result -----------------------------------
    omitted: list[dict[str, Any]] = []
    for cid in ordered_ids:
        if cid in selected_reasons:
            continue
        case = cases[cid]
        if cost_budget is not None and case["cost_usd"] is None:
            reason = "unknown_cost"
        elif runtime_budget is not None and case["runtime_s"] is None:
            reason = "unknown_runtime"
        elif not [d for d in case["detections"] if d not in covered_detections]:
            reason = "no_new_detections"
        elif case_budget is not None and len(selected_order) >= case_budget:
            reason = "over_max_cases"
        elif cost_budget is not None and spent_cost() + case["cost_usd"] > cost_budget:
            reason = "over_max_cost"
        elif runtime_budget is not None and spent_runtime() + case["runtime_s"] > runtime_budget:
            reason = "over_max_runtime"
        else:
            # Unreachable if the greedy ran to its invariant (every remaining
            # case either does not fit or adds nothing new); kept as a safe,
            # honest fallback.
            reason = "no_new_detections"
        omitted.append({"id": cid, "reason": reason})

    selected = [
        {
            "id": cid,
            "reason": selected_reasons[cid]["reason"],
            "tags": cases[cid]["tags"],
            "cost_usd": cases[cid]["cost_usd"],
            "runtime_s": cases[cid]["runtime_s"],
            **{k: v for k, v in selected_reasons[cid].items() if k != "reason"},
        }
        for cid in selected_order
    ]

    return _result(
        feasible=True,
        selected=selected,
        selected_order=selected_order,
        omitted=omitted,
        reasons=reasons,
        constraints=constraints,
        covered_tags=sorted(set(req_tags) & covered_tags),
        cases=cases,
    )


def _result(
    *,
    feasible: bool,
    selected: list[dict[str, Any]],
    selected_order: list[str],
    omitted: list[dict[str, Any]],
    reasons: list[dict[str, Any]],
    constraints: dict[str, Any],
    covered_tags: list[str],
    cases: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Assemble the return shape; totals reflect the selected cases.

    A dimension totals to ``None`` when any selected case is unknown in it,
    with the count in ``unknown_*_count`` -- unknowns are never priced as
    free. An empty selection totals 0.0 in both dimensions.
    """
    chosen = [cases[cid] for cid in selected_order]
    unknown_cost = sum(1 for c in chosen if c["cost_usd"] is None)
    unknown_runtime = sum(1 for c in chosen if c["runtime_s"] is None)
    if not chosen:
        cost_total: float | None = 0.0
        runtime_total: float | None = 0.0
    else:
        cost_total = (
            None if unknown_cost else sum(c["cost_usd"] for c in chosen)
        )
        runtime_total = (
            None if unknown_runtime else sum(c["runtime_s"] for c in chosen)
        )
    detections: set[str] = set()
    for c in chosen:
        detections.update(c["detections"])
    totals = {
        "cases": len(chosen),
        "cost_usd": cost_total,
        "runtime_s": runtime_total,
        "unknown_cost_count": unknown_cost,
        "unknown_runtime_count": unknown_runtime,
        "detections": len(detections),
        "omitted": len(omitted),
    }
    return {
        "feasible": feasible,
        "selected_ids": list(selected_order),
        "selected": selected,
        "omitted": omitted,
        "reasons": reasons,
        "constraints": constraints,
        "totals": totals,
        "covered_tags": covered_tags,
        "heuristic": HEURISTIC,
    }
