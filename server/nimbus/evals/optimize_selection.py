"""Budgeted case selection with protected coverage for suite optimization (#117).

Pure and JSON-able: no reads, no model calls, no I/O. The router, the UI and
any CLI caller hand the same candidate list and constraints here, so they all
mean the same thing by "selected". Candidates come from case reliability
(#116, :func:`nimbus.evals.optimize_reliability.summarize_case_reliability`):
each case's ``detections`` are the comparison ids of the historical
regressions it catches (reference passed, candidate failed).

Selection order
---------------
1. **Pins** -- every ``pinned_ids`` entry is selected first, in the order
   given.
2. **Required-tag coverage** -- a greedy set cover over the still-uncovered
   ``required_tags``: each step picks the selectable case that covers the most
   uncovered required tags and fits the remaining budget.
3. **Distinct detections** -- greedy: each step picks the selectable case
   adding the most *new* detections (comparison ids not already covered by the
   selection) that fits the remaining budget, and stops when no remaining case
   adds one.

All set limits (``max_cases``, ``max_cost_usd``, ``max_runtime_s``) are
enforced together at every step. Ties break by lower cost, then lower runtime,
then case id, so the result is deterministic regardless of candidate order and
a cheaper case covering the same failures wins. An unknown cost or runtime
loses a tie to a known one -- unknown is never preferred.

Unknown cost/runtime is never free
----------------------------------
With the matching budget set, a case whose cost (resp. runtime) is unknown is
unselectable and is omitted as ``unknown_cost`` (resp. ``unknown_runtime``).
Without that budget the case may be selected, and ``totals`` reports the
dimension as ``None`` with ``unknown_cost_count`` / ``unknown_runtime_count``.

Refusals are data, not exceptions
---------------------------------
A request that cannot be honored as asked returns ``feasible: False`` with
``selected_ids: []``, one ``reasons`` entry per cause (``code`` plus detail),
and ``constraints`` echoed unchanged -- constraints are never silently
dropped. The causes: an unknown pin (``unknown_pin``), a pinned case whose
cost/runtime is unknown under that budget (``pin_unknown_cost`` /
``pin_unknown_runtime``), pins exceeding a limit (``pins_exceed_max_cases`` /
``pins_exceed_max_cost_usd`` / ``pins_exceed_max_runtime_s``), a required tag
no selectable case carries (``uncoverable_required_tag``, with ``detail``
``no_candidate`` / ``unknown_cost_only`` / ``unknown_runtime_only``), and
required coverage that cannot fit the remaining budget
(``required_coverage_exceeds_max_cases`` / ``..._max_cost_usd`` /
``..._max_runtime_s``, or ``required_coverage_cannot_fit`` when several limits
block different carriers). Zero budget with no pins or required tags is
feasible and selects nothing.

Malformed input (a candidate without an id, a duplicate id, a negative or
non-finite limit) raises ``ValueError``; the router turns that into a 400.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from typing import Any

#: The heuristic, explained: returned as ``heuristic`` in every result.
HEURISTIC = (
    "Pins are selected first, in the order given. Required-tag coverage comes next: a greedy set "
    "cover that each step picks the selectable case covering the most still-uncovered required "
    "tags and fitting the remaining budget. Greedy additional distinct detections come last: each "
    "step picks the selectable case adding the most comparison ids not already covered, and stops "
    "when no remaining case adds one or none fits. Every pick must fit all set limits together "
    "(max_cases, max_cost_usd, max_runtime_s). Ties break by lower cost, then lower runtime, then "
    "case id, so the selection is deterministic regardless of candidate order and a cheaper case "
    "covering the same failures wins; an unknown cost or runtime loses a tie to a known one. "
    "Unknown cost or runtime is never free: with the matching budget set such a case is "
    "unselectable (omitted as unknown_cost/unknown_runtime); without that budget it may be "
    "selected and totals report the dimension as null with unknown_*_count. Required coverage "
    "that cannot fit the remaining budget is refused as infeasible, and constraints are echoed "
    "unchanged rather than silently dropped."
)

#: Omitted-case reasons, in the order they are decided for one case.
OMITTED_REASONS = (
    "unknown_cost",
    "unknown_runtime",
    "max_cases_reached",
    "exceeds_max_cost_usd",
    "exceeds_max_runtime_s",
    "no_distinct_detections",
    "infeasible",
)


def _as_number(value: Any) -> float | None:
    """A finite, non-negative number, else ``None`` (unknown).

    Booleans, non-numeric values, negatives and non-finite numbers are all
    treated as unknown: unknown is the safe direction, since it is never
    priced as free.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _string_list(value: Any) -> list[str] | None:
    """``value`` as a list of strings, or ``None`` when it cannot be read as one."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return None


def _effective_tags(candidate: Mapping[str, Any]) -> list[str]:
    """The case's tags, falling back to its ``category`` label (the #116 rule)."""
    tags = _string_list(candidate.get("tags"))
    if tags:
        return tags
    category = candidate.get("category")
    return [str(category)] if category else []


def _normalize_candidates(candidates: Iterable[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    """Read candidates into a uniform shape; ``ValueError`` on malformed input."""
    cases: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(candidates or []):
        if not isinstance(raw, Mapping) or not raw.get("id"):
            raise ValueError(f"candidates[{index}] has no id")
        case_id = str(raw["id"])
        if case_id in seen:
            raise ValueError(f"duplicate candidate id {case_id!r}")
        seen.add(case_id)
        raw_detections = raw.get("detections")
        detections = _string_list(raw_detections) if raw_detections is not None else []
        if detections is None:
            raise ValueError(f"candidates[{index}].detections is not a list")
        deduped: list[str] = []
        for detection in detections:
            if detection not in deduped:
                deduped.append(detection)
        cases.append(
            {
                "id": case_id,
                "tags": _effective_tags(raw),
                "cost_usd": _as_number(raw.get("cost_usd")),
                "runtime_s": _as_number(raw.get("runtime_s")),
                "detections": deduped,
            }
        )
    return cases


def _validate_limit(name: str, value: Any) -> float | None:
    """A set limit as a finite non-negative number; ``ValueError`` otherwise.

    A limit that cannot be read is refused rather than ignored: silently
    dropping a constraint would price the selection against no budget at all.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number or None, got {value!r}")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{name} must be a finite number >= 0, got {value!r}")
    return number


def _cost_key(case: Mapping[str, Any]) -> tuple[bool, float]:
    """Tie-break key: known costs first, lower first; unknown loses every tie."""
    cost = case["cost_usd"]
    return (cost is None, cost if cost is not None else 0.0)


def _runtime_key(case: Mapping[str, Any]) -> tuple[bool, float]:
    """Tie-break key: known runtimes first, lower first; unknown loses every tie."""
    runtime = case["runtime_s"]
    return (runtime is None, runtime if runtime is not None else 0.0)


def select_budgeted_cases(
    candidates: Iterable[Mapping[str, Any]] | None,
    *,
    max_cases: int | float | None = None,
    max_cost_usd: int | float | None = None,
    max_runtime_s: int | float | None = None,
    pinned_ids: Iterable[str] = (),
    required_tags: Iterable[str] = (),
) -> dict[str, Any]:
    """Select cases within the combined budgets, protecting pins and tag coverage.

    Returns ``feasible``, ``selected_ids`` and ``selected`` (each with its
    ``reason``: ``pinned``, ``required_tag`` or ``distinct_detections``),
    ``omitted`` (each with its reason), ``reasons`` (refusal entries when
    infeasible), ``constraints`` echoed unchanged, ``totals``, ``covered_tags``
    and the ``heuristic`` string. See the module docstring for the full
    contract.
    """
    cases = _normalize_candidates(candidates)
    by_id = {case["id"]: case for case in cases}
    case_limit = _validate_limit("max_cases", max_cases)
    cost_limit = _validate_limit("max_cost_usd", max_cost_usd)
    runtime_limit = _validate_limit("max_runtime_s", max_runtime_s)

    # Constraints are echoed exactly as given, never dropped or rewritten.
    constraints = {
        "max_cases": max_cases,
        "max_cost_usd": max_cost_usd,
        "max_runtime_s": max_runtime_s,
        "pinned_ids": list(pinned_ids),
        "required_tags": list(required_tags),
    }

    # Pins and required tags, deduplicated, in the order given.
    pins: list[str] = []
    for pin in constraints["pinned_ids"]:
        pin_id = str(pin)
        if pin_id not in pins:
            pins.append(pin_id)
    tags_required: list[str] = []
    for tag in constraints["required_tags"]:
        tag_name = str(tag)
        if tag_name not in tags_required:
            tags_required.append(tag_name)

    refusals: list[dict[str, Any]] = []

    def refuse(code: str, message: str, **extra: Any) -> None:
        refusals.append({"code": code, "message": message, **extra})

    def unknown_reason(case: Mapping[str, Any]) -> str | None:
        """Why the case is unselectable under the set budgets, if it is."""
        if cost_limit is not None and case["cost_usd"] is None:
            return "unknown_cost"
        if runtime_limit is not None and case["runtime_s"] is None:
            return "unknown_runtime"
        return None

    def selectable(case: Mapping[str, Any]) -> bool:
        return unknown_reason(case) is None

    # --- Refusal checks, before any selection -------------------------------
    unknown_pins = [pin for pin in pins if pin not in by_id]
    for pin in unknown_pins:
        refuse(
            "unknown_pin",
            f"Pinned case {pin!r} is not among the candidates.",
            pin=pin,
        )

    pin_cases = [by_id[pin] for pin in pins if pin in by_id]
    if not unknown_pins:
        for case in pin_cases:
            reason = unknown_reason(case)
            if reason == "unknown_cost":
                refuse(
                    "pin_unknown_cost",
                    f"Pinned case {case['id']!r} has no known cost, so the cost budget "
                    "cannot be guaranteed.",
                    pin=case["id"],
                )
            elif reason == "unknown_runtime":
                refuse(
                    "pin_unknown_runtime",
                    f"Pinned case {case['id']!r} has no known runtime, so the runtime "
                    "budget cannot be guaranteed.",
                    pin=case["id"],
                )
        if case_limit is not None and len(pins) > case_limit:
            refuse(
                "pins_exceed_max_cases",
                f"{len(pins)} pinned cases exceed max_cases={max_cases}.",
                pins=len(pins),
                max_cases=max_cases,
            )
        if cost_limit is not None and all(case["cost_usd"] is not None for case in pin_cases):
            total = sum(case["cost_usd"] for case in pin_cases)
            if total > cost_limit:
                refuse(
                    "pins_exceed_max_cost_usd",
                    f"Pinned cases cost {total}, exceeding max_cost_usd={max_cost_usd}.",
                    cost_usd=total,
                    max_cost_usd=max_cost_usd,
                )
        if runtime_limit is not None and all(
            case["runtime_s"] is not None for case in pin_cases
        ):
            total = sum(case["runtime_s"] for case in pin_cases)
            if total > runtime_limit:
                refuse(
                    "pins_exceed_max_runtime_s",
                    f"Pinned cases run {total}s, exceeding max_runtime_s={max_runtime_s}.",
                    runtime_s=total,
                    max_runtime_s=max_runtime_s,
                )

    pin_set = set(pins)
    for tag in tags_required:
        carriers = [case for case in cases if tag in case["tags"]]
        if not carriers:
            refuse(
                "uncoverable_required_tag",
                f"No candidate carries required tag {tag!r}.",
                tag=tag,
                detail="no_candidate",
            )
            continue
        if any(case["id"] in pin_set for case in carriers):
            continue  # A pinned case covers the tag.
        if not any(selectable(case) for case in carriers):
            if cost_limit is not None and all(case["cost_usd"] is None for case in carriers):
                detail = "unknown_cost_only"
            elif runtime_limit is not None and all(
                case["runtime_s"] is None for case in carriers
            ):
                detail = "unknown_runtime_only"
            else:
                detail = "unselectable"
            refuse(
                "uncoverable_required_tag",
                f"Every candidate carrying required tag {tag!r} is unselectable under "
                "the set budgets.",
                tag=tag,
                detail=detail,
            )

    # --- Selection ----------------------------------------------------------
    selected: list[dict[str, Any]] = []
    chosen: set[str] = set()
    reasons_by_id: dict[str, dict[str, Any]] = {}
    covered_detections: set[str] = set()
    cost_used = 0.0
    runtime_used = 0.0

    def fits(case: Mapping[str, Any]) -> bool:
        """Whether adding the case keeps every set limit."""
        if case_limit is not None and len(selected) + 1 > case_limit:
            return False
        if cost_limit is not None:
            cost = case["cost_usd"]
            if cost is None or cost_used + cost > cost_limit:
                return False
        if runtime_limit is not None:
            runtime = case["runtime_s"]
            if runtime is None or runtime_used + runtime > runtime_limit:
                return False
        return True

    def pick(case: dict[str, Any], reason: str, **extra: Any) -> None:
        nonlocal cost_used, runtime_used
        selected.append(case)
        chosen.add(case["id"])
        if case["cost_usd"] is not None:
            cost_used += case["cost_usd"]
        if case["runtime_s"] is not None:
            runtime_used += case["runtime_s"]
        covered_detections.update(case["detections"])
        reasons_by_id[case["id"]] = {"reason": reason, **extra}

    if not refusals:
        # Phase 1: pins, in the order given.
        for case in pin_cases:
            pick(case, "pinned")

        # Phase 2: required-tag coverage, greedy over the uncovered tags.
        uncovered = [
            tag for tag in tags_required if not any(tag in case["tags"] for case in selected)
        ]
        while uncovered and not refusals:
            best: dict[str, Any] | None = None
            best_key: tuple | None = None
            best_newly: list[str] = []
            for case in cases:
                if case["id"] in chosen or not selectable(case) or not fits(case):
                    continue
                newly = [tag for tag in uncovered if tag in case["tags"]]
                if not newly:
                    continue
                key = (-len(newly), _cost_key(case), _runtime_key(case), case["id"])
                if best is None or key < best_key:
                    best, best_key, best_newly = case, key, newly
            if best is None:
                # Coverage cannot fit: name the limits that block every carrier.
                covering = [
                    case
                    for case in cases
                    if case["id"] not in chosen
                    and selectable(case)
                    and any(tag in case["tags"] for tag in uncovered)
                ]
                blocked: list[str] = []
                if case_limit is not None and len(selected) + 1 > case_limit:
                    blocked.append("max_cases")
                if (
                    cost_limit is not None
                    and covering
                    and all(cost_used + case["cost_usd"] > cost_limit for case in covering)
                ):
                    blocked.append("max_cost_usd")
                if (
                    runtime_limit is not None
                    and covering
                    and all(
                        runtime_used + case["runtime_s"] > runtime_limit for case in covering
                    )
                ):
                    blocked.append("max_runtime_s")
                if blocked:
                    for limit_name in blocked:
                        refuse(
                            f"required_coverage_exceeds_{limit_name}",
                            f"Required tag coverage cannot fit within {limit_name}.",
                            tags=uncovered,
                            limit=limit_name,
                        )
                else:
                    refuse(
                        "required_coverage_cannot_fit",
                        "Required tag coverage cannot fit within the set limits.",
                        tags=uncovered,
                    )
                break
            pick(best, "required_tag", covered_tags=best_newly)
            uncovered = [tag for tag in uncovered if tag not in best["tags"]]

        # Phase 3: greedy additional distinct detections.
        while not refusals:
            best = None
            best_key = None
            best_new: list[str] = []
            for case in cases:
                if case["id"] in chosen or not selectable(case) or not fits(case):
                    continue
                new = [d for d in case["detections"] if d not in covered_detections]
                if not new:
                    continue
                key = (-len(new), _cost_key(case), _runtime_key(case), case["id"])
                if best is None or key < best_key:
                    best, best_key, best_new = case, key, new
            if best is None:
                break
            pick(best, "distinct_detections", new_detections=best_new)

    feasible = not refusals
    if not feasible:
        # A refused request selects nothing; the reasons carry the refusal.
        selected = []
        chosen = set()
        reasons_by_id = {}
        covered_detections = set()
        cost_used = runtime_used = 0.0

    selected_entries = []
    for case in selected:
        entry: dict[str, Any] = {
            "id": case["id"],
            "reason": reasons_by_id[case["id"]]["reason"],
            "tags": list(case["tags"]),
            "cost_usd": case["cost_usd"],
            "runtime_s": case["runtime_s"],
            "detections": list(case["detections"]),
        }
        for extra_key in ("covered_tags", "new_detections"):
            if extra_key in reasons_by_id[case["id"]]:
                entry[extra_key] = reasons_by_id[case["id"]][extra_key]
        selected_entries.append(entry)

    omitted = []
    for case in sorted(cases, key=lambda item: item["id"]):
        if case["id"] in chosen:
            continue
        reason = unknown_reason(case)
        if reason is None:
            if not feasible:
                reason = "infeasible"
            elif case_limit is not None and len(selected) + 1 > case_limit:
                reason = "max_cases_reached"
            elif cost_limit is not None and cost_used + case["cost_usd"] > cost_limit:
                reason = "exceeds_max_cost_usd"
            elif runtime_limit is not None and runtime_used + case["runtime_s"] > runtime_limit:
                reason = "exceeds_max_runtime_s"
            else:
                # Selectable and fitting, so the greedy found nothing new in it.
                reason = "no_distinct_detections"
        omitted.append({"id": case["id"], "reason": reason})

    known_costs = [case["cost_usd"] for case in selected if case["cost_usd"] is not None]
    known_runtimes = [case["runtime_s"] for case in selected if case["runtime_s"] is not None]
    unknown_cost_count = len(selected) - len(known_costs)
    unknown_runtime_count = len(selected) - len(known_runtimes)
    totals = {
        "cases": len(selected),
        # A dimension with any unknown among the selected is reported as None,
        # never as a partial sum priced as if it were the whole.
        "cost_usd": sum(known_costs) if unknown_cost_count == 0 else None,
        "runtime_s": sum(known_runtimes) if unknown_runtime_count == 0 else None,
        "unknown_cost_count": unknown_cost_count,
        "unknown_runtime_count": unknown_runtime_count,
        "detections": len(covered_detections),
        "detection_ids": sorted(covered_detections),
    }

    return {
        "feasible": feasible,
        "selected_ids": [case["id"] for case in selected],
        "selected": selected_entries,
        "omitted": omitted,
        "reasons": refusals,
        "constraints": constraints,
        "totals": totals,
        "covered_tags": sorted({tag for case in selected for tag in case["tags"]}),
        "heuristic": HEURISTIC,
    }
