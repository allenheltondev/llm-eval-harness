"""Filter, share and export comparisons (#126)."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from copy import deepcopy
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from nimbus.agentjobs.trajectory_export import (
    export_html,
    export_json,
    filter_comparison,
    main,
    share_link,
    swap_comparison,
)

BASE_URL = "https://evals.example.com/benchmarks/trajectory-compare"


def comparison() -> dict[str, Any]:
    """A comparison document per the #126 contract shape."""
    return {
        "attempts": [
            {
                "identity": {"attempt_id": "run-1", "task_id": "task-9", "arm": "a"},
                "source": "native_run",
                "events": [
                    {"id": "e1", "type": "read", "path": "src/a.py", "status": "ok"},
                    {
                        "id": "e2",
                        "type": "bash",
                        "target": "pytest -q",
                        "status": "failed",
                        "error": "1 failed",
                    },
                    {"id": "e3", "type": "edit", "path": "./src/a.py", "status": "ok"},
                ],
            },
            {
                "identity": {"attempt_id": "job-1", "task_id": "task-9", "arm": "b"},
                "source": "updraft_job",
                "steps": [
                    {"id": "f1", "type": "read", "path": "src/a.py", "status": "ok"},
                    {"id": "f2", "type": "edit", "path": "src/b.py", "status": "ok"},
                ],
            },
        ],
        "metrics": [
            {
                "metric": "tests_passed",
                "left": 3,
                "right": 5,
                "delta": 2,
                "delta_percent": (5 - 3) / 3 * 100,
                "unit": "count",
                "supporting_event_ids": {"left": ["e1", "e2"], "right": ["f1", "f2"]},
            },
            {
                "metric": "outcome",
                "left": "succeeded",
                "right": "failed",
                "delta": None,
                "delta_percent": None,
                "supporting_event_ids": {"left": ["e3"], "right": ["f2"]},
            },
        ],
        "flags": [
            {"code": "different_tasks", "severity": "info", "message": "Same task."}
        ],
    }


# --------------------------------------------------------------------------- #
# filter_comparison
# --------------------------------------------------------------------------- #


def test_filter_by_action_type_keeps_matching_events_only():
    result = filter_comparison(comparison(), action_types=["read"])
    left, right = result["attempts"]
    assert [e["id"] for e in left["events"]] == ["e1"]
    assert [e["id"] for e in right["steps"]] == ["f1"]


def test_filter_action_type_matches_raw_type_and_metrics_category():
    # "bash" is the raw type; #124 categorizes it as "test" (pytest target).
    assert [
        e["id"] for e in filter_comparison(comparison(), action_types=["test"])["attempts"][0][
            "events"
        ]
    ] == ["e2"]
    assert [
        e["id"] for e in filter_comparison(comparison(), action_types=["bash"])["attempts"][0][
            "events"
        ]
    ] == ["e2"]
    # A bare string is accepted as a single type.
    assert filter_comparison(comparison(), action_types="edit")["attempts"][0][
        "events"
    ] == [{"id": "e3", "type": "edit", "path": "./src/a.py", "status": "ok"}]


def test_filter_by_file_normalizes_paths():
    result = filter_comparison(comparison(), file="src/a.py")
    # "./src/a.py" normalizes to "src/a.py" and matches exactly.
    assert [e["id"] for e in result["attempts"][0]["events"]] == ["e1", "e3"]
    assert [e["id"] for e in result["attempts"][1]["steps"]] == ["f1"]
    # No substring matching: "src/a" matches nothing.
    assert filter_comparison(comparison(), file="src/a")["counts"]["left"][
        "filtered"
    ] == 0


def test_filter_errors_only():
    result = filter_comparison(comparison(), errors_only=True)
    assert [e["id"] for e in result["attempts"][0]["events"]] == ["e2"]
    assert result["attempts"][1]["steps"] == []


def test_filter_combines_criteria_with_and():
    result = filter_comparison(comparison(), action_types=["read", "bash"], errors_only=True)
    assert [e["id"] for e in result["attempts"][0]["events"]] == ["e2"]
    # f1 matches the type but not the file; f2 matches both.
    result = filter_comparison(comparison(), action_types=["read", "edit"], file="src/b.py")
    assert result["attempts"][0]["events"] == []
    assert [e["id"] for e in result["attempts"][1]["steps"]] == ["f2"]


def test_filter_reports_filtered_counts_beside_totals():
    result = filter_comparison(comparison(), action_types=["read"])
    assert result["counts"] == {
        "left": {"filtered": 1, "total": 3},
        "right": {"filtered": 1, "total": 2},
    }
    assert result["filters"] == {
        "action_types": ["read"],
        "file": None,
        "errors_only": False,
    }


def test_filter_prunes_supporting_ids_to_surviving_events():
    result = filter_comparison(comparison(), action_types=["read"])
    row = result["metrics"][0]
    assert row["supporting_event_ids"] == {"left": ["e1"], "right": ["f1"]}
    assert row["supporting_counts"] == {
        "left": {"filtered": 1, "total": 2},
        "right": {"filtered": 1, "total": 2},
    }
    # Metric values themselves are not recomputed by filtering.
    assert (row["left"], row["right"], row["delta"]) == (3, 5, 2)


def test_filter_with_no_criteria_resets_to_full():
    original = comparison()
    result = filter_comparison(original)
    assert result["attempts"] == original["attempts"]
    assert result["counts"] == {
        "left": {"filtered": 3, "total": 3},
        "right": {"filtered": 2, "total": 2},
    }
    assert result["filters"] == {
        "action_types": None,
        "file": None,
        "errors_only": False,
    }
    assert result["metrics"][0]["supporting_event_ids"] == {
        "left": ["e1", "e2"],
        "right": ["f1", "f2"],
    }
    assert result["metrics"][0]["supporting_counts"] == {
        "left": {"filtered": 2, "total": 2},
        "right": {"filtered": 2, "total": 2},
    }
    # Reset means "no criteria": the input document comes back whole (the
    # engine cannot restore events a previous call already removed; the UI
    # resets by re-applying the engine to the original comparison).
    filtered = filter_comparison(original, errors_only=True)
    reset = filter_comparison(filtered)
    assert reset["attempts"] == filtered["attempts"]
    assert reset["counts"] == {
        "left": {"filtered": 1, "total": 1},
        "right": {"filtered": 0, "total": 0},
    }


def test_filter_keeps_ids_whole_when_a_lane_has_no_event_list():
    doc = comparison()
    del doc["attempts"][1]["steps"]
    result = filter_comparison(doc, errors_only=True)
    assert result["metrics"][0]["supporting_event_ids"]["right"] == ["f1", "f2"]
    assert result["counts"]["right"] == {"filtered": 0, "total": 0}


def test_filter_does_not_mutate_input():
    original = comparison()
    snapshot = deepcopy(original)
    filter_comparison(original, action_types=["read"], file="src/a.py", errors_only=True)
    assert original == snapshot


def test_filter_category_matches_command_and_unknown_types():
    doc = comparison()
    doc["attempts"][0]["events"] = [
        {"id": "e7", "type": "bash", "status": "ok"},
        {"id": "e8", "type": "weird", "status": "ok"},
        {"id": "e9", "status": "ok"},
    ]
    # "bash" with no test target is categorized as "command".
    result = filter_comparison(doc, action_types=["command"])
    assert [e["id"] for e in result["attempts"][0]["events"]] == ["e7"]
    # An unknown type matches only itself; a typeless event matches nothing.
    result = filter_comparison(doc, action_types=["weird"])
    assert [e["id"] for e in result["attempts"][0]["events"]] == ["e8"]
    assert filter_comparison(doc, action_types=["read"])["attempts"][0]["events"] == []


def test_filter_matches_paths_recorded_under_input():
    doc = comparison()
    doc["attempts"][0]["events"] = [
        {"id": "e1", "type": "read", "input": {"path": "./src/deep.py"}, "status": "ok"},
        {"id": "e2", "type": "read", "path": "src/other.py", "status": "ok"},
    ]
    result = filter_comparison(doc, file="src/deep.py")
    assert [e["id"] for e in result["attempts"][0]["events"]] == ["e1"]


def test_filter_handles_malformed_documents_defensively():
    doc = {
        "attempts": [
            {
                "events": [
                    {"id": "e1", "type": "read", "status": "ok"},
                    "junk",
                    {"type": "read", "status": "ok"},
                ]
            },
            "not-an-attempt",
        ],
        "metrics": [
            "junk",
            {"metric": "m", "supporting_event_ids": "junk"},
            {"metric": "m2", "supporting_event_ids": {"left": "junk"}},
            {
                "metric": "m3",
                "supporting_event_ids": {"left": ["e1", "ghost"], "right": ["x"]},
            },
        ],
    }
    # A reset keeps every event; non-mapping events and id-less events carry no id.
    reset = filter_comparison(doc)
    assert reset["counts"] == {
        "left": {"filtered": 3, "total": 3},
        "right": {"filtered": 0, "total": 0},
    }
    assert reset["metrics"][3]["supporting_event_ids"] == {
        "left": ["e1", "ghost"],
        "right": ["x"],
    }
    assert reset["metrics"][3]["supporting_counts"] == {
        "left": {"filtered": 2, "total": 2},
        "right": {"filtered": 1, "total": 1},
    }
    # An active filter drops non-mapping events; a lane with no event list
    # keeps its supporting ids whole.
    result = filter_comparison(doc, action_types=["read"])
    assert [e.get("id") for e in result["attempts"][0]["events"]] == ["e1", None]
    assert result["counts"]["left"] == {"filtered": 2, "total": 3}
    assert result["metrics"][3]["supporting_event_ids"] == {"left": ["e1"], "right": ["x"]}
    assert result["metrics"][3]["supporting_counts"] == {
        "left": {"filtered": 1, "total": 2},
        "right": {"filtered": 1, "total": 1},
    }
    # A non-string, non-list action_types value is not a filter at all.
    odd = filter_comparison(doc, action_types=42)
    assert odd["counts"]["left"] == {"filtered": 3, "total": 3}
    assert odd["filters"]["action_types"] is None


# --------------------------------------------------------------------------- #
# swap_comparison
# --------------------------------------------------------------------------- #


def test_swap_exchanges_attempts_and_metric_sides():
    result = swap_comparison(comparison())
    assert [a["identity"]["attempt_id"] for a in result["attempts"]] == ["job-1", "run-1"]
    row = result["metrics"][0]
    assert (row["left"], row["right"]) == (5, 3)
    assert row["supporting_event_ids"] == {"left": ["f1", "f2"], "right": ["e1", "e2"]}


def test_swap_recomputes_delta_against_new_baseline():
    result = swap_comparison(comparison())
    row = result["metrics"][0]
    assert row["delta"] == -2
    assert row["delta_percent"] == pytest.approx(-40.0)
    # Non-numeric rows get no delta.
    assert result["metrics"][1]["delta"] is None
    assert result["metrics"][1]["delta_percent"] is None
    # Swapping twice restores the original comparison.
    assert swap_comparison(result) == comparison()


def test_swap_delta_percent_is_none_on_zero_baseline():
    doc = comparison()
    # After the swap the old right (0) becomes the new left baseline.
    doc["metrics"][0]["left"] = 4
    doc["metrics"][0]["right"] = 0
    row = swap_comparison(doc)["metrics"][0]
    assert (row["left"], row["right"]) == (0, 4)
    assert row["delta"] == 4
    assert row["delta_percent"] is None


def test_swap_exchanges_counts_and_side_keyed_fields():
    doc = filter_comparison(comparison(), action_types=["read"])
    doc["metrics"][0]["source"] = {"left": "native", "right": "updraft"}
    doc["metrics"][0]["coverage"] = {"left": 1.0, "right": 0.5}
    result = swap_comparison(doc)
    assert result["counts"] == {
        "left": {"filtered": 1, "total": 2},
        "right": {"filtered": 1, "total": 3},
    }
    row = result["metrics"][0]
    assert row["source"] == {"left": "updraft", "right": "native"}
    assert row["coverage"] == {"left": 0.5, "right": 1.0}
    assert row["supporting_counts"] == {
        "left": {"filtered": 1, "total": 2},
        "right": {"filtered": 1, "total": 2},
    }


def test_swap_does_not_mutate_input():
    original = comparison()
    snapshot = deepcopy(original)
    swap_comparison(original)
    assert original == snapshot


def test_swap_handles_malformed_rows_and_plain_fields():
    doc = comparison()
    doc["metrics"] = [
        "junk",
        {
            "metric": "m",
            "left": 1,
            "right": 3,
            "source": "native_run",
            "coverage": {"lines": 12},
        },
    ]
    result = swap_comparison(doc)
    assert result["metrics"][0] == "junk"
    row = result["metrics"][1]
    assert (row["left"], row["right"]) == (3, 1)
    assert row["delta"] == -2
    # Fields that are not side-keyed pass through untouched.
    assert row["source"] == "native_run"
    assert row["coverage"] == {"lines": 12}


# --------------------------------------------------------------------------- #
# share_link
# --------------------------------------------------------------------------- #


def test_share_link_carries_only_stored_ids_and_sources():
    result = share_link(BASE_URL, comparison())
    assert result["ok"] is True
    assert result["requires_reattachment"] is False
    assert result["errors"] == []
    url = result["url"]
    assert url.startswith(BASE_URL + "?")
    query = parse_qs(urlparse(url).query)
    assert query == {
        "left_id": ["run-1"],
        "right_id": ["job-1"],
        "left_source": ["native_run"],
        "right_source": ["updraft_job"],
    }


def test_share_link_with_existing_query_appends():
    result = share_link(BASE_URL + "?benchmark_id=b1", comparison())
    assert result["url"].startswith(BASE_URL + "?benchmark_id=b1&")


def test_share_link_flags_reattachment_without_leaking_attachment():
    doc = comparison()
    doc["attempts"][0]["attachment"] = {
        "name": "trace-run-1.json",
        "content": "local secret content",
        "side": "left",
    }
    result = share_link(BASE_URL, doc)
    assert result["ok"] is True
    assert result["requires_reattachment"] is True
    assert "trace-run-1.json" not in result["url"]
    assert "local secret content" not in result["url"]
    assert "attachment" not in result["url"]


def test_share_link_refuses_restricted_sides_without_leaking_identity():
    for marker in ({"accessible": False}, {"accessible": "restricted"}, {"restricted": True}):
        doc = comparison()
        doc["attempts"][1].update(marker)
        result = share_link(BASE_URL, doc)
        assert result["ok"] is False
        assert result["url"] is None
        assert [e["code"] for e in result["errors"]] == ["trajectory_restricted"]
        assert "right" in result["errors"][0]["message"]
        # No identity or secret leaks into the refusal.
        assert "job-1" not in json.dumps(result)
        assert "updraft_job" not in json.dumps(result)


def test_share_link_refuses_missing_id():
    doc = comparison()
    del doc["attempts"][0]["identity"]
    result = share_link(BASE_URL, doc)
    assert result["ok"] is False
    assert result["url"] is None
    assert [e["code"] for e in result["errors"]] == ["trajectory_id_required"]


def test_share_link_reads_top_level_stored_refs():
    doc = {
        "left_id": "run-1",
        "right_id": "job-1",
        "left_source": "native_run",
        "right_source": "updraft_job",
        "attempts": [],
    }
    result = share_link(BASE_URL, doc)
    assert result["ok"] is True
    assert parse_qs(urlparse(result["url"]).query)["left_id"] == ["run-1"]


def test_share_link_refuses_missing_source():
    doc = comparison()
    for attempt in doc["attempts"]:
        del attempt["source"]
    result = share_link(BASE_URL, doc)
    assert result["ok"] is False
    assert result["url"] is None
    assert [e["code"] for e in result["errors"]] == [
        "trajectory_source_required",
        "trajectory_source_required",
    ]
    assert "left" in result["errors"][0]["message"]
    assert "right" in result["errors"][1]["message"]
    # The refusal names the side and nothing else.
    assert "run-1" not in json.dumps(result)
    assert "job-1" not in json.dumps(result)


# --------------------------------------------------------------------------- #
# export_json
# --------------------------------------------------------------------------- #


def test_export_json_drops_payload_keys_recursively():
    doc = comparison()
    doc["attempts"][0]["events"][0]["input"] = {"path": "src/a.py", "api_key": "k"}
    doc["attempts"][0]["events"][0]["output"] = "contents"
    doc["attempts"][0]["events"][0]["arguments"] = {"x": 1}
    doc["attempts"][0]["events"][0]["args"] = ["y"]
    doc["attempts"][0]["events"][0]["raw"] = "everything"
    doc["metrics"][0]["detail"] = {"input": {"nested": True}, "keep": 1}
    exported = json.loads(export_json(doc))
    event = exported["attempts"][0]["events"][0]
    for key in ("input", "output", "arguments", "args", "raw"):
        assert key not in event
    assert exported["metrics"][0]["detail"] == {"keep": 1}


def test_export_json_masks_secret_keys_and_patterns():
    doc = comparison()
    doc["attempts"][0]["events"][0]["api_key"] = "sk-abcdefgh12345678"
    doc["attempts"][0]["events"][0]["password"] = "hunter2"
    doc["attempts"][0]["events"][0]["note"] = "Authorization: Bearer token123"
    doc["attempts"][0]["events"][0]["note2"] = "bearer abcdef"
    doc["attempts"][0]["events"][0]["note3"] = "api_key=zzz password: qqq"
    doc["attempts"][0]["events"][0]["note4"] = "key sk-abcdefgh12345678 here"
    exported = json.loads(export_json(doc))
    event = exported["attempts"][0]["events"][0]
    assert event["api_key"] == "[redacted]"
    assert event["password"] == "[redacted]"
    assert "token123" not in json.dumps(exported)
    assert "abcdef" not in json.dumps(exported)
    assert "zzz" not in json.dumps(exported)
    assert "qqq" not in json.dumps(exported)
    assert "sk-abcdefgh12345678" not in json.dumps(exported)
    assert event["note4"] == "key [redacted] here"


def test_export_json_is_deterministic_and_round_trips():
    doc = comparison()
    first = export_json(doc)
    assert first == export_json(doc)
    assert first == json.dumps(json.loads(first), sort_keys=True)
    assert json.loads(first)["attempts"][0]["identity"]["attempt_id"] == "run-1"


def test_export_json_does_not_mutate_input():
    original = comparison()
    original["attempts"][0]["events"][0]["input"] = {"path": "src/a.py"}
    snapshot = deepcopy(original)
    export_json(original)
    assert original == snapshot


# --------------------------------------------------------------------------- #
# export_html
# --------------------------------------------------------------------------- #


def dirty_comparison() -> dict[str, Any]:
    doc = comparison()
    doc["flags"] = [
        {
            "code": "x<script>alert(1)</script>",
            "severity": "info",
            "message": (
                "see https://evil.example/x and http://evil.example "
                '<img src="http://evil.example/a.png"> <script>alert(2)</script>'
            ),
        }
    ]
    doc["attempts"][0]["events"][0]["error"] = "<b>bold</b> & <script>alert(3)</script>"
    doc["attempts"][0]["identity"]["note"] = 'quoted "text" src=x'
    return doc


def test_export_html_is_standalone_and_offline():
    page = export_html(dirty_comparison())
    lowered = page.lower()
    assert "http://" not in lowered
    assert "https://" not in lowered
    assert "<script" not in lowered
    assert "src=" not in lowered
    assert "<link" not in lowered
    assert "@import" not in lowered
    assert page.startswith("<!DOCTYPE html>")


def test_export_html_escapes_untrusted_text():
    page = export_html(dirty_comparison())
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "<b>bold</b>" not in page
    assert "&lt;b&gt;bold&lt;/b&gt;" in page
    assert "&amp;" in page


def test_export_html_renders_the_comparison():
    page = export_html(comparison())
    assert "Trajectory comparison" in page
    assert "run-1" in page
    assert "job-1" in page
    assert "tests_passed" in page
    assert "native_run" in page
    assert "e1" in page
    assert "Left attempt" in page
    assert "Right attempt" in page


def test_export_html_does_not_mutate_input():
    original = dirty_comparison()
    snapshot = deepcopy(original)
    export_html(original)
    assert original == snapshot


def test_export_html_renders_an_empty_document():
    page = export_html({})
    assert page.startswith("<!DOCTYPE html>")
    assert "No flags." in page
    assert "No events recorded." in page
    assert "No metrics." in page
    lowered = page.lower()
    assert "http://" not in lowered
    assert "https://" not in lowered
    assert "<script" not in lowered
    assert "src=" not in lowered


def test_export_html_renders_counts_outcomes_and_malformed_rows():
    doc = filter_comparison(comparison(), action_types=["read"])
    doc["attempts"][0]["outcome"] = {"result": "passed", "cached": True}
    doc["attempts"][0]["events"].append("junk")
    doc["attempts"][0]["events"].append({"status": "ok"})
    doc["flags"] = [
        "plain flag",
        {"code": "c", "severity": "info", "message": "m"},
    ]
    doc["metrics"].append("junk")
    doc["metrics"].append({"metric": "bool_metric", "left": True, "right": False})
    doc["metrics"].append({"metric": "struct_metric", "left": {"a": 1}, "right": [1, 2]})
    page = export_html(doc)
    # Filtered counts are shown next to each lane.
    assert "Showing 1 of 3 events after filtering." in page
    assert "Showing 1 of 2 events after filtering." in page
    # Outcome rows and boolean/structured cells render as text.
    assert "outcome.result" in page
    assert "outcome.cached" in page
    assert "<td>true</td>" in page
    assert "<td>false</td>" in page
    assert "{&quot;a&quot;: 1}" in page
    assert "[1, 2]" in page
    # Malformed rows render as escaped text rather than crashing.
    assert "junk" in page
    assert "plain flag" in page


# --------------------------------------------------------------------------- #
# Event helper guard clauses
# --------------------------------------------------------------------------- #


def test_event_helpers_reject_non_mapping_events():
    # Guard clauses for malformed events, exercised directly.
    from nimbus.agentjobs import trajectory_export as te

    assert te._event_list("junk") == ([], None)
    assert te._event_id("junk") is None
    assert te._raw_type("junk") == ""
    assert te._category("junk") is None
    assert te._event_paths("junk") == set()
    assert te._failed("junk") is False


# --------------------------------------------------------------------------- #
# CLI parity
# --------------------------------------------------------------------------- #


def run_cli(payload: Any) -> tuple[int, str, str]:
    stdin = io.StringIO(json.dumps(payload) if not isinstance(payload, str) else payload)
    stdout, stderr = io.StringIO(), io.StringIO()
    code = main(stdin, stdout, stderr)
    return code, stdout.getvalue(), stderr.getvalue()


def test_cli_applies_filters_and_swap_with_the_same_engine():
    doc = comparison()
    code, out, err = run_cli(
        {"comparison": doc, "filters": {"action_types": ["read"]}, "swap": True}
    )
    assert code == 0 and err == ""
    expected = swap_comparison(filter_comparison(doc, action_types=["read"]))
    assert out == export_json(expected) + "\n"
    # The written document is the redacted JSON export of the result.
    assert json.loads(out) == json.loads(export_json(expected))


def test_cli_without_filters_or_swap_exports_the_comparison():
    doc = comparison()
    code, out, _ = run_cli({"comparison": doc})
    assert code == 0
    assert out == export_json(doc) + "\n"


def test_cli_rejects_invalid_input():
    code, out, err = run_cli("not json")
    assert code == 2 and out == "" and "not valid JSON" in err
    code, out, err = run_cli({"no_comparison": {}})
    assert code == 2 and out == "" and "comparison" in err
    code, out, err = run_cli({"comparison": [1, 2]})
    assert code == 2 and out == ""


def test_cli_module_invocation_matches_the_engine():
    doc = comparison()
    payload = {"comparison": doc, "filters": {"errors_only": True}}
    completed = subprocess.run(
        [sys.executable, "-m", "nimbus.agentjobs.trajectory_export"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    expected = filter_comparison(doc, errors_only=True)
    assert completed.stdout == export_json(expected) + "\n"
