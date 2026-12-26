"""Explain differences in effort, cost and recovery (#124).

One side-by-side row per metric: left, right, delta, unit, source and
coverage on each side, and an explanation. Unavailable is ``None`` with
coverage ``unavailable``/``partial`` -- never zero, and never inferred
from aggregate counts. Credited-step usage is reported separately from
whole-job usage; a credited step never fills a missing whole-job total.
Action attempts are counted separately from successful actions, and test
invocations separately from test counts.
"""

from __future__ import annotations

import posixpath
import re
from datetime import UTC, datetime
from typing import Any

ACTION_MAPPING = {
    "read": ["read", "read_file", "ReadFile", "view", "cat", "open_file"],
    "edit": ["edit", "write", "patch", "str_replace_editor", "create_file", "apply_patch"],
    "command": ["command", "bash", "Bash", "shell", "exec", "run_command"],
    "test": ["test", "pytest", "vitest", "jest", "npm test", "go test", "cargo test"],
}
USAGE_ALIASES = {
    "input_tokens": ["input_tokens", "prompt_tokens", "inputTokens"],
    "output_tokens": ["output_tokens", "completion_tokens", "outputTokens"],
    "cost_usd": ["cost_usd", "total_cost", "cost", "costUsd"],
    "elapsed_seconds": ["elapsed_seconds", "duration_seconds", "elapsedSeconds"],
}
PATH_NORMALIZATION = ("backslashes become slashes, duplicate slashes and '.'/'..' "
                      "segments collapse (posix normpath), leading './' is dropped; "
                      "case is preserved")
_TEST_RE = re.compile(r"\b(pytest|vitest|jest|npm test|go test|cargo test)\b")
_SUMMARY_KINDS = {"implement", "revision", "review", "plan", "verify"}


def normalize_path(path: Any) -> str | None:
    if not isinstance(path, str) or not path.strip():
        return None
    cleaned = posixpath.normpath(path.strip().replace("\\", "/"))
    return cleaned[2:] if cleaned.startswith("./") else cleaned


def _classify(event: dict[str, Any]) -> str | None:
    raw = str(event.get("type") or event.get("action") or event.get("name") or "")
    low = raw.lower()
    target = str(event.get("target") or "")
    if low in ("test",) or _TEST_RE.search(target.lower()):
        return "test"
    if any(k in low for k in ("edit", "write", "patch", "str_replace", "create_file")):
        return "edit"
    if any(k in low for k in ("read", "view", "cat", "open_file")):
        return "read"
    if any(k in low for k in ("command", "bash", "shell", "exec", "run")):
        return "command"
    return low or None


def _event_path(event: dict[str, Any]) -> str | None:
    for key in ("path", "file", "file_path"):
        if event.get(key):
            return normalize_path(event[key])
    inp = event.get("input")
    if isinstance(inp, dict):
        for key in ("path", "file", "file_path"):
            if inp.get(key):
                return normalize_path(inp[key])
    return None


def _failed(event: dict[str, Any]) -> bool:
    return bool(event.get("error")) or str(event.get("status") or "").lower() in (
        "failed", "error", "failure")


def _succeeded(event: dict[str, Any]) -> bool:
    status = str(event.get("status") or "").lower()
    if status in ("success", "completed", "passed", "ok"):
        return True
    return not _failed(event) and status not in ("pending", "running", "unknown")


def _usage_value(usage: Any, metric: str) -> float | int | None:
    if not isinstance(usage, dict):
        return None
    for alias in USAGE_ALIASES[metric]:
        value = usage.get(alias)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
    if metric == "elapsed_seconds":
        ms = usage.get("duration_ms") or usage.get("elapsed_ms")
        if isinstance(ms, (int, float)) and not isinstance(ms, bool):
            return ms / 1000
    return None


def _side(attempt: Any, trace: Any) -> dict[str, Any]:
    attempt = attempt if isinstance(attempt, dict) else {}
    whole = attempt.get("usage") or attempt.get("telemetry") or attempt.get("metrics")
    credited = None
    for step in attempt.get("steps") or []:
        if isinstance(step, dict) and step.get("credited") and isinstance(step.get("usage"), dict):
            credited = step["usage"]
    events: list[dict[str, Any]] | None = None
    event_source = "unavailable"
    trace_events = None
    if isinstance(trace, dict):
        trace_events = trace.get("events") or (trace.get("trace") or {}).get("events")
    elif isinstance(trace, list):
        trace_events = trace
    if trace_events is not None:
        events = [e for e in trace_events if isinstance(e, dict)]
        event_source = "attached trace events (user-supplied)"
    else:
        steps = [s for s in (attempt.get("steps") or []) if isinstance(s, dict)]
        detailed = [s for s in steps
                    if str(s.get("kind") or "").lower() not in _SUMMARY_KINDS
                    and (s.get("type") or s.get("action") or s.get("name"))]
        if detailed:
            events = detailed
            event_source = "detailed steps"
        elif steps:
            event_source = "summary steps only — detailed actions unavailable"
    outcome = attempt.get("outcome") if isinstance(attempt.get("outcome"), dict) else {}
    return {"attempt": attempt, "whole": whole, "credited": credited,
            "events": events, "event_source": event_source,
            "outcome": outcome.get("outcome_class") or outcome.get("status")}


def _detailed(side: dict[str, Any]) -> dict[str, tuple[Any, str]]:
    """Detailed-action metrics for one side: metric -> (value, coverage)."""
    events = side["events"]
    keys = ["tool_calls", "successful_tool_calls", "tool_errors",
            "distinct_files_read", "distinct_files_changed", "repeated_reads",
            "failed_commands", "test_invocations", "recovered_errors",
            "time_to_first_edit_seconds"]
    if events is None:
        return {k: (None, "unavailable") for k in keys}
    kinds = [_classify(e) for e in events]
    reads = [e for e, k in zip(events, kinds) if k == "read"]
    edits = [e for e, k in zip(events, kinds) if k == "edit"]
    read_paths = [p for p in (_event_path(e) for e in reads) if p]
    edit_paths = [p for p in (_event_path(e) for e in edits) if p]
    read_cov = "partial" if len(read_paths) < len(reads) else "full"
    edit_cov = "partial" if len(edit_paths) < len(edits) else "full"
    recovered = 0
    for i, event in enumerate(events):
        if _failed(event):
            key = (kinds[i], event.get("target") or _event_path(event))
            if any(_succeeded(later) and (kinds[j], later.get("target")
                                          or _event_path(later)) == key
                   for j, later in enumerate(events[i + 1:], i + 1)):
                recovered += 1
    first_edit = None
    stamps = []
    for e in events:
        try:
            stamp = datetime.fromisoformat(
                str(e["timestamp"]).replace("Z", "+00:00")) if e.get("timestamp") else None
            # A stamp with no offset is read as UTC, so it can be subtracted from one with.
            stamps.append(stamp.replace(tzinfo=stamp.tzinfo or UTC) if stamp else None)
        except ValueError:
            stamps.append(None)
    baseline = next((s for s in stamps if s), None)
    for e, k, s in zip(events, kinds, stamps):
        if k == "edit":
            if baseline and s:
                first_edit = (s - baseline).total_seconds()
            break
    return {
        "tool_calls": (len(events), "full"),
        "successful_tool_calls": (sum(1 for e in events if _succeeded(e)), "full"),
        "tool_errors": (sum(1 for e in events if _failed(e)), "full"),
        "distinct_files_read": (len(set(read_paths)), read_cov),
        "distinct_files_changed": (len(set(edit_paths)), edit_cov),
        "repeated_reads": (len(read_paths) - len(set(read_paths)), read_cov),
        "failed_commands": (sum(1 for e, k in zip(events, kinds)
                                if k in ("command", "test") and _failed(e)), "full"),
        "test_invocations": (sum(1 for k in kinds if k == "test"), "full"),
        "recovered_errors": (recovered, "full"),
        "time_to_first_edit_seconds": (first_edit,
                                       "full" if first_edit is not None else "unavailable"),
    }


def _elapsed(side: dict[str, Any]) -> tuple[Any, str, str]:
    value = _usage_value(side["whole"], "elapsed_seconds")
    if value is not None:
        return value, "full", "whole-job usage"
    events = side["events"]
    if events and all(isinstance(e.get("duration_ms"), (int, float)) for e in events):
        return sum(e["duration_ms"] for e in events) / 1000, "full", side["event_source"]
    return None, "unavailable", "unavailable (missing timestamps/durations)"


def compare_metrics(left: Any, right: Any, *, left_trace: Any = None,
                    right_trace: Any = None) -> dict[str, Any]:
    """Side-by-side metric rows with deltas, units, sources, coverage."""
    sides = {"left": _side(left, left_trace), "right": _side(right, right_trace)}
    detail = {name: _detailed(side) for name, side in sides.items()}
    specs: list[tuple[str, str, dict[str, tuple[Any, str, str]]]] = []

    def usage_row(metric: str, unit: str, scope: str) -> None:
        vals = {}
        for name, side in sides.items():
            usage = side["whole"] if scope == "whole" else side["credited"]
            value = _usage_value(usage, metric)
            source = ("whole-job usage" if scope == "whole"
                      else "credited step usage (not whole-job)")
            vals[name] = (value, "full" if value is not None else "unavailable",
                          source if value is not None else "unavailable")
        specs.append((metric if scope == "whole" else f"credited_step_{metric}",
                      unit, vals))

    specs.append(("outcome", "class", {
        name: (side["outcome"], "full" if side["outcome"] else "unavailable",
               "attempt outcome") for name, side in sides.items()}))
    usage_row("input_tokens", "tokens", "whole")
    usage_row("output_tokens", "tokens", "whole")
    total = {}
    for name, side in sides.items():
        i, o = (_usage_value(side["whole"], "input_tokens"),
                _usage_value(side["whole"], "output_tokens"))
        t = side["whole"].get("total_tokens") if isinstance(side["whole"], dict) else None
        value = t if isinstance(t, (int, float)) else (
            i + o if i is not None and o is not None else None)
        total[name] = (value, "full" if value is not None else "unavailable",
                       "whole-job usage" if value is not None else "unavailable")
    specs.append(("total_tokens", "tokens", total))
    usage_row("cost_usd", "USD", "whole")
    specs.append(("elapsed_seconds", "seconds",
                  {name: _elapsed(side) for name, side in sides.items()}))
    for metric, unit in [("tool_calls", "calls"), ("successful_tool_calls", "calls"),
                         ("tool_errors", "errors"), ("distinct_files_read", "files"),
                         ("distinct_files_changed", "files"), ("repeated_reads", "reads"),
                         ("failed_commands", "commands"), ("test_invocations", "invocations"),
                         ("recovered_errors", "errors"),
                         ("time_to_first_edit_seconds", "seconds")]:
        specs.append((metric, unit, {
            name: (detail[name][metric][0], detail[name][metric][1],
                   sides[name]["event_source"]) for name in sides}))
    usage_row("input_tokens", "tokens", "credited")
    usage_row("cost_usd", "USD", "credited")

    rows = []
    for metric, unit, vals in specs:
        lv, rv = vals["left"][0], vals["right"][0]
        numeric = isinstance(lv, (int, float)) and isinstance(rv, (int, float))
        delta = rv - lv if numeric else None
        percent = (delta / lv * 100) if numeric and lv != 0 else None
        if numeric and lv == 0 and rv != 0:
            why = "Left baseline is zero, so a percent delta is undefined (not infinite)."
        elif delta is None:
            why = ("Unavailable on at least one side; shown as unavailable, "
                   "not zero, and no delta is claimed.")
        else:
            why = f"Right minus left, in {unit}; sources and coverage per side."
        rows.append({
            "metric": metric, "unit": unit, "left": lv, "right": rv,
            "delta": delta, "delta_percent": percent,
            "source": {"left": vals["left"][2], "right": vals["right"][2]},
            "coverage": {"left": vals["left"][1], "right": vals["right"][1]},
            "explanation": why,
        })
    return {"rows": rows, "action_mapping": ACTION_MAPPING,
            "usage_aliases": USAGE_ALIASES, "path_normalization": PATH_NORMALIZATION,
            "notes": ["Attempts are counted separately from successful actions.",
                      "Test invocations are counted, not test counts.",
                      "Credited-step usage never fills whole-job totals."]}
