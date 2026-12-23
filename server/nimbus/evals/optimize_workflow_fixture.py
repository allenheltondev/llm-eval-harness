"""Deterministic end-to-end fixture for the suite-optimizer workflow (#121).

Pure and JSON-able: no I/O, no live providers. The selection, totals, curve,
export and reopen logic is restated here from the issue's definitions so the
fixture can verify the workflow independently of the other optimizer modules.
"""

from __future__ import annotations

import copy
import json
from typing import Any

EXPORT_KIND = "nimbus-optimizer-workflow-export"
_FORBIDDEN = (
    "http://",
    "https://",
    "api_key",
    "authorization",
    "password",
    "secret",
    "token",
)


def build_optimizer_fixture() -> dict[str, Any]:
    ids = ["alpha", "beta", "flaky", "protected", "holdout-unique"]
    tags = {"alpha": ["core"], "beta": ["core"], "protected": ["critical"]}
    cases = [
        {"id": i, "tags": list(tags.get(i, [])), "cost_usd": 1.0, "runtime_s": 10}
        for i in ids
    ]

    def comparison(cid: str, ts: str, failures: list[str]) -> dict[str, Any]:
        return {
            "id": cid,
            "ts": ts,
            "reference": {i: "passed" for i in ids},
            "candidate": {i: ("failed" if i in failures else "passed") for i in ids},
        }

    comparisons = [
        comparison("train-1", "2026-12-01T00:00:00+00:00", ["alpha", "beta"]),
        comparison("train-2", "2026-12-02T00:00:00+00:00", ["flaky"]),
        comparison("train-3", "2026-12-03T00:00:00+00:00", []),
        comparison("hold-1", "2026-12-10T00:00:00+00:00", ["holdout-unique"]),
    ]
    comparisons[0]["repeats"] = {
        "flaky": {
            "reference": ["passed", "passed"],
            "candidate": ["passed", "failed"],
        }
    }
    return {
        "cases": cases,
        "comparisons": comparisons,
        "split_at": "2026-12-05T00:00:00+00:00",
        "constraints": {
            "max_cases": 3,
            "pinned_ids": ["protected"],
            "required_tags": ["critical"],
        },
        "expected": {
            "selected_ids": ["alpha", "flaky", "protected"],
            "training_regressions": 2,
            "heldout_regressions": 1,
            "heldout_detected": 0,
            "heldout_missed": 1,
            "full_suite_cases": 5,
        },
    }


# --- helpers ---------------------------------------------------------------


def _case_ids(fixture: dict[str, Any]) -> list[str]:
    return [c["id"] for c in fixture.get("cases", [])]


def _catches(comparison: dict[str, Any], case_id: str) -> bool:
    ref = comparison.get("reference") or {}
    cand = comparison.get("candidate") or {}
    return ref.get(case_id) == "passed" and cand.get(case_id) == "failed"


def _caught_by(comparison: dict[str, Any], ids: list[str]) -> set[str]:
    return {i for i in ids if _catches(comparison, i)}


def _split(fixture: dict[str, Any]) -> tuple[list[dict], list[dict]]:
    split_at = fixture["split_at"]
    comps = fixture.get("comparisons", [])
    train = [c for c in comps if c["ts"] < split_at]
    held = [c for c in comps if c["ts"] >= split_at]
    return train, held


def _regressions(comparisons: list[dict], ids: list[str]) -> list[dict]:
    return [c for c in comparisons if _caught_by(c, ids)]


def _dedupe(values: list[str]) -> list[str]:
    seen: list[str] = []
    for v in values:
        if v not in seen:
            seen.append(v)
    return seen


def _select(fixture: dict[str, Any], budget: int) -> list[str]:
    ids = _case_ids(fixture)
    pins = _dedupe(list(fixture.get("constraints", {}).get("pinned_ids", [])))
    train, _ = _split(fixture)
    regs = _regressions(train, ids)
    selected = list(pins)
    while len(selected) < budget:
        covered = [c for c in regs if any(_catches(c, s) for s in selected)]
        covered_ids = {c["id"] for c in covered}
        best: tuple[int, str] | None = None
        for cid in ids:
            if cid in selected:
                continue
            gain = sum(
                1 for c in regs if c["id"] not in covered_ids and _catches(c, cid)
            )
            if best is None or gain > best[0] or (gain == best[0] and cid < best[1]):
                best = (gain, cid)
        if best is None or best[0] == 0:
            break
        selected.append(best[1])
    return sorted(selected)


def _feasible(fixture: dict[str, Any], budget: int, selected: list[str]) -> bool:
    constraints = fixture.get("constraints", {})
    pins = constraints.get("pinned_ids", [])
    ids = set(_case_ids(fixture))
    if len(pins) > budget or any(p not in ids for p in pins):
        return False
    covered: set[str] = set()
    for case in fixture.get("cases", []):
        if case["id"] in selected:
            covered.update(case.get("tags", []))
    return all(t in covered for t in constraints.get("required_tags", []))


def _detected(comparisons: list[dict], selected: list[str]) -> int:
    return sum(1 for c in comparisons if _caught_by(c, selected))


def _totals(fixture: dict[str, Any]) -> dict[str, Any]:
    ids = _case_ids(fixture)
    train, held = _split(fixture)
    selected = _select(fixture, fixture["constraints"]["max_cases"])
    held_reg = len(_regressions(held, ids))
    held_det = _detected(held, selected)
    return {
        "selected_ids": selected,
        "training_regressions": len(_regressions(train, ids)),
        "heldout_regressions": held_reg,
        "heldout_detected": held_det,
        "heldout_missed": held_reg - held_det,
        "full_suite_cases": len(ids),
    }


def _resolve(fixture: dict[str, Any] | None) -> dict[str, Any]:
    return build_optimizer_fixture() if fixture is None else fixture


# --- public API ------------------------------------------------------------


def export_optimizer_selection(fixture: dict[str, Any] | None = None) -> dict[str, Any]:
    fx = _resolve(fixture)
    totals = _totals(fx)
    return {
        "kind": EXPORT_KIND,
        "version": 1,
        "selected_ids": list(totals["selected_ids"]),
        "constraints": copy.deepcopy(fx["constraints"]),
        "split_at": fx["split_at"],
        "totals": totals,
    }


def _curve(fx: dict[str, Any]) -> list[dict[str, Any]]:
    ids = _case_ids(fx)
    train, held = _split(fx)
    train_total = len(_regressions(train, ids))
    held_total = len(_regressions(held, ids))
    points = []
    for budget in range(0, len(ids) + 1):
        sel = _select(fx, budget)
        hd = _detected(held, sel)
        points.append(
            {
                "max_cases": budget,
                "selected_ids": sel,
                "feasible": _feasible(fx, budget, sel),
                "training_detected": _detected(train, sel),
                "training_total": train_total,
                "heldout_detected": hd,
                "heldout_missed": held_total - hd,
            }
        )
    return points


def _missed(fx: dict[str, Any], selected: list[str]) -> dict[str, Any]:
    ids = _case_ids(fx)
    train, held = _split(fx)
    miss_train = [c for c in _regressions(train, ids) if not _caught_by(c, selected)]
    miss_held = [c for c in _regressions(held, ids) if not _caught_by(c, selected)]
    missed_cases = {
        i
        for c in miss_train + miss_held
        for i in _caught_by(c, ids)
        if i not in selected
    }
    return {
        "training_regression_ids": [c["id"] for c in miss_train],
        "heldout_regression_ids": [c["id"] for c in miss_held],
        "missed_case_ids": sorted(missed_cases),
    }


def verify_optimizer_workflow(fixture: dict[str, Any] | None = None) -> dict[str, Any]:
    fx = _resolve(fixture)
    ids = _case_ids(fx)
    train, held = _split(fx)
    constraints = fx["constraints"]
    totals = _totals(fx)
    selected = totals["selected_ids"]

    def distinct(values: Any) -> int:
        return len(set(values)) if isinstance(values, list) else 0

    flaky = any(
        distinct(r.get("reference")) > 1 or distinct(r.get("candidate")) > 1
        for c in fx["comparisons"]
        for r in (c.get("repeats") or {}).values()
    )
    pins = constraints.get("pinned_ids", [])
    train_regs = _regressions(train, ids)
    held_regs = _regressions(held, ids)
    unique = any(
        any(_catches(c, i) for c in held_regs)
        and not any(_catches(c, i) for c in train_regs)
        for i in ids
    )
    serialized = json.dumps(fx).lower()
    checks = {
        "totals_match_expected": totals == fx["expected"],
        "redundant_pair_present": any(len(_caught_by(c, ids)) >= 2 for c in train),
        "flaky_present": flaky,
        "protected_tag_present": any(
            "critical" in c.get("tags", []) and c["id"] in pins for c in fx["cases"]
        ),
        "holdout_unique_present": unique,
        "constraints_feasible": _feasible(fx, constraints["max_cases"], selected),
        "no_live_providers": not any(s in serialized for s in _FORBIDDEN),
    }
    infeasible_pins = list(pins) if pins else [fx["cases"][0]["id"]]
    return {
        "totals": totals,
        "expected": copy.deepcopy(fx["expected"]),
        "checks": checks,
        "curve": _curve(fx),
        "missed": _missed(fx, selected),
        "export": export_optimizer_selection(fx),
        "infeasible_example": {
            "max_cases": len(infeasible_pins) - 1,
            "pinned_ids": infeasible_pins,
            "required_tags": list(constraints.get("required_tags", [])),
            "feasible": False,
            "reason": "pins_exceed_max_cases",
        },
        "missing_data_example": {
            "case_id": fx["cases"][0]["id"],
            "cost_usd": None,
            "reason": "unknown_cost",
        },
    }


def reopen_optimizer_export(
    export: dict[str, Any], fixture: dict[str, Any] | None = None
) -> dict[str, Any]:
    if not isinstance(export, dict):
        raise ValueError("export must be an object")
    if export.get("kind") != EXPORT_KIND:
        raise ValueError("unrecognized export kind")
    if export.get("version") != 1:
        raise ValueError("unsupported export version")
    selected = export.get("selected_ids")
    if not isinstance(selected, list) or not all(isinstance(s, str) for s in selected):
        raise ValueError("selected_ids must be a list of strings")

    fx = _resolve(fixture)
    case_ids = set(_case_ids(fx))
    missing = sorted({s for s in selected if s not in case_ids})
    covered: set[str] = set()
    for case in fx["cases"]:
        if case["id"] in selected:
            covered.update(case.get("tags", []))
    constraints = export.get("constraints")
    required = constraints.get("required_tags", []) if isinstance(constraints, dict) else []
    lost = sorted({t for t in required if t not in covered})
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
