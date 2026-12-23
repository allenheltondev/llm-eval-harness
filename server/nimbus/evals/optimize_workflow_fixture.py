"""Deterministic optimizer-workflow fixture and pure verification helpers.

Pure, JSON-able, no I/O and no live providers. Totals are always recomputed
from the fixture data, never copied from its ``expected`` block.
"""
import copy
import json

EXPORT_KIND = "nimbus-optimizer-workflow-export"
_FORBIDDEN = ("http://", "https://", "api_key", "authorization", "password", "secret", "token")


def build_optimizer_fixture():
    ids = ["alpha", "beta", "flaky", "protected", "holdout-unique"]
    tags = {"alpha": ["core"], "beta": ["core"], "protected": ["critical"]}
    cases = [{"id": i, "tags": list(tags.get(i, [])), "cost_usd": 1.0, "runtime_s": 10} for i in ids]
    rows = [
        ("train-1", "2026-12-01T00:00:00+00:00", ["alpha", "beta"]),
        ("train-2", "2026-12-02T00:00:00+00:00", ["flaky"]),
        ("train-3", "2026-12-03T00:00:00+00:00", []),
        ("hold-1", "2026-12-10T00:00:00+00:00", ["holdout-unique"]),
    ]
    comparisons = []
    for cid, ts, failed in rows:
        comp = {
            "id": cid,
            "ts": ts,
            "reference": {i: "passed" for i in ids},
            "candidate": {i: ("failed" if i in failed else "passed") for i in ids},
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


def _fx(fixture):
    return build_optimizer_fixture() if fixture is None else fixture


def _case_ids(fixture):
    return [c["id"] for c in fixture["cases"]]


def _catches(comp, case_id):
    ref = comp.get("reference") or {}
    cand = comp.get("candidate") or {}
    return ref.get(case_id) == "passed" and cand.get(case_id) == "failed"


def _caught_by(fixture, comp, selected):
    present = set(_case_ids(fixture))
    return any(i in present and _catches(comp, i) for i in selected)


def _split(fixture):
    split_at = fixture["split_at"]
    train, held = [], []
    for comp in fixture["comparisons"]:
        (train if comp["ts"] < split_at else held).append(comp)
    present = _case_ids(fixture)
    reg = lambda comps: [c for c in comps if any(_catches(c, i) for i in present)]
    return reg(train), reg(held)


def _select(fixture, budget):
    constraints = fixture.get("constraints") or {}
    selected = []
    for p in constraints.get("pinned_ids") or []:
        if p not in selected:
            selected.append(p)
    train, _ = _split(fixture)
    ids = _case_ids(fixture)
    while len(selected) < budget:
        best, best_gain = None, 0
        for i in sorted(ids):
            if i in selected:
                continue
            gain = sum(
                1 for c in train if _catches(c, i) and not _caught_by(fixture, c, selected)
            )
            if gain > best_gain:
                best, best_gain = i, gain
        if best is None:
            break
        selected.append(best)
    return sorted(selected)


def _feasible(fixture, budget, selected):
    constraints = fixture.get("constraints") or {}
    pins = constraints.get("pinned_ids") or []
    by_id = {c["id"]: c for c in fixture["cases"]}
    if len(pins) > budget or any(p not in by_id for p in pins):
        return False
    covered = set()
    for i in selected:
        if i in by_id:
            covered.update(by_id[i].get("tags") or [])
    return all(t in covered for t in constraints.get("required_tags") or [])


def _detected(comps, fixture, selected):
    return sum(1 for c in comps if _caught_by(fixture, c, selected))


def _totals(fixture):
    selected = _select(fixture, fixture["constraints"]["max_cases"])
    train, held = _split(fixture)
    det = _detected(held, fixture, selected)
    return {
        "selected_ids": selected,
        "training_regressions": len(train),
        "heldout_regressions": len(held),
        "heldout_detected": det,
        "heldout_missed": len(held) - det,
        "full_suite_cases": len(fixture["cases"]),
    }


def export_optimizer_selection(fixture=None):
    fx = _fx(fixture)
    totals = _totals(fx)
    return {
        "kind": EXPORT_KIND,
        "version": 1,
        "selected_ids": list(totals["selected_ids"]),
        "constraints": copy.deepcopy(fx["constraints"]),
        "split_at": fx["split_at"],
        "totals": totals,
    }


def _flaky_present(fx):
    for comp in fx["comparisons"]:
        for rep in (comp.get("repeats") or {}).values():
            if len(set(rep.get("reference") or [])) > 1 or len(set(rep.get("candidate") or [])) > 1:
                return True
    return False


def verify_optimizer_workflow(fixture=None):
    fx = _fx(fixture)
    constraints = fx["constraints"]
    budget = constraints["max_cases"]
    totals = _totals(fx)
    selected = totals["selected_ids"]
    train, held = _split(fx)
    ids = _case_ids(fx)
    train_catchers = {i for c in train for i in ids if _catches(c, i)}
    held_catchers = {i for c in held for i in ids if _catches(c, i)}
    pins = constraints.get("pinned_ids") or []
    blob = json.dumps(fx).lower()

    checks = {
        "totals_match_expected": totals == fx["expected"],
        "redundant_pair_present": any(sum(1 for i in ids if _catches(c, i)) >= 2 for c in train),
        "flaky_present": _flaky_present(fx),
        "protected_tag_present": any(
            "critical" in (c.get("tags") or []) and c["id"] in pins for c in fx["cases"]
        ),
        "holdout_unique_present": bool(held_catchers - train_catchers),
        "constraints_feasible": _feasible(fx, budget, selected),
        "no_live_providers": not any(s in blob for s in _FORBIDDEN),
    }

    curve = []
    for b in range(0, len(fx["cases"]) + 1):
        sel = _select(fx, b)
        det = _detected(held, fx, sel)
        curve.append(
            {
                "max_cases": b,
                "selected_ids": sel,
                "feasible": _feasible(fx, b, sel),
                "training_detected": _detected(train, fx, sel),
                "training_total": len(train),
                "heldout_detected": det,
                "heldout_missed": len(held) - det,
            }
        )

    miss_train = [c for c in train if not _caught_by(fx, c, selected)]
    miss_held = [c for c in held if not _caught_by(fx, c, selected)]
    missed_cases = sorted(
        i for i in ids if i not in selected and any(_catches(c, i) for c in miss_train + miss_held)
    )

    infeasible_pins = list(pins) if pins else [fx["cases"][0]["id"]]
    return {
        "totals": totals,
        "expected": copy.deepcopy(fx["expected"]),
        "checks": checks,
        "curve": curve,
        "missed": {
            "training_regression_ids": [c["id"] for c in miss_train],
            "heldout_regression_ids": [c["id"] for c in miss_held],
            "missed_case_ids": missed_cases,
        },
        "export": export_optimizer_selection(fx),
        "infeasible_example": {
            "max_cases": len(infeasible_pins) - 1,
            "pinned_ids": infeasible_pins,
            "required_tags": list(constraints.get("required_tags") or []),
            "feasible": False,
            "reason": "pins_exceed_max_cases",
        },
        "missing_data_example": {
            "case_id": fx["cases"][0]["id"],
            "cost_usd": None,
            "reason": "unknown_cost",
        },
    }


def reopen_optimizer_export(export, fixture=None):
    if not isinstance(export, dict):
        raise ValueError("export must be a dict")
    if export.get("kind") != EXPORT_KIND:
        raise ValueError("unexpected export kind")
    if export.get("version") != 1 or isinstance(export.get("version"), bool):
        raise ValueError("unsupported export version")
    sel = export.get("selected_ids")
    if not isinstance(sel, list) or not all(isinstance(s, str) for s in sel):
        raise ValueError("selected_ids must be a list of strings")
    fx = _fx(fixture)
    by_id = {c["id"]: c for c in fx["cases"]}
    missing = sorted(i for i in sel if i not in by_id)
    covered = set()
    for i in sel:
        if i in by_id:
            covered.update(by_id[i].get("tags") or [])
    required = (export.get("constraints") or {}).get("required_tags") or []
    lost = sorted(t for t in required if t not in covered)
    refreshed = _select(fx, fx["constraints"]["max_cases"])
    reasons = []
    if missing:
        reasons.append("missing_cases")
    if lost:
        reasons.append("lost_required_tags")
    if refreshed != sel:
        reasons.append("selection_changed")
    return {
        "stale": bool(reasons),
        "reasons": reasons,
        "selected_ids": list(sel),
        "refreshed_selected_ids": refreshed,
        "missing_case_ids": missing,
        "lost_required_tags": lost,
    }
