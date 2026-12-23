"""Case reliability, overlap and cost for suite optimization (#116).

Pure and JSON-able: the UI, the API and the CLI share this core (#113).

Definitions
-----------
* Outcomes are ``passed``, ``failed``, ``error`` and ``judge_error``. An absent
  case is *missing*. Pass rates use scored outcomes only (passed + failed);
  errors and missing are counted separately and never as failures.
* A *regression* is a paired comparison where the reference passed and the
  candidate failed. A case "catches" it when it sees that pair. A comparison
  counts once in ``totals.regressions`` however many cases catch it; it is
  *unique* to a case when that case is the only one that caught it.
* Overlap for a case pair uses only comparisons where both cases have a paired
  observation (the shared denominator).
* Unknown usage is missing, never zero cost.
* Comparisons from another owner than ``viewer_user`` are excluded without
  leaking their id or outcomes.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from itertools import combinations
from typing import Any

OUTCOMES = frozenset({"passed", "failed", "error", "judge_error"})
ERRORS = frozenset({"error", "judge_error"})
SORT_KEYS = ("id", "candidate_pass_rate", "regressions_caught", "cost_mean", "evidence")
LOW_EVIDENCE_PAIRS = 3
_MAX_PATTERN = 160

_SECRET_KV = re.compile(
    r"""(?ix)
    (\b(?:api[_-]?key|x-api-key|password|passwd|secret|token|access[_-]?token|authorization)\b
     ["']?\s*[:=]\s*["']?)
    (?:(?:bearer|basic)\s+)?[^\s"',;&]+
    """
)
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}")
_KEYLIKE = re.compile(r"\b(?:sk|pk|rk|ghp|gho|xox[abp])[-_][A-Za-z0-9_-]{8,}")


def redact(text: str) -> str:
    text = _SECRET_KV.sub(lambda m: m.group(1) + "[redacted]", text)
    text = _BEARER.sub(lambda m: m.group(1) + " [redacted]", text)
    return _KEYLIKE.sub("[redacted]", text)


def _pattern(text: Any) -> str | None:
    if not isinstance(text, str):
        return None
    out = " ".join(redact(text).split())
    if not out:
        return None
    return out if len(out) <= _MAX_PATTERN else out[: _MAX_PATTERN - 1] + "…"


def _outcome(arm: Any, case_id: str) -> str | None:
    if not isinstance(arm, Mapping):
        return None
    value = arm.get(case_id)
    return value if value in OUTCOMES else None


def _rate(passed: int, denominator: int) -> dict[str, Any]:
    return {
        "passed": passed,
        "denominator": denominator,
        "rate": passed / denominator if denominator else None,
    }


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value == value and value >= 0 else None


def _sum_block(values: list[float], missing: int) -> dict[str, Any]:
    total = sum(values) if values else None
    return {
        "total": total,
        "mean": total / len(values) if values else None,
        "denominator": len(values),
        "missing": missing,
    }


def summarize_case_reliability(
    comparisons: Iterable[Mapping[str, Any]],
    *,
    cases: Sequence[Mapping[str, Any]],
    sort_by: str = "id",
    descending: bool = False,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    if sort_by not in SORT_KEYS:
        raise ValueError(f"sort_by must be one of {', '.join(SORT_KEYS)}")

    included: list[Mapping[str, Any]] = []
    exclusions: list[dict[str, Any]] = []
    for comp in comparisons:
        owner = comp.get("user")
        if viewer_user is not None and owner is not None and owner != viewer_user:
            exclusions.append({"reason": "restricted", "evaluation_id": None})
        else:
            included.append(comp)

    case_defs: dict[str, Mapping[str, Any]] = {}
    for case in cases:
        case_defs.setdefault(str(case["id"]), case)

    rows: dict[str, dict[str, Any]] = {}
    caught: dict[str, set[str]] = {}
    paired_ids: dict[str, set[str]] = {}
    all_regressions: set[str] = set()

    for cid, case in case_defs.items():
        caught[cid] = set()
        paired_ids[cid] = set()
        ref_p = ref_n = cand_p = cand_n = 0
        paired = errors = missing = 0
        dis = obs = 0
        costs: list[float] = []
        durs: list[float] = []
        cost_missing = dur_missing = 0
        patterns: dict[str, dict[str, Any]] = {}

        for comp in included:
            comp_id = str(comp.get("id"))
            ref = _outcome(comp.get("reference"), cid)
            cand = _outcome(comp.get("candidate"), cid)
            if ref is None or cand is None:
                missing += 1
            if ref is not None and cand is not None:
                paired += 1
                paired_ids[cid].add(comp_id)
                if ref == "passed" and cand == "failed":
                    caught[cid].add(comp_id)
                    all_regressions.add(comp_id)
            for o in (ref, cand):
                if o in ERRORS:
                    errors += 1
            if ref is not None:
                ref_n += ref in ("passed", "failed")
                ref_p += ref == "passed"
            if cand is not None:
                cand_n += cand in ("passed", "failed")
                cand_p += cand == "passed"

            repeats = comp.get("repeats")
            rep = repeats.get(cid) if isinstance(repeats, Mapping) else None
            if isinstance(rep, Mapping):
                for arm in ("reference", "candidate"):
                    seq = [o for o in (rep.get(arm) or []) if o in OUTCOMES]
                    if len(seq) >= 2:
                        obs += 1
                        dis += len(set(seq)) > 1

            if ref is not None or cand is not None:
                usage = comp.get("usage")
                u = usage.get(cid) if isinstance(usage, Mapping) else None
                u = u if isinstance(u, Mapping) else {}
                c, d = _number(u.get("cost_usd")), _number(u.get("duration_s"))
                if c is None:
                    cost_missing += 1
                else:
                    costs.append(c)
                if d is None:
                    dur_missing += 1
                else:
                    durs.append(d)

            reasons = comp.get("failure_reasons")
            reason = reasons.get(cid) if isinstance(reasons, Mapping) else None
            pat = _pattern(reason)
            if pat is not None:
                entry = patterns.setdefault(pat, {"pattern": pat, "count": 0, "comparison_ids": []})
                entry["count"] += 1
                entry["comparison_ids"].append(comp_id)

        ref_rate, cand_rate = _rate(ref_p, ref_n), _rate(cand_p, cand_n)
        diff = (
            cand_rate["rate"] - ref_rate["rate"]
            if cand_rate["rate"] is not None and ref_rate["rate"] is not None
            else None
        )
        rows[cid] = {
            "id": cid,
            "tags": list(case.get("tags") or []),
            "category": case.get("category"),
            "critical": bool(case.get("critical", False)),
            "evidence": {
                "comparisons": len(included),
                "paired": paired,
                "reference": sum(1 for c in included if _outcome(c.get("reference"), cid)),
                "candidate": sum(1 for c in included if _outcome(c.get("candidate"), cid)),
                "errors": errors,
                "missing": missing,
                "low_evidence": paired < LOW_EVIDENCE_PAIRS,
            },
            "pass_rate": {"reference": ref_rate, "candidate": cand_rate},
            "arm_difference": diff,
            "repeat_disagreement": {
                "disagreements": dis,
                "observations": obs,
                "rate": dis / obs if obs else None,
            },
            "cost": _sum_block(costs, cost_missing),
            "duration": _sum_block(durs, dur_missing),
            "failure_patterns": sorted(
                patterns.values(), key=lambda p: (-p["count"], p["pattern"])
            ),
        }

    for cid, row in rows.items():
        others: set[str] = set()
        for other_id, other in caught.items():
            if other_id != cid:
                others |= other
        unique = sorted(caught[cid] - others)
        row["regressions"] = {
            "caught": len(caught[cid]),
            "unique": len(unique),
            "comparison_ids": sorted(caught[cid]),
            "unique_comparison_ids": unique,
        }

    overlap = []
    for left, right in combinations(sorted(case_defs), 2):
        shared = paired_ids[left] & paired_ids[right]
        a, b = caught[left] & shared, caught[right] & shared
        union = len(a | b)
        overlap.append(
            {
                "left": left,
                "right": right,
                "shared_denominator": len(shared),
                "both_caught": len(a & b),
                "only_left": len(a - b),
                "only_right": len(b - a),
                "jaccard": len(a & b) / union if union else None,
            }
        )

    def key(row: dict[str, Any]) -> Any:
        return {
            "id": row["id"],
            "candidate_pass_rate": row["pass_rate"]["candidate"]["rate"],
            "regressions_caught": row["regressions"]["caught"],
            "cost_mean": row["cost"]["mean"],
            "evidence": row["evidence"]["paired"],
        }[sort_by]

    ordered = sorted(rows.values(), key=lambda r: r["id"])
    known = sorted((r for r in ordered if key(r) is not None), key=key, reverse=descending)
    ordered = known + [r for r in ordered if key(r) is None]

    return {
        "cases": ordered,
        "overlap": overlap,
        "exclusions": exclusions,
        "sort": {"by": sort_by, "descending": descending},
        "totals": {
            "comparisons": len(included),
            "excluded": len(exclusions),
            "cases": len(rows),
            "regressions": len(all_regressions),
            "regression_comparison_ids": sorted(all_regressions),
        },
    }
