"""Align two attempt timelines and show where they diverged (#125).

:func:`align_timelines` takes two sides -- each an event list
(``{id, type|action|kind, target|path, status?, error?, timestamp?}``) or a
#122 attempt dict (``steps``/``events`` plus ``evidence_level``) -- and
aligns them into rows a two-lane view can render: matched pairs side by
side, unmatched (inserted or divergent) events preserved on their own lane.

Matching is by *normalized type + target*: the type is case-folded and
trimmed, the target goes through the #124 path normalization
(:func:`nimbus.agentjobs.trajectory_metrics.normalize_path`). The same
target under a different type never matches. Original order is preserved in
both lanes -- events are never re-sorted, so parallel same-timestamp events
keep the order they were recorded in. Repeated calls pair in occurrence
order (first with first, second with second); when candidate pairs would
cross (the lanes recorded the same keys in different orders), the earlier
left event is shown unmatched rather than re-ordering either lane, and the
row says so.

A key that is matched and occurs more than once on either aligned lane
marks its rows ``ambiguous`` with an explanation: occurrence-order pairing
is a convention, not proof of correspondence. Unique matches are not
ambiguous. The first non-matched row is the first divergence; ``jumps``
lists row indices for it, for failures (error / failed status) and for
retries (the same type+target succeeding after a failure on that lane, or
an explicit ``retry`` status).

Attempt dicts whose ``evidence_level`` is ``step_summary``, ``aggregate``
or ``identity_only`` carry no detailed events: their steps align by
``kind`` alone, ``summary_only`` is true, and the explanation states that
no action sequence is inferred from counts. Lanes longer than
``max_events`` are truncated per lane to their first events; ``bounded``
carries the true totals. Inputs are never mutated.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from typing import Any

from nimbus.agentjobs.trajectory_metrics import PATH_NORMALIZATION, normalize_path

#: Evidence levels that record no detailed events (#122): only step summaries,
#: aggregates or identity. Their steps align by kind, not by type+target.
SUMMARY_EVIDENCE_LEVELS = frozenset({"step_summary", "aggregate", "identity_only"})

#: Statuses that count as a failure, mirroring #124 (`trajectory_metrics`).
_FAILED_STATUSES = frozenset({"failed", "error", "failure"})
#: Statuses that count as an explicit success, mirroring #124.
_SUCCEEDED_STATUSES = frozenset({"success", "completed", "passed", "ok"})
#: Statuses that are neither success nor failure, mirroring #124.
_PENDING_STATUSES = frozenset({"pending", "running", "unknown"})

DEFAULT_MAX_EVENTS = 500

#: A match key: (normalized type, normalized target), either possibly None.
Key = tuple[str | None, str | None]


def _status(event: Mapping[str, Any]) -> str:
    """The event's status, lowercased; a #122 step's ``outcome`` backs it up."""
    raw = event.get("status")
    if raw is None:
        raw = event.get("outcome")
    return str(raw or "").strip().lower()


def _is_failure(event: Mapping[str, Any]) -> bool:
    """A failure: an error recorded, or a failed/error status (#125, #124)."""
    return bool(event.get("error")) or _status(event) in _FAILED_STATUSES


def _is_success(event: Mapping[str, Any]) -> bool:
    """A success, mirroring #124: an explicit success status, or no failure
    and nothing pending. An event with no status and no error counts."""
    status = _status(event)
    if status in _SUCCEEDED_STATUSES:
        return True
    return not _is_failure(event) and status not in _PENDING_STATUSES


def _event_type(event: Mapping[str, Any]) -> str | None:
    """The normalized type: ``type``/``action``/``name``/``kind``, case-folded.

    ``name`` precedes ``kind`` so a #122 native-run step (``kind`` is
    ``tool_call``, ``name`` the tool) keys by its tool, not by the constant
    ``tool_call`` -- otherwise different tools on one target would match.
    """
    raw = event.get("type") or event.get("action") or event.get("name") or event.get("kind")
    if raw is None:
        return None
    normalized = str(raw).strip().lower()
    return normalized or None


def _event_target(event: Mapping[str, Any]) -> str | None:
    """The normalized target: ``target``/``path``/``file``/``file_path``, then
    the same keys inside ``input`` (a #122 native step keeps its path there),
    normalized as #124 normalizes paths."""
    for key in ("target", "path", "file", "file_path"):
        value = event.get(key)
        if value is not None:
            return normalize_path(value) if isinstance(value, str) else str(value)
    raw_input = event.get("input")
    if isinstance(raw_input, Mapping):
        for key in ("path", "file", "file_path"):
            value = raw_input.get(key)
            if value is not None:
                return normalize_path(value) if isinstance(value, str) else str(value)
    return None


def _side_events(side: Any) -> tuple[list[Mapping[str, Any]], bool, Any]:
    """One side as ``(events, summary_mode, evidence_level)``.

    A list is an event list (detailed). A mapping is a #122 attempt dict: its
    ``events`` (or ``steps``) are the lane, and an ``evidence_level`` of
    ``step_summary``/``aggregate``/``identity_only`` means summary mode --
    steps align by kind. ``None`` is an empty lane. Anything else is a
    ``TypeError``: aligning it would say nothing meaningful.
    """
    if side is None:
        return [], False, None
    if isinstance(side, Mapping):
        evidence = side.get("evidence_level")
        summary = isinstance(evidence, str) and evidence.strip().lower() in SUMMARY_EVIDENCE_LEVELS
        raw = side.get("events")
        if not isinstance(raw, list) or not raw:
            steps = side.get("steps")
            if isinstance(steps, list):
                raw = steps
            elif not isinstance(raw, list):
                raw = []
        events = [entry if isinstance(entry, Mapping) else {} for entry in raw]
        return events, summary, evidence
    if isinstance(side, (list, tuple)):
        return [entry if isinstance(entry, Mapping) else {} for entry in side], False, None
    raise TypeError(
        "each side is an event list or an attempt dict with steps/events, "
        f"got {type(side).__name__}"
    )


def _key(event: Mapping[str, Any], *, summary: bool) -> Key:
    """The match key. Summary mode aligns steps by kind alone (no target);
    detailed mode matches on normalized type + target."""
    if summary:
        raw_kind = event.get("kind")
        kind = str(raw_kind).strip().lower() if raw_kind is not None else None
        return (kind or _event_type(event), None)
    return (_event_type(event), _event_target(event))


def _pair(left_keys: list[Key], right_keys: list[Key]) -> tuple[dict[int, int], dict[int, int]]:
    """Pair occurrences per key in occurrence order: the first left occurrence
    of a key with the first right one, and so on. Repeated calls therefore
    match in the order they happened on each lane."""
    queues: dict[Key, deque[int]] = {}
    for j, key in enumerate(right_keys):
        queues.setdefault(key, deque()).append(j)
    match_left: dict[int, int] = {}
    match_right: dict[int, int] = {}
    for i, key in enumerate(left_keys):
        queue = queues.get(key)
        if queue:
            j = queue.popleft()
            match_left[i] = j
            match_right[j] = i
    return match_left, match_right


def _retry_flags(events: list[Mapping[str, Any]], keys: list[Key]) -> list[bool]:
    """Per-event retry flags for one lane, in lane order: an explicit
    ``retry`` status, or the same type+target succeeding after an earlier
    failure on this lane."""
    flags = [False] * len(events)
    failed_keys: set[Key] = set()
    for index, (event, key) in enumerate(zip(events, keys, strict=True)):
        if _status(event) == "retry" or (_is_success(event) and key in failed_keys):
            flags[index] = True
        if _is_failure(event):
            failed_keys.add(key)
    return flags


def _describe(key: Key) -> str:
    return f"[{key[0]!r}, {key[1]!r}]"


def align_timelines(
    left: Any, right: Any, *, max_events: int | None = DEFAULT_MAX_EVENTS
) -> dict[str, Any]:
    """Align two timelines into rows, with divergence, jumps and lane stats.

    ``left``/``right`` are event lists or #122 attempt dicts (see the module
    docstring). ``max_events`` bounds each lane independently -- lanes longer
    than it are truncated to their first ``max_events`` events and
    ``bounded`` reports the true totals; ``None`` disables the bound.

    The result carries ``rows`` (``{left, right, match, key, ambiguous,
    explanation}`` plus the events' lane indices), ``first_divergence_index``
    (the first non-matched row, else ``None``), ``jumps`` (row indices for
    the first divergence, failures and retries), ``lanes`` (per-lane aligned
    totals and matched counts), ``summary_only``, ``bounded`` and an
    ``explanation``. Inputs are not mutated.
    """
    left_events, left_summary, left_evidence = _side_events(left)
    right_events, right_summary, right_evidence = _side_events(right)
    summary_only = left_summary or right_summary

    left_total, right_total = len(left_events), len(right_events)
    limit = None if max_events is None else max(0, int(max_events))
    truncated = limit is not None and (left_total > limit or right_total > limit)
    if limit is not None:
        left_events = left_events[:limit]
        right_events = right_events[:limit]

    left_keys = [_key(event, summary=left_summary) for event in left_events]
    right_keys = [_key(event, summary=right_summary) for event in right_events]
    left_counts: dict[Key, int] = {}
    for key in left_keys:
        left_counts[key] = left_counts.get(key, 0) + 1
    right_counts: dict[Key, int] = {}
    for key in right_keys:
        right_counts[key] = right_counts.get(key, 0) + 1

    match_left, match_right = _pair(left_keys, right_keys)
    left_retries = _retry_flags(left_events, left_keys)
    right_retries = _retry_flags(right_events, right_keys)

    # Walk both lanes in original order. A side "waits" when its current event
    # is paired with an event further along the other lane; the waiting side
    # lets the other side's unmatched events out first. When both wait, the
    # candidate pairs cross, and the left pair is broken rather than
    # re-ordering either lane. Rows are built first; ambiguity and the
    # explanations are filled in afterwards from the finished rows.
    rows: list[dict[str, Any]] = []
    crossed_left: set[int] = set()
    crossed_right: set[int] = set()
    i = j = 0
    n, m = len(left_events), len(right_events)
    while i < n or j < m:
        if i < n and j < m and match_left.get(i) == j:
            rows.append({"left": i, "right": j, "match": "matched", "crossed": False})
            i += 1
            j += 1
            continue
        left_waits = i < n and match_left.get(i) is not None and match_left[i] > j
        right_waits = j < m and match_right.get(j) is not None and match_right[j] > i
        if i < n and not left_waits:
            partner = match_left.pop(i, None)
            if partner is not None:
                match_right.pop(partner, None)
                crossed_left.add(i)
                crossed_right.add(partner)
            rows.append(
                {"left": i, "right": None, "match": "left_only", "crossed": i in crossed_left}
            )
            i += 1
        elif j < m and not right_waits:
            partner = match_right.pop(j, None)
            if partner is not None:
                match_left.pop(partner, None)
                crossed_left.add(partner)
                crossed_right.add(j)
            rows.append(
                {"left": None, "right": j, "match": "right_only", "crossed": j in crossed_right}
            )
            j += 1
        else:
            # Both sides wait: the candidate pairs cross. Break the left one.
            partner = match_left.pop(i)
            match_right.pop(partner, None)
            crossed_left.add(i)
            crossed_right.add(partner)
            rows.append({"left": i, "right": None, "match": "left_only", "crossed": True})
            i += 1

    matched_keys = {
        left_keys[row["left"]] for row in rows if row["match"] == "matched"
    }

    def explain(row: dict[str, Any]) -> tuple[bool, str]:
        """The row's ambiguous flag and explanation, from the finished rows."""
        i, j = row["left"], row["right"]
        key = left_keys[i] if i is not None else right_keys[j]
        occurrences = (
            f"{left_counts.get(key, 0)} on the left lane, "
            f"{right_counts.get(key, 0)} on the right lane"
        )
        repeated = left_counts.get(key, 0) > 1 or right_counts.get(key, 0) > 1
        if row["match"] == "matched":
            if repeated:
                return True, (
                    f"Matched on normalized type+target {_describe(key)}, but the key "
                    f"occurs {occurrences}; occurrences were paired in order, which is a "
                    "convention and may not reflect the true correspondence."
                )
            return False, (
                f"Matched on normalized type+target {_describe(key)}; the key is unique "
                "on both lanes."
            )
        # A repeated key that is matched elsewhere makes even an unmatched row
        # ambiguous: which occurrence corresponds is uncertain.
        ambiguous = key in matched_keys and repeated
        side = "left" if row["match"] == "left_only" else "right"
        other = "right" if side == "left" else "left"
        other_count = right_counts.get(key, 0) if side == "left" else left_counts.get(key, 0)
        if row["crossed"]:
            explanation = (
                f"This {side} event's candidate pair crossed another pair (the lanes "
                "recorded the same keys in different orders); both lanes keep their "
                "original order, so it is shown unmatched."
            )
        elif other_count == 0:
            explanation = (
                f"No {other}-lane event has this normalized type+target {_describe(key)}; "
                f"the event is preserved as {row['match']}."
            )
        else:
            explanation = (
                f"Every {other}-lane occurrence of {_describe(key)} is already paired "
                f"(the key occurs {occurrences}); occurrence-order pairing left this "
                f"{side} event unmatched."
            )
        if ambiguous:
            explanation += (
                " The key is matched elsewhere and repeated, so which occurrence "
                "corresponds is ambiguous."
            )
        return ambiguous, explanation

    out_rows: list[dict[str, Any]] = []
    for row in rows:
        i, j = row["left"], row["right"]
        key = left_keys[i] if i is not None else right_keys[j]
        ambiguous, explanation = explain(row)
        out_rows.append(
            {
                "left": dict(left_events[i]) if i is not None else None,
                "right": dict(right_events[j]) if j is not None else None,
                "match": row["match"],
                "key": [key[0], key[1]],
                "ambiguous": ambiguous,
                "explanation": explanation,
                "left_index": i,
                "right_index": j,
            }
        )

    matched_rows = sum(1 for row in out_rows if row["match"] == "matched")
    first_divergence = next(
        (index for index, row in enumerate(out_rows) if row["match"] != "matched"), None
    )
    failures = [
        index
        for index, row in enumerate(out_rows)
        if (row["left"] is not None and _is_failure(row["left"]))
        or (row["right"] is not None and _is_failure(row["right"]))
    ]
    retries = [
        index
        for index, row in enumerate(out_rows)
        if (row["left_index"] is not None and left_retries[row["left_index"]])
        or (row["right_index"] is not None and right_retries[row["right_index"]])
    ]

    explanations = [
        "Lanes are aligned by normalized type+target ("
        + PATH_NORMALIZATION
        + "); original order is preserved in both lanes and events are never "
        "re-sorted, so parallel same-timestamp events keep their recorded order. "
        "Repeated calls pair in occurrence order; unmatched events are preserved."
    ]
    if summary_only:
        levels = sorted(
            {
                str(level).strip().lower()
                for level in (left_evidence, right_evidence)
                if isinstance(level, str) and level.strip().lower() in SUMMARY_EVIDENCE_LEVELS
            }
        )
        explanations.append(
            "One or both sides record only step summaries (evidence_level "
            + ", ".join(levels)
            + "), so steps are aligned by kind at step level: no action sequence "
            "is inferred from counts."
        )
    if truncated:
        explanations.append(
            f"Lanes longer than max_events={limit} were truncated to their first "
            f"{limit} events each; bounded carries the true totals "
            f"({left_total} left, {right_total} right)."
        )
    if left_total == 0 and right_total == 0:
        explanations.append("Both lanes are empty; there is nothing to align.")
    elif left_total == 0 or right_total == 0:
        explanations.append("One lane is empty, so every event on the other lane is unmatched.")
    if crossed_left or crossed_right:
        explanations.append(
            "Some candidate pairs crossed (the lanes recorded the same keys in "
            "different orders); order preservation won and those events are shown "
            "unmatched, with the row explanations naming them."
        )

    return {
        "rows": out_rows,
        "first_divergence_index": first_divergence,
        "jumps": {
            "first_divergence": first_divergence,
            "failures": failures,
            "retries": retries,
        },
        "lanes": {
            "left": {"total": n, "matched": matched_rows},
            "right": {"total": m, "matched": matched_rows},
        },
        "summary_only": summary_only,
        "bounded": {
            "truncated": truncated,
            "limit": limit,
            "left_total": left_total,
            "right_total": right_total,
        },
        "explanation": " ".join(explanations),
        "path_normalization": PATH_NORMALIZATION,
    }
