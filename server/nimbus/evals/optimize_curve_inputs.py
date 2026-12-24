"""Turn compatible suite history (#115) into the savings curve's inputs (#119).

Pure apart from ``run_metrics``, the caller's lookup of one stored run's metrics.

* A comparison is one candidate-arm evaluation paired with the latest
  reference-arm evaluation at or before it, so no training comparison borrows a
  later result. It carries the candidate evaluation's id and time.
* A case's cost and serial runtime are what its candidate-arm runs took in the
  most recent *training* evaluation that recorded them for every repeat.
  Held-out runs never inform a selection, judge calls are not included, and a
  case with no such record is unknown (``None``), not free.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from nimbus.evals.optimize_history import _parse_ts

#: How far back one case's estimate looks before it is called unknown.
MAX_ESTIMATE_EVALUATIONS = 5

RunMetrics = Callable[[str], Mapping[str, Any] | None]


def normalize_ts(value: datetime | str) -> str:
    """One UTC spelling, so the backtest's string comparison orders by time."""
    parsed = _parse_ts(value)
    if parsed is None:
        raise ValueError(f"not a timestamp: {value!r}")
    return parsed.isoformat(timespec="microseconds")


def _estimate(case: Mapping[str, Any], run_metrics: RunMetrics) -> tuple[Any, Any]:
    """``(cost_usd, runtime_s)`` of one case in one evaluation; ``None`` if unknown."""
    repeats = case.get("repeats") or []
    run_ids = [r.get("run_id") for r in repeats] if repeats else case.get("run_ids") or []
    if not run_ids or not all(run_ids):
        return None, None
    metrics = [run_metrics(run_id) or {} for run_id in run_ids]
    costs = [entry.get("cost_usd") for entry in metrics]
    latencies = [entry.get("latency_ms") for entry in metrics]
    return (
        None if None in costs else sum(costs),
        None if None in latencies else sum(latencies) / 1000,
    )


def curve_inputs(
    preview: Mapping[str, Any],
    *,
    definitions: list[Mapping[str, Any]],
    split_at: str,
    run_metrics: RunMetrics,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """``(comparisons, cases, exclusions)`` from a preview with paired arms.

    ``definitions`` are the canonical suite's case definitions, which name each
    case's category (its tag); ``split_at`` is a :func:`normalize_ts` value.
    """
    paired = preview["paired"]

    def of_arm(name: str) -> list[tuple[str, Mapping[str, Any]]]:
        ids = set(paired[f"{name}_evaluations"])
        return sorted(
            (
                (normalize_ts(entry["ts"]), entry)
                for entry in preview["compatible"]
                if entry["evaluation_id"] in ids
            ),
            key=lambda item: (item[0], item[1]["evaluation_id"]),
        )

    references, candidates = of_arm("reference"), of_arm("candidate")

    def outcomes(entry: Mapping[str, Any]) -> dict[str, str]:
        return {case["id"]: case["outcome"] for case in entry["cases"]}

    comparisons, exclusions = [], []
    for ts, candidate in candidates:
        earlier = [entry for reference_ts, entry in references if reference_ts <= ts]
        evaluation_id = candidate["evaluation_id"]
        if not earlier:
            exclusions.append(
                {
                    "evaluation_id": evaluation_id,
                    "reason": "no_earlier_reference",
                    "link": f"evaluations/{evaluation_id}",
                }
            )
            continue
        comparisons.append(
            {
                "id": evaluation_id,
                "ts": ts,
                "reference_evaluation_id": earlier[-1]["evaluation_id"],
                "reference": outcomes(earlier[-1]),
                "candidate": outcomes(candidate),
            }
        )

    training = [entry for ts, entry in reversed(candidates) if ts < split_at]
    by_id = {str(definition.get("id")): definition for definition in definitions}
    cases = []
    for case_id in preview["source"]["case_ids"]:
        cost = runtime = None
        for entry in training[:MAX_ESTIMATE_EVALUATIONS]:
            stored = next(case for case in entry["cases"] if case["id"] == case_id)
            entry_cost, entry_runtime = _estimate(stored, run_metrics)
            cost = entry_cost if cost is None else cost
            runtime = entry_runtime if runtime is None else runtime
            if cost is not None and runtime is not None:
                break
        category = by_id.get(case_id, {}).get("category")
        cases.append(
            {
                "id": case_id,
                "tags": [category] if category else [],
                "cost_usd": cost,
                "runtime_s": runtime,
            }
        )
    return comparisons, cases, exclusions
