"""Backtest a suite selection against held-out history (#118).

Pure function over stored comparisons (the #116 shape): no reads, no model
calls. The router, the UI and any CLI caller hand the same comparisons here,
so everyone means the same thing by "training" and "held-out".

What the backtest answers
-------------------------
"If the suite had been selected on the history *before* ``split_at`` and then
run unchanged over the history *at and after* it, which of the held-out
regressions would it have caught?" The selection is computed from training
comparisons alone -- detections, costs, runtimes, tags -- so changing a
held-out outcome changes the score, never the selection. The result is
labelled a historical estimate: one split of one history, not a guarantee.

Split
-----
``ts < split_at`` is training, ``ts >= split_at`` is held-out, so a
comparison exactly at the boundary goes held-out. A comparison's repeats are
nested inside it (the #116 shape), so the comparison and all its repeats
always stay on one side. Comparisons whose ``ts`` cannot be read are excluded
(``no_timestamp``); so are comparisons with no paired outcome on any suite
case (``no_paired_outcomes``) and history recorded by another signed-in user
(``restricted``, reported with no id or detail). Exclusions are out of the
dataset: each side reports only the comparisons actually used.

Selection
---------
Candidates are the suite's cases with the detections each one caught in
*training* (reference passed, candidate failed -- the #116 catch), ranked by
:func:`nimbus.evals.optimize_selection.select_budgeted_cases` (#117): pins,
required tags, distinct detections, unknown cost never free. With no usable
training or no usable held-out comparison there is nothing to backtest:
``feasible`` is false, the reason code is ``insufficient_history`` and the
selection is empty.

Held-out scoring
----------------
Regressions are counted per comparison, the #116 vocabulary (a comparison
*is* a regression when any case catches one). A held-out regression is
*detected* when at least one case that catches it is in the selection,
otherwise *missed*; ``detection_rate`` is detected/total and ``None`` when
there are no held-out regressions (zero denominator). Misses and exclusions
carry ``#/evals/<id>`` links to the affected evaluations. The held-out side is
always scored against the final selection, so when the backtest is infeasible
the empty selection misses every held-out regression.

Timestamps in the result are UTC ISO-8601 strings (``datetime.isoformat()``
after parsing, so ``Z`` reads back as ``+00:00``), and comparison ids within
one side are ordered chronologically, ties by id.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from nimbus.evals.optimize_selection import select_budgeted_cases

#: Outcomes that count as a verdict; anything else (error, missing) is not.
VALID = {"passed", "failed"}

#: The label every backtest result carries: history estimates, not promises.
LABEL = "historical estimate"

_HEURISTIC = (
    "Split chronologically at split_at (boundary ties held-out); select on "
    "training comparisons alone with the #117 budgeted selection (pins, "
    "required tags, distinct detections, unknown cost never free); score the "
    "selection against held-out regressions per comparison."
)


class OptimizeBacktestError(ValueError):
    """A backtest request that cannot be answered as asked, and why."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _parse_ts(value: Any) -> datetime | None:
    """Read a timestamp as UTC; ``None`` when the value is not one."""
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


def _link(evaluation_id: Any) -> str:
    """The web UI's page for one evaluation (the SPA reads the ``#/`` route)."""
    return f"#/evals/{quote(str(evaluation_id), safe='')}"


def _outcome(comparison: Mapping[str, Any], side: str, case_id: Any) -> Any:
    outcomes = comparison.get(side)
    return outcomes.get(case_id) if isinstance(outcomes, Mapping) else None


def _catches(comparison: Mapping[str, Any], case_id: Any) -> bool:
    """A regression caught on this case: reference passed, candidate failed."""
    return (
        _outcome(comparison, "reference", case_id) == "passed"
        and _outcome(comparison, "candidate", case_id) == "failed"
    )


def _paired(comparison: Mapping[str, Any], case_ids: list[Any]) -> bool:
    """Whether any suite case has a verdict on both arms in this comparison."""
    return any(
        _outcome(comparison, "reference", case_id) in VALID
        and _outcome(comparison, "candidate", case_id) in VALID
        for case_id in case_ids
    )


def _side(rows: list[tuple[datetime, Mapping[str, Any]]]) -> dict[str, Any]:
    """One side of the split: its comparisons, chronologically, with dates."""
    ordered = sorted(rows, key=lambda row: (row[0], str(row[1].get("id"))))
    return {
        "count": len(ordered),
        "comparison_ids": [comparison.get("id") for _, comparison in ordered],
        "from": ordered[0][0].isoformat() if ordered else None,
        "to": ordered[-1][0].isoformat() if ordered else None,
    }


def backtest_selection(
    comparisons: list[Mapping[str, Any]],
    *,
    cases: list[Mapping[str, Any]],
    split_at: Any,
    max_cases: int | None = None,
    max_cost_usd: float | None = None,
    max_runtime_s: float | None = None,
    pinned_ids: tuple[str, ...] | list[str] = (),
    required_tags: tuple[str, ...] | list[str] = (),
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """Backtest the #117 selection of ``cases`` against held-out comparisons.

    Returns the split (``training``/``heldout`` with counts, ids and dates),
    the ``selection`` computed from training alone, ``exclusions`` with
    reasons, the ``heldout_results`` (detections, misses, links) and the
    estimate labelling. See the module docstring for the semantics.
    """
    split = _parse_ts(split_at)
    if split is None:
        raise OptimizeBacktestError(
            "invalid_split_at", f"split_at is not a readable timestamp: {split_at!r}"
        )
    cases = [dict(case) for case in cases]
    case_ids = [case["id"] for case in cases]

    exclusions: list[dict[str, Any]] = []
    usable: list[tuple[datetime, Mapping[str, Any]]] = []
    for comparison in comparisons:
        owner = comparison.get("user") or (comparison.get("config") or {}).get("user")
        if viewer_user is not None and owner is not None and owner != viewer_user:
            # No id, no link, no dates: existence is all that is reported.
            exclusions.append({"evaluation_id": None, "reason": "restricted"})
            continue
        ts = _parse_ts(comparison.get("ts"))
        if ts is None:
            exclusions.append(
                {
                    "evaluation_id": comparison.get("id"),
                    "reason": "no_timestamp",
                    "link": _link(comparison.get("id")),
                }
            )
            continue
        if not _paired(comparison, case_ids):
            exclusions.append(
                {
                    "evaluation_id": comparison.get("id"),
                    "reason": "no_paired_outcomes",
                    "link": _link(comparison.get("id")),
                }
            )
            continue
        usable.append((ts, comparison))

    training = [row for row in usable if row[0] < split]
    heldout = [row for row in usable if row[0] >= split]

    constraints = {
        "max_cases": max_cases,
        "max_cost_usd": max_cost_usd,
        "max_runtime_s": max_runtime_s,
        "pinned_ids": list(dict.fromkeys(pinned_ids)),
        "required_tags": list(dict.fromkeys(required_tags)),
    }

    # Selection inputs recomputed from training alone: the detections each
    # case caught before the split, never anything held-out.
    candidates = []
    for case in cases:
        case_id = case["id"]
        candidates.append(
            {
                "id": case_id,
                "tags": list(
                    case.get("tags") or ([case["category"]] if case.get("category") else [])
                ),
                "cost_usd": case.get("cost_usd"),
                "runtime_s": case.get("runtime_s", case.get("duration_s")),
                "detections": sorted(
                    (
                        comparison.get("id")
                        for _, comparison in training
                        if _catches(comparison, case_id)
                    ),
                    key=str,
                ),
            }
        )

    if not training or not heldout:
        reasons: list[dict[str, Any]] = [
            {
                "code": "insufficient_history",
                "message": (
                    f"Insufficient history to backtest: {len(training)} training and "
                    f"{len(heldout)} held-out usable comparisons; a backtest needs at "
                    "least one of each (paired outcomes, readable ts, not restricted)."
                ),
            }
        ]
        selection = {
            "feasible": False,
            "selected_ids": [],
            "selected": [],
            "omitted": [
                {"id": case["id"], "reason": "insufficient_history"} for case in cases
            ],
            "reasons": reasons,
            "constraints": constraints,
            "totals": {
                "case_count": 0,
                "cost_usd": 0,
                "known_cost_usd": 0,
                "unknown_cost_count": 0,
                "runtime_s": 0,
                "known_runtime_s": 0,
                "unknown_runtime_count": 0,
                "detections": 0,
                "detection_ids": [],
            },
            "heuristic": _HEURISTIC,
        }
    else:
        selection = select_budgeted_cases(
            candidates,
            max_cases=max_cases,
            max_cost_usd=max_cost_usd,
            max_runtime_s=max_runtime_s,
            pinned_ids=pinned_ids,
            required_tags=required_tags,
        )
        reasons = list(selection["reasons"])

    selected_ids = list(selection["selected_ids"])
    selected_set = set(selected_ids)

    # Held-out scoring: per comparison (the #116 vocabulary), detected when a
    # selected case catches the regression.
    detected_ids: list[Any] = []
    missed_ids: list[Any] = []
    rows: list[dict[str, Any]] = []
    for ts, comparison in sorted(heldout, key=lambda row: (row[0], str(row[1].get("id")))):
        comparison_id = comparison.get("id")
        catching = [case["id"] for case in cases if _catches(comparison, case["id"])]
        if not catching:
            continue
        hit = [case_id for case_id in catching if case_id in selected_set]
        missed_cases = [case_id for case_id in catching if case_id not in selected_set]
        (detected_ids if hit else missed_ids).append(comparison_id)
        rows.append(
            {
                "evaluation_id": comparison_id,
                "link": _link(comparison_id),
                "ts": ts.isoformat(),
                "regression_case_ids": catching,
                "detected_case_ids": hit,
                "missed_case_ids": missed_cases,
                "detected": bool(hit),
            }
        )
    regressions_total = len(detected_ids) + len(missed_ids)
    heldout_results = {
        "regressions_total": regressions_total,
        "detected": len(detected_ids),
        "missed": len(missed_ids),
        "detection_rate": (len(detected_ids) / regressions_total)
        if regressions_total
        else None,
        "detected_comparison_ids": detected_ids,
        "missed_comparison_ids": missed_ids,
        "missed_links": [
            {"evaluation_id": comparison_id, "link": _link(comparison_id)}
            for comparison_id in missed_ids
        ],
        "detected_links": [
            {"evaluation_id": comparison_id, "link": _link(comparison_id)}
            for comparison_id in detected_ids
        ],
        "comparisons": rows,
    }

    return {
        "split_at": split.isoformat(),
        "training": _side(training),
        "heldout": _side(heldout),
        "feasible": bool(selection["feasible"]),
        "selection": selection,
        "selected_ids": selected_ids,
        "reasons": reasons,
        "constraints": selection["constraints"],
        "exclusions": exclusions,
        "heldout_results": heldout_results,
        "candidates": candidates,
        "label": LABEL,
        "is_estimate": True,
    }
