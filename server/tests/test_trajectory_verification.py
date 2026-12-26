"""End-to-end verification of trajectory comparison (#127): no live services."""

from __future__ import annotations

import io
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from nimbus.agentjobs import trajectory_export
from nimbus.agentjobs import trajectory_verification as verification
from nimbus.agentjobs.trajectory import TrajectoryError, compare_attempts
from nimbus.agentjobs.trajectory_alignment import align_timelines
from nimbus.agentjobs.trajectory_analysis import analyze, export_analysis
from nimbus.agentjobs.trajectory_export import share_link, swap_comparison
from nimbus.agentjobs.trajectory_metrics import compare_metrics
from nimbus.agentjobs.trajectory_trace import (
    attach_trace,
    example_trace,
    remove_trace,
    validate_trace,
)
from nimbus.agentjobs.trajectory_verification import (
    JOB_ID,
    NATIVE_RETRY_RUN_ID,
    NATIVE_RUN_ID,
    SENTINEL_SECRET,
    synthetic_scenario,
    verify_trajectory_workflow,
)

CHECK_IDS = [
    "known_counts",
    "attach_trace",
    "invalid_attachment",
    "divergence",
    "recovery",
    "unknown_vs_zero",
    "filter",
    "swap",
    "export_redacted",
    "access_denied",
]


def failed(result: dict[str, Any]) -> list[str]:
    return [check["id"] for check in result["checks"] if not check["ok"]]


def test_workflow_passes_with_known_counts_and_no_sentinel() -> None:
    scenario = synthetic_scenario()
    result = verify_trajectory_workflow(scenario)
    assert result["ok"], failed(result)
    assert [check["id"] for check in result["checks"]] == CHECK_IDS
    assert result["counts"] == scenario["expected"]
    assert SENTINEL_SECRET not in json.dumps(result)
    assert verify_trajectory_workflow() == result


def test_sentinel_is_only_in_raw_trace_fields() -> None:
    scenario = synthetic_scenario()
    assert scenario["native_attempt"]["evidence_level"] == "detailed"
    assert scenario["updraft_attempt"]["evidence_level"] == "step_summary"
    for side in ("left_trace", "right_trace"):
        trace = scenario.pop(side)
        assert SENTINEL_SECRET in json.dumps(trace)
        for event in trace["events"]:
            for key in ("input", "output", "raw"):
                del event[key]
        assert SENTINEL_SECRET not in json.dumps(trace)
    del scenario["sentinel_secret"]
    assert SENTINEL_SECRET not in json.dumps(scenario)


@pytest.mark.parametrize(
    ("key", "check"),
    [
        ("left_events", "known_counts"),
        ("right_events", "known_counts"),
        ("right_steps", "known_counts"),
        ("first_divergence_index", "divergence"),
        ("recovered_errors", "recovery"),
    ],
)
def test_tampered_expected_counts_fail(key: str, check: str) -> None:
    scenario = synthetic_scenario()
    scenario["expected"][key] += 1
    result = verify_trajectory_workflow(scenario)
    assert result["ok"] is False
    assert failed(result) == [check]


def test_a_broken_scenario_fails_its_checks_instead_of_raising() -> None:
    scenario = synthetic_scenario()
    scenario["left_trace"] = {"format": "nope"}
    result = verify_trajectory_workflow(scenario)
    assert result["ok"] is False
    assert {"known_counts", "divergence"} <= set(failed(result))


def test_a_detail_that_would_hold_the_sentinel_is_withheld() -> None:
    scenario = synthetic_scenario()
    scenario["expected"]["recovered_errors"] = SENTINEL_SECRET
    result = verify_trajectory_workflow(scenario)
    assert "recovery" in failed(result)
    assert SENTINEL_SECRET not in json.dumps(result)


def test_command_line_runs_the_checks_and_writes_sample_traces(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert verification.main([]) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
    assert verification.main(["--write", str(tmp_path / "traces")]) == 0
    written = json.loads((tmp_path / "traces" / "right-trace.json").read_text())
    assert written == synthetic_scenario()["right_trace"]


def test_the_downloadable_example_is_the_example_without_an_identity() -> None:
    public = Path(__file__).parents[2] / "app" / "public" / "trajectory-trace-example.json"
    expected = example_trace()
    del expected["attempt"]
    assert json.loads(public.read_text()) == expected
    assert validate_trace(public.read_text(), attempt={"id": "any-attempt"})["ok"]


# --------------------------------------------------------------------------- #
# The analysis behind the app
# --------------------------------------------------------------------------- #


def pair(right: str = "job") -> dict[str, Any]:
    if right == "job":
        record, source = verification.updraft_job_record(), "updraft_job"
    else:
        record, source = verification.native_run_record(NATIVE_RETRY_RUN_ID), "native_run"
    return compare_attempts(
        verification.native_run_record(), record, left_source="native_run", right_source=source
    )


def rows(analysis: dict[str, Any]) -> dict[str, Any]:
    return {row["metric"]: row for row in analysis["metrics"]}


def test_recorded_transcripts_diverge_and_recover_without_attachments() -> None:
    analysis = analyze(pair("run"))
    assert analysis["timeline"]["first_divergence_index"] == 2
    assert analysis["timeline"]["jumps"]["failures"] == [2]
    assert analysis["timeline"]["jumps"]["retries"] == [4]
    assert rows(analysis)["recovered_errors"]["right"] == 1
    assert analysis["attachments"] == {"left": None, "right": None}


def test_a_step_summary_claims_no_divergence_and_no_counts() -> None:
    analysis = analyze(pair())
    assert analysis["timeline"]["summary_only"]
    assert analysis["timeline"]["first_divergence_index"] is None
    assert analysis["timeline"]["jumps"]["first_divergence"] is None
    assert analysis["evidence"] == {"left": "detailed", "right": "step summary"}
    assert rows(analysis)["tool_errors"]["left"] == 0
    assert rows(analysis)["tool_errors"]["right"] is None
    assert rows(analysis)["cost_usd"]["right"] is None


def test_filters_mark_rows_and_narrow_the_export_but_not_the_metrics() -> None:
    scenario = synthetic_scenario()
    traces = {
        "left_trace": json.dumps(scenario["left_trace"]),
        "right_trace": json.dumps(scenario["right_trace"]),
    }
    analysis = analyze(pair(), errors_only=True, **traces)
    assert analysis["counts"] == {
        "left": {"filtered": 0, "total": 4},
        "right": {"filtered": 1, "total": 5},
    }
    visible = [
        row
        for row in analysis["timeline"]["rows"]
        if row["right"] and not row["right_filtered_out"]
    ]
    assert [row["right"]["id"] for row in visible] == ["e3"]
    assert rows(analysis)["tool_calls"]["right"] == 5
    assert [len(a["steps"]) for a in analysis["attempts"]] == [0, 1]

    for kind in ("json", "html"):
        download = export_analysis(analysis, kind)
        assert download["filename"].endswith(kind)
        assert SENTINEL_SECRET not in download["content"]
        assert "user-supplied trace" in download["content"]
    assert "timeline" not in json.loads(export_analysis(analysis, "json")["content"])


def test_native_arguments_and_outputs_never_reach_the_analysis() -> None:
    run = verification.native_run_record()
    run["tool_transcript"][0]["input"] = {"path": "a.py", "command": SENTINEL_SECRET}
    run["tool_transcript"][0]["output"] = SENTINEL_SECRET
    run["tool_transcript"][1]["error"] = "failed: password=hunter2"
    comparison = compare_attempts(
        run, run, left_source="native_run", right_source="native_run"
    )
    text = json.dumps(analyze(comparison))
    assert SENTINEL_SECRET not in text
    assert "hunter2" not in text


def test_a_refused_trace_is_reported_and_recorded_steps_stay() -> None:
    analysis = analyze(pair(), left_trace="{not json")
    assert analysis["attachments"]["left"]["ok"] is False
    assert analysis["attachments"]["left"]["errors"][0]["code"] == "malformed_json"
    assert analysis["counts"]["left"]["total"] == 4
    assert analysis["evidence"]["left"] == "detailed"


# --------------------------------------------------------------------------- #
# Over HTTP, on the server the browser journeys use
# --------------------------------------------------------------------------- #


@pytest.fixture
async def client(tmp_path, monkeypatch) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setenv("NIMBUS_DB_PATH", str(tmp_path / "e2e.db"))
    from tests.e2e_app import app

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            yield ac


def body(right: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"left": {"source": "run", "id": NATIVE_RUN_ID}, "right": right, **extra}


async def test_analysis_and_export_routes(client: httpx.AsyncClient) -> None:
    job = {"source": "job", "id": JOB_ID}
    trace = json.dumps(synthetic_scenario()["right_trace"])
    response = await client.post(
        "/api/v1/agent-jobs/trajectory-analysis", json=body(job, right_trace=trace)
    )
    assert response.status_code == 200
    assert response.json()["attachments"]["right"]["event_count"] == 5
    assert SENTINEL_SECRET not in response.text

    response = await client.post(
        "/api/v1/agent-jobs/trajectory-export", json=body(job, right_trace=trace, format="json")
    )
    assert response.status_code == 200
    assert SENTINEL_SECRET not in response.text


@pytest.mark.parametrize("route", ["trajectory-analysis", "trajectory-export"])
async def test_the_new_routes_check_access(client: httpx.AsyncClient, route: str) -> None:
    from tests.e2e_app import RESTRICTED_JOB_ID

    response = await client.post(
        f"/api/v1/agent-jobs/{route}",
        json=body({"source": "job", "id": RESTRICTED_JOB_ID}, format="json"),
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "trajectory_restricted"
    assert "restricted-job" not in response.text


# --------------------------------------------------------------------------- #
# Edges of the engines the workflow runs on
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"version": 2}, "unsupported_version"),
        ({"events": []}, "malformed_event"),
        ({"events": ["not an object"]}, "malformed_event"),
        ({"events": [{"path": "a.py"}]}, "malformed_event"),
        ({"events": [{"type": "read", "duration_ms": -1}]}, "malformed_event"),
        ({"events": [{"type": "read", "timestamp": "yesterday"}]}, "malformed_event"),
        ({"events": [{"type": "read", "id": "a"}] * 2}, "malformed_event"),
        ({"events": [{"type": "read"}] * 5_001}, "too_many_events"),
    ],
)
def test_trace_refusals(change: dict[str, Any], code: str) -> None:
    result = validate_trace({**example_trace(), **change})
    assert result["ok"] is False
    assert code in {error["code"] for error in result["errors"]}


def test_trace_refuses_what_is_not_a_small_json_object() -> None:
    for payload, code in [
        ("[]", "malformed_json"),
        (7, "malformed_json"),
        ({**example_trace(), "padding": "x" * 2_000_000}, "oversized"),
    ]:
        assert validate_trace(payload)["errors"][0]["code"] == code
    for operation in (attach_trace, remove_trace):
        with pytest.raises(ValueError, match="side must be"):
            operation(None, "middle", *([{}] if operation is attach_trace else []))


def test_export_command_line_swaps_and_filters(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    comparison = {
        "attempts": [
            {"identity": {"attempt_id": "a"}, "events": [{"id": "1", "status": "failed"}]},
            {"identity": {"attempt_id": "b"}, "events": [{"id": "2"}]},
        ],
        "counts": {"left": 1, "right": 2},
        "metrics": [{"metric": "m", "left": None, "right": 1, "source": {}, "coverage": {}}],
    }
    payload = {"comparison": comparison, "swap": True, "filters": {"errors_only": True}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert trajectory_export.main([]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["counts"]["right"] == {"filtered": 1, "total": 1}
    assert result["metrics"][0]["delta"] is None
    assert swap_comparison(comparison)["counts"] == {"left": 2, "right": 1}


def test_share_links_carry_stored_ids_and_refuse_restricted_attempts() -> None:
    attempts = [{"identity": {"attempt_id": "a"}, "source": "native_run", "attachment": {}}]
    assert share_link("https://x.test/c?t=1", {"attempts": attempts})["url"].startswith(
        "https://x.test/c?t=1&left_id=a"
    )
    refused = share_link("https://x.test/c", {"attempts": [{"restricted": True}]})
    assert refused["ok"] is False and refused["url"] is None


def test_metrics_read_aliases_milliseconds_and_time_to_first_edit() -> None:
    analysis = analyze(pair(), left_trace=synthetic_scenario()["left_trace"])
    assert rows(analysis)["time_to_first_edit_seconds"]["left"] == 2
    compared = compare_metrics(
        {"usage": {"prompt_tokens": 5, "duration_ms": 1500}},
        {"steps": [{"kind": "tool_call", "name": "view", "duration_ms": 500}]},
        right_trace=None,
    )
    by_metric = {row["metric"]: row for row in compared["rows"]}
    assert by_metric["input_tokens"]["left"] == 5
    assert by_metric["elapsed_seconds"]["left"] == 1.5
    assert by_metric["elapsed_seconds"]["right"] == 0.5
    assert by_metric["distinct_files_read"]["coverage"]["right"] == "partial"


async def test_jobs_are_selected_by_benchmark_cell(client: httpx.AsyncClient) -> None:
    params = {"left_source": "run", "left_id": NATIVE_RUN_ID, "right_source": "benchmark"}
    url = "/api/v1/agent-jobs/trajectory-compare"
    response = await client.get(url, params=params)
    assert response.json()["error"]["code"] == "trajectory_selection_incomplete"

    cell = {**params, "right_benchmark_id": "b", "right_case_id": "c", "right_arm": "a"}
    response = await client.get(url, params=cell)
    assert response.json()["error"]["code"] == "trajectory_attempt_not_found"

    for side in ({"source": "run"}, {"source": "job"}):
        response = await client.post(
            "/api/v1/agent-jobs/trajectory-analysis", json=body(side)
        )
        assert response.json()["error"]["code"] == "trajectory_id_required"
    response = await client.post(
        "/api/v1/agent-jobs/trajectory-analysis",
        json=body({"source": "job", "id": "example#missing"}),
    )
    assert response.status_code == 404


def test_alignment_takes_attempts_or_traces_and_bounds_long_ones() -> None:
    events = [{"type": "read", "target": str(n)} for n in range(3)]
    aligned = align_timelines({"events": events}, {"trace": {"events": events}}, max_events=2)
    assert aligned["bounded"] == {
        "truncated": True,
        "limit": 2,
        "left_total": 3,
        "right_total": 3,
    }
    assert "at most 2 events" in aligned["explanation"]
    assert align_timelines(None, events)["lanes"]["left"]["total"] == 0


def test_comparison_redacts_nested_lists_and_refuses_an_unknown_source() -> None:
    run = verification.native_run_record()
    run["tool_transcript"][0]["input"] = {"headers": [{"Authorization": "secret-value"}]}
    comparison = compare_attempts(run, run, left_source="native_run", right_source="native_run")
    assert "secret-value" not in json.dumps(comparison)
    with pytest.raises(TrajectoryError, match="native run or an Updraft job"):
        compare_attempts(run, run, left_source="spreadsheet", right_source="native_run")
