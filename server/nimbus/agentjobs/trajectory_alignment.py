"""Align two attempts' timelines and say where they diverge (#125).

A lane is what one attempt recorded, in the order it recorded it. Two lanes are lined up
on comparable actions: the same type on the same target, each normalized as the metrics
table documents it (:data:`~nimbus.agentjobs.trajectory_metrics.ACTION_MAPPING`,
:func:`~nimbus.agentjobs.trajectory_metrics.normalize_path`). The result claims no more
than what was recorded:

* **Nothing is moved.** The pairs are a longest common subsequence, so no two cross and
  each lane reads top to bottom as it happened, events recorded at one instant included.
  An action both sides took in a different order stays unmatched on both, and says so.
* **Repeats are paired in order, and marked.** Type and target cannot tell two repeats
  apart, so a match on a repeated action is ``ambiguous``.
* **Totals are not events.** An attempt that left only a summary (its #122
  ``evidence_level``) is aligned by the kind of its steps. Nine counted tool calls never
  become nine rows.
* **Long lanes are cut, and say so.** Pairing costs the product of the lanes' lengths, so
  each is bounded to its first ``max_events``; ``bounded`` has the true totals.
"""

from __future__ import annotations

import copy
import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from nimbus.agentjobs.trajectory_metrics import ACTION_MAPPING, normalize_path

#: The most events of one lane that are aligned and shown.
MAX_EVENTS = 500
#: The evidence levels (#122) that hold no actions, and what they hold instead.
SUMMARY_LEVELS = {
    "step_summary": "a step summary",
    "aggregate": "aggregate totals",
    "identity_only": "an identity",
}

#: Types that only say a tool was called; the call's ``name`` says which.
_CALLS = frozenset({"tool_call", "tool_use"})
_FAILED = frozenset({"failed", "failure", "error", "timed_out"})
_RETRY = frozenset({"retry", "retried", "retrying"})
#: Neither a success nor a failure: still going, called off, or not known.
_UNSETTLED = frozenset({"pending", "running", "unknown", "canceled", "cancelled", "skipped"})

#: What two events are compared on: a normalized type and target.
Key = tuple[str | None, str | None]


def _squash(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str, ensure_ascii=False)


#: ``read_file``, ``ReadFile`` and ``view`` are all ``read``. Whole names only: going by a
#: word inside one (``get_location`` has "cat") would pair actions that are not the same.
_ACTIONS = {
    _squash(alias): action for action, aliases in ACTION_MAPPING.items() for alias in aliases
}


@dataclass(frozen=True)
class _Lane:
    """One side's events, bounded, and what the alignment reads off each."""

    events: list[Mapping[str, Any]]
    keys: list[Key]
    failed: list[bool]
    retried: list[bool]
    #: How many events the attempt recorded, before the bound.
    total: int
    #: What the attempt recorded in place of its actions; ``None`` when it recorded them.
    summary: str | None

    @property
    def unit(self) -> str:
        """What one of its events is. Only events of one unit compare one by one."""
        if self.summary is None:
            return "action"
        return "step" if self.events else "total"


def _type(event: Mapping[str, Any]) -> str | None:
    named = [
        value.strip()
        for field in ("type", "action", "kind", "name")
        if isinstance(value := event.get(field), str) and value.strip()
    ]
    if not named:
        return None
    name = next((value for value in named if value not in _CALLS), named[0])
    return _ACTIONS.get(_squash(name), name.lower())


def _target(event: Mapping[str, Any], action: str | None) -> str | None:
    """What the event acted on: its target or path, else what a recorded call's input names."""
    target = event.get("target")
    if target is not None and not isinstance(target, str):
        target = _json(target)
    if target and target.strip():
        # A command line or a URL is not a path: `cat a/..` would normalize to `.`.
        spaced = action not in ("read", "edit") and re.search(r"\s", target.strip())
        return " ".join(target.split()) if spaced or "://" in target else normalize_path(target)
    given = event.get("input")
    given = given if isinstance(given, Mapping) else {}
    for fields in (event, given):
        for field in ("path", "file", "file_path"):
            if path := normalize_path(fields.get(field)):
                return path
    command = given.get("command")
    if isinstance(command, list):
        command = " ".join(map(str, command))
    if action in ("command", "test") and isinstance(command, str) and command.strip():
        return " ".join(command.split())
    # Any other tool: the same call is one with the same arguments.
    return _json(given) if given else None


def _status(event: Mapping[str, Any]) -> str:
    """How the event ended, in its own words: a status, or a job step's outcome."""
    value = event.get("status") or event.get("outcome")
    return re.sub(r"[\s-]+", "_", value.strip().lower()) if isinstance(value, str) else ""


def _lane(side: Any, limit: int) -> _Lane:
    recorded, summary = side, None
    if isinstance(side, Mapping):
        summary = SUMMARY_LEVELS.get(side.get("evidence_level"))
        first, second = ("steps", "events") if summary else ("events", "steps")
        recorded = side.get(first) or side.get(second)
    everything = [event for event in recorded or () if isinstance(event, Mapping)]
    events = everything[:limit]
    keys: list[Key] = []
    failed: list[bool] = []
    retried: list[bool] = []
    failing: set[Key] = set()
    for event in events:
        action = _type(event)
        key = (action, None if summary else _target(event, action))
        status = _status(event)
        bad = bool(event.get("error")) or status in _FAILED
        succeeded = not bad and status not in _UNSETTLED | _RETRY
        keys.append(key)
        failed.append(bad)
        # A success that settles an earlier failure of the same action, or a stated retry.
        retried.append(status in _RETRY or (succeeded and key in failing))
        if bad:
            failing.add(key)
        elif succeeded:
            failing.discard(key)
    return _Lane(events, keys, failed, retried, total=len(everything), summary=summary)


def _common(left: Sequence[Key], right: Sequence[Key]) -> list[Key]:
    """The longest sequence of actions both lanes have, in order (gaps allowed)."""

    def same(i: int, j: int) -> bool:
        return left[i] == right[j] and left[i][0] is not None

    # best[i][j]: how long it can be within left[i:] and right[j:].
    best = [[0] * (len(right) + 1) for _ in range(len(left) + 1)]
    for i in range(len(left) - 1, -1, -1):
        for j in range(len(right) - 1, -1, -1):
            best[i][j] = (
                best[i + 1][j + 1] + 1 if same(i, j) else max(best[i + 1][j], best[i][j + 1])
            )
    common: list[Key] = []
    i = j = 0
    while i < len(left) and j < len(right):
        if same(i, j):
            common.append(left[i])
            i, j = i + 1, j + 1
        elif best[i + 1][j] >= best[i][j + 1]:
            i += 1
        else:
            j += 1
    return common


def _pair(left: Sequence[Key], right: Sequence[Key]) -> list[tuple[int | None, int | None]]:
    """The rows, as indices into each lane: as many matches as there can be without crossing.

    Each match takes the first event it can on either side, so repeats pair in the order they
    happened. Between two matches the left's events come first.
    """
    rows: list[tuple[int | None, int | None]] = []
    i = j = 0
    for key in _common(left, right):
        at_left, at_right = left.index(key, i), right.index(key, j)
        rows += [(at, None) for at in range(i, at_left)]
        rows += [(None, at) for at in range(j, at_right)]
        rows.append((at_left, at_right))
        i, j = at_left + 1, at_right + 1
    rows += [(at, None) for at in range(i, len(left))]
    rows += [(None, at) for at in range(j, len(right))]
    return rows


def _times(count: int) -> str:
    return {1: "once", 2: "twice"}.get(count, f"{count} times")


def _why_matched(key: Key, unit: str, uses: Mapping[str, int], failed: list[str]) -> str:
    if max(uses.values()) > 1:
        why = (
            f"This match is ambiguous: the same {unit} happens {_times(uses['left'])} on the left "
            f"and {_times(uses['right'])} on the right, so which of them correspond is a guess. "
            "Repeats are paired in the order they happened."
        )
    elif unit == "step":
        why = "The same kind of step, once on each side."
    elif key[1] is None:
        why = "The same action, once on each side. Neither recorded a target."
    else:
        why = "The same action on the same target, once on each side."
    return f"{why} It failed on the {failed[0]} only." if len(failed) == 1 else why


def _why_alone(
    side: str, key: Key, lanes: Mapping[str, _Lane], uses: Mapping[str, int], matched: int
) -> str:
    other = "right" if side == "left" else "left"
    mine, theirs = lanes[side], lanes[other]
    if mine.unit != theirs.unit:
        held = f"only {theirs.summary}" if theirs.summary else "actions, not steps"
        return f"Nothing to compare this with: the {other} side recorded {held}."
    if key[0] is None:
        return "Nothing recorded says what this was, so it is not compared."
    if not uses[other]:
        shown = len(theirs.events)
        within = f" in its first {shown} events" if theirs.total > shown else ""
        return f"Only on the {side}: the {other} has no such {mine.unit}{within}."
    if uses[other] > matched:
        return (
            f"Both sides did this, but in a different order. The {other}'s is in another row, "
            "because pairing them would move an event out of its recorded place."
        )
    return (
        f"An extra repeat: this happens {_times(uses[side])} on the {side} and "
        f"{_times(uses[other])} on the {other}."
    )


def _overview(lanes: Mapping[str, _Lane], rows: list[dict[str, Any]], first: int | None) -> str:
    left, right = lanes["left"], lanes["right"]
    if left.summary and left.summary == right.summary:
        held = f"Both sides recorded only {left.summary}"
    else:
        held = " and ".join(
            f"the {side} side recorded only {lane.summary}"
            for side, lane in lanes.items()
            if lane.summary
        ).capitalize()
    if left.unit == right.unit == "step":
        parts = [
            f"Step-level view. {held}, so steps are paired by kind and no sequence is inferred "
            "from counts."
        ]
    elif held:
        parts = [f"{held}, and no sequence is inferred from counts."]
    else:
        parts = [
            "Events are paired by action type and target, and each side keeps its recorded order."
        ]
    empty = [side for side, lane in lanes.items() if not lane.events]
    if len(empty) == 2:
        parts.append("Neither side has any events to align.")
    elif empty:
        parts.append(f"The {empty[0]} side has no events, so nothing is matched.")
    elif left.unit != right.unit:
        parts.append(
            "The two records cannot be compared one by one, so an unmatched row is not evidence "
            "that the attempts diverged."
        )
    elif first is None:
        parts.append("Every event shown is matched.")
    else:
        parts.append(f"The first divergence is at row {first + 1} of {len(rows)}.")
    if ambiguous := sum(row["ambiguous"] for row in rows):
        parts.append(
            f"{ambiguous} {'match is' if ambiguous == 1 else 'matches are'} ambiguous, because "
            f"the same {left.unit} repeats."
        )
    if left.total > len(left.events) or right.total > len(right.events):
        parts.append(
            "Truncated: only the first events of each side are shown and compared "
            f"({len(left.events)} of {left.total} on the left, {len(right.events)} of "
            f"{right.total} on the right)."
        )
    return " ".join(parts)


def align_timelines(
    left: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    right: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    *,
    max_events: int = MAX_EVENTS,
) -> dict[str, Any]:
    """Two timelines as rows: a matched pair, or one side's event with nothing beside it.

    Each side is a list of events (an attached trace's ``events``) or a normalized attempt
    (:mod:`nimbus.agentjobs.trajectory`). A row holds copies of its events as they were given,
    the normalized ``[type, target]`` they were compared on (``key``) and the sides whose event
    ``failed`` or was ``retried``. ``jumps`` are row indices. ``comparable`` is false when the
    sides recorded different things (actions and steps, say): their first unmatched row is then
    no divergence. The inputs are not changed.
    """
    if max_events < 0:
        raise ValueError(f"max_events must not be negative, got {max_events}")
    lanes = {"left": _lane(left, max_events), "right": _lane(right, max_events)}
    pairs = _pair(lanes["left"].keys, lanes["right"].keys)
    counts = {side: Counter(lane.keys) for side, lane in lanes.items()}
    matched = Counter(lanes["left"].keys[i] for i, j in pairs if i is not None and j is not None)
    rows: list[dict[str, Any]] = []
    for i, j in pairs:
        present = {side: at for side, at in (("left", i), ("right", j)) if at is not None}
        side = next(iter(present))
        key = lanes[side].keys[present[side]]
        uses = {name: counts[name][key] for name in lanes}
        failed = [name for name, at in present.items() if lanes[name].failed[at]]
        row: dict[str, Any] = {"left": None, "right": None}
        for name, at in present.items():
            row[name] = copy.deepcopy(dict(lanes[name].events[at]))
        paired = len(present) == 2
        rows.append(
            {
                **row,
                "match": "matched" if paired else f"{side}_only",
                "key": list(key),
                "ambiguous": paired and max(uses.values()) > 1,
                "failed": failed,
                "retried": [name for name, at in present.items() if lanes[name].retried[at]],
                "explanation": _why_matched(key, lanes[side].unit, uses, failed)
                if paired
                else _why_alone(side, key, lanes, uses, matched[key]),
            }
        )
    first = next((at for at, row in enumerate(rows) if row["match"] != "matched"), None)
    return {
        "rows": rows,
        "first_divergence_index": first,
        "jumps": {
            "first_divergence": first,
            "failures": [at for at, row in enumerate(rows) if row["failed"]],
            "retries": [at for at, row in enumerate(rows) if row["retried"]],
        },
        "lanes": {
            side: {"total": lane.total, "matched": matched.total()} for side, lane in lanes.items()
        },
        "summary_only": any(lane.summary for lane in lanes.values()),
        "comparable": lanes["left"].unit == lanes["right"].unit,
        "bounded": {
            "truncated": any(lane.total > len(lane.events) for lane in lanes.values()),
            "limit": max_events,
            "left_total": lanes["left"].total,
            "right_total": lanes["right"].total,
        },
        "explanation": _overview(lanes, rows, first),
    }
