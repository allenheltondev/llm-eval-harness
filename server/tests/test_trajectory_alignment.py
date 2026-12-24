"""Tests for nimbus.agentjobs.trajectory_alignment (#125).

Self-contained on purpose: the shared tests/conftest.py builds the FastAPI
app, which this module does not need.
"""

from __future__ import annotations

import copy

from nimbus.agentjobs.trajectory_alignment import align_timelines


def event(event_id, type_=None, target=None, **extra):
    item = {"id": event_id}
    if type_ is not None:
        item["type"] = type_
    if target is not None:
        item["target"] = target
    item.update(extra)
    return item


def matches(result):
    return [row["match"] for row in result["rows"]]


def test_identical_timelines_fully_match():
    left = [event("1", "read", "a.py"), event("2", "edit", "a.py")]
    right = [event("3", "read", "a.py"), event("4", "edit", "a.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["matched", "matched"]
    assert result["first_divergence_index"] is None
    assert result["jumps"]["first_divergence"] is None
    assert result["rows"][0]["left"] is left[0]
    assert result["rows"][0]["right"] is right[0]
    assert result["lanes"] == {
        "left": {"total": 2, "matched": 2},
        "right": {"total": 2, "matched": 2},
    }
    assert result["bounded"] == {
        "truncated": False,
        "limit": 500,
        "left_total": 2,
        "right_total": 2,
    }
    assert result["summary_only"] is False


def test_inserted_step_on_left_is_preserved():
    left = [event("1", "read", "a.py"), event("2", "edit", "b.py"), event("3", "test", "a.py")]
    right = [event("4", "read", "a.py"), event("5", "test", "a.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["matched", "left_only", "matched"]
    inserted = result["rows"][1]
    assert inserted["left"] is left[1]
    assert inserted["right"] is None
    assert inserted["key"] == ["edit", "b.py"]
    assert result["first_divergence_index"] == 1
    # Original order preserved in both lanes.
    assert [row["left"]["id"] for row in result["rows"] if row["left"]] == ["1", "2", "3"]
    assert [row["right"]["id"] for row in result["rows"] if row["right"]] == ["4", "5"]


def test_inserted_step_on_right_is_preserved():
    left = [event("1", "read", "a.py"), event("2", "test", "a.py")]
    right = [event("3", "read", "a.py"), event("4", "edit", "b.py"), event("5", "test", "a.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["matched", "right_only", "matched"]
    assert result["rows"][1]["right"] is right[1]
    assert result["rows"][1]["left"] is None


def test_repeated_calls_match_in_occurrence_order_and_are_ambiguous():
    left = [event("1", "read", "a.py"), event("2", "read", "a.py")]
    right = [event("3", "read", "a.py"), event("4", "read", "a.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["matched", "matched"]
    # k-th left occurrence pairs with k-th right occurrence.
    assert result["rows"][0]["left"] is left[0]
    assert result["rows"][0]["right"] is right[0]
    assert result["rows"][1]["left"] is left[1]
    assert result["rows"][1]["right"] is right[1]
    assert all(row["ambiguous"] for row in result["rows"])
    assert all("Ambiguous" in row["explanation"] for row in result["rows"])
    assert "ambiguous" in result["explanation"]


def test_repeated_calls_with_unequal_counts_leave_extras_unmatched():
    left = [event("1", "read", "a.py"), event("2", "read", "a.py"), event("3", "read", "a.py")]
    right = [event("4", "read", "a.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["matched", "left_only", "left_only"]
    assert result["rows"][0]["ambiguous"] is True  # key occurs 3 vs 1 times
    assert result["first_divergence_index"] == 1


def test_unique_match_is_not_ambiguous():
    left = [event("1", "read", "a.py"), event("2", "edit", "a.py")]
    right = [event("3", "read", "a.py"), event("4", "edit", "a.py")]
    result = align_timelines(left, right)
    assert all(row["ambiguous"] is False for row in result["rows"])


def test_parallel_same_timestamp_events_keep_recorded_order():
    left = [
        event("1", "read", "a.py", timestamp="2024-01-01T00:00:00Z"),
        event("2", "read", "b.py", timestamp="2024-01-01T00:00:00Z"),
    ]
    right = [
        event("3", "read", "a.py", timestamp="2024-01-01T00:00:00Z"),
        event("4", "read", "b.py", timestamp="2024-01-01T00:00:00Z"),
    ]
    result = align_timelines(left, right)
    # Same-timestamp (parallel) events are never re-sorted: recorded order holds.
    assert matches(result) == ["matched", "matched"]
    assert [row["left"]["id"] for row in result["rows"]] == ["1", "2"]
    assert [row["right"]["id"] for row in result["rows"]] == ["3", "4"]


def test_unsorted_timestamps_do_not_reorder_lanes():
    left = [
        event("1", "read", "a.py", timestamp="2024-01-02T00:00:00Z"),
        event("2", "edit", "a.py", timestamp="2024-01-01T00:00:00Z"),
    ]
    right = [
        event("3", "read", "a.py", timestamp="2024-01-01T00:00:00Z"),
        event("4", "edit", "a.py", timestamp="2024-01-02T00:00:00Z"),
    ]
    result = align_timelines(left, right)
    assert matches(result) == ["matched", "matched"]
    assert [row["left"]["id"] for row in result["rows"]] == ["1", "2"]


def test_one_empty_lane_diverges_at_zero():
    right = [event("1", "read", "a.py")]
    result = align_timelines([], right)
    assert matches(result) == ["right_only"]
    assert result["first_divergence_index"] == 0
    assert result["jumps"]["first_divergence"] == 0
    assert result["lanes"]["left"] == {"total": 0, "matched": 0}
    assert result["lanes"]["right"] == {"total": 1, "matched": 0}

    result = align_timelines(right, [])
    assert matches(result) == ["left_only"]
    assert result["first_divergence_index"] == 0


def test_both_empty_lanes_have_no_divergence():
    result = align_timelines([], [])
    assert result["rows"] == []
    assert result["first_divergence_index"] is None
    assert result["jumps"] == {"first_divergence": None, "failures": [], "retries": []}
    assert result["lanes"] == {
        "left": {"total": 0, "matched": 0},
        "right": {"total": 0, "matched": 0},
    }


def test_long_traces_are_bounded_per_lane():
    left = [event(f"l{i}", "read", f"f{i}.py") for i in range(600)]
    right = [event(f"r{i}", "read", f"f{i}.py") for i in range(700)]
    result = align_timelines(left, right, max_events=500)
    assert result["bounded"] == {
        "truncated": True,
        "limit": 500,
        "left_total": 600,
        "right_total": 700,
    }
    assert len(result["rows"]) == 500
    assert result["lanes"]["left"]["total"] == 500
    assert result["lanes"]["right"]["total"] == 500
    assert result["first_divergence_index"] is None
    assert "bounded" in result["explanation"]


def test_small_max_events_truncates_both_lanes():
    left = [event("1", "read", "a.py"), event("2", "edit", "a.py"), event("3", "test", "a.py")]
    right = [event("4", "read", "a.py"), event("5", "edit", "a.py")]
    result = align_timelines(left, right, max_events=2)
    assert result["bounded"]["truncated"] is True
    assert result["bounded"]["left_total"] == 3
    assert result["bounded"]["right_total"] == 2
    assert len(result["rows"]) == 2
    assert matches(result) == ["matched", "matched"]


def test_summary_only_attempts_align_steps_by_kind():
    left = {
        "evidence_level": "step_summary",
        "steps": [{"kind": "inspect", "detail": "..."}, {"kind": "implement"}],
    }
    right = {
        "evidence_level": "step_summary",
        "steps": [{"kind": "inspect"}, {"kind": "implement"}, {"kind": "verify"}],
    }
    result = align_timelines(left, right)
    assert result["summary_only"] is True
    assert matches(result) == ["matched", "matched", "right_only"]
    assert result["rows"][0]["key"] == ["inspect", None]
    assert "step-level view" in result["explanation"]
    assert "no action sequence is inferred from counts" in result["explanation"]


def test_summary_levels_include_aggregate_and_identity_only():
    for level in ("aggregate", "identity_only", "step_summary"):
        side = {"evidence_level": level, "steps": [{"kind": "inspect"}]}
        result = align_timelines(side, side)
        assert result["summary_only"] is True, level
        assert matches(result) == ["matched"]


def test_detailed_evidence_level_is_not_summary_only():
    side = {"evidence_level": "detailed", "events": [event("1", "read", "a.py")]}
    result = align_timelines(side, side)
    assert result["summary_only"] is False
    assert matches(result) == ["matched"]


def test_path_normalization_matches_dot_slash_and_backslashes():
    left = [event("1", "read", "./src/a.py"), event("2", "edit", "src\\b.py")]
    right = [event("3", "read", "src/a.py"), event("4", "edit", "src/b.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["matched", "matched"]
    assert result["rows"][0]["key"] == ["read", "src/a.py"]
    assert result["rows"][1]["key"] == ["edit", "src/b.py"]


def test_path_case_difference_does_not_match():
    left = [event("1", "read", "Src/A.py")]
    right = [event("2", "read", "src/a.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["left_only", "right_only"]


def test_same_target_different_type_does_not_match():
    left = [event("1", "read", "a.py")]
    right = [event("2", "edit", "a.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["left_only", "right_only"]
    assert result["first_divergence_index"] == 0


def test_type_is_case_folded_and_whitespace_collapsed():
    left = [event("1", "  READ   File ", "a.py")]
    right = [event("2", "read file", "a.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["matched"]
    assert result["rows"][0]["key"] == ["read file", "a.py"]


def test_action_kind_and_path_aliases_are_accepted():
    left = [{"id": "1", "action": "read", "path": "a.py"}]
    right = [{"id": "2", "kind": "read", "target": "a.py"}]
    result = align_timelines(left, right)
    assert matches(result) == ["matched"]
    assert result["rows"][0]["key"] == ["read", "a.py"]


def test_input_path_is_used_as_target():
    left = [{"id": "1", "name": "read_file", "input": {"path": "./a.py"}}]
    right = [{"id": "2", "name": "read_file", "input": {"path": "a.py"}}]
    result = align_timelines(left, right)
    assert matches(result) == ["matched"]
    assert result["rows"][0]["key"] == ["read_file", "a.py"]


def test_events_without_type_never_match():
    left = [{"id": "1", "target": "a.py"}]
    right = [{"id": "2", "target": "a.py"}]
    result = align_timelines(left, right)
    assert matches(result) == ["left_only", "right_only"]
    assert result["rows"][0]["key"] == [None, "a.py"]


def test_non_dict_entries_are_preserved_unmatchable():
    left = ["not-an-event", event("1", "read", "a.py")]
    right = [event("2", "read", "a.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["left_only", "matched"]
    assert result["rows"][0]["left"] == "not-an-event"
    assert result["rows"][0]["key"] == [None, None]


def test_attempt_dict_with_steps_and_events_keys():
    left = {"steps": [event("1", "read", "a.py")]}
    right = {"events": [event("2", "read", "a.py")]}
    result = align_timelines(left, right)
    assert matches(result) == ["matched"]
    assert result["evidence_level"] == {"left": None, "right": None}


def test_attempt_dict_with_nested_trace_events():
    left = {"trace": {"format": "nimbus.trajectory-trace", "events": [event("1", "read", "a.py")]}}
    right = [event("2", "read", "a.py")]
    result = align_timelines(left, right)
    assert matches(result) == ["matched"]


def test_jumps_list_failures_and_retries():
    left = [
        event("1", "read", "a.py", status="failed", error="boom"),
        event("2", "read", "a.py", status="success"),
        event("3", "edit", "b.py", status="retry"),
        event("4", "test", "c.py", status="running"),
    ]
    right = [event("5", "read", "a.py", status="success")]
    result = align_timelines(left, right)
    # Row 0: left failure matched against right success; row 1: left retry of
    # the same key after the failure; row 2: explicit retry status.
    assert result["jumps"]["failures"] == [0]
    assert result["jumps"]["retries"] == [1, 2]
    assert 3 not in result["jumps"]["retries"]  # still running: not a retry


def test_retry_requires_failure_earlier_on_same_lane():
    left = [event("1", "read", "a.py", status="success")]
    right = [
        event("2", "read", "a.py", status="failed"),
        event("3", "read", "a.py", status="success"),
    ]
    result = align_timelines(left, right)
    # Row 0 matches left's success with right's failure; row 1 is right's
    # later success on the same key -- a retry on the right lane only.
    assert matches(result) == ["matched", "right_only"]
    assert result["jumps"]["failures"] == [0]
    assert result["jumps"]["retries"] == [1]
    # Left's success had no earlier failure on its own lane: row 0 is no retry.
    assert 0 not in result["jumps"]["retries"]


def test_failure_detected_via_error_field_without_status():
    left = [event("1", "read", "a.py", error="timeout")]
    right = [event("2", "read", "a.py")]
    result = align_timelines(left, right)
    assert result["jumps"]["failures"] == [0]


def test_inputs_are_not_mutated():
    left = [event("1", "read", "a.py"), event("2", "edit", "b.py", status="failed")]
    right = {"evidence_level": "step_summary", "steps": [{"kind": "inspect"}]}
    left_snapshot = copy.deepcopy(left)
    right_snapshot = copy.deepcopy(right)
    align_timelines(left, right, max_events=1)
    assert left == left_snapshot
    assert right == right_snapshot


def test_crossing_pairs_keep_order_and_explain():
    left = [event("1", "read", "a.py"), event("2", "read", "b.py")]
    right = [event("3", "read", "b.py"), event("4", "read", "a.py")]
    first = align_timelines(left, right)
    second = align_timelines(left, right)
    assert matches(first) == matches(second)  # deterministic
    # Both lanes keep their recorded order (never re-sorted); the crossed A
    # pair stays unmatched with an explanation while the non-crossing B pair
    # still aligns.
    assert matches(first) == ["left_only", "matched", "right_only"]
    assert first["rows"][0]["left"] is left[0]
    assert first["rows"][1]["left"] is left[1]
    assert first["rows"][1]["right"] is right[0]
    assert first["rows"][2]["right"] is right[1]
    assert [row["left"]["id"] for row in first["rows"] if row["left"]] == ["1", "2"]
    assert [row["right"]["id"] for row in first["rows"] if row["right"]] == ["3", "4"]
    assert "cross" in first["rows"][0]["explanation"]
    assert "cross" in first["rows"][2]["explanation"]
    assert first["first_divergence_index"] == 0


def test_every_row_has_contract_fields():
    left = [event("1", "read", "a.py"), event("2", "edit", "b.py")]
    right = [event("3", "read", "a.py")]
    result = align_timelines(left, right)
    for row in result["rows"]:
        assert set(row) >= {"left", "right", "match", "key", "ambiguous", "explanation"}
        assert row["match"] in {"matched", "left_only", "right_only"}
        assert isinstance(row["key"], list) and len(row["key"]) == 2
        assert isinstance(row["explanation"], str) and row["explanation"]
    assert set(result) >= {
        "rows",
        "first_divergence_index",
        "jumps",
        "lanes",
        "summary_only",
        "bounded",
        "explanation",
    }
    assert set(result["jumps"]) == {"first_divergence", "failures", "retries"}
    assert set(result["bounded"]) == {"truncated", "limit", "left_total", "right_total"}
