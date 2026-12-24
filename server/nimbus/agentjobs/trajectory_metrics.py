"""Explain differences in effort, cost and recovery between two attempts (#124).

:func:`compare_metrics` builds a side-by-side metric table over two
normalized attempts (:mod:`nimbus.agentjobs.trajectory`, #122), each
optionally carrying a user-supplied trace (:mod:`nimbus.agentjobs.trajectory_trace`,
#123). Every row states its unit, both values, the delta (right minus left),
where each side's value came from, how completely the evidence covers it, and
a plain-language explanation.

**What a value may never do.** A metric the evidence cannot support is
``None`` with coverage ``unavailable`` -- never a zero, and never inferred
from aggregate counts. A real zero stays zero; a zero baseline makes
``delta_percent`` ``None`` with a zero-baseline explanation, because a
percentage of nothing is meaningless. Whole-job token and cost rows read the
attempt's own usage only; the credited step's usage appears solely in the
``credited_step_*`` rows and never fills a whole-job total.

**Where detailed-action metrics come from.** Counts of tool calls, files
read or changed, failed commands, test invocations and recovered errors come
from detailed steps (a native run's recorded tool calls) or from attached
trace events -- the row's ``source`` says which. Summary-only steps (an
Updraft job's step summaries) make these metrics unavailable: a step summary
records aggregate usage, not individual actions, so no count is derived from
it.

**How actions are classified.** Tool names and trace event types are mapped
to four canonical actions -- ``read``, ``edit``, ``command``, ``test`` --
through :data:`ACTION_ALIASES`, returned in the output as
``action_mapping``. A shell command that invokes a test runner (``Bash``
running ``npm test``, ``pytest`` and friends) counts as a ``test``, not a
plain ``command``. Paths are normalized before comparison
(:func:`normalize_path`): ``./src//a.py`` and ``src\\a.py`` are the same
file as ``src/a.py``, dot segments resolve, and case is preserved, so
``Src/A.py`` and ``src/a.py`` stay distinct. The rules are returned as
``path_normalization``.

**Attempts are not successes.** ``tool_calls`` counts every recorded
attempt; ``successful_tool_calls`` counts only those that succeeded, and
``tool_errors`` those that failed. ``test_invocations`` counts test runs,
not the tests inside them. ``recovered_errors`` counts a failed action that
a later action of the same type and target succeeded at -- a retry that
worked, which is the recovery story this table exists to tell.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

# --------------------------------------------------------------------------- #
# Action mapping: tool names and event types to canonical actions
# --------------------------------------------------------------------------- #

#: Canonical action kinds, in the order the mapping documents them.
ACTION_KINDS = ("read", "edit", "command", "test")

#: Aliases that map a tool name or trace event type to a canonical action.
#: Matching is case-insensitive and treats ``-`` and ``_`` alike.
ACTION_ALIASES: dict[str, tuple[str, ...]] = {
    "read": (
        "read",
        "read_file",
        "readfile",
        "file_read",
        "view",
        "view_file",
        "open",
        "open_file",
        "get_file",
        "cat",
    ),
    "edit": (
        "edit",
        "edit_file",
        "str_replace_editor",
        "str_replace",
        "write",
        "write_file",
        "apply_patch",
        "patch",
        "create_file",
        "delete_file",
        "move_file",
        "rename_file",
    ),
    "command": (
        "command",
        "bash",
        "shell",
        "run_command",
        "run",
        "exec",
        "execute",
        "terminal",
        "run_shell_command",
    ),
    "test": (
        "test",
        "tests",
        "run_test",
        "run_tests",
        "test_run",
        "pytest",
        "unittest",
        "npm_test",
        "run_test_suite",
        "verify",
        "check",
    ),
}

#: Substrings that mark a shell command as invoking a test runner. A
#: ``command``-class tool whose command line contains one of these is
#: classified as a ``test`` action instead (#124: ``Bash`` + ``npm test``).
TEST_COMMAND_PATTERNS: tuple[str, ...] = (
    "pytest",
    "python -m pytest",
    "python -m unittest",
    "npm test",
    "npm run test",
    "npm run test:",
    "yarn test",
    "pnpm test",
    "bun test",
    "go test",
    "cargo test",
    "cargo nextest",
    "mvn test",
    "mvn verify",
    "gradle test",
    "gradlew test",
    "./gradlew test",
    "jest",
    "vitest",
    "mocha",
    "rspec",
    "phpunit",
    "make test",
    "make check",
    "tox",
    "nox",
)

#: Input keys that may carry a shell command line, in priority order.
_COMMAND_KEYS = ("command", "cmd", "command_line", "script")

#: Input keys that may carry a file path, in priority order.
_PATH_KEYS = ("path", "file", "file_path", "filename", "target_file")

#: Input keys that may carry an action target (a test file, a command
#: description), in priority order.
_TARGET_KEYS = ("target", "test_target", "suite")


# --------------------------------------------------------------------------- #
# Usage aliases: provider-specific field names to canonical metrics
# --------------------------------------------------------------------------- #

#: Aliases that map a usage/telemetry/metrics field to a canonical metric.
#: The first alias present in the mapping wins; the mapping actually used is
#: returned in the output as ``usage_aliases``.
USAGE_ALIASES: dict[str, tuple[str, ...]] = {
    "input_tokens": ("input_tokens", "prompt_tokens", "inputTokens", "promptTokens"),
    "output_tokens": (
        "output_tokens",
        "completion_tokens",
        "outputTokens",
        "completionTokens",
    ),
    "total_tokens": ("total_tokens", "totalTokens"),
    "cost_usd": (
        "cost_usd",
        "total_cost",
        "total_cost_usd",
        "cost",
        "costUsd",
        "totalCost",
    ),
    "elapsed_seconds": ("elapsed_seconds", "duration_seconds", "elapsed", "duration_s"),
    "elapsed_ms": ("duration_ms", "elapsed_ms", "durationMs", "elapsedMs"),
}

#: Human-readable description of the path normalization rules, returned as
#: ``path_normalization`` so a consumer can document them without reading
#: the source.
PATH_NORMALIZATION_RULES = (
    "Backslashes become forward slashes; repeated and leading './' separators "
    "collapse; '.' segments drop and '..' resolves against the preceding "
    "segment; case is preserved, so 'Src/A.py' and 'src/a.py' are distinct."
)


def normalize_path(path: str) -> str:
    """A file path in canonical form for comparison.

    ``./src//a.py``, ``src\\a.py`` and ``src/./a.py`` all normalize to
    ``src/a.py``; ``src/../lib/a.py`` normalizes to ``lib/a.py``. Case is
    preserved: normalization never folds case, because on case-sensitive
    filesystems the two paths are different files.
    """
    segments: list[str] = []
    for segment in str(path).replace("\\", "/").split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if segments:
                segments.pop()
            continue
        segments.append(segment)
    return "/".join(segments)


# --------------------------------------------------------------------------- #
# Action classification
# --------------------------------------------------------------------------- #


def _normalize_name(name: Any) -> str:
    """A tool or event-type name in the form aliases are matched against."""
    return str(name or "").strip().lower().replace("-", "_").replace(" ", "_")


def _first_string(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _is_test_command(command: str) -> bool:
    """Whether a shell command line invokes a test runner."""
    lowered = command.lower()
    return any(pattern in lowered for pattern in TEST_COMMAND_PATTERNS)


def classify_action(name: Any, context: Mapping[str, Any] | None = None) -> str:
    """The canonical action a tool name or event type maps to.

    Returns one of ``read``, ``edit``, ``command``, ``test`` or ``other``.
    A ``command``-class tool whose command line (from ``context``) invokes a
    test runner is classified as ``test``.
    """
    normalized = _normalize_name(name)
    context = context if isinstance(context, Mapping) else {}
    for kind in ACTION_KINDS:
        if normalized in ACTION_ALIASES[kind]:
            if kind == "command":
                command = _first_string(context, _COMMAND_KEYS)
                if command and _is_test_command(command):
                    return "test"
            return kind
    # No alias matched; a command line that runs tests is still a test.
    command = _first_string(context, _COMMAND_KEYS)
    if command and _is_test_command(command):
        return "test"
    return "other"


# --------------------------------------------------------------------------- #
# Input normalization
# --------------------------------------------------------------------------- #

#: Top-level keys that may hold an attempt's whole-job usage, in priority
#: order (#122 normalized attempts use ``usage``; flat equivalents may use
#: ``telemetry`` or ``metrics``).
_USAGE_KEYS = ("usage", "telemetry", "metrics")


def _usage_of(attempt: Mapping[str, Any]) -> tuple[Mapping[str, Any] | None, str | None]:
    """The attempt's whole-job usage and the key it was found under."""
    for key in _USAGE_KEYS:
        value = attempt.get(key)
        if isinstance(value, Mapping):
            return value, key
    return None, None


def _usage_value(usage: Mapping[str, Any] | None, canonical: str) -> tuple[Any, str | None]:
    """The value of a canonical metric in a usage mapping, and the alias used.

    Returns ``(None, None)`` when no alias is present -- a missing value is
    never read as zero.
    """
    if not isinstance(usage, Mapping):
        return None, None
    for alias in USAGE_ALIASES[canonical]:
        if alias in usage and usage[alias] is not None:
            return usage[alias], alias
    return None, None


def _trace_events(trace: Any) -> list[Mapping[str, Any]]:
    """The events of a trace input, whichever of the three forms it takes.

    Accepts a #123 normalized trace (``{..., "events": [...]}``), an
    attachment (``{..., "trace": {...}}``) or a bare event list. Anything
    else yields no events.
    """
    if isinstance(trace, Mapping):
        inner = trace.get("trace")
        if isinstance(inner, Mapping):
            trace = inner
        events = trace.get("events")
        if isinstance(events, list):
            return [e for e in events if isinstance(e, Mapping)]
        return []
    if isinstance(trace, list):
        return [e for e in trace if isinstance(e, Mapping)]
    return []


def _parse_timestamp(value: Any) -> datetime | None:
    """An ISO-8601 timestamp as a datetime, or ``None`` when absent/invalid.

    A naive timestamp (no offset) is read as UTC, so timestamps never mix
    naive and aware datetimes when they are compared or subtracted.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


# --------------------------------------------------------------------------- #
# Detailed actions, from steps or trace events
# --------------------------------------------------------------------------- #

#: Step kinds that record one detailed action each (a native run's recorded
#: tool calls, #122). Anything else -- an Updraft job's step summaries -- is
#: aggregate evidence and yields no actions.
_DETAILED_STEP_KINDS = frozenset({"tool_call"})


def _target_text(raw: str | None) -> str | None:
    """An action's target identity: a path normalizes like one, while a
    command line keeps its text -- it is not a path."""
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    if any(character.isspace() for character in text):
        return text
    return normalize_path(text)


def _action_target(
    kind: str, path: str | None, explicit: str | None, command: str | None
) -> str | None:
    """The identity a recovery matches on: the file for reads and edits,
    the command line or explicit target for commands and tests."""
    if kind in ("read", "edit"):
        if path:
            return normalize_path(path)
        return _target_text(explicit)
    return _target_text(explicit or command)


def _action_from_step(step: Mapping[str, Any]) -> dict[str, Any]:
    """One detailed action from a native run's recorded tool call."""
    name = step.get("name")
    raw_input = step.get("input")
    context = raw_input if isinstance(raw_input, Mapping) else {}
    kind = classify_action(name, context)
    path = _first_string(context, _PATH_KEYS)
    explicit = _first_string(context, _TARGET_KEYS)
    command = _first_string(context, _COMMAND_KEYS)
    # A recorded ``error`` field says whether the call succeeded; a step
    # with no such field records nothing either way.
    succeeded = step.get("error") is None if "error" in step else None
    return {
        "kind": kind,
        "name": str(name) if name is not None else None,
        "path": normalize_path(path) if path else None,
        "target": _action_target(kind, path, explicit, command),
        "succeeded": succeeded,
        "timestamp": _parse_timestamp(step.get("timestamp")),
        "duration_ms": step.get("duration_ms"),
    }


def _action_from_event(event: Mapping[str, Any]) -> dict[str, Any]:
    """One detailed action from a #123 trace event."""
    name = event.get("type") or event.get("action")
    kind = classify_action(name, event)
    status = event.get("status")
    path = event.get("path")
    path = path if isinstance(path, str) and path.strip() else None
    target = event.get("target")
    target = target if isinstance(target, str) and target.strip() else None
    succeeded: bool | None
    if isinstance(status, str) and status.strip():
        succeeded = status.strip().lower() in ("success", "succeeded", "ok", "passed")
    else:
        succeeded = None
    return {
        "kind": kind,
        "name": str(name) if name is not None else None,
        "path": normalize_path(path) if path else None,
        "target": _action_target(kind, path, target, None),
        "succeeded": succeeded,
        "timestamp": _parse_timestamp(event.get("timestamp")),
        "duration_ms": event.get("duration_ms"),
    }


def _extract_actions(
    attempt: Mapping[str, Any], trace: Any
) -> dict[str, Any]:
    """The detailed actions of one side, and where they came from.

    An attached trace takes precedence: it is the evidence its author
    attached for this comparison. Without one, detailed steps (recorded tool
    calls) provide the actions. Summary-only steps provide none -- the
    result says so, and the caller marks the detailed-action metrics
    unavailable rather than inferring counts.
    """
    events = _trace_events(trace)
    if events:
        return {
            "actions": [_action_from_event(event) for event in events],
            "source": "trace",
            "summary_only": False,
        }
    steps = attempt.get("steps")
    if not isinstance(steps, list):
        steps = []
    detailed = [
        step
        for step in steps
        if isinstance(step, Mapping) and step.get("kind") in _DETAILED_STEP_KINDS
    ]
    if detailed:
        return {
            "actions": [_action_from_step(step) for step in detailed],
            "source": "steps",
            "summary_only": False,
        }
    if steps:
        return {"actions": [], "source": None, "summary_only": True}
    return {"actions": [], "source": None, "summary_only": False}


# --------------------------------------------------------------------------- #
# Per-side metric computation
# --------------------------------------------------------------------------- #

#: The detailed-action metrics, in row order. Each is unavailable when the
#: side has no detailed evidence.
_DETAILED_METRICS = (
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


def _numeric(value: Any) -> float | None:
    """A usage value as a float, or ``None`` when it is not a real number.

    Booleans are refused: ``true`` is not a token count.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _compute_side(
    attempt: Mapping[str, Any], actions_info: Mapping[str, Any]
) -> dict[str, Any]:
    """Every metric for one side, each with value, coverage and source."""
    usage, usage_key = _usage_of(attempt)
    actions: list[dict[str, Any]] = actions_info.get("actions") or []
    action_source = actions_info.get("source")
    summary_only = bool(actions_info.get("summary_only"))
    metrics: dict[str, Any] = {}

    def put(
        key: str, value: Any, coverage: str, source: str | None, note: str | None = None
    ) -> None:
        entry: dict[str, Any] = {"value": value, "coverage": coverage, "source": source}
        if note:
            entry["note"] = note
        metrics[key] = entry

    # -- Outcome (categorical) --------------------------------------------- #
    outcome = attempt.get("outcome")
    outcome = outcome if isinstance(outcome, Mapping) else {}
    outcome_class = outcome.get("outcome_class") or attempt.get("outcome_class")
    put(
        "outcome",
        outcome_class,
        "full" if outcome_class is not None else "unavailable",
        "outcome" if outcome_class is not None else None,
    )

    # -- Whole-job usage ---------------------------------------------------- #
    def usage_metric(key: str) -> None:
        value, alias = _usage_value(usage, key)
        number = _numeric(value)
        if number is None:
            put(
                key,
                None,
                "unavailable",
                None,
                "no usage recorded" if usage is None else f"usage has no {key}",
            )
            return
        put(key, number, "full", f"{usage_key}.{alias}")

    usage_metric("input_tokens")
    usage_metric("output_tokens")
    usage_metric("total_tokens")
    usage_metric("cost_usd")

    # -- Elapsed seconds ----------------------------------------------------- #
    # Whole-job usage first; summed step durations only when every detailed
    # event carries one (#124).
    elapsed, elapsed_alias = _usage_value(usage, "elapsed_seconds")
    elapsed_number = _numeric(elapsed)
    if elapsed_number is not None:
        put("elapsed_seconds", elapsed_number, "full", f"{usage_key}.{elapsed_alias}")
    else:
        elapsed_ms, ms_alias = _usage_value(usage, "elapsed_ms")
        ms_number = _numeric(elapsed_ms)
        if ms_number is not None:
            put("elapsed_seconds", ms_number / 1000.0, "full", f"{usage_key}.{ms_alias}")
        elif actions and all(
            _numeric(action.get("duration_ms")) is not None for action in actions
        ):
            total_ms = sum(float(action["duration_ms"]) for action in actions)
            put(
                "elapsed_seconds",
                total_ms / 1000.0,
                "partial",
                f"{action_source}.duration_ms",
                "summed from detailed event durations; no whole-job duration recorded",
            )
        elif summary_only:
            put(
                "elapsed_seconds",
                None,
                "unavailable",
                None,
                "step summaries record no per-event durations to sum",
            )
        else:
            put("elapsed_seconds", None, "unavailable", None, "no duration recorded")

    # -- Detailed-action metrics -------------------------------------------- #
    if action_source is None:
        reason = (
            "summary-only steps record aggregates, not individual actions"
            if summary_only
            else "no detailed steps or trace events recorded"
        )
        for key in _DETAILED_METRICS:
            put(key, None, "unavailable", None, reason)
    else:
        source_label = f"{action_source} events" if action_source == "trace" else "steps"
        tool_calls = len(actions)
        succeeded = [a for a in actions if a["succeeded"] is True]
        failed = [a for a in actions if a["succeeded"] is False]
        unknown = [a for a in actions if a["succeeded"] is None]
        put("tool_calls", float(tool_calls), "full", source_label)
        coverage = "partial" if unknown else "full"
        note = (
            f"{len(unknown)} action(s) recorded no success/failure status"
            if unknown
            else None
        )
        put("successful_tool_calls", float(len(succeeded)), coverage, source_label, note)
        put("tool_errors", float(len(failed)), coverage, source_label, note)

        reads = [a for a in actions if a["kind"] == "read"]
        edits = [a for a in actions if a["kind"] == "edit"]
        commands = [a for a in actions if a["kind"] == "command"]
        tests = [a for a in actions if a["kind"] == "test"]

        def file_metric(key: str, selected: list[dict[str, Any]], noun: str) -> int:
            with_path = [a for a in selected if a["path"]]
            missing = len(selected) - len(with_path)
            distinct = len({a["path"] for a in with_path})
            put(
                key,
                float(distinct),
                "partial" if missing else "full",
                source_label,
                f"{missing} {noun} action(s) recorded no path" if missing else None,
            )
            return missing

        read_missing = file_metric("distinct_files_read", reads, "read")
        file_metric("distinct_files_changed", edits, "edit")

        # Repeated reads: reads of a path beyond the first, over paths that
        # were recorded. Reads without a path cannot repeat a known file.
        seen: dict[str, int] = {}
        for action in reads:
            if action["path"]:
                seen[action["path"]] = seen.get(action["path"], 0) + 1
        repeated = sum(count - 1 for count in seen.values() if count > 1)
        put(
            "repeated_reads",
            float(repeated),
            "partial" if read_missing else "full",
            source_label,
            f"{read_missing} read action(s) recorded no path"
            if read_missing
            else None,
        )

        failed_commands = [a for a in commands if a["succeeded"] is False]
        put(
            "failed_commands",
            float(len(failed_commands)),
            "partial" if unknown else "full",
            source_label,
            note,
        )
        # Test invocations count test runs, not the tests inside them.
        put("test_invocations", float(len(tests)), "full", source_label)

        # Recovered errors: a failed action a later action of the same kind
        # and target succeeded at. An action with no recorded target cannot
        # be matched to a later one, so it never counts as recovered.
        recovered = 0
        for index, action in enumerate(actions):
            if action["succeeded"] is not False or action["target"] is None:
                continue
            key = (action["kind"], action["target"])
            for later in actions[index + 1 :]:
                if later["succeeded"] is True and (later["kind"], later["target"]) == key:
                    recovered += 1
                    break
        put("recovered_errors", float(recovered), "full", source_label)

        # Time to first edit: first timestamp to the first edit's timestamp.
        # Needs timestamps on both; without them it is unavailable.
        stamps = [a["timestamp"] for a in actions if a["timestamp"] is not None]
        first_edit = next(
            (a for a in actions if a["kind"] == "edit" and a["timestamp"] is not None),
            None,
        )
        if first_edit is not None and stamps:
            start = min(stamps)
            put(
                "time_to_first_edit_seconds",
                (first_edit["timestamp"] - start).total_seconds(),
                "full",
                source_label,
                "measured from the first recorded event to the first edit",
            )
        elif first_edit is None and not any(a["kind"] == "edit" for a in actions):
            put(
                "time_to_first_edit_seconds",
                None,
                "unavailable",
                None,
                "no edit action recorded",
            )
        else:
            put(
                "time_to_first_edit_seconds",
                None,
                "unavailable",
                None,
                "timestamps are missing, so elapsed time to the first edit "
                "cannot be computed",
            )

    # -- Credited-step usage ------------------------------------------------- #
    # The credited step's own usage, and only here: it never fills a
    # whole-job total (#124).
    credited = attempt.get("credited_step")
    credited_usage: Mapping[str, Any] | None = None
    if isinstance(credited, Mapping):
        candidate = credited.get("usage")
        if isinstance(candidate, Mapping):
            credited_usage = candidate
    if credited_usage is None:
        # Fall back to the step the credited marker points at.
        steps = attempt.get("steps")
        if isinstance(credited, Mapping) and isinstance(steps, list):
            index = credited.get("index")
            if isinstance(index, int) and 0 <= index < len(steps):
                step = steps[index]
                if isinstance(step, Mapping) and isinstance(step.get("usage"), Mapping):
                    credited_usage = step["usage"]
    for key, canonical in (
        ("credited_step_input_tokens", "input_tokens"),
        ("credited_step_cost_usd", "cost_usd"),
    ):
        value, alias = _usage_value(credited_usage, canonical)
        number = _numeric(value)
        if number is None:
            put(
                key,
                None,
                "unavailable",
                None,
                "no credited step usage recorded"
                if credited_usage is None
                else f"credited step usage has no {canonical}",
            )
        else:
            put(key, number, "full", f"credited_step.usage.{alias}")

    return metrics


# --------------------------------------------------------------------------- #
# Rows
# --------------------------------------------------------------------------- #

#: The rows, in order, with their units. #124's interface contract.
ROW_SPEC: tuple[tuple[str, str], ...] = (
    ("outcome", "class"),
    ("input_tokens", "tokens"),
    ("output_tokens", "tokens"),
    ("total_tokens", "tokens"),
    ("cost_usd", "usd"),
    ("elapsed_seconds", "seconds"),
    ("tool_calls", "count"),
    ("successful_tool_calls", "count"),
    ("tool_errors", "count"),
    ("distinct_files_read", "files"),
    ("distinct_files_changed", "files"),
    ("repeated_reads", "count"),
    ("failed_commands", "count"),
    ("test_invocations", "count"),
    ("recovered_errors", "count"),
    ("time_to_first_edit_seconds", "seconds"),
    ("credited_step_input_tokens", "tokens"),
    ("credited_step_cost_usd", "usd"),
)


def _build_row(
    metric: str, unit: str, left: Mapping[str, Any], right: Mapping[str, Any]
) -> dict[str, Any]:
    """One comparison row: both values, the delta, and the honestly stated
    coverage and source of each side."""
    left_value = left.get("value")
    right_value = right.get("value")
    explanations: list[str] = []

    delta: float | None = None
    delta_percent: float | None = None
    if metric == "outcome":
        # Categorical: the values are classes, not quantities.
        if left_value != right_value and left_value is not None and right_value is not None:
            explanations.append(f"outcome differs: {left_value} vs {right_value}")
        elif left_value is not None and right_value is not None:
            explanations.append("both attempts share the outcome class")
    elif left_value is None or right_value is None:
        missing = [
            side for side, value in (("left", left_value), ("right", right_value))
            if value is None
        ]
        explanations.append(f"unavailable on the {' and '.join(missing)} side(s)")
    else:
        delta = float(right_value) - float(left_value)
        if float(left_value) == 0.0:
            # A zero baseline: the delta is real, the percentage is not.
            delta_percent = None
            explanations.append(
                "left baseline is zero, so a percentage change is undefined"
            )
        else:
            delta_percent = delta / abs(float(left_value)) * 100.0

    for side, entry in (("left", left), ("right", right)):
        note = entry.get("note")
        if note:
            explanations.append(f"{side}: {note}")

    return {
        "metric": metric,
        "unit": unit,
        "left": left_value,
        "right": right_value,
        "delta": delta,
        "delta_percent": delta_percent,
        "source": {"left": left.get("source"), "right": right.get("source")},
        "coverage": {
            "left": left.get("coverage", "unavailable"),
            "right": right.get("coverage", "unavailable"),
        },
        "explanation": "; ".join(explanations),
    }


# --------------------------------------------------------------------------- #
# The comparison
# --------------------------------------------------------------------------- #


def compare_metrics(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    *,
    left_trace: Any = None,
    right_trace: Any = None,
) -> dict[str, Any]:
    """A side-by-side metric table over two attempts, with deltas and the
    evidence each value rests on.

    Args:
        left, right: A #122 normalized attempt (or a flat equivalent with
            ``outcome``, ``evidence_level``, ``usage``/``telemetry``/
            ``metrics`` and ``steps``).
        left_trace, right_trace: An optional #123 normalized trace, an
            attachment carrying one, or a bare event list, supplying
            detailed actions the attempt itself did not record.

    Returns:
        ``rows`` in the contract's order, each with ``metric``, ``unit``,
        ``left``, ``right``, ``delta`` (right minus left), ``delta_percent``,
        ``source`` and ``coverage`` per side, and an ``explanation``;
        plus ``action_mapping``, ``usage_aliases``, ``path_normalization``
        and ``notes`` documenting the rules the table was built by.
    """
    left = left if isinstance(left, Mapping) else {}
    right = right if isinstance(right, Mapping) else {}
    left_actions = _extract_actions(left, left_trace)
    right_actions = _extract_actions(right, right_trace)
    left_metrics = _compute_side(left, left_actions)
    right_metrics = _compute_side(right, right_actions)

    rows = [
        _build_row(metric, unit, left_metrics[metric], right_metrics[metric])
        for metric, unit in ROW_SPEC
    ]

    notes: list[str] = []
    for side, attempt, actions_info in (
        ("left", left, left_actions),
        ("right", right, right_actions),
    ):
        source = actions_info.get("source")
        if actions_info.get("summary_only"):
            notes.append(
                f"The {side} attempt records summary-only steps: detailed-action "
                "metrics are unavailable for it, never inferred from aggregates."
            )
        elif source == "trace":
            notes.append(
                f"The {side} side's detailed-action metrics come from its "
                "user-supplied trace."
            )
        elif source is None:
            evidence = attempt.get("evidence_level")
            if evidence in ("aggregate", "identity_only"):
                notes.append(
                    f"The {side} attempt's evidence level is {evidence!r}: no "
                    "detailed actions were recorded, so detailed-action metrics "
                    "are unavailable for it."
                )

    return {
        "rows": rows,
        "action_mapping": {
            kind: list(ACTION_ALIASES[kind]) for kind in ACTION_KINDS
        },
        "usage_aliases": {key: list(value) for key, value in USAGE_ALIASES.items()},
        "path_normalization": PATH_NORMALIZATION_RULES,
        "notes": notes,
    }
