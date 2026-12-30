"""Choose the cases of a smaller suite within a budget (#117).

:func:`select_budgeted_cases` is a pure function of candidate cases and constraints: no
reads, no model calls, JSON-able in and out. A candidate says what a case costs to run, how
long it takes, its tags, and which historical regressions it caught: the comparisons in
which the reference passed it and the candidate failed it
(:mod:`nimbus.evals.optimize_reliability`).

Constraints are never dropped
-----------------------------
Every limit that is set applies at once, every pinned case is selected, and every required
tag is carried by a selected case. When those cannot all hold, the selection is *refused*:
``feasible`` is false, nothing is selected, ``reasons`` says what stands in the way, and
``constraints`` comes back exactly as given. Nothing is relaxed to make the rest fit.

A refusal has to be right, so whether the required tags can be covered within the limits is
decided exactly (:func:`_cheapest_covers`). Covering them greedily and giving up when that
does not fit would refuse selections that exist: the first case a greedy choice takes can
be the one that uses up the budget the next tag needed.

Unknown is never free
---------------------
A case whose cost is not known cannot be shown to fit a spend limit, so while
``max_cost_usd`` is set it is never selected (``unknown_cost``); the same goes for its
runtime and ``max_runtime_s`` (``unknown_runtime``). With no such limit it may be selected,
and that total is then ``None``, with how many cases have no figure: a sum that skipped
them would read as a price.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from operator import add, le
from typing import Any

#: The limits a selection can be held to, in the order they are checked, and their names.
LIMITS = {
    "max_cases": "case count limit",
    "max_cost_usd": "estimated spend limit",
    "max_runtime_s": "serial runtime limit",
}

#: The limits a case may have no figure for, and what is then unknown about it.
_FIGURES = {"max_cost_usd": "cost", "max_runtime_s": "runtime"}

#: How a selection is made. Returned with every one, so a reader can judge what it means.
HEURISTIC = (
    "Greedy, in three steps, with every limit applied throughout. (1) Every pinned case. "
    "(2) For the required tags no pin carries: the case carrying the most of those still "
    "uncovered, then the one catching the most regressions not yet caught, passing over a "
    "choice that would leave another required tag impossible to cover within the limits. "
    "(3) The case catching the most regressions not yet caught, repeatedly, until no case "
    "that fits adds one. Ties go to the lower cost, then the lower runtime (unknown after "
    "known), then the case id, so of two cases catching the same regressions the cheaper one "
    "wins. Cases that would catch nothing new are left out even when there is room. This is "
    "repeatable, but it does not guarantee the most regressions the limits could allow."
)


@dataclass(frozen=True)
class _Case:
    """One candidate, as the selection weighs it."""

    id: str
    tags: list[str]
    detections: frozenset[str]
    #: What it takes of each limit: one case, its cost, its runtime. ``None`` is unknown.
    takes: dict[str, Decimal | None]

    def unknown(self, limits: Iterable[str]) -> list[str]:
        """Those of ``limits`` it has no figure for, so cannot be shown to fit."""
        return [limit for limit in limits if self.takes[limit] is None]


@dataclass
class _Draft:
    """A selection being made: what is in it, and what is left of every limit that is set."""

    left: dict[str, Decimal]
    required: frozenset[str] = frozenset()
    rows: list[dict[str, Any]] = field(default_factory=list)
    caught: set[str] = field(default_factory=set)
    tags: set[str] = field(default_factory=set)

    @property
    def needed(self) -> frozenset[str]:
        """The required tags nothing selected carries yet."""
        return self.required - self.tags

    def adds(self, case: _Case) -> list[str]:
        """The regressions ``case`` catches that nothing selected does."""
        return sorted(case.detections - self.caught)

    def over(self, case: _Case) -> list[str]:
        """The limits with less left than ``case`` takes."""
        return [limit for limit, left in self.left.items() if case.takes[limit] > left]

    def rank(self, case: _Case) -> tuple[Any, ...]:
        """The order cases are preferred in, best first (:data:`HEURISTIC`)."""
        cost, runtime = case.takes["max_cost_usd"], case.takes["max_runtime_s"]
        return (
            -len(self.needed.intersection(case.tags)),
            -len(case.detections - self.caught),
            (cost is None, cost or 0),
            (runtime is None, runtime or 0),
            case.id,
        )

    def take(self, case: _Case, reason: str) -> None:
        """Select ``case``, recording why and what it added."""
        added, covers = self.adds(case), sorted(self.needed.intersection(case.tags))
        message = {
            "pinned": "Pinned.",
            "required_tag": f"Covers required {_named('tag', covers)}.",
            "additional_detections": f"Catches {_count(added, 'regression')} that nothing "
            "selected before it catches.",
        }[reason]
        self.rows.append(_row(case, reason, message, new_detections=added))
        self.caught |= case.detections
        self.tags.update(case.tags)
        for limit in self.left:
            self.left[limit] -= case.takes[limit]


def select_budgeted_cases(
    candidates: Iterable[Mapping[str, Any]],
    *,
    max_cases: int | None = None,
    max_cost_usd: float | None = None,
    max_runtime_s: float | None = None,
    pinned_ids: Iterable[str] = (),
    required_tags: Iterable[str] = (),
) -> dict[str, Any]:
    """Select the cases that catch the most distinct historical regressions within limits.

    ``candidates`` are ``{id, tags?, category?, cost_usd, runtime_s, detections}``. A case
    carries its ``tags`` and its ``category``; a cost or runtime that is ``None``, missing or
    not a number of zero or more is unknown; ``detections`` are the ids of the comparisons
    in which it caught a regression. ``max_runtime_s`` is serial: one case after another.
    The order the candidates come in changes nothing.

    Returns ``feasible``; ``selected_ids`` and ``selected`` in the order chosen, and
    ``omitted`` by id, each with a ``reason`` code and a ``message``; the ``reasons`` a
    refused selection was refused for; the ``constraints`` as given; ``totals``; the
    selection's ``covered_tags``; and the ``heuristic`` in words.
    """
    constraints = {
        "max_cases": max_cases,
        "max_cost_usd": max_cost_usd,
        "max_runtime_s": max_runtime_s,
        "pinned_ids": list(pinned_ids),
        "required_tags": list(required_tags),
    }
    cases = _read(candidates)
    pins = sorted(set(constraints["pinned_ids"]))
    required = frozenset(constraints["required_tags"])
    limits = {name: _amount(constraints[name]) for name in LIMITS if constraints[name] is not None}
    pool = [case for case in cases.values() if case.id not in pins and not case.unknown(limits)]

    draft = _Draft(left=dict(limits), required=required)
    reasons = _impossible(cases, limits, pins, required)
    if not reasons:
        for pin in pins:
            draft.take(cases[pin], "pinned")
        reasons = _cover_required_tags(draft, pool)
    if reasons:
        draft = _Draft(left={})  # refused: whatever was taken on the way is not a selection
    else:
        while fitting := [case for case in pool if draft.adds(case) and not draft.over(case)]:
            draft.take(min(fitting, key=draft.rank), "additional_detections")

    selected_ids = [row["id"] for row in draft.rows]
    return {
        "feasible": not reasons,
        "selected_ids": selected_ids,
        "selected": draft.rows,
        "omitted": [
            _omitted(case, draft, limits, refused=bool(reasons))
            for case in cases.values()
            if case.id not in selected_ids
        ],
        "reasons": reasons,
        "constraints": constraints,
        "totals": _totals([cases[case_id] for case_id in selected_ids], cases.values()),
        "covered_tags": sorted(draft.tags),
        "heuristic": HEURISTIC,
    }


def candidates_from_reliability(reliability: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The rows of ``summarize_case_reliability`` (#116) as candidates to select from.

    A case's cost and runtime are its means over the comparisons that recorded them
    (``None`` when none did), and its detections are the comparisons it caught.
    """
    return [
        {
            "id": row["id"],
            "tags": row["tags"],
            "cost_usd": row["cost"]["mean"],
            "runtime_s": row["duration"]["mean"],
            "detections": row["regressions"]["comparison_ids"],
        }
        for row in reliability["cases"]
    ]


# --------------------------------------------------------------------------- #
# Reading
# --------------------------------------------------------------------------- #


def _amount(value: Any) -> Decimal | None:
    """A finite number of zero or more, exactly as written; ``None`` for anything else.

    Decimals rather than floats so that three cases of $0.1 fit a limit of $0.3, and so a
    total does not depend on the order it was added up in.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return Decimal(str(value)) if math.isfinite(value) and value >= 0 else None


def _read(candidates: Iterable[Mapping[str, Any]]) -> dict[str, _Case]:
    """The candidates by id, in id order."""
    cases: dict[str, _Case] = {}
    for candidate in candidates:
        if candidate["id"] in cases:
            raise ValueError(f"candidate ids must be unique; repeated: {candidate['id']!r}")
        labels = [*(candidate.get("tags") or []), candidate.get("category")]
        cases[candidate["id"]] = _Case(
            id=candidate["id"],
            tags=list(dict.fromkeys(label for label in labels if label)),
            detections=frozenset(candidate.get("detections") or []),
            takes={
                "max_cases": Decimal(1),
                "max_cost_usd": _amount(candidate.get("cost_usd")),
                "max_runtime_s": _amount(candidate.get("runtime_s")),
            },
        )
    return dict(sorted(cases.items()))


# --------------------------------------------------------------------------- #
# Refusing
# --------------------------------------------------------------------------- #


def _impossible(
    cases: Mapping[str, _Case],
    limits: Mapping[str, Decimal | None],
    pins: list[str],
    required: frozenset[str],
) -> list[dict[str, Any]]:
    """Every reason, seen before anything is chosen, that the constraints cannot be met."""
    reasons: list[dict[str, Any]] = []

    def refuse(code: str, message: str, **detail: Any) -> None:
        reasons.append({"code": code, "message": message, **detail})

    for limit, allowed in limits.items():
        if allowed is None:
            refuse(
                "invalid_limit",
                f"The {LIMITS[limit]} must be a number of zero or more.",
                limit=limit,
            )

    pinned = [cases[pin] for pin in pins if pin in cases]
    for pin in pins:
        if pin not in cases:
            refuse("unknown_pin", f"Pinned case {pin!r} is not one of the candidates.", id=pin)
    for case in pinned:
        for limit in case.unknown(limits):
            refuse(
                f"pin_unknown_{_FIGURES[limit]}",
                f"Pinned case {case.id!r} has no known {_FIGURES[limit]}, so it cannot be "
                f"shown to fit the {LIMITS[limit]}.",
                id=case.id,
                limit=limit,
            )
    for limit, allowed in limits.items():
        taken = sum(case.takes[limit] or 0 for case in pinned)
        if allowed is not None and taken > allowed:
            refuse(
                "pins_exceed_limit",
                f"The pins take {_quantity(limit, taken)}, over the {LIMITS[limit]} of "
                f"{_quantity(limit, allowed)}.",
                limit=limit,
            )

    for tag in sorted(required):
        carriers = [case for case in cases.values() if tag in case.tags]
        if not carriers:
            refuse("uncoverable_tag", f"No candidate carries required tag {tag!r}.", tag=tag)
        elif all(case.unknown(limits) for case in carriers):
            for limit in _FIGURES:
                ids = [case.id for case in carriers if limit in case.unknown(limits)]
                if ids:
                    refuse(
                        f"tag_unknown_{_FIGURES[limit]}",
                        f"Required tag {tag!r} cannot be covered: {_named('case', ids)} "
                        f"{'has' if len(ids) == 1 else 'have'} no known {_FIGURES[limit]}, so "
                        f"cannot be shown to fit the {LIMITS[limit]}.",
                        tag=tag,
                        limit=limit,
                        ids=ids,
                    )
    return reasons


# --------------------------------------------------------------------------- #
# Covering the required tags
# --------------------------------------------------------------------------- #


def _cover_required_tags(draft: _Draft, pool: list[_Case]) -> list[dict[str, Any]]:
    """Take cases until every required tag is covered; else why no choice of them can be.

    The preferred case is taken only if the tags it leaves can still be covered with what it
    leaves of the limits, so a selection that exists is always found.
    """
    limits = list(draft.left)
    memo: dict[frozenset[str], list[tuple[Decimal, ...]]] = {}

    def covers(tags: frozenset[str]) -> list[tuple[Decimal, ...]]:
        return _cheapest_covers(tags, pool, limits, memo)

    def coverable(tags: frozenset[str], left: list[Decimal]) -> bool:
        return any(all(map(le, cover, left)) for cover in covers(tags))

    if not coverable(draft.needed, list(draft.left.values())):
        return [_cover_problem(draft, covers(draft.needed))]
    while needed := draft.needed:
        carriers = [case for case in pool if needed.intersection(case.tags)]
        draft.take(
            next(
                case
                for case in sorted(carriers, key=draft.rank)
                if coverable(
                    needed.difference(case.tags),
                    [draft.left[limit] - case.takes[limit] for limit in limits],
                )
            ),
            "required_tag",
        )
    return []


def _cheapest_covers(
    tags: frozenset[str],
    pool: list[_Case],
    limits: list[str],
    memo: dict[frozenset[str], list[tuple[Decimal, ...]]],
) -> list[tuple[Decimal, ...]]:
    """What covering ``tags`` takes of each of ``limits``, for every way worth considering.

    Exact: however ``tags`` are covered, some entry takes no more of any limit. So they fit
    in what is left if and only if an entry does. Some selected case has to carry the first
    tag, so each case that does is tried with the cheapest covers of the tags it leaves, and
    an entry another one beats on every limit is dropped, which is what keeps this small.
    """
    if not tags:
        return [(Decimal(0),) * len(limits)]
    if tags not in memo:
        first = min(tags)
        kept: list[tuple[Decimal, ...]] = []
        for cover in sorted(
            {
                tuple(map(add, (case.takes[limit] for limit in limits), rest))
                for case in pool
                if first in case.tags
                for rest in _cheapest_covers(tags.difference(case.tags), pool, limits, memo)
            }
        ):
            # Newest first: in sorted order, what beats an entry is most often right before it.
            if not any(all(map(le, other, cover)) for other in reversed(kept)):
                kept.append(cover)
        memo[tags] = kept
    return memo[tags]


def _cover_problem(draft: _Draft, covers: list[tuple[Decimal, ...]]) -> dict[str, Any]:
    """Why the required tags do not fit: the limits too small on their own, or all at once."""
    least = dict(zip(draft.left, map(min, zip(*covers, strict=True)), strict=True))
    short = [limit for limit, left in draft.left.items() if least[limit] > left]
    tags = sorted(draft.needed)
    if short:
        needs = " and ".join(_shortfall(limit, least[limit], draft.left[limit]) for limit in short)
        message = f"Covering required {_named('tag', tags)} takes at least {needs}."
    else:
        message = (
            f"Required {_named('tag', tags)} can be covered within each limit on its own, but "
            "no choice of cases fits all of them together."
        )
    return {
        "code": "required_tags_exceed_limits",
        "message": message,
        "tags": tags,
        "limits": short or list(draft.left),
    }


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #


def _row(case: _Case, reason: str, message: str, **extra: Any) -> dict[str, Any]:
    """One selected or omitted case: why, and the facts it was judged by."""
    cost, runtime = case.takes["max_cost_usd"], case.takes["max_runtime_s"]
    return {
        "id": case.id,
        "reason": reason,
        "message": message,
        "tags": case.tags,
        "cost_usd": None if cost is None else float(cost),
        "runtime_s": None if runtime is None else float(runtime),
        **extra,
    }


def _omitted(
    case: _Case, draft: _Draft, limits: Mapping[str, Any], *, refused: bool
) -> dict[str, Any]:
    """Why ``case`` is not selected. An unknown figure comes first: it rules a case out."""
    if unknown := case.unknown(limits):
        figure = _FIGURES[unknown[0]]
        return _row(
            case,
            f"unknown_{figure}",
            f"Its {figure} is unknown, so it cannot be shown to fit the {LIMITS[unknown[0]]}.",
        )
    if refused:
        return _row(case, "infeasible", "Nothing is selected: the constraints cannot all be met.")
    if not case.detections:
        return _row(case, "no_detections", "It caught no regression in this history.")
    added = draft.adds(case)
    if not added:
        return _row(
            case,
            "no_additional_detections",
            "Every regression it caught is already caught by the selection.",
        )
    over = draft.over(case)
    needs = " and ".join(_shortfall(limit, case.takes[limit], draft.left[limit]) for limit in over)
    return _row(
        case,
        f"exceeds_{over[0]}",
        f"It would catch {_count(added, 'more regression')}, but takes {needs}.",
    )


def _totals(selected: list[_Case], candidates: Iterable[_Case]) -> dict[str, Any]:
    """What the selection takes and catches. A figure one of its cases lacks has no total."""

    def total(limit: str) -> tuple[float | None, float, int]:
        known = [case.takes[limit] for case in selected if case.takes[limit] is not None]
        amount, unknown = float(sum(known)), len(selected) - len(known)
        return None if unknown else amount, amount, unknown

    cost, known_cost, unpriced = total("max_cost_usd")
    runtime, known_runtime, untimed = total("max_runtime_s")
    return {
        "cases": len(selected),
        "cost_usd": cost,
        "known_cost_usd": known_cost,
        "unknown_cost_count": unpriced,
        "runtime_s": runtime,
        "known_runtime_s": known_runtime,
        "unknown_runtime_count": untimed,
        "detections": len(frozenset().union(*(case.detections for case in selected))),
        "detections_available": len(frozenset().union(*(case.detections for case in candidates))),
    }


def _quantity(limit: str, amount: Decimal) -> str:
    """An amount of a limit in its unit: ``3 cases``, ``$0.0125``, ``40 s``."""
    figure = f"{Decimal(f'{amount:.6g}').normalize():f}"
    if limit == "max_cases":
        return f"{figure} case{'' if amount == 1 else 's'}"
    return f"${figure}" if limit == "max_cost_usd" else f"{figure} s"


def _shortfall(limit: str, takes: Decimal, left: Decimal) -> str:
    """``$0.2 ($0.15 left of the estimated spend limit)``."""
    remaining = _quantity(limit, left) if left else "none"
    return f"{_quantity(limit, takes)} ({remaining} left of the {LIMITS[limit]})"


def _count(items: list[str], noun: str) -> str:
    """``1 regression``, ``2 regressions``."""
    return f"{len(items)} {noun}{'' if len(items) == 1 else 's'}"


def _named(noun: str, names: list[str]) -> str:
    """``tag ui``, ``tags api, ui``."""
    return f"{noun}{'' if len(names) == 1 else 's'} {', '.join(names)}"
