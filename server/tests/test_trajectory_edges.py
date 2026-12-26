"""Refusals, filters and fallbacks of the trajectory engines (#123-#126, verified by #127)."""

from __future__ import annotations

import io
import json

import pytest

from nimbus.agentjobs.trajectory_alignment import align_timelines
from nimbus.agentjobs.trajectory_export import (
    export_json,
    filter_comparison,
    main,
    share_link,
    swap_comparison,
)
from nimbus.agentjobs.trajectory_metrics import compare_metrics
from nimbus.agentjobs.trajectory_trace import (
    attach_trace,
    example_trace,
    remove_trace,
    validate_trace,
)


def codes(result: dict) -> list[str]:
    return [error["code"] for error in result["errors"]]


def trace(*events: object, **overrides: object) -> dict:
    return {**example_trace(), "attempt": {}, "events": list(events), **overrides}


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ("[1]", "malformed_json"),
        (b"\xff", "malformed_json"),
        (trace({"type": "read"}, version=2), "unsupported_version"),
        (trace(), "malformed_event"),
        (trace("read"), "malformed_event"),
        (trace({}), "malformed_event"),
        (trace({"type": "read", "duration_ms": -1}), "malformed_event"),
        (trace({"type": "read", "timestamp": "yesterday"}), "malformed_event"),
        (trace({"type": "read", "id": "a"}, {"type": "read", "id": "a"}), "malformed_event"),
    ],
)
def test_a_trace_that_cannot_be_read_is_refused(payload: object, code: str) -> None:
    result = validate_trace(payload)
    assert not result["ok"] and result["trace"] is None
    assert code in codes(result)


def test_trace_limits_apply_to_parsed_objects_and_event_counts() -> None:
    assert codes(validate_trace(example_trace(), max_bytes=10)) == ["oversized"]
    assert codes(validate_trace(example_trace(), max_events=1)) == ["too_many_events"]


def test_identifiers_the_attempt_lacks_are_warned_about() -> None:
    result = validate_trace(example_trace(), attempt="not a record")
    assert result["ok"]
    assert {w["code"] for w in result["warnings"]} == {"unverifiable_identifier"}


def test_removing_one_side_keeps_the_other() -> None:
    state = attach_trace(None, "left", example_trace())["state"]
    state = attach_trace(state, "right", example_trace())["state"]
    assert remove_trace(state, "left") == {"left": None, "right": state["right"]}
    with pytest.raises(ValueError):
        remove_trace(state, "middle")
    with pytest.raises(ValueError):
        attach_trace(state, "middle", example_trace())


def comparison() -> dict:
    return {
        "attempts": [
            {
                "identity": {"attempt_id": "a"},
                "source": "native_run",
                "events": [
                    {"id": "1", "type": "read", "path": "a.py"},
                    {"id": "2", "type": "test", "status": "failed"},
                ],
            },
            {"id": "b", "output": "secret"},
        ],
        "metrics": [
            {
                "metric": "tool_calls",
                "left": 2,
                "right": None,
                "supporting_event_ids": {"left": ["1", "2"]},
                "source": {"left": "l", "right": "r"},
                "coverage": {"left": "full", "right": "unavailable"},
            }
        ],
    }


def test_filters_narrow_events_and_their_supporting_counts() -> None:
    result = filter_comparison(comparison(), action_types=["read"], file="a.py")
    assert result["counts"]["left"] == {"filtered": 1, "total": 2}
    assert result["metrics"][0]["supporting_counts"]["left"] == {"filtered": 1, "total": 2}
    assert filter_comparison(comparison(), errors_only=True)["counts"]["left"]["filtered"] == 1


def test_swapping_an_unknown_side_claims_no_delta() -> None:
    row = swap_comparison(comparison())["metrics"][0]
    assert (row["left"], row["right"], row["delta"]) == (None, 2, None)
    assert row["coverage"] == {"left": "unavailable", "right": "full"}


def test_share_links_carry_stored_ids_only() -> None:
    link = share_link("https://nimbus.invalid/?x=1", comparison())
    assert "&left_id=a&left_source=native_run&right_id=b" in link["url"]
    assert not link["requires_reattachment"]
    assert "secret" not in export_json(comparison())


def test_the_command_line_runs_the_same_engine(monkeypatch, capsys) -> None:
    payload = {"comparison": comparison(), "swap": True, "filters": {"errors_only": True}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert main() == 0
    assert json.loads(capsys.readouterr().out)["counts"]["right"] == {"filtered": 1, "total": 2}


def test_alignment_bounds_long_traces_and_marks_repeats() -> None:
    events = [{"type": "read", "target": "a"}] * 3
    result = align_timelines(events, {"trace": {"events": events}}, max_events=2)
    assert result["bounded"]["truncated"] and len(result["rows"]) == 2
    assert all(row["ambiguous"] for row in result["rows"])
    assert align_timelines(None, {"events": events})["first_divergence_index"] == 0


def test_metrics_read_aliases_detailed_steps_and_partial_paths() -> None:
    left = {
        "usage": {"duration_ms": 2000, "input_tokens": 0},
        "steps": [{"name": "read", "input": {"file": "./a.py"}}, {"name": "read"}],
    }
    events = [
        {"type": "edit", "path": "a.py", "timestamp": "not a time", "duration_ms": 500},
    ]
    rows = {r["metric"]: r for r in compare_metrics(left, {}, right_trace=events)["rows"]}
    assert rows["elapsed_seconds"]["left"] == 2 and rows["elapsed_seconds"]["right"] == 0.5
    assert rows["distinct_files_read"]["coverage"]["left"] == "partial"
    assert rows["time_to_first_edit_seconds"]["right"] is None
    assert rows["input_tokens"]["left"] == 0
