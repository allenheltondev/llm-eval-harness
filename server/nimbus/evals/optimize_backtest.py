"""Backtest a budgeted case selection against held-out history (#118).

Pure function over comparisons (the #116 shape: ``id``, ``ts``, ``reference``,
``candidate``, optional ``repeats``/``user``): no reads, no model calls. The
router or CLI hands stored comparisons here, so the UI, the API and any CLI
caller mean the same thing by "backtest".

The split
---------
``split_at`` divides history chronologically: a comparison with ``ts`` before
``split_at`` is *training*, one at or after it is *held-out* -- boundary ties
go held-out. A comparison is atomic: its repeats stay nested inside it and
never split across the two sides, and only the comparison's own ``ts`` places
it.

Selection inputs come from training alone
-----------------------------------------
Each case's detections (the comparison ids where the reference passed and the
candidate failed -- #116's "catch") are recomputed from the training side
only, then handed to :func:`nimbus.evals.optimize_selection.select_budgeted_cases`
with the caller's budgets, pins and required tags. Changing held-out outcomes
therefore cannot change the selection; it only changes ``heldout_results``.

Exclusions
----------
A comparison recorded by another signed-in user (``viewer_user`` mismatch) is
excluded as ``restricted`` with ``evaluation_id`` ``None`` and no other
detail -- not its id, date, side or outcomes. A comparison with no paired
outcome on any of the candidate cases (no case where both arms produced a
``passed``/``failed`` verdict) is excluded as ``no_paired_outcomes`` with its
evaluation link. Excluded comparisons count towards neither side, so a side
left with nothing usable makes the history insufficient.

Held-out results
----------------
A held-out comparison with at least one catch is a *regression*. The selection
*detects* it when at least one of its caught cases is selected, and *misses*
it otherwise; ``detection_rate`` is ``detected / regressions_total`` and
``None`` when there are no held-out regressions (zero denominator). The
numbers are computed mechanically against whatever selection was produced --
an empty one detects nothing -- and every result carries
``label: "historical estimate"`` and ``is_estimate: true``: backtest numbers
are estimates, not measurements of a deployed suite.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from nimbus.evals.optimize_selection import select_budgeted_cases

#: Outcomes that count as a verdict on either arm (#116); anything else
#: (``error``, ``judge_error``, missing) is not a paired outcome.
VALID = frozenset({"passed", "failed"})

#: The label every backtest result carries: held-out numbers are estimates.
LABEL = "historical estimate"

#: Why a selection was not produced, in the order the checks run.
INSUFFICIENT_HISTORY = "insufficient_history"

_HEURISTIC = (
    "Chronological split at split_at (ties held-out); per-case detections "
    "recomputed from training comparisons alone, then budgeted selection as in "
    "#117 (pins, required tags, distinct detections, unknown cost never free). "
    "Held-out regressions are scored against that selection; the numbers are a "
    "historical estimate, not a measurement of a deployed suite."
)


class OptimizeBacktestError(ValueError):
    """A backtest request that cannot be answered as asked, and why."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _parse_ts(value: Any) -> datetime | None:
    """Parse a timestamp to UTC; ``None`` when it cannot be read."""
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


def _ts_json(value: Any) -> Any:
    """Echo a timestamp JSON-ably: strings stay as given, datetimes become ISO."""
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _link(evaluation_id: Any) -> str | None:
    """The web UI's page for one evaluation (the SPA reads the ``#/`` route).

    The same link the CLI prints, minus the stack URL, which a pure function
    does not know.
    """
    if evaluation_id is None:
        return None
    return f"#/evals/{evaluation_id}"


def _outcome(comparison: Mapping[str, Any], side: str, case_id: Any) -> Any:
    """One arm's outcome for a case in a comparison (``None`` when absent)."""
    outcomes = comparison.get(side)
    return outcomes.get(case_id) if isinstance(outcomes, Mapping) else None


def _catches(comparison: Mapping[str, Any], case_id: Any) -> bool:
    """A regression catch: the reference passed and the candidate failed (#116)."""
    return _outcome(comparison, "reference", case_id) == "passed" and _outcome(
        comparison, "candidate", case_id
    ) == "failed"


def _paired(comparison: Mapping[str, Any], case_ids: Sequence[Any]) -> bool:
    """Whether both arms produced a verdict for at least one candidate case."""
    return any(
        _outcome(comparison, "reference", case_id) in VALID
        and _outcome(comparison, "candidate", case_id) in VALID
        for case_id in case_ids
    )


def _empty_totals() -> dict[str, Any]:
    """The totals #117 reports for an empty selection."""
    return {
        "case_count": 0,
        "cost_usd": 0,
        "known_cost_usd": 0,
        "unknown_cost_count": 0,
        "runtime_s": 0,
        "known_runtime_s": 0,
        "unknown_runtime_count": 0,
        "detections": 0,
        "detection_ids": [],
    }


def backtest_selection(
    comparisons: Sequence[Mapping[str, Any]],
    *,
    cases: Sequence[Mapping[str, Any]],
    split_at: Any,
    max_cases: int | None = None,
    max_cost_usd: float | None = None,
    max_runtime_s: float | None = None,
    pinned_ids: Sequence[Any] = (),
    required_tags: Sequence[Any] = (),
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """Backtest a budgeted selection of ``cases`` against held-out comparisons.

    Returns the split (``training``/``heldout`` with counts, comparison ids and
    date bounds), the ``selection`` (#117's result, computed from training
    alone), ``feasible``/``reasons``/``constraints``, ``exclusions``, and
    ``heldout_results`` scoring the selection against the held-out side.
    Raises :class:`OptimizeBacktestError` for an unreadable ``split_at`` or a
    repeated case id.
    """
    split = _parse_ts(split_at)
    if split is None:
        raise OptimizeBacktestError(
            "invalid_split_at", f"split_at is not a readable timestamp: {split_at!r}"
        )

    case_ids = [case["id"] for case in cases]
    if len(set(case_ids)) != len(case_ids):
        raise OptimizeBacktestError("duplicate_case", "duplicate case id in cases")

    exclusions: list[dict[str, Any]] = []
    sides: dict[str, list[tuple[datetime, Mapping[str, Any]]]] = {
        "training": [],
        "heldout": [],
    }
    for comparison in comparisons:
        owner = comparison.get("user") or (comparison.get("config") or {}).get("user")
        if viewer_user is not None and owner is not None and owner != viewer_user:
            # No id, no date, no side, no outcomes: existence is all that is reported.
            exclusions.append({"evaluation_id": None, "reason": "restricted"})
            continue
        ts = _parse_ts(comparison.get("ts"))
        if ts is None:
            exclusions.append(
                {
                    "evaluation_id": comparison.get("id"),
                    "reason": "unparseable_ts",
                    "link": _link(comparison.get("id")),
                }
            )
            continue
        # Boundary ties (ts == split_at) go held-out.
        side = "training" if ts < split else "heldout"
        if not _paired(comparison, case_ids):
            exclusions.append(
                {
                    "evaluation_id": comparison.get("id"),
                    "reason": "no_paired_outcomes",
                    "link": _link(comparison.get("id")),
                }
            )
            continue
        sides[side].append((ts, comparison))

    ordered = {
        side: sorted(entries, key=lambda item: (item[0], str(item[1].get("id"))))
        for side, entries in sides.items()
    }

    def summarize(side: str) -> dict[str, Any]:
        entries = ordered[side]
        return {
            "count": len(entries),
            "comparison_ids": [comparison.get("id") for _, comparison in entries],
            "from": _ts_json(entries[0][1].get("ts")) if entries else None,
            "to": _ts_json(entries[-1][1].get("ts")) if entries else None,
        }

    training = summarize("training")
    heldout = summarize("heldout")

    pinned = list(dict.fromkeys(pinned_ids))
    required = list(dict.fromkeys(required_tags))
    constraints = {
        "max_cases": max_cases,
        "max_cost_usd": max_cost_usd,
        "max_runtime_s": max_runtime_s,
        "pinned_ids": pinned,
        "required_tags": required,
    }

    if not ordered["training"] or not ordered["heldout"]:
        message = (
            "Not enough usable history to backtest: "
            f"{len(ordered['training'])} training and {len(ordered['heldout'])} held-out "
            "comparisons; both sides need at least one."
        )
        reasons = [{"code": INSUFFICIENT_HISTORY, "message": message}]
        selection: dict[str, Any] = {
            "feasible": False,
            "selected_ids": [],
            "selected": [],
            "omitted": [
                {"id": case_id, "reason": INSUFFICIENT_HISTORY} for case_id in case_ids
            ],
            "reasons": reasons,
            "constraints": constraints,
            "totals": _empty_totals(),
            "heuristic": _HEURISTIC,
        }
        feasible = False
    else:
        # Detection inputs are recomputed from the training side alone, so
        # held-out outcomes cannot influence the selection.
        detections = {
            case_id: sorted(
                (
                    comparison.get("id")
                    for _, comparison in ordered["training"]
                    if _catches(comparison, case_id)
                ),
                key=str,
            )
            for case_id in case_ids
        }
        candidates = [
            {**case, "detections": detections[case["id"]]} for case in cases
        ]
        selection = select_budgeted_cases(
            candidates,
            max_cases=max_cases,
            max_cost_usd=max_cost_usd,
            max_runtime_s=max_runtime_s,
            pinned_ids=pinned_ids,
            required_tags=required_tags,
        )
        feasible = bool(selection["feasible"])
        reasons = list(selection["reasons"])
        constraints = selection["constraints"]

    selected_ids = list(selection["selected_ids"])
    selected = set(selected_ids)

    regressions_total = 0
    detected_ids: list[Any] = []
    missed_ids: list[Any] = []
    detected_links: list[dict[str, Any]] = []
    missed_links: list[dict[str, Any]] = []
    detail: list[dict[str, Any]] = []
    for _, comparison in ordered["heldout"]:
        evaluation_id = comparison.get("id")
        caught = sorted(
            (case_id for case_id in case_ids if _catches(comparison, case_id)), key=str
        )
        if not caught:
            continue
        regressions_total += 1
        hit = [case_id for case_id in caught if case_id in selected]
        link = _link(evaluation_id)
        if hit:
            detected_ids.append(evaluation_id)
            detected_links.append({"evaluation_id": evaluation_id, "link": link})
        else:
            missed_ids.append(evaluation_id)
            missed_links.append({"evaluation_id": evaluation_id, "link": link})
        detail.append(
            {
                "evaluation_id": evaluation_id,
                "link": link,
                "caught_cases": caught,
                "detected_cases": hit,
                "missed_cases": [case_id for case_id in caught if case_id not in selected],
                "detected": bool(hit),
            }
        )

    detected = len(detected_ids)
    heldout_results = {
        "regressions_total": regressions_total,
        "detected": detected,
        "missed": len(missed_ids),
        # Zero held-out regressions is a zero denominator, not a zero rate.
        "detection_rate": (detected / regressions_total if regressions_total else None),
        "detected_comparison_ids": detected_ids,
        "missed_comparison_ids": missed_ids,
        "missed_links": missed_links,
        "detected_links": detected_links,
        "comparisons": detail,
    }

    return {
        "split_at": _ts_json(split_at),
        "training": training,
        "heldout": heldout,
        "feasible": feasible,
        "selection": selection,
        "selected_ids": selected_ids,
        "reasons": reasons,
        "constraints": constraints,
        "exclusions": exclusions,
        "heldout_results": heldout_results,
        "label": LABEL,
        "is_estimate": True,
    }
