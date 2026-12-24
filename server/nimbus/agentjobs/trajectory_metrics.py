"""Side-by-side effort, cost and recovery metrics for two attempts (#124).

:func:`compare_metrics` builds the metric table a trajectory comparison shows
next to the #122 attempt pairing: outcome, tokens, cost, elapsed time, tool
calls, files read and changed, repeated reads, failed commands, test
invocations, recovered errors, time to first edit, and the credited step's own
usage. Every row carries its unit, both sides' values, the delta
(``right - left``), where each value came from, how complete it is (``full`` /
``partial`` / ``unavailable``) and an explanation.

The rules that keep the table honest:

* **Unavailable is ``None``, never 0.** A recorded zero stays 0; a zero left
  baseline makes ``delta_percent`` ``None`` with an explanation, because a
  percentage of nothing is undefined.
* **Whole-job usage only for whole-job rows.** Token and cost rows read the
  attempt's own usage (``usage`` / ``telemetry`` / ``metrics``, aliases
  normalized); the credited step's usage appears only in the
  ``credited_step_*`` rows and never fills a whole-job total.
* **Detailed actions only.** Tool-call, file, command, test and recovery
  metrics come from an attached #123 trace or from detailed steps (a recorded
  tool transcript); each row's ``source`` says which. Summary-only steps never
  fill them from counts.
* **Nothing inferred.** Elapsed time falls back to summed event durations only
  when every detailed event recorded one; time to first edit needs timestamps;
  reads or edits with no recorded path make the file metrics ``partial`` (a
  lower bound), not fabricated numbers.

Attempts and successful actions are separate rows, and test invocations are
counted as invocations, not as the number of individual tests run.
``recovered_errors`` counts a failed action that a later action of the same
class and target succeeded. The action mapping, the usage aliases and the
path normalization the table applies are returned in the output so a reader
can see exactly how raw records were interpreted.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, NamedTuple

# --------------------------------------------------------------------------- #
# Usage aliases
# --------------------------------------------------------------------------- #

#: Canonical usage metrics and the keys each is read from, in priority order.
#: Millisecond keys (``_MS_KEYS``) are divided by 1000 when read as
#: ``elapsed_seconds``.
USAGE_ALIASES: dict[str, tuple[str, ...]] = {
    "input_tokens": ("input_tokens", "prompt_tokens", "inputTokens", "promptTokens"),
    "output_tokens": (
        "output_tokens",
        "completion_tokens",
        "outputTokens",
        "completionTokens",
    ),
    "total_tokens": ("total_tokens", "totalTokens"),
    "cost_usd": ("cost_usd", "total_cost", "costUsd", "totalCost"),
    "elapsed_seconds": (
        "elapsed_seconds",
        "duration_seconds",
        "elapsedSeconds",
        "durationSeconds",
        "duration_ms",
        "elapsed_ms",
        "durationMs",
        "elapsedMs",
    ),
}

#: Usage keys whose values are milliseconds, not seconds.
_MS_KEYS = frozenset({"duration_ms", "elapsed_ms", "durationMs", "elapsedMs"})

#: The attempt keys whole-job usage is read from, in priority order.
_USAGE_KEYS = ("usage", "telemetry", "metrics")


# --------------------------------------------------------------------------- #
# Action mapping
# --------------------------------------------------------------------------- #

#: Tool/action names mapped to the action class they count as. Names are
#: normalized before matching (lowercased, runs of non-alphanumerics become
#: ``_``), so ``ReadFile`` matches ``readfile``.
ACTION_ALIASES: dict[str, tuple[str, ...]] = {
    "read": (
        "read",
        "read_file",
        "readfile",
        "file_read",
        "view",
        "view_file",
        "viewfile",
        "open",
        "open_file",
        "openfile",
        "cat",
        "get_file",
        "getfile",
        "fetch",
        "fetch_file",
        "load",
        "load_file",
        "read_text",
        "readtext",
        "show",
        "show_file",
        "inspect",
        "inspect_file",
    ),
    "edit": (
        "edit",
        "edit_file",
        "editfile",
        "file_edit",
        "write",
        "write_file",
        "writefile",
        "file_write",
        "create",
        "create_file",
        "str_replace",
        "str_replace_editor",
        "replace",
        "replace_in_file",
        "apply_patch",
        "applypatch",
        "patch",
        "insert",
        "insert_edit",
        "update",
        "update_file",
        "modify",
        "modify_file",
        "save",
        "save_file",
        "overwrite",
    ),
    "command": (
        "bash",
        "shell",
        "sh",
        "zsh",
        "command",
        "run_command",
        "runcommand",
        "exec",
        "execute",
        "terminal",
        "console",
        "run",
        "run_shell",
        "shell_command",
        "powershell",
        "pwsh",
        "cmd",
    ),
    "test": (
        "test",
        "tests",
        "run_test",
        "run_tests",
        "runtests",
        "pytest",
        "jest",
        "vitest",
        "mocha",
        "unittest",
        "phpunit",
        "test_run",
        "run_test_suite",
    ),
}

#: Command lines, run through a command-class tool, that count as a test
#: invocation (``Bash`` running ``npm test`` is a test, not a plain command).
TEST_COMMAND_PATTERNS: tuple[str, ...] = (
    r"\bpytest\b",
    r"\bpy\.test\b",
    r"\bnpm\s+(?:run\s+)?tests?\b",
    r"\b(?:yarn|pnpm)\s+(?:run\s+)?tests?\b",
    r"\b(?:vitest|jest|mocha|ava|phpunit|tox|playwright)\b",
    r"\bgo\s+test\b",
    r"\bcargo\s+test\b",
    r"\bmvn\s+(?:test|verify)\b",
    r"\bgradle\w*\s+test\b",
    r"\bmake\s+test\b",
    r"\brake\s+test\b",
    r"\bdotnet\s+test\b",
    r"\bunittest\b",
    r"\./tests?\b",
)

_TEST_COMMAND_RES = tuple(re.compile(p, re.IGNORECASE) for p in TEST_COMMAND_PATTERNS)

#: Status strings that mean an action succeeded or failed; anything else
#: (including a missing status) is unknown and counts in neither.
_SUCCESS_STATUSES = frozenset(
    {"success", "succeeded", "ok", "passed", "pass", "complete", "completed", "done"}
)
_FAILURE_STATUSES = frozenset(
    {"error", "failed", "failure", "fail", "timeout", "timed_out", "aborted"}
)

#: Evidence levels whose steps are detailed recorded actions (a tool
#: transcript), not job-step summaries.
_DETAILED_EVIDENCE = frozenset({"detailed"})

#: Keys that mark a step as a recorded tool call rather than a job-step
#: summary, for flat attempts that carry no ``evidence_level``. Only strong
#: tool-call markers count: ``status``/``timestamp``/``duration_ms`` appear on
#: job-step summaries too, so they do not mark a tool call on their own.
_TOOL_CALL_KEYS = frozenset({"name", "tool", "tool_use_id", "input", "output", "error"})


def _is_tool_call_step(step: Any) -> bool:
    """Whether a step records a tool call (#122 native steps carry
    ``kind: "tool_call"`` plus name/input/output/error; updraft job steps
    carry none of these)."""
    if not isinstance(step, Mapping):
        return False
    if step.get("kind") == "tool_call":
        return True
    return bool(_TOOL_CALL_KEYS.intersection(step))


#: Values that name a record's category, not an action; skipped when picking
#: the action name so a trace event ``{type: "tool", action: "read"}``
#: classifies as ``read``, not as an unmatched ``tool``.
_GENERIC_NAME_VALUES = frozenset(
    {"tool", "tool_call", "event", "message", "step", "job_step", "action", "call"}
)


def _normalize_name(name: Any) -> str:
    if not isinstance(name, str):
        return ""
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


_ALIAS_TO_CLASS = {
    _normalize_name(alias): cls for cls, aliases in ACTION_ALIASES.items() for alias in aliases
}


def _is_test_command(command: str) -> bool:
    return any(pattern.search(command) for pattern in _TEST_COMMAND_RES)


def classify_action(name: Any, command: str | None = None) -> str:
    """The action class a tool/action name counts as: ``read``, ``edit``,
    ``command``, ``test`` or ``other``.

    A command-class tool whose command line runs tests (``Bash`` with
    ``npm test``, ``pytest`` ...) is reclassified as ``test``.
    """
    cls = _ALIAS_TO_CLASS.get(_normalize_name(name))
    if cls is None:
        return "other"
    if cls == "command" and command and _is_test_command(command):
        return "test"
    return cls


# --------------------------------------------------------------------------- #
# Path normalization
# --------------------------------------------------------------------------- #


def normalize_path(raw: Any) -> str | None:
    """A path as the table compares it: backslashes become slashes, duplicate
    slashes collapse, dot segments resolve lexically, a leading ``./`` goes
    away, and case is preserved (``Src/A.py`` and ``src/a.py`` are different
    files). ``None`` when there is no usable path."""
    if not isinstance(raw, str):
        return None
    path = raw.strip().replace("\\", "/")
    if not path:
        return None
    path = re.sub(r"/{2,}", "/", path)
    path = posixpath.normpath(path)
    return None if path == "." else path


def _normalize_command(command: str) -> str:
    """A command line as an identity: whitespace collapsed, case preserved."""
    return re.sub(r"\s+", " ", command).strip()


# --------------------------------------------------------------------------- #
# Records -> classified actions
# --------------------------------------------------------------------------- #


class Action(NamedTuple):
    """One detailed action (a tool call or a trace event), classified."""

    cls: str  # read | edit | command | test | other
    name: str | None
    target: str | None  # normalized path (read/edit) or command text
    status: bool | None  # True success, False failure, None unknown
    timestamp: datetime | None
    duration_ms: float | None


def _first_string(record: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _record_path(record: Mapping[str, Any], input_: Mapping[str, Any]) -> str | None:
    return _first_string(
        record, ("path", "file", "file_path", "filepath", "target")
    ) or _first_string(input_, ("path", "file", "file_path", "filepath", "target", "filename"))


def _record_command(record: Mapping[str, Any], input_: Mapping[str, Any]) -> str | None:
    return (
        _first_string(record, ("command", "cmd"))
        or _first_string(input_, ("command", "cmd", "input", "script"))
        or _first_string(record, ("target",))
    )


def _record_status(record: Mapping[str, Any]) -> bool | None:
    status = record.get("status")
    if isinstance(status, bool):
        return status
    if isinstance(status, str):
        norm = status.strip().lower()
        if norm in _SUCCESS_STATUSES:
            return True
        if norm in _FAILURE_STATUSES:
            return False
        return None
    if status is not None:
        return None
    # A recorded tool call carries an ``error`` key: null means no error.
    if "error" in record:
        return record["error"] is None
    return None


def _parse_timestamp(raw: Any) -> datetime | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(raw, tz=UTC)
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _record_duration_ms(record: Mapping[str, Any]) -> float | None:
    value = record.get("duration_ms")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value >= 0 else None


def _record_name(record: Mapping[str, Any]) -> str | None:
    """The action name of a step or trace event.

    #122 steps name the tool in ``name``; #123 trace events carry the action
    class in ``type`` or ``action`` (validation copies ``action`` into
    ``type`` when ``type`` is absent). Category values like ``"tool_call"``
    are skipped so they never shadow the real action name.
    """
    for key in ("name", "tool", "action", "type"):
        value = record.get(key)
        if (
            isinstance(value, str)
            and value.strip()
            and _normalize_name(value) not in _GENERIC_NAME_VALUES
        ):
            return value
    return None


def _action_from_record(record: Mapping[str, Any]) -> Action:
    raw_input = record.get("input")
    input_ = raw_input if isinstance(raw_input, Mapping) else {}
    name = _record_name(record)
    command = _record_command(record, input_)
    cls = classify_action(name, command)
    if cls in ("read", "edit"):
        target = normalize_path(_record_path(record, input_))
    elif cls in ("command", "test"):
        raw_target = command or _record_path(record, input_)
        target = _normalize_command(raw_target) if raw_target else None
    else:
        target = normalize_path(_record_path(record, input_)) or (
            _normalize_command(command) if command else None
        )
    return Action(
        cls=cls,
        name=name,
        target=target,
        status=_record_status(record),
        timestamp=_parse_timestamp(record.get("timestamp")),
        duration_ms=_record_duration_ms(record),
    )


# --------------------------------------------------------------------------- #
# Where a side's detailed actions come from
# --------------------------------------------------------------------------- #


def _trace_events(trace: Any) -> list[Mapping[str, Any]] | None:
    """Events from a #123 normalized trace, an attachment, a validation
    result, or a bare event list; ``None`` when there are no usable events."""
    if isinstance(trace, list):
        events = trace
    elif isinstance(trace, Mapping):
        if isinstance(trace.get("events"), list):
            events = trace["events"]
        elif isinstance(trace.get("trace"), (Mapping, list)):
            return _trace_events(trace["trace"])
        else:
            return None
    else:
        return None
    mapped = [event for event in events if isinstance(event, Mapping)]
    return mapped or None


def _steps_are_detailed(attempt: Mapping[str, Any], steps: list[Any]) -> bool:
    evidence = attempt.get("evidence_level")
    if isinstance(evidence, str):
        return evidence.strip().lower() in _DETAILED_EVIDENCE
    # A flat attempt with no evidence level: steps count only when they look
    # like recorded tool calls, not job-step summaries.
    return any(_is_tool_call_step(step) for step in steps)


def _detailed_actions(
    attempt: Mapping[str, Any], trace: Any
) -> tuple[list[Action], str | None, str | None]:
    """The side's detailed actions, their source (``trace`` / ``steps``) and,
    when there are none, why detailed metrics are unavailable.

    An attached trace with events wins over the attempt's own steps; steps
    count only when the attempt's evidence is detailed, never when they are
    step summaries, and only the steps that record a tool call are counted.
    """
    events = _trace_events(trace)
    if events:
        return [_action_from_record(event) for event in events], "trace", None
    raw_steps = attempt.get("steps")
    steps = raw_steps if isinstance(raw_steps, list) else []
    if _steps_are_detailed(attempt, steps):
        tool_steps = [step for step in steps if _is_tool_call_step(step)]
        if tool_steps:
            return (
                [_action_from_record(step) for step in tool_steps],
                "steps",
                None,
            )
        note = (
            "the attempt declares detailed evidence but no step records a tool call"
            if steps
            else "the attempt's evidence is detailed but it recorded no steps"
        )
        return [], None, note
    if steps:
        note = (
            "the attempt's steps are summaries, not detailed actions; metrics are"
            " never inferred from counts"
        )
    elif trace is not None:
        note = "the attached trace yielded no usable events"
    else:
        note = "no detailed steps and no attached trace events"
    return [], None, note


# --------------------------------------------------------------------------- #
# Usage
# --------------------------------------------------------------------------- #


def _usage_of(record: Mapping[str, Any]) -> tuple[Mapping[str, Any] | None, str | None]:
    """The record's usage mapping and the key it was found under."""
    for key in _USAGE_KEYS:
        value = record.get(key)
        if isinstance(value, Mapping):
            return value, key
    return None, None


def _usage_value(
    usage: Mapping[str, Any] | None, canonical: str
) -> tuple[float | int | None, str | None]:
    """The usage value for a canonical metric, read through its aliases.

    Returns the value and the key it was read from. Millisecond aliases are
    divided by 1000 when read as ``elapsed_seconds``.
    """
    if usage is None:
        return None, None
    for key in USAGE_ALIASES[canonical]:
        value = usage.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if canonical == "elapsed_seconds" and key in _MS_KEYS:
            return value / 1000, key
        return value, key
    return None, None


def _credited_step_usage(
    attempt: Mapping[str, Any],
) -> tuple[Mapping[str, Any] | None, str | None, str | None]:
    """The credited step's usage, the key it was under, and why it is
    unavailable when it is."""
    raw_steps = attempt.get("steps")
    steps = raw_steps if isinstance(raw_steps, list) else []
    index: int | None = None
    for position, step in enumerate(steps):
        if isinstance(step, Mapping) and step.get("credited"):
            index = position
            break
    if index is None:
        credited = attempt.get("credited_step")
        if isinstance(credited, Mapping):
            candidate = credited.get("index")
            if isinstance(candidate, int) and not isinstance(candidate, bool):
                index = candidate
        elif isinstance(credited, int) and not isinstance(credited, bool):
            index = credited
    if index is None:
        return None, None, "no credited step is marked"
    if not 0 <= index < len(steps) or not isinstance(steps[index], Mapping):
        return None, None, "the credited step is not among the recorded steps"
    usage, key = _usage_of(steps[index])
    if usage is None:
        return None, None, "the credited step records no usage"
    return usage, key, None


# --------------------------------------------------------------------------- #
# Per-side metric cells
# --------------------------------------------------------------------------- #


class Cell(NamedTuple):
    """One side of one metric row."""

    value: Any
    source: str | None
    coverage: str  # full | partial | unavailable
    note: str | None


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _unavailable(source: str | None, note: str) -> Cell:
    return Cell(value=None, source=source, coverage="unavailable", note=note)


def _outcome_cell(attempt: Mapping[str, Any]) -> Cell:
    outcome = attempt.get("outcome")
    if isinstance(outcome, Mapping):
        value = outcome.get("outcome_class")
    elif isinstance(outcome, str):
        value = outcome
    else:
        value = attempt.get("outcome_class")
    if not isinstance(value, str) or not value:
        return _unavailable("outcome", "no outcome class was recorded")
    return Cell(value=value, source="outcome", coverage="full", note=None)


def _usage_cell(
    usage: Mapping[str, Any] | None,
    usage_key: str | None,
    canonical: str,
    missing_note: str,
) -> Cell:
    value, key_used = _usage_value(usage, canonical)
    if value is None:
        if usage is None:
            note = f"no whole-job usage ({', '.join(_USAGE_KEYS)}) was recorded"
        else:
            note = f"whole-job usage ({usage_key}) records no {missing_note}"
        return _unavailable(usage_key, note)
    note = None
    if key_used != canonical:
        note = f"read from the alias {key_used!r}"
        if key_used in _MS_KEYS:
            note += " (milliseconds, divided by 1000)"
    return Cell(value=value, source=usage_key, coverage="full", note=note)


def _total_tokens_cell(usage: Mapping[str, Any] | None, usage_key: str | None) -> Cell:
    cell = _usage_cell(usage, usage_key, "total_tokens", "total tokens")
    if cell.value is not None or usage is None:
        return cell
    input_value, _ = _usage_value(usage, "input_tokens")
    output_value, _ = _usage_value(usage, "output_tokens")
    if input_value is not None and output_value is not None:
        return Cell(
            value=input_value + output_value,
            source=usage_key,
            coverage="full",
            note="no total recorded; summed from input and output tokens",
        )
    return cell


def _elapsed_cell(
    usage: Mapping[str, Any] | None,
    usage_key: str | None,
    actions: list[Action],
    action_source: str | None,
) -> Cell:
    cell = _usage_cell(usage, usage_key, "elapsed_seconds", "elapsed time")
    if cell.value is not None:
        return cell
    if actions and all(action.duration_ms is not None for action in actions):
        total_ms = sum(action.duration_ms for action in actions if action.duration_ms is not None)
        return Cell(
            value=total_ms / 1000,
            source=action_source,
            coverage="full",
            note=(
                f"no usage elapsed; summed from {len(actions)} event durations"
                " (time between events is not included)"
            ),
        )
    if actions:
        return _unavailable(
            action_source,
            "no usage elapsed, and not every recorded event has a duration,"
            " so durations were not summed",
        )
    return cell


def _count_cell(
    actions: list[Action],
    action_source: str | None,
    detail_note: str | None,
    predicate: Any,
    mode: str,
) -> Cell:
    """A count over detailed actions; unavailable when there are none.

    ``mode`` is ``"all"`` (every selected action), ``"success"`` (selected
    actions recorded as successful) or ``"failure"`` (recorded as failed).
    The status modes are ``partial`` when a selected action has no recorded
    status, because the count is then a lower bound.
    """
    if not actions:
        return _unavailable(action_source, detail_note or "no detailed actions recorded")
    selected = [action for action in actions if predicate(action)]
    if mode == "all":
        count = len(selected)
        unknown = 0
    elif mode == "success":
        count = sum(1 for action in selected if action.status is True)
        unknown = sum(1 for action in selected if action.status is None)
    else:  # failure
        count = sum(1 for action in selected if action.status is False)
        unknown = sum(1 for action in selected if action.status is None)
    coverage = "partial" if unknown else "full"
    note = None
    if unknown:
        note = f"{unknown} action(s) have no recorded status; the count is a lower bound"
    return Cell(value=count, source=action_source, coverage=coverage, note=note)


def _file_cell(
    actions: list[Action],
    action_source: str | None,
    detail_note: str | None,
    cls: str,
) -> Cell:
    """Distinct normalized paths among read/edit actions."""
    if not actions:
        return _unavailable(action_source, detail_note or "no detailed actions recorded")
    selected = [action for action in actions if action.cls == cls]
    paths = [action.target for action in selected if action.target is not None]
    missing = len(selected) - len(paths)
    coverage = "partial" if missing else "full"
    note = None
    if missing:
        note = (
            f"{missing} {cls} action(s) recorded no path; the count of distinct"
            " files is a lower bound"
        )
    return Cell(value=len(set(paths)), source=action_source, coverage=coverage, note=note)


def _repeated_reads_cell(
    actions: list[Action], action_source: str | None, detail_note: str | None
) -> Cell:
    if not actions:
        return _unavailable(action_source, detail_note or "no detailed actions recorded")
    reads = [action for action in actions if action.cls == "read"]
    paths = [action.target for action in reads if action.target is not None]
    missing = len(reads) - len(paths)
    coverage = "partial" if missing else "full"
    note = None
    if missing:
        note = f"{missing} read action(s) recorded no path; the count is a lower bound"
    return Cell(
        value=len(paths) - len(set(paths)),
        source=action_source,
        coverage=coverage,
        note=note,
    )


def _recovered_errors_cell(
    actions: list[Action], action_source: str | None, detail_note: str | None
) -> Cell:
    """Failed actions that a later action of the same class and target
    succeeded."""
    if not actions:
        return _unavailable(action_source, detail_note or "no detailed actions recorded")
    recovered = 0
    unknown_target = False
    for position, action in enumerate(actions):
        if action.status is not False:
            continue
        if action.target is None:
            unknown_target = True
            continue
        if any(
            later.status is True and later.cls == action.cls and later.target == action.target
            for later in actions[position + 1 :]
        ):
            recovered += 1
    unknown_status = any(action.status is None for action in actions)
    coverage = "partial" if unknown_target or unknown_status else "full"
    notes = []
    if unknown_target:
        notes.append("a failed action recorded no target, so it could not be matched")
    if unknown_status:
        notes.append("an action has no recorded status, so the count is a lower bound")
    return Cell(
        value=recovered,
        source=action_source,
        coverage=coverage,
        note="; ".join(notes) if notes else None,
    )


def _time_to_first_edit_cell(
    actions: list[Action], action_source: str | None, detail_note: str | None
) -> Cell:
    if not actions:
        return _unavailable(action_source, detail_note or "no detailed actions recorded")
    edits = [action for action in actions if action.cls == "edit"]
    if not edits:
        return _unavailable(action_source, "no edit action was recorded")
    timestamped = [action for action in actions if action.timestamp is not None]
    if not timestamped:
        return _unavailable(action_source, "no event recorded a timestamp")
    edit_stamps = [action.timestamp for action in edits if action.timestamp is not None]
    if not edit_stamps:
        return _unavailable(action_source, "no edit action recorded a timestamp")
    origin = min(action.timestamp for action in timestamped if action.timestamp is not None)
    first_edit = min(stamp for stamp in edit_stamps if stamp is not None)
    missing = len(actions) - len(timestamped)
    coverage = "partial" if missing else "full"
    note = None
    if missing:
        note = f"{missing} action(s) recorded no timestamp; the origin may be earlier"
    return Cell(
        value=(first_edit - origin).total_seconds(),
        source=action_source,
        coverage=coverage,
        note=note,
    )


def _action_cells(
    actions: list[Action], action_source: str | None, detail_note: str | None
) -> dict[str, Cell]:
    return {
        "tool_calls": _count_cell(actions, action_source, detail_note, lambda action: True, "all"),
        "successful_tool_calls": _count_cell(
            actions, action_source, detail_note, lambda action: True, "success"
        ),
        "tool_errors": _count_cell(
            actions, action_source, detail_note, lambda action: True, "failure"
        ),
        "distinct_files_read": _file_cell(actions, action_source, detail_note, "read"),
        "distinct_files_changed": _file_cell(actions, action_source, detail_note, "edit"),
        "repeated_reads": _repeated_reads_cell(actions, action_source, detail_note),
        "failed_commands": _count_cell(
            actions,
            action_source,
            detail_note,
            lambda action: action.cls == "command",
            "failure",
        ),
        "test_invocations": _count_cell(
            actions,
            action_source,
            detail_note,
            lambda action: action.cls == "test",
            "all",
        ),
        "recovered_errors": _recovered_errors_cell(actions, action_source, detail_note),
        "time_to_first_edit_seconds": _time_to_first_edit_cell(actions, action_source, detail_note),
    }


def _side_cells(attempt: Any, trace: Any) -> dict[str, Cell]:
    attempt = attempt if isinstance(attempt, Mapping) else {}
    actions, action_source, detail_note = _detailed_actions(attempt, trace)
    usage, usage_key = _usage_of(attempt)
    cells: dict[str, Cell] = {
        "outcome": _outcome_cell(attempt),
        "input_tokens": _usage_cell(usage, usage_key, "input_tokens", "input tokens"),
        "output_tokens": _usage_cell(usage, usage_key, "output_tokens", "output tokens"),
        "total_tokens": _total_tokens_cell(usage, usage_key),
        "cost_usd": _usage_cell(usage, usage_key, "cost_usd", "cost"),
        "elapsed_seconds": _elapsed_cell(usage, usage_key, actions, action_source),
    }
    cells.update(_action_cells(actions, action_source, detail_note))
    credited_usage, credited_key, credited_note = _credited_step_usage(attempt)
    for metric, canonical, missing in (
        ("credited_step_input_tokens", "input_tokens", "input tokens"),
        ("credited_step_cost_usd", "cost_usd", "cost"),
    ):
        if credited_usage is None:
            cells[metric] = _unavailable("credited_step", credited_note or "no credited step")
            continue
        value, key_used = _usage_value(credited_usage, canonical)
        if value is None:
            cells[metric] = _unavailable(
                "credited_step",
                f"the credited step's usage ({credited_key}) records no {missing}",
            )
        else:
            note = f"read from the alias {key_used!r}" if key_used != canonical else None
            cells[metric] = Cell(value=value, source="credited_step", coverage="full", note=note)
    return cells


# --------------------------------------------------------------------------- #
# Rows
# --------------------------------------------------------------------------- #

#: The rows, in order: metric name and unit.
ROW_SPECS: tuple[tuple[str, str | None], ...] = (
    ("outcome", None),
    ("input_tokens", "tokens"),
    ("output_tokens", "tokens"),
    ("total_tokens", "tokens"),
    ("cost_usd", "usd"),
    ("elapsed_seconds", "seconds"),
    ("tool_calls", "calls"),
    ("successful_tool_calls", "calls"),
    ("tool_errors", "errors"),
    ("distinct_files_read", "files"),
    ("distinct_files_changed", "files"),
    ("repeated_reads", "reads"),
    ("failed_commands", "commands"),
    ("test_invocations", "invocations"),
    ("recovered_errors", "errors"),
    ("time_to_first_edit_seconds", "seconds"),
    ("credited_step_input_tokens", "tokens"),
    ("credited_step_cost_usd", "usd"),
)

#: The standing explanation of each row, before side-specific notes.
ROW_EXPLANATIONS: dict[str, str] = {
    "outcome": (
        "The outcome class of each attempt; categorical, so delta and delta_percent are null."
    ),
    "input_tokens": (
        "Whole-job usage only; the credited step's tokens are reported in"
        " credited_step_input_tokens and never added here."
    ),
    "output_tokens": (
        "Whole-job usage only; the credited step's tokens are reported in"
        " credited_step_input_tokens and never added here."
    ),
    "total_tokens": (
        "Whole-job usage only; summed from input and output tokens when no total was recorded."
    ),
    "cost_usd": (
        "Whole-job usage only, read as USD; the credited step's cost is"
        " reported in credited_step_cost_usd and never added here."
    ),
    "elapsed_seconds": (
        "Elapsed time from usage when recorded; otherwise the sum of event"
        " durations, only when every detailed event recorded one (the sum"
        " excludes time between events)."
    ),
    "tool_calls": "Every recorded detailed action, successful or not (attempts).",
    "successful_tool_calls": (
        "Detailed actions recorded as successful; an action with no recorded"
        " status counts in neither this row nor tool_errors."
    ),
    "tool_errors": (
        "Detailed actions recorded as failed; an action with no recorded status"
        " counts in neither this row nor successful_tool_calls."
    ),
    "distinct_files_read": (
        "Distinct normalized paths among read actions; a read with no recorded"
        " path makes the count partial (a lower bound)."
    ),
    "distinct_files_changed": (
        "Distinct normalized paths among edit actions; an edit with no recorded"
        " path makes the count partial (a lower bound)."
    ),
    "repeated_reads": (
        "Read actions beyond the first for each path (reads with paths minus"
        " distinct files read); a read with no recorded path makes it partial."
    ),
    "failed_commands": (
        "Failed command-class actions; failed test invocations appear in tool_errors, not here."
    ),
    "test_invocations": (
        "Test-class actions (invocations), not the number of individual tests"
        " run; a command-class tool running a test command (Bash with"
        " 'npm test', pytest, ...) counts here."
    ),
    "recovered_errors": (
        "Failed actions that a later action of the same class and target succeeded."
    ),
    "time_to_first_edit_seconds": (
        "From the earliest timestamped event to the first timestamped edit;"
        " unavailable without timestamps or when no edit was recorded."
    ),
    "credited_step_input_tokens": (
        "The credited step's own usage only; never added to the whole-job input_tokens row."
    ),
    "credited_step_cost_usd": (
        "The credited step's own usage only; never added to the whole-job cost_usd row."
    ),
}


def _row(metric: str, unit: str | None, left: Cell, right: Cell) -> dict[str, Any]:
    delta: float | int | None = None
    delta_percent: float | None = None
    delta_note: str | None = None
    if _is_number(left.value) and _is_number(right.value):
        delta = right.value - left.value
        if left.value != 0:
            delta_percent = delta / left.value * 100
        else:
            delta_note = (
                "the left baseline is zero, so a percentage delta is undefined"
                " (delta_percent is null)"
            )
    parts = [ROW_EXPLANATIONS[metric]]
    for side, cell in (("left", left), ("right", right)):
        if cell.note:
            parts.append(f"{side}: {cell.note}")
    if delta_note:
        parts.append(delta_note)
    return {
        "metric": metric,
        "unit": unit,
        "left": left.value,
        "right": right.value,
        "delta": delta,
        "delta_percent": delta_percent,
        "source": {"left": left.source, "right": right.source},
        "coverage": {"left": left.coverage, "right": right.coverage},
        "explanation": " ".join(parts),
    }


# --------------------------------------------------------------------------- #
# Documentation returned with the table
# --------------------------------------------------------------------------- #

_NOTES: tuple[str, ...] = (
    "Unavailable values are null, never 0; a recorded zero stays 0.",
    "delta = right - left; delta_percent = delta / left * 100, and is null when"
    " either side is unavailable or the left baseline is zero.",
    "Whole-job token and cost rows read only the attempt's own usage (usage,"
    " telemetry or metrics); credited-step usage appears only in the"
    " credited_step_* rows and never fills whole-job totals.",
    "Detailed-action metrics come from an attached trace or from detailed"
    " steps (each row's source says which); summary-only steps never fill"
    " them from counts.",
    "When a side has both an attached trace with events and detailed steps,"
    " the attached trace is used; a trace with no usable events falls back to"
    " the attempt's steps.",
    "Elapsed seconds falls back to summed event durations only when every"
    " detailed event recorded one; the sum excludes time between events.",
    "time_to_first_edit_seconds is measured from the earliest timestamped"
    " event to the first timestamped edit; without timestamps it is"
    " unavailable.",
    "recovered_errors counts failed actions that a later action of the same"
    " class and target succeeded.",
    "tool_calls counts attempts; successful_tool_calls and tool_errors count"
    " outcomes, and an action with no recorded status counts in neither.",
    "test_invocations counts test invocations (actions), not the number of"
    " individual tests run; failed_commands counts failed command-class"
    " actions only.",
    "File metrics count distinct normalized paths; reads or edits with no"
    " recorded path make them partial (a lower bound).",
    "duration_ms / elapsed_ms usage aliases are milliseconds, divided by 1000"
    " when read as elapsed_seconds; cost aliases are read as USD.",
)


def _action_mapping_doc() -> dict[str, Any]:
    return {
        "read": list(ACTION_ALIASES["read"]),
        "edit": list(ACTION_ALIASES["edit"]),
        "command": list(ACTION_ALIASES["command"]),
        "test": list(ACTION_ALIASES["test"]),
        "test_command_patterns": list(TEST_COMMAND_PATTERNS),
        "normalization": (
            "names are lowercased and runs of non-alphanumerics become '_'"
            " before alias matching (ReadFile -> readfile)"
        ),
        "command_content": (
            "a command-class action whose command line matches a test pattern"
            " (Bash running 'npm test', pytest, ...) is classified as 'test'"
        ),
        "unmatched": (
            "an action whose name matches no alias is class 'other': counted"
            " in tool_calls but in no per-action row"
        ),
    }


def _path_normalization_doc() -> dict[str, Any]:
    examples = ("./src//a.py", "src\\a.py", "src/./x/../a.py", "Src/A.py")
    return {
        "rules": (
            "backslashes are treated as forward slashes",
            "runs of slashes collapse to one",
            "dot segments ('.' and '..') are resolved lexically",
            "a leading './' is removed",
            "case is preserved: 'Src/A.py' and 'src/a.py' are different files",
        ),
        "examples": {raw: normalize_path(raw) for raw in examples},
    }


# --------------------------------------------------------------------------- #
# The comparison
# --------------------------------------------------------------------------- #


def compare_metrics(
    left: Any,
    right: Any,
    *,
    left_trace: Any = None,
    right_trace: Any = None,
) -> dict[str, Any]:
    """Two attempts side by side as a metric table with deltas and explanations.

    ``left`` / ``right`` are #122 normalized attempts or flat equivalents:
    ``{outcome: {outcome_class, status}, evidence_level, usage | telemetry |
    metrics: {...}, steps: [...]}``. ``left_trace`` / ``right_trace`` are #123
    normalized traces, attachments, validation results or bare event lists.

    Returns ``{rows, action_mapping, usage_aliases, path_normalization,
    notes}``. Each row is ``{metric, unit, left, right, delta, delta_percent,
    source: {left, right}, coverage: {left, right}, explanation}`` with
    ``delta = right - left``; unavailable values are ``None`` (never 0) and a
    zero left baseline makes ``delta_percent`` ``None`` with an explanation.
    """
    left_cells = _side_cells(left, left_trace)
    right_cells = _side_cells(right, right_trace)
    rows = [
        _row(metric, unit, left_cells[metric], right_cells[metric]) for metric, unit in ROW_SPECS
    ]
    return {
        "rows": rows,
        "action_mapping": _action_mapping_doc(),
        "usage_aliases": {key: list(keys) for key, keys in USAGE_ALIASES.items()},
        "path_normalization": _path_normalization_doc(),
        "notes": list(_NOTES),
    }
