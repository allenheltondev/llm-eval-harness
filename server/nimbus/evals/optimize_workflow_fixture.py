"""Deterministic optimizer-workflow fixture and pure verification (#121).

Pure, JSON-able, no I/O, no live providers.
"""

import copy
import json

EXPORT_KIND = "nimbus-optimizer-workflow-export"
_FORBIDDEN = ("http://", "https://", "api_key", "authorization", "password", "secret", "token")


def build_optimizer_fixture():
    cases = [
        {"id": "alpha", "tags": ["core"], "cost_usd": 1.0, "runtime_s": 10},
        {"id": "beta", "tags": ["core"], "cost_usd": 1.0, "runtime_s": 10},
        {"id": "flaky", "tags": [], "cost_usd": 1.0, "runtime_s": 10},
        {"id": "protected", "tags": ["critical"], "cost_usd": 1.0, "runtime_s": 10},
        {"id": "holdout-unique", "tags": [], "cost_usd": 1.0, "runtime_s": 10},
    ]
    ids = [c["id"] for c in cases]
    specs = [
        ("train-1", "2026-12-01T00:00:00+00:00", ["alpha", "beta"]),
        ("train-2", "2026-12-02T00:00:00+00:00", ["flaky"]),
        ("train-3", "2026-12-03T00:00:00+00:00", []),
        ("hold-1", "2026-12-10T00:00:00+00:00", ["holdout-unique"]),
    ]
    comparisons = []
    for cid, ts, failures in specs:
        comp = {
            "id": cid,
            "ts": ts,
            "reference": {i: "passed" for i in ids},
            "candidate": {i: ("failed" if i in failures else "passed") for i in ids},
        }
        if cid == "train-1":
            comp["repeats"] = {
                "flaky": {"reference": ["passed", "passed"], "candidate": ["passed", "failed"]}
            }
        comparisons.append(comp)
    return {
        "cases": cases,
        "comparisons": comparisons,
        "split_at": "2026-12-05T00:00:00+00:00",
        "constraints": {"max_cases": 3, "pinned_ids": ["protected"], "required_tags": ["critical"]},
        "expected": {
            "selected_ids": ["alpha", "flaky", "protected"],
            "training_regressions": 2,
            "heldout_regressions": 1,
            "heldout_detected": 0,
            "heldout_missed": 1,
            "full_suite_cases": 5,
        },
    }


def _catches(comp, cid):
    return (comp.get("reference") or {}).get(cid) == "passed" and (
        comp.get("candidate") or {}
    ).get(cid) == "failed"


def _split(fx):
    split_at = fx["split_at"]
    comps = fx.get("comparisons") or []
    return (
        [c for c in comps if c["ts"] < split_at],
        [c for c in comps if c["ts"] >= split_at],
    )


def _case_ids(fx):
    return [c["id"] for c in fx.get("cases") or []]


def _caught(comps, ids):
    return [c for c in comps if any(_catches(c, i) for i in ids)]


def _regressions(comps, case_ids):
    return _caught(comps, case_ids)


def _select(fx, max_cases):
    case_ids = _case_ids(fx)
    training, _ = _split(fx)
    regs = _regressions(training, case_ids)
    sel = []
    for p in (fx.get("constraints") or {}).get("pinned_ids") or []:
        if p not in sel:
            sel.append(p)
    while len(sel) < max_cases:
        covered = {c["id"] for c in _caught(regs, sel)}
        best, best_gain = None, 0
        for cid in sorted(case_ids):
            if cid in sel:
                continue
            gain = len({c["id"] for c in regs if _catches(c, cid)} - covered)
            if gain > best_gain:
                best, best_gain = cid, gain
        if best is None:
            break
        sel.append(best)
    return sorted(sel)


def _feasible(fx, sel, budget):
    cons = fx.get("constraints") or {}
    pins = cons.get("pinned_ids") or []
    cases = {c["id"]: c for c in fx.get("cases") or []}
    if len(pins) > budget or any(p not in cases for p in pins):
        return False
    covered = set()
    for i in sel:
        if i in cases:
            covered.update(cases[i].get("tags") or [])
    return all(t in covered for t in cons.get("required_tags") or [])


def _totals(fx):
    case_ids = _case_ids(fx)
    training, held = _split(fx)
    sel = _select(fx, fx["constraints"]["max_cases"])
    h_regs = _regressions(held, case_ids)
    detected = len(_caught(h_regs, sel))
    return {
        "selected_ids": sel,
        "training_regressions": len(_regressions(training, case_ids)),
        "heldout_regressions": len(h_regs),
        "heldout_detected": detected,
        "heldout_missed": len(h_regs) - detected,
        "full_suite_cases": len(case_ids),
    }


def _curve(fx):
    case_ids = _case_ids(fx)
    training, held = _split(fx)
    t_regs = _regressions(training, case_ids)
    h_regs = _regressions(held, case_ids)
    out = []
    for budget in range(0, len(case_ids) + 1):
        sel = _select(fx, budget)
        hd = len(_caught(h_regs, sel))
        out.append({
            "max_cases": budget,
            "selected_ids": sel,
            "feasible": _feasible(fx, sel, budget),
            "training_detected": len(_caught(t_regs, sel)),
            "training_total": len(t_regs),
            "heldout_detected": hd,
            "heldout_missed": len(h_regs) - hd,
        })
    return out


def _missed(fx):
    case_ids = _case_ids(fx)
    training, held = _split(fx)
    sel = _select(fx, fx["constraints"]["max_cases"])
    t_miss = [c for c in _regressions(training, case_ids) if not any(_catches(c, i) for i in sel)]
    h_miss = [c for c in _regressions(held, case_ids) if not any(_catches(c, i) for i in sel)]
    missed_cases = sorted(
        cid for cid in case_ids
        if cid not in sel and any(_catches(c, cid) for c in t_miss + h_miss)
    )
    return {
        "training_regression_ids": [c["id"] for c in t_miss],
        "heldout_regression_ids": [c["id"] for c in h_miss],
        "missed_case_ids": missed_cases,
    }


def export_optimizer_selection(fixture=None):
    fx = build_optimizer_fixture() if fixture is None else fixture
    return {
        "kind": EXPORT_KIND,
        "version": 1,
        "selected_ids": _select(fx, fx["constraints"]["max_cases"]),
        "constraints": copy.deepcopy(fx["constraints"]),
        "split_at": fx["split_at"],
        "totals": _totals(fx),
    }


def verify_optimizer_workflow(fixture=None):
    fx = build_optimizer_fixture() if fixture is None else fixture
    cases = fx.get("cases") or []
    cons = fx["constraints"]
    training, held = _split(fx)
    case_ids = _case_ids(fx)
    totals = _totals(fx)
    pins = list(cons.get("pinned_ids") or [])

    def catchers(comp):
        return [i for i in case_ids if _catches(comp, i)]

    def flaky(comp):
        for rep in (comp.get("repeats") or {}).values():
            if len(set(rep.get("reference") or [])) > 1 or len(set(rep.get("candidate") or [])) > 1:
                return True
        return False

    train_catch = {i for c in training for i in catchers(c)}
    held_catch = {i for c in held for i in catchers(c)}
    blob = json.dumps(fx).lower()
    sel = totals["selected_ids"]
    checks = {
        "totals_match_expected": totals == fx.get("expected"),
        "redundant_pair_present": any(len(catchers(c)) >= 2 for c in training),
        "flaky_present": any(flaky(c) for c in fx.get("comparisons") or []),
        "protected_tag_present": any(
            "critical" in (c.get("tags") or []) and c["id"] in pins for c in cases
        ),
        "holdout_unique_present": any(i in held_catch and i not in train_catch for i in case_ids),
        "constraints_feasible": _feasible(fx, sel, cons["max_cases"]),
        "no_live_providers": not any(s in blob for s in _FORBIDDEN),
    }
    infeasible_pins = pins if pins else ([cases[0]["id"]] if cases else [])
    return {
        "totals": totals,
        "expected": copy.deepcopy(fx.get("expected")),
        "checks": checks,
        "curve": _curve(fx),
        "missed": _missed(fx),
        "export": export_optimizer_selection(fx),
        "infeasible_example": {
            "max_cases": len(infeasible_pins) - 1,
            "pinned_ids": list(infeasible_pins),
            "required_tags": list(cons.get("required_tags") or []),
            "feasible": False,
            "reason": "pins_exceed_max_cases",
        },
        "missing_data_example": {
            "case_id": cases[0]["id"] if cases else None,
            "cost_usd": None,
            "reason": "unknown_cost",
        },
    }


def reopen_optimizer_export(export, fixture=None):
    if not isinstance(export, dict):
        raise ValueError("export must be a dict")
    if export.get("kind") != EXPORT_KIND:
        raise ValueError("unexpected export kind")
    version = export.get("version")
    if version != 1 or isinstance(version, bool):
        raise ValueError("unsupported export version")
    selected = export.get("selected_ids")
    if not isinstance(selected, list) or not all(isinstance(s, str) for s in selected):
        raise ValueError("selected_ids must be a list of strings")
    fx = build_optimizer_fixture() if fixture is None else fixture
    cases = {c["id"]: c for c in fx.get("cases") or []}
    missing = sorted(s for s in selected if s not in cases)
    covered = set()
    for s in selected:
        if s in cases:
            covered.update(cases[s].get("tags") or [])
    cons = export.get("constraints")
    required = (cons.get("required_tags") if isinstance(cons, dict) else None) or []
    lost = sorted(t for t in set(required) if t not in covered)
    refreshed = _select(fx, fx["constraints"]["max_cases"])
    reasons = []
    if missing:
        reasons.append("missing_cases")
    if lost:
        reasons.append("lost_required_tags")
    if refreshed != selected:
        reasons.append("selection_changed")
    return {
        "stale": bool(reasons),
        "reasons": reasons,
        "selected_ids": list(selected),
        "refreshed_selected_ids": refreshed,
        "missing_case_ids": missing,
        "lost_required_tags": lost,
    }
