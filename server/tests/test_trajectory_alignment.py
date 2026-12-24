"""Timeline alignment of two attempts (#125)."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest

from nimbus.agentjobs.trajectory_alignment import align_timelines


def event(
    event_id: str,
    type_: str | None = "read",
    target: str | None = "a.py",
    **extra: Any,
) -> dict[str, Any]:
    out: dict[str, Any] = {"id": event_id}
    if type_ is not None:
        out["type"] = type_
    if target is not None:
        out["target"] = target
    out.update(extra)
    return out


def matches(result: dict[str, Any]) -> list[str]:
    return [row["match"] for row in result["rows"]]


def test_identical_lanes_match_without_divergence() -> None:
    left = [event("l1"), event("l2", "edit", "b.py")]
    right = [event("r1"), event("r2", "edit", "b.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["matched", "matched"]
    assert result["first_divergence_index"] is None
    assert result["jumps"]["first_divergence"] is None
    assert result["lanes"] == {
        "left": {"total": 2, "matched": 2},
        "right": {"total": 2, "matched": 2},
    }
    assert result["summary_only"] is False
    assert result["bounded"] == {
        "truncated": False,
        "limit": 500,
        "left_total": 2,
        "right_total": 2,
    }
    # Unique keys are not ambiguous.
    assert [row["ambiguous"] for row in result["rows"]] == [False, False]
    assert result["rows"][0]["key"] == ["read", "a.py"]
    assert result["rows"][0]["left"]["id"] == "l1"
    assert result["rows"][0]["right"]["id"] == "r1"


def test_inserted_step_on_the_left_is_preserved() -> None:
    left = [event("l1"), event("l2", "command", "make"), event("l3", "edit", "b.py")]
    right = [event("r1"), event("r2", "edit", "b.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["matched", "left_only", "matched"]
    assert result["first_divergence_index"] == 1
    assert result["jumps"]["first_divergence"] == 1
    inserted = result["rows"][1]
    assert inserted["left"]["id"] == "l2"
    assert inserted["right"] is None
    assert inserted["ambiguous"] is False
    assert "No right-lane event" in inserted["explanation"]
    # Original order is preserved in both lanes.
    assert [row["left"]["id"] for row in result["rows"] if row["left"]] == ["l1", "l2", "l3"]
    assert [row["right"]["id"] for row in result["rows"] if row["right"]] == ["r1", "r2"]


def test_inserted_step_on_the_right_is_preserved() -> None:
    left = [event("l1"), event("l2", "edit", "b.py")]
    right = [event("r1"), event("r2", "command", "make"), event("r3", "edit", "b.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["matched", "right_only", "matched"]
    assert result["first_divergence_index"] == 1
    assert result["rows"][1]["right"]["id"] == "r2"
    assert result["rows"][1]["left"] is None


def test_repeated_calls_pair_in_occurrence_order_and_are_ambiguous() -> None:
    left = [event("l1"), event("l2"), event("l3", "edit", "b.py")]
    right = [event("r1"), event("r2"), event("r3", "edit", "b.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["matched", "matched", "matched"]
    # The repeated key is ambiguous on both matched rows, with an explanation.
    assert [row["ambiguous"] for row in result["rows"]] == [True, True, False]
    assert "occurs 2 on the left lane, 2 on the right lane" in result["rows"][0]["explanation"]
    assert "occurrence" in result["rows"][0]["explanation"]
    # Occurrence order: first left with first right, second with second.
    assert result["rows"][0]["left"]["id"] == "l1"
    assert result["rows"][0]["right"]["id"] == "r1"
    assert result["rows"][1]["left"]["id"] == "l2"
    assert result["rows"][1]["right"]["id"] == "r2"
    assert result["first_divergence_index"] is None


def test_extra_repetition_on_one_side_is_left_unmatched() -> None:
    left = [event("l1"), event("l2"), event("l3")]
    right = [event("r1"), event("r2")]
    result = align_timelines(left, right)
    assert matches(result) == ["matched", "matched", "left_only"]
    assert result["first_divergence_index"] == 2
    extra = result["rows"][2]
    assert extra["left"]["id"] == "l3"
    # The key is matched elsewhere and repeated, so the row is ambiguous too.
    assert extra["ambiguous"] is True
    assert "already paired" in extra["explanation"]


def test_same_target_with_a_different_type_does_not_match() -> None:
    left = [event("l1", "read", "a.py")]
    right = [event("r1", "edit", "a.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["left_only", "right_only"]
    assert result["first_divergence_index"] == 0


def test_path_normalization_follows_metrics() -> None:
    left = [event("l1", "read", "src/./a.py"), event("l2", "read", "src\\b.py")]
    right = [event("r1", "read", "src/a.py"), event("r2", "read", "src/b.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["matched", "matched"]
    assert result["rows"][0]["key"] == ["read", "src/a.py"]
    assert result["rows"][1]["key"] == ["read", "src/b.py"]
    # Case is preserved by the #124 normalization, so case differs -> no match.
    different = align_timelines([event("l1", "read", "A.py")], [event("r1", "read", "a.py")])
    assert matches(different) == ["left_only", "right_only"]


def test_type_is_case_folded() -> None:
    result = align_timelines([event("l1", "Read", "a.py")], [event("r1", "read", "a.py")])
    assert matches(result) == ["matched"]
    assert result["rows"][0]["key"] == ["read", "a.py"]


def test_parallel_same_timestamp_events_keep_recorded_order() -> None:
    stamp = "2026-01-01T00:00:00Z"
    left = [
        event("l1", "read", "a.py", timestamp=stamp),
        event("l2", "edit", "b.py", timestamp=stamp),
        event("l3", "command", "make", timestamp=stamp),
    ]
    right = [
        event("r1", "read", "a.py", timestamp=stamp),
        event("r2", "edit", "b.py", timestamp=stamp),
        event("r3", "command", "make", timestamp=stamp),
    ]
    result = align_timelines(left, right)
    assert matches(result) == ["matched", "matched", "matched"]
    assert [row["left"]["id"] for row in result["rows"]] == ["l1", "l2", "l3"]
    assert [row["right"]["id"] for row in result["rows"]] == ["r1", "r2", "r3"]


def test_crossed_orders_preserve_both_lanes() -> None:
    # The same keys recorded in different orders: pairs would cross.
    left = [event("l1", "read", "a.py"), event("l2", "edit", "b.py")]
    right = [event("r1", "edit", "b.py"), event("r2", "read", "a.py")]
    result = align_timelines(left, right)
    # Both lanes keep their original order; no row re-sorts anything.
    assert [row["left"]["id"] for row in result["rows"] if row["left"]] == ["l1", "l2"]
    assert [row["right"]["id"] for row in result["rows"] if row["right"]] == ["r1", "r2"]
    assert result["first_divergence_index"] == 0
    assert any(row["match"] != "matched" for row in result["rows"])


def test_one_empty_lane_is_all_unmatched_with_divergence_zero() -> None:
    result = align_timelines([], [event("r1"), event("r2", "edit", "b.py")])
    assert matches(result) == ["right_only", "right_only"]
    assert result["first_divergence_index"] == 0
    assert result["lanes"]["left"] == {"total": 0, "matched": 0}
    assert result["lanes"]["right"] == {"total": 2, "matched": 0}
    assert "One lane is empty" in result["explanation"]

    other = align_timelines([event("l1")], None)
    assert matches(other) == ["left_only"]
    assert other["first_divergence_index"] == 0


def test_both_empty_lanes_have_no_rows_and_no_divergence() -> None:
    result = align_timelines([], [])
    assert result["rows"] == []
    assert result["first_divergence_index"] is None
    assert result["jumps"] == {"first_divergence": None, "failures": [], "retries": []}
    assert result["lanes"] == {
        "left": {"total": 0, "matched": 0},
        "right": {"total": 0, "matched": 0},
    }
    assert "Both lanes are empty" in result["explanation"]


def test_long_traces_are_truncated_per_lane_with_true_totals() -> None:
    left = [event(f"l{i}", "read", f"f{i}.py") for i in range(5)]
    right = [event(f"r{i}", "read", f"f{i}.py") for i in range(7)]
    result = align_timelines(left, right, max_events=3)
    assert result["bounded"] == {
        "truncated": True,
        "limit": 3,
        "left_total": 5,
        "right_total": 7,
    }
    # Only the first three events of each lane are aligned.
    assert result["lanes"]["left"]["total"] == 3
    assert result["lanes"]["right"]["total"] == 3
    assert [row["left"]["id"] for row in result["rows"] if row["left"]] == ["l0", "l1", "l2"]
    assert [row["right"]["id"] for row in result["rows"] if row["right"]] == ["r0", "r1", "r2"]
    assert matches(result) == ["matched", "matched", "matched"]
    assert "truncated" in result["explanation"]

    unbounded = align_timelines(left, right, max_events=None)
    assert unbounded["bounded"]["truncated"] is False
    assert unbounded["bounded"]["limit"] is None
    assert len(unbounded["rows"]) == 7


def test_summary_only_attempts_align_steps_by_kind() -> None:
    left = {
        "evidence_level": "step_summary",
        "steps": [
            {"kind": "plan", "run_id": "s1"},
            {"kind": "implement", "run_id": "s2"},
            {"kind": "review", "run_id": "s3"},
        ],
    }
    right = {
        "evidence_level": "step_summary",
        "steps": [
            {"kind": "plan", "run_id": "t1"},
            {"kind": "implement", "run_id": "t2"},
            {"kind": "review", "run_id": "t3"},
        ],
    }
    result = align_timelines(left, right)
    assert result["summary_only"] is True
    assert matches(result) == ["matched", "matched", "matched"]
    assert result["rows"][0]["key"] == ["plan", None]
    assert result["first_divergence_index"] is None
    assert "no action sequence is inferred from counts" in result["explanation"]


def test_summary_only_with_divergent_kinds() -> None:
    left = {
        "evidence_level": "step_summary",
        "steps": [{"kind": "plan"}, {"kind": "implement"}, {"kind": "review"}],
    }
    right = {
        "evidence_level": "aggregate",
        "steps": [{"kind": "plan"}, {"kind": "review"}],
    }
    result = align_timelines(left, right)
    assert result["summary_only"] is True
    assert matches(result) == ["matched", "left_only", "matched"]
    assert result["first_divergence_index"] == 1


def test_attempt_dict_with_detailed_events_uses_type_and_target() -> None:
    left = {
        "evidence_level": "detailed",
        "steps": [
            {"kind": "tool_call", "name": "read_file", "input": {"path": "a.py"}},
            {"kind": "tool_call", "name": "edit", "input": {"path": "a.py"}},
        ],
    }
    right = {
        "evidence_level": "detailed",
        "events": [
            {"id": "r1", "type": "read_file", "path": "a.py"},
            {"id": "r2", "type": "edit", "path": "a.py"},
        ],
    }
    result = align_timelines(left, right)
    # The native step keys by its tool name, not by the constant kind.
    assert matches(result) == ["matched", "matched"]
    assert result["rows"][0]["key"] == ["read_file", "a.py"]
    assert result["summary_only"] is False


def test_failures_and_retries_are_listed_as_row_indices() -> None:
    left = [
        event("l1", "read", "a.py", status="failed"),
        event("l2", "read", "a.py", status="success"),
        event("l3", "edit", "b.py", error="boom"),
        event("l4", "command", "make", status="retry"),
    ]
    right = [
        event("r1", "read", "a.py", status="success"),
        event("r2", "edit", "b.py", status="success"),
    ]
    result = align_timelines(left, right)
    # Rows: matched(l1,r1), left_only(l2), matched(l3,r2)... let us just check
    # the jumps against the rows themselves.
    failure_rows = [
        index
        for index, row in enumerate(result["rows"])
        if (row["left"] or {}).get("status") == "failed"
        or (row["left"] or {}).get("error")
        or (row["right"] or {}).get("status") == "failed"
    ]
    assert result["jumps"]["failures"] == failure_rows
    assert 0 in result["jumps"]["failures"]  # l1 failed
    # l2 succeeds after l1 failed with the same key on the left lane: a retry.
    retry_row = next(
        index for index, row in enumerate(result["rows"]) if (row["left"] or {}).get("id") == "l2"
    )
    assert retry_row in result["jumps"]["retries"]
    # l4 has an explicit retry status.
    retry_status_row = next(
        index for index, row in enumerate(result["rows"]) if (row["left"] or {}).get("id") == "l4"
    )
    assert retry_status_row in result["jumps"]["retries"]
    # l3 failed with an error; no later success of the same key, so not a retry.
    error_row = next(
        index for index, row in enumerate(result["rows"]) if (row["left"] or {}).get("id") == "l3"
    )
    assert error_row in result["jumps"]["failures"]
    assert error_row not in result["jumps"]["retries"]


def test_retry_on_the_right_lane_is_detected_per_lane() -> None:
    left = [event("l1", "read", "a.py", status="success")]
    right = [
        event("r1", "read", "a.py", status="error"),
        event("r2", "read", "a.py", status="success"),
    ]
    result = align_timelines(left, right)
    assert result["jumps"]["failures"] == [0]
    retry_row = next(
        index for index, row in enumerate(result["rows"]) if (row["right"] or {}).get("id") == "r2"
    )
    assert result["jumps"]["retries"] == [retry_row]


def test_inputs_are_not_mutated() -> None:
    left = [event("l1"), event("l2", "edit", "b.py", status="failed")]
    right = {"evidence_level": "step_summary", "steps": [{"kind": "plan", "run_id": "s1"}]}
    left_before, right_before = deepcopy(left), deepcopy(right)
    align_timelines(left, right)
    assert left == left_before
    assert right == right_before


def test_non_mapping_side_is_refused() -> None:
    with pytest.raises(TypeError):
        align_timelines("not-a-lane", [])


def test_action_and_kind_fields_key_the_event() -> None:
    left = [{"id": "l1", "action": "read", "path": "a.py"}]
    right = [{"id": "r1", "kind": "read", "target": "a.py"}]
    result = align_timelines(left, right)
    assert matches(result) == ["matched"]
    assert result["rows"][0]["key"] == ["read", "a.py"]
