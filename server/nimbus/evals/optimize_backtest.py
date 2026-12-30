"""Backtest a case selection against comparisons it has not seen (#118).

The question: had a smaller suite been chosen on ``split_at``, which of the
regressions recorded *after* that would it have caught? Comparisons from before
the split are the **training** side and choose the cases; comparisons at or after
it are the **held-out** side and only test the choice.

:func:`backtest_selection` is the core: a pure function over comparisons shaped as
in :mod:`nimbus.evals.optimize_reliability` (``{id, ts, reference, candidate,
repeats?, usage?, user?}``, outcomes keyed by case id). :func:`backtest_history`
builds those comparisons from stored evaluations, so the API, the UI and any CLI
caller mean the same thing by a backtest.

Keeping the sides apart
-----------------------
* A comparison is one record with one ``ts`` and its repeats inside it, so it is
  wholly on one side. A tie with the split is held out.
* Everything the selection reads is recomputed from the training side: which
  regressions each case detected (and so how the cases overlap) and, where
  ``cases`` does not state them, what it costs and how long it takes. Detections a
  caller left on ``cases`` are ignored: they may have been counted over all of
  history, the held-out side included.
* Held-out outcomes are read only to score the finished selection. (Which cases the
  suite has, and so which history is compatible, is #115's to say: the newest
  completed run in the window states it, whichever side that run is on.)

What is counted
---------------
A comparison *regressed* when some case of ``cases`` passed on the reference and
failed on the candidate; an error or a missing outcome is never a failure (#116's
definition, from the same function). A held-out regression is *detected* when a
selected case is among those that failed, and *missed* otherwise. With no held-out
regression there is nothing to detect, so the rate is ``None``: not 0%, not 100%.

A result is always labelled an estimate. It says what the selection would have
caught in these stored comparisons, not what it will catch next.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any
from urllib.parse import quote

from nimbus.errors import AppError
from nimbus.evals.optimize_history import _parse_ts, select_compatible_history
from nimbus.evals.optimize_reliability import VALID, summarize_case_reliability
from nimbus.evals.optimize_selection import select_budgeted_cases

LABEL = "historical estimate"

#: How many stored runs one backtest reads for its cost and runtime estimates. A
#: suite makes at most this many (``schemas.MAX_SUITE_RUNS``), so the newest
#: training comparison always fits.
MAX_USAGE_RUNS = 200

#: History exclusions about evaluations nobody asked for, rather than evaluations of
#: this suite, in this window, that could not be used.
_NOT_ASKED_FOR = frozenset({"not_suite", "different_suite", "outside_window"})


class OptimizeBacktestError(AppError):
    """A backtest request that cannot be answered as asked, and why."""

    status_code = 400
    code = "optimize_backtest_failed"


def evaluation_href(evaluation_id: Any) -> str:
    """The web app's route to one evaluation: ``evaluationHref`` in ``app/src/routing.ts``."""
    return f"#/evals/{quote(str(evaluation_id), safe="!'()*~")}"


# --------------------------------------------------------------------------- #
# The backtest
# --------------------------------------------------------------------------- #


def backtest_selection(
    comparisons: Iterable[Mapping[str, Any]],
    *,
    cases: Sequence[Mapping[str, Any]],
    split_at: datetime | str,
    max_cases: int | None = None,
    max_cost_usd: float | None = None,
    max_runtime_s: float | None = None,
    pinned_ids: Iterable[str] = (),
    required_tags: Iterable[str] = (),
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """Choose cases from before ``split_at`` and test them on what came at or after it.

    ``cases`` is ``[{id, tags?, cost_usd?, runtime_s?}]``. A cost or runtime that is
    not stated is the mean of the training comparisons' ``usage`` (#116's shape), and
    stays unknown when they have none; the limits, pins and required tags mean what
    they do in :func:`~nimbus.evals.optimize_selection.select_budgeted_cases`.

    Returns the two sides (``training`` / ``heldout``: count, comparison ids and the
    dates they span), ``selection`` (exactly what ``select_budgeted_cases`` returned
    for the training side) with its ``feasible``, ``reasons`` and ``constraints``
    repeated beside it, ``exclusions``, and ``heldout_results``. When either side is
    empty nothing is selected and the reason is ``insufficient_history``. Without a
    feasible selection nothing was tested, so ``detection_rate`` is ``None``.
    """
    split = _parse_ts(split_at)
    if split is None:
        raise OptimizeBacktestError(
            f"`split_at` is not a timestamp: {split_at!r}", code="optimize_split_invalid"
        )
    training, heldout, exclusions = _split(comparisons, cases, split, viewer_user)
    testable = bool(training and heldout)
    selection = select_budgeted_cases(
        _candidates(training, cases) if testable else [],
        max_cases=max_cases,
        max_cost_usd=max_cost_usd,
        max_runtime_s=max_runtime_s,
        pinned_ids=pinned_ids,
        required_tags=required_tags,
    )
    if not testable:
        reason = _insufficient_history(training, heldout)
        omitted = [
            {"id": case_id, "reason": reason["code"]}
            for case_id in sorted(case["id"] for case in cases)
        ]
        selection = {**selection, "feasible": False, "omitted": omitted, "reasons": [reason]}
    return {
        "split_at": _shown(split_at),
        "training": _side(training),
        "heldout": _side(heldout),
        "feasible": selection["feasible"],
        "selection": selection,
        "reasons": selection["reasons"],
        "constraints": selection["constraints"],
        "exclusions": exclusions,
        "heldout_results": _heldout_results(heldout, cases, selection),
        "label": LABEL,
        "is_estimate": True,
    }


def _split(
    comparisons: Iterable[Mapping[str, Any]],
    cases: Sequence[Mapping[str, Any]],
    split: datetime,
    viewer_user: str | None,
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]], list[dict[str, Any]]]:
    """``(training, heldout, exclusions)``, each side oldest first."""
    case_ids = [case["id"] for case in cases]
    dated: list[tuple[datetime, Mapping[str, Any]]] = []
    exclusions: list[dict[str, Any]] = []
    seen: set[Any] = set()
    for comparison in comparisons:
        owner = comparison.get("user") or (comparison.get("config") or {}).get("user")
        if viewer_user is not None and owner is not None and owner != viewer_user:
            # No id, link or date: existence is all that is reported.
            exclusions.append(
                _exclusion(
                    None, "restricted", "Recorded by another user; its history is not shown."
                )
            )
            continue
        comparison_id = comparison["id"]
        if comparison_id in seen:
            # Two records of one comparison could land on opposite sides of the split.
            raise OptimizeBacktestError(
                f"Comparison {comparison_id!r} is listed more than once",
                detail={"comparison_id": comparison_id},
                code="optimize_duplicate_comparison",
            )
        seen.add(comparison_id)
        ts = _parse_ts(comparison.get("ts"))
        if ts is None:
            exclusions.append(
                _exclusion(
                    comparison_id,
                    "no_timestamp",
                    "It has no readable timestamp, so it is on neither side of the split.",
                )
            )
        elif not _has_pair(comparison, case_ids):
            exclusions.append(
                {
                    **_exclusion(
                        comparison_id,
                        "no_paired_outcomes",
                        "No case has a verdict from both arms, so it cannot show a regression.",
                    ),
                    "side": "training" if ts < split else "heldout",
                }
            )
        else:
            dated.append((ts, comparison))
    dated.sort(key=lambda item: item[0])
    training = [comparison for ts, comparison in dated if ts < split]
    return training, [comparison for _, comparison in dated[len(training) :]], exclusions


def _exclusion(evaluation_id: Any, reason: str, message: str) -> dict[str, Any]:
    return {
        "evaluation_id": evaluation_id,
        "reason": reason,
        "message": message,
        "link": None if evaluation_id is None else evaluation_href(evaluation_id),
    }


def _has_pair(comparison: Mapping[str, Any], case_ids: list[Any]) -> bool:
    """Whether any case has a verdict (not an error, not missing) from both arms."""
    reference, candidate = comparison.get("reference") or {}, comparison.get("candidate") or {}
    return any(
        reference.get(case_id) in VALID and candidate.get(case_id) in VALID for case_id in case_ids
    )


def _shown(ts: datetime | str) -> str:
    """A timestamp as reported: text as it was given, a ``datetime`` as ISO 8601.

    A naive ``datetime`` is UTC (SQLite history reads them back without a zone) and
    says so here, or a browser would take it for local time.
    """
    return ts if isinstance(ts, str) else _parse_ts(ts).isoformat()


def _side(comparisons: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """One side of the split: its comparisons and the dates they span."""
    return {
        "count": len(comparisons),
        "comparison_ids": [comparison["id"] for comparison in comparisons],
        "from": _shown(comparisons[0]["ts"]) if comparisons else None,
        "to": _shown(comparisons[-1]["ts"]) if comparisons else None,
    }


def _insufficient_history(
    training: Sequence[Mapping[str, Any]], heldout: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    if not training and not heldout:
        message = "There is no usable comparison on either side of the split."
    elif not training:
        message = (
            "No usable comparison is from before the split, so there is nothing to choose "
            "cases from. Try a later split."
        )
    else:
        message = (
            "No usable comparison is from the split or after it, so there is nothing to test "
            "the choice on. Try an earlier split."
        )
    return {"code": "insufficient_history", "message": message}


def _summary(comparisons: Sequence[Mapping[str, Any]], case: Mapping[str, Any]) -> dict[str, Any]:
    """#116's summary of one case over these comparisons alone.

    Asked for one case at a time because the whole summary also tabulates every pair
    of cases, which is slow on a large suite and unused here: the selection sees
    overlap as detections two cases share.
    """
    return summarize_case_reliability(comparisons, cases=[case])["cases"][0]


def _candidates(
    training: Sequence[Mapping[str, Any]], cases: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """#117's candidates, built field by field so nothing else a caller put on a case gets in."""
    candidates = []
    for case in cases:
        summary = _summary(training, case)
        cost_usd, runtime_s = case.get("cost_usd"), case.get("runtime_s")
        candidates.append(
            {
                "id": case["id"],
                "tags": summary["tags"],
                "detections": summary["regressions"]["comparison_ids"],
                "cost_usd": summary["cost"]["mean"] if cost_usd is None else cost_usd,
                "runtime_s": summary["duration"]["mean"] if runtime_s is None else runtime_s,
            }
        )
    return candidates


def _heldout_results(
    heldout: Sequence[Mapping[str, Any]],
    cases: Sequence[Mapping[str, Any]],
    selection: Mapping[str, Any],
) -> dict[str, Any]:
    """Which held-out regressions the selected cases would have caught, and which not."""
    regressed: dict[Any, list[Any]] = {}
    for case in cases:
        for comparison_id in _summary(heldout, case)["regressions"]["comparison_ids"]:
            regressed.setdefault(comparison_id, []).append(case["id"])
    selected = set(selection["selected_ids"])
    detected: list[dict[str, Any]] = []
    missed: list[dict[str, Any]] = []
    for comparison in heldout:
        failed = regressed.get(comparison["id"])
        if not failed:
            continue
        caught_by = [case_id for case_id in failed if case_id in selected]
        (detected if caught_by else missed).append(
            {
                "evaluation_id": comparison["id"],
                "link": evaluation_href(comparison["id"]),
                "reference_evaluation_id": comparison.get("reference_evaluation_id"),
                "ts": _shown(comparison["ts"]),
                "regressed_cases": failed,
                "caught_by": caught_by,
            }
        )
    total = len(detected) + len(missed)
    return {
        "regressions_total": total,
        "detected": len(detected),
        "missed": len(missed),
        "detection_rate": len(detected) / total if total and selection["feasible"] else None,
        "detected_comparison_ids": [entry["evaluation_id"] for entry in detected],
        "missed_comparison_ids": [entry["evaluation_id"] for entry in missed],
        "detected_links": detected,
        "missed_links": missed,
    }


# --------------------------------------------------------------------------- #
# From stored evaluations
# --------------------------------------------------------------------------- #


def backtest_history(
    evaluations: list[dict[str, Any]],
    *,
    suite_name: str,
    reference_arm: str,
    candidate_arm: str,
    split_at: datetime,
    run_metrics: Callable[[str], Mapping[str, Any]],
    since: datetime | None = None,
    until: datetime | None = None,
    max_cases: int | None = None,
    max_cost_usd: float | None = None,
    max_runtime_s: float | None = None,
    pinned_ids: Iterable[str] = (),
    required_tags: Iterable[str] = (),
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """Backtest one suite's stored history (``EvaluationDetail`` dicts).

    The compatible history (#115) becomes one comparison per candidate evaluation
    (:func:`_pair_arms`). A case's tag is its category, and its cost and runtime are
    what the candidate's runs of it took, judge excluded; all three come from
    training evaluations only. ``run_metrics`` reads one stored run's metrics (``{}``
    when it is gone) and is never called for a held-out run.

    Adds to :func:`backtest_selection`'s result the suite and arms, and the
    evaluations of this suite in this window that the history selection excluded.
    """
    history = select_compatible_history(
        evaluations,
        suite_name=suite_name,
        since=since,
        until=until,
        reference_arm=reference_arm,
        candidate_arm=candidate_arm,
        viewer_user=viewer_user,
    )
    split = _parse_ts(split_at)
    comparisons = _pair_arms(history["compatible"], reference_arm, candidate_arm, split)
    training = sorted(
        (comparison for comparison in comparisons if comparison["ts"] < split),
        key=lambda comparison: comparison["ts"],
    )
    _attach_usage(training, history["compatible"], run_metrics)
    categories = _categories(training, evaluations)
    result = backtest_selection(
        comparisons,
        cases=[
            {"id": case_id, "category": categories.get(case_id)}
            for case_id in history["source"]["case_ids"]
        ],
        split_at=split_at,
        max_cases=max_cases,
        max_cost_usd=max_cost_usd,
        max_runtime_s=max_runtime_s,
        pinned_ids=pinned_ids,
        required_tags=required_tags,
    )
    excluded = [
        _exclusion(entry["evaluation_id"], entry["reason"], entry["message"])
        for entry in history["exclusions"]
        if entry["reason"] not in _NOT_ASKED_FOR
    ]
    return {
        "suite_name": suite_name,
        "reference_arm": reference_arm,
        "candidate_arm": candidate_arm,
        **result,
        "exclusions": [*excluded, *result["exclusions"]],
    }


def _pair_arms(
    compatible: Sequence[Mapping[str, Any]],
    reference_arm: str,
    candidate_arm: str,
    split: datetime,
) -> list[dict[str, Any]]:
    """One comparison per candidate evaluation, with the reference evaluation nearest in time.

    It goes by the candidate evaluation's id (the one that regressed, so the one to
    open) and by the *later* of the two timestamps: it says nothing until both have
    run. A candidate from before the split takes a reference from before it whenever
    there is one, so a reference that ran later never moves it off the training side.
    """

    def ran_as(arm: str) -> list[tuple[datetime, Mapping[str, Any]]]:
        return [(_parse_ts(entry["ts"]), entry) for entry in compatible if entry["arm"] == arm]

    references = ran_as(reference_arm)
    earlier = [reference for reference in references if reference[0] < split]
    comparisons = []
    for ts, candidate in ran_as(candidate_arm):
        eligible = earlier if ts < split and earlier else references
        reference_ts, reference = min(eligible, key=lambda option: abs(option[0] - ts))
        comparisons.append(
            {
                "id": candidate["evaluation_id"],
                "reference_evaluation_id": reference["evaluation_id"],
                "ts": max(ts, reference_ts),
                "reference": {case["id"]: case["outcome"] for case in reference["cases"]},
                "candidate": {case["id"]: case["outcome"] for case in candidate["cases"]},
            }
        )
    return comparisons


def _attach_usage(
    training: Sequence[dict[str, Any]],
    compatible: Sequence[Mapping[str, Any]],
    run_metrics: Callable[[str], Mapping[str, Any]],
) -> None:
    """Give the newest training comparisons what their candidate runs cost and took.

    That is a read per run, so it stops at :data:`MAX_USAGE_RUNS`: the last few
    evaluations estimate a case's cost as well as every one of them would.
    """
    entries = {entry["evaluation_id"]: entry for entry in compatible}
    remaining = MAX_USAGE_RUNS
    for comparison in reversed(training):
        cases = entries[comparison["id"]]["cases"]
        remaining -= sum(len(case["repeats"]) for case in cases)
        if remaining < 0:
            break
        comparison["usage"] = {
            case["id"]: _usage(
                [
                    run_metrics(repeat["run_id"]) if repeat.get("run_id") else {}
                    for repeat in case["repeats"]
                ]
            )
            for case in cases
        }


def _usage(runs: Sequence[Mapping[str, Any]]) -> dict[str, float | None]:
    """What a case's repeats cost and took together, one after another.

    A figure is ``None`` when any repeat's is unknown, because a partial sum would
    make the case look cheaper than it is. A latency of zero is one that was never
    reported (``MetricsEvent.latency_ms`` defaults to it).
    """
    costs = [run.get("cost_usd") for run in runs]
    latencies = [run.get("latency_ms") or None for run in runs]
    return {
        "cost_usd": sum(costs) if costs and None not in costs else None,
        "duration_s": sum(latencies) / 1000 if latencies and None not in latencies else None,
    }


def _categories(
    training: Sequence[Mapping[str, Any]], evaluations: Sequence[Mapping[str, Any]]
) -> dict[str, str]:
    """The category each case was last counted under in the training evaluations."""
    results = {evaluation.get("id"): evaluation.get("result") for evaluation in evaluations}
    return {
        str(case["id"]): case["category"]
        for comparison in training
        for evaluation_id in (comparison["reference_evaluation_id"], comparison["id"])
        for case in results[evaluation_id].get("cases") or []
        if isinstance(case, Mapping) and case.get("id") and case.get("category")
    }
