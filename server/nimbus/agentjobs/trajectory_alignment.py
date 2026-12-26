"""Align timelines and inspect where agents diverged (#125).

Comparable actions are aligned by normalized type + target with a
longest-common-subsequence pass, so each lane's original order is
preserved, unmatched events stay visible, and repeated calls match in
occurrence order. Duplicate keys make a pairing ambiguous and the row
says so. Summary-only attempts align at step level; action sequences are
never inferred from counts. Long traces get a bounded fallback instead
of an unbounded render.
"""

from __future__ import annotations

import copy
from collections import Counter
from typing import Any

from nimbus.agentjobs.trajectory_metrics import normalize_path

MAX_EVENTS = 500


def _events(side: Any) -> tuple[list[dict[str, Any]], bool]:
    if isinstance(side, list):
        return [copy.deepcopy(e) for e in side if isinstance(e, dict)], False
    if isinstance(side, dict):
        if isinstance(side.get("events"), list):
            return [copy.deepcopy(e) for e in side["events"] if isinstance(e, dict)], False
        trace = side.get("trace")
        if isinstance(trace, dict) and isinstance(trace.get("events"), list):
            return [copy.deepcopy(e) for e in trace["events"] if isinstance(e, dict)], False
        steps = [copy.deepcopy(s) for s in (side.get("steps") or []) if isinstance(s, dict)]
        summary = side.get("evidence_level") in ("step_summary", "aggregate", "identity_only")
        return steps, summary
    return [], False


def _key(event: dict[str, Any]) -> tuple[str, str]:
    kind = str(event.get("type") or event.get("action") or event.get("kind")
               or event.get("name") or "").lower()
    target = event.get("target") or event.get("path") or ""
    return kind, normalize_path(str(target)) or str(target)


def _failed(event: dict[str, Any] | None) -> bool:
    if not event:
        return False
    return bool(event.get("error")) or str(event.get("status") or "").lower() in (
        "failed", "error", "failure")


def align_timelines(left: Any, right: Any, *, max_events: int = MAX_EVENTS) -> dict[str, Any]:
    """Align two lanes. Inputs are event lists or #122 attempt dicts."""
    left_events, left_summary = _events(left)
    right_events, right_summary = _events(right)
    summary_only = left_summary or right_summary
    left_total, right_total = len(left_events), len(right_events)
    truncated = left_total > max_events or right_total > max_events
    left_events, right_events = left_events[:max_events], right_events[:max_events]
    lkeys = [_key(e) for e in left_events]
    rkeys = [_key(e) for e in right_events]
    lcounts, rcounts = Counter(lkeys), Counter(rkeys)

    # LCS dynamic program; ties prefer consuming the left lane first, which
    # keeps occurrence order for repeated calls.
    n, m = len(lkeys), len(rkeys)
    dp = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            dp[i][j] = (dp[i + 1][j + 1] + 1 if lkeys[i] == rkeys[j]
                        else max(dp[i + 1][j], dp[i][j + 1]))
    rows: list[dict[str, Any]] = []
    i = j = 0
    while i < n or j < m:
        if i < n and j < m and lkeys[i] == rkeys[j] and dp[i][j] == dp[i + 1][j + 1] + 1:
            ambiguous = lcounts[lkeys[i]] > 1 or rcounts[rkeys[j]] > 1
            rows.append({
                "left": left_events[i], "right": right_events[j], "match": "matched",
                "key": list(lkeys[i]), "ambiguous": ambiguous,
                "explanation": ("Ambiguous match: this type+target occurs more than "
                                "once, so occurrence order chose this pairing."
                                if ambiguous else
                                "Same normalized type and target on both sides.")})
            i += 1
            j += 1
        elif j < m and (i >= n or dp[i][j + 1] >= dp[i + 1][j]):
            rows.append({"left": None, "right": right_events[j], "match": "right_only",
                         "key": list(rkeys[j]), "ambiguous": False,
                         "explanation": "No comparable left event; preserved unmatched."})
            j += 1
        else:
            rows.append({"left": left_events[i], "right": None, "match": "left_only",
                         "key": list(lkeys[i]), "ambiguous": False,
                         "explanation": "No comparable right event; preserved unmatched."})
            i += 1

    first_divergence = next((idx for idx, r in enumerate(rows)
                             if r["match"] != "matched"), None)
    failures = [idx for idx, r in enumerate(rows)
                if _failed(r["left"]) or _failed(r["right"])]
    retries: list[int] = []
    for side_name in ("left", "right"):
        failed_keys: set[tuple[str, str]] = set()
        for idx, row in enumerate(rows):
            event = row[side_name]
            if not event:
                continue
            key = tuple(row["key"])
            retried = key in failed_keys or str(event.get("status") or "").lower() == "retry"
            if retried and idx not in retries:
                retries.append(idx)
            if _failed(event):
                failed_keys.add(key)
    explanation = ("Step-level summary view: only step summaries exist, so no "
                   "action sequence is inferred from counts."
                   if summary_only else
                   "Actions aligned by normalized type and target; original "
                   "order preserved in both lanes.")
    if truncated:
        explanation += (f" Bounded fallback: showing at most {max_events} events "
                        "per lane.")
    return {
        "rows": rows,
        "first_divergence_index": first_divergence,
        "jumps": {"first_divergence": first_divergence,
                  "failures": failures, "retries": sorted(retries)},
        "lanes": {
            "left": {"total": left_total,
                     "matched": sum(1 for r in rows if r["match"] == "matched")},
            "right": {"total": right_total,
                      "matched": sum(1 for r in rows if r["match"] == "matched")}},
        "summary_only": summary_only,
        "bounded": {"truncated": truncated, "limit": max_events,
                    "left_total": left_total, "right_total": right_total},
        "explanation": explanation,
    }
