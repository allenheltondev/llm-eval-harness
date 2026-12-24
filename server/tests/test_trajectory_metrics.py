from nimbus.agentjobs.trajectory_metrics import compare_metrics, normalize_path
from nimbus.agentjobs.trajectory_trace import attach_trace, example_trace


def row(result, name):
    return next(r for r in result["rows"] if r["metric"] == name)


def attempt(steps=None, **extra):
    base = {"outcome": {"outcome_class": "success", "status": "completed"},
            "evidence_level": "detailed", "steps": steps or []}
    base.update(extra)
    return base


def test_row_order_and_shape():
    r = compare_metrics(attempt(), attempt())
    assert [x["metric"] for x in r["rows"]][:3] == ["outcome", "input_tokens", "output_tokens"]
    assert len(r["rows"]) == 18
    assert set(r) >= {"rows", "action_mapping", "usage_aliases", "path_normalization", "notes"}


def test_usage_aliases_and_delta():
    left = attempt(usage={"prompt_tokens": 100, "completion_tokens": 10, "total_cost": 0.5,
                          "duration_ms": 2000})
    right = attempt(telemetry={"input_tokens": 150, "output_tokens": 0, "cost_usd": 0.25,
                               "elapsed_seconds": 1})
    r = compare_metrics(left, right)
    assert row(r, "input_tokens")["delta"] == 50
    assert row(r, "input_tokens")["delta_percent"] == 50
    assert row(r, "input_tokens")["source"] == {"left": "usage", "right": "telemetry"}
    assert row(r, "elapsed_seconds")["left"] == 2
    assert row(r, "cost_usd")["delta"] == -0.25
    assert row(r, "total_tokens")["left"] is None
    assert "prompt_tokens" in r["usage_aliases"]["input_tokens"]


def test_zero_baseline_and_real_zero():
    r = compare_metrics(attempt(metrics={"input_tokens": 0}), attempt(metrics={"input_tokens": 5}))
    x = row(r, "input_tokens")
    assert x["left"] == 0 and x["delta"] == 5 and x["delta_percent"] is None
    assert "zero baseline" in x["explanation"]


def test_unavailable_is_none_not_zero():
    x = row(compare_metrics(attempt(), attempt(usage={"input_tokens": 3})), "input_tokens")
    assert x["left"] is None and x["delta"] is None and x["delta_percent"] is None
    assert x["coverage"] == {"left": "unavailable", "right": "full"}


def test_credited_step_never_fills_whole_job():
    steps = [{"kind": "author", "credited": True, "usage": {"input_tokens": 70, "cost_usd": 0.2}}]
    r = compare_metrics(attempt(steps), attempt(steps))
    assert row(r, "input_tokens")["left"] is None
    assert row(r, "cost_usd")["left"] is None
    assert row(r, "credited_step_input_tokens")["left"] == 70
    assert row(r, "credited_step_cost_usd")["right"] == 0.2
    assert "not whole-job" in row(r, "credited_step_input_tokens")["explanation"]
    assert row(r, "tool_calls")["left"] is None  # summary-only steps


def test_whole_job_and_credited_coexist():
    steps = [{"kind": "author", "credited": True, "usage": {"input_tokens": 70}}]
    a = attempt(steps, usage={"input_tokens": 100})
    r = compare_metrics(a, a)
    assert row(r, "input_tokens")["left"] == 100
    assert row(r, "credited_step_input_tokens")["left"] == 70


def test_paths():
    assert normalize_path("./src//a.py") == "src/a.py"
    assert normalize_path("src\\a.py") == "src/a.py"
    assert normalize_path("src/./x/../a.py") == "src/a.py"
    assert normalize_path("Src/A.py") == "Src/A.py"
    assert normalize_path("") is None


STEPS = [
    {"name": "ReadFile", "input": {"path": "./src//a.py"}, "duration_ms": 100},
    {"name": "read_file", "input": {"path": "src/a.py"}, "duration_ms": 100},
    {"name": "str_replace_editor", "input": {"command": "view", "path": "src\\b.py"},
     "duration_ms": 100},
    {"name": "str_replace_editor", "input": {"command": "str_replace", "path": "src/a.py"},
     "duration_ms": 100},
    {"name": "Bash", "input": {"command": "npm test"}, "error": "boom", "duration_ms": 100},
    {"name": "Bash", "input": {"command": "npm  test"}, "duration_ms": 100},
    {"name": "Bash", "input": {"command": "ls"}, "exit_code": 1, "duration_ms": 100},
    {"name": "Mystery", "duration_ms": 100},
]


def test_detailed_steps_metrics():
    r = compare_metrics(attempt(STEPS), attempt())
    assert row(r, "tool_calls")["left"] == 8
    assert row(r, "successful_tool_calls")["left"] == 6
    assert row(r, "tool_errors")["left"] == 2
    assert row(r, "distinct_files_read")["left"] == 2
    assert row(r, "repeated_reads")["left"] == 1
    assert row(r, "distinct_files_changed")["left"] == 1
    assert row(r, "test_invocations")["left"] == 2
    assert row(r, "failed_commands")["left"] == 2
    assert row(r, "recovered_errors")["left"] == 1  # npm test retried
    assert row(r, "elapsed_seconds")["left"] == 0.8
    assert row(r, "elapsed_seconds")["source"]["left"].startswith("steps")
    assert row(r, "tool_calls")["right"] is None
    assert row(r, "tool_calls")["coverage"]["right"] == "unavailable"


def test_missing_path_is_partial_and_elapsed_needs_every_duration():
    steps = [{"name": "Read", "input": {}}, {"name": "Read", "input": {"path": "a"},
                                             "duration_ms": 5}]
    r = compare_metrics(attempt(steps), attempt())
    assert row(r, "distinct_files_read")["coverage"]["left"] == "partial"
    assert row(r, "distinct_files_read")["left"] == 1
    assert row(r, "elapsed_seconds")["left"] is None


def test_whole_job_elapsed_beats_sum_and_tool_calls_fallback():
    r = compare_metrics(attempt(usage={"duration_ms": 9000, "tool_calls": 4}), attempt())
    assert row(r, "elapsed_seconds")["left"] == 9
    assert row(r, "tool_calls")["left"] == 4
    assert row(r, "successful_tool_calls")["left"] is None


def test_trace_time_to_first_edit_and_missing_timestamps():
    state = attach_trace(None, "left", example_trace())["attachment"]
    r = compare_metrics(attempt(), attempt(), left_trace=state)
    assert row(r, "time_to_first_edit_seconds")["left"] == 5
    assert row(r, "time_to_first_edit_seconds")["source"]["left"] == "trace"
    assert row(r, "test_invocations")["left"] == 1
    events = [{"type": "read", "path": "a"}, {"type": "edit", "path": "a"}]
    r = compare_metrics(attempt(), attempt(), left_trace=events)
    assert row(r, "time_to_first_edit_seconds")["left"] is None
    assert row(r, "distinct_files_changed")["left"] == 1


def test_recovery_needs_same_type_and_target():
    events = [{"type": "edit", "path": "a.py", "status": "error"},
              {"type": "edit", "path": "b.py", "status": "success"},
              {"type": "test", "target": "t", "status": "error"},
              {"type": "command", "target": "t", "status": "success"}]
    r = compare_metrics(attempt(), attempt(), left_trace=events)
    assert row(r, "recovered_errors")["left"] == 0
    events.append({"type": "edit", "path": "./a.py", "status": "success"})
    r = compare_metrics(attempt(), attempt(), left_trace=events)
    assert row(r, "recovered_errors")["left"] == 1


def test_outcome_row():
    r = compare_metrics(attempt(), {"outcome": {"outcome_class": "failure"}})
    x = row(r, "outcome")
    assert (x["left"], x["right"], x["delta"]) == ("success", "failure", None)
