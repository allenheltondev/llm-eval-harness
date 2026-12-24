"""Explain how two attempts differ in effort, cost and recovery (#124).

:func:`compare_metrics` turns two #122 normalized attempts (or a flat
equivalent) and optional #123 attached traces into a side-by-side metric
table. Every row carries its unit, both values, the delta (right - left), the
source of each value, how fully each side covers the metric, and a plain
sentence explaining the difference.

Rules the table keeps:

* **Unavailable is ``None``**, never 0. A real zero stays 0. A delta or
  percentage needs both sides; a percentage also needs a non-zero baseline.
* **Whole-job rows use whole-job usage only.** A credited step's usage
  (:func:`nimbus.agentjobs.trajectory.normalize_updraft_job`) appears only in
  the ``credited_step_*`` rows and never fills a whole-job total.
* **Detailed-action rows** (files, reads, commands, tests, recovery, time to
  first edit) come from detailed steps or attached trace events, and the row's
  source says which. Summary-only steps make them unavailable; they are never
  inferred from aggregate counts.
* **Attempts and successes are separate** (``tool_calls`` vs
  ``successful_tool_calls``), and **test invocations are not test counts**: a
  run of ``npm test`` is one invocation whatever it reports passing.
* **Partial coverage is stated.** A file metric where some read/edit events
  carry no path is ``partial`` (a lower bound), not complete.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

METRICS = (
    "outcome",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cost_usd",
    "elapsed_seconds",
    "tool_calls",
    "successful_tool_calls",
    "tool_errors",
    "distinct_files_read",
    "distinct_files_changed",
    "repeated_reads",
    "failed_commands",
    "test_invocations",
    "recovered_errors",
    "time_to_first_edit_seconds",
    "credited_step_input_tokens",
    "credited_step_cost_usd",
)

_UNITS = {
    "outcome": "class",
    "input_tokens": "tokens",
    "output_tokens": "tokens",
    "total_tokens": "tokens",
    "cost_usd": "USD",
    "elapsed_seconds": "seconds",
    "tool_calls": "calls",
    "successful_tool_calls": "calls",
    "tool_errors": "errors",
    "distinct_files_read": "files",
    "distinct_files_changed": "files",
    "repeated_reads": "reads",
    "failed_commands": "commands",
    "test_invocations": "invocations",
    "recovered_errors": "errors",
    "time_to_first_edit_seconds": "seconds",
    "credited_step_input_tokens": "tokens",
    "credited_step_cost_usd": "USD",
}

_LABELS = {
    "outcome": "outcome",
    "input_tokens": "input tokens",
    "output_tokens": "output tokens",
    "total_tokens": "total tokens",
    "cost_usd": "cost",
    "elapsed_seconds": "elapsed time",
    "tool_calls": "tool calls (attempts)",
    "successful_tool_calls": "successful tool calls",
    "tool_errors": "tool errors",
    "distinct_files_read": "distinct files read",
    "distinct_files_changed": "distinct files changed",
    "repeated_reads": "repeated reads",
    "failed_commands": "failed commands",
    "test_invocations": "test invocations",
    "recovered_errors": "recovered errors",
    "time_to_first_edit_seconds": "time to first edit",
    "credited_step_input_tokens": "credited-step input tokens",
    "credited_step_cost_usd": "credited-step cost",
}

#: Canonical usage field -> accepted names, in order of preference.
USAGE_ALIASES: dict[str, tuple[str, ...]] = {
    "input_tokens": ("input_tokens", "prompt_tokens", "inputTokens", "promptTokens", "input"),
    "output_tokens": (
        "output_tokens",
        "completion_tokens",
        "outputTokens",
        "completionTokens",
        "output",
    ),
    "total_tokens": ("total_tokens", "totalTokens", "tokens"),
    "cost_usd": ("cost_usd", "total_cost", "costUsd", "totalCost", "cost"),
    "duration_ms": ("duration_ms", "durationMs", "elapsed_ms", "elapsedMs", "total_duration_ms"),
    "elapsed_seconds": ("elapsed_seconds", "duration_seconds", "elapsed_s", "duration_s"),
    "tool_calls": ("tool_calls", "toolCalls", "tool_call_count"),
    "tool_errors": ("tool_errors", "toolErrors", "tool_error_count"),
}

#: Tool name (lower-cased, separators removed) -> action.
_READ_NAMES = frozenset(
    {"read", "readfile", "readfiles", "viewfile", "openfile", "fsread", "cat", "readtextfile"}
)
_EDIT_NAMES = frozenset(
    {
        "edit",
        "editfile",
        "write",
        "writefile",
        "create",
        "createfile",
        "strreplace",
        "strreplaceeditor",
        "strreplacebasededittool",
        "multiedit",
        "applypatch",
        "patch",
        "notebookedit",
        "fswrite",
        "replace",
        "insert",
        "update",
        "updatefile",
    }
)
_COMMAND_NAMES = frozenset(
    {
        "bash",
        "shell",
        "sh",
        "runcommand",
        "executebash",
        "exec",
        "terminal",
        "command",
        "run",
        "runshellcommand",
        "execcommand",
        "executecommand",
        "powershell",
        "cmd",
    }
)
_TEST_NAMES = frozenset({"test", "tests", "runtests", "runtest", "pytest", "testrun"})
#: A command whose text matches is a test invocation.
_TEST_COMMAND_RE = re.compile(
    r"(?:^|[\s;&|(])(?:"
    r"pytest|py\.test|vitest|jest|mocha|rspec|phpunit|tox|nosetests|"
    r"python3?\s+-m\s+(?:pytest|unittest)|"
    r"(?:npm|yarn|pnpm|bun)\s+(?:run\s+)?test(?::\S+)?|"
    r"(?:go|cargo|dotnet|mvn|gradle|gradlew|\./gradlew|mix|swift|flutter|deno)\s+test|"
    r"(?:make|just)\s+(?:test|check)"
    r")(?=$|[\s;&|)])",
    re.IGNORECASE,
)
_EDITOR_VIEW = frozenset({"view", "read", "cat", "open"})

_FAILED = frozenset(
    {"error", "failed", "failure", "fail", "errored", "timeout", "timed_out", "denied", "rejected"}
)
_SUCCEEDED = frozenset({"success", "succeeded", "ok", "completed", "passed", "done", "finished"})

ACTION_MAPPING: dict[str, Any] = {
    "read": sorted(_READ_NAMES),
    "edit": sorted(_EDIT_NAMES),
    "command": sorted(_COMMAND_NAMES),
    "test": sorted(_TEST_NAMES),
    "name_normalization": "Names are lower-cased and '_', '-', '.', ' ' are removed "
    "(ReadFile == read_file == readfile).",
    "editor_tools": "str_replace_editor maps by its `command` input: view -> read, "
    "anything else (create, str_replace, insert) -> edit.",
    "test_command_pattern": _TEST_COMMAND_RE.pattern,
    "test_commands": "A command-type action whose command text matches the pattern "
    "(npm test, npm run test, pytest, python -m pytest, go test, cargo test, make test, "
    "vitest, jest, ...) is a test invocation. It is also a command, so a failed one "
    "counts in failed_commands.",
    "other": "Any other tool counts as a tool call only.",
    "type_field": "A trace event's `type`/`action` is mapped the same way as a tool name.",
}

PATH_NORMALIZATION: list[str] = [
    "Backslashes become forward slashes.",
    "Repeated slashes collapse and a trailing slash is dropped.",
    "'.' segments are removed ('./src//a.py' == 'src/a.py').",
    "'..' segments are resolved lexically; leading '..' that cannot be resolved is kept.",
    "Case is preserved: 'Src/A.py' and 'src/a.py' are different files.",
    "Absolute paths stay absolute and are not rewritten relative to a workspace.",
]

_NOTES = [
    "Unavailable values are null, never 0; a delta needs both sides.",
    "Whole-job token and cost rows use whole-job usage only. Credited-step usage "
    "appears only in the credited_step_* rows.",
    "Detailed-action rows come from detailed steps or an attached trace and are "
    "unavailable for summary-only steps; they are never inferred from counts.",
    "tool_calls counts attempts; successful_tool_calls counts those that succeeded.",
    "test_invocations counts how many times tests were run, not how many tests ran or passed.",
    "File metrics are partial (a lower bound) when some read/edit events lack a path.",
]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _number(value: Any) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value < 0 or value in (float("inf"),):
        return None
    return value


def normalize_path(path: Any) -> str | None:
    """Canonical form of a file path; ``None`` when there is no usable path."""
    if not isinstance(path, str):
        return None
    text = path.strip().replace("\\", "/")
    if not text:
        return None
    absolute = text.startswith("/")
    drive = ""
    match = re.match(r"^([A-Za-z]:)(/|$)", text)
    if match:
        drive = match.group(1)
        text = text[len(drive) :]
        absolute = text.startswith("/")
    parts: list[str] = []
    for segment in text.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if parts and parts[-1] != "..":
                parts.pop()
            elif not absolute:
                parts.append("..")
            continue
        parts.append(segment)
    joined = "/".join(parts)
    if drive or absolute:
        joined = f"{drive}/{joined}"
    return joined or None


def _kind_key(name: Any) -> str:
    return re.sub(r"[\s_.\-]", "", str(name or "")).lower()


def _first_text(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _parse_time(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        return stamp.timestamp()
    return None


# --------------------------------------------------------------------------- #
# Events
# --------------------------------------------------------------------------- #

_PATH_KEYS = ("path", "file_path", "filepath", "file", "filename")


def _event_from(raw: Mapping[str, Any]) -> dict[str, Any]:
    """One step/trace event as ``{kind, path, command, key, status, ...}``."""
    inputs = raw.get("input") if isinstance(raw.get("input"), Mapping) else {}
    name = _first_text(raw, ("type", "action", "name", "tool"))
    key = _kind_key(name)
    command_text = _first_text(inputs, ("command", "cmd", "script")) or _first_text(
        raw, ("command", "cmd")
    )
    editor_command = _kind_key(inputs.get("command")) if key in ("strreplaceeditor",) else ""
    if key in ("strreplaceeditor", "strreplacebasededittool"):
        kind = "read" if editor_command in _EDITOR_VIEW else "edit"
        command_text = None
    elif key in _READ_NAMES:
        kind = "read"
    elif key in _EDIT_NAMES:
        kind = "edit"
    elif key in _TEST_NAMES:
        kind = "test"
    elif key in _COMMAND_NAMES:
        kind = "command"
    else:
        kind = "other"
    target = _first_text(raw, ("target",))
    if kind == "command":
        command_text = command_text or target
        if command_text and _TEST_COMMAND_RE.search(command_text):
            kind = "test"
    path = None
    if kind in ("read", "edit"):
        path = normalize_path(
            _first_text(inputs, _PATH_KEYS) or _first_text(raw, _PATH_KEYS) or target
        )
        target_key = path
    else:
        text = command_text or target or _first_text(inputs, _PATH_KEYS)
        target_key = " ".join(text.split()) if text else None
    status = raw.get("status")
    status_key = str(status).strip().lower() if isinstance(status, str) else None
    error = raw.get("error")
    if raw.get("is_error") is True or raw.get("isError") is True:
        error = error or True
    if error or status_key in _FAILED:
        outcome = "failed"
    elif status_key in _SUCCEEDED:
        outcome = "success"
    elif status_key is None and "error" in raw:
        outcome = "success"  # a recorded call whose error field is empty
    else:
        outcome = "unknown"
    duration = _number(raw.get("duration_ms"))
    return {
        "kind": kind,
        "name": name,
        "path": path,
        "target": target_key,
        "outcome": outcome,
        "time": _parse_time(raw.get("timestamp") or raw.get("started_at") or raw.get("time")),
        "duration_ms": duration,
    }


def _is_event_like(step: Any) -> bool:
    if not isinstance(step, Mapping):
        return False
    return step.get("kind") == "tool_call" or any(
        isinstance(step.get(key), str) and step.get(key).strip()
        for key in ("type", "action", "name", "tool")
    )


def _trace_events(trace: Any) -> list[Mapping[str, Any]] | None:
    if trace is None:
        return None
    events: Any = trace
    if isinstance(trace, Mapping):
        inner = trace.get("trace") if isinstance(trace.get("trace"), Mapping) else trace
        events = inner.get("events")
    if not isinstance(events, list):
        return None
    clean = [event for event in events if isinstance(event, Mapping)]
    return clean or None


def _detailed_events(
    attempt: Mapping[str, Any], trace: Any
) -> tuple[list[dict[str, Any]] | None, str, str]:
    """``(events, source, reason)``; events ``None`` when no detail exists."""
    steps = attempt.get("steps")
    steps = steps if isinstance(steps, list) else []
    if steps and all(_is_event_like(step) for step in steps):
        return [_event_from(step) for step in steps], "steps", ""
    traced = _trace_events(trace)
    if traced:
        return [_event_from(event) for event in traced], "trace", ""
    if steps:
        return None, "unavailable", "its steps are summaries without per-action detail"
    return None, "unavailable", "it recorded no steps and no trace was attached"


# --------------------------------------------------------------------------- #
# Per-side values
# --------------------------------------------------------------------------- #


class _Value:
    __slots__ = ("value", "source", "coverage", "reason")

    def __init__(
        self,
        value: Any = None,
        source: str = "unavailable",
        coverage: str = "unavailable",
        reason: str = "",
    ) -> None:
        self.value = value
        self.source = source
        self.coverage = coverage if value is not None else "unavailable"
        self.reason = reason


def _unavailable(reason: str) -> _Value:
    return _Value(reason=reason)


def _usage_of(attempt: Mapping[str, Any]) -> Mapping[str, Any] | None:
    for key in ("usage", "telemetry", "metrics"):
        value = attempt.get(key)
        if isinstance(value, Mapping) and value:
            return value
    return None


def canonical_usage(usage: Mapping[str, Any] | None) -> dict[str, Any]:
    """Usage with its aliases mapped to canonical names (``None`` when absent)."""
    out: dict[str, Any] = {name: None for name in USAGE_ALIASES}
    if not isinstance(usage, Mapping):
        return out
    for name, aliases in USAGE_ALIASES.items():
        for alias in aliases:
            number = _number(usage.get(alias))
            if number is not None:
                out[name] = number
                break
    return out


def _credited_step(attempt: Mapping[str, Any]) -> Mapping[str, Any] | None:
    steps = attempt.get("steps")
    steps = steps if isinstance(steps, list) else []
    for step in steps:
        if isinstance(step, Mapping) and step.get("credited") is True:
            return step
    credited = attempt.get("credited_step")
    if isinstance(credited, Mapping):
        index = credited.get("index")
        if isinstance(index, int) and 0 <= index < len(steps) and isinstance(steps[index], Mapping):
            return steps[index]
    return None


def _outcome_value(attempt: Mapping[str, Any]) -> _Value:
    outcome = attempt.get("outcome")
    if isinstance(outcome, Mapping):
        label = outcome.get("outcome_class") or outcome.get("status")
    else:
        label = outcome if isinstance(outcome, str) else None
    if not label:
        return _unavailable("no outcome was recorded")
    return _Value(str(label), "outcome", "full")


def _side(attempt: Any, trace: Any) -> dict[str, _Value]:
    attempt = attempt if isinstance(attempt, Mapping) else {}
    values: dict[str, _Value] = {"outcome": _outcome_value(attempt)}

    whole = canonical_usage(_usage_of(attempt))
    has_usage = _usage_of(attempt) is not None
    no_usage = "no whole-job usage was recorded"

    def from_usage(name: str) -> _Value:
        if whole[name] is None:
            return _unavailable(no_usage if not has_usage else f"usage has no {name}")
        return _Value(whole[name], "usage", "full")

    values["input_tokens"] = from_usage("input_tokens")
    values["output_tokens"] = from_usage("output_tokens")
    if whole["total_tokens"] is not None:
        values["total_tokens"] = _Value(whole["total_tokens"], "usage", "full")
    elif whole["input_tokens"] is not None and whole["output_tokens"] is not None:
        values["total_tokens"] = _Value(
            whole["input_tokens"] + whole["output_tokens"], "usage (input + output)", "full"
        )
    else:
        values["total_tokens"] = _unavailable(
            no_usage if not has_usage else "usage has no total, or no input and output to add"
        )
    values["cost_usd"] = from_usage("cost_usd")

    events, source, reason = _detailed_events(attempt, trace)
    detail_reason = f"{reason}" if events is None else ""

    # Elapsed: whole-job duration first; summed event durations only if complete.
    if whole["duration_ms"] is not None:
        values["elapsed_seconds"] = _Value(whole["duration_ms"] / 1000, "usage", "full")
    elif whole["elapsed_seconds"] is not None:
        values["elapsed_seconds"] = _Value(whole["elapsed_seconds"], "usage", "full")
    elif events and all(event["duration_ms"] is not None for event in events):
        values["elapsed_seconds"] = _Value(
            sum(event["duration_ms"] for event in events) / 1000,
            f"{source} (summed durations)",
            "full",
        )
    elif events:
        values["elapsed_seconds"] = _unavailable(
            "no whole-job duration, and some events have no duration to sum"
        )
    else:
        values["elapsed_seconds"] = _unavailable(
            no_usage if not has_usage else "usage has no duration"
        )

    # Tool calls and errors: whole-job usage first, else detailed events.
    for name in ("tool_calls", "tool_errors"):
        if whole[name] is not None:
            values[name] = _Value(whole[name], "usage", "full")
    if events is not None:
        failed = sum(1 for event in events if event["outcome"] == "failed")
        succeeded = sum(1 for event in events if event["outcome"] == "success")
        unknown = len(events) - failed - succeeded
        status_partial = "partial" if unknown else "full"
        status_reason = f"{unknown} event(s) have no recorded status" if unknown else ""
        values.setdefault("tool_calls", _Value(len(events), source, "full"))
        values.setdefault("tool_errors", _Value(failed, source, status_partial, status_reason))
        values["successful_tool_calls"] = _Value(succeeded, source, status_partial, status_reason)
    else:
        for name in ("tool_calls", "tool_errors"):
            values.setdefault(name, _unavailable(f"{no_usage}, and {detail_reason}"))
        values["successful_tool_calls"] = _unavailable(detail_reason)

    if events is None:
        for name in (
            "distinct_files_read",
            "distinct_files_changed",
            "repeated_reads",
            "failed_commands",
            "test_invocations",
            "recovered_errors",
            "time_to_first_edit_seconds",
        ):
            values[name] = _unavailable(detail_reason)
    else:
        values.update(_action_values(attempt, events, source))

    credited = _credited_step(attempt)
    step_usage = canonical_usage(credited.get("usage")) if credited else None
    for name, field in (
        ("credited_step_input_tokens", "input_tokens"),
        ("credited_step_cost_usd", "cost_usd"),
    ):
        if credited is None:
            values[name] = _unavailable("no step is marked as credited")
        elif step_usage and step_usage[field] is not None:
            values[name] = _Value(step_usage[field], "credited step usage", "full")
        else:
            values[name] = _unavailable(f"the credited step recorded no {field}")
    return values


def _action_values(
    attempt: Mapping[str, Any], events: list[dict[str, Any]], source: str
) -> dict[str, _Value]:
    out: dict[str, _Value] = {}

    def coverage(missing: int, unknown: int, label: str) -> tuple[str, str]:
        problems = []
        if missing:
            problems.append(f"{missing} {label} event(s) have no path")
        if unknown:
            problems.append(f"{unknown} {label} event(s) have no recorded status")
        return ("partial" if problems else "full", "; ".join(problems))

    for metric, kind in (("distinct_files_read", "read"), ("distinct_files_changed", "edit")):
        # A failed read or edit did not read or change a file.
        of_kind = [e for e in events if e["kind"] == kind and e["outcome"] != "failed"]
        paths = {e["path"] for e in of_kind if e["path"]}
        cov, why = coverage(
            sum(1 for e in of_kind if not e["path"]),
            sum(1 for e in of_kind if e["outcome"] == "unknown"),
            kind,
        )
        out[metric] = _Value(len(paths), source, cov, why)

    reads = [e for e in events if e["kind"] == "read" and e["outcome"] != "failed"]
    with_path = [e for e in reads if e["path"]]
    cov, why = coverage(
        len(reads) - len(with_path), sum(1 for e in reads if e["outcome"] == "unknown"), "read"
    )
    out["repeated_reads"] = _Value(
        len(with_path) - len({e["path"] for e in with_path}), source, cov, why
    )

    commands = [e for e in events if e["kind"] in ("command", "test")]
    out["failed_commands"] = _Value(
        sum(1 for e in commands if e["outcome"] == "failed"),
        source,
        "partial" if any(e["outcome"] == "unknown" for e in commands) else "full",
        "some commands have no recorded status"
        if any(e["outcome"] == "unknown" for e in commands)
        else "",
    )
    out["test_invocations"] = _Value(sum(1 for e in events if e["kind"] == "test"), source, "full")

    # A failed action later succeeded with the same type and target.
    recovered = 0
    untargeted = 0
    for index, event in enumerate(events):
        if event["outcome"] != "failed":
            continue
        if event["target"] is None:
            untargeted += 1
            continue
        if any(
            later["outcome"] == "success"
            and later["kind"] == event["kind"]
            and later["target"] == event["target"]
            for later in events[index + 1 :]
        ):
            recovered += 1
    out["recovered_errors"] = _Value(
        recovered,
        source,
        "partial" if untargeted else "full",
        f"{untargeted} failed event(s) have no target to match a retry against"
        if untargeted
        else "",
    )

    out["time_to_first_edit_seconds"] = _time_to_first_edit(attempt, events, source)
    return out


def _time_to_first_edit(
    attempt: Mapping[str, Any], events: list[dict[str, Any]], source: str
) -> _Value:
    first_edit = next((e for e in events if e["kind"] == "edit" and e["outcome"] != "failed"), None)
    if first_edit is None:
        return _unavailable("no edit was recorded")
    if first_edit["time"] is None:
        return _unavailable("the first edit has no timestamp")
    start = None
    for key in ("started_at", "start_time", "start"):
        start = _parse_time(attempt.get(key))
        if start is not None:
            break
    cov, why = "full", ""
    if start is None:
        stamps = [e["time"] for e in events if e["time"] is not None]
        start = min(stamps)
        if events[0]["time"] is None:
            cov, why = "partial", "the first event has no timestamp, so the start is approximate"
    if start > first_edit["time"]:
        return _unavailable("the first edit is timestamped before the start")
    return _Value(round(first_edit["time"] - start, 6), source, cov, why)


# --------------------------------------------------------------------------- #
# The table
# --------------------------------------------------------------------------- #


def _delta(left: Any, right: Any) -> tuple[Any, Any]:
    if isinstance(left, str) or isinstance(right, str) or left is None or right is None:
        return None, None
    delta = right - left
    if isinstance(delta, float):
        delta = round(delta, 9)
    percent = None if left == 0 else round(delta / left * 100, 6)
    return delta, percent


def _fmt(metric: str, value: Any) -> str:
    unit = _UNITS[metric]
    if unit == "USD":
        return f"${value:g}"
    if unit == "seconds":
        return f"{value:g} s"
    return f"{value:g}"


def _explain(metric: str, left: _Value, right: _Value, delta: Any, percent: Any) -> str:
    label = _LABELS[metric]
    parts: list[str] = []
    if metric == "outcome":
        if left.value is None or right.value is None:
            parts.append("An outcome is missing on at least one side.")
        elif left.value == right.value:
            parts.append(f"Both attempts ended as {left.value}.")
        else:
            parts.append(f"The outcome changed from {left.value} (left) to {right.value} (right).")
    elif left.value is None and right.value is None:
        parts.append(f"Neither side has {label}; no comparison is possible.")
    elif left.value is None or right.value is None:
        side = "left" if left.value is None else "right"
        parts.append(
            f"{label.capitalize()} is unavailable on the {side} side, so no delta is shown."
        )
    elif delta == 0:
        parts.append(f"Same {label} on both sides ({_fmt(metric, left.value)}).")
    else:
        direction = "more" if delta > 0 else "less"
        text = f"Right has {_fmt(metric, abs(delta))} {direction} {label} than left"
        if percent is not None:
            text += f" ({percent:+.1f}%)"
        parts.append(text + ".")
    if (
        metric != "outcome"
        and left.value is not None
        and right.value is not None
        and left.value == 0
    ):
        parts.append("The left value is 0 (zero baseline), so a percent change is undefined.")
    for side, value in (("left", left), ("right", right)):
        if value.value is None and value.reason and metric != "outcome":
            parts.append(f"{side.capitalize()}: {value.reason}.")
        if value.coverage == "partial" and value.reason:
            parts.append(f"{side.capitalize()} is partial: {value.reason}.")
    if metric.startswith("credited_step_"):
        parts.append("Credited step only; it is not the whole job's usage.")
    return " ".join(parts)


def compare_metrics(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    *,
    left_trace: Any = None,
    right_trace: Any = None,
) -> dict[str, Any]:
    """The side-by-side metric table for two attempts (delta = right - left)."""
    sides = (_side(left, left_trace), _side(right, right_trace))
    rows = []
    for metric in METRICS:
        a, b = sides[0][metric], sides[1][metric]
        delta, percent = _delta(a.value, b.value)
        rows.append(
            {
                "metric": metric,
                "unit": _UNITS[metric],
                "left": a.value,
                "right": b.value,
                "delta": delta,
                "delta_percent": percent,
                "source": {"left": a.source, "right": b.source},
                "coverage": {"left": a.coverage, "right": b.coverage},
                "explanation": _explain(metric, a, b, delta, percent),
            }
        )
    return {
        "rows": rows,
        "action_mapping": ACTION_MAPPING,
        "usage_aliases": {name: list(aliases) for name, aliases in USAGE_ALIASES.items()},
        "path_normalization": list(PATH_NORMALIZATION),
        "notes": list(_NOTES),
    }
