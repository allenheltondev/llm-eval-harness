"""Side-by-side metric table with deltas (#124)."""

from __future__ import annotations

from typing import Any

from nimbus.agentjobs.trajectory_metrics import (
    ACTION_MAPPING,
    METRIC_ORDER,
    PATH_NORMALIZATION,
    USAGE_ALIAS_MAP,
    compare_metrics,
    map_action,
    normalize_path,
)


def _row(result: dict[str, Any], metric: str) -> dict[str, Any]:
    return next(row for row in result["rows"] if row["metric"] == metric)


def call(name: str, path: str | None = None, command: str | None = None,
         error: Any = None, duration_ms: int | None = None) -> dict[str, Any]:
    """One detailed tool_call step, as a #122 native run normalizes it."""
    inputs: dict[str, Any] = {}
    if path is not None:
        inputs["path"] = path
    if command is not None:
        inputs["command"] = command
    return {
        "kind": "tool_call",
        "name": name,
        "input": inputs,
        "error": error,
        "duration_ms": duration_ms,
        "credited": False,
    }


def detailed_attempt(**overrides: Any) -> dict[str, Any]:
    """A #122-style normalized attempt with detailed (tool_call) steps."""
    attempt: dict[str, Any] = {
        "source": "native_run",
        "evidence_level": "detailed",
        "outcome": {"outcome_class": "success", "status": "completed"},
        "usage": {"input_tokens": 100, "output_tokens": 50, "cost_usd": 0.01},
        "steps": [
            {
                "index": 0,
                "kind": "tool_call",
                "name": "read_file",
                "input": {"path": "src/a.py"},
                "duration_ms": 12,
                "error": None,
                "credited": False,
            },
            {
                "index": 1,
                "kind": "tool_call",
                "name": "read_file",
                "input": {"path": "./src//a.py"},
                "duration_ms": 10,
                "error": None,
                "credited": False,
            },
            {
                "index": 2,
                "kind": "tool_call",
                "name": "str_replace_editor",
                "input": {"path": "src/a.py"},
                "duration_ms": 30,
                "error": None,
                "credited": False,
            },
            {
                "index": 3,
                "kind": "tool_call",
                "name": "bash",
                "input": {"command": "npm test"},
                "duration_ms": 400,
                "error": None,
                "credited": False,
            },
        ],
        "credited_step": None,
    }
    attempt.update(overrides)
    return attempt


def summary_attempt(**overrides: Any) -> dict[str, Any]:
    """A #122-style normalized Updraft job: step summaries, no per-action detail."""
    attempt: dict[str, Any] = {
        "source": "updraft_job",
        "evidence_level": "step_summary",
        "outcome": {"outcome_class": "success", "status": "finished"},
        "usage": {"input_tokens": 1200, "output_tokens": 300, "cost_usd": 0.52},
        "steps": [
            {
                "index": 0,
                "kind": "review",
                "source_id": "step-review",
                "usage": {"cost_usd": 0.02},
                "credited": False,
            },
            {
                "index": 1,
                "kind": "implement",
                "source_id": "step-impl",
                "usage": {"input_tokens": 1000, "cost_usd": 0.5},
                "credited": True,
            },
        ],
        "credited_step": {"index": 1, "source_id": "step-impl", "kind": "implement"},
    }
    attempt.update(overrides)
    return attempt


# --------------------------------------------------------------------------- #
# Row shape and order
# --------------------------------------------------------------------------- #


def test_rows_are_in_the_fixed_order_with_all_fields() -> None:
    result = compare_metrics(detailed_attempt(), detailed_attempt())
    assert [row["metric"] for row in result["rows"]] == list(METRIC_ORDER)
    for row in result["rows"]:
        assert set(row) >= {
            "metric",
            "unit",
            "left",
            "right",
            "delta",
            "delta_percent",
            "source",
            "coverage",
            "explanation",
        }
        assert set(row["source"]) == {"left", "right"}
        assert set(row["coverage"]) == {"left", "right"}
        assert row["coverage"]["left"] in ("full", "partial", "unavailable")
        assert row["coverage"]["right"] in ("full", "partial", "unavailable")
        assert isinstance(row["explanation"], str) and row["explanation"]


def test_output_documents_mapping_aliases_and_path_rules() -> None:
    result = compare_metrics(detailed_attempt(), detailed_attempt())
    assert set(result) >= {
        "rows",
        "action_mapping",
        "usage_aliases",
        "path_normalization",
        "notes",
    }
    assert set(result["action_mapping"]) == {"read", "edit", "command", "test"}
    assert "str_replace_editor" in result["action_mapping"]["edit"]
    assert "pytest" in result["action_mapping"]["test"]
    # Usage aliases map alias -> canonical.
    assert result["usage_aliases"]["prompt_tokens"] == "input_tokens"
    assert result["usage_aliases"]["completion_tokens"] == "output_tokens"
    assert result["usage_aliases"]["total_cost"] == "cost_usd"
    # duration_ms normalizes into elapsed_seconds (milliseconds to seconds).
    assert result["usage_aliases"]["duration_ms"] == "elapsed_seconds"
    assert result["usage_aliases"]["durationMs"] == "elapsed_seconds"
    assert USAGE_ALIAS_MAP["prompt_tokens"] == "input_tokens"
    assert result["path_normalization"] == PATH_NORMALIZATION
    assert isinstance(result["notes"], list) and result["notes"]


# --------------------------------------------------------------------------- #
# Delta rules
# --------------------------------------------------------------------------- #


def test_delta_is_right_minus_left() -> None:
    left = detailed_attempt(usage={"input_tokens": 100, "output_tokens": 50, "cost_usd": 0.01})
    right = detailed_attempt(usage={"input_tokens": 250, "output_tokens": 20, "cost_usd": 0.03})
    result = compare_metrics(left, right)
    row = _row(result, "input_tokens")
    assert row["left"] == 100
    assert row["right"] == 250
    assert row["delta"] == 150
    assert row["delta_percent"] == 150.0


def test_zero_baseline_keeps_zero_and_drops_the_percentage() -> None:
    left = detailed_attempt(usage={"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0})
    right = detailed_attempt(usage={"input_tokens": 10, "output_tokens": 5, "cost_usd": 0.01})
    result = compare_metrics(left, right)
    row = _row(result, "input_tokens")
    # A real zero stays 0 -- it is not treated as unavailable.
    assert row["left"] == 0
    assert row["coverage"]["left"] == "full"
    assert row["delta"] == 10
    assert row["delta_percent"] is None
    assert "zero baseline" in row["explanation"]


def test_unavailable_is_none_never_zero() -> None:
    left = detailed_attempt(usage=None)
    right = detailed_attempt(usage={"input_tokens": 10})
    result = compare_metrics(left, right)
    row = _row(result, "input_tokens")
    assert row["left"] is None
    assert row["coverage"]["left"] == "unavailable"
    assert row["delta"] is None
    assert row["delta_percent"] is None
    assert "left unavailable" in row["explanation"]


# --------------------------------------------------------------------------- #
# Usage aliases
# --------------------------------------------------------------------------- #


def test_usage_aliases_normalize() -> None:
    left = detailed_attempt(
        usage={"prompt_tokens": 100, "completion_tokens": 40, "total_cost": 0.02}
    )
    right = detailed_attempt(
        usage={"input_tokens": 200, "output_tokens": 80, "cost_usd": 0.01}
    )
    result = compare_metrics(left, right)
    assert _row(result, "input_tokens")["left"] == 100
    assert _row(result, "output_tokens")["left"] == 40
    assert _row(result, "cost_usd")["left"] == 0.02
    assert _row(result, "input_tokens")["right"] == 200


def test_duration_ms_normalizes_to_elapsed_seconds() -> None:
    left = detailed_attempt(usage={"duration_ms": 5000}, steps=None)
    right = detailed_attempt(usage={"elapsed_seconds": 2.5}, steps=None)
    result = compare_metrics(left, right)
    row = _row(result, "elapsed_seconds")
    assert row["left"] == 5.0
    assert row["right"] == 2.5
    assert row["delta"] == -2.5


def test_total_tokens_sums_input_and_output_when_total_missing() -> None:
    left = detailed_attempt(usage={"input_tokens": 100, "output_tokens": 50})
    right = detailed_attempt(usage={"total_tokens": 999})
    result = compare_metrics(left, right)
    row = _row(result, "total_tokens")
    assert row["left"] == 150
    assert row["right"] == 999


def test_total_tokens_unavailable_when_only_one_side_recorded() -> None:
    left = detailed_attempt(usage={"input_tokens": 100})
    right = detailed_attempt(usage={"input_tokens": 100, "output_tokens": 50})
    result = compare_metrics(left, right)
    row = _row(result, "total_tokens")
    assert row["left"] is None
    assert row["coverage"]["left"] == "unavailable"


# --------------------------------------------------------------------------- #
# Whole-job vs credited-step usage
# --------------------------------------------------------------------------- #


def test_credited_step_usage_never_fills_whole_job_totals() -> None:
    # The job's whole-job usage records only cost; the credited step records
    # tokens. The whole-job token rows must stay unavailable.
    left = summary_attempt(usage={"cost_usd": 0.52})
    right = summary_attempt(usage={"cost_usd": 0.60})
    result = compare_metrics(left, right)
    assert _row(result, "input_tokens")["left"] is None
    assert _row(result, "input_tokens")["coverage"]["left"] == "unavailable"
    assert _row(result, "cost_usd")["left"] == 0.52
    # Credited-step rows read the credited step's own usage.
    credited_tokens = _row(result, "credited_step_input_tokens")
    assert credited_tokens["left"] == 1000
    assert credited_tokens["source"]["left"] == "credited_step"
    credited_cost = _row(result, "credited_step_cost_usd")
    assert credited_cost["left"] == 0.5
    assert credited_cost["right"] == 0.5


def test_credited_step_rows_unavailable_without_a_credited_step() -> None:
    result = compare_metrics(detailed_attempt(), detailed_attempt())
    for metric in ("credited_step_input_tokens", "credited_step_cost_usd"):
        row = _row(result, metric)
        assert row["left"] is None
        assert row["coverage"]["left"] == "unavailable"


# --------------------------------------------------------------------------- #
# Detailed-action metrics
# --------------------------------------------------------------------------- #


def test_summary_only_steps_make_detailed_metrics_unavailable() -> None:
    result = compare_metrics(summary_attempt(), summary_attempt())
    for metric in (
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
    ):
        row = _row(result, metric)
        assert row["left"] is None, metric
        assert row["coverage"]["left"] == "unavailable", metric
    # Aggregate counts in usage are NOT used to fill these.
    with_counts = summary_attempt(usage={"tool_calls": 9, "tool_errors": 2, "cost_usd": 0.5})
    result2 = compare_metrics(with_counts, with_counts)
    assert _row(result2, "tool_calls")["left"] is None


def test_attempts_and_successes_are_counted_separately() -> None:
    steps = [
        call("read_file", path="a.py"),
        call("read_file", path="b.py", error={"code": "x"}),
        call("bash", command="ls"),
    ]
    attempt = detailed_attempt(steps=steps)
    result = compare_metrics(attempt, attempt)
    assert _row(result, "tool_calls")["left"] == 3
    assert _row(result, "successful_tool_calls")["left"] == 2
    assert _row(result, "tool_errors")["left"] == 1


def test_paths_normalize_before_counting() -> None:
    steps = [
        {"kind": "tool_call", "name": "read_file", "input": {"path": "./src//a.py"}, "error": None},
        {"kind": "tool_call", "name": "read_file", "input": {"path": "src/a.py"}, "error": None},
        {"kind": "tool_call", "name": "read_file", "input": {"path": "src\\a.py"}, "error": None},
        {"kind": "tool_call", "name": "read_file", "input": {"path": "src/./b.py"}, "error": None},
        # Case is preserved: this is a different file.
        {"kind": "tool_call", "name": "read_file", "input": {"path": "Src/A.py"}, "error": None},
    ]
    attempt = detailed_attempt(steps=steps)
    result = compare_metrics(attempt, attempt)
    assert _row(result, "distinct_files_read")["left"] == 3  # src/a.py, src/b.py, Src/A.py
    assert _row(result, "repeated_reads")["left"] == 2  # two extra reads of src/a.py


def test_reads_missing_paths_make_file_metrics_partial() -> None:
    steps = [
        {"kind": "tool_call", "name": "read_file", "input": {"path": "a.py"}, "error": None},
        {"kind": "tool_call", "name": "read_file", "input": {}, "error": None},
    ]
    attempt = detailed_attempt(steps=steps)
    result = compare_metrics(attempt, attempt)
    row = _row(result, "distinct_files_read")
    assert row["left"] == 1
    assert row["coverage"]["left"] == "partial"
    assert "partial" in row["explanation"]
    repeated = _row(result, "repeated_reads")
    assert repeated["coverage"]["left"] == "partial"


def test_command_with_test_runner_counts_as_test_invocation() -> None:
    steps = [
        {"kind": "tool_call", "name": "bash", "input": {"command": "npm test"}, "error": None},
        {"kind": "tool_call", "name": "bash", "input": {"command": "pytest tests/"}, "error": None},
        {"kind": "tool_call", "name": "bash", "input": {"command": "ls -la"}, "error": None},
        {"kind": "tool_call", "name": "pytest", "input": {}, "error": {"code": "failed"}},
    ]
    attempt = detailed_attempt(steps=steps)
    result = compare_metrics(attempt, attempt)
    # npm test, pytest tests/, pytest tool = 3 invocations; ls is a command.
    assert _row(result, "test_invocations")["left"] == 3
    # The failed pytest is a test invocation, not a failed command.
    assert _row(result, "failed_commands")["left"] == 0


def test_test_invocations_count_runs_not_tests() -> None:
    # One invocation that ran 50 tests is still one invocation.
    steps = [
        {"kind": "tool_call", "name": "bash", "input": {"command": "pytest"}, "error": None},
    ]
    attempt = detailed_attempt(steps=steps)
    result = compare_metrics(attempt, attempt)
    assert _row(result, "test_invocations")["left"] == 1


def test_recovered_errors_need_same_kind_and_target() -> None:
    steps = [
        # Failed then succeeded on the same file: recovered.
        call("read_file", path="a.py", error={"code": "x"}),
        call("read_file", path="a.py"),
        # Failed on a.py, succeeded on b.py: not the same target, not recovered.
        call("read_file", path="b.py", error={"code": "x"}),
        call("read_file", path="c.py"),
        # Failed edit never retried: not recovered.
        call("edit_file", path="a.py", error={"code": "x"}),
    ]
    attempt = detailed_attempt(steps=steps)
    result = compare_metrics(attempt, attempt)
    assert _row(result, "recovered_errors")["left"] == 1


def test_elapsed_falls_back_to_durations_only_when_all_present() -> None:
    # Every action has a duration: the sum is used.
    steps = [
        call("read_file", path="a.py", duration_ms=100),
        call("bash", command="ls", duration_ms=900),
    ]
    attempt = detailed_attempt(usage=None, steps=steps)
    result = compare_metrics(attempt, attempt)
    row = _row(result, "elapsed_seconds")
    assert row["left"] == 1.0
    assert row["source"]["left"] == "steps_durations"

    # One action missing its duration: no sum, partial coverage.
    steps[1]["duration_ms"] = None
    attempt2 = detailed_attempt(usage=None, steps=steps)
    result2 = compare_metrics(attempt2, attempt2)
    row2 = _row(result2, "elapsed_seconds")
    assert row2["left"] is None
    assert row2["coverage"]["left"] == "partial"


def test_time_to_first_edit_needs_timestamps() -> None:
    # No timestamps at all: unavailable.
    attempt = detailed_attempt()
    result = compare_metrics(attempt, attempt)
    assert _row(result, "time_to_first_edit_seconds")["left"] is None

    # With timestamps: seconds from the first action to the first edit.
    trace = [
        {"id": "e1", "type": "read", "path": "a.py", "status": "success",
         "timestamp": "2026-01-01T00:00:00Z"},
        {"id": "e2", "type": "read", "path": "b.py", "status": "success",
         "timestamp": "2026-01-01T00:00:05Z"},
        {"id": "e3", "type": "edit", "path": "a.py", "status": "success",
         "timestamp": "2026-01-01T00:00:12Z"},
    ]
    result2 = compare_metrics(detailed_attempt(steps=None), detailed_attempt(steps=None),
                              left_trace=trace, right_trace=trace)
    row = _row(result2, "time_to_first_edit_seconds")
    assert row["left"] == 12.0
    assert row["coverage"]["left"] == "full"

    # Timestamps but no edit at all: no first edit exists, so the value is
    # unavailable -- never 0, which would claim an immediate edit.
    no_edit_trace = [
        {"id": "e1", "type": "read", "path": "a.py", "status": "success",
         "timestamp": "2026-01-01T00:00:00Z"},
    ]
    result3 = compare_metrics(detailed_attempt(steps=None), detailed_attempt(steps=None),
                              left_trace=no_edit_trace, right_trace=no_edit_trace)
    row3 = _row(result3, "time_to_first_edit_seconds")
    assert row3["left"] is None
    assert row3["coverage"]["left"] == "unavailable"


# --------------------------------------------------------------------------- #
# Traces
# --------------------------------------------------------------------------- #


def test_trace_events_take_precedence_over_steps() -> None:
    attempt = detailed_attempt()  # has 4 detailed steps
    trace = [
        {"id": "e1", "type": "read", "path": "x.py", "status": "success"},
        {"id": "e2", "type": "read", "path": "y.py", "status": "success"},
    ]
    result = compare_metrics(attempt, attempt, left_trace=trace)
    row = _row(result, "tool_calls")
    assert row["left"] == 2  # from the trace, not the 4 steps
    assert row["source"]["left"] == "trace"
    assert row["source"]["right"] == "steps"
    assert any("trace" in note for note in result["notes"])


def test_trace_attachment_shape_is_accepted() -> None:
    # A #123 attachment wraps the trace under "trace".
    attachment = {
        "evidence_label": "user-supplied",
        "source": "browser_attachment",
        "side": "left",
        "trace": {
            "format": "nimbus.trajectory-trace",
            "version": 1,
            "events": [
                {"id": "e1", "type": "edit", "path": "a.py", "status": "success"},
            ],
        },
        "event_count": 1,
    }
    attempt = detailed_attempt(steps=None)
    result = compare_metrics(attempt, attempt, left_trace=attachment)
    assert _row(result, "distinct_files_changed")["left"] == 1
    assert _row(result, "tool_calls")["source"]["left"] == "trace"


def test_normalized_trace_shape_is_accepted() -> None:
    trace = {
        "format": "nimbus.trajectory-trace",
        "version": 1,
        "attempt": {},
        "events": [
            {"id": "e1", "type": "test", "target": "tests/test_a.py", "status": "success"},
        ],
        "evidence_label": "user-supplied",
    }
    attempt = detailed_attempt(steps=None)
    result = compare_metrics(attempt, attempt, left_trace=trace)
    assert _row(result, "test_invocations")["left"] == 1


def test_trace_event_status_and_error_determine_success() -> None:
    trace = [
        {"id": "e1", "type": "read", "path": "a.py", "status": "success"},
        {"id": "e2", "type": "read", "path": "b.py", "status": "error"},
        {"id": "e3", "type": "read", "path": "c.py", "status": "failed"},
    ]
    attempt = detailed_attempt(steps=None)
    result = compare_metrics(attempt, attempt, left_trace=trace)
    assert _row(result, "tool_calls")["left"] == 3
    assert _row(result, "successful_tool_calls")["left"] == 1
    assert _row(result, "tool_errors")["left"] == 2


# --------------------------------------------------------------------------- #
# Action mapping and path normalization units
# --------------------------------------------------------------------------- #


def test_map_action_aliases() -> None:
    assert map_action("ReadFile") == "read"
    assert map_action("read_file") == "read"
    assert map_action("str_replace_editor") == "edit"
    assert map_action("WriteFile") == "edit"
    assert map_action("Bash") == "command"
    assert map_action("bash", "npm test") == "test"
    assert map_action("bash", "pytest tests/") == "test"
    assert map_action("bash", "ls -la") == "command"
    assert map_action("pytest") == "test"
    assert map_action("RunTests") == "test"
    assert map_action("something_unknown") is None
    assert map_action(None) is None


def test_action_mapping_documents_all_four_kinds() -> None:
    assert set(ACTION_MAPPING) == {"read", "edit", "command", "test"}
    for kind, aliases in ACTION_MAPPING.items():
        assert aliases, kind


def test_normalize_path_rules() -> None:
    assert normalize_path("./src//a.py") == "src/a.py"
    assert normalize_path("src\\a.py") == "src/a.py"
    assert normalize_path("src/./a.py") == "src/a.py"
    assert normalize_path("src/../a.py") == "a.py"
    assert normalize_path("./a.py") == "a.py"
    # Case is preserved.
    assert normalize_path("Src/A.py") == "Src/A.py"
    assert normalize_path("Src/A.py") != normalize_path("src/a.py")
    # Non-paths.
    assert normalize_path(None) is None
    assert normalize_path("") is None
    assert normalize_path("   ") is None
    assert normalize_path(123) is None


def test_path_normalization_documented_in_output() -> None:
    assert "./src//a.py" in PATH_NORMALIZATION["examples"]
    assert PATH_NORMALIZATION["examples"]["./src//a.py"] == "src/a.py"
    assert any("case" in rule.lower() for rule in PATH_NORMALIZATION["rules"])


# --------------------------------------------------------------------------- #
# Outcome row
# --------------------------------------------------------------------------- #


def test_outcome_row_compares_classes() -> None:
    left = detailed_attempt(outcome={"outcome_class": "success", "status": "completed"})
    right = detailed_attempt(outcome={"outcome_class": "failure", "status": "error"})
    result = compare_metrics(left, right)
    row = _row(result, "outcome")
    assert row["left"] == "success"
    assert row["right"] == "failure"
    assert row["delta"] is None  # not numeric
    assert row["unit"] == "class"
    assert "failure" in row["explanation"]


def test_outcome_falls_back_to_status_when_class_missing() -> None:
    left = detailed_attempt(outcome={"status": "completed"})
    right = detailed_attempt(outcome={"outcome_class": "success", "status": "completed"})
    result = compare_metrics(left, right)
    row = _row(result, "outcome")
    assert row["left"] == "completed"
    assert row["coverage"]["left"] == "partial"


def test_outcome_unavailable_when_nothing_recorded() -> None:
    left = detailed_attempt(outcome=None)
    right = detailed_attempt()
    result = compare_metrics(left, right)
    row = _row(result, "outcome")
    assert row["left"] is None
    assert row["coverage"]["left"] == "unavailable"


# --------------------------------------------------------------------------- #
# Flat equivalents and edge cases
# --------------------------------------------------------------------------- #


def test_flat_attempt_with_telemetry_and_metrics_keys() -> None:
    # A flat equivalent may name its usage "telemetry" or "metrics".
    left = {
        "outcome": {"outcome_class": "success"},
        "telemetry": {"input_tokens": 10, "cost_usd": 0.01},
    }
    right = {
        "outcome": {"outcome_class": "success"},
        "metrics": {"input_tokens": 20, "cost_usd": 0.02},
    }
    result = compare_metrics(left, right)
    assert _row(result, "input_tokens")["left"] == 10
    assert _row(result, "input_tokens")["right"] == 20
    assert _row(result, "cost_usd")["delta"] == 0.01


def test_non_mapping_inputs_do_not_crash() -> None:
    result = compare_metrics(None, "not-a-mapping", left_trace=42)
    assert [row["metric"] for row in result["rows"]] == list(METRIC_ORDER)
    # Garbage in both attempts and the trace: every value is unavailable.
    for row in result["rows"]:
        assert row["left"] is None, row["metric"]
        assert row["right"] is None, row["metric"]
        assert row["delta"] is None, row["metric"]


def test_empty_trace_list_counts_real_zeros() -> None:
    attempt = detailed_attempt(steps=None)
    result = compare_metrics(attempt, attempt, left_trace=[])
    # An explicitly empty event list is evidence of zero actions, not a
    # missing value: the counts are real zeros sourced from the trace.
    assert _row(result, "tool_calls")["left"] == 0
    assert _row(result, "tool_calls")["source"]["left"] == "trace"


def test_unrecognizable_trace_is_treated_as_no_trace() -> None:
    attempt = detailed_attempt()
    # A garbage trace falls back to the attempt's own detailed steps.
    result = compare_metrics(attempt, attempt, left_trace=42)
    assert _row(result, "tool_calls")["left"] == 4
    assert _row(result, "tool_calls")["source"]["left"] == "steps"
    result2 = compare_metrics(attempt, attempt, left_trace={"foo": "bar"})
    assert _row(result2, "tool_calls")["source"]["left"] == "steps"


def test_zero_tool_calls_is_a_real_zero() -> None:
    attempt = detailed_attempt(steps=[])
    # steps=[] means no detailed steps -> None -> unavailable, not 0.
    result = compare_metrics(attempt, attempt)
    assert _row(result, "tool_calls")["left"] is None

    # A trace with zero events of known kinds still counts real zeros.
    trace = [{"id": "e1", "type": "unknown_tool", "status": "success"}]
    result2 = compare_metrics(attempt, attempt, left_trace=trace)
    row = _row(result2, "tool_calls")
    assert row["left"] == 0
    assert row["coverage"]["left"] == "full"
