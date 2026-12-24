"""Explain the differences between two attempts: effort, cost and recovery (#124).

:func:`compare_metrics` builds a metric table from two #122 normalized attempts
(or flat equivalents) and, optionally, #123 attached traces. Every row carries
its unit, both values, the delta (right - left), where each value came from,
how much of the attempt it covers and a plain-language explanation.

Rules the table follows:

* A value that was not recorded is ``None`` -- never ``0`` -- and its delta and
  percentage are ``None``. A real zero stays ``0``; against a zero baseline the
  percentage is ``None`` and the explanation says so.
* Whole-job token and cost rows read whole-job usage only. The credited step's
  own usage appears in the ``credited_step_*`` rows and never fills a whole-job
  total.
* Detailed-action metrics (files, reads, commands, tests, recovery, time to
  first edit) come from detailed steps or an attached trace; ``source`` says
  which. Summary-only steps make them unavailable. They are never inferred from
  counts.
* Attempts are kept apart from successful actions, and test invocations from
  test counts (pass/fail totals are not read here at all).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

#: Unmapped tool names are classified ``other``; they still count as tool calls.
ACTIONS = ("read", "edit", "command", "test")

_ACTION_ALIASES: dict[str, tuple[str, ...]] = {
    "read": ("read", "ReadFile", "read_file", "view", "view_file", "open_file", "cat", "Read"),
    "edit": (
        "edit", "Edit", "write", "Write", "WriteFile", "write_file", "edit_file", "MultiEdit",
        "str_replace", "str_replace_based_edit_tool", "apply_patch", "create_file",
        "NotebookEdit", "insert",
    ),
    "command": ("command", "Bash", "bash", "shell", "sh", "run", "run_command", "exec",
                "execute_bash", "terminal"),
    "test": ("test", "run_tests", "run_test", "pytest", "unittest"),
}

#: ``str_replace_editor`` is one tool for both reading and editing; its own
#: ``command`` argument decides.
_EDITOR_TOOLS = ("str_replace_editor",)
_EDITOR_READ_COMMANDS = ("view",)

_TEST_COMMAND_PATTERNS = (
    r"(?:^|[\s;&|(])(?:pytest|py\.test|tox|vitest|jest|nosetests|rspec|phpunit)\b",
    r"\b(?:npm|yarn|pnpm|bun)\s+(?:run\s+)?test\b",
    r"\b(?:go|cargo|dotnet|mvn|gradle|gradlew|swift|mix|make)\s+test\b",
    r"\bpython[\d.]*\s+-m\s+(?:pytest|unittest)\b",
)
_TEST_RE = re.compile("|".join(_TEST_COMMAND_PATTERNS))

#: canonical key -> ((alias, multiplier to canonical unit), ...)
_USAGE_ALIASES: dict[str, tuple[tuple[str, float], ...]] = {
    "input_tokens": (("input_tokens", 1), ("prompt_tokens", 1), ("tokens_in", 1),
                     ("input", 1)),
    "output_tokens": (("output_tokens", 1), ("completion_tokens", 1), ("tokens_out", 1),
                      ("output", 1)),
    "total_tokens": (("total_tokens", 1), ("tokens", 1), ("token_count", 1)),
    "cost_usd": (("cost_usd", 1), ("total_cost", 1), ("cost", 1), ("total_cost_usd", 1)),
    "elapsed_seconds": (("elapsed_seconds", 1), ("duration_seconds", 1), ("elapsed_s", 1),
                        ("duration_s", 1), ("elapsed_ms", 0.001), ("duration_ms", 0.001),
                        ("latency_ms", 0.001)),
    "tool_calls": (("tool_calls", 1), ("tool_call_count", 1), ("num_tool_calls", 1)),
    "tool_errors": (("tool_errors", 1), ("tool_error_count", 1), ("num_tool_errors", 1)),
}
_USAGE_KEYS = ("usage", "telemetry", "metrics")

_FAILED_STATUSES = frozenset({"error", "errored", "failed", "failure", "fail", "timeout",
                              "timed_out", "cancelled"})

# Row order is part of the contract.
_ROWS: tuple[tuple[str, str], ...] = (
    ("outcome", "class"),
    ("input_tokens", "tokens"),
    ("output_tokens", "tokens"),
    ("total_tokens", "tokens"),
    ("cost_usd", "usd"),
    ("elapsed_seconds", "seconds"),
    ("tool_calls", "calls"),
    ("successful_tool_calls", "calls"),
    ("tool_errors", "calls"),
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

_DESCRIPTIONS = {
    "outcome": "Outcome class of the attempt",
    "input_tokens": "Whole-job input tokens",
    "output_tokens": "Whole-job output tokens",
    "total_tokens": "Whole-job total tokens (as recorded, not summed from input and output)",
    "cost_usd": "Whole-job cost",
    "elapsed_seconds": "Elapsed time",
    "tool_calls": "Tool calls attempted, successful or not",
    "successful_tool_calls": "Tool calls that succeeded (attempts minus failures)",
    "tool_errors": "Tool calls that failed",
    "distinct_files_read": "Distinct files read by successful reads (normalized paths)",
    "distinct_files_changed": "Distinct files changed by successful edits (normalized paths)",
    "repeated_reads": "Successful reads of a file that was already read",
    "failed_commands": "Shell commands, including test runs, that failed",
    "test_invocations": "Times a test run was started (not the number of tests that ran)",
    "recovered_errors": "Failed actions followed by a later success of the same type and target",
    "time_to_first_edit_seconds": "Time from the first event to the first successful edit",
    "credited_step_input_tokens": "Input tokens of the credited step only (not the whole job)",
    "credited_step_cost_usd": "Cost of the credited step only (not the whole job)",
}


# --------------------------------------------------------------------------- #
# Normalization helpers
# --------------------------------------------------------------------------- #


def _num(value: Any) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def normalize_path(path: Any) -> str | None:
    """``./src//a.py`` and ``src\\a.py`` -> ``src/a.py``. Case is preserved."""
    if not isinstance(path, str) or not path.strip():
        return None
    text = path.strip().replace("\\", "/")
    absolute = text.startswith("/")
    drive = ""
    match = re.match(r"^([A-Za-z]:)(/|$)", text)
    if match:
        drive, text = match.group(1), text[2:]
        absolute = True
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts and parts[-1] != "..":
                parts.pop()
            elif not absolute:
                parts.append("..")
            continue
        parts.append(part)
    joined = "/".join(parts)
    if drive:
        return f"{drive}/{joined}"
    if absolute:
        return f"/{joined}"
    return joined or None


def _alias_key(name: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


_ALIAS_LOOKUP = {
    _alias_key(alias): action for action, aliases in _ACTION_ALIASES.items() for alias in aliases
}
_EDITOR_KEYS = {_alias_key(name) for name in _EDITOR_TOOLS}


def _usage_values(attempt: Mapping[str, Any], *, nested: Mapping[str, Any] | None = None):
    """Canonical whole-job usage: ``{key: (value, source_key)}``."""
    found: dict[str, tuple[float | int, str]] = {}
    holder = nested if nested is not None else attempt
    for source_key in _USAGE_KEYS:
        block = holder.get(source_key)
        if not isinstance(block, Mapping):
            continue
        for canonical, aliases in _USAGE_ALIASES.items():
            if canonical in found:
                continue
            for alias, factor in aliases:
                value = _num(block.get(alias))
                if value is not None:
                    converted = value * factor if factor != 1 else value
                    found[canonical] = (round(converted, 6) if factor != 1 else converted,
                                        source_key)
                    break
    return found


def _outcome_of(attempt: Mapping[str, Any]) -> str | None:
    outcome = attempt.get("outcome")
    if isinstance(outcome, str):
        return outcome
    if isinstance(outcome, Mapping):
        return outcome.get("outcome_class") or outcome.get("status")
    return attempt.get("outcome_class")


def _parse_time(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _first(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if mapping.get(key) is not None:
            return mapping[key]
    return None


def _argument(raw: Mapping[str, Any]) -> Mapping[str, Any]:
    for key in ("input", "arguments", "args", "parameters"):
        if isinstance(raw.get(key), Mapping):
            return raw[key]
    return {}


def _is_failed(raw: Mapping[str, Any]) -> bool:
    status = raw.get("status")
    if isinstance(status, str) and status.strip().lower() in _FAILED_STATUSES:
        return True
    if raw.get("error"):
        return True
    if raw.get("is_error") is True:
        return True
    for key in ("exit_code", "returncode"):
        code = _num(raw.get(key))
        if code is not None and code != 0:
            return True
    return False


def _classify_event(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    """One recorded action as ``{type, target, path, failed, ...}``.

    ``None`` when the record names no action at all (a summary step).
    """
    args = _argument(raw)
    name = _first(raw, ("type", "action", "tool", "tool_name", "name"))
    kind = _alias_key(name) if name is not None else None
    if kind is None and raw.get("kind") is not None and _alias_key(raw["kind"]) in _ALIAS_LOOKUP:
        kind = _alias_key(raw["kind"])
    if kind is None:
        return None
    command = _first(raw, ("command",)) or _first(args, ("command", "cmd"))
    command = " ".join(command.split()) if isinstance(command, str) else None
    path_value = _first(raw, ("path", "file_path", "filepath", "file")) or _first(
        args, ("path", "file_path", "filepath", "file", "filename")
    )
    target_value = raw.get("target")

    action: str
    if kind in _EDITOR_KEYS:
        editor_command = str(args.get("command") or raw.get("command") or "").lower()
        action = "read" if editor_command in _EDITOR_READ_COMMANDS else "edit"
        command = None
    else:
        action = _ALIAS_LOOKUP.get(kind, "other")
    if action == "command" and command is None and isinstance(target_value, str):
        command = " ".join(target_value.split())
    if action == "command" and command and _TEST_RE.search(command):
        action = "test"

    if action in ("read", "edit"):
        path = normalize_path(path_value if path_value is not None else target_value)
        target = path
    else:
        path = None
        if action == "test" and command is None and isinstance(target_value, str):
            command = " ".join(target_value.split())
        target = command or (
            normalize_path(path_value) if path_value is not None else None
        ) or (target_value if isinstance(target_value, str) and target_value.strip() else None)
    duration = _num(raw.get("duration_ms"))
    return {
        "type": action,
        "target": target,
        "path": path,
        "failed": _is_failed(raw),
        "duration_ms": duration,
        "timestamp": _parse_time(raw.get("timestamp")),
    }


def _trace_events(trace: Any) -> list[Any] | None:
    if trace is None:
        return None
    if isinstance(trace, list):
        return trace
    if isinstance(trace, Mapping):
        if isinstance(trace.get("events"), list):
            return trace["events"]
        inner = trace.get("trace")
        if isinstance(inner, Mapping) and isinstance(inner.get("events"), list):
            return inner["events"]
    return None


def _detail(attempt: Mapping[str, Any], trace: Any) -> dict[str, Any]:
    """Detailed events for one side: ``{events, source, complete}`` or no events."""
    events = _trace_events(trace)
    if events is not None:
        parsed = [_classify_event(e) if isinstance(e, Mapping) else None for e in events]
        got = [p for p in parsed if p is not None]
        if got:
            return {"events": got, "source": "trace", "partial": len(got) != len(parsed)}
    steps = attempt.get("steps")
    if isinstance(steps, list):
        parsed = [_classify_event(s) if isinstance(s, Mapping) else None for s in steps]
        got = [p for p in parsed if p is not None]
        if got:
            return {"events": got, "source": "steps", "partial": len(got) != len(parsed)}
    return {"events": [], "source": None, "partial": False}


# --------------------------------------------------------------------------- #
# Per-side metric values
# --------------------------------------------------------------------------- #


def _cell(value, source=None, coverage="full", note=None):
    if value is None:
        return {"value": None, "source": "unavailable", "coverage": "unavailable", "note": note}
    return {"value": value, "source": source, "coverage": coverage, "note": note}


def _credited_usage(attempt: Mapping[str, Any]) -> dict[str, tuple[float | int, str]]:
    for step in attempt.get("steps") or []:
        if isinstance(step, Mapping) and step.get("credited") is True:
            return _usage_values(step, nested=step)
    return {}


def _side_cells(attempt: Mapping[str, Any], trace: Any) -> dict[str, dict[str, Any]]:
    attempt = attempt if isinstance(attempt, Mapping) else {}
    usage = _usage_values(attempt)
    cells: dict[str, dict[str, Any]] = {}

    outcome = _outcome_of(attempt)
    cells["outcome"] = _cell(outcome, "attempt.outcome")
    for key in ("input_tokens", "output_tokens", "total_tokens", "cost_usd"):
        value, src = usage.get(key, (None, None))
        cells[key] = _cell(value, src, note=None if value is not None else
                           "not recorded in whole-job usage")

    detail = _detail(attempt, trace)
    events = detail["events"]
    src = detail["source"]
    has = bool(events)
    mixed = detail["partial"]
    none_note = "no detailed steps or attached trace (summary only)"

    def detailed(value, *, partial=False, note=None):
        if not has:
            return _cell(None, note=none_note)
        coverage = "partial" if (partial or mixed) else "full"
        if mixed and note is None:
            note = "some steps carry no action detail"
        return _cell(value, src, coverage, note)

    # Elapsed: whole-job value, else summed durations when every event has one.
    elapsed, elapsed_src = usage.get("elapsed_seconds", (None, None))
    if elapsed is not None:
        cells["elapsed_seconds"] = _cell(elapsed, elapsed_src)
    elif has and all(e["duration_ms"] is not None for e in events) and not mixed:
        total = round(sum(e["duration_ms"] for e in events) / 1000, 6)
        cells["elapsed_seconds"] = _cell(total, f"{src}:sum(duration_ms)")
    else:
        why = (
            "not every detailed event has a duration, so durations are not summed"
            if has else "not recorded"
        )
        cells["elapsed_seconds"] = _cell(None, note=why)

    failed = [e for e in events if e["failed"]]
    ok = [e for e in events if not e["failed"]]
    if has:
        cells["tool_calls"] = detailed(len(events))
        cells["successful_tool_calls"] = detailed(len(ok))
        cells["tool_errors"] = detailed(len(failed))
    else:
        for key in ("tool_calls", "tool_errors"):
            value, usage_src = usage.get(key, (None, None))
            cells[key] = _cell(value, usage_src, note=None if value is not None else none_note)
        cells["successful_tool_calls"] = _cell(None, note=none_note)

    reads = [e for e in ok if e["type"] == "read"]
    edits = [e for e in ok if e["type"] == "edit"]
    read_paths = [e["path"] for e in reads if e["path"]]
    edit_paths = [e["path"] for e in edits if e["path"]]
    reads_missing = any(not e["path"] for e in reads)
    edits_missing = any(not e["path"] for e in edits)
    miss_note = "some events have no path; counted from those that do"
    cells["distinct_files_read"] = detailed(
        len(set(read_paths)), partial=reads_missing, note=miss_note if reads_missing else None
    )
    cells["distinct_files_changed"] = detailed(
        len(set(edit_paths)), partial=edits_missing, note=miss_note if edits_missing else None
    )
    cells["repeated_reads"] = detailed(
        len(read_paths) - len(set(read_paths)),
        partial=reads_missing,
        note=miss_note if reads_missing else None,
    )
    cells["failed_commands"] = detailed(
        sum(1 for e in failed if e["type"] in ("command", "test"))
    )
    cells["test_invocations"] = detailed(sum(1 for e in events if e["type"] == "test"))

    recovered = 0
    unmatched = False
    for index, event in enumerate(events):
        if not event["failed"]:
            continue
        if not event["target"]:
            unmatched = True
            continue
        if any(
            not later["failed"] and later["type"] == event["type"]
            and later["target"] == event["target"]
            for later in events[index + 1:]
        ):
            recovered += 1
    cells["recovered_errors"] = detailed(
        recovered, partial=unmatched,
        note="some failed events have no target to match" if unmatched else None,
    )

    # Time to first edit: first event time to first successful edit time.
    start = _parse_time(attempt.get("started_at"))
    if start is None and events:
        start = events[0]["timestamp"]
    first_edit = next((e for e in events if e["type"] == "edit" and not e["failed"]), None)
    if not has:
        cells["time_to_first_edit_seconds"] = _cell(None, note=none_note)
    elif first_edit is None:
        cells["time_to_first_edit_seconds"] = _cell(None, note="no successful edit")
    elif start is None or first_edit["timestamp"] is None:
        cells["time_to_first_edit_seconds"] = _cell(None, note="missing timestamps")
    else:
        cells["time_to_first_edit_seconds"] = _cell(
            round(max(first_edit["timestamp"] - start, 0), 6), src
        )

    credited = _credited_usage(attempt)
    for key, canonical in (
        ("credited_step_input_tokens", "input_tokens"),
        ("credited_step_cost_usd", "cost_usd"),
    ):
        value, _ = credited.get(canonical, (None, None))
        cells[key] = _cell(value, "credited_step", note=None if value is not None else
                           "no credited step usage")
    return cells


# --------------------------------------------------------------------------- #
# Rows
# --------------------------------------------------------------------------- #


def _format(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def _explain(metric: str, unit: str, left: dict, right: dict, delta, percent) -> str:
    parts = [_DESCRIPTIONS[metric] + "."]
    for side, cell in (("left", left), ("right", right)):
        if cell["value"] is None:
            parts.append(
                f"Unavailable on the {side}" + (f" ({cell['note']})." if cell["note"] else ".")
            )
        elif cell["coverage"] == "partial":
            parts.append(f"Partial coverage on the {side}: {cell['note'] or 'incomplete data'}.")
        elif cell["note"]:
            parts.append(f"{side.capitalize()}: {cell['note']}.")
    if metric.startswith("credited_step_"):
        parts.append("Credited-step usage only; it is not whole-job usage.")
    if left["value"] is None or right["value"] is None:
        parts.append("No delta because a value is unavailable.")
    elif metric == "outcome":
        parts.append(
            "Same outcome." if left["value"] == right["value"]
            else f"Outcome changed from {left['value']} to {right['value']}."
        )
    elif delta == 0:
        parts.append("No difference.")
    else:
        direction = "more" if delta > 0 else "fewer"
        parts.append(f"Right has {_format(abs(delta))} {direction} {unit} than left.")
        if percent is None:
            parts.append("Percent change unavailable: zero baseline on the left.")
        else:
            parts.append(f"Change of {percent:+g}% from the left.")
    return " ".join(parts)


def _row(metric: str, unit: str, left: dict, right: dict) -> dict[str, Any]:
    lv, rv = left["value"], right["value"]
    delta = percent = None
    if metric != "outcome" and lv is not None and rv is not None:
        delta = round(rv - lv, 10)
        if lv != 0:
            percent = round(delta / lv * 100, 4)
    return {
        "metric": metric,
        "unit": unit,
        "left": lv,
        "right": rv,
        "delta": delta,
        "delta_percent": percent,
        "source": {"left": left["source"], "right": right["source"]},
        "coverage": {"left": left["coverage"], "right": right["coverage"]},
        "explanation": _explain(metric, unit, left, right, delta, percent),
    }


def _documentation() -> dict[str, Any]:
    return {
        "action_mapping": {
            "actions": {action: list(aliases) for action, aliases in _ACTION_ALIASES.items()},
            "editor_tools": {
                "tools": list(_EDITOR_TOOLS),
                "rule": "command 'view' maps to read; any other command maps to edit",
            },
            "test_commands": {
                "rule": "a command-type action whose command matches one of these patterns "
                "(e.g. Bash `npm test`, `pytest`) is a test invocation",
                "patterns": list(_TEST_COMMAND_PATTERNS),
            },
            "other": "unmapped names count as tool calls only",
            "matching": "names compare case-insensitively ignoring punctuation",
            "failure": "status error/failed/timeout, a truthy error, is_error, or a "
            "non-zero exit_code/returncode; failed_commands counts failed command and "
            "test actions",
        },
        "usage_aliases": {
            canonical: [alias if factor == 1 else f"{alias} (x{factor:g})"
                        for alias, factor in aliases]
            for canonical, aliases in _USAGE_ALIASES.items()
        },
        "path_normalization": {
            "rules": [
                "backslashes become forward slashes",
                "repeated slashes collapse and a leading './' is dropped",
                "'.' segments are removed and '..' segments resolve where possible",
                "case is preserved",
                "a path that is empty or missing is not counted and makes file metrics partial",
            ],
            "examples": {"./src//a.py": "src/a.py", "src\\a.py": "src/a.py",
                         "src/./lib/../a.py": "src/a.py"},
        },
    }


def compare_metrics(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    *,
    left_trace: Any = None,
    right_trace: Any = None,
) -> dict[str, Any]:
    """The metric table for two attempts, with how each value was derived."""
    left_cells = _side_cells(left, left_trace)
    right_cells = _side_cells(right, right_trace)
    rows = [_row(metric, unit, left_cells[metric], right_cells[metric]) for metric, unit in _ROWS]

    notes = [
        "Delta is right minus left. Unavailable values are null, not zero.",
        "Tool calls are attempts; successful tool calls exclude failures.",
        "Test invocations count test runs, not the number of tests that passed or failed.",
    ]
    for side, attempt, trace in (("left", left, left_trace), ("right", right, right_trace)):
        level = attempt.get("evidence_level") if isinstance(attempt, Mapping) else None
        detail = _detail(attempt if isinstance(attempt, Mapping) else {}, trace)
        if not detail["events"]:
            notes.append(
                f"{side}: no detailed actions"
                + (f" (evidence level {level})" if level else "")
                + "; action metrics are unavailable."
            )
        elif detail["source"] == "trace":
            notes.append(f"{side}: action metrics come from an attached (user-supplied) trace.")
    docs = _documentation()
    return {"rows": rows, "notes": notes, **docs}
