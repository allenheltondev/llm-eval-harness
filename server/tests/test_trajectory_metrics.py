from __future__ import annotations

from nimbus.agentjobs.trajectory_metrics import METRICS, compare_metrics, normalize_path


def row(result, metric):
    return next(r for r in result["rows"] if r["metric"] == metric)


def call(name, inp=None, error=None, **extra):
    return {"kind": "tool_call", "name": name, "input": inp or {}, "error": error, **extra}


def attempt(steps=None, usage=None, outcome="success", **extra):
    out = {"outcome": {"outcome_class": outcome, "status": "x"}, "steps": steps or []}
    if usage is not None:
        out["usage"] = usage
    out.update(extra)
    return out


def test_rows_order_and_shape():
    result = compare_metrics(attempt(), attempt())
    assert [r["metric"] for r in result["rows"]] == list(METRICS)
    for r in result["rows"]:
        assert set(r) == {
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
    assert {"read", "edit", "command", "test"} <= set(result["action_mapping"])
    assert result["usage_aliases"]["input_tokens"]
    assert result["path_normalization"] and result["notes"]


def test_usage_aliases_and_delta():
    left = attempt(
        usage={
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "total_cost": 0.5,
            "duration_ms": 2000,
        }
    )
    right = attempt(
        telemetry={"inputTokens": 150, "outputTokens": 50, "costUsd": 0.25, "durationMs": 1000}
    )
    result = compare_metrics(left, right)
    assert row(result, "input_tokens")["delta"] == 50
    assert row(result, "input_tokens")["delta_percent"] == 50
    assert row(result, "total_tokens")["left"] == 150
    assert row(result, "cost_usd")["delta"] == -0.25
    assert row(result, "elapsed_seconds")["left"] == 2
    assert row(result, "elapsed_seconds")["right"] == 1


def test_unavailable_is_none_and_zero_is_real():
    left = attempt(usage={"input_tokens": 0, "output_tokens": 0, "cost_usd": 0})
    right = attempt(usage={"input_tokens": 10, "output_tokens": 5})
    result = compare_metrics(left, right)
    tokens = row(result, "input_tokens")
    assert tokens["left"] == 0 and tokens["delta"] == 10
    assert tokens["delta_percent"] is None
    assert "zero baseline" in tokens["explanation"]
    cost = row(result, "cost_usd")
    assert cost["right"] is None and cost["delta"] is None and cost["delta_percent"] is None
    assert cost["coverage"] == {"left": "full", "right": "unavailable"}
    assert row(result, "tool_calls")["left"] is None


def test_credited_step_usage_never_fills_whole_job():
    steps = [
        {"kind": "implement", "credited": True, "usage": {"input_tokens": 40, "cost_usd": 0.1}},
        {"kind": "review", "credited": False, "usage": {"input_tokens": 60, "cost_usd": 0.2}},
    ]
    result = compare_metrics(attempt(steps), attempt(steps, usage={"input_tokens": 100}))
    assert row(result, "input_tokens")["left"] is None
    assert row(result, "input_tokens")["right"] == 100
    assert row(result, "cost_usd")["left"] is None
    assert row(result, "credited_step_input_tokens")["left"] == 40
    assert row(result, "credited_step_input_tokens")["right"] == 40
    assert row(result, "credited_step_cost_usd")["left"] == 0.1
    assert row(result, "tool_calls")["left"] is None  # summary steps: no detail


def test_credited_step_by_index():
    steps = [{"kind": "review"}, {"kind": "implement", "usage": {"input_tokens": 7}}]
    result = compare_metrics(attempt(steps, credited_step={"index": 1}), attempt())
    assert row(result, "credited_step_input_tokens")["left"] == 7
    assert row(result, "credited_step_input_tokens")["right"] is None


def test_paths_normalize():
    assert normalize_path("./src//a.py") == normalize_path("src/a.py") == "src/a.py"
    assert normalize_path("src\\sub\\..\\a.py") == "src/a.py"
    assert normalize_path("src/./a.py/") == "src/a.py"
    assert normalize_path("Src/A.py") == "Src/A.py"
    assert normalize_path("../x.py") == "../x.py"
    assert normalize_path("/abs/./x") == "/abs/x"
    assert normalize_path("") is None and normalize_path(None) is None


def test_aliases_retries_and_file_metrics_from_steps():
    steps = [
        call("ReadFile", {"path": "./src//a.py"}),
        call("read_file", {"file_path": "src/a.py"}),
        call("str_replace_editor", {"command": "view", "path": "src\\b.py"}),
        call("str_replace_editor", {"command": "str_replace", "path": "src/a.py"}),
        call("Edit", {"path": "src/c.py"}, error="denied"),
        call("Edit", {"path": "src/c.py"}),
        call("Bash", {"command": "npm test"}, error="exit 1"),
        call("Bash", {"command": "npm test"}),
        call("Bash", {"command": "ls"}, error="boom"),
        call("pytest", {}),
        call("Grep", {}),
    ]
    result = compare_metrics(attempt(steps), attempt([]))
    assert row(result, "tool_calls")["left"] == 11
    assert row(result, "tool_calls")["source"]["left"] == "steps"
    assert row(result, "successful_tool_calls")["left"] == 8
    assert row(result, "tool_errors")["left"] == 3
    assert row(result, "distinct_files_read")["left"] == 2
    assert row(result, "repeated_reads")["left"] == 1
    # failed edit of c.py does not count, the retry does
    assert row(result, "distinct_files_changed")["left"] == 2
    assert row(result, "distinct_files_changed")["coverage"]["left"] == "full"
    assert row(result, "test_invocations")["left"] == 3
    assert row(result, "failed_commands")["left"] == 2
    # failed Edit -> later Edit and failed npm test -> later npm test
    assert row(result, "recovered_errors")["left"] == 2
    assert row(result, "distinct_files_read")["right"] is None


def test_attempts_vs_successes_with_usage_counts():
    left = attempt([call("Bash", {"command": "ls"})], usage={"tool_calls": 9, "tool_errors": 2})
    result = compare_metrics(left, attempt())
    assert row(result, "tool_calls")["left"] == 9
    assert row(result, "tool_calls")["source"]["left"] == "usage"
    assert row(result, "successful_tool_calls")["left"] == 1
    assert row(result, "tool_errors")["left"] == 2


def test_missing_paths_make_file_metrics_partial():
    steps = [call("Read", {"path": "a.py"}), call("Read", {}), call("Write", {})]
    result = compare_metrics(attempt(steps), attempt(steps))
    for metric in ("distinct_files_read", "distinct_files_changed", "repeated_reads"):
        assert row(result, metric)["coverage"]["left"] == "partial"
        assert "partial" in row(result, metric)["explanation"]
    assert row(result, "distinct_files_read")["left"] == 1


def test_trace_events_supply_detail_and_time_to_first_edit():
    trace = {
        "events": [
            {
                "id": "1",
                "type": "read",
                "path": "a.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:00Z",
                "duration_ms": 1000,
            },
            {
                "id": "2",
                "type": "edit",
                "path": "a.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:05Z",
                "duration_ms": 2000,
            },
            {
                "id": "3",
                "type": "test",
                "target": "tests/test_a.py",
                "status": "failed",
                "timestamp": "2026-01-01T00:00:09Z",
                "duration_ms": 500,
            },
        ]
    }
    summary = attempt([{"kind": "implement", "credited": True}], usage={"duration_ms": 9000})
    result = compare_metrics(summary, summary, left_trace={"trace": trace}, right_trace=None)
    assert row(result, "time_to_first_edit_seconds")["left"] == 5
    assert row(result, "time_to_first_edit_seconds")["source"] == {
        "left": "trace",
        "right": "unavailable",
    }
    assert row(result, "time_to_first_edit_seconds")["right"] is None
    assert row(result, "test_invocations")["left"] == 1
    assert row(result, "failed_commands")["left"] == 1
    assert row(result, "elapsed_seconds")["left"] == 9  # whole-job wins
    # a plain event list works too
    assert compare_metrics(attempt(), attempt(), left_trace=trace["events"])["rows"][0]


def test_missing_timestamps():
    trace = [{"id": "1", "type": "edit", "path": "a.py", "status": "success"}]
    result = compare_metrics(attempt(), attempt(), left_trace=trace)
    ttfe = row(result, "time_to_first_edit_seconds")
    assert ttfe["left"] is None and ttfe["delta"] is None


def test_elapsed_falls_back_to_summed_durations_only_when_complete():
    full = [call("Bash", {"command": "ls"}, duration_ms=1500), call("Read", {}, duration_ms=500)]
    gap = [call("Bash", {"command": "ls"}, duration_ms=1500), call("Read", {})]
    result = compare_metrics(attempt(full), attempt(gap))
    elapsed = row(result, "elapsed_seconds")
    assert elapsed["left"] == 2 and "summed" in elapsed["source"]["left"]
    assert elapsed["right"] is None


def test_outcome_row_and_summary_steps_unavailable():
    steps = [{"kind": "implement"}, {"kind": "review"}]
    result = compare_metrics(attempt(steps, outcome="success"), attempt(steps, outcome="failure"))
    outcome = row(result, "outcome")
    assert (outcome["left"], outcome["right"], outcome["delta"]) == ("success", "failure", None)
    for metric in (
        "distinct_files_read",
        "test_invocations",
        "recovered_errors",
        "failed_commands",
        "successful_tool_calls",
    ):
        assert row(result, metric)["left"] is None
        assert row(result, metric)["coverage"]["left"] == "unavailable"


def test_test_invocations_are_not_test_counts():
    steps = [
        call("Bash", {"command": "python -m pytest -q"}, output="3 passed, 120 tests"),
        call("Bash", {"command": "make test"}),
    ]
    result = compare_metrics(attempt(steps), attempt(steps))
    assert row(result, "test_invocations")["left"] == 2


def test_compare_attempts_includes_metrics():
    from nimbus.agentjobs.trajectory import compare_attempts

    run = {
        "id": "r1",
        "status": "completed",
        "metrics": {"input_tokens": 10, "output_tokens": 5},
        "tool_transcript": [
            {"tool_use_id": "t1", "name": "Read", "input": {"path": "a.py"}, "error": None}
        ],
    }
    result = compare_attempts(
        run, dict(run, id="r2"), left_source="native_run", right_source="native_run"
    )
    metrics = result["metrics"]
    assert [r["metric"] for r in metrics["rows"]] == list(METRICS)
    assert row(metrics, "distinct_files_read")["left"] == 1
    assert row(metrics, "total_tokens")["left"] == 15
