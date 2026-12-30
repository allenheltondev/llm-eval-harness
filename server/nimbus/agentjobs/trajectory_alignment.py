"""Align two event timelines into synchronized comparison lanes (#125).

Two attempts at the same task rarely recorded the same actions in the same
order, so a side-by-side diff of raw lists misleads. :func:`align_timelines`
pairs events across the two lanes by *normalized type+target* and emits one
row per pair or per unmatched event, preserving each lane's original order
(events are never re-sorted by timestamp, so parallel same-timestamp events
keep their recorded order).

Each side is either an event list (``{id, type|action|kind, target|path,
status?, error?, timestamp?}``) or a #122 attempt dict (``steps``/``events``
plus ``evidence_level``). Matching rules:

* the match key is ``[type, target]``: the type is case-folded and
  whitespace-collapsed, the target takes #124's path normalization
  (:func:`nimbus.agentjobs.trajectory_metrics.normalize_path`); the same
  target with a different type does not match, and an event with no type
  cannot be matched at all;
* repeated calls pair in occurrence order -- the k-th occurrence on the
  left with the k-th on the right -- and a matched key that occurs more
  than once on either side is flagged ``ambiguous`` with an explanation,
  because occurrence-order pairing may not be the intended one;
* unmatched and inserted events are preserved as ``left_only``/``right_only``
  rows; when occurrence-order pairs would cross (the lanes record the same
  keys in different orders), the pairs that cannot be emitted without
  re-ordering a lane stay unmatched and the row says so, while pairs that
  still align in order are matched;
* a side whose ``evidence_level`` is ``step_summary``, ``aggregate`` or
  ``identity_only`` carries no per-action detail: it aligns its steps by
  kind, the result is marked ``summary_only``, and the explanation states
  that no action sequence is inferred from counts;
* lanes longer than ``max_events`` are truncated to their first
  ``max_events`` events, with the true totals reported under ``bounded``.

Inputs are never mutated; rows reference the original event objects. The
result carries the rows, the first divergence (first non-matched row),
jump targets (first divergence, failures -- events with an error or a
failed status -- and retries -- the same type+target succeeding after a
failure on that lane, or an event whose status is ``retry``), per-lane
totals, and a human-readable explanation.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from typing import Any

from nimbus.agentjobs.trajectory_metrics import normalize_path

DEFAULT_MAX_EVENTS = 500

#: Evidence levels that carry no per-action detail (#122): a side at one of
#: these aligns its steps by kind, as a step-level view.
SUMMARY_EVIDENCE_LEVELS = frozenset({"step_summary", "aggregate", "identity_only"})

_FAILED_STATUSES = frozenset({"failed", "error", "failure"})
_SUCCEEDED_STATUSES = frozenset({"success", "completed", "passed", "ok"})
_UNDECIDED_STATUSES = frozenset({"pending", "running", "unknown"})

Key = tuple[str | None, str | None]


def _status(event: Mapping[str, Any]) -> str:
    raw = event.get("status")
    return str(raw).strip().lower() if raw is not None else ""


def _failed(event: Mapping[str, Any]) -> bool:
    # Mirrors #124's failure detection: an error payload or a failed status.
    return bool(event.get("error")) or _status(event) in _FAILED_STATUSES


def _succeeded(event: Mapping[str, Any]) -> bool:
    # Mirrors #124's success detection.
    status = _status(event)
    if status in _SUCCEEDED_STATUSES:
        return True
    return not _failed(event) and status not in _UNDECIDED_STATUSES


def _type_of(event: Any, *, by_kind: bool) -> str | None:
    if not isinstance(event, Mapping):
        return None
    if by_kind:
        # Summary-level steps align by kind (#125).
        raw = event.get("kind") or event.get("type") or event.get("action") or event.get("name")
    else:
        raw = event.get("type") or event.get("action") or event.get("name") or event.get("kind")
    if raw is None:
        return None
    text = " ".join(str(raw).split()).lower()
    return text or None


def _target_of(event: Any) -> str | None:
    if not isinstance(event, Mapping):
        return None
    for field in ("target", "path", "file", "file_path"):
        value = event.get(field)
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return normalize_path(value)
    raw_input = event.get("input")
    if isinstance(raw_input, Mapping):
        for field in ("path", "file", "file_path"):
            value = raw_input.get(field)
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            return normalize_path(value)
    return None


def _key_of(event: Any, *, by_kind: bool) -> Key:
    return _type_of(event, by_kind=by_kind), _target_of(event)


def _side_events(side: Any) -> tuple[list[Any], Any, bool]:
    """Return one side's events, its evidence level and whether it aligns by kind."""
    if isinstance(side, Mapping):
        evidence = side.get("evidence_level")
        by_kind = isinstance(evidence, str) and evidence.strip().lower() in SUMMARY_EVIDENCE_LEVELS
        raw: Any = None
        for field in ("steps", "events"):
            candidate = side.get(field)
            if isinstance(candidate, list):
                raw = candidate
                break
        if raw is None:
            trace = side.get("trace")
            if isinstance(trace, Mapping) and isinstance(trace.get("events"), list):
                raw = trace["events"]
        return (list(raw) if raw is not None else []), evidence, by_kind
    if isinstance(side, (list, tuple)):
        return list(side), None, False
    return [], None, False


def _pair_occurrences(
    left_keys: list[Key], right_keys: list[Key]
) -> tuple[list[int | None], list[int | None], dict[Key, list[int]], dict[Key, list[int]]]:
    """Pair the k-th occurrence of each key on the left with the k-th on the right."""
    left_positions: dict[Key, list[int]] = {}
    for index, key in enumerate(left_keys):
        left_positions.setdefault(key, []).append(index)
    right_positions: dict[Key, list[int]] = {}
    for index, key in enumerate(right_keys):
        right_positions.setdefault(key, []).append(index)
    left_match: list[int | None] = [None] * len(left_keys)
    right_match: list[int | None] = [None] * len(right_keys)
    for key, left_indexes in left_positions.items():
        if key[0] is None:
            continue  # no type: nothing to match on
        right_indexes = right_positions.get(key, [])
        for occurrence in range(min(len(left_indexes), len(right_indexes))):
            left_index, right_index = left_indexes[occurrence], right_indexes[occurrence]
            left_match[left_index] = right_index
            right_match[right_index] = left_index
    return left_match, right_match, left_positions, right_positions


def align_timelines(
    left: Any, right: Any, *, max_events: int = DEFAULT_MAX_EVENTS
) -> dict[str, Any]:
    """Align two event timelines into comparison rows; see the module docstring."""
    if isinstance(max_events, bool) or not isinstance(max_events, int):
        limit = DEFAULT_MAX_EVENTS
    else:
        limit = max(0, max_events)

    left_events, left_evidence, left_by_kind = _side_events(left)
    right_events, right_evidence, right_by_kind = _side_events(right)
    left_total, right_total = len(left_events), len(right_events)
    left_lane = left_events[:limit]
    right_lane = right_events[:limit]
    truncated = left_total > limit or right_total > limit
    summary_only = left_by_kind or right_by_kind

    left_keys = [_key_of(event, by_kind=left_by_kind) for event in left_lane]
    right_keys = [_key_of(event, by_kind=right_by_kind) for event in right_lane]
    left_match, right_match, left_positions, right_positions = _pair_occurrences(
        left_keys, right_keys
    )
    left_counts = Counter(left_keys)
    right_counts = Counter(right_keys)

    rows: list[dict[str, Any]] = []
    left_row_of: list[int | None] = [None] * len(left_lane)
    right_row_of: list[int | None] = [None] * len(right_lane)

    def key_list(key: Key) -> list[str | None]:
        return [key[0], key[1]]

    def occurrence(positions: dict[Key, list[int]], key: Key, index: int) -> int:
        return positions[key].index(index) + 1

    def emit_matched(i: int, j: int) -> None:
        key = left_keys[i]
        row_index = len(rows)
        left_row_of[i] = row_index
        right_row_of[j] = row_index
        left_n, right_n = left_counts[key], right_counts[key]
        ambiguous = left_n > 1 or right_n > 1
        if ambiguous:
            explanation = (
                f"Ambiguous match on normalized type+target {key_list(key)!r}: the key occurs "
                f"{left_n} time(s) on the left and {right_n} on the right, so occurrences pair "
                f"in order (left occurrence {occurrence(left_positions, key, i)} with right "
                f"occurrence {occurrence(right_positions, key, j)}); the pairing may not be "
                "the intended one."
            )
        else:
            explanation = (
                f"Matched on normalized type+target {key_list(key)!r}; the key occurs once on "
                "each side, so the pairing is unambiguous."
            )
        rows.append(
            {
                "left": left_lane[i],
                "right": right_lane[j],
                "match": "matched",
                "key": key_list(key),
                "ambiguous": ambiguous,
                "explanation": explanation,
            }
        )

    def emit_only(side: str, index: int, *, crossed: bool) -> None:
        other = "right" if side == "left" else "left"
        if side == "left":
            event, key = left_lane[index], left_keys[index]
            own_counts, other_counts = left_counts, right_counts
        else:
            event, key = right_lane[index], right_keys[index]
            own_counts, other_counts = right_counts, left_counts
        row_index = len(rows)
        if side == "left":
            left_row_of[index] = row_index
        else:
            right_row_of[index] = row_index
        if crossed:
            explanation = (
                f"{side.capitalize()} only: its occurrence-order partner on the {other} cannot "
                "be paired without crossing rows (the lanes record the same keys in different "
                "orders); kept unmatched to preserve both lanes' original order."
            )
        else:
            explanation = (
                f"{side.capitalize()} only: no unpaired {other} event carries normalized key "
                f"{key_list(key)!r} (for this key, {own_counts[key]} on the {side}, "
                f"{other_counts[key]} on the {other}); kept in original order."
            )
        rows.append(
            {
                "left": event if side == "left" else None,
                "right": event if side == "right" else None,
                "match": f"{side}_only",
                "key": key_list(key),
                "ambiguous": False,
                "explanation": explanation,
            }
        )

    i = j = 0
    n, m = len(left_lane), len(right_lane)
    while i < n or j < m:
        if i < n and j < m and left_match[i] == j:
            emit_matched(i, j)
            i += 1
            j += 1
            continue
        left_waiting = i < n and left_match[i] is not None and left_match[i] > j
        right_waiting = j < m and right_match[j] is not None and right_match[j] > i
        if i >= n:
            emit_only("right", j, crossed=right_match[j] is not None)
            j += 1
        elif j >= m:
            emit_only("left", i, crossed=left_match[i] is not None)
            i += 1
        elif not left_waiting:
            # Tie-break: the left lane leads when neither side is waiting.
            emit_only("left", i, crossed=left_match[i] is not None)
            i += 1
        elif not right_waiting:
            emit_only("right", j, crossed=right_match[j] is not None)
            j += 1
        else:
            # Both sides wait for partners ahead, but not for each other: the
            # pairs cross, so neither can be paired without re-ordering a lane.
            emit_only("left", i, crossed=True)
            i += 1

    failures: set[int] = set()
    retries: set[int] = set()
    for lane, keys, row_of in (
        (left_lane, left_keys, left_row_of),
        (right_lane, right_keys, right_row_of),
    ):
        seen_failed: set[Key] = set()
        for index, event in enumerate(lane):
            row_index = row_of[index]
            if row_index is None or not isinstance(event, Mapping):
                continue
            key = keys[index]
            failed_now = _failed(event)
            if failed_now:
                failures.add(row_index)
            if _status(event) == "retry" or (
                not failed_now and _succeeded(event) and key in seen_failed
            ):
                retries.add(row_index)
            if failed_now and key[0] is not None:
                seen_failed.add(key)

    first_divergence_index = next(
        (index for index, row in enumerate(rows) if row["match"] != "matched"), None
    )
    jumps = {
        "first_divergence": first_divergence_index,
        "failures": sorted(failures),
        "retries": sorted(retries),
    }
    matched = sum(1 for row in rows if row["match"] == "matched")
    lanes = {
        "left": {"total": len(left_lane), "matched": matched},
        "right": {"total": len(right_lane), "matched": matched},
    }
    bounded = {
        "truncated": truncated,
        "limit": limit,
        "left_total": left_total,
        "right_total": right_total,
    }

    left_only = sum(1 for row in rows if row["match"] == "left_only")
    right_only = sum(1 for row in rows if row["match"] == "right_only")
    ambiguous = sum(1 for row in rows if row["ambiguous"])
    parts = [
        f"Aligned {len(left_lane)} left and {len(right_lane)} right events into "
        f"{len(rows)} rows: {matched} matched, {left_only} left-only, {right_only} right-only.",
        "Events match on normalized type+target: the type is case-folded and "
        "whitespace-collapsed, and the target takes #124's path normalization (backslashes "
        "become slashes, duplicate slashes and '.'/'..' segments collapse, a leading './' is "
        "dropped, case is preserved); the same target with a different type does not match.",
        "Original order is preserved in both lanes and events are never re-sorted by "
        "timestamp, so parallel same-timestamp events keep their recorded order; repeated "
        "calls pair in occurrence order.",
    ]
    if ambiguous:
        parts.append(
            f"{ambiguous} matched row(s) are flagged ambiguous because their key occurs more "
            "than once on at least one side."
        )
    if summary_only:
        parts.append(
            "Summary-only evidence: this is a step-level view -- steps are aligned by kind, "
            "and no action sequence is inferred from counts."
        )
    if truncated:
        parts.append(
            f"Each lane is bounded to its first {limit} events (true totals: {left_total} "
            f"left, {right_total} right); events beyond the bound are not aligned."
        )
    if first_divergence_index is None:
        parts.append("No divergence: every row is matched." if rows else "No events to align.")
    else:
        parts.append(f"First divergence at row {first_divergence_index}.")

    return {
        "rows": rows,
        "first_divergence_index": first_divergence_index,
        "jumps": jumps,
        "lanes": lanes,
        "summary_only": summary_only,
        "bounded": bounded,
        "explanation": " ".join(parts),
        "evidence_level": {"left": left_evidence, "right": right_evidence},
    }
