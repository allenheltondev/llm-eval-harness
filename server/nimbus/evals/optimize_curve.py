"""Savings curve and shortlist adjustment (#119).

Selection uses training comparisons only. Detection is reported on the held-out
side of the same split for every point. Results are historical estimates.
"""

from .optimize_backtest import _catches, _is_regression, _redact, _select, _side, _split

_BUDGET_KEYS = ("max_cases", "max_cost_usd", "max_runtime_s")
_VALIDATION_INDEPENDENT = "Held-out results from one fixed split; not tuned on held-out data."
_VALIDATION_EXPLORATORY = (
    "Exploratory tuning on held-out results: budgets or pins were adjusted after "
    "seeing held-out detection. This is not independent validation."
)


def _constraints(budget, pinned_ids, required_tags):
    return {**{k: (budget or {}).get(k) for k in _BUDGET_KEYS},
            "pinned_ids": list(dict.fromkeys(pinned_ids)),
            "required_tags": list(dict.fromkeys(required_tags))}


def _totals(cases, ids):
    by_id = {c["id"]: c for c in cases}
    costs = [by_id[i].get("cost_usd") for i in ids]
    runs = [by_id[i].get("runtime_s") for i in ids]
    return (sum(costs) if all(v is not None for v in costs) else None,
            sum(runs) if all(v is not None for v in runs) else None)


def _point(label, budget, selection, cases, ids, training, held):
    sel = list(selection["selected_ids"]) if selection["feasible"] else []
    regs = [x for x in held if _is_regression(x, ids)]
    detected = [x["id"] for x in regs if any(_catches(x, c) for c in sel)]
    missed = [x["id"] for x in regs if x["id"] not in detected]
    missed_cases = sorted({c for x in regs if x["id"] in missed for c in ids
                           if _catches(x, c) and c not in sel})
    cost, runtime = _totals(cases, sel) if selection["feasible"] else (None, None)
    return {"label": label, "budget": dict(budget), "feasible": bool(selection["feasible"]),
            "reasons": list(selection.get("reasons") or []), "selected_ids": sel,
            "case_count": len(sel), "cost_usd": cost, "runtime_s": runtime,
            "detection": {"detected": len(detected), "total": len(regs),
                          "rate": (len(detected) / len(regs) if regs else None)},
            "missed_regression_ids": missed, "missed_case_ids": missed_cases,
            "detected_regression_ids": detected}


def _table(points):
    return [{"label": p["label"], "feasible": p["feasible"], "case_count": p["case_count"],
             "cost_usd": p["cost_usd"], "runtime_s": p["runtime_s"],
             "detected": p["detection"]["detected"], "total": p["detection"]["total"],
             "rate": p["detection"]["rate"], "selected_ids": list(p["selected_ids"]),
             "missed_regression_ids": list(p["missed_regression_ids"]),
             "missed_case_ids": list(p["missed_case_ids"]),
             "reasons": [r.get("code") for r in p["reasons"]]} for p in points]


def _prepare(comparisons, cases, split_at, viewer_user):
    ids = [c["id"] for c in cases]
    training, held, exclusions = _split(comparisons, split_at, viewer_user)
    return ids, training, held, exclusions


def _run(label, budget, cases, ids, training, held, pinned_ids, required_tags):
    budget = {k: v for k, v in (budget or {}).items() if k != "label"}
    if not training or not held:
        sel = {"feasible": False, "selected_ids": [],
               "reasons": [{"code": "insufficient_history",
                            "message": "need training and held-out comparisons"}]}
    else:
        sel = _select(cases, training, pinned_ids=list(dict.fromkeys(pinned_ids)),
                      required_tags=list(dict.fromkeys(required_tags)),
                      **{k: budget.get(k) for k in _BUDGET_KEYS})
    return _point(label, {k: budget.get(k) for k in _BUDGET_KEYS}, sel, cases, ids, training, held)


def build_savings_curve(comparisons, *, cases, split_at, budgets, pinned_ids=(), required_tags=(),
                        request_id=0, tuned_on_heldout=False, viewer_user=None):
    ids, training, held, exclusions = _prepare(comparisons, cases, split_at, viewer_user)
    points = []
    for n, b in enumerate(budgets or []):
        label = b.get("label") or f"budget-{n + 1}"
        points.append(_run(label, b, cases, ids, training, held, pinned_ids, required_tags))
    full = _point("full_suite", {k: None for k in _BUDGET_KEYS},
                  {"feasible": True, "selected_ids": ids}, cases, ids, training, held)
    points = [p for p in points if p["label"] != "full_suite"] + [full]
    return {"split_at": str(split_at), "training": _side(training), "heldout": _side(held),
            "points": points, "table": _table(points), "request_id": request_id,
            "constraints": _constraints({}, pinned_ids, required_tags),
            "validation_label": _VALIDATION_EXPLORATORY if tuned_on_heldout else _VALIDATION_INDEPENDENT,
            "is_exploratory": bool(tuned_on_heldout),
            "is_independent_validation": False, "exclusions": _redact(exclusions)}


def adjust_shortlist(comparisons, *, cases, split_at, budget, pinned_ids=(), required_tags=(),
                     request_id=0, latest_request_id=None, viewer_user=None):
    ids, training, held, exclusions = _prepare(comparisons, cases, split_at, viewer_user)
    budget = budget or {}
    point = _run(budget.get("label") or "adjusted", budget, cases, ids, training, held,
                 pinned_ids, required_tags)
    stale = latest_request_id is not None and request_id < latest_request_id
    points = [point]
    return {"split_at": str(split_at), "training": _side(training), "heldout": _side(held),
            "point": point, "points": points, "table": _table(points), "request_id": request_id,
            "latest_request_id": latest_request_id, "stale": stale,
            "constraints": _constraints(budget, pinned_ids, required_tags),
            "validation_label": _VALIDATION_EXPLORATORY, "is_exploratory": True,
            "is_independent_validation": False, "exclusions": _redact(exclusions)}


def accept_curve_response(response, *, latest_request_id):
    rid = (response or {}).get("request_id")
    if rid is None or (latest_request_id is not None and rid < latest_request_id):
        return {"accepted": False, "reason": "stale_response", "request_id": rid,
                "latest_request_id": latest_request_id}
    return {"accepted": True, "reason": None, "request_id": rid, "response": response}
