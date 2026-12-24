"""Side-by-side trajectory metric comparison (#124)."""

from __future__ import annotations

from typing import Any

import pytest

from nimbus.agentjobs.trajectory_metrics import (
    ROW_SPECS,
    classify_action,
    compare_metrics,
    normalize_path,
)

ROW_ORDER = [metric for metric, _unit in ROW_SPECS]


def rows_by_metric(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["metric"]: row for row in result["rows"]}


def detailed_attempt(**overrides: Any) -> dict[str, Any]:
    attempt: dict[str, Any] = {
        "outcome": {"outcome_class": "success", "status": "completed"},
        "evidence_level": "detailed",
        "usage": {
            "input_tokens": 1000,
            "output_tokens": 200,
            "total_tokens": 1200,
            "cost_usd": 0.05,
            "elapsed_seconds": 12.0,
        },
        "steps": [
            {
                "name": "ReadFile",
                "input": {"path": "src/a.py"},
                "status": "success",
                "duration_ms": 100,
                "timestamp": "2025-01-01T00:00:00Z",
            },
            {
                "name": "str_replace_editor",
                "input": {"path": "src/a.py"},
                "status": "success",
                "duration_ms": 50,
                "timestamp": "2025-01-01T00:00:02Z",
            },
        ],
    }
    attempt.update(overrides)
    return attempt


def test_rows_are_in_contract_order_with_contract_fields():
    result = compare_metrics(detailed_attempt(), detailed_attempt())
    assert [row["metric"] for row in result["rows"]] == [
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
        assert isinstance(row["explanation"], str) and row["explanation"]
    assert set(result) >= {
        "rows",
        "action_mapping",
        "usage_aliases",
        "path_normalization",
        "notes",
    }


def test_delta_is_right_minus_left_and_percent_uses_left_baseline():
    left = detailed_attempt(usage={"input_tokens": 100, "cost_usd": 0.5})
    right = detailed_attempt(usage={"input_tokens": 150, "cost_usd": 0.25})
    rows = rows_by_metric(compare_metrics(left, right))
    assert rows["input_tokens"]["delta"] == 50
    assert rows["input_tokens"]["delta_percent"] == pytest.approx(50.0)
    assert rows["cost_usd"]["delta"] == pytest.approx(-0.25)
    assert rows["cost_usd"]["delta_percent"] == pytest.approx(-50.0)


def test_unavailable_is_none_never_zero_and_kills_delta():
    left = detailed_attempt()
    right = detailed_attempt(usage=None, telemetry=None, metrics=None)
    # No usage mapping at all on the right.
    right = {k: v for k, v in right.items() if k not in ("usage", "telemetry", "metrics")}
    rows = rows_by_metric(compare_metrics(left, right))
    row = rows["input_tokens"]
    assert row["right"] is None
    assert row["delta"] is None
    assert row["delta_percent"] is None
    assert row["coverage"]["right"] == "unavailable"
    assert row["left"] == 1000  # a real value stays a real value


def test_real_zero_stays_zero_and_zero_baseline_kills_percent():
    left = detailed_attempt(usage={"input_tokens": 0, "cost_usd": 0.0})
    right = detailed_attempt(usage={"input_tokens": 10, "cost_usd": 0.0})
    rows = rows_by_metric(compare_metrics(left, right))
    row = rows["input_tokens"]
    assert row["left"] == 0  # a recorded zero is not treated as unavailable
    assert row["coverage"]["left"] == "full"
    assert row["delta"] == 10
    assert row["delta_percent"] is None
    assert "zero" in row["explanation"].lower()
    cost = rows["cost_usd"]
    assert cost["left"] == 0.0 and cost["right"] == 0.0
    assert cost["delta"] == 0.0
    assert cost["delta_percent"] is None


def test_usage_aliases_normalize_and_are_reported():
    left = detailed_attempt(
        usage={
            "prompt_tokens": 100,
            "completion_tokens": 40,
            "total_cost": 0.5,
            "duration_ms": 2500,
        }
    )
    right = detailed_attempt(
        telemetry={
            "inputTokens": 200,
            "outputTokens": 60,
            "totalCost": 0.25,
            "elapsed_ms": 1000,
        }
    )
    right.pop("usage")
    result = compare_metrics(left, right)
    rows = rows_by_metric(result)
    assert rows["input_tokens"]["left"] == 100
    assert rows["input_tokens"]["right"] == 200
    assert rows["output_tokens"]["left"] == 40
    assert rows["output_tokens"]["right"] == 60
    assert rows["cost_usd"]["left"] == 0.5
    assert rows["cost_usd"]["right"] == 0.25
    assert rows["elapsed_seconds"]["left"] == 2.5  # duration_ms / 1000
    assert rows["elapsed_seconds"]["right"] == 1.0  # elapsed_ms / 1000
    assert rows["elapsed_seconds"]["source"]["left"] == "usage"
    assert rows["elapsed_seconds"]["source"]["right"] == "telemetry"
    aliases = result["usage_aliases"]
    assert "prompt_tokens" in aliases["input_tokens"]
    assert "completion_tokens" in aliases["output_tokens"]
    assert "total_cost" in aliases["cost_usd"]
    assert "duration_ms" in aliases["elapsed_seconds"]


def test_total_tokens_falls_back_to_input_plus_output():
    attempt = detailed_attempt(usage={"input_tokens": 100, "output_tokens": 40})
    rows = rows_by_metric(compare_metrics(attempt, attempt))
    assert rows["total_tokens"]["left"] == 140
    assert "summed" in rows["total_tokens"]["explanation"]


def test_summary_only_steps_never_fill_detailed_metrics_from_counts():
    attempt = detailed_attempt(
        evidence_level="step_summary",
        telemetry={"tool_calls": 9, "input_tokens": 5},
        steps=[{"kind": "job_step", "summary": "ran tools", "tool_calls": 9}],
    )
    attempt.pop("usage")
    rows = rows_by_metric(compare_metrics(attempt, attempt))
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
        assert row["coverage"]["left"] == "unavailable", metric
        assert row["delta"] is None, metric
    # The telemetry count of 9 must not appear anywhere as tool_calls.
    assert rows["tool_calls"]["left"] != 9
    # Whole-job usage rows still work from telemetry.
    assert rows["input_tokens"]["left"] == 5


def test_action_mapping_aliases_and_command_content():
    assert classify_action("ReadFile") == "read"
    assert classify_action("read_file") == "read"
    assert classify_action("str_replace_editor") == "edit"
    assert classify_action("Bash") == "command"
    assert classify_action("Bash", "npm test") == "test"
    assert classify_action("Bash", "pytest tests/ -q") == "test"
    assert classify_action("Bash", "ls -la") == "command"
    assert classify_action("pytest") == "test"
    assert classify_action("something_custom") == "other"
    result = compare_metrics(detailed_attempt(), detailed_attempt())
    mapping = result["action_mapping"]
    assert "readfile" in mapping["read"]
    assert "str_replace_editor" in mapping["edit"]
    assert "bash" in mapping["command"]
    assert any("npm" in pattern for pattern in mapping["test_command_patterns"])


def test_bash_npm_test_counts_as_test_invocation_not_command():
    attempt = detailed_attempt(
        steps=[
            {"name": "Bash", "input": {"command": "npm test"}, "status": "success"},
            {"name": "Bash", "input": {"command": "ls"}, "status": "failed"},
        ]
    )
    rows = rows_by_metric(compare_metrics(attempt, attempt))
    assert rows["test_invocations"]["left"] == 1
    assert rows["failed_commands"]["left"] == 1  # the failed `ls`, not the test
    assert rows["tool_errors"]["left"] == 1
    assert rows["tool_calls"]["left"] == 2


def test_path_normalization_examples_and_case():
    assert normalize_path("./src//a.py") == "src/a.py"
    assert normalize_path("src\\a.py") == "src/a.py"
    assert normalize_path("src/./x/../a.py") == "src/a.py"
    assert normalize_path("Src/A.py") == "Src/A.py"  # case preserved
    assert normalize_path("Src/A.py") != normalize_path("src/a.py")
    assert normalize_path("") is None
    assert normalize_path(".") is None
    assert normalize_path(None) is None
    result = compare_metrics(detailed_attempt(), detailed_attempt())
    examples = result["path_normalization"]["examples"]
    assert examples["./src//a.py"] == "src/a.py"
    assert examples["src\\a.py"] == "src/a.py"
    assert any("case" in rule for rule in result["path_normalization"]["rules"])


def test_equivalent_paths_collapse_into_one_distinct_file():
    attempt = detailed_attempt(
        steps=[
            {"name": "ReadFile", "input": {"path": "./src//a.py"}, "status": "success"},
            {"name": "ReadFile", "input": {"path": "src\\a.py"}, "status": "success"},
            {"name": "ReadFile", "input": {"path": "src/./a.py"}, "status": "success"},
            {"name": "ReadFile", "input": {"path": "src/b.py"}, "status": "success"},
        ]
    )
    rows = rows_by_metric(compare_metrics(attempt, attempt))
    assert rows["distinct_files_read"]["left"] == 2
    assert rows["repeated_reads"]["left"] == 2  # 4 reads - 2 distinct
    assert rows["distinct_files_read"]["coverage"]["left"] == "full"


def test_case_distinct_paths_count_as_distinct_files():
    attempt = detailed_attempt(
        steps=[
            {"name": "ReadFile", "input": {"path": "Src/A.py"}, "status": "success"},
            {"name": "ReadFile", "input": {"path": "src/a.py"}, "status": "success"},
        ]
    )
    rows = rows_by_metric(compare_metrics(attempt, attempt))
    assert rows["distinct_files_read"]["left"] == 2


def test_missing_paths_make_file_metrics_partial_lower_bounds():
    attempt = detailed_attempt(
        steps=[
            {"name": "ReadFile", "input": {"path": "src/a.py"}, "status": "success"},
            {"name": "ReadFile", "input": {}, "status": "success"},  # no path
            {"name": "str_replace_editor", "input": {}, "status": "success"},
        ]
    )
    rows = rows_by_metric(compare_metrics(attempt, attempt))
    read = rows["distinct_files_read"]
    assert read["left"] == 1
    assert read["coverage"]["left"] == "partial"
    assert "lower bound" in read["explanation"]
    changed = rows["distinct_files_changed"]
    assert changed["left"] == 0  # known count, not unavailable
    assert changed["coverage"]["left"] == "partial"
    repeated = rows["repeated_reads"]
    assert repeated["left"] == 0
    assert repeated["coverage"]["left"] == "partial"


def test_retries_show_recovered_errors_and_repeated_reads():
    attempt = detailed_attempt(
        steps=[
            {"name": "ReadFile", "input": {"path": "src/a.py"}, "status": "success"},
            {"name": "ReadFile", "input": {"path": "src/a.py"}, "status": "success"},
            {
                "name": "Bash",
                "input": {"command": "pytest -q"},
                "status": "failed",
                "error": "boom",
            },
            {"name": "Bash", "input": {"command": "pytest -q"}, "status": "success"},
            {
                "name": "Bash",
                "input": {"command": "pytest -q"},
                "status": "failed",
                "error": "boom again",
            },
        ]
    )
    rows = rows_by_metric(compare_metrics(attempt, attempt))
    assert rows["repeated_reads"]["left"] == 1
    assert rows["tool_errors"]["left"] == 2
    assert rows["successful_tool_calls"]["left"] == 3
    assert rows["tool_calls"]["left"] == 5  # attempts, not successes
    # First pytest failure recovered by the later success; the last failure did not.
    assert rows["recovered_errors"]["left"] == 1
    assert rows["test_invocations"]["left"] == 3  # invocations, not test counts


def test_recovered_errors_needs_same_class_and_target():
    attempt = detailed_attempt(
        steps=[
            {"name": "Bash", "input": {"command": "make build"}, "status": "failed"},
            # Same command text but a different class (edit) must not recover it.
            {"name": "str_replace_editor", "input": {"path": "make build"}, "status": "success"},
            {"name": "Bash", "input": {"command": "make test"}, "status": "success"},
        ]
    )
    rows = rows_by_metric(compare_metrics(attempt, attempt))
    assert rows["recovered_errors"]["left"] == 0


def test_unknown_status_counts_in_neither_success_nor_errors():
    attempt = detailed_attempt(
        steps=[
            {"name": "ReadFile", "input": {"path": "src/a.py"}},  # no status, no error key
            {"name": "ReadFile", "input": {"path": "src/b.py"}, "status": "success"},
            {"name": "ReadFile", "input": {"path": "src/c.py"}, "status": "failed"},
        ]
    )
    rows = rows_by_metric(compare_metrics(attempt, attempt))
    assert rows["tool_calls"]["left"] == 3
    assert rows["successful_tool_calls"]["left"] == 1
    assert rows["successful_tool_calls"]["coverage"]["left"] == "partial"
    assert rows["tool_errors"]["left"] == 1
    assert rows["tool_errors"]["coverage"]["left"] == "partial"


def test_error_key_null_means_success():
    attempt = detailed_attempt(
        steps=[
            {"name": "ReadFile", "input": {"path": "src/a.py"}, "error": None},
            {"name": "ReadFile", "input": {"path": "src/b.py"}, "error": "boom"},
        ]
    )
    rows = rows_by_metric(compare_metrics(attempt, attempt))
    assert rows["successful_tool_calls"]["left"] == 1
    assert rows["tool_errors"]["left"] == 1
    assert rows["successful_tool_calls"]["coverage"]["left"] == "full"


def test_missing_timestamps_make_time_to_first_edit_unavailable():
    attempt = detailed_attempt(
        steps=[
            {"name": "ReadFile", "input": {"path": "src/a.py"}, "status": "success"},
            {"name": "str_replace_editor", "input": {"path": "src/a.py"}, "status": "success"},
        ]
    )
    rows = rows_by_metric(compare_metrics(attempt, attempt))
    row = rows["time_to_first_edit_seconds"]
    assert row["left"] is None
    assert row["coverage"]["left"] == "unavailable"
    assert row["delta"] is None


def test_time_to_first_edit_uses_timestamps():
    attempt = detailed_attempt(
        steps=[
            {
                "name": "ReadFile",
                "input": {"path": "src/a.py"},
                "status": "success",
                "timestamp": "2025-01-01T00:00:00Z",
            },
            {
                "name": "str_replace_editor",
                "input": {"path": "src/a.py"},
                "status": "success",
                "timestamp": "2025-01-01T00:00:04Z",
            },
        ]
    )
    rows = rows_by_metric(compare_metrics(attempt, attempt))
    row = rows["time_to_first_edit_seconds"]
    assert row["left"] == 4.0
    assert row["coverage"]["left"] == "full"


def test_no_edit_means_time_to_first_edit_unavailable():
    attempt = detailed_attempt(
        steps=[
            {
                "name": "ReadFile",
                "input": {"path": "src/a.py"},
                "status": "success",
                "timestamp": "2025-01-01T00:00:00Z",
            }
        ]
    )
    rows = rows_by_metric(compare_metrics(attempt, attempt))
    assert rows["time_to_first_edit_seconds"]["left"] is None
    assert rows["distinct_files_changed"]["left"] == 0  # a real zero, not unavailable


def test_elapsed_falls_back_to_durations_only_when_all_present():
    # Every detailed event has a duration: the sum is used.
    attempt = detailed_attempt(
        steps=[
            {"name": "ReadFile", "input": {"path": "src/a.py"}, "duration_ms": 1000},
            {"name": "ReadFile", "input": {"path": "src/b.py"}, "duration_ms": 500},
        ]
    )
    attempt.pop("usage")
    rows = rows_by_metric(compare_metrics(attempt, attempt))
    assert rows["elapsed_seconds"]["left"] == 1.5
    assert rows["elapsed_seconds"]["source"]["left"] == "steps"
    # One event missing its duration: no sum, unavailable.
    partial = detailed_attempt(
        steps=[
            {"name": "ReadFile", "input": {"path": "src/a.py"}, "duration_ms": 1000},
            {"name": "ReadFile", "input": {"path": "src/b.py"}},
        ]
    )
    partial.pop("usage")
    rows = rows_by_metric(compare_metrics(partial, partial))
    assert rows["elapsed_seconds"]["left"] is None
    assert rows["elapsed_seconds"]["coverage"]["left"] == "unavailable"


def test_trace_events_win_over_steps_and_source_says_which():
    attempt = detailed_attempt()  # two detailed steps
    trace = {
        "format": "nimbus-trace",
        "version": 1,
        "events": [
            {
                "id": "e1",
                "type": "tool",
                "action": "read",
                "path": "src/trace_only.py",
                "status": "success",
                "timestamp": "2025-01-01T00:00:00Z",
                "duration_ms": 10,
            }
        ],
    }
    rows = rows_by_metric(compare_metrics(attempt, attempt, left_trace=trace))
    assert rows["tool_calls"]["left"] == 1  # the trace's single event, not 2 steps
    assert rows["tool_calls"]["source"]["left"] == "trace"
    assert rows["distinct_files_read"]["left"] == 1
    assert rows["distinct_files_read"]["source"]["left"] == "trace"
    # Without the trace the steps are used.
    rows = rows_by_metric(compare_metrics(attempt, attempt))
    assert rows["tool_calls"]["left"] == 2
    assert rows["tool_calls"]["source"]["left"] == "steps"


def test_trace_attachment_and_bare_event_list_are_accepted():
    attempt = detailed_attempt(evidence_level="step_summary", steps=[{"summary": "s"}])
    attempt.pop("usage")
    events = [
        {"action": "read", "path": "src/a.py", "status": "success"},
        {"action": "edit", "path": "src/a.py", "status": "success"},
    ]
    for trace in (events, {"trace": {"events": events}}, {"events": events}):
        rows = rows_by_metric(compare_metrics(attempt, attempt, left_trace=trace))
        assert rows["tool_calls"]["left"] == 2, trace
        assert rows["tool_calls"]["source"]["left"] == "trace"


def test_empty_trace_falls_back_to_steps():
    attempt = detailed_attempt()
    rows = rows_by_metric(compare_metrics(attempt, attempt, left_trace={"events": []}))
    assert rows["tool_calls"]["left"] == 2
    assert rows["tool_calls"]["source"]["left"] == "steps"


def test_credited_step_usage_never_fills_whole_job_rows():
    attempt = detailed_attempt(
        usage={"input_tokens": 1000, "cost_usd": 0.05},
        steps=[
            {
                "name": "ReadFile",
                "input": {"path": "src/a.py"},
                "status": "success",
                "credited": True,
                "usage": {"input_tokens": 300, "cost_usd": 0.01},
            },
            {"name": "ReadFile", "input": {"path": "src/b.py"}, "status": "success"},
        ],
    )
    rows = rows_by_metric(compare_metrics(attempt, attempt))
    # Whole-job rows come from whole-job usage only.
    assert rows["input_tokens"]["left"] == 1000
    assert rows["cost_usd"]["left"] == 0.05
    # Credited-step rows come from the credited step only.
    assert rows["credited_step_input_tokens"]["left"] == 300
    assert rows["credited_step_cost_usd"]["left"] == 0.01
    assert rows["credited_step_input_tokens"]["source"]["left"] == "credited_step"


def test_credited_step_rows_unavailable_without_credited_step():
    rows = rows_by_metric(compare_metrics(detailed_attempt(), detailed_attempt()))
    for metric in ("credited_step_input_tokens", "credited_step_cost_usd"):
        assert rows[metric]["left"] is None
        assert rows[metric]["coverage"]["left"] == "unavailable"
        assert rows[metric]["delta"] is None


def test_credited_step_via_attempt_level_index():
    attempt = detailed_attempt(
        usage={"input_tokens": 1000},
        credited_step={"index": 1},
        steps=[
            {"name": "ReadFile", "input": {"path": "src/a.py"}, "status": "success"},
            {
                "name": "ReadFile",
                "input": {"path": "src/b.py"},
                "status": "success",
                "usage": {"prompt_tokens": 42, "total_cost": 0.007},
            },
        ],
    )
    rows = rows_by_metric(compare_metrics(attempt, attempt))
    assert rows["credited_step_input_tokens"]["left"] == 42  # alias normalized
    assert rows["credited_step_cost_usd"]["left"] == 0.007
    assert rows["input_tokens"]["left"] == 1000  # whole-job untouched


def test_outcome_row_is_categorical():
    left = detailed_attempt(outcome={"outcome_class": "success"})
    right = detailed_attempt(outcome={"outcome_class": "failed"})
    rows = rows_by_metric(compare_metrics(left, right))
    row = rows["outcome"]
    assert row["left"] == "success"
    assert row["right"] == "failed"
    assert row["delta"] is None
    assert row["delta_percent"] is None
    assert row["unit"] is None


def test_flat_attempt_without_evidence_level_uses_tool_call_shaped_steps():
    flat = {
        "outcome": {"outcome_class": "success"},
        "metrics": {"input_tokens": 10},
        "steps": [{"name": "ReadFile", "input": {"path": "src/a.py"}, "status": "ok"}],
    }
    rows = rows_by_metric(compare_metrics(flat, flat))
    assert rows["tool_calls"]["left"] == 1
    assert rows["input_tokens"]["left"] == 10
    # Job-step-shaped steps without tool-call keys are not detailed actions.
    summary = {
        "outcome": {"outcome_class": "success"},
        "steps": [{"kind": "job_step", "summary": "did work", "status": "done"}],
    }
    rows = rows_by_metric(compare_metrics(summary, summary))
    assert rows["tool_calls"]["left"] is None


def test_non_mapping_inputs_do_not_crash():
    result = compare_metrics(None, "not-an-attempt", left_trace=42)
    assert len(result["rows"]) == len(ROW_ORDER)
    rows = rows_by_metric(result)
    assert rows["outcome"]["left"] is None
    assert rows["tool_calls"]["right"] is None


# --------------------------------------------------------------------------- #
# End-to-end: real #122 normalized attempts and #123 traces
# --------------------------------------------------------------------------- #


def native_run(run_id: str = "run-1", **overrides: Any) -> dict[str, Any]:
    run: dict[str, Any] = {
        "id": run_id,
        "model_id": "model-a",
        "system_prompt": "You are helpful.",
        "user_prompt": "Fix the bug.",
        "config": {"provider": "bedrock"},
        "output": "Done.",
        "tool_transcript": [
            {
                "tool_use_id": "t1",
                "name": "read_file",
                "input": {"path": "a.py"},
                "output": "contents",
                "duration_ms": 12,
                "error": None,
            },
            {
                "tool_use_id": "t2",
                "name": "run_tests",
                "input": {},
                "output": None,
                "duration_ms": 300,
                "error": {"code": "test_failed", "message": "1 failed"},
            },
        ],
        "metrics": {"input_tokens": 100, "output_tokens": 20, "cost_usd": 0.01},
        "status": "completed",
        "error": None,
    }
    run.update(overrides)
    return run


def updraft_job(job_id: str = "job-1", **overrides: Any) -> dict[str, Any]:
    job: dict[str, Any] = {
        "id": f"prod#{job_id}",
        "stack": "prod",
        "tenant_id": "tenant-1",
        "job_id": job_id,
        "kind": "implement",
        "repository": "owner/repo",
        "issue": 115,
        "status": "finished",
        "outcome": "succeeded",
        "updraft_outcome": "succeeded",
        "verification_passed": True,
        "steps": [
            {
                "kind": "review",
                "agent": "reviewer",
                "adapter": "claude",
                "model": "review-model",
                "run_id": "step-review",
                "outcome": "changes-requested",
                "usage": {"cost_usd": 0.02},
            },
            {
                "kind": "implement",
                "agent": "coder",
                "adapter": "kiro",
                "model": "ergo",
                "effort": "high",
                "model_source": "response",
                "run_id": "step-impl",
                "outcome": "succeeded",
                "verification_passed": True,
                "publication": "pr-opened",
                "usage": {"input_tokens": 1000, "cost_usd": 0.5},
            },
        ],
        "telemetry": {"input_tokens": 1200, "cost_usd": 0.52, "tool_calls": 9},
        "tags": {"benchmark_id": "bench-1", "task_id": "case-115", "team": "kiro-ergo", "trial": 2},
        "ran": {"base_sha": "a" * 40, "issue_fingerprint": "0123456789abcdef"},
    }
    job.update(overrides)
    return job


def test_compare_metrics_on_normalized_122_attempts_and_123_trace() -> None:
    from nimbus.agentjobs.trajectory import normalize_native_run, normalize_updraft_job
    from nimbus.agentjobs.trajectory_trace import attach_trace, validate_trace

    left = normalize_native_run(native_run())
    right = normalize_updraft_job(updraft_job())
    assert left["evidence_level"] == "detailed"
    assert right["evidence_level"] == "step_summary"

    # Without a trace: the native run's recorded calls are the detailed actions.
    rows = rows_by_metric(compare_metrics(left, right))
    assert rows["outcome"]["left"] == "success"
    assert rows["input_tokens"]["left"] == 100  # whole-job usage (run metrics)
    assert rows["input_tokens"]["right"] == 1200  # whole-job usage (telemetry)
    assert rows["tool_calls"]["left"] == 2
    assert rows["tool_calls"]["source"]["left"] == "steps"
    assert rows["tool_errors"]["left"] == 1  # run_tests recorded an error
    assert rows["successful_tool_calls"]["left"] == 1
    assert rows["test_invocations"]["left"] == 1  # run_tests is a test action
    assert rows["failed_commands"]["left"] == 0  # the failure was a test, not a command
    assert rows["distinct_files_read"]["left"] == 1
    # Native steps carry no timestamps.
    assert rows["time_to_first_edit_seconds"]["left"] is None
    # No elapsed in usage; every step has a duration, so durations are summed.
    assert rows["elapsed_seconds"]["left"] == pytest.approx(0.312)
    assert rows["elapsed_seconds"]["source"]["left"] == "steps"

    # The updraft job is step-summary evidence: its telemetry count of 9 tool
    # calls must not fill the detailed rows.
    assert rows["tool_calls"]["right"] is None
    assert rows["tool_calls"]["coverage"]["right"] == "unavailable"
    assert rows["distinct_files_read"]["right"] is None
    # Credited-step usage appears only in the credited_step_* rows.
    assert rows["credited_step_input_tokens"]["right"] == 1000
    assert rows["credited_step_cost_usd"]["right"] == 0.5
    assert rows["credited_step_input_tokens"]["left"] is None  # native: no credited step
    assert rows["input_tokens"]["right"] == 1200  # whole-job row untouched

    # With a #123 trace attached to the left side, the trace wins over steps.
    # The trace declares the attempt identifiers it was checked against.
    trace_payload = {
        "format": "nimbus.trajectory-trace",
        "version": 1,
        "attempt": {"job_id": "run-1"},
        "events": [
            {
                "id": "e1",
                "type": "read",
                "path": "src/example.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:00Z",
                "duration_ms": 12,
            },
            {
                "id": "e2",
                "type": "edit",
                "path": "src/example.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:05Z",
                "duration_ms": 30,
            },
            {
                "id": "e3",
                "type": "test",
                "target": "tests/test_example.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:09Z",
                "duration_ms": 400,
            },
        ],
    }
    validation = validate_trace(trace_payload, attempt=left)
    assert validation["ok"], validation["errors"]
    attachment = attach_trace(None, "left", trace_payload, attempt=left)
    assert attachment["ok"], attachment["errors"]
    rows = rows_by_metric(compare_metrics(left, right, left_trace=attachment["state"]["left"]))
    assert rows["tool_calls"]["left"] == 3  # the trace's events, not the 2 steps
    assert rows["tool_calls"]["source"]["left"] == "trace"
    assert rows["distinct_files_read"]["left"] == 1  # src/example.py
    assert rows["distinct_files_changed"]["left"] == 1
    assert rows["test_invocations"]["left"] == 1  # the type="test" event
    assert rows["time_to_first_edit_seconds"]["left"] == 5.0  # 00:00:00 -> 00:00:05
    assert rows["tool_calls"]["right"] is None  # right side unchanged
