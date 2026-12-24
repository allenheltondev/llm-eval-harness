"""Align two trajectory timelines and locate divergence (#125).

Events match by normalized (type, target). Both lanes keep their original
order (never re-sorted, so parallel same-timestamp events stay put). Matching
is a longest-common-subsequence over keys, so repeated calls pair in
occurrence order and unmatched events are preserved as one-sided rows.
Summary-only attempts align steps by kind; no sequence is inferred from counts.
"""

from __future__ import annotations

from typing import Any

from .trajectory_metrics import _classify, _event_path, _failed, _succeeded, normalize_path

SUMMARY_LEVELS = {"step_summary", "aggregate", "identity_only"}


def _kind_of(event: dict[str, Any]) -> str:
    if not (event.get("type") or event.get("action")) and event.get("kind"):
        return str(event["kind"]).strip().lower()
    return _classify(event) or str(event.get("kind") or "").strip().lower()


def _target_of(event: dict[str, Any]) -> str | None:
    path = _event_path(event)
    if path is not None:
        return path
    target = event.get("target")
    if isinstance(target, str) and target.strip():
        return normalize_path(target)
    return None


def _extract(side: Any) -> tuple[list[dict[str, Any]], bool]:
    """Return (events, summary_only)."""
    if isinstance(side, dict):
        level = side.get("evidence_level")
        summary = level in SUMMARY_LEVELS
        raw = side.get("steps") if summary else (side.get("events") or side.get("steps"))
        if summary and not raw:
            raw = side.get("events")
    else:
        raw, summary = side, False
    return [e for e in (raw or []) if isinstance(e, dict)], summary


def _prepare(events: list[dict[str, Any]], summary: bool) -> list[dict[str, Any]]:
    out = []
    for e in events:
        if summary:
            kind = str(e.get("kind") or e.get("type") or "").strip().lower()
            key = [kind, None]
        else:
            key = [_kind_of(e), _target_of(e)]
        out.append({"event": e, "key": key})
    return out


def _lcs_pairs(a: list[list], b: list[list]) -> list[tuple[int, int]]:
    n, m = len(a), len(b)
    t = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            t[i][j] = t[i + 1][j + 1] + 1 if a[i] == b[j] else max(t[i + 1][j], t[i][j + 1])
    pairs, i, j = [], 0, 0
    while i < n and j < m:
        if a[i] == b[j]:
            pairs.append((i, j))
            i += 1
            j += 1
        elif t[i + 1][j] >= t[i][j + 1]:
            i += 1
        else:
            j += 1
    return pairs


def _flags(items: list[dict[str, Any]]) -> tuple[set[int], set[int]]:
    """Indices (lane positions) of failures and retries."""
    failures, retries, failed_keys = set(), set(), set()
    for idx, item in enumerate(items):
        e, key = item["event"], tuple(item["key"])
        if _failed(e):
            failures.add(idx)
            failed_keys.add(key)
        elif str(e.get("status") or "").lower() == "retry" or (
                key in failed_keys and _succeeded(e)):
            retries.add(idx)
    return failures, retries


def align_timelines(left: Any, right: Any, *, max_events: int = 500) -> dict[str, Any]:
    l_events, l_sum = _extract(left)
    r_events, r_sum = _extract(right)
    summary_only = l_sum or r_sum
    l_total, r_total = len(l_events), len(r_events)
    limit = max(0, int(max_events))
    truncated = l_total > limit or r_total > limit
    lp = _prepare(l_events[:limit], summary_only)
    rp = _prepare(r_events[:limit], summary_only)

    pairs = _lcs_pairs([x["key"] for x in lp], [x["key"] for x in rp])
    l_count: dict[tuple, int] = {}
    r_count: dict[tuple, int] = {}
    for x in lp:
        l_count[tuple(x["key"])] = l_count.get(tuple(x["key"]), 0) + 1
    for x in rp:
        r_count[tuple(x["key"])] = r_count.get(tuple(x["key"]), 0) + 1

    rows: list[dict[str, Any]] = []
    l_row: dict[int, int] = {}
    r_row: dict[int, int] = {}

    def add(li: int | None, ri: int | None) -> None:
        item = lp[li] if li is not None else rp[ri]
        key = item["key"]
        if li is not None and ri is not None:
            match = "matched"
            k = tuple(key)
            ambiguous = l_count[k] > 1 or r_count[k] > 1
            expl = (f"Matched on {key[0]} {key[1]}." if key[1] else f"Matched on {key[0]}.")
            if ambiguous:
                expl += (f" Ambiguous: this key occurs {l_count[k]}x on the left and "
                         f"{r_count[k]}x on the right; repeats pair in occurrence order.")
        else:
            match = "left_only" if li is not None else "right_only"
            ambiguous = False
            expl = f"No comparable {key[0]} action on the {'right' if li is not None else 'left'}."
        if li is not None:
            l_row[li] = len(rows)
        if ri is not None:
            r_row[ri] = len(rows)
        rows.append({
            "left": lp[li]["event"] if li is not None else None,
            "right": rp[ri]["event"] if ri is not None else None,
            "match": match, "key": key, "ambiguous": ambiguous, "explanation": expl,
        })

    i = j = 0
    for pi, pj in pairs + [(len(lp), len(rp))]:
        while i < pi:
            add(i, None)
            i += 1
        while j < pj:
            add(None, j)
            j += 1
        if pi < len(lp):
            add(pi, pj)
            i, j = pi + 1, pj + 1

    first = next((n for n, r in enumerate(rows) if r["match"] != "matched"), None)
    lf, lr = _flags(lp)
    rf, rr = _flags(rp)
    failures = sorted({l_row[x] for x in lf} | {r_row[x] for x in rf})
    retries = sorted({l_row[x] for x in lr} | {r_row[x] for x in rr})

    matched = len(pairs)
    parts = []
    if summary_only:
        parts.append("Summary-only evidence: steps are aligned by kind; no action sequence "
                     "is inferred from counts.")
    if not rows:
        parts.append("Both lanes are empty.")
    elif first is None:
        parts.append("Lanes match event for event.")
    else:
        parts.append(f"First divergence at row {first}; {matched} of "
                     f"{max(len(lp), len(rp))} events matched.")
    if truncated:
        parts.append(f"Long trace: each lane is limited to {limit} events "
                     f"(left {l_total}, right {r_total}).")
    return {
        "rows": rows,
        "first_divergence_index": first,
        "jumps": {"first_divergence": [] if first is None else [first],
                  "failures": failures, "retries": retries},
        "lanes": {"left": {"total": l_total, "matched": matched},
                  "right": {"total": r_total, "matched": matched}},
        "summary_only": summary_only,
        "bounded": {"truncated": truncated, "limit": limit,
                    "left_total": l_total, "right_total": r_total},
        "explanation": " ".join(parts),
    }
