"""Backtest a budgeted case selection against comparisons it has not seen (#118).

A selection always looks good on the history it was chosen from. This module
chooses cases from the comparisons before a date and asks how many of the
regressions after it those cases would have caught.

One side or the other
---------------------
The split is chronological: a comparison dated before ``split_at`` is training,
one dated at or after it is held out. A comparison moves whole. Its repeats go
with it (rows sharing an id are one comparison's repeats, placed by the latest
of them), and a later comparison measured against a reference evaluation that
training already used is excluded, because half of it is not unseen.

Selection sees training alone
-----------------------------
Which case caught which regression (#116) is recounted from the training
comparisons and handed to the budgeted selection (#117). No other evidence
reaches it, so changing a held-out outcome cannot change what is selected. The
held-out side decides one thing only: whether there is anything to test against.
Without a usable comparison on each side there is no backtest, and nothing is
selected.

Every result says what it is, an estimate from history. With no held-out
regression there is no detection rate at all (``None``), not a perfect one.

:func:`backtest_selection` is pure. :func:`backtest_history` builds its inputs
from stored evaluations, so the API and any CLI caller mean the same thing by a
comparison, a case's cost and a tag.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from typing import Any
from urllib.parse import quote

from nimbus.errors import AppError
from nimbus.evals.optimize_history import (
    _parse_ts,
    _suite_of,
    arm_label,
    select_compatible_history,
)
from nimbus.evals.optimize_reliability import VALID, summarize_case_reliability
from nimbus.evals.optimize_selection import select_budgeted_cases

#: What every backtest result calls itself, so no reader takes it for a forecast.
LABEL = "historical estimate"

#: How many of the latest training evaluations a case's cost and runtime come
#: from. Each of their runs is one read, and older runs say less about today.
ESTIMATE_EVALUATIONS = 3

#: History exclusions that were never candidates for this backtest: another
#: suite's evaluations, and those the reader's own date window left out.
_OUT_OF_SCOPE = frozenset({"not_suite", "different_suite", "outside_window"})

#: Reads one stored run's ``metrics``; ``None`` when the run is gone.
RunMetrics = Callable[[str], Mapping[str, Any] | None]


class OptimizeBacktestError(AppError):
    """A backtest request that cannot be answered as asked, and why."""

    status_code = 400
    code = "optimize_backtest_failed"


def evaluation_link(evaluation_id: str) -> str:
    """The web app's address for one evaluation (``app/src/routing.ts``)."""
    return f"#/evals/{quote(str(evaluation_id), safe='')}"


# --------------------------------------------------------------------------- #
# The backtest
# --------------------------------------------------------------------------- #


def backtest_selection(
    comparisons: Iterable[Mapping[str, Any]],
    *,
    cases: Iterable[Mapping[str, Any]],
    split_at: datetime | str,
    max_cases: int | None = None,
    max_cost_usd: float | None = None,
    max_runtime_s: float | None = None,
    pinned_ids: Iterable[str] = (),
    required_tags: Iterable[str] = (),
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """Select ``cases`` from the comparisons before ``split_at``; test them on the rest.

    ``comparisons`` are #116's: ``{id, ts, reference, candidate, repeats?, user?}``,
    where ``reference`` and ``candidate`` map a case id to its outcome. A
    comparison may also name its ``reference_evaluation_id``, when several were
    measured against one reference evaluation. ``cases`` are the candidates,
    ``{id, tags?, cost_usd, runtime_s}`` with ``None`` for an unknown figure; the
    limits, pins and tags mean what they mean to
    :func:`~nimbus.evals.optimize_selection.select_budgeted_cases`.

    Returns both sides of the split with their dates, the ``selection`` (#117's
    whole result) and ``heldout_results``: the held-out comparisons that
    regressed, which of them a selected case caught, and which none did. When
    nothing could be selected (``feasible`` is false, with ``reasons``) nothing
    was tested either, so its counts are zero and its rate is ``None``.
    """
    split = _split_instant(split_at)
    cases = list(cases)
    training, heldout, exclusions = _split(comparisons, split, viewer_user)
    constraints = {
        "max_cases": max_cases,
        "max_cost_usd": max_cost_usd,
        "max_runtime_s": max_runtime_s,
        "pinned_ids": list(dict.fromkeys(pinned_ids)),
        "required_tags": list(dict.fromkeys(required_tags)),
    }
    if training and heldout:
        selection = select_budgeted_cases(_candidates(cases, training), **constraints)
    else:
        reason = _insufficient_history(training, heldout, exclusions)
        selection = _nothing_selected(cases, constraints, reason)
    return {
        "split_at": _iso(split_at),
        "training": _period(training),
        "heldout": _period(heldout),
        "feasible": selection["feasible"],
        "selection": selection,
        "reasons": selection["reasons"],
        "constraints": selection["constraints"],
        "exclusions": exclusions,
        "heldout_results": _heldout_results(
            heldout if selection["feasible"] else [], selection["selected_ids"]
        ),
        "label": LABEL,
        "is_estimate": True,
    }


def _split_instant(split_at: datetime | str) -> datetime:
    split = _parse_ts(split_at)
    if split is None:
        raise OptimizeBacktestError(
            "`split_at` is not a date",
            detail={"split_at": str(split_at)},
            code="optimize_invalid_split",
        )
    return split


def _iso(ts: datetime | str) -> str:
    """A readable timestamp as JSON: text as it was given, a ``datetime`` in UTC."""
    return ts if isinstance(ts, str) else _parse_ts(ts).isoformat()


def _split(
    comparisons: Iterable[Mapping[str, Any]], split: datetime, viewer_user: str | None
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]], list[dict[str, Any]]]:
    """``(training, heldout, exclusions)``: usable comparisons, each side oldest first."""
    exclusions: list[dict[str, Any]] = []

    def exclude(evaluation_id: str | None, reason: str, message: str) -> None:
        link = None if evaluation_id is None else evaluation_link(evaluation_id)
        exclusions.append(
            {"evaluation_id": evaluation_id, "reason": reason, "message": message, "link": link}
        )

    dated: list[tuple[datetime, Mapping[str, Any]]] = []
    for comparison in comparisons:
        owner = comparison.get("user") or (comparison.get("config") or {}).get("user")
        if viewer_user is not None and owner is not None and owner != viewer_user:
            # No id, no link, no side of the split: existence is all that is reported.
            exclude(None, "restricted", "Recorded by another user; its history is not shown.")
            continue
        ts = _parse_ts(comparison.get("ts"))
        if ts is None:
            exclude(comparison["id"], "undated", "It has no readable date to split by.")
        elif not _has_paired_outcome(comparison):
            exclude(
                comparison["id"],
                "no_paired_outcomes",
                "No case passed or failed on both the reference and the candidate.",
            )
        else:
            dated.append((ts, comparison))
    dated.sort(key=lambda row: row[0])

    # Rows sharing an id are one comparison: in date order, the latest one places them all.
    placed_at = {comparison["id"]: ts for ts, comparison in dated}
    training = [comparison for _, comparison in dated if placed_at[comparison["id"]] < split]
    later = [comparison for _, comparison in dated if placed_at[comparison["id"]] >= split]

    seen = {comparison.get("reference_evaluation_id") for comparison in training} - {None}
    heldout: list[Mapping[str, Any]] = []
    for comparison in later:
        if comparison.get("reference_evaluation_id") in seen:
            exclude(
                comparison["id"],
                "reference_in_training",
                "Its reference evaluation was already used in training, so it is not unseen.",
            )
        else:
            heldout.append(comparison)
    return training, heldout, exclusions


def _has_paired_outcome(comparison: Mapping[str, Any]) -> bool:
    """Whether any case has a verdict, passed or failed, on both sides."""
    candidate = comparison.get("candidate") or {}
    return any(
        outcome in VALID and candidate.get(case_id) in VALID
        for case_id, outcome in (comparison.get("reference") or {}).items()
    )


def _period(comparisons: list[Mapping[str, Any]]) -> dict[str, Any]:
    ids = list(dict.fromkeys(comparison["id"] for comparison in comparisons))
    return {
        "count": len(ids),
        "comparison_ids": ids,
        "from": _iso(comparisons[0]["ts"]) if comparisons else None,
        "to": _iso(comparisons[-1]["ts"]) if comparisons else None,
    }


def _caught_by_case(
    comparisons: list[Mapping[str, Any]], case_ids: Iterable[str]
) -> dict[str, list[str]]:
    """The comparisons each case caught a regression in, counted as #116 counts them."""
    summary = summarize_case_reliability(
        comparisons, cases=[{"id": case_id} for case_id in dict.fromkeys(case_ids)]
    )
    return {
        row["id"]: list(dict.fromkeys(row["regressions"]["comparison_ids"]))
        for row in summary["cases"]
    }


def _candidates(
    cases: list[Mapping[str, Any]], training: list[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """#117's candidates, their detections recounted from the training comparisons.

    Named field by field, not copied: a case that arrives carrying detections
    counted over the whole history must not bring held-out evidence with it.
    """
    caught = _caught_by_case(training, (case["id"] for case in cases))
    return [
        {
            "id": case["id"],
            "tags": case.get("tags"),
            "category": case.get("category"),
            "cost_usd": case.get("cost_usd"),
            "runtime_s": case.get("runtime_s"),
            "detections": caught[case["id"]],
        }
        for case in cases
    ]


def _insufficient_history(
    training: list[Mapping[str, Any]],
    heldout: list[Mapping[str, Any]],
    exclusions: list[dict[str, Any]],
) -> dict[str, Any]:
    if any(exclusion["reason"] == "reference_in_training" for exclusion in exclusions):
        # No other split helps when the reference arm ran only once.
        message = (
            "Every usable comparison at or after the split is against a reference evaluation "
            "that training already used. Run the reference arm again to have unseen ones."
        )
    elif training:
        message = (
            "No usable comparison is dated at or after the split, so there is nothing to test "
            "a selection on. A backtest needs at least one on each side."
        )
    elif heldout:
        message = (
            "No usable comparison is dated before the split, so there is nothing to select "
            "from. A backtest needs at least one on each side."
        )
    else:
        message = "There is no usable comparison on either side of the split."
    return {"code": "insufficient_history", "message": message}


def _nothing_selected(
    cases: list[Mapping[str, Any]], constraints: dict[str, Any], reason: dict[str, Any]
) -> dict[str, Any]:
    """#117's result with nothing chosen, for a history that cannot be backtested."""
    empty = select_budgeted_cases([])
    return {
        **empty,
        "feasible": False,
        "omitted": [
            {"id": case_id, "reason": reason["code"]}
            for case_id in sorted(case["id"] for case in cases)
        ],
        "reasons": [reason],
        "constraints": constraints,
    }


def _heldout_results(
    heldout: list[Mapping[str, Any]], selected_ids: Iterable[str]
) -> dict[str, Any]:
    """The held-out regressions, and which of them a selected case would have caught.

    Every case the comparisons name is counted, candidate or not: a regression
    on a case that could not have been selected is still one the selection
    misses, and dropping it would flatter the estimate.
    """
    named = (case_id for comparison in heldout for case_id in comparison["reference"])
    regressed: dict[str, list[str]] = {}
    for case_id, comparison_ids in _caught_by_case(heldout, named).items():
        for comparison_id in comparison_ids:
            regressed.setdefault(comparison_id, []).append(case_id)

    selected = set(selected_ids)
    regressions = []
    for comparison_id, comparison in {row["id"]: row for row in heldout}.items():
        if comparison_id not in regressed:
            continue
        reference_id = comparison.get("reference_evaluation_id")
        regressions.append(
            {
                "evaluation_id": comparison_id,
                "link": evaluation_link(comparison_id),
                "reference_evaluation_id": reference_id,
                "reference_link": None if reference_id is None else evaluation_link(reference_id),
                "ts": _iso(comparison["ts"]),
                "regressed_case_ids": regressed[comparison_id],
                "detected_by": [
                    case_id for case_id in regressed[comparison_id] if case_id in selected
                ],
            }
        )
    detected = [row for row in regressions if row["detected_by"]]
    missed = [row for row in regressions if not row["detected_by"]]
    return {
        "regressions_total": len(regressions),
        "detected": len(detected),
        "missed": len(missed),
        "detection_rate": len(detected) / len(regressions) if regressions else None,
        "detected_comparison_ids": [row["evaluation_id"] for row in detected],
        "missed_comparison_ids": [row["evaluation_id"] for row in missed],
        "missed_links": [
            {"evaluation_id": row["evaluation_id"], "link": row["link"]} for row in missed
        ],
        "regressions": regressions,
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
    split_at: datetime | str,
    run_metrics: RunMetrics,
    since: datetime | None = None,
    until: datetime | None = None,
    viewer_user: str | None = None,
    **constraints: Any,
) -> dict[str, Any]:
    """:func:`backtest_selection` over one suite's stored evaluations.

    Compatibility is #115's (:func:`select_compatible_history`), and so are the
    errors for arms that cannot be paired. ``constraints`` are the limits, pins
    and required tags of :func:`backtest_selection`.
    ``exclusions`` also lists the evaluations of these two arms that the history
    selection left out, so everything the backtest did not use has its reason
    and its link in one place.
    """
    split = _split_instant(split_at)
    history = select_compatible_history(
        evaluations,
        suite_name=suite_name,
        since=since,
        until=until,
        reference_arm=reference_arm,
        candidate_arm=candidate_arm,
        viewer_user=viewer_user,
    )
    comparisons = _history_comparisons(history["compatible"], reference_arm, candidate_arm)
    training, _, _ = _split(comparisons, split, None)
    stored = {evaluation.get("id"): evaluation for evaluation in evaluations}
    cases = _training_cases(
        history["source"]["case_ids"],
        stored[history["source"]["canonical_evaluation_id"]],
        [stored[comparison["id"]] for comparison in training[-ESTIMATE_EVALUATIONS:]],
        run_metrics,
    )
    result = backtest_selection(comparisons, cases=cases, split_at=split_at, **constraints)

    left_out = []
    for exclusion in history["exclusions"]:
        evaluation_id = exclusion["evaluation_id"]
        if exclusion["reason"] in _OUT_OF_SCOPE:
            continue
        if evaluation_id is None:  # Another user's: nothing says whose arm or which suite.
            left_out.append({**exclusion, "link": None})
        elif arm_label(stored[evaluation_id]) in (reference_arm, candidate_arm):
            left_out.append({**exclusion, "link": evaluation_link(evaluation_id)})

    return {
        **result,
        "suite_name": suite_name,
        "reference_arm": reference_arm,
        "candidate_arm": candidate_arm,
        "window": history["window"],
        "exclusions": [*left_out, *result["exclusions"]],
    }


def _history_comparisons(
    compatible: list[dict[str, Any]], reference_arm: str, candidate_arm: str
) -> list[dict[str, Any]]:
    """One comparison per candidate evaluation, named by it, oldest first.

    Each is measured against the reference arm's latest evaluation at the time,
    or its first when the reference had not run yet, and dated by the later of
    the two: before that, one of its outcomes was not known. A comparison dated
    before a split therefore rests on nothing from after it.
    """
    references = [entry for entry in compatible if entry["arm"] == reference_arm]
    comparisons = []
    for candidate in compatible:
        if candidate["arm"] != candidate_arm:
            continue
        ts = _parse_ts(candidate["ts"])
        earlier = [entry for entry in references if _parse_ts(entry["ts"]) <= ts]
        reference = earlier[-1] if earlier else references[0]
        comparisons.append(
            {
                "id": candidate["evaluation_id"],
                "reference_evaluation_id": reference["evaluation_id"],
                "ts": max(ts, _parse_ts(reference["ts"])).isoformat(),
                "reference": {case["id"]: case["outcome"] for case in reference["cases"]},
                "candidate": {case["id"]: case["outcome"] for case in candidate["cases"]},
            }
        )
    return comparisons


def _training_cases(
    case_ids: list[str],
    definition: Mapping[str, Any],
    recent: list[Mapping[str, Any]],
    run_metrics: RunMetrics,
) -> list[dict[str, Any]]:
    """Each case's tag, cost and runtime, from ``recent`` training evaluations alone.

    A case costs, and takes, what one of its answered runs did on average, times
    the suite's repeats. A run that recorded no price or no latency says nothing
    about either, and a case with no run that did is unknown, never free. Its tag
    is its category: the suite author's (``definition``), else the judge's.
    """
    runs: dict[str, list[Mapping[str, Any]]] = {case_id: [] for case_id in case_ids}
    tags: dict[str, str] = {}
    for evaluation in recent:
        for case in (evaluation.get("result") or {}).get("cases") or []:
            if case.get("id") not in runs:
                continue
            runs[case["id"]] += [run_metrics(run_id) or {} for run_id in case.get("run_ids") or []]
            if case.get("category"):
                tags[case["id"]] = case["category"]
    for case in _suite_of(definition)["cases"]:
        if case.get("category"):
            tags[str(case["id"])] = case["category"]

    repeats = _suite_of(recent[-1]).get("repeats", 1) if recent else 1

    def estimate(figures: Iterable[float | None]) -> float | None:
        known = [figure for figure in figures if figure is not None]
        return sum(known) / len(known) * repeats if known else None

    return [
        {
            "id": case_id,
            "tags": [tags[case_id]] if case_id in tags else [],
            "cost_usd": estimate(metrics.get("cost_usd") for metrics in runs[case_id]),
            # Providers that report no latency are stored as 0 ms, which no real run takes.
            "runtime_s": estimate(
                metrics["latency_ms"] / 1000 if metrics.get("latency_ms") else None
                for metrics in runs[case_id]
            ),
        }
        for case_id in case_ids
    ]
