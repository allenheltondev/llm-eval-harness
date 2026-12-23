"""Deterministic optimizer-workflow fixture + verification (#121).

Pure core: no I/O, no live providers, JSON-able. Part of #113; depends on
#119 (curve) and #120 (export/reopen). The UI, CLI and tests all read the
same disclosed constants from here.
"""

from __future__ import annotations

import copy
import json
from typing import Any

EXPORT_KIND = "nimbus-optimizer-workflow-export"
EXPORT_VERSION = 1

_LIVE_PROVIDER_SUBSTRINGS = (
    "http://",
    "https://",
    "api_key",
    "authorization",
    "password",
    "secret",
    "token",
)

_SPLIT_AT = "2026-12-05T00:00:00+00:00"

# (id, tags) in listed order; every case costs 1.0 and runs 10s.
_CASE_SPECS = (
    ("alpha", ["core"]),
    ("beta", ["core"]),
    ("flaky", []),
    ("protected", ["critical"]),
    ("holdout-unique", []),
)

# (id, ts, candidate failures) in listed order.
_COMPARISON_SPECS = (
    ("train-1", "2026-12-01T00:00:00+00:00", ("alpha", "beta")),
    ("train-2", "2026-12-02T00:00:00+00:00", ("flaky",)),
    ("train-3", "2026-12-03T00:00:00+00:00", ()),
    ("hold-1", "2026-12-10T00:00:00+00:00", ("holdout-unique",)),
)

_TRAIN1_REPEATS = {"flaky": {"reference": ["passed", "passed"], "candidate": ["passed", "failed"]}}

_CONSTRAINTS = {"max_cases": 3, "pinned_ids": ["protected"], "required_tags": ["critical"]}

_EXPECTED = {
    "selected_ids": ["alpha", "flaky", "protected"],
    "training_regressions": 2,
    "heldout_regressions": 1,
    "heldout_detected": 0,
    "heldout_missed": 1,
    "full_suite_cases": 5,
}


def build_optimizer_fixture() -> dict[str, Any]:
    """The disclosed deterministic fixture. Fresh objects on every call."""
    cases = [
        {"id": cid, "tags": list(tags), "cost_usd": 1.0, "runtime_s": 10}
        for cid, tags in _CASE_SPECS
    ]
    case_ids = [c["id"] for c in cases]
    comparisons = []
    for cid, ts, failures in _COMPARISON_SPECS:
        comp: dict[str, Any] = {
            "id": cid,
            "ts": ts,
            "reference": {i: "passed" for i in case_ids},
            "candidate": {i: ("failed" if i in failures else "passed") for i in case_ids},
        }
        if cid == "train-1":
            comp["repeats"] = copy.deepcopy(_TRAIN1_REPEATS)
        comparisons.append(comp)
    return {
        "cases": cases,
        "comparisons": comparisons,
        "split_at": _SPLIT_AT,
        "constraints": copy.deepcopy(_CONSTRAINTS),
        "expected": copy.deepcopy(_EXPECTED),
    }


# --------------------------------------------------------------------------- #
# Definitions (apply to any fixture of the disclosed shape)
# --------------------------------------------------------------------------- #


def _catches(comp: dict[str, Any], cid: str) -> bool:
    return (comp.get("reference") or {}).get(cid) == "passed" and (
        comp.get("candidate") or {}
    ).get(cid) == "failed"


def _split(comparisons: list[dict[str, Any]], split_at: str) -> tuple[list, list]:
    training = [c for c in comparisons if str(c.get("ts")) < str(split_at)]
    heldout = [c for c in comparisons if str(c.get("ts")) >= str(split_at)]
    return training, heldout


def _case_ids(fixture: dict[str, Any]) -> list[str]:
    return [c["id"] for c in fixture["cases"]]


def _pins(fixture: dict[str, Any]) -> list[str]:
    return list(dict.fromkeys(fixture["constraints"].get("pinned_ids") or []))


def _regressions(comparisons: list[dict[str, Any]], ids: list[str]) -> list[dict[str, Any]]:
    return [c for c in comparisons if any(_catches(c, i) for i in ids)]


def _selection(fixture: dict[str, Any], max_cases: int) -> list[str]:
    """Greedy selection per the issue definitions; held-out data never influences it."""
    ids = _case_ids(fixture)
    pinned = _pins(fixture)
    training, _ = _split(fixture["comparisons"], fixture["split_at"])
    train_regs = _regressions(training, ids)
    # catches[cid] = set of training regression comparison ids this case catches
    catches = {i: {c["id"] for c in train_regs if _catches(c, i)} for i in ids}

    selected = list(pinned)  # pins kept even if they catch nothing or are not in cases
    while len(selected) < max_cases:
        already: set[str] = set()
        for s in selected:
            already |= catches.get(s, set())
        gains = {
            cid: len(catches.get(cid, set()) - already) for cid in ids if cid not in selected
        }
        if not gains:
            break
        best_gain = max(gains.values())
        if best_gain == 0:
            break  # do not pad the selection to fill the budget
        best = min(cid for cid, g in gains.items() if g == best_gain)
        selected.append(best)
    return sorted(selected)


def _is_feasible(fixture: dict[str, Any], selected_ids: list[str], budget: int) -> bool:
    pinned = _pins(fixture)
    required_tags = fixture["constraints"].get("required_tags") or []
    case_ids = set(_case_ids(fixture))
    if len(pinned) > budget:
        return False
    if any(p not in case_ids for p in pinned):
        return False
    covered: set[str] = set()
    for c in fixture["cases"]:
        if c["id"] in selected_ids:
            covered |= set(c.get("tags") or [])
    return all(t in covered for t in required_tags)


def _totals(fixture: dict[str, Any]) -> dict[str, Any]:
    constraints = fixture["constraints"]
    max_cases = constraints.get("max_cases")
    selected = _selection(fixture, max_cases)
    ids = _case_ids(fixture)
    training, heldout = _split(fixture["comparisons"], fixture["split_at"])
    train_regs = _regressions(training, ids)
    held_regs = _regressions(heldout, ids)
    held_detected = [c for c in held_regs if any(_catches(c, s) for s in selected)]
    return {
        "selected_ids": selected,
        "training_regressions": len(train_regs),
        "heldout_regressions": len(held_regs),
        "heldout_detected": len(held_detected),
        "heldout_missed": len(held_regs) - len(held_detected),
        "full_suite_cases": len(ids),
    }


def _curve(fixture: dict[str, Any]) -> list[dict[str, Any]]:
    ids = _case_ids(fixture)
    training, heldout = _split(fixture["comparisons"], fixture["split_at"])
    train_regs = _regressions(training, ids)
    held_regs = _regressions(heldout, ids)
    points = []
    for budget in range(0, len(ids) + 1):
        selected = _selection(fixture, budget)
        train_detected = sum(1 for c in train_regs if any(_catches(c, s) for s in selected))
        held_detected = sum(1 for c in held_regs if any(_catches(c, s) for s in selected))
        points.append(
            {
                "max_cases": budget,
                "selected_ids": selected,
                "feasible": _is_feasible(fixture, selected, budget),
                "training_detected": train_detected,
                "training_total": len(train_regs),
                "heldout_detected": held_detected,
                "heldout_missed": len(held_regs) - held_detected,
            }
        )
    return points


def _missed(fixture: dict[str, Any]) -> dict[str, Any]:
    constraints = fixture["constraints"]
    selected = _selection(fixture, constraints.get("max_cases"))
    ids = _case_ids(fixture)
    training, heldout = _split(fixture["comparisons"], fixture["split_at"])
    train_regs = _regressions(training, ids)
    held_regs = _regressions(heldout, ids)

    train_missed = [c["id"] for c in train_regs if not any(_catches(c, s) for s in selected)]
    held_missed = [c["id"] for c in held_regs if not any(_catches(c, s) for s in selected)]

    missed_comp_ids = set(train_missed) | set(held_missed)
    missed_case_ids = sorted(
        cid
        for cid in ids
        if cid not in selected
        and any(
            _catches(c, cid) and c["id"] in missed_comp_ids for c in fixture["comparisons"]
        )
    )
    return {
        "training_regression_ids": train_missed,
        "heldout_regression_ids": held_missed,
        "missed_case_ids": missed_case_ids,
    }


def _checks(fixture: dict[str, Any], totals: dict[str, Any]) -> dict[str, bool]:
    constraints = fixture["constraints"]
    pinned = _pins(fixture)
    ids = _case_ids(fixture)
    training, heldout = _split(fixture["comparisons"], fixture["split_at"])

    totals_match = totals == fixture.get("expected")

    redundant = any(sum(1 for i in ids if _catches(c, i)) >= 2 for c in training)

    flaky = False
    for comp in fixture["comparisons"]:
        for entry in (comp.get("repeats") or {}).values():
            ref_vals = entry.get("reference") or []
            cand_vals = entry.get("candidate") or []
            if len(set(ref_vals)) > 1 or len(set(cand_vals)) > 1:
                flaky = True
                break
        if flaky:
            break

    protected_tag = any(
        "critical" in (c.get("tags") or []) and c["id"] in pinned for c in fixture["cases"]
    )

    holdout_unique = any(
        any(_catches(c, i) for c in heldout) and not any(_catches(c, i) for c in training)
        for i in ids
    )

    feasible = _is_feasible(fixture, totals["selected_ids"], constraints.get("max_cases"))

    fixture_json = json.dumps(fixture).lower()
    no_live = not any(s in fixture_json for s in _LIVE_PROVIDER_SUBSTRINGS)

    return {
        "totals_match_expected": totals_match,
        "redundant_pair_present": redundant,
        "flaky_present": flaky,
        "protected_tag_present": protected_tag,
        "holdout_unique_present": holdout_unique,
        "constraints_feasible": feasible,
        "no_live_providers": no_live,
    }


def _infeasible_example(fixture: dict[str, Any]) -> dict[str, Any]:
    constraints = fixture["constraints"]
    pins = _pins(fixture)
    if not pins:
        pins = [fixture["cases"][0]["id"]]
    return {
        "max_cases": len(pins) - 1,
        "pinned_ids": pins,
        "required_tags": list(constraints.get("required_tags") or []),
        "feasible": False,
        "reason": "pins_exceed_max_cases",
    }


def _missing_data_example(fixture: dict[str, Any]) -> dict[str, Any]:
    return {
        "case_id": fixture["cases"][0]["id"],
        "cost_usd": None,
        "reason": "unknown_cost",
    }


# --------------------------------------------------------------------------- #
# Public interface
# --------------------------------------------------------------------------- #


def verify_optimizer_workflow(fixture: dict[str, Any] | None = None) -> dict[str, Any]:
    """Recompute every number from the fixture data; never copy from `expected`."""
    if fixture is None:
        fixture = build_optimizer_fixture()
    totals = _totals(fixture)
    return {
        "totals": totals,
        "expected": copy.deepcopy(fixture.get("expected")),
        "checks": _checks(fixture, totals),
        "curve": _curve(fixture),
        "missed": _missed(fixture),
        "export": export_optimizer_selection(fixture),
        "infeasible_example": _infeasible_example(fixture),
        "missing_data_example": _missing_data_example(fixture),
    }


def export_optimizer_selection(fixture: dict[str, Any] | None = None) -> dict[str, Any]:
    """The pure-core download payload: selection + constraints + recomputed totals."""
    if fixture is None:
        fixture = build_optimizer_fixture()
    totals = _totals(fixture)
    return {
        "kind": EXPORT_KIND,
        "version": EXPORT_VERSION,
        "selected_ids": totals["selected_ids"],
        "constraints": copy.deepcopy(fixture["constraints"]),
        "split_at": fixture["split_at"],
        "totals": totals,
    }


def reopen_optimizer_export(
    export: dict[str, Any], fixture: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Reopen a downloaded export against a (possibly newer) fixture."""
    if not isinstance(export, dict):
        raise ValueError("export must be a dict")
    if export.get("kind") != EXPORT_KIND:
        raise ValueError(f"kind must be {EXPORT_KIND!r}")
    if export.get("version") != EXPORT_VERSION:
        raise ValueError(f"version must be {EXPORT_VERSION}")
    selected_ids = export.get("selected_ids")
    if not isinstance(selected_ids, list) or not all(
        isinstance(s, str) for s in selected_ids
    ):
        raise ValueError("selected_ids must be a list of strings")

    if fixture is None:
        fixture = build_optimizer_fixture()

    case_ids = set(_case_ids(fixture))
    export_selected = list(selected_ids)
    missing = sorted(s for s in export_selected if s not in case_ids)

    export_constraints = export.get("constraints") or {}
    required_tags = export_constraints.get("required_tags") or []
    covered: set[str] = set()
    for c in fixture["cases"]:
        if c["id"] in export_selected:
            covered |= set(c.get("tags") or [])
    lost = sorted(t for t in required_tags if t not in covered)

    refreshed = _selection(fixture, fixture["constraints"].get("max_cases"))

    reasons = []
    if missing:
        reasons.append("missing_cases")
    if lost:
        reasons.append("lost_required_tags")
    if refreshed != export_selected:
        reasons.append("selection_changed")

    return {
        "stale": bool(reasons),
        "reasons": reasons,
        "selected_ids": export_selected,
        "refreshed_selected_ids": refreshed,
        "missing_case_ids": missing,
        "lost_required_tags": lost,
    }
