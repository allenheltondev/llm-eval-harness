"""Backtest a case selection against comparisons it has not seen (#118).

Pure functions over stored comparisons: no reads, no model calls, JSON-able
output. The question is the one a smaller suite always raises: had these cases
been chosen back then, which later regressions would they have caught?

The split
---------
A comparison falls on one side of ``split_at``, whole, by its ``ts``: before it is
*training*, at or after it is *held-out*, so a tie is never learned from. Its
repeats are part of it and go with it.

Training chooses, held-out only scores
--------------------------------------
Everything :func:`~nimbus.evals.optimize_selection.select_budgeted_cases` is given
is worked out here from the training comparisons alone, and returned as
``selection_inputs``: the regressions each case caught (which rank it, and which
discount it where it overlaps with a case already chosen), what it costs and how
long it takes. A count the caller already had for a case is ignored, since it may
have been taken over the whole history. No held-out outcome reaches the choice:
change one and only the score can change (or, when no held-out comparison is left
with a verdict, there is nothing to backtest at all).

A regression is what :mod:`nimbus.evals.optimize_reliability` says it is: the
reference passed a case and the candidate failed it. An error or a missing result is
not a verdict, and outcomes for cases that ``cases`` does not list are not counted.
A held-out comparison that regressed is *detected* when a selected case is among
those that caught it, and *missed* when none is.

What it is not
--------------
A forecast. Every result carries ``label`` and ``is_estimate``: it says what a
selection would have caught in one stretch of history, and nothing about regressions
that have not happened yet. When no held-out comparison regressed there is no rate at
all (``None``), rather than a perfect one.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import quote

from nimbus.errors import AppError
from nimbus.evals.optimize_history import _parse_ts, arm_label
from nimbus.evals.optimize_selection import select_budgeted_cases

#: What every backtest result says it is.
ESTIMATE_LABEL = "historical estimate"

#: The most run records one backtest reads to estimate what cases cost and how long they take.
MAX_USAGE_RUNS = 400

#: Outcomes that are a verdict on the case.
_VERDICTS = ("passed", "failed")

#: Preview exclusions that were never about the suite and dates being backtested.
_UNRELATED = frozenset({"not_suite", "different_suite", "outside_window"})


class OptimizeBacktestError(AppError):
    """A backtest that cannot be run as asked, and why."""

    status_code = 400
    code = "optimize_backtest_failed"


def evaluation_link(evaluation_id: str) -> str:
    """The web app's page for one evaluation (``app/src/routing.ts``)."""
    return f"#/evals/{quote(evaluation_id, safe='')}"


def compare_link(reference_id: str, candidate_id: str) -> str:
    """The web app's side-by-side view of a comparison's two evaluations."""
    return f"#/evals/compare/{quote(reference_id, safe='')},{quote(candidate_id, safe='')}"


# --------------------------------------------------------------------------- #
# Time
# --------------------------------------------------------------------------- #


def _plain(value: Any) -> Any:
    """A time as JSON carries it: a date object as ISO 8601, anything else as it was given."""
    return value.isoformat() if isinstance(value, date) else value


def _instant(value: Any) -> datetime | None:
    """ISO 8601 text, a date object or epoch seconds as a UTC time; ``None`` if unreadable."""
    value = _plain(value)
    if isinstance(value, int | float) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value, UTC)
        except (OverflowError, ValueError, OSError):
            return None
    return _parse_ts(value)


def _split_time(split_at: Any) -> datetime:
    split = _instant(split_at)
    if split is None:
        raise OptimizeBacktestError(
            "`split_at` is not a date and time",
            detail={"split_at": str(split_at)},
            code="optimize_split_invalid",
        )
    return split


def _side_of(at: datetime, split: datetime) -> str:
    """The side of the split a time falls on. A tie is held out, never learned from."""
    return "training" if at < split else "heldout"


# --------------------------------------------------------------------------- #
# The backtest
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _Comparison:
    """A comparison the backtest can use: when it was made, and what it caught."""

    id: str
    at: datetime
    #: ``at`` as the caller wrote it.
    ts: Any
    #: The cases that caught a regression in it; empty when nothing regressed.
    caught: frozenset[str]
    #: ``{case_id: {"cost_usd", "duration_s"}}``, where that was recorded.
    usage: Mapping[str, Any]
    #: The reference evaluation, when the comparison names it.
    reference_id: str | None


def _exclusion(
    reason: str, message: str, evaluation_id: str | None = None, side: str | None = None
) -> dict[str, Any]:
    return {
        "evaluation_id": evaluation_id,
        "reason": reason,
        "message": message,
        "link": evaluation_link(evaluation_id) if evaluation_id is not None else None,
        "side": side,
    }


def _screen(
    comparisons: Iterable[Mapping[str, Any]],
    case_ids: Sequence[str],
    split: datetime,
    viewer_user: str | None,
) -> tuple[list[_Comparison], list[dict[str, Any]]]:
    """The comparisons a backtest can use, oldest first, and why the others are left out."""
    usable: dict[str, _Comparison] = {}
    exclusions: list[dict[str, Any]] = []
    for raw in comparisons:
        owner = raw.get("user") or (raw.get("config") or {}).get("user")
        if viewer_user is not None and owner is not None and owner != viewer_user:
            # No id, date or side: that it exists is all that is reported.
            exclusions.append(
                _exclusion("restricted", "Recorded by another user; its results are not shown.")
            )
            continue
        comparison_id = raw["id"]
        at = _instant(raw.get("ts"))
        if at is None:
            exclusions.append(
                _exclusion(
                    "undated",
                    "Has no readable date, so it belongs to neither side of the split.",
                    comparison_id,
                )
            )
            continue
        if comparison_id in usable:
            # Counted again, one comparison could be learned from and scored on.
            exclusions.append(
                _exclusion(
                    "duplicate", "Repeats a comparison that is already counted.", comparison_id
                )
            )
            continue
        reference, candidate = raw.get("reference") or {}, raw.get("candidate") or {}
        paired = [
            case_id
            for case_id in case_ids
            if reference.get(case_id) in _VERDICTS and candidate.get(case_id) in _VERDICTS
        ]
        if not paired:
            exclusions.append(
                _exclusion(
                    "no_paired_outcomes",
                    "No case has a verdict from both arms.",
                    comparison_id,
                    _side_of(at, split),
                )
            )
            continue
        usable[comparison_id] = _Comparison(
            id=comparison_id,
            at=at,
            ts=_plain(raw["ts"]),
            caught=frozenset(
                case_id
                for case_id in paired
                if reference[case_id] == "passed" and candidate[case_id] == "failed"
            ),
            usage=raw.get("usage") or {},
            reference_id=raw.get("reference_id"),
        )
    return sorted(usable.values(), key=lambda item: (item.at, item.id)), exclusions


def _estimate(stated: float | None, recorded: Iterable[float | None]) -> float | None:
    """The caller's figure when it gave one, else the mean of what was recorded.

    ``None`` when neither exists. That is unknown, and the selection never treats it as free.
    """
    if stated is not None:
        return stated
    known = [value for value in recorded if value is not None]
    return sum(known) / len(known) if known else None


def _selection_input(case: Mapping[str, Any], training: Sequence[_Comparison]) -> dict[str, Any]:
    """What the selection may know about a case: nothing the training comparisons do not say.

    Built field by field rather than from a copy of ``case``: the selection also reads
    detections under other names, and a caller's would have seen the held-out side.
    """
    case_id = case["id"]
    usage = [comparison.usage.get(case_id) or {} for comparison in training]
    return {
        "id": case_id,
        "tags": list(case.get("tags") or ([case["category"]] if case.get("category") else [])),
        "detections": [comparison.id for comparison in training if case_id in comparison.caught],
        "cost_usd": _estimate(case.get("cost_usd"), (entry.get("cost_usd") for entry in usage)),
        "runtime_s": _estimate(case.get("runtime_s"), (entry.get("duration_s") for entry in usage)),
    }


def _insufficient_history(
    training: Sequence[_Comparison], heldout: Sequence[_Comparison]
) -> dict[str, Any]:
    if training:
        message = (
            "No usable comparison was made at or after the split, so there is nothing to test "
            "a selection on. Move the split earlier."
        )
    elif heldout:
        message = (
            "No usable comparison was made before the split, so there is nothing to choose "
            "cases from. Move the split later."
        )
    else:
        message = "There is no usable comparison on either side of the split."
    return {"code": "insufficient_history", "message": message}


def _side(comparisons: Sequence[_Comparison]) -> dict[str, Any]:
    return {
        "count": len(comparisons),
        "comparison_ids": [comparison.id for comparison in comparisons],
        "from": comparisons[0].ts if comparisons else None,
        "to": comparisons[-1].ts if comparisons else None,
        # How many of them regressed at all, whichever case caught it.
        "regressions": sum(1 for comparison in comparisons if comparison.caught),
    }


def _score(
    heldout: Sequence[_Comparison], selected_ids: Iterable[str], inputs: Sequence[dict[str, Any]]
) -> dict[str, Any]:
    """Which held-out regressions the selected cases caught, and which they missed."""
    selected = set(selected_ids)
    caught_before = {entry["id"] for entry in inputs if entry["detections"]}
    detected: list[dict[str, Any]] = []
    missed: list[dict[str, Any]] = []
    for comparison in heldout:
        if not comparison.caught:
            continue
        detected_by = sorted(comparison.caught & selected)
        (detected if detected_by else missed).append(
            {
                "evaluation_id": comparison.id,
                "link": evaluation_link(comparison.id),
                "compare_link": (
                    compare_link(comparison.reference_id, comparison.id)
                    if comparison.reference_id is not None
                    else None
                ),
                "ts": comparison.ts,
                "caught_by": sorted(comparison.caught),
                "detected_by": detected_by,
                # No case that caught it had caught anything in training, so nothing
                # there could have pointed to it.
                "novel": comparison.caught.isdisjoint(caught_before),
            }
        )
    total = len(detected) + len(missed)
    return {
        "regressions_total": total,
        "detected": len(detected),
        "missed": len(missed),
        "detection_rate": len(detected) / total if total else None,
        "detected_comparison_ids": [entry["evaluation_id"] for entry in detected],
        "missed_comparison_ids": [entry["evaluation_id"] for entry in missed],
        "detected_links": detected,
        "missed_links": missed,
    }


def backtest_selection(
    comparisons: Iterable[Mapping[str, Any]],
    *,
    cases: Sequence[Mapping[str, Any]],
    split_at: str | float | date,
    max_cases: int | None = None,
    max_cost_usd: float | None = None,
    max_runtime_s: float | None = None,
    pinned_ids: Iterable[str] = (),
    required_tags: Iterable[str] = (),
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """Choose cases from the comparisons before ``split_at``, then score them on the rest.

    ``comparisons`` are those of
    :func:`~nimbus.evals.optimize_reliability.summarize_case_reliability`: ``{id, ts,
    reference, candidate, usage?, user?}``, the arms mapping case ids to outcomes.
    ``cases`` is ``[{id, tags?, category?, cost_usd?, runtime_s?}]``. A cost or runtime
    left out (or ``None``) is the mean of the training comparisons' ``usage``; leave
    them out unless they were measured before the split. The limits, pins and required
    tags are :func:`~nimbus.evals.optimize_selection.select_budgeted_cases`'s.

    ``selection`` is that function's whole answer, with its ``feasible``, ``reasons`` and
    ``constraints`` repeated at the top. With no usable comparison on one side of the
    split it is empty and the reason is ``insufficient_history``. A selection that is not
    feasible is not scored: ``heldout_results`` then counts nothing, because a rate of
    zero would read as one that was tried and caught nothing.
    """
    split = _split_time(split_at)
    usable, exclusions = _screen(comparisons, [case["id"] for case in cases], split, viewer_user)
    training = [item for item in usable if _side_of(item.at, split) == "training"]
    heldout = [item for item in usable if _side_of(item.at, split) == "heldout"]

    inputs = [_selection_input(case, training) for case in cases]
    enough = bool(training and heldout)
    selection = select_budgeted_cases(
        inputs if enough else [],
        max_cases=max_cases,
        max_cost_usd=max_cost_usd,
        max_runtime_s=max_runtime_s,
        pinned_ids=pinned_ids,
        required_tags=required_tags,
    )
    if not enough:
        # Chosen from no cases, so already empty; only the reason is this module's to give.
        reason = _insufficient_history(training, heldout)
        selection = {
            **selection,
            "feasible": False,
            "reasons": [reason],
            "omitted": [
                {"id": case_id, "reason": reason["code"]}
                for case_id in sorted(entry["id"] for entry in inputs)
            ],
        }
    return {
        "label": ESTIMATE_LABEL,
        "is_estimate": True,
        "split_at": _plain(split_at),
        "training": _side(training),
        "heldout": _side(heldout),
        "feasible": selection["feasible"],
        "selection": selection,
        "reasons": selection["reasons"],
        "constraints": selection["constraints"],
        "selection_inputs": inputs,
        "exclusions": exclusions,
        "heldout_results": _score(
            heldout if selection["feasible"] else [], selection["selected_ids"], inputs
        ),
    }


# --------------------------------------------------------------------------- #
# From stored history
# --------------------------------------------------------------------------- #


def comparisons_from_history(history: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The comparisons in a :mod:`nimbus.evals.optimize_history` preview with both arms named.

    There is one per candidate evaluation, against the latest reference evaluation that had
    run by then (or the first one, when none had). Pairing every candidate with every
    reference instead would repeat a candidate's results on both sides of a split, and the
    held-out side would no longer be unseen. A comparison is dated by the later of its two
    evaluations, so nothing recorded after the split can reach training.

    Its ``id`` is the candidate evaluation's, ``reference_id`` the reference's, and ``runs``
    names the candidate's run of each repeat of each case, for :func:`usage_from_runs`.
    """
    paired = history["paired"]
    # ``compatible`` is oldest first.
    references = [e for e in history["compatible"] if e["arm"] == paired["reference_arm"]]
    candidates = [e for e in history["compatible"] if e["arm"] == paired["candidate_arm"]]
    reference_times = [_parse_ts(entry["ts"]) for entry in references]
    comparisons = []
    for candidate in candidates:
        at = _parse_ts(candidate["ts"])
        index = max(bisect_right(reference_times, at) - 1, 0)
        comparisons.append(
            {
                "id": candidate["evaluation_id"],
                "ts": max(at, reference_times[index]).isoformat(),
                "reference_id": references[index]["evaluation_id"],
                "reference": {case["id"]: case["outcome"] for case in references[index]["cases"]},
                "candidate": {case["id"]: case["outcome"] for case in candidate["cases"]},
                "runs": {
                    # Results stored before ``repeats`` existed only name the successful runs.
                    case["id"]: [repeat.get("run_id") for repeat in case["repeats"]]
                    or case["run_ids"]
                    for case in candidate["cases"]
                },
            }
        )
    return comparisons


def training_run_ids(
    comparisons: Iterable[Mapping[str, Any]], split_at: Any, limit: int = MAX_USAGE_RUNS
) -> list[str]:
    """The runs to read for cost and runtime: training's, latest comparison first.

    Whole comparisons, until the next would pass ``limit``. A held-out run is never named,
    so what a case cost after the split cannot be read, let alone used.
    """
    split = _split_time(split_at)
    training = [c for c in comparisons if _side_of(_parse_ts(c["ts"]), split) == "training"]
    wanted: list[str] = []
    for comparison in sorted(training, key=lambda c: _parse_ts(c["ts"]), reverse=True):
        run_ids = [run_id for runs in comparison["runs"].values() for run_id in runs if run_id]
        if wanted and len(wanted) + len(run_ids) > limit:
            break
        wanted.extend(run_ids)
    return wanted


def usage_from_runs(
    runs: Mapping[str, Sequence[str | None]], metrics: Mapping[str, Mapping[str, Any]]
) -> dict[str, dict[str, float | None]]:
    """What each case cost and how long it took, every repeat added up, as ``usage``.

    ``metrics`` is the recorded metrics of each run that could be read. If any repeat's figure
    is unknown the case's is ``None``, not a partial sum. A latency of ``0`` is unknown too:
    it is what a run records when its provider reports none.
    """

    def total(values: list[float | None]) -> float | None:
        return None if not values or None in values else sum(values)

    usage: dict[str, dict[str, float | None]] = {}
    for case_id, run_ids in runs.items():
        recorded = [metrics.get(run_id) or {} for run_id in run_ids]
        latency_ms = total([entry.get("latency_ms") or None for entry in recorded])
        usage[case_id] = {
            "cost_usd": total([entry.get("cost_usd") for entry in recorded]),
            "duration_s": None if latency_ms is None else latency_ms / 1000,
        }
    return usage


def history_exclusions(
    history: Mapping[str, Any], evaluations: Iterable[Mapping[str, Any]], split_at: Any
) -> list[dict[str, Any]]:
    """The two arms' evaluations that never became a comparison, as backtest exclusions.

    ``evaluations`` is what the preview was built over. Another user's history stays as the
    preview reports it: counted, and nothing more.
    """
    split = _split_time(split_at)
    arms = (history["paired"]["reference_arm"], history["paired"]["candidate_arm"])
    by_id = {evaluation["id"]: evaluation for evaluation in evaluations}
    exclusions = []
    for entry in history["exclusions"]:
        if entry["reason"] in _UNRELATED:
            continue
        evaluation = by_id.get(entry["evaluation_id"])
        if evaluation is None:  # restricted: the preview gives no id
            exclusions.append(_exclusion(entry["reason"], entry["message"]))
        elif arm_label(evaluation) in arms:
            side = _side_of(_parse_ts(evaluation["ts"]), split)
            exclusions.append(_exclusion(entry["reason"], entry["message"], evaluation["id"], side))
    return exclusions
