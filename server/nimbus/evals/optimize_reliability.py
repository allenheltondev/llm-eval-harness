"""Per-case reliability, overlap and cost for suite optimization (#116).

Pure and JSON-able: no reads, no model calls. The UI, API and CLI share this
core (#113).

Definitions
-----------
* A *regression* is a comparison where the case's reference outcome is
  ``passed`` and its candidate outcome is ``failed``. ``error`` and
  ``judge_error`` are not failures here: nothing was scored, so they are
  counted as ``errors`` evidence instead.
* A pass-rate denominator is the scored observations (``passed`` + ``failed``).
* A regression is *caught* by a case when that case shows it; it is *unique*
  to a case when no other retained case (a case listed in ``cases``) shows it
  in the same comparison. ``totals.regressions`` counts one per comparison, no
  matter how many cases catch it.
* Overlap between two cases uses only comparisons where both cases have a
  paired (reference and candidate) observation, and reports that denominator.
* Unknown usage is ``missing``, never zero cost.
* Comparisons from another user are excluded with no id or outcome leaked.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from nimbus.errors import AppError

SORT_KEYS = ("id", "candidate_pass_rate", "regressions_caught", "cost_mean", "evidence")
LOW_EVIDENCE_PAIRED = 3
_OUTCOMES = frozenset({"passed", "failed", "error", "judge_error"})
_ERRORS = frozenset({"error", "judge_error"})

_SECRET_KEYS = r"(?:api[_-]?key|authorization|password|passwd|secret|token|access[_-]?key)"
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+")
_KEYED = re.compile(
    rf"(?i)(\"?[\w-]*{_SECRET_KEYS}[\w-]*\"?\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;&\"']+)"
)
_PREFIXED = re.compile(r"\b(?:sk|pk|ghp|xox[a-z]?|AKIA)[-_A-Za-z0-9]{12,}")


class OptimizeReliabilityError(AppError):
    status_code = 400
    code = "optimize_reliability_failed"


def redact(text: Any) -> str:
    """Remove secret values from free text, keeping the surrounding message."""
    out = str(text)
    out = _BEARER.sub(lambda m: f"{m.group(1)} [redacted]", out)
    out = _KEYED.sub(lambda m: f"{m.group(1)}[redacted]", out)
    return _PREFIXED.sub("[redacted]", out)


def _outcome(value: Any) -> str | None:
    return value if isinstance(value, str) and value in _OUTCOMES else None


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if value == value and value >= 0 else None


def _rate(passed: int, denominator: int) -> dict[str, Any]:
    return {
        "passed": passed,
        "denominator": denominator,
        "rate": passed / denominator if denominator else None,
    }


def _stat(values: list[float], missing: int) -> dict[str, Any]:
    total = sum(values) if values else None
    return {
        "total": total,
        "mean": total / len(values) if values else None,
        "denominator": len(values),
        "missing": missing,
    }


def _side(comparison: Mapping[str, Any], arm: str, case_id: str) -> str | None:
    arm_map = comparison.get(arm)
    return _outcome(arm_map.get(case_id)) if isinstance(arm_map, Mapping) else None


def summarize_case_reliability(
    comparisons: Iterable[Mapping[str, Any]],
    *,
    cases: Sequence[Mapping[str, Any]],
    sort_by: str = "id",
    descending: bool = False,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    if sort_by not in SORT_KEYS:
        raise OptimizeReliabilityError(f"sort_by must be one of {', '.join(SORT_KEYS)}")

    retained: list[Mapping[str, Any]] = []
    exclusions: list[dict[str, Any]] = []
    for comparison in comparisons:
        owner = comparison.get("user")
        if viewer_user is not None and owner is not None and owner != viewer_user:
            exclusions.append({"reason": "restricted", "evaluation_id": None})
        else:
            retained.append(comparison)

    case_defs: dict[str, Mapping[str, Any]] = {}
    for case in cases:
        case_defs.setdefault(str(case["id"]), case)
    case_ids = list(case_defs)

    # comparison id -> retained cases that catch a regression in it
    catchers: dict[str, set[str]] = defaultdict(set)
    paired_regressed: dict[str, set[str]] = {cid: set() for cid in case_ids}
    paired_in: dict[str, set[str]] = {cid: set() for cid in case_ids}
    ids: dict[int, str] = {}
    for index, comparison in enumerate(retained):
        key = str(comparison.get("id", f"#{index}"))
        ids[index] = key
        for cid in case_ids:
            ref, cand = _side(comparison, "reference", cid), _side(comparison, "candidate", cid)
            if ref is None or cand is None:
                continue
            paired_in[cid].add(key)
            if ref == "passed" and cand == "failed":
                paired_regressed[cid].add(key)
                catchers[key].add(cid)

    rows: list[dict[str, Any]] = []
    for cid in case_ids:
        case = case_defs[cid]
        ev = {
            "comparisons": 0,
            "paired": 0,
            "reference": 0,
            "candidate": 0,
            "errors": 0,
            "missing": 0,
        }
        passed = {"reference": 0, "candidate": 0}
        scored = {"reference": 0, "candidate": 0}
        disagreements = observations = 0
        costs: list[float] = []
        durations: list[float] = []
        cost_missing = duration_missing = 0
        reasons: dict[str, dict[str, Any]] = {}

        for index, comparison in enumerate(retained):
            key = ids[index]
            ref, cand = _side(comparison, "reference", cid), _side(comparison, "candidate", cid)
            if ref is None and cand is None:
                ev["missing"] += 1
                continue
            ev["comparisons"] += 1
            for arm, out in (("reference", ref), ("candidate", cand)):
                if out is None:
                    continue
                ev[arm] += 1
                if out in _ERRORS:
                    ev["errors"] += 1
                else:
                    scored[arm] += 1
                    passed[arm] += out == "passed"
            if ref is not None and cand is not None:
                ev["paired"] += 1

            usage_map = comparison.get("usage")
            usage = usage_map.get(cid) if isinstance(usage_map, Mapping) else None
            usage = usage if isinstance(usage, Mapping) else {}
            cost, duration = _num(usage.get("cost_usd")), _num(usage.get("duration_s"))
            if cost is None:
                cost_missing += 1
            else:
                costs.append(cost)
            if duration is None:
                duration_missing += 1
            else:
                durations.append(duration)

            repeats_map = comparison.get("repeats")
            repeats = repeats_map.get(cid) if isinstance(repeats_map, Mapping) else None
            if isinstance(repeats, Mapping):
                for arm in ("reference", "candidate"):
                    runs = [
                        r for r in (repeats.get(arm) or []) if _outcome(r) in ("passed", "failed")
                    ]
                    if len(runs) >= 2:
                        observations += 1
                        disagreements += len(set(runs)) > 1

            if key in paired_regressed[cid]:
                reasons_map = comparison.get("failure_reasons")
                reason = reasons_map.get(cid) if isinstance(reasons_map, Mapping) else None
                if reason or cand == "failed":
                    pattern = redact(reason) if reason else "(no reason recorded)"
                    entry = reasons.setdefault(
                        pattern, {"pattern": pattern, "count": 0, "comparison_ids": []}
                    )
                    entry["count"] += 1
                    entry["comparison_ids"].append(key)

        caught = sorted(paired_regressed[cid])
        unique = [k for k in caught if catchers[k] == {cid}]
        ref_rate = _rate(passed["reference"], scored["reference"])
        cand_rate = _rate(passed["candidate"], scored["candidate"])
        diff = (
            cand_rate["rate"] - ref_rate["rate"]
            if cand_rate["rate"] is not None and ref_rate["rate"] is not None
            else None
        )
        rows.append(
            {
                "id": cid,
                "tags": list(
                    case.get("tags") or ([case["category"]] if case.get("category") else [])
                ),
                "category": case.get("category"),
                "critical": bool(case.get("critical", False)),
                "evidence": {**ev, "low_evidence": ev["paired"] < LOW_EVIDENCE_PAIRED},
                "pass_rate": {"reference": ref_rate, "candidate": cand_rate},
                "arm_difference": diff,
                "repeat_disagreement": {
                    "disagreements": disagreements,
                    "observations": observations,
                    "rate": disagreements / observations if observations else None,
                },
                "cost": _stat(costs, cost_missing),
                "duration": _stat(durations, duration_missing),
                "regressions": {
                    "caught": len(caught),
                    "unique": len(unique),
                    "comparison_ids": caught,
                    "unique_comparison_ids": unique,
                },
                "failure_patterns": sorted(
                    reasons.values(), key=lambda p: (-p["count"], p["pattern"])
                ),
            }
        )

    overlap: list[dict[str, Any]] = []
    for i, left in enumerate(case_ids):
        for right in case_ids[i + 1 :]:
            shared = paired_in[left] & paired_in[right]
            a, b = paired_regressed[left] & shared, paired_regressed[right] & shared
            both, only_l, only_r = len(a & b), len(a - b), len(b - a)
            union = both + only_l + only_r
            overlap.append(
                {
                    "left": left,
                    "right": right,
                    "shared_denominator": len(shared),
                    "both_caught": both,
                    "only_left": only_l,
                    "only_right": only_r,
                    "jaccard": both / union if union else None,
                }
            )

    def sort_value(row: dict[str, Any]) -> Any:
        return {
            "id": row["id"],
            "candidate_pass_rate": row["pass_rate"]["candidate"]["rate"],
            "regressions_caught": row["regressions"]["caught"],
            "cost_mean": row["cost"]["mean"],
            "evidence": row["evidence"]["paired"],
        }[sort_by]

    known = [r for r in rows if sort_value(r) is not None]
    unknown = [r for r in rows if sort_value(r) is None]
    known.sort(key=lambda r: (sort_value(r), r["id"]), reverse=descending)
    if descending and sort_by != "id":
        # ties keep id ascending
        known.sort(key=lambda r: r["id"])
        known.sort(key=sort_value, reverse=True)
    rows = known + sorted(unknown, key=lambda r: r["id"])

    return {
        "cases": rows,
        "overlap": overlap,
        "exclusions": exclusions,
        "sort": {"by": sort_by, "descending": descending},
        "totals": {
            "comparisons": len(retained),
            "excluded": len(exclusions),
            "regressions": len(catchers),
            "cases": len(rows),
        },
    }
