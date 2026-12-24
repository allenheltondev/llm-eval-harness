"""Explain what two attempts cost and how they behaved: a metric table (#124).

:func:`compare_metrics` takes two attempts (the #122 normalized shape, or a
flat equivalent) and optionally one #123 trace per side, and returns one row
per metric with ``delta = right - left``, a unit, where each side's value came
from, how completely it is covered, and a sentence explaining it.

Rules the table keeps:

* **Unavailable is ``None``**, never ``0``. A real zero stays ``0``; a zero
  baseline leaves ``delta_percent`` as ``None`` and says so.
* **Whole-job rows use whole-job usage only.** The credited step's usage
  appears in the ``credited_step_*`` rows and never fills a whole-job total.
* **Detailed-action metrics** (files, repeated reads, failed commands, test
  invocations, recovered errors, time to first edit) come from detailed steps
  or attached trace events, and the row's ``source`` names which. A summary-only
  step list makes them unavailable; they are never inferred from counts.
* **Attempts are not successes** (``tool_calls`` vs ``successful_tool_calls``)
  and **test invocations are not test counts**: a row counts how many times a
  test command ran, not how many tests passed or failed.
* Paths are normalized before they are counted (see ``path_normalization`` in
  the output); action names are mapped by ``action_mapping``.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

# --------------------------------------------------------------------------- #
# Documented mappings (returned in the output)
# --------------------------------------------------------------------------- #

#: Canonical usage field -> accepted names, first match wins.
USAGE_ALIASES: dict[str, tuple[str, ...]] = {
    "input_tokens": ("input_tokens", "inputTokens", "prompt_tokens", "promptTokens"),
    "output_tokens": (
        "output_tokens",
        "outputTokens",
        "completion_tokens",
        "completionTokens",
    ),
    "total_tokens": ("total_tokens", "totalTokens"),
    "cost_usd": ("cost_usd", "costUsd", "total_cost", "totalCost", "cost"),
    "tool_calls": ("tool_calls", "toolCalls", "total_tool_calls"),
    "tool_errors": ("tool_errors", "toolErrors", "failed_tool_calls"),
}
#: Duration names and the factor that turns each into seconds.
_DURATION_ALIASES: tuple[tuple[str, float], ...] = (
    ("duration_ms", 0.001),
    ("durationMs", 0.001),
    ("elapsed_ms", 0.001),
    ("latency_ms", 0.001),
    ("duration_seconds", 1.0),
    ("elapsed_seconds", 1.0),
    ("duration_s", 1.0),
    ("duration", 1.0),
)

_READ_NAMES = frozenset(
    [
        "read",
        "readfile",
        "fileread",
        "viewfile",
        "view",
        "openfile",
        "cat",
        "notebookread",
        "readmanyfiles",
        "readtextfile",
    ]
)
_EDIT_NAMES = frozenset(
    [
        "edit",
        "editfile",
        "write",
        "writefile",
        "filewrite",
        "strreplace",
        "multiedit",
        "applypatch",
        "patch",
        "create",
        "createfile",
        "notebookedit",
        "replace",
        "insert",
        "replaceinfile",
    ]
)
#: One tool, several verbs: the tool's ``command`` field decides.
_EDITOR_NAMES = frozenset(
    [
        "strreplaceeditor",
        "strreplacebasededittool",
        "strreplacebasedtool",
        "texteditor",
        "filesystemeditor",
    ]
)
_EDITOR_READ_VERBS = frozenset({"view", "read", "cat"})
_COMMAND_NAMES = frozenset(
    [
        "bash",
        "shell",
        "sh",
        "run",
        "runcommand",
        "runshellcommand",
        "execute",
        "exec",
        "terminal",
        "command",
        "cmd",
        "powershell",
        "executebash",
        "executecommand",
    ]
)
_TEST_NAMES = frozenset(
    ["test", "runtest", "runtests", "pytest", "jest", "vitest", "unittest", "testrun"]
)

_TEST_COMMAND_PATTERNS: tuple[str, ...] = (
    r"(npm|pnpm|yarn|bun)\s+(run\s+)?test",
    r"npx\s+(jest|vitest|mocha)",
    r"(jest|vitest|mocha|pytest|py\.test|tox|rspec|phpunit)",
    r"python[0-9.]*\s+-m\s+(pytest|unittest)",
    r"go\s+test",
    r"cargo\s+(test|nextest)",
    r"mvn\s+(\S+\s+)*test",
    r"gradlew?\s+(\S+\s+)*test",
    r"dotnet\s+test",
    r"make\s+(\S+\s+)*test",
)
_RUNNER_PREFIX = r"(?:(?:uv|poetry|pipenv|pdm|hatch)\s+run\s+)?"
_TEST_RE = re.compile(
    r"^(?:\w+=\S*\s+)*" + _RUNNER_PREFIX + "(?:" + "|".join(_TEST_COMMAND_PATTERNS) + r")(?:\s|$)"
)

ACTION_MAPPING: dict[str, Any] = {
    "read": sorted(_READ_NAMES) + ["str_replace_editor with command view/read"],
    "edit": sorted(_EDIT_NAMES) + ["str_replace_editor with any other command"],
    "command": sorted(_COMMAND_NAMES),
    "test": sorted(_TEST_NAMES)
    + ["a command action whose command text matches a test-runner pattern"],
    "test_command_patterns": list(_TEST_COMMAND_PATTERNS),
    "name_matching": "Names are lower-cased and stripped of non-alphanumerics, "
    "so ReadFile, read_file and read-file are one name.",
    "other": "Any other action counts as a tool call but not as a read, edit, command or test.",
    "failure": "An action failed when it has a truthy error, or a status of "
    "error, failed, failure, fail, timeout or cancelled.",
    "success": "An action succeeded when it did not fail and its status is "
    "absent or one of success, ok, completed, passed, pass.",
}

PATH_NORMALIZATION: dict[str, Any] = {
    "rules": [
        "Backslashes become forward slashes.",
        "Repeated slashes collapse to one.",
        "'.' segments and a leading './' are removed; a trailing slash is removed.",
        "'..' removes the segment before it; a leading '..' that cannot be resolved is kept.",
        "Case is preserved: README.md and readme.md are different files.",
    ],
    "examples": {"./src//a.py": "src/a.py", "src\\a.py": "src/a.py", "src/./b/../a.py": "src/a.py"},
}

#: Each row: (metric, unit).
_ROWS: tuple[tuple[str, str], ...] = (
    ("outcome", "class"),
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

_DESCRIPTIONS: dict[str, str] = {
    "outcome": "Outcome class of each attempt",
    "input_tokens": "Whole-job input tokens",
    "output_tokens": "Whole-job output tokens",
    "total_tokens": "Whole-job total tokens",
    "cost_usd": "Whole-job cost",
    "elapsed_seconds": "Elapsed time",
    "tool_calls": "Tool calls attempted, including failed ones",
    "successful_tool_calls": "Tool calls that succeeded",
    "tool_errors": "Tool calls that failed",
    "distinct_files_read": "Distinct files read (normalized paths)",
    "distinct_files_changed": "Distinct files edited (normalized paths)",
    "repeated_reads": "Reads of a file already read",
    "failed_commands": "Shell commands that failed (test runs are counted separately)",
    "test_invocations": "Times a test command ran, not how many tests passed or failed",
    "recovered_errors": "Failed actions later repeated successfully on the same target",
    "time_to_first_edit_seconds": "Time from the first event to the first successful edit",
    "credited_step_input_tokens": "Input tokens of the credited step only, not the whole job",
    "credited_step_cost_usd": "Cost of the credited step only, not the whole job",
}

_FAILED = frozenset({"error", "failed", "failure", "fail", "timeout", "cancelled", "canceled"})
_OK = frozenset({"success", "ok", "completed", "passed", "pass", "succeeded"})
_PATH_KEYS = (
    "path",
    "file_path",
    "filePath",
    "filepath",
    "file",
    "filename",
    "notebook_path",
    "target_file",
)
_COMMAND_KEYS = ("command", "cmd", "script")

_SRC_STEPS = "steps (detailed)"
_SRC_TRACE = "trace (user-supplied)"
_UNAVAILABLE = "unavailable"


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def normalize_path(path: Any) -> str | None:
    """Canonical form of a file path for counting; ``None`` if there is none."""
    if not isinstance(path, str) or not path.strip():
        return None
    text = path.strip().replace("\\", "/")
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
    if absolute:
        return "/" + joined
    return joined or None


def _number(value: Any) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value if value >= 0 else None


def _lookup(usage: Any, names: tuple[str, ...]) -> tuple[float | int | None, str | None]:
    if not isinstance(usage, Mapping):
        return None, None
    for name in names:
        value = _number(usage.get(name))
        if value is not None:
            return value, name
    return None, None


def _usage_blocks(attempt: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    """Whole-job usage containers, most specific first. Steps are not here."""
    blocks: list[tuple[str, Mapping[str, Any]]] = []
    for key in ("usage", "telemetry", "metrics"):
        if isinstance(attempt.get(key), Mapping):
            blocks.append((key, attempt[key]))
    blocks.append(("attempt", attempt))  # a flat attempt carries its usage inline
    return blocks


def _whole_job(attempt: Mapping[str, Any], names: tuple[str, ...]):
    for label, block in _usage_blocks(attempt):
        value, used = _lookup(block, names)
        if value is not None:
            return value, f"{label}.{used}"
    return None, None


def _whole_job_seconds(attempt: Mapping[str, Any]):
    for label, block in _usage_blocks(attempt):
        for name, factor in _DURATION_ALIASES:
            value = _number(block.get(name))
            if value is not None:
                return value * factor, f"{label}.{name}"
    return None, None


def _timestamp(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.timestamp()
    return None


def _name_key(name: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def _is_test_command(command: str | None) -> bool:
    if not command:
        return False
    for segment in re.split(r"&&|\|\||[;&|\n]", command):
        if _TEST_RE.match(segment.strip().lower()):
            return True
    return False


def _first(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


# --------------------------------------------------------------------------- #
# Detailed actions
# --------------------------------------------------------------------------- #


def _action(raw: Mapping[str, Any]) -> dict[str, Any]:
    """One detailed step or trace event as ``{kind, path, command, state, ...}``."""
    name = raw.get("name") or raw.get("tool") or raw.get("type") or raw.get("action")
    key = _name_key(name)
    inp = raw.get("input") if isinstance(raw.get("input"), Mapping) else {}
    path = _first(inp, _PATH_KEYS) or _first(raw, ("path",))
    command = _first(inp, _COMMAND_KEYS)
    target = raw.get("target") if isinstance(raw.get("target"), str) else None

    if key in _EDITOR_NAMES:
        verb = _name_key(inp.get("command"))
        kind = "read" if verb in _EDITOR_READ_VERBS else "edit"
        command = None
    elif key in _READ_NAMES:
        kind = "read"
    elif key in _EDIT_NAMES:
        kind = "edit"
    elif key in _TEST_NAMES:
        kind = "test"
    elif key in _COMMAND_NAMES:
        command = command or target
        kind = "test" if _is_test_command(command) else "command"
    else:
        kind = "other"
    if kind in ("read", "edit"):
        path = path or target
    else:
        command = command or target
        path = None

    error = raw.get("error")
    status = raw.get("status")
    status_key = str(status).strip().lower() if isinstance(status, str) else None
    if error or status_key in _FAILED:
        state = "failed"
    elif status_key is None or status_key in _OK:
        state = "success"
    else:
        state = "unknown"
    duration = _number(raw.get("duration_ms"))
    return {
        "kind": kind,
        "path": normalize_path(path) if kind in ("read", "edit") else None,
        "has_path": normalize_path(path) is not None if kind in ("read", "edit") else None,
        "command": " ".join(command.split()) if command else None,
        "state": state,
        "duration_ms": duration,
        "timestamp": _timestamp(raw.get("timestamp")),
    }


def _is_detailed(step: Any) -> bool:
    if not isinstance(step, Mapping):
        return False
    if step.get("kind") == "tool_call":
        return True
    return any(step.get(key) for key in ("name", "tool", "type", "action"))


def _trace_events(trace: Any) -> list[Mapping[str, Any]] | None:
    if isinstance(trace, Mapping):
        if isinstance(trace.get("trace"), Mapping):
            trace = trace["trace"]
        trace = trace.get("events")
    if not isinstance(trace, list):
        return None
    events = [event for event in trace if isinstance(event, Mapping)]
    return events or None


def _detailed_actions(attempt: Mapping[str, Any], trace: Any):
    steps = attempt.get("steps")
    detailed = [s for s in steps if _is_detailed(s)] if isinstance(steps, list) else []
    if detailed:
        return [_action(s) for s in detailed], _SRC_STEPS
    events = _trace_events(trace)
    if events:
        return [_action(e) for e in events], _SRC_TRACE
    return None, _UNAVAILABLE


def _credited_usage(attempt: Mapping[str, Any]) -> Mapping[str, Any] | None:
    steps = attempt.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if (
                isinstance(step, Mapping)
                and step.get("credited")
                and isinstance(step.get("usage"), Mapping)
            ):
                return step["usage"]
    return None


# --------------------------------------------------------------------------- #
# Per-attempt metrics: {metric: (value, source, coverage)}
# --------------------------------------------------------------------------- #

Cell = tuple[Any, str, str]


def _cell(value: Any, source: str = _UNAVAILABLE, coverage: str = "full") -> Cell:
    if value is None:
        return None, _UNAVAILABLE, "unavailable"
    return value, source, coverage


def _outcome(attempt: Mapping[str, Any]) -> Cell:
    outcome = attempt.get("outcome")
    value = None
    if isinstance(outcome, Mapping):
        value = outcome.get("outcome_class") or outcome.get("status")
    elif isinstance(outcome, str):
        value = outcome
    return _cell(value, "attempt.outcome")


def _action_metrics(actions: list[dict[str, Any]] | None, source: str) -> dict[str, Cell]:
    names = (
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
    )
    if actions is None:
        return {name: _cell(None) for name in names}

    reads = [a for a in actions if a["kind"] == "read" and a["state"] == "success"]
    edits = [a for a in actions if a["kind"] == "edit" and a["state"] == "success"]
    read_paths = [a["path"] for a in reads if a["path"]]
    edit_paths = {a["path"] for a in edits if a["path"]}
    reads_partial = any(not a["has_path"] for a in reads)
    edits_partial = any(not a["has_path"] for a in edits)
    counts: dict[str, int] = {}
    for path in read_paths:
        counts[path] = counts.get(path, 0) + 1

    # Recovery: a failed action later succeeded with the same type and target.
    recovered = 0
    unmatched_target = False
    for index, action in enumerate(actions):
        if action["state"] != "failed":
            continue
        target = action["path"] if action["kind"] in ("read", "edit") else action["command"]
        if not target:
            unmatched_target = True
            continue
        if any(
            later["state"] == "success"
            and later["kind"] == action["kind"]
            and (later["path"] if later["kind"] in ("read", "edit") else later["command"]) == target
            for later in actions[index + 1 :]
        ):
            recovered += 1

    # Time to first edit: first event timestamp -> first successful edit.
    stamps = [a["timestamp"] for a in actions]
    first_edit = next((a for a in actions if a["kind"] == "edit" and a["state"] == "success"), None)
    ttfe: Cell
    if first_edit is None or first_edit["timestamp"] is None or stamps[0] is None:
        ttfe = _cell(None)
    else:
        ttfe = (
            round(max(first_edit["timestamp"] - stamps[0], 0.0), 6),
            source,
            "full" if all(s is not None for s in stamps) else "partial",
        )

    return {
        "tool_calls": (len(actions), source, "full"),
        "successful_tool_calls": (
            sum(a["state"] == "success" for a in actions),
            source,
            "partial" if any(a["state"] == "unknown" for a in actions) else "full",
        ),
        "tool_errors": (sum(a["state"] == "failed" for a in actions), source, "full"),
        "distinct_files_read": (
            len(set(read_paths)),
            source,
            "partial" if reads_partial else "full",
        ),
        "distinct_files_changed": (len(edit_paths), source, "partial" if edits_partial else "full"),
        "repeated_reads": (
            sum(n - 1 for n in counts.values()),
            source,
            "partial" if reads_partial else "full",
        ),
        "failed_commands": (
            sum(a["kind"] == "command" and a["state"] == "failed" for a in actions),
            source,
            "full",
        ),
        "test_invocations": (sum(a["kind"] == "test" for a in actions), source, "full"),
        "recovered_errors": (recovered, source, "partial" if unmatched_target else "full"),
        "time_to_first_edit_seconds": ttfe,
    }


def _side_metrics(attempt: Any, trace: Any) -> tuple[dict[str, Cell], dict[str, Any]]:
    attempt = attempt if isinstance(attempt, Mapping) else {}
    actions, source = _detailed_actions(attempt, trace)
    cells: dict[str, Cell] = {"outcome": _outcome(attempt)}

    for metric in ("input_tokens", "output_tokens", "total_tokens", "cost_usd"):
        value, used = _whole_job(attempt, USAGE_ALIASES[metric])
        cells[metric] = _cell(value, used or _UNAVAILABLE)
    in_tokens, out_tokens = cells["input_tokens"][0], cells["output_tokens"][0]
    if cells["total_tokens"][0] is None and in_tokens is not None and out_tokens is not None:
        cells["total_tokens"] = (
            in_tokens + out_tokens,
            "derived: input_tokens + output_tokens",
            "full",
        )

    seconds, used = _whole_job_seconds(attempt)
    if seconds is not None:
        cells["elapsed_seconds"] = (round(seconds, 6), used, "full")
    elif actions and all(a["duration_ms"] is not None for a in actions):
        cells["elapsed_seconds"] = (
            round(sum(a["duration_ms"] for a in actions) / 1000, 6),
            f"summed durations of every event in {source}",
            "full",
        )
    else:
        cells["elapsed_seconds"] = _cell(None)

    detail = _action_metrics(actions, source)
    usage_calls, calls_src = _whole_job(attempt, USAGE_ALIASES["tool_calls"])
    usage_errors, errors_src = _whole_job(attempt, USAGE_ALIASES["tool_errors"])
    cells.update(detail)
    if usage_calls is not None:
        cells["tool_calls"] = (usage_calls, calls_src, "full")
    if usage_errors is not None:
        cells["tool_errors"] = (usage_errors, errors_src, "full")
    if (
        actions is None
        and usage_calls is not None
        and usage_errors is not None
        and usage_calls >= usage_errors
    ):
        cells["successful_tool_calls"] = (
            usage_calls - usage_errors,
            "derived: tool_calls - tool_errors",
            "full",
        )

    credited = _credited_usage(attempt)
    for metric, names in (
        ("credited_step_input_tokens", USAGE_ALIASES["input_tokens"]),
        ("credited_step_cost_usd", USAGE_ALIASES["cost_usd"]),
    ):
        value, used = _lookup(credited, names)
        cells[metric] = _cell(value, f"credited_step.usage.{used}" if used else _UNAVAILABLE)
    info = {"detail_source": source, "has_steps": bool(attempt.get("steps"))}
    return cells, info


# --------------------------------------------------------------------------- #
# The table
# --------------------------------------------------------------------------- #


def _delta(metric: str, left: Any, right: Any) -> tuple[Any, Any, bool]:
    """``(delta, delta_percent, zero_baseline)``."""
    if metric == "outcome" or left is None or right is None:
        return None, None, False
    delta = round(right - left, 10)
    if left == 0:
        return delta, None, True
    return delta, round(delta / left * 100, 6), False


def _explain(metric: str, unit: str, row: dict[str, Any], zero_baseline: bool) -> str:
    left, right = row["left"], row["right"]
    cov = row["coverage"]
    parts = [_DESCRIPTIONS[metric] + "."]
    if metric == "outcome":
        if left is None or right is None:
            parts.append("An outcome is not recorded for one side.")
        elif left == right:
            parts.append(f"Both attempts ended {left}.")
        else:
            parts.append(f"Left ended {left}; right ended {right}.")
    else:
        for side in ("left", "right"):
            if left is None and right is None and side == "right":
                continue
            if row[side] is None:
                parts.append(
                    f"The {side} value is unavailable ({row['source'][side]} not "
                    "recorded), not zero."
                )
        if row["delta"] is not None:
            if row["delta"] == 0:
                parts.append("Both sides are equal.")
            else:
                word = "higher" if row["delta"] > 0 else "lower"
                parts.append(f"Right is {word} by {abs(row['delta'])} {unit}.")
        if zero_baseline:
            parts.append(
                "The left value is zero, so a percent change is undefined (zero baseline)."
            )
        elif row["delta"] is None and left is not None and right is not None:
            parts.append("No delta is computed.")
        elif row["delta"] is None:
            parts.append("No delta, because a side is unavailable.")
    for side in ("left", "right"):
        if cov[side] == "partial":
            parts.append(
                f"The {side} side is partial coverage: some events lack the "
                "detail this metric needs."
            )
    if metric.startswith("credited_step_"):
        parts.append("Credited-step usage is never added to the whole-job totals.")
    if metric == "test_invocations":
        parts.append("Test counts (passed or failed) are not part of this row.")
    return " ".join(parts)


def compare_metrics(
    left: Any,
    right: Any,
    *,
    left_trace: Any = None,
    right_trace: Any = None,
) -> dict[str, Any]:
    """Side-by-side effort, cost and recovery metrics for two attempts."""
    left_cells, left_info = _side_metrics(left, left_trace)
    right_cells, right_info = _side_metrics(right, right_trace)

    rows: list[dict[str, Any]] = []
    for metric, unit in _ROWS:
        lv, ls, lc = left_cells[metric]
        rv, rs, rc = right_cells[metric]
        delta, percent, zero = _delta(metric, lv, rv)
        row = {
            "metric": metric,
            "unit": unit,
            "left": lv,
            "right": rv,
            "delta": delta,
            "delta_percent": percent,
            "source": {"left": ls, "right": rs},
            "coverage": {"left": lc, "right": rc},
        }
        row["explanation"] = _explain(metric, unit, row, zero)
        rows.append(row)

    notes: list[str] = []
    for side, info in (("left", left_info), ("right", right_info)):
        if info["detail_source"] == _UNAVAILABLE:
            reason = (
                "only summary steps are recorded"
                if info["has_steps"]
                else "no steps or trace are recorded"
            )
            notes.append(
                f"The {side} attempt has no detailed actions ({reason}); file, "
                "command, test, recovery and time-to-first-edit metrics are "
                "unavailable and are not inferred from counts."
            )
        elif info["detail_source"] == _SRC_TRACE:
            notes.append(f"The {side} detail comes from a user-supplied trace.")
    notes.append(
        "Whole-job rows use whole-job usage only; credited_step_* rows use the "
        "credited step's own usage."
    )
    notes.append("delta = right - left; delta_percent is empty when the left value is zero.")
    return {
        "rows": rows,
        "action_mapping": ACTION_MAPPING,
        "usage_aliases": {
            **{k: list(v) for k, v in USAGE_ALIASES.items()},
            "elapsed_seconds": [name for name, _ in _DURATION_ALIASES],
        },
        "path_normalization": PATH_NORMALIZATION,
        "notes": notes,
    }
