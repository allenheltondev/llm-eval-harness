"""Budgeted case selection with protected coverage for Optimize (#117).

Pure and JSON-able. Candidates come from the history/reliability view (#116):
``{id, tags?, category?, cost_usd|None, runtime_s|None, detections:[comparison_id]}``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

HEURISTIC = (
    "1) Pinned cases are selected first. 2) Each required tag not yet covered is then covered, "
    "scarcest tag first, by the case covering the most uncovered required tags, then the most new "
    "distinct detections, then lower cost, lower runtime, case id. 3) The remaining budget is "
    "filled greedily: each step takes the case that adds the most distinct detections "
    "(historical regressions not yet caught by a selected case), ties broken by lower cost, "
    "lower runtime, then case id, so the result does not depend on input order and a cheaper "
    "case catching the same failures wins. Cases adding no new detections are not selected. "
    "Unknown cost or runtime is never treated as free: under a cost or runtime limit such cases "
    "cannot be selected. All set limits apply together. Greedy, not optimal: it may refuse "
    "required coverage that an exhaustive search could fit."
)


def _num(v: Any) -> float | None:
    return None if v is None else float(v)


def _key_cost(v: float | None) -> float:
    return float("inf") if v is None else v


def select_budgeted_cases(
    candidates: Iterable[Mapping[str, Any]],
    *,
    max_cases: int | None = None,
    max_cost_usd: float | None = None,
    max_runtime_s: float | None = None,
    pinned_ids: Sequence[str] = (),
    required_tags: Sequence[str] = (),
) -> dict[str, Any]:
    constraints = {
        "max_cases": max_cases,
        "max_cost_usd": max_cost_usd,
        "max_runtime_s": max_runtime_s,
        "pinned_ids": list(pinned_ids),
        "required_tags": list(required_tags),
    }
    pins = sorted(set(pinned_ids))
    req = sorted(set(required_tags))
    limits = {"max_cases": max_cases, "max_cost_usd": max_cost_usd, "max_runtime_s": max_runtime_s}

    def refuse(*reasons: dict[str, Any]) -> dict[str, Any]:
        return {
            "feasible": False,
            "selected_ids": [],
            "selected": [],
            "omitted": [],
            "reasons": list(reasons),
            "constraints": constraints,
            "totals": _totals([]),
            "covered_tags": [],
            "heuristic": HEURISTIC,
        }

    bad = [{"code": "invalid_limit", "limit": k, "value": v} for k, v in limits.items() if v is not None and v < 0]
    if bad:
        return refuse(*bad)

    cands: dict[str, dict[str, Any]] = {}
    for raw in candidates:
        cid = str(raw["id"])
        if cid in cands:
            return refuse({"code": "duplicate_id", "id": cid})
        cands[cid] = {
            "id": cid,
            "tags": sorted({str(t) for t in raw.get("tags") or ()}),
            "category": raw.get("category"),
            "cost_usd": _num(raw.get("cost_usd")),
            "runtime_s": _num(raw.get("runtime_s")),
            "detections": frozenset(raw.get("detections") or ()),
        }

    def unselectable(c: Mapping[str, Any]) -> str | None:
        if max_cost_usd is not None and c["cost_usd"] is None:
            return "unknown_cost"
        if max_runtime_s is not None and c["runtime_s"] is None:
            return "unknown_runtime"
        return None

    def fits(chosen: list[str], extra: str | None = None) -> str | None:
        ids = chosen + ([extra] if extra else [])
        if max_cases is not None and len(ids) > max_cases:
            return "max_cases"
        if max_cost_usd is not None and sum(cands[i]["cost_usd"] or 0.0 for i in ids) > max_cost_usd + 1e-12:
            return "max_cost_usd"
        if max_runtime_s is not None and sum(cands[i]["runtime_s"] or 0.0 for i in ids) > max_runtime_s + 1e-12:
            return "max_runtime_s"
        return None

    problems: list[dict[str, Any]] = []
    for p in pins:
        if p not in cands:
            problems.append({"code": "unknown_pin", "id": p})
        elif (why := unselectable(cands[p])) is not None:
            problems.append({"code": "pin_" + why, "id": p})
    for t in req:
        having = [c for c in cands.values() if t in c["tags"]]
        if not having:
            problems.append({"code": "uncoverable_tag", "tag": t})
        elif all(unselectable(c) for c in having) and not any(t in cands[p]["tags"] for p in pins if p in cands):
            problems.append({"code": "required_tag_unknown_cost_only", "tag": t})
    if problems:
        return refuse(*problems)

    chosen: list[str] = []
    why: dict[str, str] = {}
    for p in pins:
        chosen.append(p)
        why[p] = "pinned"
    over = fits(chosen)
    if over:
        return refuse({"code": "pins_exceed_limit", "limit": over, "pinned_ids": pins})

    def covered() -> set[str]:
        return {t for i in chosen for t in cands[i]["tags"]}

    def caught() -> set[Any]:
        return set().union(*(cands[i]["detections"] for i in chosen)) if chosen else set()

    while True:
        missing = [t for t in req if t not in covered()]
        if not missing:
            break
        have = caught()
        pool = [
            c for c in cands.values()
            if c["id"] not in why and not unselectable(c) and set(missing) & set(c["tags"])
        ]
        scarcity = {t: sum(1 for c in pool if t in c["tags"]) for t in missing}
        target = min(missing, key=lambda t: (scarcity[t], t))
        options = [c for c in pool if target in c["tags"]]
        options.sort(key=lambda c: (
            -len(set(missing) & set(c["tags"])), -len(c["detections"] - have),
            _key_cost(c["cost_usd"]), _key_cost(c["runtime_s"]), c["id"],
        ))
        pick = next((c for c in options if fits(chosen, c["id"]) is None), None)
        if pick is None:
            return refuse({"code": "required_coverage_cannot_fit", "tag": target, "pinned_ids": pins})
        chosen.append(pick["id"])
        why[pick["id"]] = f"required_tag:{target}"

    while True:
        have = caught()
        best = None
        for c in cands.values():
            if c["id"] in why or unselectable(c) or fits(chosen, c["id"]):
                continue
            gain = len(c["detections"] - have)
            if gain == 0:
                continue
            k = (-gain, _key_cost(c["cost_usd"]), _key_cost(c["runtime_s"]), c["id"])
            if best is None or k < best[0]:
                best = (k, c, gain)
        if best is None:
            break
        chosen.append(best[1]["id"])
        why[best[1]["id"]] = f"new_detections:{best[2]}"

    have = caught()
    omitted = []
    for cid in sorted(cands):
        if cid in why:
            continue
        c = cands[cid]
        if (r := unselectable(c)) is not None:
            reason = r
        elif not (c["detections"] - have):
            reason = "no_new_detections"
        else:
            reason = "over_budget:" + (fits(chosen, cid) or "lower_priority")
        omitted.append({"id": cid, "reason": reason})

    selected = [
        {"id": i, "reason": why[i], "tags": cands[i]["tags"],
         "cost_usd": cands[i]["cost_usd"], "runtime_s": cands[i]["runtime_s"]}
        for i in chosen
    ]
    return {
        "feasible": True,
        "selected_ids": list(chosen),
        "selected": selected,
        "omitted": omitted,
        "reasons": [],
        "constraints": constraints,
        "totals": _totals([cands[i] for i in chosen]),
        "covered_tags": sorted(covered()),
        "heuristic": HEURISTIC,
    }


def _totals(rows: list[dict[str, Any]]) -> dict[str, Any]:
    uc = sum(1 for r in rows if r["cost_usd"] is None)
    ur = sum(1 for r in rows if r["runtime_s"] is None)
    return {
        "cases": len(rows),
        "cost_usd": None if uc else round(sum(r["cost_usd"] for r in rows), 10),
        "runtime_s": None if ur else round(sum(r["runtime_s"] for r in rows), 10),
        "unknown_cost_count": uc,
        "unknown_runtime_count": ur,
        "detections": len(set().union(*(r["detections"] for r in rows))) if rows else 0,
    }
