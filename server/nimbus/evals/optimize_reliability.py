"""Per-case reliability, regression overlap and cost for suite optimization (#116).

Pure and JSON-able: the UI, the API and the CLI share this core (#113).

Definitions
-----------
* Outcomes are ``passed``, ``failed``, ``error``, ``judge_error``; an absent
  case is *missing*. ``failed``, ``error`` and ``judge_error`` all count as
  "not passed" in pass rates, and as a candidate failure for regressions.
* A case is *paired* in a comparison when both arms have an outcome.
* A *regression* is a paired reference pass and candidate failure of the same
  case in the same comparison. ``totals.regressions`` counts one per
  comparison however many retained cases catch it; a case is *unique* for a
  comparison when no other retained case catches it.
* Overlap between two cases uses only comparisons where both are paired;
  ``shared_denominator`` is that count.
* Unknown usage is missing, never zero.
* Restricted comparisons (another user's, when ``viewer_user`` is set) are
  excluded without leaking their id or outcomes.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from itertools import combinations
from typing import Any

OUTCOMES = frozenset({"passed", "failed", "error", "judge_error"})
SORT_KEYS = ("id", "candidate_pass_rate", "regressions_caught", "cost_mean", "evidence")
LOW_EVIDENCE_BELOW = 3

_SECRET_KEY = r"(?:api[_-]?key|authorization|password|passwd|token|secret)"
_REDACTIONS = (
    # Authorization: Bearer xxx / Basic xxx
    (
        re.compile(r"(?i)(authorization\s*[:=]\s*)(?:bearer\s+|basic\s+)?[^\s,;\"'}]+"),
        r"\1[redacted]",
    ),
    # key=value, key: value, "key": "value"
    (
        re.compile(
            r"(?i)([\"']?\b[\w-]*"
            + _SECRET_KEY
            + r"[\w-]*[\"']?\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;&}]+)"
        ),
        r"\1[redacted]",
    ),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer [redacted]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "[redacted]"),
)


def _redact(text: str) -> str:
    for pattern, repl in _REDACTIONS:
        text = pattern.sub(repl, text)
    return " ".join(text.split())


def _outcome(side: Any, case_id: str) -> str | None:
    if not isinstance(side, Mapping):
        return None
    value = side.get(case_id)
    return value if value in OUTCOMES else None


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


def _sum(values: list[float], missing: int) -> dict[str, Any]:
    total = sum(values) if values else None
    return {
        "total": total,
        "mean": total / len(values) if values else None,
        "denominator": len(values),
        "missing": missing,
    }


def summarize_case_reliability(
    comparisons: Sequence[Mapping[str, Any]],
    *,
    cases: Sequence[Mapping[str, Any]],
    sort_by: str = "id",
    descending: bool = False,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    if sort_by not in SORT_KEYS:
        raise ValueError(f"sort_by must be one of {', '.join(SORT_KEYS)}")

    exclusions: list[dict[str, Any]] = []
    kept: list[Mapping[str, Any]] = []
    for comparison in comparisons:
        owner = comparison.get("user")
        if viewer_user is not None and owner is not None and owner != viewer_user:
            exclusions.append(
                {
                    "evaluation_id": None,
                    "reason": "restricted",
                    "message": "Recorded by another user; its history is not shown.",
                }
            )
            continue
        kept.append(comparison)

    case_ids: list[str] = []
    case_meta: dict[str, Mapping[str, Any]] = {}
    for case in cases:
        cid = str(case.get("id"))
        if cid not in case_meta:
            case_ids.append(cid)
            case_meta[cid] = case

    # caught[case_id] = ordered comparison ids where it saw a regression
    caught: dict[str, list[str]] = {cid: [] for cid in case_ids}
    paired_in: dict[str, set[str]] = {cid: set() for cid in case_ids}
    catchers: dict[str, set[str]] = {}  # comparison id -> case ids catching it
    rows: dict[str, dict[str, Any]] = {}

    for cid in case_ids:
        meta = case_meta[cid]
        tags = meta.get("tags")
        rows[cid] = {
            "id": cid,
            "tags": [str(t) for t in tags] if isinstance(tags, list | tuple) else [],
            "category": meta.get("category"),
            "critical": bool(meta.get("critical", False)),
            "_ref": [0, 0],  # passed, scored
            "_cand": [0, 0],
            "_errors": 0,
            "_paired": 0,
            "_cost": [],
            "_dur": [],
            "_rep": [0, 0],
            "_patterns": {},
        }

    for index, comparison in enumerate(kept):
        comp_id = str(comparison.get("id", index))
        reference = comparison.get("reference")
        candidate = comparison.get("candidate")
        usage = comparison.get("usage") if isinstance(comparison.get("usage"), Mapping) else {}
        repeats = (
            comparison.get("repeats") if isinstance(comparison.get("repeats"), Mapping) else {}
        )
        reasons = (
            comparison.get("failure_reasons")
            if isinstance(comparison.get("failure_reasons"), Mapping)
            else {}
        )
        for cid in case_ids:
            row = rows[cid]
            ref = _outcome(reference, cid)
            cand = _outcome(candidate, cid)
            for key, value in (("_ref", ref), ("_cand", cand)):
                if value is not None:
                    row[key][1] += 1
                    row[key][0] += value == "passed"
                    row["_errors"] += value in ("error", "judge_error")
            if ref is not None and cand is not None:
                row["_paired"] += 1
                paired_in[cid].add(comp_id)
                if ref == "passed" and cand != "passed":
                    caught[cid].append(comp_id)
                    catchers.setdefault(comp_id, set()).add(cid)
            case_usage = usage.get(cid) if isinstance(usage, Mapping) else None
            if isinstance(case_usage, Mapping):
                cost = _num(case_usage.get("cost_usd"))
                dur = _num(case_usage.get("duration_s"))
            else:
                cost = dur = None
            if cost is not None:
                row["_cost"].append(cost)
            if dur is not None:
                row["_dur"].append(dur)
            rep = repeats.get(cid) if isinstance(repeats, Mapping) else None
            if isinstance(rep, Mapping):
                for arm in ("reference", "candidate"):
                    runs = [r for r in (rep.get(arm) or []) if r in OUTCOMES]
                    if len(runs) >= 2:
                        row["_rep"][1] += 1
                        row["_rep"][0] += len(set(runs)) > 1
            reason = reasons.get(cid) if isinstance(reasons, Mapping) else None
            if isinstance(reason, str) and reason.strip() and cand is not None and cand != "passed":
                pattern = _redact(reason)
                entry = row["_patterns"].setdefault(pattern, [])
                if comp_id not in entry:
                    entry.append(comp_id)

    out_cases: list[dict[str, Any]] = []
    total = len(kept)
    for cid in case_ids:
        row = rows[cid]
        ref_rate = _rate(*row["_ref"])
        cand_rate = _rate(*row["_cand"])
        diff = (
            cand_rate["rate"] - ref_rate["rate"]
            if cand_rate["rate"] is not None and ref_rate["rate"] is not None
            else None
        )
        unique = [c for c in caught[cid] if catchers[c] == {cid}]
        disagreements, observations = row["_rep"]
        patterns = sorted(
            (
                {"pattern": p, "count": len(ids), "comparison_ids": ids}
                for p, ids in row["_patterns"].items()
            ),
            key=lambda x: (-x["count"], x["pattern"]),
        )
        out_cases.append(
            {
                "id": cid,
                "tags": row["tags"],
                "category": row["category"],
                "critical": row["critical"],
                "evidence": {
                    "comparisons": total,
                    "paired": row["_paired"],
                    "reference": row["_ref"][1],
                    "candidate": row["_cand"][1],
                    "errors": row["_errors"],
                    "missing": total - row["_paired"],
                    "low_evidence": row["_paired"] < LOW_EVIDENCE_BELOW,
                },
                "pass_rate": {"reference": ref_rate, "candidate": cand_rate},
                "arm_difference": diff,
                "repeat_disagreement": {
                    "disagreements": disagreements,
                    "observations": observations,
                    "rate": disagreements / observations if observations else None,
                },
                "cost": _sum(row["_cost"], total - len(row["_cost"])),
                "duration": _sum(row["_dur"], total - len(row["_dur"])),
                "regressions": {
                    "caught": len(caught[cid]),
                    "unique": len(unique),
                    "comparison_ids": list(caught[cid]),
                    "unique_comparison_ids": unique,
                },
                "failure_patterns": patterns,
            }
        )

    overlap = []
    for left, right in combinations(case_ids, 2):
        shared = paired_in[left] & paired_in[right]
        l_set = set(caught[left]) & shared
        r_set = set(caught[right]) & shared
        both = len(l_set & r_set)
        only_l, only_r = len(l_set - r_set), len(r_set - l_set)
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

    def value(case: dict[str, Any]) -> Any:
        return {
            "id": case["id"],
            "candidate_pass_rate": case["pass_rate"]["candidate"]["rate"],
            "regressions_caught": case["regressions"]["caught"],
            "cost_mean": case["cost"]["mean"],
            "evidence": case["evidence"]["paired"],
        }[sort_by]

    # Unknown values sort last in either direction; id breaks ties.
    known = [c for c in out_cases if value(c) is not None]
    unknown = [c for c in out_cases if value(c) is None]
    known.sort(key=lambda c: c["id"])
    known.sort(key=value, reverse=descending)
    out_cases = known + unknown

    return {
        "cases": out_cases,
        "overlap": overlap,
        "exclusions": exclusions,
        "sort": {"by": sort_by, "descending": descending},
        "totals": {
            "comparisons": total,
            "excluded": len(exclusions),
            "cases": len(case_ids),
            "regressions": len(catchers),
        },
    }
