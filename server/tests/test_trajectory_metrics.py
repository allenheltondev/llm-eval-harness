"""Metric comparison over two attempts (#124)."""

from __future__ import annotations

from typing import Any

from nimbus.agentjobs.trajectory import normalize_native_run, normalize_updraft_job
from nimbus.agentjobs.trajectory_metrics import (
    ACTION_ALIASES,
    ROW_SPEC,
    USAGE_ALIASES,
    classify_action,
    compare_metrics,
    normalize_path,
)
from nimbus.agentjobs.trajectory_trace import example_trace, validate_trace

ROW_ORDER = [metric for metric, _ in ROW_SPEC]


def by_metric(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["metric"]: row for row in result["rows"]}


def native_attempt(**overrides: Any) -> dict[str, Any]:
    """A #122 normalized native run with a detailed tool transcript."""
    run: dict[str, Any] = {
        "id": "run-1",
        "model_id": "model-a",
        "system_prompt": "You are helpful.",
        "user_prompt": "Fix the bug.",
        "config": {"provider": "bedrock"},
        "status": "completed",
        "tool_transcript": [
            {
                "tool_use_id": "t1",
                "name": "read_file",
                "input": {"path": "./src//a.py"},
                "output": "contents",
                "duration_ms": 100,
                "error": None,
            },
            {
                "tool_use_id": "t2",
                "name": "read_file",
                "input": {"path": "src/a.py"},
                "output": "contents",
                "duration_ms": 100,
                "error": None,
            },
            {
                "tool_use_id": "t3",
                "name": "str_replace_editor",
                "input": {"path": "src/a.py"},
                "output": "done",
                "duration_ms": 200,
                "error": None,
            },
            {
                "tool_use_id": "t4",
                "name": "Bash",
                "input": {"command": "npm test"},
                "output": "ok",
                "duration_ms": 500,
                "error": None,
            },
            {
                "tool_use_id": "t5",
                "name": "Bash",
                "input": {"command": "rm -rf /tmp/x"},
                "output": None,
                "duration_ms": 50,
                "error": {"code": "failed", "message": "permission denied"},
            },
            {
                "tool_use_id": "t6",
                "name": "Bash",
                "input": {"command": "rm -rf /tmp/x"},
                "output": "ok",
                "duration_ms": 50,
                "error": None,
            },
        ],
        "metrics": {
            "input_tokens": 1000,
            "output_tokens": 200,
            "total_tokens": 1200,
            "cost_usd": 0.05,
            "duration_ms": 60_000,
        },
    }
    run.update(overrides)
    return normalize_native_run(run)


def job_attempt(**overrides: Any) -> dict[str, Any]:
    """A #122 normalized Updraft job: summary-only steps, whole-job telemetry."""
    job: dict[str, Any] = {
        "id": "prod#job-1",
        "stack": "prod",
        "job_id": "job-1",
        "kind": "implement",
        "status": "finished",
        "outcome": "succeeded",
        "updraft_outcome": "succeeded",
        "steps": [
            {
                "kind": "implement",
                "agent": "coder",
                "model": "ergo",
                "run_id": "step-impl",
                "outcome": "succeeded",
                "usage": {"input_tokens": 800, "cost_usd": 0.04},
            },
        ],
        "telemetry": {
            "input_tokens": 1200,
            "output_tokens": 300,
            "cost_usd": 0.52,
            "duration_seconds": 120,
        },
        "tags": {},
        "ran": {},
    }
    job.update(overrides)
    return normalize_updraft_job(job)


# --------------------------------------------------------------------------- #
# Row shape and order
# --------------------------------------------------------------------------- #


def test_rows_follow_the_contract_order_and_shape() -> None:
    result = compare_metrics(native_attempt(), native_attempt())
    assert [row["metric"] for row in result["rows"]] == ROW_ORDER
    assert ROW_ORDER == [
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
    ]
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


def test_output_documents_mapping_aliases_and_path_rules() -> None:
    result = compare_metrics(native_attempt(), native_attempt())
    assert set(result) >= {
        "rows",
        "action_mapping",
        "usage_aliases",
        "path_normalization",
        "notes",
    }
    assert set(result["action_mapping"]) == {"read", "edit", "command", "test"}
    assert "read_file" in result["action_mapping"]["read"]
    assert "str_replace_editor" in result["action_mapping"]["edit"]
    assert "bash" in result["action_mapping"]["command"]
    assert "pytest" in result["action_mapping"]["test"]
    assert "prompt_tokens" in result["usage_aliases"]["input_tokens"]
    assert "completion_tokens" in result["usage_aliases"]["output_tokens"]
    assert "total_cost" in result["usage_aliases"]["cost_usd"]
    assert "duration_ms" in result["usage_aliases"]["elapsed_ms"]
    assert "case" in result["path_normalization"].lower()


# --------------------------------------------------------------------------- #
# Deltas, unavailable values, zero baselines
# --------------------------------------------------------------------------- #


def test_delta_is_right_minus_left() -> None:
    left = native_attempt()
    right = native_attempt()
    # Rebuild right with different usage through the raw run.
    raw = {
        "id": "run-2",
        "status": "completed",
        "tool_transcript": [],
        "metrics": {"input_tokens": 1500, "output_tokens": 100, "cost_usd": 0.10},
    }
    right = normalize_native_run(raw)
    rows = by_metric(compare_metrics(left, right))
    assert rows["input_tokens"]["left"] == 1000.0
    assert rows["input_tokens"]["right"] == 1500.0
    assert rows["input_tokens"]["delta"] == 500.0
    assert rows["input_tokens"]["delta_percent"] == 50.0
    assert rows["cost_usd"]["delta"] == 0.05
    assert rows["output_tokens"]["delta"] == -100.0
    assert rows["output_tokens"]["delta_percent"] == -50.0


def test_unavailable_is_none_never_zero() -> None:
    # A job with summary-only steps has no detailed-action evidence.
    rows = by_metric(compare_metrics(job_attempt(), job_attempt()))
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
        row = rows[metric]
        assert row["left"] is None, metric
        assert row["right"] is None, metric
        assert row["delta"] is None, metric
        assert row["delta_percent"] is None, metric
        assert row["coverage"]["left"] == "unavailable", metric
        assert row["coverage"]["right"] == "unavailable", metric


def test_real_zero_stays_zero_and_zero_baseline_kills_the_percentage() -> None:
    left_raw = {
        "id": "run-1",
        "status": "completed",
        "tool_transcript": [],
        "metrics": {"input_tokens": 0, "cost_usd": 0.0},
    }
    right_raw = {
        "id": "run-2",
        "status": "completed",
        "tool_transcript": [],
        "metrics": {"input_tokens": 500, "cost_usd": 0.25},
    }
    rows = by_metric(
        compare_metrics(normalize_native_run(left_raw), normalize_native_run(right_raw))
    )
    row = rows["input_tokens"]
    assert row["left"] == 0.0  # a real zero, not unavailable
    assert row["coverage"]["left"] == "full"
    assert row["right"] == 500.0
    assert row["delta"] == 500.0
    assert row["delta_percent"] is None
    assert "zero" in row["explanation"].lower()

    cost = rows["cost_usd"]
    assert cost["left"] == 0.0
    assert cost["delta"] == 0.25
    assert cost["delta_percent"] is None


def test_missing_usage_is_unavailable_not_zero() -> None:
    raw: dict[str, Any] = {"id": "run-1", "status": "completed", "tool_transcript": []}
    rows = by_metric(compare_metrics(normalize_native_run(raw), normalize_native_run(raw)))
    for metric in ("input_tokens", "output_tokens", "total_tokens", "cost_usd"):
        assert rows[metric]["left"] is None, metric
        assert rows[metric]["coverage"]["left"] == "unavailable", metric


# --------------------------------------------------------------------------- #
# Usage aliases
# --------------------------------------------------------------------------- #


def test_usage_aliases_normalize() -> None:
    raw: dict[str, Any] = {
        "id": "run-1",
        "status": "completed",
        "tool_transcript": [],
        "metrics": {
            "prompt_tokens": 100,
            "completion_tokens": 40,
            "total_cost": 0.02,
            "duration_ms": 5000,
        },
    }
    rows = by_metric(compare_metrics(normalize_native_run(raw), normalize_native_run(raw)))
    assert rows["input_tokens"]["left"] == 100.0
    assert rows["input_tokens"]["source"]["left"] == "usage.prompt_tokens"
    assert rows["output_tokens"]["left"] == 40.0
    assert rows["cost_usd"]["left"] == 0.02
    assert rows["cost_usd"]["source"]["left"] == "usage.total_cost"
    # duration_ms converts to seconds.
    assert rows["elapsed_seconds"]["left"] == 5.0
    assert rows["elapsed_seconds"]["source"]["left"] == "usage.duration_ms"


def test_flat_equivalent_accepts_telemetry_and_metrics_keys() -> None:
    flat: dict[str, Any] = {
        "outcome": {"outcome_class": "success", "status": "finished"},
        "evidence_level": "aggregate",
        "telemetry": {"input_tokens": 10, "cost_usd": 0.01},
        "steps": [],
    }
    rows = by_metric(compare_metrics(flat, flat))
    assert rows["input_tokens"]["left"] == 10.0
    assert rows["cost_usd"]["left"] == 0.01
    assert rows["outcome"]["left"] == "success"

    flat_metrics = {**flat, "telemetry": None, "metrics": {"input_tokens": 20}}
    rows = by_metric(compare_metrics(flat_metrics, flat_metrics))
    assert rows["input_tokens"]["left"] == 20.0


# --------------------------------------------------------------------------- #
# Whole-job vs credited-step usage
# --------------------------------------------------------------------------- #


def test_credited_step_usage_never_fills_whole_job_totals() -> None:
    attempt = job_attempt()
    rows = by_metric(compare_metrics(attempt, attempt))
    # Whole-job rows read telemetry only.
    assert rows["input_tokens"]["left"] == 1200.0
    assert rows["cost_usd"]["left"] == 0.52
    # Credited-step rows read the credited step's usage only.
    assert rows["credited_step_input_tokens"]["left"] == 800.0
    assert rows["credited_step_cost_usd"]["left"] == 0.04
    assert rows["credited_step_input_tokens"]["source"]["left"].startswith("credited_step")


def test_credited_step_rows_are_unavailable_without_credited_usage() -> None:
    attempt = native_attempt()  # native runs credit no step
    rows = by_metric(compare_metrics(attempt, attempt))
    assert rows["credited_step_input_tokens"]["left"] is None
    assert rows["credited_step_input_tokens"]["coverage"]["left"] == "unavailable"
    assert rows["credited_step_cost_usd"]["left"] is None


# --------------------------------------------------------------------------- #
# Detailed-action metrics
# --------------------------------------------------------------------------- #


def test_detailed_metrics_come_from_steps_and_say_so() -> None:
    rows = by_metric(compare_metrics(native_attempt(), native_attempt()))
    assert rows["tool_calls"]["left"] == 6.0
    assert rows["tool_calls"]["source"]["left"] == "steps"
    assert rows["tool_calls"]["coverage"]["left"] == "full"
    # t5 failed, t1-t4 and t6 succeeded.
    assert rows["successful_tool_calls"]["left"] == 5.0
    assert rows["tool_errors"]["left"] == 1.0
    # Attempts and successes are separate rows.
    assert rows["tool_calls"]["left"] != rows["successful_tool_calls"]["left"]


def test_summary_only_steps_make_detailed_metrics_unavailable() -> None:
    result = compare_metrics(job_attempt(), job_attempt())
    rows = by_metric(result)
    assert rows["tool_calls"]["coverage"]["left"] == "unavailable"
    assert any("summary-only" in note for note in result["notes"])
    # Never inferred from the telemetry's aggregate counts.
    raw_telemetry_counts = {"tool_calls": 99}
    flat: dict[str, Any] = {
        "outcome": {"outcome_class": "success"},
        "evidence_level": "step_summary",
        "telemetry": {**raw_telemetry_counts, "input_tokens": 5},
        "steps": [{"kind": "implement", "usage": {"input_tokens": 5}}],
    }
    rows = by_metric(compare_metrics(flat, flat))
    assert rows["tool_calls"]["left"] is None


def test_trace_events_supply_detailed_metrics_and_say_so() -> None:
    trace = validate_trace(example_trace())["trace"]
    # An attempt with no detailed steps of its own.
    bare: dict[str, Any] = {
        "outcome": {"outcome_class": "success"},
        "evidence_level": "identity_only",
        "steps": [],
    }
    result = compare_metrics(bare, bare, left_trace=trace, right_trace=trace)
    rows = by_metric(result)
    assert rows["tool_calls"]["left"] == 3.0
    assert rows["tool_calls"]["source"]["left"] == "trace events"
    assert rows["distinct_files_read"]["left"] == 1.0
    assert rows["distinct_files_changed"]["left"] == 1.0
    assert rows["test_invocations"]["left"] == 1.0
    assert any("user-supplied trace" in note for note in result["notes"])


def test_trace_accepts_attachment_and_event_list_forms() -> None:
    trace = validate_trace(example_trace())["trace"]
    attachment = {"evidence_label": "user-supplied", "trace": trace, "event_count": 3}
    event_list = trace["events"]
    bare: dict[str, Any] = {"outcome": {"outcome_class": "success"}, "steps": []}
    for form in (trace, attachment, event_list):
        rows = by_metric(compare_metrics(bare, bare, left_trace=form))
        assert rows["tool_calls"]["left"] == 3.0, form


# --------------------------------------------------------------------------- #
# Action mapping and path normalization
# --------------------------------------------------------------------------- #


def test_action_classification_aliases() -> None:
    assert classify_action("ReadFile") == "read"
    assert classify_action("read_file") == "read"
    assert classify_action("str_replace_editor") == "edit"
    assert classify_action("Edit") == "edit"
    assert classify_action("Write") == "edit"
    assert classify_action("Bash") == "command"
    assert classify_action("run_command") == "command"
    assert classify_action("pytest") == "test"
    assert classify_action("run_tests") == "test"
    assert classify_action("something_custom") == "other"
    # Bash + a test command is a test, not a plain command.
    assert classify_action("Bash", {"command": "npm test"}) == "test"
    assert classify_action("Bash", {"command": "pytest tests/"}) == "test"
    assert classify_action("Bash", {"command": "ls -la"}) == "command"
    assert classify_action("shell", {"cmd": "go test ./..."}) == "test"


def test_action_mapping_output_matches_classification() -> None:
    for kind, aliases in ACTION_ALIASES.items():
        for alias in aliases:
            assert classify_action(alias) == kind, (kind, alias)


def test_path_normalization() -> None:
    assert normalize_path("./src//a.py") == "src/a.py"
    assert normalize_path("src/a.py") == "src/a.py"
    assert normalize_path("src\\a.py") == "src/a.py"
    assert normalize_path("src\\\\a.py") == "src/a.py"
    assert normalize_path("./src/./a.py") == "src/a.py"
    assert normalize_path("src/../lib/a.py") == "lib/a.py"
    assert normalize_path("../a.py") == "a.py"
    # Case is preserved.
    assert normalize_path("Src/A.py") == "Src/A.py"
    assert normalize_path("Src/A.py") != normalize_path("src/a.py")


def test_paths_normalize_before_counting_distinct_files() -> None:
    rows = by_metric(compare_metrics(native_attempt(), native_attempt()))
    # t1 reads ./src//a.py and t2 reads src/a.py: the same file after
    # normalization, so one distinct file and one repeated read.
    assert rows["distinct_files_read"]["left"] == 1.0
    assert rows["repeated_reads"]["left"] == 1.0
    assert rows["distinct_files_changed"]["left"] == 1.0


# --------------------------------------------------------------------------- #
# File metrics: missing paths make coverage partial
# --------------------------------------------------------------------------- #


def test_reads_missing_paths_make_file_metrics_partial() -> None:
    raw: dict[str, Any] = {
        "id": "run-1",
        "status": "completed",
        "tool_transcript": [
            {"tool_use_id": "t1", "name": "read_file", "input": {"path": "a.py"}},
            {"tool_use_id": "t2", "name": "read_file", "input": {}},
            {"tool_use_id": "t3", "name": "str_replace_editor", "input": {}},
        ],
        "metrics": {},
    }
    rows = by_metric(compare_metrics(normalize_native_run(raw), normalize_native_run(raw)))
    assert rows["distinct_files_read"]["left"] == 1.0
    assert rows["distinct_files_read"]["coverage"]["left"] == "partial"
    assert "no path" in rows["distinct_files_read"]["explanation"]
    assert rows["distinct_files_changed"]["left"] == 0.0
    assert rows["distinct_files_changed"]["coverage"]["left"] == "partial"
    assert rows["repeated_reads"]["coverage"]["left"] == "partial"


# --------------------------------------------------------------------------- #
# Commands, tests, recovery
# --------------------------------------------------------------------------- #


def test_failed_commands_and_test_invocations_are_separate() -> None:
    rows = by_metric(compare_metrics(native_attempt(), native_attempt()))
    # t4 (npm test) is a test invocation; t5 (rm -rf) is a failed command.
    assert rows["test_invocations"]["left"] == 1.0
    assert rows["failed_commands"]["left"] == 1.0
    # Test invocations count runs, not the tests inside them.
    assert rows["test_invocations"]["metric"] == "test_invocations"


def test_recovered_errors_count_failed_then_succeeded_same_type_and_target() -> None:
    rows = by_metric(compare_metrics(native_attempt(), native_attempt()))
    # t5 failed on `rm -rf /tmp/x`, t6 succeeded on the same command.
    assert rows["recovered_errors"]["left"] == 1.0


def test_recovered_errors_require_the_same_target() -> None:
    raw: dict[str, Any] = {
        "id": "run-1",
        "status": "completed",
        "tool_transcript": [
            {
                "tool_use_id": "t1",
                "name": "Bash",
                "input": {"command": "make build"},
                "error": {"code": "failed"},
            },
            {
                "tool_use_id": "t2",
                "name": "Bash",
                "input": {"command": "make deploy"},
                "error": None,
            },
        ],
        "metrics": {},
    }
    rows = by_metric(compare_metrics(normalize_native_run(raw), normalize_native_run(raw)))
    # Different commands: no recovery.
    assert rows["recovered_errors"]["left"] == 0.0
    assert rows["failed_commands"]["left"] == 1.0


# --------------------------------------------------------------------------- #
# Elapsed time and time to first edit
# --------------------------------------------------------------------------- #


def test_elapsed_falls_back_to_summed_durations_only_when_complete() -> None:
    # No whole-job duration; every event has duration_ms.
    raw: dict[str, Any] = {
        "id": "run-1",
        "status": "completed",
        "tool_transcript": [
            {"tool_use_id": "t1", "name": "read_file", "input": {}, "duration_ms": 1000},
            {"tool_use_id": "t2", "name": "read_file", "input": {}, "duration_ms": 2000},
        ],
        "metrics": {"input_tokens": 1},
    }
    rows = by_metric(compare_metrics(normalize_native_run(raw), normalize_native_run(raw)))
    assert rows["elapsed_seconds"]["left"] == 3.0
    assert rows["elapsed_seconds"]["coverage"]["left"] == "partial"
    assert "summed" in rows["elapsed_seconds"]["explanation"]

    # One event missing its duration: no fallback, unavailable.
    raw["tool_transcript"][1].pop("duration_ms")
    rows = by_metric(compare_metrics(normalize_native_run(raw), normalize_native_run(raw)))
    assert rows["elapsed_seconds"]["left"] is None
    assert rows["elapsed_seconds"]["coverage"]["left"] == "unavailable"


def test_time_to_first_edit_needs_timestamps() -> None:
    # Native steps carry no timestamps: unavailable.
    rows = by_metric(compare_metrics(native_attempt(), native_attempt()))
    assert rows["time_to_first_edit_seconds"]["left"] is None
    assert rows["time_to_first_edit_seconds"]["coverage"]["left"] == "unavailable"
    assert "timestamp" in rows["time_to_first_edit_seconds"]["explanation"].lower()

    # Trace events with timestamps: computed from the first event to the edit.
    trace = {
        "format": "nimbus.trajectory-trace",
        "version": 1,
        "events": [
            {
                "id": "e1",
                "type": "read",
                "path": "a.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:00Z",
            },
            {
                "id": "e2",
                "type": "read",
                "path": "b.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:10Z",
            },
            {
                "id": "e3",
                "type": "edit",
                "path": "a.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:30Z",
            },
        ],
    }
    validated = validate_trace(trace)
    assert validated["ok"]
    bare: dict[str, Any] = {"outcome": {"outcome_class": "success"}, "steps": []}
    rows = by_metric(compare_metrics(bare, bare, left_trace=validated["trace"]))
    assert rows["time_to_first_edit_seconds"]["left"] == 30.0
    assert rows["time_to_first_edit_seconds"]["coverage"]["left"] == "full"


def test_time_to_first_edit_without_any_edit_is_unavailable() -> None:
    trace = {
        "format": "nimbus.trajectory-trace",
        "version": 1,
        "events": [
            {
                "id": "e1",
                "type": "read",
                "path": "a.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:00Z",
            }
        ],
    }
    validated = validate_trace(trace)
    bare: dict[str, Any] = {"outcome": {"outcome_class": "success"}, "steps": []}
    rows = by_metric(compare_metrics(bare, bare, left_trace=validated["trace"]))
    assert rows["time_to_first_edit_seconds"]["left"] is None
    assert "no edit" in rows["time_to_first_edit_seconds"]["explanation"].lower()


# --------------------------------------------------------------------------- #
# Outcome row and missing timestamps / retries
# --------------------------------------------------------------------------- #


def test_outcome_row_is_categorical() -> None:
    left = native_attempt()
    right_raw: dict[str, Any] = {
        "id": "run-2",
        "status": "error",
        "tool_transcript": [],
        "metrics": {},
    }
    rows = by_metric(compare_metrics(left, normalize_native_run(right_raw)))
    outcome = rows["outcome"]
    assert outcome["left"] == "success"
    assert outcome["right"] == "failure"
    assert outcome["delta"] is None
    assert outcome["delta_percent"] is None
    assert "differs" in outcome["explanation"]


def test_missing_timestamps_do_not_break_other_metrics() -> None:
    # Trace events without timestamps still count actions; only the
    # timestamp-dependent metric is unavailable.
    trace = {
        "format": "nimbus.trajectory-trace",
        "version": 1,
        "events": [
            {"id": "e1", "type": "read", "path": "a.py", "status": "success"},
            {"id": "e2", "type": "edit", "path": "a.py", "status": "error"},
            {"id": "e3", "type": "edit", "path": "a.py", "status": "success"},
        ],
    }
    validated = validate_trace(trace)
    assert validated["ok"]
    bare: dict[str, Any] = {"outcome": {"outcome_class": "success"}, "steps": []}
    rows = by_metric(compare_metrics(bare, bare, left_trace=validated["trace"]))
    assert rows["tool_calls"]["left"] == 3.0
    assert rows["tool_errors"]["left"] == 1.0
    # The failed edit was retried and succeeded: a recovered error, counted
    # without timestamps.
    assert rows["recovered_errors"]["left"] == 1.0
    assert rows["time_to_first_edit_seconds"]["left"] is None


def test_retries_with_unknown_status_are_not_counted_as_successes() -> None:
    trace = {
        "format": "nimbus.trajectory-trace",
        "version": 1,
        "events": [
            {"id": "e1", "type": "read", "path": "a.py"},
            {"id": "e2", "type": "read", "path": "a.py", "status": "success"},
        ],
    }
    validated = validate_trace(trace)
    bare: dict[str, Any] = {"outcome": {"outcome_class": "success"}, "steps": []}
    rows = by_metric(compare_metrics(bare, bare, left_trace=validated["trace"]))
    assert rows["tool_calls"]["left"] == 2.0
    assert rows["successful_tool_calls"]["left"] == 1.0
    assert rows["successful_tool_calls"]["coverage"]["left"] == "partial"
    assert rows["tool_errors"]["left"] == 0.0


# --------------------------------------------------------------------------- #
# Aliases and constants are consistent
# --------------------------------------------------------------------------- #


def test_usage_alias_constants_cover_the_documented_names() -> None:
    assert "prompt_tokens" in USAGE_ALIASES["input_tokens"]
    assert "completion_tokens" in USAGE_ALIASES["output_tokens"]
    assert "total_cost" in USAGE_ALIASES["cost_usd"]
    assert "duration_ms" in USAGE_ALIASES["elapsed_ms"]
