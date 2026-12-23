"""Budgeted case selection with protected coverage for Optimize (#117).

Pure and JSON-able; CLI/UI/API share this core. Pins and required-tag coverage
are placed first, then cases are added greedily by the number of *distinct*
historical regressions (comparison ids) they catch that nothing selected so far
catches. Unknown cost or runtime is never priced as free.
"""

from __future__ import annotations

from typing import Any

HEURISTIC = (
    "1) Pinned cases are always selected. 2) Each required tag not yet covered is "
    "covered by the fitting case that covers the most uncovered required tags, then "
    "catches the most new distinct regressions, then costs less, runs shorter, and has "
    "the lower id. 3) Remaining budget is filled greedily with the case that adds the "
    "most distinct regressions not already caught, ties broken by lower cost, lower "
    "runtime, then case id; cases adding nothing are omitted, so a cheaper case with "
    "the same detections wins. Unknown cost/runtime is never free: under that budget "
    "such cases are unselectable. Selection is independent of input order."
)

_INF = float("inf")


def _key_num(v):
    return _INF if v is None else v


def select_budgeted_cases(
    candidates,
    *,
    max_cases=None,
    max_cost_usd=None,
    max_runtime_s=None,
    pinned_ids=(),
    required_tags=(),
) -> dict[str, Any]:
    constraints = {
        "max_cases": max_cases,
        "max_cost_usd": max_cost_usd,
        "max_runtime_s": max_runtime_s,
        "pinned_ids": list(pinned_ids),
        "required_tags": list(required_tags),
    }
    cases: dict[str, dict[str, Any]] = {}
    for c in candidates:
        cases.setdefault(
            c["id"],
            {
                "id": c["id"],
                "tags": sorted({str(t) for t in (c.get("tags") or [])}),
                "category": c.get("category"),
                "cost_usd": c.get("cost_usd"),
                "runtime_s": c.get("runtime_s"),
                "detections": set(c.get("detections") or []),
            },
        )
    pins = sorted(set(pinned_ids))
    req = sorted(set(required_tags))

    def refuse(reasons):
        return {
            "feasible": False,
            "selected_ids": [],
            "selected": [],
            "omitted": [{"id": i, "reason": "infeasible"} for i in sorted(cases)],
            "reasons": reasons,
            "constraints": constraints,
            "totals": _totals([]),
            "covered_tags": [],
            "heuristic": HEURISTIC,
        }

    bad = [
        {"code": "invalid_limit", "limit": k}
        for k, v in (("max_cases", max_cases), ("max_cost_usd", max_cost_usd), ("max_runtime_s", max_runtime_s))
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0 or v != v)
    ]
    if bad:
        return refuse(bad)

    def blocked(c):
        """Reason a case can never be selected under the set budgets, else None."""
        if max_cost_usd is not None and c["cost_usd"] is None:
            return "unknown_cost"
        if max_runtime_s is not None and c["runtime_s"] is None:
            return "unknown_runtime"
        return None

    def fits(chosen, c):
        group = [*chosen, c]
        if max_cases is not None and len(group) > max_cases:
            return False
        if max_cost_usd is not None and sum(x["cost_usd"] for x in group) > max_cost_usd:
            return False
        if max_runtime_s is not None and sum(x["runtime_s"] for x in group) > max_runtime_s:
            return False
        return True

    reasons: list[dict[str, Any]] = []
    for pid in pins:
        if pid not in cases:
            reasons.append({"code": "unknown_pin", "id": pid})
        elif blocked(cases[pid]):
            reasons.append({"code": blocked(cases[pid]), "id": pid})
    if reasons:
        return refuse(reasons)

    chosen: list[dict[str, Any]] = []
    why: dict[str, str] = {}
    for pid in pins:
        c = cases[pid]
        if not fits(chosen, c):
            limits = [
                name
                for name, v in (("max_cases", max_cases), ("max_cost_usd", max_cost_usd), ("max_runtime_s", max_runtime_s))
                if v is not None
            ]
            return refuse([{"code": "pins_exceed_limit", "limits": limits}])
        chosen.append(c)
        why[pid] = "pinned"

    def caught():
        return set().union(*(x["detections"] for x in chosen)) if chosen else set()

    def covered():
        return {t for x in chosen for t in x["tags"]}

    for tag in req:
        if not any(tag in c["tags"] for c in cases.values()):
            reasons.append({"code": "uncoverable_tag", "tag": tag})
        elif not any(tag in c["tags"] and not blocked(c) for c in cases.values()):
            reasons.append({"code": "unknown_cost_only_tag", "tag": tag})
    if reasons:
        return refuse(reasons)

    while True:
        missing = [t for t in req if t not in covered()]
        if not missing:
            break
        have = caught()
        pool = [
            c for c in cases.values()
            if c["id"] not in why and not blocked(c) and set(c["tags"]) & set(missing)
        ]
        fitting = [c for c in pool if fits(chosen, c)]
        if not fitting:
            return refuse([{"code": "required_coverage_unfit", "tags": missing}])
        best = min(
            fitting,
            key=lambda c: (
                -len(set(c["tags"]) & set(missing)),
                -len(c["detections"] - have),
                _key_num(c["cost_usd"]),
                _key_num(c["runtime_s"]),
                c["id"],
            ),
        )
        chosen.append(best)
        why[best["id"]] = "required_tag"

    while True:
        have = caught()
        pool = [
            c for c in cases.values()
            if c["id"] not in why and not blocked(c) and fits(chosen, c) and c["detections"] - have
        ]
        if not pool:
            break
        best = min(
            pool,
            key=lambda c: (
                -len(c["detections"] - have),
                _key_num(c["cost_usd"]),
                _key_num(c["runtime_s"]),
                c["id"],
            ),
        )
        chosen.append(best)
        why[best["id"]] = "adds_detections"

    have = caught()
    omitted = []
    for cid in sorted(cases):
        if cid in why:
            continue
        c = cases[cid]
        r = blocked(c)
        if r is None:
            if not c["detections"] - have:
                r = "no_additional_detections"
            else:
                r = "exceeds_budget"
        omitted.append({"id": cid, "reason": r})

    chosen.sort(key=lambda c: c["id"])
    return {
        "feasible": True,
        "selected_ids": [c["id"] for c in chosen],
        "selected": [
            {
                "id": c["id"],
                "reason": why[c["id"]],
                "tags": c["tags"],
                "cost_usd": c["cost_usd"],
                "runtime_s": c["runtime_s"],
                "detections": sorted(c["detections"]),
            }
            for c in chosen
        ],
        "omitted": omitted,
        "reasons": [],
        "constraints": constraints,
        "totals": _totals(chosen),
        "covered_tags": sorted(covered()),
        "heuristic": HEURISTIC,
    }


def _totals(chosen):
    out: dict[str, Any] = {"cases": len(chosen)}
    for key, name in (("cost_usd", "cost_usd"), ("runtime_s", "runtime_s")):
        unknown = sum(1 for c in chosen if c[key] is None)
        out[name] = None if unknown else sum(c[key] for c in chosen)
        out[f"unknown_{key.split('_')[0]}_count"] = unknown
    out["distinct_detections"] = len(set().union(*(c["detections"] for c in chosen))) if chosen else 0
    return out
