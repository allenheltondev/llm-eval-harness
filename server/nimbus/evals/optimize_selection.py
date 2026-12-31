"""Budgeted selection with protected coverage (#117)."""

import re as _re


def _redact(v):
    if isinstance(v, dict):
        return {
            k: (
                "[redacted]"
                if _re.search(r"api[_-]?key|authorization|password|secret|token", str(k), _re.I)
                else _redact(x)
            )
            for k, x in v.items()
        }
    if isinstance(v, list):
        return [_redact(x) for x in v]
    if isinstance(v, str):
        v = _re.sub(
            r"(?i)(api[_-]?key|authorization|password|secret|token)\s*[:=]\s*\S+",
            r"\1=[redacted]",
            v,
        )
        return _re.sub(r"(?i)bearer\s+\S+", "Bearer [redacted]", v)
    return v


class OptimizeSelectionError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def select_budgeted_cases(
    candidates,
    *,
    max_cases=None,
    max_cost_usd=None,
    max_runtime_s=None,
    pinned_ids=(),
    required_tags=(),
):
    cand = {c["id"]: dict(c) for c in candidates}
    if len(cand) != len(candidates):
        raise OptimizeSelectionError("duplicate_case", "duplicate candidate id")
    pinned = list(dict.fromkeys(pinned_ids))
    required = list(dict.fromkeys(required_tags))
    constraints = {
        "max_cases": max_cases,
        "max_cost_usd": max_cost_usd,
        "max_runtime_s": max_runtime_s,
        "pinned_ids": pinned,
        "required_tags": required,
    }

    def cost(c):
        return c.get("cost_usd")

    def runtime(c):
        return c.get("runtime_s", c.get("duration_s"))

    def detections(c):
        return set(c.get("detections") or c.get("regression_ids") or c.get("catches") or [])

    def tags(c):
        return set(c.get("tags") or ([c["category"]] if c.get("category") else []))

    reasons = []
    for pid in pinned:
        if pid not in cand:
            reasons.append(
                {
                    "code": "unknown_pin",
                    "case_id": pid,
                    "message": f"pinned case {pid} is not a candidate",
                }
            )
        elif max_cost_usd is not None and cost(cand[pid]) is None:
            reasons.append(
                {
                    "code": "unknown_cost_pin",
                    "case_id": pid,
                    "message": "pinned case cost is unknown; unknowns are never priced as free",
                }
            )
        elif max_runtime_s is not None and runtime(cand[pid]) is None:
            reasons.append(
                {
                    "code": "unknown_runtime_pin",
                    "case_id": pid,
                    "message": "pinned case runtime is unknown",
                }
            )
    for tag in required:
        holders = [c for c in cand.values() if tag in tags(c)]
        if not holders:
            reasons.append(
                {
                    "code": "uncoverable_tag",
                    "tag": tag,
                    "message": f"no candidate carries required tag {tag}",
                }
            )
        elif max_cost_usd is not None and all(cost(c) is None for c in holders):
            reasons.append(
                {
                    "code": "unknown_cost_tag",
                    "tag": tag,
                    "message": f"required tag {tag} only on unknown-cost cases",
                }
            )

    def totals(sel):
        cs = [cost(cand[i]) for i in sel]
        rs = [runtime(cand[i]) for i in sel]
        return {
            "case_count": len(sel),
            "cost_usd": (sum(cs) if all(v is not None for v in cs) else None),
            "known_cost_usd": sum(v for v in cs if v is not None),
            "unknown_cost_count": sum(v is None for v in cs),
            "runtime_s": (sum(rs) if all(v is not None for v in rs) else None),
            "known_runtime_s": sum(v for v in rs if v is not None),
            "unknown_runtime_count": sum(v is None for v in rs),
            "detections": len(set().union(*[detections(cand[i]) for i in sel])) if sel else 0,
            "detection_ids": sorted(set().union(*[detections(cand[i]) for i in sel]))
            if sel
            else [],
        }

    def feasible_add(sel, cid):
        c = cand[cid]
        if max_cases is not None and len(sel) + 1 > max_cases:
            return False
        if max_cost_usd is not None and (
            cost(c) is None or totals(sel)["known_cost_usd"] + cost(c) > max_cost_usd + 1e-9
        ):
            return False
        return not (
            max_runtime_s is not None
            and (
                runtime(c) is None
                or totals(sel)["known_runtime_s"] + runtime(c) > max_runtime_s + 1e-9
            )
        )

    if not reasons and pinned:
        t = totals(pinned)
        if max_cases is not None and len(pinned) > max_cases:
            reasons.append(
                {
                    "code": "pins_exceed_case_budget",
                    "message": "pinned cases exceed case-count limit",
                }
            )
        if max_cost_usd is not None and t["known_cost_usd"] > max_cost_usd + 1e-9:
            reasons.append(
                {"code": "pins_exceed_cost_budget", "message": "pinned cases exceed spend limit"}
            )
        if max_runtime_s is not None and t["known_runtime_s"] > max_runtime_s + 1e-9:
            reasons.append(
                {
                    "code": "pins_exceed_runtime_budget",
                    "message": "pinned cases exceed runtime limit",
                }
            )
    heuristic = (
        "Pinned cases and required-tag coverage first; then greedy by additional distinct "
        "regression detections, ties by lower cost, lower runtime, then case id. "
        "Unknown cost/runtime "
        "is never treated as free when that budget is set."
    )
    if reasons:
        return {
            "feasible": False,
            "selected_ids": [],
            "selected": [],
            "omitted": [{"id": i, "reason": "infeasible_constraints"} for i in sorted(cand)],
            "reasons": reasons,
            "constraints": constraints,
            "totals": totals([]),
            "heuristic": heuristic,
        }
    selected = list(pinned)
    why = {i: "pinned" for i in pinned}
    covered = set().union(*[tags(cand[i]) for i in selected]) if selected else set()
    while set(required) - covered:
        uncovered = set(required) - covered
        options = [
            i
            for i in cand
            if i not in selected and tags(cand[i]) & uncovered and feasible_add(selected, i)
        ]
        if not options:
            return {
                "feasible": False,
                "selected_ids": [],
                "selected": [],
                "omitted": [{"id": i, "reason": "infeasible_constraints"} for i in sorted(cand)],
                "reasons": [
                    {
                        "code": "required_coverage_infeasible",
                        "tags": sorted(uncovered),
                        "message": "required tag coverage does not fit the combined limits",
                    }
                ],
                "constraints": constraints,
                "totals": totals([]),
                "heuristic": heuristic,
            }
        detected = set().union(*[detections(cand[i]) for i in selected]) if selected else set()
        options.sort(
            key=lambda i: (
                -len(tags(cand[i]) & uncovered),
                -len(detections(cand[i]) - detected),
                cost(cand[i]) if cost(cand[i]) is not None else float("inf"),
                runtime(cand[i]) if runtime(cand[i]) is not None else float("inf"),
                i,
            )
        )
        pick = options[0]
        selected.append(pick)
        why[pick] = "required_tag_coverage"
        covered |= tags(cand[pick])
    while True:
        detected = set().union(*[detections(cand[i]) for i in selected]) if selected else set()
        options = [
            i
            for i in cand
            if i not in selected and feasible_add(selected, i) and detections(cand[i]) - detected
        ]
        if not options:
            break
        options.sort(
            key=lambda i: (
                -len(detections(cand[i]) - detected),
                cost(cand[i]) if cost(cand[i]) is not None else float("inf"),
                runtime(cand[i]) if runtime(cand[i]) is not None else float("inf"),
                i,
            )
        )
        pick = options[0]
        selected.append(pick)
        why[pick] = "distinct_regression_detection"
    omitted = []
    detected = set().union(*[detections(cand[i]) for i in selected]) if selected else set()
    for i in sorted(cand):
        if i in selected:
            continue
        c = cand[i]
        if max_cost_usd is not None and cost(c) is None:
            reason = "unknown_cost"
        elif max_runtime_s is not None and runtime(c) is None:
            reason = "unknown_runtime"
        elif not (detections(c) - detected):
            reason = "no_marginal_detection"
        elif max_cases is not None and len(selected) >= max_cases:
            reason = "case_count_budget"
        elif (
            max_cost_usd is not None
            and totals(selected)["known_cost_usd"] + (cost(c) or 0) > max_cost_usd + 1e-9
        ):
            reason = "cost_budget"
        elif (
            max_runtime_s is not None
            and totals(selected)["known_runtime_s"] + (runtime(c) or 0) > max_runtime_s + 1e-9
        ):
            reason = "runtime_budget"
        else:
            reason = "not_selected_lower_value"
        omitted.append({"id": i, "reason": reason})
    return {
        "feasible": True,
        "selected_ids": selected,
        "selected": [
            {
                "id": i,
                "reason": why[i],
                "tags": sorted(tags(cand[i])),
                "cost_usd": cost(cand[i]),
                "runtime_s": runtime(cand[i]),
            }
            for i in selected
        ],
        "omitted": omitted,
        "reasons": [],
        "constraints": constraints,
        "totals": totals(selected),
        "covered_tags": sorted(covered),
        "heuristic": heuristic,
    }
