"""Backtest a budgeted selection against unseen history (#118).

Comparisons before ``split_at`` train the selection; comparisons at or after it
are held out and only score the result. Held-out outcomes never reach the
ranking, so changing them cannot change the selection. Results are estimates.
"""

from datetime import datetime, timezone

from nimbus.evals.optimize_selection import select_budgeted_cases

VALID = {"passed", "failed"}
LABEL = "historical estimate"


def _ts(value):
    """Return a UTC epoch float for an ISO string, datetime or number; else None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _link(evaluation_id):
    return f"/evaluations/{evaluation_id}"


def _side(items):
    items = sorted(items, key=lambda x: (x[0], str(x[1]["id"])))
    return {
        "count": len(items),
        "comparison_ids": [c["id"] for _, c in items],
        "from": items[0][1].get("ts") if items else None,
        "to": items[-1][1].get("ts") if items else None,
    }


def backtest_selection(comparisons, *, cases, split_at, max_cases=None, max_cost_usd=None,
                       max_runtime_s=None, pinned_ids=(), required_tags=(), viewer_user=None):
    split = _ts(split_at)
    if split is None:
        raise ValueError("split_at must be an ISO timestamp or number")
    cases = [dict(c) for c in cases]
    ids = [c["id"] for c in cases]

    exclusions = []
    training, heldout = [], []
    for comp in comparisons:
        owner = comp.get("user") or (comp.get("config") or {}).get("user")
        if viewer_user is not None and owner is not None and owner != viewer_user:
            exclusions.append({"evaluation_id": None, "reason": "restricted", "link": None})
            continue
        ref, cand = comp.get("reference") or {}, comp.get("candidate") or {}
        if not any(ref.get(i) in VALID and cand.get(i) in VALID for i in ids):
            exclusions.append({"evaluation_id": comp.get("id"), "reason": "no_paired_outcomes",
                               "link": _link(comp.get("id"))})
            continue
        t = _ts(comp.get("ts"))
        if t is None:
            exclusions.append({"evaluation_id": comp.get("id"), "reason": "invalid_timestamp",
                               "link": _link(comp.get("id"))})
            continue
        # Boundary ties go held-out. Repeats live inside the comparison, so they move with it.
        (training if t < split else heldout).append((t, comp))

    def catches(comp, cid):
        return (comp.get("reference") or {}).get(cid) == "passed" and (comp.get("candidate") or {}).get(cid) == "failed"

    constraints = {"max_cases": max_cases, "max_cost_usd": max_cost_usd, "max_runtime_s": max_runtime_s,
                   "pinned_ids": list(dict.fromkeys(pinned_ids)), "required_tags": list(dict.fromkeys(required_tags))}
    out = {"split_at": split_at, "training": _side(training), "heldout": _side(heldout),
           "constraints": constraints, "exclusions": exclusions, "label": LABEL, "is_estimate": True}
    results = {"regressions_total": 0, "detected": 0, "missed": 0, "detection_rate": None,
               "detected_comparison_ids": [], "missed_comparison_ids": [], "missed_links": []}

    if not training or not heldout:
        out.update(feasible=False, selection=[], heldout_results=results, reasons=[{
            "code": "insufficient_history",
            "message": "Backtesting needs at least one training and one held-out comparison.",
            "training_count": len(training), "heldout_count": len(heldout)}])
        return out

    # Training data only: nothing below reads `heldout`.
    candidates = []
    for c in cases:
        cand = {"id": c["id"], "tags": list(c.get("tags") or []), "cost_usd": c.get("cost_usd"),
                "runtime_s": c.get("runtime_s"),
                "detections": sorted({comp["id"] for _, comp in training if catches(comp, c["id"])}, key=str)}
        candidates.append(cand)
    sel = select_budgeted_cases(candidates, max_cases=max_cases, max_cost_usd=max_cost_usd,
                                max_runtime_s=max_runtime_s, pinned_ids=pinned_ids, required_tags=required_tags)
    selected = list(sel["selected_ids"])

    for _, comp in sorted(heldout, key=lambda x: (x[0], str(x[1]["id"]))):
        if not any(catches(comp, i) for i in ids):
            continue
        results["regressions_total"] += 1
        if any(catches(comp, i) for i in selected):
            results["detected_comparison_ids"].append(comp["id"])
        else:
            results["missed_comparison_ids"].append(comp["id"])
            results["missed_links"].append({"evaluation_id": comp["id"], "link": _link(comp["id"])})
    results["detected"] = len(results["detected_comparison_ids"])
    results["missed"] = len(results["missed_comparison_ids"])
    if results["regressions_total"]:
        results["detection_rate"] = results["detected"] / results["regressions_total"]
    results["detected_links"] = [{"evaluation_id": i, "link": _link(i)} for i in results["detected_comparison_ids"]]

    out.update(feasible=sel["feasible"], selection=selected, reasons=sel["reasons"],
               heldout_results=results, selection_detail=sel)
    return out
