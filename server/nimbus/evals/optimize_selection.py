"""Budgeted case selection with protected coverage for Optimize (#117).

Pure and JSON-able; CLI/UI/API share this core. See ``HEURISTIC``.
"""

HEURISTIC = (
    "All set limits (cases, cost, runtime) apply together. Pinned cases are taken first, "
    "then required tags are covered greedily (most uncovered required tags, then most new "
    "distinct detections, then lower cost, lower runtime, case id). Remaining budget is "
    "filled greedily by the most additional distinct detections; ties go to lower cost, "
    "lower runtime, then case id, so the result does not depend on input order and a "
    "cheaper case covering the same failures wins. Cases adding no new detections are "
    "not selected. Unknown cost/runtime is never treated as free: under a limit on that "
    "dimension such cases are unselectable."
)

_INF = float("inf")


def _key_num(v):
    return _INF if v is None else v


def select_budgeted_cases(candidates, *, max_cases=None, max_cost_usd=None, max_runtime_s=None,
                          pinned_ids=(), required_tags=()):
    pinned = list(dict.fromkeys(pinned_ids))
    req = list(dict.fromkeys(required_tags))
    constraints = {"max_cases": max_cases, "max_cost_usd": max_cost_usd, "max_runtime_s": max_runtime_s,
                   "pinned_ids": list(pinned_ids), "required_tags": list(required_tags)}

    def refuse(reasons):
        return {"feasible": False, "selected_ids": [], "selected": [], "omitted": [], "reasons": reasons,
                "constraints": constraints, "totals": _totals([]), "covered_tags": [], "heuristic": HEURISTIC}

    reasons = []
    for name, v in (("max_cases", max_cases), ("max_cost_usd", max_cost_usd), ("max_runtime_s", max_runtime_s)):
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0 or v != v):
            reasons.append({"code": "invalid_constraint", "constraint": name, "value": v})
    seen = set()
    cands = {}
    for c in candidates:
        cid = c["id"]
        if cid in seen:
            reasons.append({"code": "duplicate_case", "id": cid})
        seen.add(cid)
        cands[cid] = {"id": cid, "tags": sorted(set(c.get("tags") or [])), "category": c.get("category"),
                      "cost_usd": c.get("cost_usd"), "runtime_s": c.get("runtime_s"),
                      "detections": set(c.get("detections") or [])}
    if reasons:
        return refuse(reasons)

    def unknown_code(c):
        """Reason code if c cannot be priced under a set limit, else None."""
        if max_cost_usd is not None and c["cost_usd"] is None:
            return "unknown_cost"
        if max_runtime_s is not None and c["runtime_s"] is None:
            return "unknown_runtime"
        return None

    for pid in pinned:
        if pid not in cands:
            reasons.append({"code": "unknown_pin", "id": pid})
        elif unknown_code(cands[pid]):
            reasons.append({"code": "pin_" + unknown_code(cands[pid]), "id": pid})
    if reasons:
        return refuse(reasons)

    chosen = []  # ids in selection order
    why = {}
    spent = {"cost": 0.0, "runtime": 0.0}

    def fits(c):
        if max_cases is not None and len(chosen) + 1 > max_cases:
            return False
        if max_cost_usd is not None and spent["cost"] + c["cost_usd"] > max_cost_usd + 1e-12:
            return False
        if max_runtime_s is not None and spent["runtime"] + c["runtime_s"] > max_runtime_s + 1e-12:
            return False
        return True

    def take(c, reason):
        chosen.append(c["id"])
        why[c["id"]] = reason
        spent["cost"] += c["cost_usd"] or 0.0
        spent["runtime"] += c["runtime_s"] or 0.0

    for pid in sorted(pinned):
        c = cands[pid]
        if not fits(c):
            reasons.append({"code": "pins_exceed_limit", "id": pid})
            break
        take(c, "pinned")
    if reasons:
        return refuse(reasons)

    def covered():
        s = set()
        for i in chosen:
            s.update(cands[i]["tags"])
        return s

    def detected():
        s = set()
        for i in chosen:
            s |= cands[i]["detections"]
        return s

    eligible = [c for c in cands.values() if not unknown_code(c)]
    for tag in req:
        if not any(tag in c["tags"] for c in cands.values()):
            reasons.append({"code": "uncoverable_tag", "tag": tag})
        elif not any(tag in c["tags"] for c in eligible):
            reasons.append({"code": "unknown_cost_only_tag", "tag": tag})
    if reasons:
        return refuse(reasons)

    while True:
        missing = [t for t in req if t not in covered()]
        if not missing:
            break
        det = detected()
        opts = [c for c in eligible if c["id"] not in why and fits(c) and set(c["tags"]) & set(missing)]
        if not opts:
            reasons.append({"code": "required_coverage_cannot_fit", "tags": sorted(missing)})
            return refuse(reasons)
        best = min(opts, key=lambda c: (-len(set(c["tags"]) & set(missing)), -len(c["detections"] - det),
                                        _key_num(c["cost_usd"]), _key_num(c["runtime_s"]), c["id"]))
        take(best, "required_tag")

    while True:
        det = detected()
        opts = [c for c in eligible if c["id"] not in why and c["detections"] - det and fits(c)]
        if not opts:
            break
        best = min(opts, key=lambda c: (-len(c["detections"] - det), _key_num(c["cost_usd"]),
                                        _key_num(c["runtime_s"]), c["id"]))
        take(best, "additional_detections")

    omitted = []
    det = detected()
    for cid in sorted(cands):
        if cid in why:
            continue
        c = cands[cid]
        if unknown_code(c):
            r = unknown_code(c)
        elif not (c["detections"] - det) or not fits(c):
            r = "no_additional_detections" if not (c["detections"] - det) else "over_budget"
        else:  # pragma: no cover - greedy loop exhausts these
            r = "over_budget"
        omitted.append({"id": cid, "reason": r})

    selected = [{"id": i, "reason": why[i], "tags": cands[i]["tags"], "cost_usd": cands[i]["cost_usd"],
                 "runtime_s": cands[i]["runtime_s"]} for i in chosen]
    return {"feasible": True, "selected_ids": list(chosen), "selected": selected, "omitted": omitted,
            "reasons": [], "constraints": constraints, "totals": _totals([cands[i] for i in chosen], det),
            "covered_tags": sorted(covered()), "heuristic": HEURISTIC}


def _totals(cs, det=()):
    uc = sum(c["cost_usd"] is None for c in cs)
    ur = sum(c["runtime_s"] is None for c in cs)
    return {"cases": len(cs),
            "cost_usd": None if uc else (sum(c["cost_usd"] for c in cs) if cs else 0.0),
            "runtime_s": None if ur else (sum(c["runtime_s"] for c in cs) if cs else 0.0),
            "unknown_cost_count": uc, "unknown_runtime_count": ur, "detections": len(det)}
