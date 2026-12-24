"""Timeline alignment of two attempts (#125)."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from nimbus.agentjobs.trajectory_alignment import align_timelines


def event(event_id: str, type_: str, target: str | None = None, **extra: Any) -> dict[str, Any]:
    return {"id": event_id, "type": type_, "target": target, **extra}


def matches(result: dict[str, Any]) -> list[str]:
    return [row["match"] for row in result["rows"]]


def test_identical_lanes_match_with_path_normalization():
    left = [event("a", "read", "src/a.py"), event("b", "edit", "src/a.py")]
    right = [event("x", "read", "./src//a.py"), event("y", "edit", "src/a.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["matched", "matched"]
    assert result["first_divergence_index"] is None
    assert result["rows"][0]["key"] == ["read", "src/a.py"]
    assert [row["ambiguous"] for row in result["rows"]] == [False, False]
    assert result["lanes"] == {
        "left": {"total": 2, "matched": 2},
        "right": {"total": 2, "matched": 2},
    }


def test_same_target_different_type_does_not_match():
    left = [event("a", "read", "src/a.py")]
    right = [event("x", "edit", "src/a.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["left_only", "right_only"]
    assert result["first_divergence_index"] == 0


def test_inserted_step_is_preserved():
    left = [event("a", "read", "a.py"), event("b", "edit", "a.py")]
    right = [event("x", "read", "a.py"), event("z", "test", "t.py"), event("y", "edit", "a.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["matched", "right_only", "matched"]
    assert result["rows"][1]["right"]["id"] == "z"
    assert result["rows"][1]["left"] is None
    assert result["first_divergence_index"] == 1
    assert result["jumps"]["first_divergence"] == 1


def test_removed_step_is_preserved():
    left = [event("a", "read", "a.py"), event("z", "test", "t.py"), event("b", "edit", "a.py")]
    right = [event("x", "read", "a.py"), event("y", "edit", "a.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["matched", "left_only", "matched"]
    assert result["rows"][1]["left"]["id"] == "z"


def test_repeated_calls_match_in_occurrence_order_and_are_ambiguous():
    left = [event("a1", "read", "a.py"), event("a2", "read", "a.py")]
    right = [event("x1", "read", "a.py"), event("x2", "read", "a.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["matched", "matched"]
    assert result["rows"][0]["left"]["id"] == "a1"
    assert result["rows"][0]["right"]["id"] == "x1"
    assert result["rows"][1]["left"]["id"] == "a2"
    assert result["rows"][1]["right"]["id"] == "x2"
    assert all(row["ambiguous"] for row in result["rows"])
    assert all("occurrence order" in row["explanation"] for row in result["rows"])
    assert result["first_divergence_index"] is None


def test_repeated_key_on_one_side_only_is_ambiguous_and_preserves_extra():
    left = [event("a1", "read", "a.py"), event("a2", "read", "a.py")]
    right = [event("x1", "read", "a.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["matched", "left_only"]
    assert result["rows"][0]["ambiguous"] is True
    assert result["rows"][1]["ambiguous"] is False
    assert result["first_divergence_index"] == 1
    assert result["lanes"]["left"] == {"total": 2, "matched": 1}
    assert result["lanes"]["right"] == {"total": 1, "matched": 1}


def test_parallel_same_timestamp_events_keep_recorded_order():
    stamp = "2026-01-01T00:00:00Z"
    left = [
        event("a", "read", "a.py", timestamp=stamp),
        event("b", "read", "b.py", timestamp=stamp),
        event("c", "edit", "a.py", timestamp=stamp),
    ]
    right = [
        event("x", "read", "b.py", timestamp=stamp),
        event("y", "read", "a.py", timestamp=stamp),
        event("z", "edit", "a.py", timestamp=stamp),
    ]
    result = align_timelines(left, right)
    # Order is never re-sorted by timestamp: the lanes align as recorded,
    # so the two reads cross and stay unmatched rather than being reordered.
    left_ids = [row["left"]["id"] for row in result["rows"] if row["left"]]
    right_ids = [row["right"]["id"] for row in result["rows"] if row["right"]]
    assert left_ids == ["a", "b", "c"]
    assert right_ids == ["x", "y", "z"]


def test_one_empty_lane_is_all_unmatched_with_divergence_zero():
    right = [event("x", "read", "a.py"), event("y", "edit", "a.py")]
    result = align_timelines([], right)
    assert matches(result) == ["right_only", "right_only"]
    assert result["first_divergence_index"] == 0
    assert result["lanes"]["left"] == {"total": 0, "matched": 0}

    result = align_timelines(right, [])
    assert matches(result) == ["left_only", "left_only"]
    assert result["first_divergence_index"] == 0


def test_both_empty_lanes_have_no_rows_and_no_divergence():
    result = align_timelines([], [])
    assert result["rows"] == []
    assert result["first_divergence_index"] is None
    assert result["jumps"] == {"first_divergence": None, "failures": [], "retries": []}
    assert result["lanes"] == {
        "left": {"total": 0, "matched": 0},
        "right": {"total": 0, "matched": 0},
    }


def test_failures_and_retries_are_jump_targets():
    lane = [
        event("1", "test", "t.py", status="failed"),
        event("2", "read", "a.py", status="success"),
        event("3", "test", "t.py", status="success"),
        event("4", "command", "build", status="retry"),
        event("5", "edit", "b.py", error="boom"),
    ]
    result = align_timelines(lane, deepcopy(lane))
    assert result["jumps"]["failures"] == [0, 4]
    # Row 2: same type+target succeeding after a failure on the lane.
    # Row 3: status "retry".
    assert result["jumps"]["retries"] == [2, 3]


def test_retry_requires_the_failure_on_the_same_lane():
    left = [event("1", "test", "t.py", status="failed")]
    right = [event("2", "test", "t.py", status="success")]
    result = align_timelines(left, right)
    # The success is on the other lane, so it is not a retry of the left failure.
    assert result["jumps"]["retries"] == []
    assert result["jumps"]["failures"] == [0]


def test_summary_only_attempts_align_steps_by_kind():
    left = {
        "evidence_level": "step_summary",
        "steps": [{"kind": "plan"}, {"kind": "implement"}, {"kind": "review"}],
    }
    right = {
        "evidence_level": "step_summary",
        "steps": [
            {"kind": "plan"},
            {"kind": "implement"},
            {"kind": "implement"},
            {"kind": "review"},
        ],
    }
    result = align_timelines(left, right)
    assert result["summary_only"] is True
    assert matches(result) == ["matched", "matched", "right_only", "matched"]
    assert result["rows"][0]["key"] == ["plan", None]
    assert result["first_divergence_index"] == 2
    assert "no action sequence is inferred from counts" in result["explanation"]


def test_summary_only_flag_for_aggregate_and_identity_only():
    for level in ("aggregate", "identity_only"):
        result = align_timelines({"evidence_level": level, "steps": []}, [])
        assert result["summary_only"] is True
    result = align_timelines({"evidence_level": "detailed", "steps": []}, [])
    assert result["summary_only"] is False
    result = align_timelines([event("a", "read", "a.py")], [event("b", "read", "a.py")])
    assert result["summary_only"] is False


def test_attempt_dict_events_field_is_used():
    left = {"events": [event("a", "read", "a.py")]}
    right = {"events": [event("b", "read", "a.py")]}
    result = align_timelines(left, right)
    assert matches(result) == ["matched"]


def test_long_traces_are_bounded_per_lane_with_true_totals():
    left = [event(str(i), "read", f"f{i}.py") for i in range(600)]
    right = [event(str(i), "read", f"f{i}.py") for i in range(700)]
    result = align_timelines(left, right, max_events=500)
    assert result["bounded"] == {
        "truncated": True,
        "limit": 500,
        "left_total": 600,
        "right_total": 700,
    }
    assert len(result["rows"]) == 500
    assert result["lanes"]["left"] == {"total": 500, "matched": 500}
    assert result["lanes"]["right"] == {"total": 500, "matched": 500}
    assert "truncated" in result["explanation"]


def test_untruncated_lanes_report_bounded_false():
    result = align_timelines([event("a", "read", "a.py")], [event("b", "read", "a.py")])
    assert result["bounded"] == {
        "truncated": False,
        "limit": 500,
        "left_total": 1,
        "right_total": 1,
    }


def test_inputs_are_not_mutated():
    left = [event("a", "read", "a.py", status="success")]
    right = {"evidence_level": "step_summary", "steps": [{"kind": "plan"}]}
    left_snapshot, right_snapshot = deepcopy(left), deepcopy(right)
    align_timelines(left, right)
    assert left == left_snapshot
    assert right == right_snapshot


def test_events_without_type_or_target_are_preserved_unmatched():
    left = [{"id": "a", "status": "success"}]
    right = [{"id": "b", "status": "success"}]
    result = align_timelines(left, right)
    assert matches(result) == ["left_only", "right_only"]
    assert result["rows"][0]["key"] == [None, None]


def test_action_and_kind_fields_serve_as_type():
    left = [{"id": "a", "action": "Read", "path": "a.py"}, {"id": "b", "kind": "plan"}]
    right = [{"id": "x", "type": "read", "target": "a.py"}, {"id": "y", "kind": "plan"}]
    result = align_timelines(left, right)
    assert matches(result) == ["matched", "matched"]
    assert result["rows"][0]["key"] == ["read", "a.py"]
    assert result["rows"][1]["key"] == ["plan", None]
