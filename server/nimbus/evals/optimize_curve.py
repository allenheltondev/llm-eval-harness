"""Savings curve and shortlist adjustment (#119).

Pure, JSON-able functions. Every point uses the same chronological split as
the backtest (#118) and selection learns from training comparisons alone.
Detection is measured on held-out regressions, so tuning budgets or pins
while looking at it is exploratory, not independent validation:
``is_independent_validation`` is always False and ``tuned_on_heldout`` changes
the label.
"""

from nimbus.evals.optimize_backtest import _catches, _is_regression, _redact, _select, _side, _split

VALIDATION_LABEL = "historical estimate; held-out results used for evaluation only"
EXPLORATORY_LABEL = ("exploratory tuning on held-out results; not independent validation "
                     "(budgets or pins were adjusted after seeing held-out detection)")


def _constraints(split_at, pinned_ids, required_tags):
    return {"split_at": str(split_at), "pinned_ids": list(dict.fromkeys(pinned_ids)),
            "required_tags": list(dict.fromkeys(required_tags))}


def _point(label, budget, selection, cases, held, ids):
    sel = selection["selected_ids"] if selection["feasible"] else []
    by_id = {c["id"]: c for c in cases}
    costs = [by_id[i].get("cost_usd") for i in sel]
    runs = [by_id[i].get("runtime_s") for i in sel]
    regs = [x for x in held if _is_regression(x, ids)]
    feasible = bool(selection["feasible"])
    if feasible:
        detected = [x["id"] for x in regs if any(_catches(x, c) for c in sel)]
        missed = [x["id"] for x in regs if x["id"] not in detected]
        missed_cases = sorted({c for x in regs if x["id"] in missed for c in ids
                               if _catches(x, c) and c not in sel})
    else:
        detected, missed, missed_cases = [], [], []
    return {"label": label, "budget": dict(budget), "feasible": feasible,
            "reasons": selection.get("reasons", []), "selected_ids": list(sel),
            "case_count": len(sel),
            "cost_usd": (sum(costs) if feasible and all(v is not None for v in costs) else None),
            "runtime_s": (sum(runs) if feasible and all(v is not None for v in runs) else None),
            "detection": {"detected": len(detected), "total": len(regs),
                          "rate": (len(detected) / len(regs) if feasible and regs else None)},
            "missed_regression_ids": missed, "missed_case_ids": missed_cases}


def _table(points):
    return [{"label": p["label"], "feasible": p["feasible"], "case_count": p["case_count"],
             "cost_usd": p["cost_usd"], "runtime_s": p["runtime_s"],
             "detected": p["detection"]["detected"], "total": p["detection"]["total"],
             "rate": p["detection"]["rate"], "selected_ids": list(p["selected_ids"]),
             "missed_regression_ids": list(p["missed_regression_ids"]),
             "missed_case_ids": list(p["missed_case_ids"]),
             "reasons": [r.get("code") for r in p["reasons"]]} for p in points]


def _base(comparisons, cases, split_at, viewer_user):
    ids = [c["id"] for c in cases]
    training, held, exclusions = _split(comparisons, split_at, viewer_user)
    return ids, training, held, exclusions


def _budget_point(i, budget, cases, training, held, ids, pinned_ids, required_tags):
    budget = {k: v for k, v in dict(budget).items()}
    label = budget.get("label") or f"budget {i + 1}"
    sel = _select(cases, training, max_cases=budget.get("max_cases"),
                  max_cost_usd=budget.get("max_cost_usd"), max_runtime_s=budget.get("max_runtime_s"),
                  pinned_ids=pinned_ids, required_tags=required_tags)
    if not training:
        sel = {"feasible": False, "selected_ids": [],
               "reasons": [{"code": "insufficient_history", "message": "need training comparisons"}]}
    return _point(label, budget, sel, cases, held, ids)


def _full_suite(cases, held, ids):
    sel = {"feasible": True, "selected_ids": list(ids), "reasons": []}
    p = _point("full_suite", {}, sel, cases, held, ids)
    p["full_suite"] = True
    return p


def build_savings_curve(comparisons, *, cases, split_at, budgets, pinned_ids=(), required_tags=(),
                        request_id=0, tuned_on_heldout=False, viewer_user=None):
    ids, training, held, exclusions = _base(comparisons, cases, split_at, viewer_user)
    for side, comps in (("training", training), ("heldout", held)):
        for comp in comps:
            if not any((comp.get(s) or {}).get(c) in ("passed", "failed")
                       for s in ("reference", "candidate") for c in ids):
                exclusions.append({"evaluation_id": comp["id"], "reason": "no_paired_outcomes",
                                   "side": side, "link": f"evaluations/{comp['id']}"})
    points = [_budget_point(i, b, cases, training, held, ids, pinned_ids, required_tags)
              for i, b in enumerate(budgets)]
    points.append(_full_suite(cases, held, ids))
    return {"split_at": str(split_at), "training": _side(training), "heldout": _side(held),
            "points": points, "table": _table(points), "request_id": request_id,
            "constraints": _constraints(split_at, pinned_ids, required_tags),
            "validation_label": EXPLORATORY_LABEL if tuned_on_heldout else VALIDATION_LABEL,
            "tuned_on_heldout": bool(tuned_on_heldout),
            "is_independent_validation": False, "exclusions": _redact(exclusions)}


def adjust_shortlist(comparisons, *, cases, split_at, budget, pinned_ids=(), required_tags=(),
                     request_id=0, latest_request_id=None, viewer_user=None):
    ids, training, held, exclusions = _base(comparisons, cases, split_at, viewer_user)
    point = _budget_point(0, budget, cases, training, held, ids, pinned_ids, required_tags)
    stale = latest_request_id is not None and request_id < latest_request_id
    return {"split_at": str(split_at), "training": _side(training), "heldout": _side(held),
            "points": [point], "table": _table([point]), "point": point, "request_id": request_id,
            "latest_request_id": latest_request_id, "stale": stale,
            "constraints": _constraints(split_at, pinned_ids, required_tags),
            "validation_label": EXPLORATORY_LABEL, "tuned_on_heldout": True,
            "is_independent_validation": False, "exclusions": _redact(exclusions)}


def accept_curve_response(response, *, latest_request_id):
    rid = response.get("request_id")
    if latest_request_id is not None and (rid is None or rid < latest_request_id):
        return {"accepted": False, "reason": "stale_response", "request_id": rid,
                "latest_request_id": latest_request_id}
    return {"accepted": True, "reason": None, "request_id": rid, "response": response}
