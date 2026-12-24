"""Align two trajectories into comparable rows (#125).

Events match by normalized type + target (paths normalized as in #124).
Original order is preserved on both lanes; events are never re-sorted, so
parallel same-timestamp events keep their recorded order. Unmatched events
are kept. Repeated calls match in occurrence order. Summary-only attempts
align steps by kind and never infer an action sequence from counts.
"""

from __future__ import annotations

import copy
from typing import Any

from nimbus.agentjobs.trajectory_metrics import (
    _classify, _event_path, _failed, _succeeded, normalize_path)

SUMMARY_LEVELS = {"step_summary", "aggregate", "identity_only"}
DEFAULT_MAX_EVENTS = 500


def _events_of(side: Any) -> tuple[list[dict[str, Any]], bool]:
    """Return (events, summary_only) for an event list or an attempt dict."""
    if isinstance(side, dict):
        raw = side.get("events")
        if not isinstance(raw, list):
            raw = side.get("steps")
        events = [e for e in (raw or []) if isinstance(e, dict)]
        return events, str(side.get("evidence_level") or "") in SUMMARY_LEVELS
    if isinstance(side, (list, tuple)):
        return [e for e in side if isinstance(e, dict)], False
    return [], False


def _key(event: dict[str, Any], summary: bool) -> tuple[str, str]:
    if summary:
        return (str(event.get("kind") or event.get("type") or "").lower(), "")
    etype = event.get("type") or event.get("action") or event.get("kind") or event.get("name")
    kind = _classify({**event, "type": etype}) or ""
    target = _event_path(event)
    if target is None:
        raw = event.get("target")
        target = normalize_path(raw) if isinstance(raw, str) else None
    return (kind, target or "")


def _lcs_pairs(a: list[Any], b: list[Any]) -> list[tuple[int, int]]:
    n, m = len(a), len(b)
    table = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            table[i][j] = (table[i + 1][j + 1] + 1 if a[i] == b[j]
                           else max(table[i + 1][j], table[i][j + 1]))
    pairs, i, j = [], 0, 0
    while i < n and j < m:
        if a[i] == b[j]:
            pairs.append((i, j))
            i += 1
            j += 1
        elif table[i + 1][j] >= table[i][j + 1]:
            i += 1
        else:
            j += 1
    return pairs


def _occurrences(keys: list[tuple[str, str]]) -> list[tuple[tuple[str, str], int]]:
    seen: dict[tuple[str, str], int] = {}
    out = []
    for key in keys:
        seen[key] = seen.get(key, 0) + 1
        out.append((key, seen[key]))
    return out


def _retry_flags(events: list[dict[str, Any]], keys: list[tuple[str, str]]) -> list[bool]:
    failed: set[tuple[str, str]] = set()
    flags = []
    for event, key in zip(events, keys):
        status = str(event.get("status") or "").lower()
        retry = status == "retry" or (key in failed and _succeeded(event))
        flags.append(retry)
        if _failed(event):
            failed.add(key)
    return flags


def align_timelines(left: Any, right: Any, *, max_events: int = DEFAULT_MAX_EVENTS) -> dict[str, Any]:
    left_all, left_sum = _events_of(left)
    right_all, right_sum = _events_of(right)
    summary_only = left_sum or right_sum
    limit = max(0, int(max_events))
    lt, rt = len(left_all), len(right_all)
    lev = copy.deepcopy(left_all[:limit])
    rev = copy.deepcopy(right_all[:limit])
    truncated = lt > limit or rt > limit

    lkeys = [_key(e, summary_only) for e in lev]
    rkeys = [_key(e, summary_only) for e in rev]
    lcount: dict[tuple[str, str], int] = {}
    rcount: dict[tuple[str, str], int] = {}
    for k in lkeys:
        lcount[k] = lcount.get(k, 0) + 1
    for k in rkeys:
        rcount[k] = rcount.get(k, 0) + 1
    lretry = _retry_flags(lev, lkeys)
    rretry = _retry_flags(rev, rkeys)

    pairs = _lcs_pairs(_occurrences(lkeys), _occurrences(rkeys))
    rows: list[dict[str, Any]] = []
    failures: list[int] = []
    retries: list[int] = []

    def add(li: int | None, ri: int | None) -> None:
        idx = len(rows)
        key = list(lkeys[li] if li is not None else rkeys[ri])
        if li is not None and ri is not None:
            match = "matched"
            k = tuple(key)
            ambiguous = lcount[k] > 1 or rcount[k] > 1
            if ambiguous:
                why = (f"Ambiguous: {key[0]} on {key[1] or 'no target'} occurs "
                       f"{lcount[k]}x on the left and {rcount[k]}x on the right; "
                       "paired by occurrence order.")
            else:
                why = "Same action type and target."
        else:
            match = "left_only" if li is not None else "right_only"
            ambiguous = False
            why = f"Only in the {'left' if li is not None else 'right'} lane."
        rows.append({"left": lev[li] if li is not None else None,
                     "right": rev[ri] if ri is not None else None,
                     "match": match, "key": key, "ambiguous": ambiguous,
                     "explanation": why, "index": idx})
        fails = (li is not None and _failed(lev[li])) or (ri is not None and _failed(rev[ri]))
        if fails:
            failures.append(idx)
        if (li is not None and lretry[li]) or (ri is not None and rretry[ri]):
            retries.append(idx)

    li = ri = 0
    for pl, pr in pairs + [(len(lev), len(rev))]:
        while li < pl:
            add(li, None)
            li += 1
        while ri < pr:
            add(None, ri)
            ri += 1
        if pl < len(lev):
            add(pl, pr)
            li, ri = pl + 1, pr + 1

    first = next((r["index"] for r in rows if r["match"] != "matched"), None)
    matched = sum(1 for r in rows if r["match"] == "matched")
    if summary_only:
        explanation = ("Only step summaries are available; steps are aligned by kind. "
                       "No action sequence is inferred from counts.")
    elif not rows:
        explanation = "Both lanes are empty."
    elif first is None:
        explanation = "All events matched in order."
    else:
        explanation = f"Lanes first diverge at row {first}."
    if truncated:
        explanation += f" Each lane was limited to {limit} events."
    return {
        "rows": rows,
        "first_divergence_index": first,
        "jumps": {"first_divergence": first, "failures": failures, "retries": retries},
        "lanes": {"left": {"total": lt, "matched": matched},
                  "right": {"total": rt, "matched": matched}},
        "summary_only": summary_only,
        "bounded": {"truncated": truncated, "limit": limit,
                    "left_total": lt, "right_total": rt},
        "explanation": explanation,
    }
