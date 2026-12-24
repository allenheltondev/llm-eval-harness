"""Align two agent trajectories into comparable rows.

Events match by normalized (type, target). Original order is preserved in both
lanes (never re-sorted by timestamp); unmatched events are kept. Summary-only
attempts align steps by kind and never infer action sequences from counts.
"""

from __future__ import annotations

from typing import Any

from nimbus.agentjobs.trajectory_metrics import _classify, _event_path, normalize_path

SUMMARY_LEVELS = {"step_summary", "aggregate", "identity_only"}
_FAIL = {"failed", "error", "failure"}


def _raw_events(side: Any) -> tuple[list[Any], bool]:
    if isinstance(side, list):
        return list(side), False
    if not isinstance(side, dict):
        return [], False
    summary = str(side.get("evidence_level") or "").lower() in SUMMARY_LEVELS
    items = side.get("events")
    if items is None or summary:
        items = side.get("steps")
    return (list(items) if isinstance(items, list) else []), summary


def _key(event: dict[str, Any], summary: bool) -> list[Any]:
    if summary:
        return [str(event.get("kind") or event.get("type") or "").lower(), None]
    etype = _classify({**event, "type": event.get("type") or event.get("action")
                       or event.get("kind")})
    target = _event_path(event)
    if target is None and event.get("target") not in (None, ""):
        raw = str(event["target"]).strip()
        target = normalize_path(raw) if ("/" in raw or "\\" in raw) and " " not in raw else raw
    return [etype, target]


def _is_failed(e: dict[str, Any]) -> bool:
    return bool(e.get("error")) or str(e.get("status") or "").lower() in _FAIL


def _prepare(side: Any, max_events: int) -> dict[str, Any]:
    raw, summary = _raw_events(side)
    events = [e for e in raw if isinstance(e, dict)]
    kept = events[:max_events]
    items = []
    seen: dict[tuple, int] = {}
    failed_keys: set[tuple] = set()
    for i, e in enumerate(kept):
        key = _key(e, summary)
        tk = tuple(key)
        occ = seen.get(tk, 0)
        seen[tk] = occ + 1
        retry = str(e.get("status") or "").lower() == "retry" or (
            tk in failed_keys and not _is_failed(e))
        if _is_failed(e):
            failed_keys.add(tk)
        items.append({"event": e, "key": key, "tk": tk, "occ": occ,
                      "failed": _is_failed(e), "retry": retry})
    return {"items": items, "summary": summary, "total": len(events), "counts": seen}


def _lcs_pairs(a: list[Any], b: list[Any]) -> list[tuple[int, int]]:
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


def align_timelines(left: Any, right: Any, *, max_events: int = 500) -> dict[str, Any]:
    max_events = max(0, int(max_events))
    L = _prepare(left, max_events)
    R = _prepare(right, max_events)
    summary_only = L["summary"] or R["summary"]
    li, ri = L["items"], R["items"]
    pairs = _lcs_pairs([(x["tk"], x["occ"]) for x in li], [(x["tk"], x["occ"]) for x in ri])

    rows: list[dict[str, Any]] = []
    li_row: dict[int, int] = {}
    ri_row: dict[int, int] = {}

    def side_row(item: dict[str, Any]) -> dict[str, Any]:
        return item["event"]

    def add_left(i: int) -> None:
        li_row[i] = len(rows)
        rows.append({"left": side_row(li[i]), "right": None, "match": "left_only",
                     "key": li[i]["key"], "ambiguous": False,
                     "explanation": "Only in the left lane; no comparable action on the right."})

    def add_right(j: int) -> None:
        ri_row[j] = len(rows)
        rows.append({"left": None, "right": side_row(ri[j]), "match": "right_only",
                     "key": ri[j]["key"], "ambiguous": False,
                     "explanation": "Only in the right lane; no comparable action on the left."})

    i = j = 0
    for pi, pj in pairs + [(len(li), len(ri))]:
        while i < pi:
            add_left(i)
            i += 1
        while j < pj:
            add_right(j)
            j += 1
        if pi < len(li):
            tk = li[pi]["tk"]
            amb = L["counts"][tk] > 1 or R["counts"].get(tk, 0) > 1
            li_row[pi] = ri_row[pj] = len(rows)
            expl = "Matched by type and target."
            if amb:
                expl = (f"Ambiguous: {li[pi]['key'][0]} on {li[pi]['key'][1]!r} occurs "
                        f"{L['counts'][tk]}x left and {R['counts'].get(tk, 0)}x right; "
                        f"paired by occurrence order (occurrence {li[pi]['occ'] + 1}).")
            rows.append({"left": side_row(li[pi]), "right": side_row(ri[pj]),
                         "match": "matched", "key": li[pi]["key"], "ambiguous": amb,
                         "explanation": expl})
            i, j = pi + 1, pj + 1

    first = next((k for k, r in enumerate(rows) if r["match"] != "matched"), None)
    failures = sorted({r for m, items in ((li_row, li), (ri_row, ri))
                       for k, r in m.items() if items[k]["failed"]})
    retries = sorted({r for m, items in ((li_row, li), (ri_row, ri))
                      for k, r in m.items() if items[k]["retry"]})

    parts = []
    if summary_only:
        parts.append("Summary-only evidence: steps are aligned by kind. No action "
                     "sequence is inferred from counts.")
    if not li and not ri:
        parts.append("Both lanes are empty.")
    elif not li or not ri:
        parts.append(f"The {'left' if not li else 'right'} lane is empty; all events are unmatched.")
    elif first is None:
        parts.append("No divergence: every event matched in order.")
    else:
        parts.append(f"First divergence at row {first}.")
    truncated = L["total"] > max_events or R["total"] > max_events
    if truncated:
        parts.append(f"Lanes truncated to {max_events} events each; totals are true counts.")
    n_amb = sum(1 for r in rows if r["ambiguous"])
    if n_amb:
        parts.append(f"{n_amb} matched row(s) are ambiguous because the action repeats.")

    def lane(x: dict[str, Any]) -> dict[str, int]:
        return {"total": x["total"], "matched": sum(1 for r in rows if r["match"] == "matched")}

    return {"rows": rows, "first_divergence_index": first,
            "jumps": {"first_divergence": first, "failures": failures, "retries": retries},
            "lanes": {"left": lane(L), "right": lane(R)},
            "summary_only": summary_only,
            "bounded": {"truncated": truncated, "limit": max_events,
                        "left_total": L["total"], "right_total": R["total"]},
            "explanation": " ".join(parts)}
