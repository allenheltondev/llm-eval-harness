"""Backtest a budgeted suite selection on unseen history (#118).

Comparisons before ``split_at`` train the selection; comparisons at or after it
are held out and only scored. A comparison and all its repeats sit on one side
(the comparison's own ``ts`` decides). Selection inputs (detections per case)
come from training alone, so held-out outcomes cannot change the selection.
Results are historical estimates, not guarantees.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from nimbus.evals.optimize_selection import select_budgeted_cases

VALID = ("passed", "failed")
LABEL = "historical estimate"


def _parse_ts(value: Any) -> datetime | None:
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


def _link(evaluation_id: Any) -> str | None:
    return f"#/evals/{evaluation_id}" if evaluation_id else None


def _side(items: list[tuple[datetime, dict[str, Any]]]) -> dict[str, Any]:
    stamps = [ts for ts, _ in items]
    return {
        "count": len(items),
        "comparison_ids": [c.get("id") for _, c in items],
        "from": min(stamps).isoformat() if stamps else None,
        "to": max(stamps).isoformat() if stamps else None,
    }


def backtest_selection(
    comparisons,
    *,
    cases,
    split_at,
    max_cases=None,
    max_cost_usd=None,
    max_runtime_s=None,
    pinned_ids=(),
    required_tags=(),
    viewer_user=None,
):
    split = _parse_ts(split_at)
    if split is None:
        raise ValueError("split_at must be an ISO timestamp")
    case_list = [dict(c) for c in cases]
    case_ids = [c["id"] for c in case_list]

    def catches(comp, cid):
        return (comp.get("reference") or {}).get(cid) == "passed" and (
            comp.get("candidate") or {}
        ).get(cid) == "failed"

    exclusions: list[dict[str, Any]] = []
    training: list[tuple[datetime, dict[str, Any]]] = []
    heldout: list[tuple[datetime, dict[str, Any]]] = []
    for comp in comparisons:
        owner = comp.get("user") or (comp.get("config") or {}).get("user")
        if viewer_user is not None and owner is not None and owner != viewer_user:
            exclusions.append({"evaluation_id": None, "reason": "restricted", "link": None})
            continue
        ref, cand = comp.get("reference") or {}, comp.get("candidate") or {}
        if not any(ref.get(c) in VALID and cand.get(c) in VALID for c in case_ids):
            exclusions.append(
                {
                    "evaluation_id": comp.get("id"),
                    "reason": "no_paired_outcomes",
                    "link": _link(comp.get("id")),
                }
            )
            continue
        ts = _parse_ts(comp.get("ts"))
        if ts is None:
            exclusions.append(
                {
                    "evaluation_id": comp.get("id"),
                    "reason": "invalid_timestamp",
                    "link": _link(comp.get("id")),
                }
            )
            continue
        (training if ts < split else heldout).append((ts, comp))
    training.sort(key=lambda item: (item[0], str(item[1].get("id"))))
    heldout.sort(key=lambda item: (item[0], str(item[1].get("id"))))

    constraints = {
        "max_cases": max_cases,
        "max_cost_usd": max_cost_usd,
        "max_runtime_s": max_runtime_s,
        "pinned_ids": list(dict.fromkeys(pinned_ids)),
        "required_tags": list(dict.fromkeys(required_tags)),
    }
    results: dict[str, Any] = {
        "regressions_total": 0,
        "detected": 0,
        "missed": 0,
        "detection_rate": None,
        "detected_comparison_ids": [],
        "missed_comparison_ids": [],
        "missed_links": [],
    }
    out: dict[str, Any] = {
        "split_at": split.isoformat(),
        "training": _side(training),
        "heldout": _side(heldout),
        "constraints": constraints,
        "exclusions": exclusions,
        "heldout_results": results,
        "label": LABEL,
        "is_estimate": True,
    }

    if not training or not heldout:
        side = "training" if not training else "held-out"
        out.update(
            feasible=False,
            selection={"feasible": False, "selected_ids": [], "selected": []},
            reasons=[
                {
                    "code": "insufficient_history",
                    "message": f"No {side} comparisons on that side of the split.",
                }
            ],
        )
        return out

    # Selection inputs come from training comparisons only.
    candidates = []
    for c in case_list:
        item = dict(c)
        item["detections"] = [
            comp.get("id") for _, comp in training if catches(comp, c["id"])
        ]
        candidates.append(item)
    selection = select_budgeted_cases(
        candidates,
        max_cases=max_cases,
        max_cost_usd=max_cost_usd,
        max_runtime_s=max_runtime_s,
        pinned_ids=pinned_ids,
        required_tags=required_tags,
    )
    selected = selection["selected_ids"]
    detected_ids, missed_ids = [], []
    for _, comp in heldout:
        if not any(catches(comp, cid) for cid in case_ids):
            continue
        if any(catches(comp, cid) for cid in selected):
            detected_ids.append(comp.get("id"))
        else:
            missed_ids.append(comp.get("id"))
    total = len(detected_ids) + len(missed_ids)
    results.update(
        regressions_total=total,
        detected=len(detected_ids),
        missed=len(missed_ids),
        detection_rate=(len(detected_ids) / total if total else None),
        detected_comparison_ids=detected_ids,
        missed_comparison_ids=missed_ids,
        missed_links=[{"evaluation_id": i, "link": _link(i)} for i in missed_ids],
    )
    out.update(feasible=selection["feasible"], selection=selection, reasons=selection["reasons"])
    return out
