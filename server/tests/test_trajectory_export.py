"""Filter, share and export a trajectory comparison (#126)."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from copy import deepcopy
from typing import Any

import pytest

from nimbus.agentjobs.trajectory_export import (
    apply_request,
    export_html,
    export_json,
    filter_comparison,
    main,
    share_link,
    swap_comparison,
)


def event(event_id: str, type_: str, **overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {"id": event_id, "type": type_, "status": "success"}
    entry.update(overrides)
    return entry


def comparison(**overrides: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "attempts": [
            {
                "identity": {"attempt_id": "run-1", "task_id": "case-1"},
                "source": "native_run",
                "events": [
                    event("e1", "read", path="src/a.py"),
                    event("e2", "edit", path="src/a.py"),
                    event("e3", "command", target="pytest", status="failed", error="boom"),
                ],
            },
            {
                "identity": {"attempt_id": "prod#job-2", "task_id": "case-1"},
                "source": "updraft_job",
                "events": [
                    event("f1", "read", path="src/b.py"),
                    event("f2", "edit", path="src/b.py"),
                ],
            },
        ],
        "metrics": [
            {
                "metric": "tool_calls",
                "left": 3,
                "right": 2,
                "delta": -1,
                # As the metrics engine computes it: delta / left * 100.
                "delta_percent": (-1 / 3) * 100,
                "supporting_event_ids": {"left": ["e1", "e2", "e3"], "right": ["f1", "f2"]},
                "source": {"left": "detailed steps", "right": "attached trace"},
                "coverage": {"left": "full", "right": "partial"},
            },
            {
                "metric": "cost_usd",
                "left": 0.5,
                "right": 0.25,
                "delta": -0.25,
                "delta_percent": -50.0,
            },
        ],
        "flags": [{"code": "unverifiable_task", "severity": "unverifiable", "message": "..."}],
    }
    document.update(overrides)
    return document


def events_of(document: dict[str, Any], index: int) -> list[dict[str, Any]]:
    return document["attempts"][index]["events"]


# --------------------------------------------------------------------------- #
# filter_comparison
# --------------------------------------------------------------------------- #


def test_filter_by_action_type_keeps_matching_events_on_both_lanes():
    result = filter_comparison(comparison(), action_types=["read"])
    assert [e["id"] for e in events_of(result, 0)] == ["e1"]
    assert [e["id"] for e in events_of(result, 1)] == ["f1"]
    assert result["counts"] == {
        "left": {"filtered": 1, "total": 3},
        "right": {"filtered": 1, "total": 2},
    }


def test_filter_classifies_raw_tool_names_like_the_metrics_engine():
    document = comparison()
    document["attempts"][0]["events"] = [event("e1", "read_file", path="a.py")]
    result = filter_comparison(document, action_types=["read"])
    assert [e["id"] for e in events_of(result, 0)] == ["e1"]


def test_filter_by_file_matches_normalized_path_and_basename():
    result = filter_comparison(comparison(), file="a.py")
    assert [e["id"] for e in events_of(result, 0)] == ["e1", "e2"]
    assert events_of(result, 1) == []
    by_full_path = filter_comparison(comparison(), file="src/b.py")
    assert [e["id"] for e in events_of(by_full_path, 1)] == ["f1", "f2"]


def test_filter_errors_only_keeps_failed_events():
    result = filter_comparison(comparison(), errors_only=True)
    assert [e["id"] for e in events_of(result, 0)] == ["e3"]
    assert events_of(result, 1) == []


def test_filter_combines_criteria_with_and():
    result = filter_comparison(comparison(), action_types=["command"], errors_only=True)
    assert [e["id"] for e in events_of(result, 0)] == ["e3"]
    nothing = filter_comparison(comparison(), action_types=["read"], errors_only=True)
    assert events_of(nothing, 0) == []


def test_filter_keeps_only_surviving_supporting_ids_with_counts():
    result = filter_comparison(comparison(), action_types=["read"])
    row = result["metrics"][0]
    assert row["supporting_event_ids"] == {"left": ["e1"], "right": ["f1"]}
    assert row["supporting_counts"] == {
        "left": {"filtered": 1, "total": 3},
        "right": {"filtered": 1, "total": 2},
    }
    # Metric values themselves are full totals, not recomputed.
    assert row["left"] == 3 and row["right"] == 2


def test_filter_with_no_criteria_is_a_reset_to_full():
    result = filter_comparison(comparison())
    assert [e["id"] for e in events_of(result, 0)] == ["e1", "e2", "e3"]
    assert [e["id"] for e in events_of(result, 1)] == ["f1", "f2"]
    assert result["counts"] == {
        "left": {"filtered": 3, "total": 3},
        "right": {"filtered": 2, "total": 2},
    }
    assert result["metrics"][0]["supporting_event_ids"] == {
        "left": ["e1", "e2", "e3"],
        "right": ["f1", "f2"],
    }
    assert result["metrics"][0]["supporting_counts"] == {
        "left": {"filtered": 3, "total": 3},
        "right": {"filtered": 2, "total": 2},
    }
    assert result["filters"] == {"action_types": None, "file": None, "errors_only": False}


def test_filter_records_the_criteria_it_applied():
    result = filter_comparison(comparison(), action_types=["read"], file="a.py")
    assert result["filters"] == {
        "action_types": ["read"],
        "file": "a.py",
        "errors_only": False,
    }


def test_filter_does_not_mutate_its_input():
    document = comparison()
    snapshot = deepcopy(document)
    filter_comparison(document, action_types=["read"], errors_only=True)
    assert document == snapshot


def test_filter_handles_steps_lists_and_missing_attempts():
    document = comparison()
    document["attempts"][0]["steps"] = document["attempts"][0].pop("events")
    del document["attempts"][1]
    result = filter_comparison(document, action_types=["read"])
    assert [e["id"] for e in result["attempts"][0]["steps"]] == ["e1"]
    assert result["counts"]["right"] == {"filtered": 0, "total": 0}


def test_filter_accepts_a_single_action_type_string():
    result = filter_comparison(comparison(), action_types="read")
    assert [e["id"] for e in events_of(result, 0)] == ["e1"]
    assert [e["id"] for e in events_of(result, 1)] == ["f1"]
    assert result["filters"]["action_types"] == ["read"]


def test_filter_ignores_blank_and_non_string_action_types():
    result = filter_comparison(comparison(), action_types=["", "  ", 42, None, "read"])
    assert [e["id"] for e in events_of(result, 0)] == ["e1"]
    # A non-collection action_types is not a filter at all: a reset.
    reset = filter_comparison(comparison(), action_types=42)
    assert [e["id"] for e in events_of(reset, 0)] == ["e1", "e2", "e3"]
    assert reset["filters"]["action_types"] is None


def test_filter_errors_only_accepts_string_flags():
    result = filter_comparison(comparison(), errors_only="true")
    assert [e["id"] for e in events_of(result, 0)] == ["e3"]
    reset = filter_comparison(comparison(), errors_only="no")
    assert reset["counts"]["left"] == {"filtered": 3, "total": 3}


def test_filter_matches_source_ids_and_paths_inside_input():
    document = comparison()
    document["attempts"][0]["events"] = [
        {"source_id": "s1", "type": "read", "input": {"path": "./src//a.py"}},
        {"id": "s2", "type": "read"},  # no path anywhere
    ]
    document["metrics"] = [
        {
            "metric": "m",
            "left": 2,
            "right": 0,
            "supporting_event_ids": {"left": ["s1", "s2"], "right": []},
        }
    ]
    result = filter_comparison(document, file="a.py")
    assert [e.get("source_id", e.get("id")) for e in events_of(result, 0)] == ["s1"]
    # Supporting ids reference the source_id when an event has no id.
    assert result["metrics"][0]["supporting_event_ids"]["left"] == ["s1"]
    assert result["metrics"][0]["supporting_counts"]["left"] == {"filtered": 1, "total": 2}


def test_filter_skips_malformed_metric_rows():
    document = comparison()
    document["metrics"] = [
        "not-a-row",
        {"metric": "m", "left": 1, "right": 2, "supporting_event_ids": {"left": "not-a-list"}},
        {"metric": "n", "left": 1, "right": 2, "supporting_event_ids": {"left": ["e1"]}},
    ]
    filtered = filter_comparison(document, action_types=["read"])
    assert filtered["metrics"][0] == "not-a-row"
    assert filtered["metrics"][1]["supporting_event_ids"] == {"left": "not-a-list"}
    assert "supporting_counts" not in filtered["metrics"][1]
    assert filtered["metrics"][2]["supporting_event_ids"] == {"left": ["e1"]}
    assert filtered["metrics"][2]["supporting_counts"] == {"left": {"filtered": 1, "total": 1}}


# --------------------------------------------------------------------------- #
# swap_comparison
# --------------------------------------------------------------------------- #


def test_swap_exchanges_attempts_and_metric_sides():
    result = swap_comparison(comparison())
    assert result["attempts"][0]["identity"]["attempt_id"] == "prod#job-2"
    assert result["attempts"][1]["identity"]["attempt_id"] == "run-1"
    row = result["metrics"][0]
    assert (row["left"], row["right"]) == (2, 3)
    assert row["supporting_event_ids"] == {"left": ["f1", "f2"], "right": ["e1", "e2", "e3"]}
    assert row["source"] == {"left": "attached trace", "right": "detailed steps"}
    assert row["coverage"] == {"left": "partial", "right": "full"}


def test_swap_recomputes_delta_against_the_new_baseline():
    result = swap_comparison(comparison())
    row = result["metrics"][0]
    assert row["delta"] == 1  # 3 - 2, the old delta negated
    assert row["delta_percent"] == pytest.approx(50.0)  # 1 / 2, not 1 / 3
    cost = result["metrics"][1]
    assert cost["delta"] == pytest.approx(0.25)
    assert cost["delta_percent"] == pytest.approx(100.0)


def test_swap_gives_no_percent_on_a_zero_baseline():
    document = comparison()
    document["metrics"] = [
        {"metric": "m", "left": 5, "right": 0, "delta": -5, "delta_percent": -100.0}
    ]
    row = swap_comparison(document)["metrics"][0]
    assert (row["left"], row["right"]) == (0, 5)
    assert row["delta"] == 5
    assert row["delta_percent"] is None  # zero baseline: undefined, not infinite

    # The other direction keeps a computable percent.
    document["metrics"] = [
        {"metric": "m", "left": 0, "right": 5, "delta": 5, "delta_percent": None}
    ]
    row = swap_comparison(document)["metrics"][0]
    assert row["delta"] == -5
    assert row["delta_percent"] == pytest.approx(-100.0)


def test_swap_leaves_non_numeric_deltas_unavailable():
    document = comparison()
    document["metrics"] = [{"metric": "outcome", "left": "success", "right": "failure"}]
    row = swap_comparison(document)["metrics"][0]
    assert (row["left"], row["right"]) == ("failure", "success")
    assert row["delta"] is None and row["delta_percent"] is None


def test_swap_exchanges_filtered_counts_and_is_pure():
    document = filter_comparison(comparison(), action_types=["read"])
    snapshot = deepcopy(document)
    result = swap_comparison(document)
    assert document == snapshot
    assert result["counts"] == {
        "left": {"filtered": 1, "total": 2},
        "right": {"filtered": 1, "total": 3},
    }
    assert result["metrics"][0]["supporting_counts"] == {
        "left": {"filtered": 1, "total": 2},
        "right": {"filtered": 1, "total": 3},
    }


def test_swap_twice_restores_the_original():
    document = comparison()
    assert swap_comparison(swap_comparison(document)) == document


def test_swap_skips_malformed_metric_rows():
    document = comparison()
    document["metrics"] = ["not-a-row", {"metric": "m", "left": 1, "right": 2}]
    swapped = swap_comparison(document)
    assert swapped["metrics"][0] == "not-a-row"
    assert (swapped["metrics"][1]["left"], swapped["metrics"][1]["right"]) == (2, 1)
    assert swapped["metrics"][1]["delta"] == -1


# --------------------------------------------------------------------------- #
# share_link
# --------------------------------------------------------------------------- #


def test_share_link_carries_only_stored_ids_and_sources():
    result = share_link("https://stack.example.com/#/compare", comparison())
    assert result["ok"] is True
    assert result["errors"] == []
    assert result["requires_reattachment"] is False
    url = result["url"]
    assert url.startswith("https://stack.example.com/#/compare?")
    assert "left_id=run-1" in url
    assert "right_id=prod%23job-2" in url  # the '#' is URL-encoded
    assert "left_source=native_run" in url
    assert "right_source=updraft_job" in url


def test_share_link_keeps_attachment_content_out_and_flags_reattachment():
    document = comparison()
    document["attempts"][0]["attachment"] = {
        "source": "browser_attachment",
        "trace": {"events": [{"id": "x", "summary": "local file secret-name.txt"}]},
    }
    result = share_link("https://stack.example.com/", document)
    assert result["ok"] is True
    assert result["requires_reattachment"] is True
    assert "secret-name" not in result["url"]
    assert "attachment" not in result["url"]
    assert "trace" not in result["url"]


def test_share_link_refuses_a_restricted_side_without_leaking_identity():
    document = comparison()
    document["attempts"][1]["accessible"] = False
    result = share_link("https://stack.example.com/", document)
    assert result["ok"] is False
    assert result["url"] is None
    assert [e["code"] for e in result["errors"]] == ["trajectory_restricted"]
    leaked = json.dumps(result)
    assert "prod#job-2" not in leaked
    assert "case-1" not in leaked
    assert "updraft_job" not in leaked


def test_share_link_refuses_restricted_markers_in_other_shapes():
    for marker in ({"restricted": True}, {"accessible": "restricted"}, {"access": "restricted"}):
        document = comparison()
        document["attempts"][0].update(marker)
        result = share_link("https://stack.example.com/", document)
        assert result["ok"] is False, marker
        assert result["errors"][0]["code"] == "trajectory_restricted"


def test_share_link_permission_change_is_respected():
    document = comparison()
    document["attempts"][0]["accessible"] = False
    refused = share_link("https://stack.example.com/", document)
    assert refused["ok"] is False
    document["attempts"][0]["accessible"] = True
    allowed = share_link("https://stack.example.com/", document)
    assert allowed["ok"] is True


def test_share_link_refuses_when_no_stored_id_exists():
    document = comparison()
    for attempt in document["attempts"]:
        attempt["identity"]["attempt_id"] = None
    result = share_link("https://stack.example.com/", document)
    assert result["ok"] is False
    assert result["url"] is None
    assert result["errors"][0]["code"] == "trajectory_id_required"


def test_share_link_handles_missing_and_flat_identities():
    single = {"attempts": [{"identity": {"attempt_id": "run-1"}, "source": "native_run"}]}
    result = share_link("https://stack.example.com/", single)
    assert result["ok"] is True
    assert "left_id=run-1" in result["url"]
    assert "right_id" not in result["url"]
    assert result["requires_reattachment"] is False
    flat = {"attempts": [{"attempt_id": "run-9", "source": "native_run"}, {"id": "job-7"}]}
    result = share_link("https://stack.example.com/", flat)
    assert result["ok"] is True
    assert "left_id=run-9" in result["url"]
    assert "right_id=job-7" in result["url"]


# --------------------------------------------------------------------------- #
# export_json
# --------------------------------------------------------------------------- #


def test_export_json_drops_raw_payload_keys_recursively():
    document = comparison()
    document["attempts"][0]["events"][0]["input"] = {"path": "src/a.py", "api_key": "k"}
    document["attempts"][0]["events"][0]["output"] = "contents"
    document["attempts"][0]["events"][0]["arguments"] = {"a": 1}
    document["attempts"][0]["events"][0]["args"] = ["x"]
    document["attempts"][0]["events"][0]["raw"] = "raw bytes"
    document["nested"] = {"input": {"secret": 1}, "keep": "yes"}
    exported = json.loads(export_json(document))
    first = exported["attempts"][0]["events"][0]
    for key in ("input", "output", "arguments", "args", "raw"):
        assert key not in first
    assert "input" not in exported["nested"]
    assert exported["nested"]["keep"] == "yes"


def test_export_json_redacts_secret_keys_and_patterns():
    document = comparison()
    document["attempts"][0]["events"][0]["summary"] = (
        "Authorization: Bearer abc123 and password=hunter2 and sk-abcdefgh"
    )
    document["attempts"][0]["events"][0]["api_key"] = "real-key"
    document["attempts"][0]["events"][0]["password"] = "hunter2"
    document["attempts"][0]["events"][0]["note"] = "Bearer xyz"
    exported = json.loads(export_json(document))
    first = exported["attempts"][0]["events"][0]
    assert first["api_key"] == "[redacted]"
    assert first["password"] == "[redacted]"
    assert "abc123" not in json.dumps(exported)
    assert "hunter2" not in json.dumps(exported)
    assert "sk-abcdefgh" not in json.dumps(exported)
    assert "xyz" not in first["note"]
    assert "[redacted]" in first["summary"]


def test_export_json_is_deterministic_and_round_trips():
    document = comparison()
    first, second = export_json(document), export_json(document)
    assert first == second
    assert list(json.loads(first)) == sorted(json.loads(first))  # sorted keys
    assert json.loads(export_json(json.loads(first))) == json.loads(first)


def test_export_json_does_not_mutate_its_input():
    document = comparison()
    document["attempts"][0]["events"][0]["input"] = {"api_key": "k"}
    snapshot = deepcopy(document)
    export_json(document)
    assert document == snapshot


# --------------------------------------------------------------------------- #
# export_html
# --------------------------------------------------------------------------- #


def test_export_html_is_standalone_and_offline():
    document = comparison()
    document["attempts"][0]["events"][0]["summary"] = (
        '<script src="https://evil.example/x.js"></script>'
        '<img src="http://evil.example/y" onerror="alert(1)">'
    )
    document["flags"] = [
        {"code": "c", "severity": "mismatch", "message": "see https://evil.example"}
    ]
    page = export_html(document)
    lowered = page.lower()
    assert "<script" not in lowered
    assert "src=" not in lowered
    assert "http://" not in lowered
    assert "https://" not in lowered
    assert "<img" not in lowered
    # Untrusted text is escaped, not dropped: it shows as text.
    assert "&lt;script" in page
    assert "hxxps://evil.example" in page


def test_export_html_renders_the_comparison():
    page = export_html(comparison())
    assert page.startswith("<!DOCTYPE html>")
    assert "run-1" in page
    assert "prod#job-2" in page
    assert "tool_calls" in page
    assert "unverifiable_task" in page
    assert "<table" in page


def test_export_html_redacts_and_does_not_mutate():
    document = comparison()
    document["attempts"][0]["events"][0]["input"] = {"api_key": "k"}
    document["attempts"][0]["events"][0]["output"] = "contents"
    snapshot = deepcopy(document)
    page = export_html(document)
    assert document == snapshot
    assert "contents" not in page
    assert '"k"' not in page


def test_export_html_renders_filtered_counts_and_supporting_cells():
    document = filter_comparison(comparison(), action_types=["read"], file="a.py")
    page = export_html(document)
    assert "Filtered counts" in page
    assert "Filters" in page
    assert "1/3" in page
    assert "0/2" in page


def test_export_html_tolerates_malformed_entries():
    document = {
        "attempts": [
            "junk",
            {"identity": "not-a-map", "events": ["junk-event", {"id": "e1", "type": "read"}]},
        ],
        "metrics": ["junk-row", {"metric": "m", "left": 1, "right": 2}],
        "flags": ["junk-flag", {"code": "c", "severity": "info", "message": "hello"}],
        "counts": {"left": {"filtered": 1, "total": 2}, "right": "junk"},
        "filters": {"file": "a.py"},
    }
    page = export_html(document)
    assert page.startswith("<!DOCTYPE html>")
    assert "e1" in page and "hello" in page
    assert "Filtered counts" in page and "Filters" in page and "a.py" in page


# --------------------------------------------------------------------------- #
# CLI parity
# --------------------------------------------------------------------------- #


def test_apply_request_matches_the_engine_functions():
    document = comparison()
    filtered = apply_request({"comparison": document, "filters": {"action_types": ["read"]}})
    assert filtered == filter_comparison(document, action_types=["read"])
    swapped = apply_request({"comparison": document, "swap": True})
    assert swapped == swap_comparison(document)
    both = apply_request({"comparison": document, "filters": {"errors_only": True}, "swap": True})
    assert both == swap_comparison(filter_comparison(document, errors_only=True))
    plain = apply_request({"comparison": document})
    assert plain == document


def test_apply_request_rejects_malformed_requests():
    with pytest.raises(ValueError):
        apply_request({"no_comparison": True})
    with pytest.raises(ValueError):
        apply_request(["not", "an", "object"])
    with pytest.raises(ValueError):
        apply_request({"comparison": comparison(), "filters": "read"})


def test_main_reads_stdin_and_writes_redacted_json():
    document = comparison()
    document["attempts"][0]["events"][0]["input"] = {"api_key": "k"}
    stdin = io.StringIO(json.dumps({"comparison": document, "swap": True}))
    stdout, stderr = io.StringIO(), io.StringIO()
    assert main(stdin, stdout, stderr) == 0
    written = json.loads(stdout.getvalue())
    assert written == json.loads(export_json(swap_comparison(document)))
    assert stderr.getvalue() == ""


def test_main_reports_bad_invocations_with_exit_2():
    stdout, stderr = io.StringIO(), io.StringIO()
    assert main(io.StringIO("not json"), stdout, stderr) == 2
    assert "not valid JSON" in stderr.getvalue()
    stdout, stderr = io.StringIO(), io.StringIO()
    assert main(io.StringIO(json.dumps({"wrong": 1})), stdout, stderr) == 2
    assert "comparison" in stderr.getvalue()


def test_python_dash_m_matches_the_engine():
    document = comparison()
    payload = {"comparison": document, "filters": {"action_types": ["read"]}, "swap": True}
    completed = subprocess.run(
        [sys.executable, "-m", "nimbus.agentjobs.trajectory_export"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    expected = swap_comparison(filter_comparison(document, action_types=["read"]))
    assert json.loads(completed.stdout) == json.loads(export_json(expected))
