"""Backtest a budgeted selection against unseen historical comparisons (#118).

Comparisons before ``split_at`` train the selection; comparisons at or after it
are held out and only scored afterwards. A comparison and all its repeats stay
on one side. Results are historical estimates, not guarantees.
"""

from nimbus.evals.optimize_selection import select_budgeted_cases

VALID = {"passed", "failed"}
LABEL = "historical estimate"


def _link(evaluation_id):
    return f"#/evals/{evaluation_id}"


def _catches(comp, cid):
    return (comp.get("reference") or {}).get(cid) == "passed" and (comp.get("candidate") or {}).get(cid) == "failed"


def _paired(comp, cid):
    return (comp.get("reference") or {}).get(cid) in VALID and (comp.get("candidate") or {}).get(cid) in VALID


def _span(comps):
    ts = [c["ts"] for c in comps]
    return {
        "count": len(comps),
        "comparison_ids": [c["id"] for c in comps],
        "from": min(ts) if ts else None,
        "to": max(ts) if ts else None,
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
    cases = [dict(c) for c in cases]
    case_ids = [c["id"] for c in cases]
    exclusions = []
    training, heldout = [], []
    for comp in comparisons:
        owner = comp.get("user") or (comp.get("config") or {}).get("user")
        if viewer_user is not None and owner is not None and owner != viewer_user:
            exclusions.append({"evaluation_id": None, "reason": "restricted", "link": None})
            continue
        if not any(_paired(comp, cid) for cid in case_ids):
            exclusions.append({"evaluation_id": comp["id"], "reason": "no_paired_outcomes", "link": _link(comp["id"])})
            continue
        (heldout if comp["ts"] >= split_at else training).append(comp)
    training.sort(key=lambda c: (c["ts"], str(c["id"])))
    heldout.sort(key=lambda c: (c["ts"], str(c["id"])))

    detections = {cid: sorted({c["id"] for c in training if _catches(c, cid)}) for cid in case_ids}
    candidates = []
    for c in cases:
        cand = dict(c)
        cand["detections"] = detections[c["id"]]
        candidates.append(cand)

    empty_results = {
        "regressions_total": 0,
        "detected": 0,
        "missed": 0,
        "detection_rate": None,
        "detected_comparison_ids": [],
        "missed_comparison_ids": [],
        "missed_links": [],
    }
    result = {
        "split_at": split_at,
        "training": _span(training),
        "heldout": _span(heldout),
        "exclusions": exclusions,
        "label": LABEL,
        "is_estimate": True,
    }
    if not training or not heldout:
        result.update(
            feasible=False,
            selection=[],
            reasons=[{
                "code": "insufficient_history",
                "message": "Backtesting needs at least one training and one held-out comparison.",
            }],
            constraints={
                "max_cases": max_cases, "max_cost_usd": max_cost_usd, "max_runtime_s": max_runtime_s,
                "pinned_ids": list(dict.fromkeys(pinned_ids)), "required_tags": list(dict.fromkeys(required_tags)),
            },
            heldout_results=empty_results,
        )
        return result

    sel = select_budgeted_cases(
        candidates,
        max_cases=max_cases,
        max_cost_usd=max_cost_usd,
        max_runtime_s=max_runtime_s,
        pinned_ids=pinned_ids,
        required_tags=required_tags,
    )
    selected = list(sel["selected_ids"])
    detected_ids, missed_ids = [], []
    for comp in heldout:
        regressed = [cid for cid in case_ids if _catches(comp, cid)]
        if not regressed:
            continue
        (detected_ids if any(cid in selected for cid in regressed) else missed_ids).append(comp["id"])
    total = len(detected_ids) + len(missed_ids)
    result.update(
        feasible=sel["feasible"],
        selection=selected,
        reasons=sel["reasons"],
        constraints=sel["constraints"],
        selection_detail=sel,
        heldout_results={
            "regressions_total": total,
            "detected": len(detected_ids),
            "missed": len(missed_ids),
            "detection_rate": (len(detected_ids) / total if total else None),
            "detected_comparison_ids": detected_ids,
            "missed_comparison_ids": missed_ids,
            "missed_links": [{"evaluation_id": i, "link": _link(i)} for i in missed_ids],
        },
    )
    return result
