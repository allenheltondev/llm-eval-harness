"""Deterministic optimizer-workflow fixture and verification (#121).

Part of the suite-optimization epic (#113), building on the comparison shape
(#116), budgeted selection (#117), chronological backtest (#118), savings
curve (#119) and export/recheck (#120). This module is the pure core of the
end-to-end workflow check: one fixed fixture with redundant cases, a flaky
case, a protected (pinned) tag and a regression unique to the holdout, plus
the verification, export and reopen computations that the UI walkthrough, the
CLI equivalents and the Playwright spec all assert against.

Everything here is pure and deterministic: no I/O, no live providers, no
clock, no randomness. Every function returns fresh JSON-able objects and
never mutates its inputs, so a caller can hold a fixture across calls.

Definitions (they apply to any fixture of the disclosed shape)
--------------------------------------------------------------
* Training comparisons have ``ts < split_at``; held-out comparisons have
  ``ts >= split_at`` (a comparison exactly at ``split_at`` is held-out).
  ``ts`` and ``split_at`` are ISO-8601 strings compared lexicographically.
* A case *catches* a comparison iff ``reference[case_id] == "passed"`` and
  ``candidate[case_id] == "failed"``. Missing entries and any other values
  never catch; only ids present in ``cases`` are considered.
* A *regression comparison* is a comparison caught by at least one case.
  Regression counts count comparisons, not case failures.
* *Selection* for a budget ``max_cases`` with the fixture's ``pinned_ids``:
  start from the pins in the order given, de-duplicated (kept even when they
  catch nothing or are not cases); while fewer than ``max_cases`` are
  selected, add the unselected case with the highest gain in *training*
  regression comparisons no already-selected case catches, breaking ties by
  smallest case id; stop when the best gain is 0 (the budget is never
  padded). Held-out data never influences selection, and ``required_tags``
  never adds cases -- it only affects feasibility. ``selected_ids`` is the
  selection sorted lexicographically.
* A selection is *feasible* for a budget iff ``len(pinned_ids) <= budget``,
  every pinned id is in ``cases``, and every tag in ``required_tags`` appears
  in the tags of at least one selected case present in ``cases``.
"""

from __future__ import annotations

import copy
import json
from typing import Any

#: Substrings that must never appear in the fixture or an export of it: this
#: workflow runs against a local deterministic fixture, never a live provider.
FORBIDDEN_SUBSTRINGS = (
    "http://",
    "https://",
    "api_key",
    "authorization",
    "password",
    "secret",
    "token",
)

#: The versioned export format written by :func:`export_optimizer_selection`
#: and read back by :func:`reopen_optimizer_export`.
EXPORT_KIND = "nimbus-optimizer-workflow-export"
EXPORT_VERSION = 1

_SPLIT_AT = "2026-12-05T00:00:00+00:00"

#: (id, tags) in case order. Every case costs 1.0 USD and runs 10 s.
_CASES = (
    ("alpha", ("core",)),
    ("beta", ("core",)),
    ("flaky", ()),
    ("protected", ("critical",)),
    ("holdout-unique", ()),
)

#: (id, ts, candidate failures) in comparison order. In every comparison the
#: reference maps each case id to "passed"; the candidate maps each case id
#: to "passed" except the listed failures, which map to "failed".
_COMPARISONS = (
    ("train-1", "2026-12-01T00:00:00+00:00", ("alpha", "beta")),
    ("train-2", "2026-12-02T00:00:00+00:00", ("flaky",)),
    ("train-3", "2026-12-03T00:00:00+00:00", ()),
    ("hold-1", "2026-12-10T00:00:00+00:00", ("holdout-unique",)),
)

#: Only ``train-1`` carries repeats; the other comparisons omit the key.
_REPEATS = {"flaky": {"reference": ["passed", "passed"], "candidate": ["passed", "failed"]}}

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
    """Build the disclosed deterministic fixture.

    Repeated calls return equal dicts built from fresh objects, so mutating a
    returned fixture never affects later calls.
    """
    case_ids = [case_id for case_id, _ in _CASES]
    cases = [
        {"id": case_id, "tags": list(tags), "cost_usd": 1.0, "runtime_s": 10}
        for case_id, tags in _CASES
    ]
    comparisons = []
    for comparison_id, ts, failures in _COMPARISONS:
        comparison: dict[str, Any] = {
            "id": comparison_id,
            "ts": ts,
            "reference": {case_id: "passed" for case_id in case_ids},
            "candidate": {
                case_id: ("failed" if case_id in failures else "passed") for case_id in case_ids
            },
        }
        if comparison_id == "train-1":
            comparison["repeats"] = copy.deepcopy(_REPEATS)
        comparisons.append(comparison)
    return {
        "cases": cases,
        "comparisons": comparisons,
        "split_at": _SPLIT_AT,
        "constraints": copy.deepcopy(_CONSTRAINTS),
        "expected": copy.deepcopy(_EXPECTED),
    }


def _catches(comparison: dict[str, Any], case_id: str) -> bool:
    """Whether ``case_id`` catches ``comparison`` (passed -> failed)."""
    reference = comparison.get("reference") or {}
    candidate = comparison.get("candidate") or {}
    return reference.get(case_id) == "passed" and candidate.get(case_id) == "failed"


def _split(comparisons: list[dict[str, Any]], split_at: Any) -> tuple[list, list]:
    """Split comparisons into (training, held-out), preserving their order."""
    split = str(split_at)
    training = [c for c in comparisons if str(c.get("ts")) < split]
    heldout = [c for c in comparisons if str(c.get("ts")) >= split]
    return training, heldout


def _regressions(comparisons: list[dict[str, Any]], case_ids: list[str]) -> list[dict[str, Any]]:
    """The regression comparisons (caught by >=1 case), in comparison order."""
    return [c for c in comparisons if any(_catches(c, case_id) for case_id in case_ids)]


def _selection(
    cases: list[dict[str, Any]],
    training: list[dict[str, Any]],
    max_cases: Any,
    pinned_ids: list[str],
) -> list[str]:
    """Greedy budgeted selection over training regressions, sorted lexicographically."""
    case_ids = [c["id"] for c in cases]
    selected = list(dict.fromkeys(pinned_ids))
    caught = {case_id: {c["id"] for c in training if _catches(c, case_id)} for case_id in case_ids}
    budget = max_cases if max_cases is not None else len(case_ids) + len(selected)
    while len(selected) < budget:
        covered: set[str] = set()
        for selected_id in selected:
            covered |= caught.get(selected_id, set())
        gains = [
            (len(caught[case_id] - covered), case_id)
            for case_id in case_ids
            if case_id not in selected and caught[case_id] - covered
        ]
        if not gains:
            break
        gains.sort(key=lambda gain: (-gain[0], gain[1]))
        selected.append(gains[0][1])
    return sorted(selected)


def _feasible(
    cases: list[dict[str, Any]],
    selected: list[str],
    pinned_ids: list[str],
    required_tags: list[str],
    max_cases: Any,
) -> bool:
    """Whether ``selected`` is a feasible selection for the budget."""
    pins = list(dict.fromkeys(pinned_ids))
    if max_cases is not None and len(pins) > max_cases:
        return False
    case_ids = {c["id"] for c in cases}
    if any(pin not in case_ids for pin in pins):
        return False
    tags_of = {c["id"]: set(c.get("tags") or []) for c in cases}
    covered: set[str] = set()
    for selected_id in selected:
        if selected_id in case_ids:
            covered |= tags_of[selected_id]
    return all(tag in covered for tag in required_tags)


def _totals(
    cases: list[dict[str, Any]],
    comparisons: list[dict[str, Any]],
    split_at: Any,
    constraints: dict[str, Any],
) -> dict[str, Any]:
    """Recompute the workflow totals from the fixture data (never copied)."""
    case_ids = [c["id"] for c in cases]
    training, heldout = _split(comparisons, split_at)
    training_regressions = _regressions(training, case_ids)
    heldout_regressions = _regressions(heldout, case_ids)
    selected = _selection(
        cases, training, constraints.get("max_cases"), constraints.get("pinned_ids") or []
    )
    detected = [c for c in heldout_regressions if any(_catches(c, s) for s in selected)]
    return {
        "selected_ids": selected,
        "training_regressions": len(training_regressions),
        "heldout_regressions": len(heldout_regressions),
        "heldout_detected": len(detected),
        "heldout_missed": len(heldout_regressions) - len(detected),
        "full_suite_cases": len(cases),
    }


def export_optimizer_selection(fixture: dict[str, Any] | None = None) -> dict[str, Any]:
    """Export the current selection as a versioned, JSON-able download dict."""
    fixture = build_optimizer_fixture() if fixture is None else fixture
    constraints = fixture.get("constraints") or {}
    totals = _totals(
        fixture.get("cases") or [],
        fixture.get("comparisons") or [],
        fixture.get("split_at"),
        constraints,
    )
    return {
        "kind": EXPORT_KIND,
        "version": EXPORT_VERSION,
        "selected_ids": list(totals["selected_ids"]),
        "constraints": copy.deepcopy(constraints),
        "split_at": fixture.get("split_at"),
        "totals": totals,
    }


def reopen_optimizer_export(export: Any, fixture: dict[str, Any] | None = None) -> dict[str, Any]:
    """Reopen a downloaded export against a fixture and report drift.

    Raises :class:`ValueError` for malformed exports: not a dict, wrong
    ``kind``, wrong ``version``, or ``selected_ids`` missing / not a list of
    strings. Inputs are never mutated.
    """
    if not isinstance(export, dict):
        raise ValueError("malformed export: expected a dict")
    if export.get("kind") != EXPORT_KIND:
        raise ValueError(f"malformed export: kind must be {EXPORT_KIND!r}")
    if export.get("version") != EXPORT_VERSION:
        raise ValueError(f"malformed export: version must be {EXPORT_VERSION}")
    selected_ids = export.get("selected_ids")
    if not isinstance(selected_ids, list) or not all(
        isinstance(case_id, str) for case_id in selected_ids
    ):
        raise ValueError("malformed export: selected_ids must be a list of strings")

    fixture = build_optimizer_fixture() if fixture is None else fixture
    cases = fixture.get("cases") or []
    constraints = fixture.get("constraints") or {}
    training, _ = _split(fixture.get("comparisons") or [], fixture.get("split_at"))
    refreshed = _selection(
        cases, training, constraints.get("max_cases"), constraints.get("pinned_ids") or []
    )

    selected = list(selected_ids)
    case_ids = {c["id"] for c in cases}
    missing = sorted(case_id for case_id in selected if case_id not in case_ids)
    tags_of = {c["id"]: set(c.get("tags") or []) for c in cases}
    covered: set[str] = set()
    for case_id in selected:
        if case_id in case_ids:
            covered |= tags_of[case_id]
    required = (export.get("constraints") or {}).get("required_tags") or []
    lost = sorted(tag for tag in required if tag not in covered)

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
        "selected_ids": selected,
        "refreshed_selected_ids": refreshed,
        "missing_case_ids": missing,
        "lost_required_tags": lost,
    }


def verify_optimizer_workflow(fixture: dict[str, Any] | None = None) -> dict[str, Any]:
    """Verify the full optimizer workflow against a fixture (the built one by default).

    Recomputes every number from the fixture data by the module definitions --
    nothing is copied from the fixture's ``expected`` -- and returns a
    JSON-serializable dict. The input fixture is never mutated.
    """
    fixture = build_optimizer_fixture() if fixture is None else fixture
    cases = fixture.get("cases") or []
    comparisons = fixture.get("comparisons") or []
    split_at = fixture.get("split_at")
    constraints = fixture.get("constraints") or {}
    expected = fixture.get("expected")

    case_ids = [c["id"] for c in cases]
    training, heldout = _split(comparisons, split_at)
    training_regressions = _regressions(training, case_ids)
    heldout_regressions = _regressions(heldout, case_ids)
    max_cases = constraints.get("max_cases")
    pinned = constraints.get("pinned_ids") or []
    required = constraints.get("required_tags") or []
    selected = _selection(cases, training, max_cases, pinned)
    totals = _totals(cases, comparisons, split_at, constraints)

    serialized = json.dumps(fixture, default=str).lower()
    checks = {
        "totals_match_expected": totals == expected,
        "redundant_pair_present": any(
            sum(1 for case_id in case_ids if _catches(c, case_id)) >= 2 for c in training
        ),
        "flaky_present": any(
            len(set(entry.get("reference") or [])) > 1 or len(set(entry.get("candidate") or [])) > 1
            for c in comparisons
            for entry in (c.get("repeats") or {}).values()
        ),
        "protected_tag_present": any(
            "critical" in (c.get("tags") or []) and c["id"] in pinned for c in cases
        ),
        "holdout_unique_present": any(
            any(_catches(c, case_id) for c in heldout)
            and not any(_catches(c, case_id) for c in training)
            for case_id in case_ids
        ),
        "constraints_feasible": _feasible(cases, selected, pinned, required, max_cases),
        "no_live_providers": not any(s in serialized for s in FORBIDDEN_SUBSTRINGS),
    }

    curve = []
    for budget in range(0, len(cases) + 1):
        point_selected = _selection(cases, training, budget, pinned)
        training_detected = sum(
            1 for c in training_regressions if any(_catches(c, s) for s in point_selected)
        )
        heldout_detected = sum(
            1 for c in heldout_regressions if any(_catches(c, s) for s in point_selected)
        )
        curve.append(
            {
                "max_cases": budget,
                "selected_ids": point_selected,
                "feasible": _feasible(cases, point_selected, pinned, required, budget),
                "training_detected": training_detected,
                "training_total": len(training_regressions),
                "heldout_detected": heldout_detected,
                "heldout_missed": len(heldout_regressions) - heldout_detected,
            }
        )

    missed_training = [
        c["id"] for c in training_regressions if not any(_catches(c, s) for s in selected)
    ]
    missed_heldout = [
        c["id"] for c in heldout_regressions if not any(_catches(c, s) for s in selected)
    ]
    missed_ids = set(missed_training) | set(missed_heldout)
    missed = {
        "training_regression_ids": missed_training,
        "heldout_regression_ids": missed_heldout,
        "missed_case_ids": sorted(
            {
                case_id
                for c in comparisons
                if c["id"] in missed_ids
                for case_id in case_ids
                if case_id not in selected and _catches(c, case_id)
            }
        ),
    }

    pins = list(pinned) if pinned else ([cases[0]["id"]] if cases else [])
    infeasible_example = {
        "max_cases": len(pins) - 1,
        "pinned_ids": pins,
        "required_tags": list(required),
        "feasible": False,
        "reason": "pins_exceed_max_cases",
    }
    missing_data_example = {
        "case_id": cases[0]["id"] if cases else None,
        "cost_usd": None,
        "reason": "unknown_cost",
    }

    return {
        "totals": totals,
        "expected": copy.deepcopy(expected),
        "checks": checks,
        "curve": curve,
        "missed": missed,
        "export": export_optimizer_selection(fixture),
        "infeasible_example": infeasible_example,
        "missing_data_example": missing_data_example,
    }
