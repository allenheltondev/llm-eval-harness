"""Savings curve and shortlist adjustment (#119).

Every point uses the same chronological split. Selection reads training data
alone; detection is measured on held-out comparisons.
"""

from .optimize_backtest import _catches, _is_regression, _redact, _select, _side, _split

EXPLORATORY_LABEL = ("Exploratory tuning on held-out results: budgets or pins were adjusted while "
                     "looking at held-out detection, so this is not independent validation.")
HISTORICAL_LABEL = ("Historical estimate: selection used training data only; held-out detection is "
                    "not independent validation of future behaviour.")


def _detection(selected, regs, ids, feasible):
    if not feasible:
        return {"detected": 0, "total": len(regs), "rate": None}, [], []
    det = [x["id"] for x in regs if any(_catches(x, c) for c in selected)]
    missed = [x["id"] for x in regs if x["id"] not in det]
    sel = set(selected)
    missed_cases = sorted({c for x in regs if x["id"] in missed for c in ids
                           if c not in sel and _catches(x, c)})
    return ({"detected": len(det), "total": len(regs), "rate": (len(det) / len(regs) if regs else None)},
            missed, missed_cases)


def _point(label, budget, cases, training, regs, ids, pinned, required, full=False):
    cand = {c["id"]: c for c in cases}
    if full:
        sel, feasible, reasons = list(ids), True, []
    else:
        r = _select(cases, training, max_cases=budget.get("max_cases"),
                    max_cost_usd=budget.get("max_cost_usd"), max_runtime_s=budget.get("max_runtime_s"),
                    pinned_ids=pinned, required_tags=required)
        sel, feasible, reasons = r["selected_ids"], r["feasible"], r["reasons"]
    costs = [cand[i].get("cost_usd") for i in sel]
    runs = [cand[i].get("runtime_s") for i in sel]
    det, missed, missed_cases = _detection(sel, regs, ids, feasible)
    return {"label": label, "budget": dict(budget), "feasible": feasible, "reasons": reasons,
            "selected_ids": sel, "case_count": len(sel),
            "cost_usd": (sum(costs) if feasible and all(v is not None for v in costs) else None),
            "runtime_s": (sum(runs) if feasible and all(v is not None for v in runs) else None),
            "detection": det, "missed_regression_ids": missed, "missed_case_ids": missed_cases,
            "is_full_suite": full}


def _context(comparisons, cases, split_at, viewer_user):
    ids = [c["id"] for c in cases]
    training, held, exclusions = _split(comparisons, split_at, viewer_user)
    regs = [x for x in held if _is_regression(x, ids)]
    return ids, training, held, regs, exclusions


def _row(p):
    d = p["detection"]
    return {"label": p["label"], "feasible": p["feasible"],
            "reasons": [r.get("code") for r in p["reasons"]], "case_count": p["case_count"],
            "cost_usd": p["cost_usd"], "runtime_s": p["runtime_s"], "detected": d["detected"],
            "total": d["total"], "rate": d["rate"], "selected_ids": list(p["selected_ids"]),
            "missed_regression_ids": list(p["missed_regression_ids"]),
            "missed_case_ids": list(p["missed_case_ids"])}


def _base(split_at, training, held, exclusions, constraints, request_id, label):
    return {"split_at": str(split_at), "training": _side(training), "heldout": _side(held),
            "request_id": request_id, "constraints": constraints, "validation_label": label,
            "is_independent_validation": False, "exclusions": _redact(exclusions)}


def build_savings_curve(comparisons, *, cases, split_at, budgets, pinned_ids=(), required_tags=(),
                        request_id=0, tuned_on_heldout=False, viewer_user=None):
    ids, training, held, regs, exclusions = _context(comparisons, cases, split_at, viewer_user)
    pinned, required = list(dict.fromkeys(pinned_ids)), list(dict.fromkeys(required_tags))
    points = []
    for n, b in enumerate(budgets):
        b = dict(b or {})
        label = b.pop("label", None) or f"budget-{n + 1}"
        budget = {k: b.get(k) for k in ("max_cases", "max_cost_usd", "max_runtime_s")}
        points.append(_point(label, budget, cases, training, regs, ids, pinned, required))
    points.append(_point("full_suite", {"max_cases": None, "max_cost_usd": None, "max_runtime_s": None},
                         cases, training, regs, ids, pinned, required, full=True))
    return {**_base(split_at, training, held, exclusions,
                    {"pinned_ids": pinned, "required_tags": required}, request_id,
                    EXPLORATORY_LABEL if tuned_on_heldout else HISTORICAL_LABEL),
            "tuned_on_heldout": bool(tuned_on_heldout), "points": points,
            "table": [_row(p) for p in points]}


def adjust_shortlist(comparisons, *, cases, split_at, budget, pinned_ids=(), required_tags=(),
                     request_id=0, latest_request_id=None, viewer_user=None):
    ids, training, held, regs, exclusions = _context(comparisons, cases, split_at, viewer_user)
    pinned, required = list(dict.fromkeys(pinned_ids)), list(dict.fromkeys(required_tags))
    b = dict(budget or {})
    label = b.pop("label", None) or "adjusted"
    bud = {k: b.get(k) for k in ("max_cases", "max_cost_usd", "max_runtime_s")}
    point = _point(label, bud, cases, training, regs, ids, pinned, required)
    stale = latest_request_id is not None and request_id < latest_request_id
    return {**_base(split_at, training, held, exclusions,
                    {**bud, "pinned_ids": pinned, "required_tags": required}, request_id,
                    EXPLORATORY_LABEL),
            "tuned_on_heldout": True, "stale": stale, "latest_request_id": latest_request_id,
            "point": point, "points": [point], "table": [_row(point)]}


def accept_curve_response(response, *, latest_request_id):
    rid = (response or {}).get("request_id")
    if rid is None or (latest_request_id is not None and rid < latest_request_id):
        return {"accepted": False, "reason": "stale_response", "request_id": rid,
                "latest_request_id": latest_request_id}
    return {"accepted": True, "reason": None, "request_id": rid, "response": response}
