"""Metric table for two attempts (#124)."""

from __future__ import annotations

from typing import Any

from nimbus.agentjobs.trajectory_metrics import compare_metrics, normalize_path

ORDER = [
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


def call(name: str, inp: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    return {"kind": "tool_call", "name": name, "input": inp or {}, "error": None, **extra}


def attempt(steps: list[dict[str, Any]] | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "outcome": {"outcome_class": "success", "status": "completed"},
        "evidence_level": "detailed",
        "steps": steps or [],
        **extra,
    }


def row(result: dict[str, Any], metric: str) -> dict[str, Any]:
    return next(r for r in result["rows"] if r["metric"] == metric)


def test_row_order_and_documentation() -> None:
    result = compare_metrics(attempt(), attempt())
    assert [r["metric"] for r in result["rows"]] == ORDER
    assert {"rows", "action_mapping", "usage_aliases", "path_normalization", "notes"} <= set(result)
    assert (
        "ReadFile".lower() in result["action_mapping"]["read"]
        or "readfile" in result["action_mapping"]["read"]
    )
    assert result["usage_aliases"]["input_tokens"][2] == "prompt_tokens"


def test_usage_aliases_and_delta() -> None:
    left = attempt(
        usage={
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "total_cost": 0.2,
            "duration_ms": 2000,
        }
    )
    right = attempt(
        telemetry={"inputTokens": 150, "outputTokens": 50, "costUsd": 0.1, "durationMs": 1000}
    )
    r = compare_metrics(left, right)
    assert row(r, "input_tokens")["delta"] == 50
    assert row(r, "input_tokens")["delta_percent"] == 50.0
    assert row(r, "total_tokens")["left"] == 150
    assert row(r, "cost_usd")["delta"] == -0.1
    assert row(r, "elapsed_seconds")["left"] == 2.0
    assert row(r, "elapsed_seconds")["delta_percent"] == -50.0


def test_unavailable_is_none_and_zero_baseline() -> None:
    left = attempt(usage={"input_tokens": 0, "cost_usd": 0})
    right = attempt(usage={"input_tokens": 10})
    r = compare_metrics(left, right)
    tokens = row(r, "input_tokens")
    assert tokens["left"] == 0 and tokens["delta"] == 10 and tokens["delta_percent"] is None
    assert "zero baseline" in tokens["explanation"]
    cost = row(r, "cost_usd")
    assert cost["left"] == 0 and cost["right"] is None
    assert cost["delta"] is None and cost["coverage"]["right"] == "unavailable"
    assert row(r, "output_tokens")["left"] is None


def test_credited_step_never_fills_whole_job() -> None:
    steps = [
        {"kind": "implement", "credited": True, "usage": {"input_tokens": 40, "cost_usd": 0.4}}
    ]
    left = attempt(steps, usage={"input_tokens": 100, "cost_usd": 1.0})
    right = attempt(steps)
    r = compare_metrics(left, right)
    assert row(r, "input_tokens")["right"] is None
    assert row(r, "cost_usd")["right"] is None
    assert row(r, "input_tokens")["left"] == 100
    assert row(r, "credited_step_input_tokens")["right"] == 40
    assert row(r, "credited_step_cost_usd")["left"] == 0.4


def test_summary_steps_make_detail_unavailable() -> None:
    steps = [{"kind": "implement", "usage": {"tool_calls": 5, "tool_errors": 1}}]
    r = compare_metrics(attempt(steps, usage={"tool_calls": 5, "tool_errors": 1}), attempt(steps))
    for metric in (
        "distinct_files_read",
        "failed_commands",
        "test_invocations",
        "recovered_errors",
        "repeated_reads",
        "time_to_first_edit_seconds",
    ):
        assert row(r, metric)["left"] is None
        assert row(r, metric)["coverage"]["left"] == "unavailable"
    assert row(r, "tool_calls")["left"] == 5
    assert row(r, "successful_tool_calls")["left"] == 4
    assert row(r, "tool_calls")["right"] is None


def test_actions_aliases_paths_and_tests() -> None:
    steps = [
        call("ReadFile", {"file_path": "./src//a.py"}),
        call("read_file", {"path": "src\\a.py"}),
        call("str_replace_editor", {"command": "view", "path": "src/./b/../a.py"}),
        call("Read", {"path": "SRC/a.py"}),
        call("str_replace_editor", {"command": "str_replace", "path": "src/a.py"}),
        call("Bash", {"command": "npm test"}),
        call("Bash", {"command": "cd x && pytest -q"}, error="boom"),
        call("Bash", {"command": "ls"}, error="nope"),
        call("Bash", {"command": "echo pytest"}),
    ]
    r = compare_metrics(attempt(steps), attempt())
    assert row(r, "distinct_files_read")["left"] == 2
    assert row(r, "repeated_reads")["left"] == 2
    assert row(r, "distinct_files_changed")["left"] == 1
    assert row(r, "test_invocations")["left"] == 2
    assert row(r, "failed_commands")["left"] == 1
    assert row(r, "tool_calls")["left"] == 9
    assert row(r, "successful_tool_calls")["left"] == 7
    assert row(r, "tool_errors")["left"] == 2
    assert row(r, "test_invocations")["source"]["left"] == "steps (detailed)"
    assert row(r, "test_invocations")["right"] is None


def test_retries_recover() -> None:
    steps = [
        call("Edit", {"path": "a.py"}, error="conflict"),
        call("Edit", {"path": "./a.py"}),
        call("Bash", {"command": "make build"}, error="x"),
        call("Bash", {"command": "make lint"}),
    ]
    r = compare_metrics(attempt(steps), attempt())
    assert row(r, "recovered_errors")["left"] == 1
    assert row(r, "recovered_errors")["coverage"]["left"] == "full"
    assert row(r, "failed_commands")["left"] == 1


def test_missing_paths_are_partial() -> None:
    steps = [call("Read", {"path": "a.py"}), call("Read", {}), call("Edit", {})]
    r = compare_metrics(attempt(steps), attempt())
    assert row(r, "distinct_files_read")["coverage"]["left"] == "partial"
    assert row(r, "distinct_files_changed")["coverage"]["left"] == "partial"
    assert row(r, "distinct_files_read")["left"] == 1


def test_elapsed_fallback_requires_every_duration() -> None:
    full = [
        call("Read", {"path": "a"}, duration_ms=500),
        call("Edit", {"path": "a"}, duration_ms=1500),
    ]
    gap = [call("Read", {"path": "a"}, duration_ms=500), call("Edit", {"path": "a"})]
    r = compare_metrics(attempt(full), attempt(gap))
    assert row(r, "elapsed_seconds")["left"] == 2.0
    assert "summed" in row(r, "elapsed_seconds")["source"]["left"]
    assert row(r, "elapsed_seconds")["right"] is None


def test_time_to_first_edit_needs_timestamps() -> None:
    stamped = [
        call("Read", {"path": "a"}, timestamp="2026-01-01T00:00:00Z"),
        call("Edit", {"path": "a"}, timestamp="2026-01-01T00:00:07Z"),
    ]
    r = compare_metrics(
        attempt(stamped), attempt([call("Read", {"path": "a"}), call("Edit", {"path": "a"})])
    )
    assert row(r, "time_to_first_edit_seconds")["left"] == 7.0
    assert row(r, "time_to_first_edit_seconds")["right"] is None


def test_trace_events_supply_detail() -> None:
    trace = {
        "trace": {
            "events": [
                {
                    "id": "e1",
                    "type": "read",
                    "path": "src/x.py",
                    "status": "success",
                    "timestamp": "2026-01-01T00:00:00Z",
                },
                {
                    "id": "e2",
                    "type": "edit",
                    "path": "src\\x.py",
                    "status": "success",
                    "timestamp": "2026-01-01T00:00:05Z",
                },
                {
                    "id": "e3",
                    "type": "test",
                    "target": "tests/test_x.py",
                    "status": "failed",
                    "timestamp": "2026-01-01T00:00:09Z",
                },
            ]
        }
    }
    summary = attempt([{"kind": "implement", "usage": {}}])
    r = compare_metrics(summary, summary, right_trace=trace)
    assert row(r, "test_invocations")["left"] is None
    assert row(r, "test_invocations")["right"] == 1
    assert row(r, "test_invocations")["source"]["right"] == "trace (user-supplied)"
    assert row(r, "time_to_first_edit_seconds")["right"] == 5.0
    assert row(r, "distinct_files_changed")["right"] == 1
    flat = compare_metrics(summary, summary, right_trace=trace["trace"]["events"])
    assert row(flat, "tool_calls")["right"] == 3


def test_outcome_row() -> None:
    bad = attempt()
    bad["outcome"] = {"outcome_class": "failure", "status": "error"}
    r = compare_metrics(attempt(), bad)
    out = row(r, "outcome")
    assert (out["left"], out["right"], out["delta"]) == ("success", "failure", None)


def test_normalize_path() -> None:
    assert normalize_path("./src//a.py") == "src/a.py"
    assert normalize_path("src\\a.py") == "src/a.py"
    assert normalize_path("a/./b/../c.py") == "a/c.py"
    assert normalize_path("../x") == "../x"
    assert normalize_path("/abs//p/") == "/abs/p"
    assert normalize_path("Src/A.py") != normalize_path("src/a.py")
    assert normalize_path("") is None and normalize_path(None) is None
