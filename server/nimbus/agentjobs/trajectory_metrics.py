"""Side-by-side metric table with deltas, units, sources and explanations (#124).

Part of #114; builds on the #122 normalized attempt and the #123 trace.
:func:`compare_metrics` takes two attempts (a #122 normalized attempt or a
flat equivalent) and optional traces, and returns one row per metric, in a
fixed order, each with its unit, both values, the delta (right minus left),
where each side's value came from, how complete that side's evidence is, and
a human explanation.

The rules that keep the table honest:

* **Unavailable is ``None``, never 0.** A side that did not record a value
  gets ``null`` and ``coverage: "unavailable"``; the delta and percent are
  ``null`` too. A real zero stays ``0`` -- and when the left (baseline) value
  is zero, ``delta_percent`` is ``None`` with a zero-baseline explanation,
  because a percentage of nothing is meaningless.
* **Whole-job usage only fills whole-job rows.** Token and cost rows read the
  attempt's own ``usage``/``telemetry``/``metrics``. The credited step's usage
  appears only in the ``credited_step_*`` rows and never fills a whole-job
  total -- the two measure different things (every step summed vs the one
  step the outcome is credited to).
* **Detailed-action metrics come from detailed evidence only.** Tool calls,
  files read/changed, commands, tests and recoveries are counted from
  detailed steps (a native run's recorded calls) or from an attached trace's
  events -- the row's ``source`` says which. Summary-only steps (an Updraft
  job's step list) make them ``unavailable``; they are never inferred from
  aggregate counts, because a count cannot say *which* files or commands.
* **Attempts are not successes, and invocations are not counts.**
  ``tool_calls`` counts every attempt; ``successful_tool_calls`` counts the
  ones that succeeded; ``tool_errors`` the ones that failed.
  ``test_invocations`` counts test *runs*, not the tests inside them.
* **Paths are normalized before comparing** (``./src//a.py`` == ``src/a.py``,
  backslashes become slashes, dot segments resolve; case is preserved), and
  the normalization is documented in the output. A read or edit with no
  recorded path makes the file metrics ``partial``, not wrong.
* **Elapsed time falls back to summed step durations only when every
  detailed event has one** -- a partial sum would understate the elapsed
  time silently. Time-to-first-edit needs timestamps; without them it is
  unavailable.
* **Recovered errors** are failed actions that later succeeded with the same
  type and target: the attempt hit an error and got past it.

Usage aliases (``prompt_tokens``, ``completion_tokens``, ``total_cost``,
``duration_ms`` and friends) are normalized to the canonical names; the
mapping actually applied is returned in ``usage_aliases``.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

# --------------------------------------------------------------------------- #
# Action mapping: the four kinds of detailed action, with their aliases
# --------------------------------------------------------------------------- #

#: Canonical kind -> aliases that map to it. Matching is case-insensitive on
#: the tool/event name, with ``-``/`` ``/``.`` treated as ``_``. A command
#: whose text runs a test runner (``npm test``, ``pytest`` ...) is a ``test``
#: invocation, not a plain command -- see :func:`map_action`.
ACTION_MAPPING: dict[str, list[str]] = {
    "read": [
        "read",
        "read_file",
        "readfile",
        "view",
        "view_file",
        "viewfile",
        "open",
        "open_file",
        "get_file",
        "getfile",
        "cat",
        "head",
        "less",
        "show_file",
        "showfile",
        "file_read",
        "fileread",
    ],
    "edit": [
        "edit",
        "edit_file",
        "editfile",
        "str_replace_editor",
        "strreplaceeditor",
        "str_replace",
        "write",
        "write_file",
        "writefile",
        "create",
        "create_file",
        "createfile",
        "patch",
        "apply_patch",
        "applypatch",
        "insert",
        "delete",
        "delete_file",
        "remove",
        "remove_file",
        "rename",
        "move",
        "copy",
        "save",
        "save_file",
        "update",
        "update_file",
        "file_edit",
        "fileedit",
        "file_write",
        "filewrite",
    ],
    "command": [
        "bash",
        "sh",
        "shell",
        "zsh",
        "cmd",
        "powershell",
        "pwsh",
        "terminal",
        "exec",
        "execute",
        "command",
        "run_command",
        "runcommand",
        "run",
        "shell_command",
        "shellcommand",
    ],
    "test": [
        "test",
        "tests",
        "run_test",
        "runtest",
        "run_tests",
        "runtests",
        "pytest",
        "jest",
        "mocha",
        "vitest",
        "go_test",
        "gotest",
        "cargo_test",
        "cargotest",
        "maven",
        "gradle",
        "npm_test",
        "npmtest",
        "test_run",
        "testrun",
    ],
}

#: Command-line tokens that mark a command as a test invocation. A ``bash``
#: call whose command text contains one of these is counted under ``test``,
#: not ``command`` -- ``Bash`` + ``npm test`` is a test invocation.
TEST_COMMAND_MARKERS = (
    "pytest",
    "npm test",
    "npm run test",
    "yarn test",
    "pnpm test",
    "jest",
    "vitest",
    "mocha",
    "go test",
    "cargo test",
    "mvn test",
    "mvn verify",
    "gradle test",
    "./gradlew test",
    "make test",
    "tox",
    "nox",
    "unittest",
    "rspec",
    "phpunit",
    "dotnet test",
)


def _normalize_name(name: Any) -> str:
    """A tool/event name as a lookup key: lowercase, ``-``/`` ``/``.`` -> ``_``."""
    if not isinstance(name, str):
        return ""
    return name.strip().lower().replace("-", "_").replace(" ", "_").replace(".", "_")


#: alias (normalized) -> canonical kind, built once from :data:`ACTION_MAPPING`.
_ACTION_ALIASES: dict[str, str] = {
    _normalize_name(alias): kind
    for kind, aliases in ACTION_MAPPING.items()
    for alias in aliases
}


def map_action(name: Any, command_text: Any = None) -> str | None:
    """The canonical kind (``read``/``edit``/``command``/``test``) of an action.

    ``None`` when the name is not a known action. A command whose text runs a
    test runner is a ``test`` invocation, whatever the tool was called.
    """
    kind = _ACTION_ALIASES.get(_normalize_name(name))
    if kind == "command" and isinstance(command_text, str):
        lowered = command_text.lower()
        if any(marker in lowered for marker in TEST_COMMAND_MARKERS):
            return "test"
    return kind


# --------------------------------------------------------------------------- #
# Path normalization
# --------------------------------------------------------------------------- #

#: How paths are normalized before they are compared or counted. Returned in
#: the output so a reader can see the rules that were applied.
PATH_NORMALIZATION = {
    "rules": [
        "backslashs become forward slashes (Windows paths match POSIX ones)",
        "leading './' and duplicate slashes collapse ('./src//a.py' == 'src/a.py')",
        "'.' segments are removed and '..' segments resolve lexically",
        "a single trailing slash is dropped",
        "case is preserved: 'Src/A.py' and 'src/a.py' are different files",
    ],
    "examples": {
        "./src//a.py": "src/a.py",
        "src\\a.py": "src/a.py",
        "src/./a.py": "src/a.py",
        "src/../a.py": "a.py",
        "Src/A.py": "Src/A.py",
    },
}


def normalize_path(path: Any) -> str | None:
    """A path normalized for comparison, or ``None`` when there is no path.

    Case is preserved -- two paths that differ only in case are different
    files on a case-sensitive filesystem, and collapsing them would undercount.
    """
    if not isinstance(path, str) or not path.strip():
        return None
    value = path.strip().replace("\\", "/")
    # Resolve '.' and '..' lexically; a '..' that would climb above the root
    # is kept as-is rather than silently dropped.
    parts: list[str] = []
    for segment in value.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if parts and parts[-1] != "..":
                parts.pop()
            else:
                parts.append(segment)
            continue
        parts.append(segment)
    return "/".join(parts) if parts else None


# --------------------------------------------------------------------------- #
# Usage aliases
# --------------------------------------------------------------------------- #

#: Canonical usage key -> aliases that are read as that key. The first key
#: present in a usage mapping wins, in the order listed here. Returned in the
#: output as the mapping that was applied.
USAGE_ALIASES: dict[str, list[str]] = {
    "input_tokens": ["input_tokens", "inputTokens", "prompt_tokens", "promptTokens"],
    "output_tokens": ["output_tokens", "outputTokens", "completion_tokens", "completionTokens"],
    "total_tokens": ["total_tokens", "totalTokens"],
    "cost_usd": ["cost_usd", "costUsd", "total_cost", "totalCost", "cost"],
    "elapsed_seconds": [
        "elapsed_seconds",
        "elapsedSeconds",
        "duration_seconds",
        "durationSeconds",
        "duration_ms",
        "durationMs",
    ],
}

#: Aliases whose values are milliseconds, scaled to seconds when read as
#: ``elapsed_seconds``.
_MS_ALIASES = frozenset({"duration_ms", "durationMs"})

#: alias -> canonical key, for the returned mapping.
USAGE_ALIAS_MAP: dict[str, str] = {
    alias: canonical
    for canonical, aliases in USAGE_ALIASES.items()
    for alias in aliases
    if alias != canonical
}


def _usage_value(usage: Mapping[str, Any], canonical: str) -> tuple[Any, str | None]:
    """(value, key) of the first alias present, or ``(None, None)``."""
    for key in USAGE_ALIASES.get(canonical, [canonical]):
        if usage.get(key) is not None:
            return usage[key], key
    return None, None


def _number(value: Any) -> float | int | None:
    """A numeric value as int/float, or ``None`` for anything else (bool included)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    return None


def _usage_number(usage: Mapping[str, Any], canonical: str) -> float | int | None:
    """The numeric value of a canonical usage key, aliases and units normalized.

    A value read from a millisecond alias (``duration_ms``) is scaled to
    seconds when the canonical key is ``elapsed_seconds``.
    """
    value, key = _usage_value(usage, canonical)
    number = _number(value)
    if number is not None and canonical == "elapsed_seconds" and key in _MS_ALIASES:
        return number / 1000.0
    return number


# --------------------------------------------------------------------------- #
# Trace events
# --------------------------------------------------------------------------- #


def _trace_events(trace: Any) -> list[Mapping[str, Any]] | None:
    """The events of a #123 trace, attachment, or bare event list.

    ``None`` when no recognizable trace was given -- the side then falls
    back to its own steps. A list of events otherwise, possibly empty: an
    explicitly empty event list is real evidence of zero actions.
    """
    if trace is None:
        return None
    if isinstance(trace, list):
        return [event for event in trace if isinstance(event, Mapping)]
    if not isinstance(trace, Mapping):
        return None
    # A #123 attachment wraps the trace; a normalized trace carries events.
    inner = trace.get("trace")
    if isinstance(inner, Mapping):
        return _trace_events(inner)
    events = trace.get("events")
    if isinstance(events, list):
        return [event for event in events if isinstance(event, Mapping)]
    return None


# --------------------------------------------------------------------------- #
# One side's normalized data
# --------------------------------------------------------------------------- #

#: The fixed row order (#124).
METRIC_ORDER = (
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

#: Unit per metric. ``outcome`` is a class label, not a number.
METRIC_UNITS: dict[str, str] = {
    "outcome": "class",
    "input_tokens": "tokens",
    "output_tokens": "tokens",
    "total_tokens": "tokens",
    "cost_usd": "usd",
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
    "credited_step_cost_usd": "usd",
}


def _parse_timestamp(value: Any) -> datetime | None:
    """An ISO-8601 timestamp as a datetime, or ``None`` when absent/invalid."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed


def _event_path(event: Mapping[str, Any]) -> str | None:
    """The normalized path of an event.

    Read from ``path``, then a path-like ``target``, then ``input.path``
    (where a native run's recorded calls keep their arguments). A target
    that looks like a path (has a slash or a file extension) counts; a bare
    command name does not.
    """
    raw = event.get("path")
    if raw is None:
        target = event.get("target")
        if isinstance(target, str) and ("/" in target or "." in target):
            raw = target
    if raw is None:
        inputs = event.get("input")
        if isinstance(inputs, Mapping):
            for key in ("path", "file_path", "filePath", "filename", "file"):
                if inputs.get(key) is not None:
                    raw = inputs[key]
                    break
    return normalize_path(raw)


def _event_command_text(event: Mapping[str, Any]) -> str | None:
    """The command text of an event, for test-runner detection."""
    for key in ("command", "input", "summary", "target"):
        value = event.get(key)
        if isinstance(value, str):
            return value
        if isinstance(value, Mapping):
            for inner in ("command", "cmd", "commandLine"):
                if isinstance(value.get(inner), str):
                    return value[inner]
    return None


class _Side:
    """One side of the comparison: its attempt and trace, normalized."""

    def __init__(self, attempt: Any, trace: Any) -> None:
        self.attempt: Mapping[str, Any] = attempt if isinstance(attempt, Mapping) else {}
        self.trace_events = _trace_events(trace)

        outcome = self.attempt.get("outcome")
        self.outcome: Mapping[str, Any] = outcome if isinstance(outcome, Mapping) else {}
        self.outcome_class = self.outcome.get("outcome_class")
        self.outcome_status = self.outcome.get("status")
        self.evidence_level = self.attempt.get("evidence_level")

        # Whole-job usage: the attempt's own usage/telemetry/metrics, never a
        # step's. Aliases are normalized on read.
        raw_usage = (
            self.attempt.get("usage")
            or self.attempt.get("telemetry")
            or self.attempt.get("metrics")
            or {}
        )
        self.usage: Mapping[str, Any] = raw_usage if isinstance(raw_usage, Mapping) else {}

        # Detailed actions: from the trace when one is attached, else from
        # detailed steps (a native run's recorded calls). Summary-only steps
        # (an Updraft job's step list) provide no per-action detail.
        self.steps = self._detailed_steps()
        self.actions = self._actions()

    # -- detailed evidence -------------------------------------------------- #

    def _detailed_steps(self) -> list[Mapping[str, Any]] | None:
        """Detailed steps, or ``None`` when the attempt has only summaries.

        A #122 native run normalizes its recorded calls as steps of kind
        ``tool_call`` with a ``name``; those are detailed. An Updraft job's
        steps are summaries (kind/agent/model/usage, no per-action detail).
        A flat attempt may carry detailed steps directly.
        """
        steps = self.attempt.get("steps")
        if not isinstance(steps, list) or not steps:
            return None
        detailed = [
            step
            for step in steps
            if isinstance(step, Mapping)
            and (step.get("kind") == "tool_call" or step.get("name") is not None)
        ]
        return detailed or None

    def _actions(self) -> list[dict[str, Any]] | None:
        """Every detailed action, normalized, or ``None`` when there is no
        detailed evidence on this side.

        The trace wins when attached (it is the richer, user-supplied
        evidence); otherwise the attempt's detailed steps are used. Each
        action records its kind, path, success, duration and timestamp.
        """
        source: str | None = None
        raw: list[Mapping[str, Any]] | None = None
        if self.trace_events is not None:
            source = "trace"
            raw = self.trace_events
        elif self.steps is not None:
            source = "steps"
            raw = self.steps
        if raw is None:
            self.action_source = None
            return None
        self.action_source = source
        actions: list[dict[str, Any]] = []
        for event in raw:
            name = event.get("name") or event.get("type") or event.get("action")
            kind = map_action(name, _event_command_text(event))
            # Status: a trace event carries ``status``; a native call carries
            # ``error`` (None means it succeeded).
            status = event.get("status")
            error = event.get("error")
            if status is None:
                succeeded = error is None
            else:
                succeeded = str(status).lower() in ("success", "succeeded", "ok", "passed")
            duration = _number(event.get("duration_ms"))
            actions.append(
                {
                    "kind": kind,
                    "name": name,
                    "path": _event_path(event),
                    "target": event.get("target"),
                    "succeeded": succeeded,
                    "duration_ms": duration,
                    "timestamp": _parse_timestamp(event.get("timestamp")),
                    "has_duration": duration is not None,
                }
            )
        return actions

    # -- whole-job usage metrics -------------------------------------------- #

    def usage_metric(self, canonical: str) -> tuple[Any, str, str]:
        """(value, source, coverage) for a whole-job usage metric."""
        value = _usage_number(self.usage, canonical)
        if value is None:
            return None, "usage", "unavailable"
        return value, "usage", "full"

    def total_tokens(self) -> tuple[Any, str, str]:
        """Total tokens: reported, or input+output when both are present.

        Summing is only done when both parts were recorded -- a lone input
        count is not a total.
        """
        value = _usage_number(self.usage, "total_tokens")
        if value is not None:
            return value, "usage", "full"
        input_tokens = _usage_number(self.usage, "input_tokens")
        output_tokens = _usage_number(self.usage, "output_tokens")
        if input_tokens is not None and output_tokens is not None:
            return input_tokens + output_tokens, "usage", "full"
        return None, "usage", "unavailable"

    def elapsed_seconds(self) -> tuple[Any, str, str]:
        """Elapsed seconds: reported usage, else summed detailed durations.

        The fallback applies only when *every* detailed action recorded a
        duration -- a partial sum would understate the elapsed time silently.
        """
        value, source, coverage = self.usage_metric("elapsed_seconds")
        if value is not None:
            return value, source, coverage
        if self.actions:
            if all(action["has_duration"] for action in self.actions):
                total_ms = sum(action["duration_ms"] for action in self.actions)
                return total_ms / 1000.0, f"{self.action_source}_durations", "full"
            return None, "usage", "partial"
        return None, "usage", "unavailable"

    # -- credited-step usage ------------------------------------------------- #

    def _credited_step(self) -> Mapping[str, Any] | None:
        """The step marked credited, with its usage, when there is one."""
        steps = self.attempt.get("steps")
        if not isinstance(steps, list):
            return None
        for step in steps:
            if isinstance(step, Mapping) and step.get("credited"):
                return step
        credited = self.attempt.get("credited_step")
        if isinstance(credited, Mapping):
            index = credited.get("index")
            if isinstance(steps, list) and isinstance(index, int) and 0 <= index < len(steps):
                candidate = steps[index]
                if isinstance(candidate, Mapping):
                    return candidate
        return None

    def credited_metric(self, canonical: str) -> tuple[Any, str, str]:
        """(value, source, coverage) for a credited-step usage metric.

        Credited-step usage never fills a whole-job total; it appears only in
        the ``credited_step_*`` rows.
        """
        step = self._credited_step()
        if step is None:
            return None, "credited_step", "unavailable"
        usage = step.get("usage")
        if not isinstance(usage, Mapping):
            return None, "credited_step", "unavailable"
        value = _usage_number(usage, canonical)
        if value is None:
            return None, "credited_step", "unavailable"
        return value, "credited_step", "full"

    # -- detailed-action metrics -------------------------------------------- #

    def _require_actions(self) -> bool:
        return self.actions is not None

    def tool_calls(self) -> tuple[Any, str, str]:
        """Every action attempt, successful or not."""
        if not self._require_actions():
            return None, "unavailable", "unavailable"
        assert self.actions is not None
        known = [a for a in self.actions if a["kind"] is not None]
        return len(known), self.action_source or "steps", "full"

    def successful_tool_calls(self) -> tuple[Any, str, str]:
        if not self._require_actions():
            return None, "unavailable", "unavailable"
        assert self.actions is not None
        known = [a for a in self.actions if a["kind"] is not None]
        return sum(1 for a in known if a["succeeded"]), self.action_source or "steps", "full"

    def tool_errors(self) -> tuple[Any, str, str]:
        if not self._require_actions():
            return None, "unavailable", "unavailable"
        assert self.actions is not None
        known = [a for a in self.actions if a["kind"] is not None]
        return sum(1 for a in known if not a["succeeded"]), self.action_source or "steps", "full"

    def _file_metric(self, kinds: tuple[str, ...]) -> tuple[Any, str, str]:
        """Distinct normalized paths across the given action kinds.

        Coverage is ``partial`` when some action of those kinds recorded no
        path -- the count then covers only the paths that were recorded.
        """
        if not self._require_actions():
            return None, "unavailable", "unavailable"
        assert self.actions is not None
        relevant = [a for a in self.actions if a["kind"] in kinds]
        paths = {a["path"] for a in relevant if a["path"] is not None}
        missing = sum(1 for a in relevant if a["path"] is None)
        coverage = "partial" if missing else "full"
        return len(paths), self.action_source or "steps", coverage

    def distinct_files_read(self) -> tuple[Any, str, str]:
        return self._file_metric(("read",))

    def distinct_files_changed(self) -> tuple[Any, str, str]:
        return self._file_metric(("edit",))

    def repeated_reads(self) -> tuple[Any, str, str]:
        """Reads beyond the first of the same path: re-reading costs tokens."""
        if not self._require_actions():
            return None, "unavailable", "unavailable"
        assert self.actions is not None
        reads = [a for a in self.actions if a["kind"] == "read"]
        seen: set[str] = set()
        repeated = 0
        missing = 0
        for action in reads:
            if action["path"] is None:
                missing += 1
                continue
            if action["path"] in seen:
                repeated += 1
            else:
                seen.add(action["path"])
        coverage = "partial" if missing else "full"
        return repeated, self.action_source or "steps", coverage

    def failed_commands(self) -> tuple[Any, str, str]:
        """Command actions that failed (test invocations counted separately)."""
        if not self._require_actions():
            return None, "unavailable", "unavailable"
        assert self.actions is not None
        commands = [a for a in self.actions if a["kind"] == "command"]
        return (
            sum(1 for a in commands if not a["succeeded"]),
            self.action_source or "steps",
            "full",
        )

    def test_invocations(self) -> tuple[Any, str, str]:
        """Test *runs*, not the number of tests inside them."""
        if not self._require_actions():
            return None, "unavailable", "unavailable"
        assert self.actions is not None
        tests = [a for a in self.actions if a["kind"] == "test"]
        return len(tests), self.action_source or "steps", "full"

    def recovered_errors(self) -> tuple[Any, str, str]:
        """Failed actions that later succeeded with the same kind and target.

        The target is the normalized path when there is one, else the raw
        target/name -- the same file or command that failed and then worked.
        """
        if not self._require_actions():
            return None, "unavailable", "unavailable"
        assert self.actions is not None

        def key(action: Mapping[str, Any]) -> tuple[Any, Any]:
            return (action["kind"], action["path"] or action["target"] or action["name"])

        recovered = 0
        failed: dict[tuple[Any, Any], int] = {}
        for action in self.actions:
            if action["kind"] is None:
                continue
            k = key(action)
            if action["succeeded"]:
                if failed.get(k, 0) > 0:
                    recovered += 1
                    failed[k] -= 1
            else:
                failed[k] = failed.get(k, 0) + 1
        return recovered, self.action_source or "steps", "full"

    def time_to_first_edit_seconds(self) -> tuple[Any, str, str]:
        """Seconds from the first timestamped action to the first edit.

        Needs timestamps; without them the metric is unavailable, never
        estimated from durations.
        """
        if not self._require_actions():
            return None, "unavailable", "unavailable"
        assert self.actions is not None
        stamped = [a for a in self.actions if a["timestamp"] is not None]
        if not stamped:
            return None, self.action_source or "steps", "unavailable"
        first_edit = next(
            (a for a in self.actions if a["kind"] == "edit" and a["timestamp"] is not None),
            None,
        )
        if first_edit is None:
            # No edit happened, or none has a timestamp: there is no first
            # edit to measure to, so the value does not exist -- never 0,
            # which would claim an immediate edit.
            return None, self.action_source or "steps", "unavailable"
        start = min(a["timestamp"] for a in stamped)
        delta = (first_edit["timestamp"] - start).total_seconds()
        return delta, self.action_source or "steps", "full"


# --------------------------------------------------------------------------- #
# Row building
# --------------------------------------------------------------------------- #

#: metric -> getter name on _Side.
_METRIC_GETTERS: dict[str, str] = {
    "input_tokens": "usage_metric",
    "output_tokens": "usage_metric",
    "cost_usd": "usage_metric",
    "total_tokens": "total_tokens",
    "elapsed_seconds": "elapsed_seconds",
    "tool_calls": "tool_calls",
    "successful_tool_calls": "successful_tool_calls",
    "tool_errors": "tool_errors",
    "distinct_files_read": "distinct_files_read",
    "distinct_files_changed": "distinct_files_changed",
    "repeated_reads": "repeated_reads",
    "failed_commands": "failed_commands",
    "test_invocations": "test_invocations",
    "recovered_errors": "recovered_errors",
    "time_to_first_edit_seconds": "time_to_first_edit_seconds",
    "credited_step_input_tokens": "credited_metric",
    "credited_step_cost_usd": "credited_metric",
}

#: Canonical usage key for the usage-based getters.
_USAGE_KEY: dict[str, str] = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cost_usd": "cost_usd",
    "credited_step_input_tokens": "input_tokens",
    "credited_step_cost_usd": "cost_usd",
}

#: When a side's value is unavailable, the explanation says why.
_UNAVAILABLE_REASONS: dict[str, str] = {
    "input_tokens": "no whole-job input token count was recorded",
    "output_tokens": "no whole-job output token count was recorded",
    "total_tokens": "neither a total nor both input and output token counts were recorded",
    "cost_usd": "no whole-job cost was recorded",
    "elapsed_seconds": "no elapsed time was recorded and step durations are incomplete",
    "tool_calls": "no detailed actions (recorded calls or trace events) are available",
    "successful_tool_calls": "no detailed actions (recorded calls or trace events) are available",
    "tool_errors": "no detailed actions (recorded calls or trace events) are available",
    "distinct_files_read": "no detailed read actions with paths are available",
    "distinct_files_changed": "no detailed edit actions with paths are available",
    "repeated_reads": "no detailed read actions with paths are available",
    "failed_commands": "no detailed command actions are available",
    "test_invocations": "no detailed test actions are available",
    "recovered_errors": "no detailed actions are available",
    "time_to_first_edit_seconds": "no timestamps or no edit action was recorded",
    "credited_step_input_tokens": "no credited step with recorded usage is available",
    "credited_step_cost_usd": "no credited step with recorded usage is available",
}


def _side_value(side: _Side, metric: str) -> tuple[Any, str, str]:
    """One side's (value, source, coverage) for a metric."""
    if metric == "outcome":
        if side.outcome_class is not None:
            return side.outcome_class, "outcome", "full"
        if side.outcome_status is not None:
            return side.outcome_status, "outcome", "partial"
        return None, "outcome", "unavailable"
    getter_name = _METRIC_GETTERS[metric]
    getter = getattr(side, getter_name)
    if getter_name in ("usage_metric", "credited_metric"):
        return getter(_USAGE_KEY[metric])
    return getter()


def _build_row(metric: str, left: _Side, right: _Side) -> dict[str, Any]:
    """One row: both sides' values, the delta, sources, coverage, explanation."""
    left_value, left_source, left_coverage = _side_value(left, metric)
    right_value, right_source, right_coverage = _side_value(right, metric)

    numeric = metric != "outcome"
    delta: Any = None
    delta_percent: float | None = None
    explanation_parts: list[str] = []

    if numeric and left_value is not None and right_value is not None:
        delta = right_value - left_value
        if left_value == 0:
            # A zero baseline: the delta is real, the percentage is not.
            delta_percent = None
            explanation_parts.append(
                "left baseline is zero, so delta_percent is undefined (zero baseline)"
            )
        else:
            delta_percent = (delta / left_value) * 100.0
    elif numeric:
        for label, value in (("left", left_value), ("right", right_value)):
            if value is None:
                explanation_parts.append(
                    f"{label} unavailable: {_UNAVAILABLE_REASONS.get(metric, 'not recorded')}"
                )

    if metric == "outcome":
        if left_value is None:
            explanation_parts.append("left outcome is not recorded")
        if right_value is None:
            explanation_parts.append("right outcome is not recorded")
        if left_value is not None and right_value is not None:
            if left_value == right_value:
                explanation_parts.append(f"both attempts ended as {left_value!r}")
            else:
                explanation_parts.append(f"outcome changed from {left_value!r} to {right_value!r}")

    # Coverage notes: partial evidence says what is missing.
    for label, coverage in (("left", left_coverage), ("right", right_coverage)):
        if coverage == "partial" and metric in (
            "distinct_files_read",
            "distinct_files_changed",
            "repeated_reads",
        ):
            explanation_parts.append(
                f"{label} coverage is partial: some actions recorded no path, "
                "so only recorded paths are counted"
            )
        elif coverage == "partial" and metric == "elapsed_seconds":
            explanation_parts.append(
                f"{label} coverage is partial: some detailed actions recorded no duration, "
                "so durations were not summed"
            )

    if not explanation_parts:
        if numeric and delta is not None:
            unit = METRIC_UNITS[metric]
            explanation_parts.append(f"delta is right minus left ({delta:+g} {unit})")
        elif not numeric:
            explanation_parts.append("outcome class as recorded on each side")

    return {
        "metric": metric,
        "unit": METRIC_UNITS[metric],
        "left": left_value,
        "right": right_value,
        "delta": delta,
        "delta_percent": delta_percent,
        "source": {"left": left_source, "right": right_source},
        "coverage": {"left": left_coverage, "right": right_coverage},
        "explanation": "; ".join(explanation_parts),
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
    """A side-by-side metric table for two attempts, with deltas and sources.

    Args:
        left, right: a #122 normalized attempt or a flat equivalent --
            ``{outcome: {outcome_class, status}, evidence_level,
            usage|telemetry|metrics: {...}, steps: [...]}``.
        left_trace, right_trace: a #123 normalized trace, an attachment
            wrapping one, or a bare event list. Trace events take precedence
            over the attempt's own steps for detailed-action metrics.

    Returns:
        ``{rows, action_mapping, usage_aliases, path_normalization, notes}``.
        Rows are in the fixed :data:`METRIC_ORDER`; each is
        ``{metric, unit, left, right, delta, delta_percent,
        source: {left, right}, coverage: {left, right}, explanation}`` with
        ``delta = right - left``. Unavailable values are ``None`` (never 0);
        a zero left baseline makes ``delta_percent`` ``None``.
    """
    left_side = _Side(left, left_trace)
    right_side = _Side(right, right_trace)

    rows = [_build_row(metric, left_side, right_side) for metric in METRIC_ORDER]

    notes: list[str] = []
    for label, side in (("left", left_side), ("right", right_side)):
        if side.trace_events is not None and side.steps is not None:
            notes.append(
                f"{label}: detailed-action metrics come from the attached trace "
                "(user-supplied), which takes precedence over the attempt's own steps"
            )
        elif side.trace_events is not None:
            notes.append(
                f"{label}: detailed-action metrics come from the attached trace (user-supplied)"
            )
        if side.evidence_level == "step_summary" and side.trace_events is None:
            notes.append(
                f"{label}: steps are summaries only, so detailed-action metrics are "
                "unavailable rather than inferred from aggregate counts"
            )
        if side.evidence_level == "identity_only":
            notes.append(f"{label}: identity-only evidence; no usage or steps were recorded")
    # Whole-job vs credited-step separation, stated once.
    notes.append(
        "whole-job token/cost rows use whole-job usage only; credited-step usage "
        "appears only in the credited_step_* rows and never fills whole-job totals"
    )
    notes.append(
        "tool_calls counts every attempt; successful_tool_calls and tool_errors split "
        "them by outcome. test_invocations counts test runs, not the tests inside them"
    )

    return {
        "rows": rows,
        "action_mapping": {kind: list(aliases) for kind, aliases in ACTION_MAPPING.items()},
        "usage_aliases": dict(USAGE_ALIAS_MAP),
        "path_normalization": PATH_NORMALIZATION,
        "notes": notes,
    }
