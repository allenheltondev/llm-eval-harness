"""Align two attempt timelines and show where they diverged (#125).

Two lanes of events -- a detailed event list, or a #122 attempt dict
(``steps``/``events`` plus ``evidence_level``) -- are aligned into rows by
normalized type+target: the type is lowercased and trimmed, the target gets
the #124 path normalization (:func:`nimbus.agentjobs.trajectory_metrics.
normalize_path`), and the same target under a different type never matches.

Ordering is evidence here, so it is preserved exactly: lanes are never
re-sorted (parallel same-timestamp events keep their recorded order), and
repeated calls pair in occurrence order -- the first left occurrence of a key
with the first right occurrence, and so on. A key that occurs more than once
on either side marks its matched rows ``ambiguous``: occurrence order is an
assumption, and the row says so. Events with no counterpart are preserved as
``left_only``/``right_only`` rows, never dropped.

Summary-only attempts (``evidence_level`` of ``step_summary``, ``aggregate``
or ``identity_only``) align their steps by kind and set ``summary_only``;
the explanation states that no action sequence is inferred from counts.
Lanes longer than ``max_events`` are truncated per lane, with the true totals
reported in ``bounded``. Inputs are never mutated.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from typing import Any

from nimbus.agentjobs.trajectory_metrics import normalize_path

#: Evidence levels that record summaries, not a detailed event sequence (#122).
SUMMARY_EVIDENCE_LEVELS = frozenset({"step_summary", "aggregate", "identity_only"})

#: Default per-lane bound on aligned events.
MAX_EVENTS = 500

_FAILED_STATUSES = frozenset({"failed", "error", "failure"})
_SUCCEEDED_STATUSES = frozenset({"success", "completed", "passed", "ok", "succeeded"})
_UNFINISHED_STATUSES = frozenset({"pending", "running", "unknown"})


def _event_type(event: Mapping[str, Any]) -> str | None:
    """The event's type, normalized: ``type``/``action``/``name``/``kind``.

    ``name`` precedes ``kind`` because a #122 native-run step records
    ``kind="tool_call"`` for every call and carries the real tool name in
    ``name``; a step summary carries only ``kind``.
    """
    for field in ("type", "action", "name", "kind"):
        value = event.get(field)
        if value is not None and str(value).strip():
            return str(value).strip().lower()
    return None


def _event_target(event: Mapping[str, Any]) -> str | None:
    """The event's target, path-normalized as #124: ``target``/``path`` first,
    then the same keys inside a recorded ``input`` (where native calls keep
    the file they were handed)."""
    for field in ("target", "path", "file", "file_path"):
        value = event.get(field)
        if value is not None and str(value).strip():
            return normalize_path(str(value))
    raw_input = event.get("input")
    if isinstance(raw_input, Mapping):
        for field in ("path", "file", "file_path"):
            value = raw_input.get(field)
            if value is not None and str(value).strip():
                return normalize_path(str(value))
    return None


def _match_key(event: Mapping[str, Any]) -> tuple[str | None, str | None] | None:
    """The (type, target) pair an event matches on; ``None`` when the event
    records neither, in which case it cannot be matched to anything."""
    event_type = _event_type(event)
    target = _event_target(event)
    if event_type is None and target is None:
        return None
    return (event_type, target)


def _failed(event: Mapping[str, Any]) -> bool:
    return bool(event.get("error")) or str(event.get("status") or "").lower() in _FAILED_STATUSES


def _succeeded(event: Mapping[str, Any]) -> bool:
    status = str(event.get("status") or "").lower()
    if status in _SUCCEEDED_STATUSES:
        return True
    return not _failed(event) and status not in _UNFINISHED_STATUSES


def _side_events(side: Any) -> tuple[list[Mapping[str, Any]], bool]:
    """One side as (events, summary_only): an event list directly, or an
    attempt dict's ``events``/``steps`` with its evidence level."""
    if isinstance(side, Mapping):
        evidence = str(side.get("evidence_level") or "").lower()
        summary = evidence in SUMMARY_EVIDENCE_LEVELS
        raw = side.get("events")
        if not isinstance(raw, list):
            raw = side.get("steps")
        if not isinstance(raw, list):
            raw = []
    elif isinstance(side, list):
        raw, summary = side, False
    else:
        raw, summary = [], False
    events = [event if isinstance(event, Mapping) else {} for event in raw]
    return events, summary


def _row_explanation(
    match: str,
    key: tuple[str | None, str | None] | None,
    ambiguous: bool,
    left_count: int,
    right_count: int,
) -> str:
    if key is None:
        return "The event records no type or target to match on; preserved as unmatched."
    if match == "matched":
        if ambiguous:
            return (
                f"Ambiguous match: this key occurs {left_count} time(s) on the left and "
                f"{right_count} time(s) on the right, so the pairing follows occurrence "
                "order and may not be the true correspondence."
            )
        return "Matched on normalized type and target; the key is unique on both sides."
    if match == "left_only":
        return "No event with this normalized type and target on the right lane; preserved."
    return "No event with this normalized type and target on the left lane; preserved."


def align_timelines(left: Any, right: Any, *, max_events: int = MAX_EVENTS) -> dict[str, Any]:
    """Align two event lanes into rows, with divergence, jumps and lane totals.

    Each side is an event list (``{id, type|action|kind, target|path,
    status?, error?, timestamp?}``) or a #122 attempt dict (``steps``/
    ``events``, ``evidence_level``). Matching is by normalized type+target in
    occurrence order; original order is preserved in both lanes and inputs
    are not mutated.
    """
    try:
        limit = int(max_events)
    except (TypeError, ValueError):
        limit = MAX_EVENTS
    if isinstance(max_events, bool) or limit < 1:
        limit = MAX_EVENTS

    left_events, left_summary = _side_events(left)
    right_events, right_summary = _side_events(right)
    summary_only = left_summary or right_summary

    left_total, right_total = len(left_events), len(right_events)
    left_lane, right_lane = left_events[:limit], right_events[:limit]
    truncated = left_total > limit or right_total > limit

    left_keys = [_match_key(event) for event in left_lane]
    right_keys = [_match_key(event) for event in right_lane]

    # Pair the nth left occurrence of a key with the nth right occurrence.
    left_occurrences: dict[tuple[str | None, str | None], list[int]] = defaultdict(list)
    right_occurrences: dict[tuple[str | None, str | None], list[int]] = defaultdict(list)
    for index, key in enumerate(left_keys):
        if key is not None:
            left_occurrences[key].append(index)
    for index, key in enumerate(right_keys):
        if key is not None:
            right_occurrences[key].append(index)
    pairs: list[tuple[int, int]] = []
    for key, left_indices in left_occurrences.items():
        right_indices = right_occurrences.get(key, [])
        for occurrence in range(min(len(left_indices), len(right_indices))):
            pairs.append((left_indices[occurrence], right_indices[occurrence]))

    # A pair that crosses another (left order and right order disagree) cannot
    # be honored while preserving both lanes' order; the earlier left
    # occurrence wins and the crossed events stay unmatched.
    pairs.sort()
    kept: list[tuple[int, int]] = []
    last_right = -1
    for left_index, right_index in pairs:
        if right_index > last_right:
            kept.append((left_index, right_index))
            last_right = right_index

    left_partner = {left_index: right_index for left_index, right_index in kept}
    right_partner = {right_index: left_index for left_index, right_index in kept}

    rows: list[dict[str, Any]] = []
    left_row_of: dict[int, int] = {}
    right_row_of: dict[int, int] = {}

    def emit(match: str, left_index: int | None, right_index: int | None) -> None:
        index = left_index if left_index is not None else right_index
        assert index is not None
        key = left_keys[index] if left_index is not None else right_keys[index]
        ambiguous = False
        if match == "matched" and key is not None:
            ambiguous = len(left_occurrences[key]) > 1 or len(right_occurrences[key]) > 1
        rows.append(
            {
                "left": left_lane[left_index] if left_index is not None else None,
                "right": right_lane[right_index] if right_index is not None else None,
                "match": match,
                "key": [key[0], key[1]] if key is not None else [None, None],
                "ambiguous": ambiguous,
                "explanation": _row_explanation(
                    match,
                    key,
                    ambiguous,
                    len(left_occurrences.get(key, [])) if key is not None else 0,
                    len(right_occurrences.get(key, [])) if key is not None else 0,
                ),
            }
        )
        if left_index is not None:
            left_row_of[left_index] = len(rows) - 1
        if right_index is not None:
            right_row_of[right_index] = len(rows) - 1

    i = j = 0
    while i < len(left_lane) or j < len(right_lane):
        if i < len(left_lane) and j < len(right_lane) and left_partner.get(i) == j:
            emit("matched", i, j)
            i += 1
            j += 1
        elif i < len(left_lane) and (
            j >= len(right_lane)
            or left_partner.get(i) is None
            or left_partner[i] < j
        ):
            emit("left_only", i, None)
            i += 1
        elif j < len(right_lane) and (
            i >= len(left_lane)
            or right_partner.get(j) is None
            or right_partner[j] < i
        ):
            emit("right_only", None, j)
            j += 1
        else:
            # Unreachable with non-crossing pairs; kept so the walk always
            # makes progress on any input.
            emit("left_only", i, None)
            i += 1

    first_divergence_index = next(
        (index for index, row in enumerate(rows) if row["match"] != "matched"), None
    )

    # Jumps: row indices of failures (error/failed status on either side) and
    # of retries -- the same type+target succeeding after a failure on that
    # lane, or an event whose status is "retry".
    failures: list[int] = []
    retries: list[int] = []
    for index, row in enumerate(rows):
        if any(
            _failed(event) for event in (row["left"], row["right"]) if event is not None
        ):
            failures.append(index)
    for lane, row_of in ((left_lane, left_row_of), (right_lane, right_row_of)):
        failed_keys: set[tuple[str | None, str | None]] = set()
        for index, event in enumerate(lane):
            key = _match_key(event)
            status = str(event.get("status") or "").lower()
            if status == "retry" or (
                key is not None and key in failed_keys and _succeeded(event)
            ):
                retries.append(row_of[index])
            if _failed(event) and key is not None:
                failed_keys.add(key)
    retries = sorted(set(retries))

    matched_rows = sum(1 for row in rows if row["match"] == "matched")
    ambiguous_rows = sum(1 for row in rows if row["ambiguous"])

    explanation_parts = [
        "Lanes are aligned by normalized type+target (paths normalized as in #124); "
        "original order is preserved in both lanes and events are never re-sorted. "
        "Repeated keys pair in occurrence order."
    ]
    if ambiguous_rows:
        explanation_parts.append(
            f"{ambiguous_rows} matched row(s) are ambiguous: their key occurs more than "
            "once on a side, so occurrence order is an assumption, not a verified "
            "correspondence."
        )
    if summary_only:
        explanation_parts.append(
            "One or both sides are summary-only (evidence_level step_summary, aggregate "
            "or identity_only): steps are aligned by kind, and no action sequence is "
            "inferred from counts."
        )
    if truncated:
        explanation_parts.append(
            f"Lanes were truncated to {limit} events per side (left {left_total}, right "
            f"{right_total} in total); the true totals are reported in bounded."
        )
    if first_divergence_index is None:
        explanation_parts.append(
            "Both lanes are empty." if not rows else "No divergence: every row matched."
        )
    else:
        explanation_parts.append(f"First divergence at row {first_divergence_index}.")

    return {
        "rows": rows,
        "first_divergence_index": first_divergence_index,
        "jumps": {
            "first_divergence": first_divergence_index,
            "failures": failures,
            "retries": retries,
        },
        "lanes": {
            "left": {"total": len(left_lane), "matched": matched_rows},
            "right": {"total": len(right_lane), "matched": matched_rows},
        },
        "summary_only": summary_only,
        "bounded": {
            "truncated": truncated,
            "limit": limit,
            "left_total": left_total,
            "right_total": right_total,
        },
        "explanation": " ".join(explanation_parts),
    }
