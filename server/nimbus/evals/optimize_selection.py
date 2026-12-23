"""Budgeted case selection for suite optimization (#117).

Pure function over candidate case dicts: no reads, no model calls. The router
hands the request's candidates here, so the UI, the API and any CLI caller mean
the same thing by "selected".

What a candidate is
-------------------
One suite case with what history says about it: its ``tags`` (``category``
labels the question when ``tags`` is absent -- the same rule as
:func:`nimbus.evals.optimize_reliability.summarize_case_reliability`), its mean
``cost_usd`` and ``runtime_s`` (``None`` when history never priced it), and its
``detections`` -- the comparison ids of past regressions the case catches
(#116).

How selection works
-------------------
Constraints are honored, never dropped:

* ``pinned_ids`` are selected first, in case-id order;
* every ``required_tags`` entry must be covered by at least one selected case,
  completed next with a budget-aware greedy set cover;
* every set limit -- ``max_cases``, ``max_cost_usd``, ``max_runtime_s`` -- is
  enforced together on the running totals, and whatever budget remains goes to
  the cases adding the most *additional distinct* detections (greedy, to a
  fixpoint; a case that would add no new detection is never added).

Ties are deterministic regardless of candidate order: more additional distinct
detections (or more newly covered required tags) first, then lower cost, lower
runtime, then case id. An unknown cost or runtime sorts after any known value
and is never priced as free: under a set budget such a case is unselectable
(omitted as ``unknown_cost`` / ``unknown_runtime``), and a pin or required tag
that only such cases could honor refuses the request. Without that budget the
case may be selected, and the totals report the dimension as ``None`` with an
``unknown_*_count``. A limit set to zero admits nothing, so a zero budget with
no pins or required tags is a feasible empty selection.

When the constraints cannot be honored -- an unknown pin, pins exceeding any
limit, an uncoverable (or unknown-cost-only) required tag, required coverage
that cannot fit the remaining budget -- the result is ``feasible: False`` with
empty ``selected_ids``, one entry per problem in ``reasons`` (``{code, ...}``)
and the ``constraints`` echoed unchanged.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

#: The heuristic, as reported in every result's ``heuristic`` field.
HEURISTIC = (
    "Pinned cases are selected first (case-id order), then required-tag coverage "
    "is completed with a budget-aware greedy set cover, then the remaining budget "
    "goes to the cases adding the most additional distinct detections. Ties break "
    "by lower cost, then lower runtime, then case id, so the outcome is "
    "deterministic regardless of candidate order; an unknown cost or runtime sorts "
    "after any known value and is never priced as free. All set limits (cases, "
    "cost, runtime) are enforced together, a limit of zero admits nothing, and "
    "constraints that cannot be honored are refused with reasons, never dropped."
)


def _number(value: Any) -> float | None:
    """A JSON number as a float; anything else (including bool) is unknown."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _string_list(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return []


def _limit(value: Any, name: str) -> float | None:
    """A set limit as a float, or ``None`` when unset; anything else is a caller error."""
    if value is None:
        return None
    number = _number(value)
    if number is None:
        raise ValueError(f"{name} must be a number or None, got {value!r}")
    return number


def _normalize(
    candidates: Iterable[Mapping[str, Any]],
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Index candidates by id; report malformed entries and repeated ids."""
    cases: dict[str, dict[str, Any]] = {}
    ignored: list[dict[str, Any]] = []
    duplicates: list[str] = []
    for index, raw in enumerate(candidates):
        if not isinstance(raw, Mapping):
            ignored.append({"index": index, "reason": "malformed_candidate"})
            continue
        raw_id = raw.get("id")
        if raw_id is None or str(raw_id) == "":
            ignored.append({"index": index, "reason": "malformed_candidate"})
            continue
        case_id = str(raw_id)
        if case_id in cases:
            duplicates.append(case_id)
            continue
        tags = _string_list(raw.get("tags"))
        if not tags:
            category = raw.get("category")
            if category is not None and str(category):
                tags = [str(category)]
        cases[case_id] = {
            "id": case_id,
            "tags": tags,
            "cost_usd": _number(raw.get("cost_usd")),
            "runtime_s": _number(raw.get("runtime_s")),
            "detections": _string_list(raw.get("detections")),
        }
    return cases, ignored, duplicates


def _totals(selected: list[dict[str, Any]], detections: set[str]) -> dict[str, Any]:
    """Running totals; a dimension with any unknown among the selected is ``None``."""
    unknown_cost = sum(1 for case in selected if case["cost_usd"] is None)
    unknown_runtime = sum(1 for case in selected if case["runtime_s"] is None)
    return {
        "cases": len(selected),
        "cost_usd": (
            None
            if unknown_cost
            else sum((case["cost_usd"] for case in selected), 0.0)
        ),
        "runtime_s": (
            None
            if unknown_runtime
            else sum((case["runtime_s"] for case in selected), 0.0)
        ),
        "unknown_cost_count": unknown_cost,
        "unknown_runtime_count": unknown_runtime,
        "detections": len(detections),
        "detection_ids": sorted(detections),
    }


def select_budgeted_cases(
    candidates: Iterable[Mapping[str, Any]],
    *,
    max_cases: int | None = None,
    max_cost_usd: float | None = None,
    max_runtime_s: float | None = None,
    pinned_ids: Iterable[str] = (),
    required_tags: Iterable[str] = (),
) -> dict[str, Any]:
    """Select the cases that catch the most distinct regressions within budget.

    Returns ``feasible``, ``selected_ids`` and ``selected`` (each with the
    ``reason`` it was picked: ``pinned``, ``required_tag`` or
    ``distinct_detections``), ``omitted`` (each with its ``reason``:
    ``unknown_cost``, ``unknown_runtime``, ``over_budget`` or
    ``no_new_detections``), ``reasons`` (refusal entries, empty when feasible),
    ``constraints`` echoed unchanged, ``totals``, ``covered_tags`` and the
    ``heuristic``. Extra fields report per-required-tag coverage and malformed
    candidates. Everything is JSON-able and deterministic regardless of the
    order candidates are passed in.
    """
    constraints = {
        "max_cases": max_cases,
        "max_cost_usd": max_cost_usd,
        "max_runtime_s": max_runtime_s,
        "pinned_ids": list(pinned_ids),
        "required_tags": list(required_tags),
    }
    case_limit = _limit(max_cases, "max_cases")
    cost_budget = _limit(max_cost_usd, "max_cost_usd")
    runtime_budget = _limit(max_runtime_s, "max_runtime_s")
    cases, ignored, duplicates = _normalize(candidates)
    required = sorted({str(tag) for tag in required_tags})
    pins = sorted({str(pin) for pin in pinned_ids})

    def refuse(reasons: list[dict[str, Any]]) -> dict[str, Any]:
        """The refusal shape: nothing selected, problems named, constraints echoed."""
        return {
            "feasible": False,
            "selected_ids": [],
            "selected": [],
            "omitted": [],
            "reasons": reasons,
            "constraints": constraints,
            "totals": _totals([], set()),
            "covered_tags": [],
            "heuristic": HEURISTIC,
            "required_tag_coverage": {tag: [] for tag in required},
            "uncovered_required_tags": list(required),
            "ignored": ignored,
        }

    def unselectable_reason(case: Mapping[str, Any]) -> str | None:
        """Why a case cannot be selected at all under the set budgets."""
        if cost_budget is not None and case["cost_usd"] is None:
            return "unknown_cost"
        if runtime_budget is not None and case["runtime_s"] is None:
            return "unknown_runtime"
        return None

    # Phase 1: every pin must name a candidate.
    unknown_pins = [pin for pin in pins if pin not in cases]
    if unknown_pins:
        return refuse(
            [
                {
                    "code": "unknown_pin",
                    "id": pin,
                    "message": f"Pinned case {pin!r} is not among the candidates.",
                }
                for pin in unknown_pins
            ]
        )

    # Phase 2: the pins together must fit every set limit. A pin whose cost or
    # runtime is unknown under that budget cannot be shown to fit, and unknown
    # is never free.
    pin_cases = [cases[pin] for pin in pins]
    reasons: list[dict[str, Any]] = []
    if case_limit is not None and len(pins) > case_limit:
        reasons.append(
            {
                "code": "pins_exceed_limit",
                "limit": "max_cases",
                "required": len(pins),
                "allowed": max_cases,
                "message": f"{len(pins)} pinned cases exceed max_cases={max_cases}.",
            }
        )
    if cost_budget is not None:
        unpriceable = [case["id"] for case in pin_cases if case["cost_usd"] is None]
        if unpriceable:
            reasons.append(
                {
                    "code": "pins_exceed_limit",
                    "limit": "max_cost_usd",
                    "unknown_ids": unpriceable,
                    "message": "Pinned cases with unknown cost cannot be shown to fit "
                    "max_cost_usd; unknown cost is never free: "
                    + ", ".join(unpriceable)
                    + ".",
                }
            )
        else:
            total = sum(case["cost_usd"] for case in pin_cases)
            if total > cost_budget:
                reasons.append(
                    {
                        "code": "pins_exceed_limit",
                        "limit": "max_cost_usd",
                        "required": total,
                        "allowed": max_cost_usd,
                        "message": f"Pinned cases cost {total}, over max_cost_usd={max_cost_usd}.",
                    }
                )
    if runtime_budget is not None:
        unpriceable = [case["id"] for case in pin_cases if case["runtime_s"] is None]
        if unpriceable:
            reasons.append(
                {
                    "code": "pins_exceed_limit",
                    "limit": "max_runtime_s",
                    "unknown_ids": unpriceable,
                    "message": "Pinned cases with unknown runtime cannot be shown to fit "
                    "max_runtime_s; unknown runtime is never free: "
                    + ", ".join(unpriceable)
                    + ".",
                }
            )
        else:
            total = sum(case["runtime_s"] for case in pin_cases)
            if total > runtime_budget:
                reasons.append(
                    {
                        "code": "pins_exceed_limit",
                        "limit": "max_runtime_s",
                        "required": total,
                        "allowed": max_runtime_s,
                        "message": f"Pinned cases run {total}s, over "
                        f"max_runtime_s={max_runtime_s}.",
                    }
                )
    if reasons:
        return refuse(reasons)

    # Phase 3: every required tag not already covered by a pin must be coverable
    # by at least one selectable candidate.
    covered_tags: set[str] = set()
    for case in pin_cases:
        covered_tags.update(case["tags"])
    reasons = []
    for tag in required:
        if tag in covered_tags:
            continue
        covering = [case for case in cases.values() if tag in case["tags"]]
        if not covering:
            reasons.append(
                {
                    "code": "uncoverable_required_tag",
                    "tag": tag,
                    "because": "no_candidate",
                    "message": f"No candidate carries required tag {tag!r}.",
                }
            )
            continue
        if all(unselectable_reason(case) is not None for case in covering):
            if cost_budget is not None and all(case["cost_usd"] is None for case in covering):
                because = "unknown_cost_only"
            elif runtime_budget is not None and all(
                case["runtime_s"] is None for case in covering
            ):
                because = "unknown_runtime_only"
            else:
                because = "no_selectable_candidate"
            reasons.append(
                {
                    "code": "uncoverable_required_tag",
                    "tag": tag,
                    "because": because,
                    "message": f"Required tag {tag!r} is covered only by cases that are "
                    f"unselectable ({because}).",
                }
            )
    if reasons:
        return refuse(reasons)

    # Phase 4: select. Pins first, then required-tag coverage, then greedy
    # additional distinct detections.
    selected: list[dict[str, Any]] = []
    selected_ids: set[str] = set()
    covered_detections: set[str] = set()
    spent_cost = 0.0
    spent_runtime = 0.0
    entry_extra: dict[str, dict[str, Any]] = {}

    def fits(case: Mapping[str, Any]) -> tuple[bool, str | None]:
        """Whether adding ``case`` now keeps every set limit; names the binding one."""
        if case_limit is not None and len(selected) + 1 > case_limit:
            return False, "max_cases"
        if cost_budget is not None:
            # A zero budget admits nothing; unknown cost is never free.
            if cost_budget <= 0:
                return False, "max_cost_usd"
            cost = case["cost_usd"]
            if cost is None or spent_cost + cost > cost_budget:
                return False, "max_cost_usd"
        if runtime_budget is not None:
            if runtime_budget <= 0:
                return False, "max_runtime_s"
            runtime = case["runtime_s"]
            if runtime is None or spent_runtime + runtime > runtime_budget:
                return False, "max_runtime_s"
        return True, None

    def cost_key(case: Mapping[str, Any]) -> float:
        cost = case["cost_usd"]
        return cost if cost is not None else float("inf")

    def runtime_key(case: Mapping[str, Any]) -> float:
        runtime = case["runtime_s"]
        return runtime if runtime is not None else float("inf")

    def add(case: dict[str, Any], reason: str, **extra: Any) -> None:
        nonlocal spent_cost, spent_runtime
        selected.append(case)
        selected_ids.add(case["id"])
        covered_detections.update(case["detections"])
        covered_tags.update(case["tags"])
        if case["cost_usd"] is not None:
            spent_cost += case["cost_usd"]
        if case["runtime_s"] is not None:
            spent_runtime += case["runtime_s"]
        entry_extra[case["id"]] = {"reason": reason, **extra}

    for pin in pins:
        add(cases[pin], "pinned")

    # Required-tag coverage: budget-aware greedy set cover over what pins left.
    uncovered = {tag for tag in required if tag not in covered_tags}
    while uncovered:
        best: dict[str, Any] | None = None
        best_key: tuple[Any, ...] | None = None
        best_newly: set[str] = set()
        for case in cases.values():
            if case["id"] in selected_ids or unselectable_reason(case) is not None:
                continue
            newly = uncovered & set(case["tags"])
            if not newly:
                continue
            ok, _ = fits(case)
            if not ok:
                continue
            key = (-len(newly), cost_key(case), runtime_key(case), case["id"])
            if best_key is None or key < best_key:
                best, best_key, best_newly = case, key, newly
        if best is None:
            return refuse(
                [
                    {
                        "code": "required_coverage_cannot_fit",
                        "tags": sorted(uncovered),
                        "message": "No selectable case that fits the remaining budget covers "
                        "required tag(s): " + ", ".join(sorted(uncovered)) + ".",
                    }
                ]
            )
        add(best, "required_tag", covers_tags=sorted(best_newly))
        uncovered -= set(best["tags"])

    # Greedy additional distinct detections within the remaining budget.
    while True:
        best = None
        best_key = None
        best_new: set[str] = set()
        for case in cases.values():
            if case["id"] in selected_ids or unselectable_reason(case) is not None:
                continue
            new = set(case["detections"]) - covered_detections
            if not new:
                continue
            ok, _ = fits(case)
            if not ok:
                continue
            key = (-len(new), cost_key(case), runtime_key(case), case["id"])
            if best_key is None or key < best_key:
                best, best_key, best_new = case, key, new
        if best is None:
            break
        add(best, "distinct_detections", new_detections=sorted(best_new))

    omitted: list[dict[str, Any]] = []
    for case_id in sorted(cases):
        if case_id in selected_ids:
            continue
        case = cases[case_id]
        entry: dict[str, Any] = {"id": case_id}
        reason = unselectable_reason(case)
        if reason is not None:
            entry["reason"] = reason
        else:
            ok, limit = fits(case)
            if not ok:
                entry["reason"] = "over_budget"
                entry["limit"] = limit
            else:
                # Greedy ran to a fixpoint, so a fitting case adds nothing new.
                entry["reason"] = "no_new_detections"
        omitted.append(entry)
    for duplicate in sorted(set(duplicates)):
        omitted.append({"id": duplicate, "reason": "duplicate_id"})
    omitted.sort(key=lambda entry: entry["id"])

    selected_entries = []
    for case in sorted(selected, key=lambda item: item["id"]):
        extra = entry_extra[case["id"]]
        entry = {
            "id": case["id"],
            "reason": extra["reason"],
            "tags": list(case["tags"]),
            "cost_usd": case["cost_usd"],
            "runtime_s": case["runtime_s"],
            "detections": list(case["detections"]),
        }
        if "covers_tags" in extra:
            entry["covers_tags"] = extra["covers_tags"]
        if "new_detections" in extra:
            entry["new_detections"] = extra["new_detections"]
        selected_entries.append(entry)

    required_tag_coverage = {
        tag: sorted(case["id"] for case in selected if tag in case["tags"]) for tag in required
    }
    return {
        "feasible": True,
        "selected_ids": [entry["id"] for entry in selected_entries],
        "selected": selected_entries,
        "omitted": omitted,
        "reasons": [],
        "constraints": constraints,
        "totals": _totals(selected, covered_detections),
        "covered_tags": sorted(covered_tags),
        "heuristic": HEURISTIC,
        "required_tag_coverage": required_tag_coverage,
        "uncovered_required_tags": [
            tag for tag in required if not required_tag_coverage[tag]
        ],
        "ignored": ignored,
    }
