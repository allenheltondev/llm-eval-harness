"""Turn compatible suite history (#115) into the savings curve's inputs (#119).

**Comparisons.** Each candidate-arm evaluation is compared with the
reference-arm evaluation nearest to it in time. The comparison is dated by the
later of the two, so one that needed a result from after the split is never
training data.

**Cost and runtime.** A case's estimate is what its repeats cost, and how long
they took one after another, in the latest candidate-arm evaluation *before the
split* that recorded the value for every repeat, looking back at most
:data:`ESTIMATE_LOOKBACK` of them. It covers the runs only, not the judge. A case
with no such evaluation has an unknown value, never zero.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from nimbus.evals.optimize_history import _parse_ts

#: Returns a run's stored metrics, or ``None`` when the run is gone.
MetricsLoader = Callable[[str], Mapping[str, Any] | None]

#: Bounds the run reads when history records no cost (an unpriced model).
ESTIMATE_LOOKBACK = 5


def iso(value: datetime | str) -> str:
    """UTC ISO-8601 at fixed precision, so timestamps order as strings."""
    return _parse_ts(value).isoformat(timespec="microseconds")


def _comparisons(preview: Mapping[str, Any]) -> list[dict[str, Any]]:
    entries = {entry["evaluation_id"]: entry for entry in preview["compatible"]}
    paired = preview["paired"]
    references = [entries[i] for i in paired["reference_evaluations"]]

    def outcomes(entry: Mapping[str, Any]) -> dict[str, str]:
        return {case["id"]: case["outcome"] for case in entry["cases"]}

    comparisons = []
    for candidate_id in paired["candidate_evaluations"]:
        candidate = entries[candidate_id]
        at = _parse_ts(candidate["ts"])
        reference = min(
            references,
            key=lambda entry: (
                abs((_parse_ts(entry["ts"]) - at).total_seconds()),
                iso(entry["ts"]),
                entry["evaluation_id"],
            ),
        )
        comparisons.append(
            {
                "id": candidate_id,
                "ts": max(iso(candidate["ts"]), iso(reference["ts"])),
                "reference_evaluation_id": reference["evaluation_id"],
                "reference": outcomes(reference),
                "candidate": outcomes(candidate),
            }
        )
    return comparisons


def _tags(evaluations: list[Mapping[str, Any]], canonical_id: str) -> dict[str, list[str]]:
    """Each case's category in the canonical evaluation: authored, else judged."""
    canonical = next(e for e in evaluations if e.get("id") == canonical_id)
    categories: dict[str, str] = {}
    # Authored categories are read last, so they win over the judge's.
    for cases in (canonical["result"].get("cases"), canonical["config"]["suite"]["cases"]):
        for case in cases or []:
            if case.get("category"):
                categories[str(case.get("id"))] = case["category"]
    return {case_id: [category] for case_id, category in categories.items()}


def curve_inputs(
    preview: Mapping[str, Any],
    evaluations: list[Mapping[str, Any]],
    *,
    split_at: datetime,
    load_metrics: MetricsLoader,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``(comparisons, cases)`` from a preview that names both arms."""
    split = iso(split_at)
    candidates = set(preview["paired"]["candidate_evaluations"])
    training = sorted(
        (
            entry
            for entry in preview["compatible"]
            if entry["evaluation_id"] in candidates and iso(entry["ts"]) < split
        ),
        key=lambda entry: (iso(entry["ts"]), entry["evaluation_id"]),
        reverse=True,
    )[:ESTIMATE_LOOKBACK]
    cache: dict[str, Mapping[str, Any]] = {}

    def metrics(run_id: str) -> Mapping[str, Any]:
        if run_id not in cache:
            cache[run_id] = load_metrics(run_id) or {}
        return cache[run_id]

    def latest_total(case_id: str, metric: str) -> float | None:
        for entry in training:
            repeats = next(c for c in entry["cases"] if c["id"] == case_id)["repeats"]
            values = [
                metrics(repeat["run_id"]).get(metric) if repeat.get("run_id") else None
                for repeat in repeats
            ]
            if values and all(value is not None for value in values):
                return math.fsum(values)
        return None

    tags = _tags(evaluations, preview["source"]["canonical_evaluation_id"])
    cases = []
    for case_id in preview["source"]["case_ids"]:
        latency = latest_total(case_id, "latency_ms")
        cases.append(
            {
                "id": case_id,
                "tags": tags.get(case_id, []),
                "cost_usd": latest_total(case_id, "cost_usd"),
                "runtime_s": None if latency is None else latency / 1000,
            }
        )
    return _comparisons(preview), cases
