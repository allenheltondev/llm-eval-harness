"""Trajectory comparison end to end (#127), with no live service."""

from __future__ import annotations

import io
import json
from collections.abc import AsyncIterator
from copy import deepcopy
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request

from nimbus.agentjobs import trajectory_export
from nimbus.agentjobs.trajectory_alignment import align_timelines
from nimbus.agentjobs.trajectory_trace import (
    attach_trace,
    example_trace,
    remove_trace,
    validate_trace,
)
from nimbus.agentjobs.trajectory_verification import (
    CHECKS,
    main,
    synthetic_scenario,
    verify_trajectory_workflow,
)
from nimbus.agentjobs.trajectory_view import analyze
from nimbus.config import Settings
from nimbus.errors import register_exception_handlers
from nimbus.routers import agent_jobs
from nimbus.store import db
from nimbus.store.repo import get_history_repo

APP = Path(__file__).resolve().parents[2] / "app"


def checks(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {check["id"]: check for check in report["checks"]}


def test_scenario_is_two_kinds_of_evidence_with_the_secret_only_in_raw_traces() -> None:
    scenario = synthetic_scenario()
    secret = scenario["sentinel_secret"]
    assert scenario["native_attempt"]["evidence_level"] == "detailed"
    assert scenario["updraft_attempt"]["evidence_level"] == "step_summary"
    for key in ("native_attempt", "updraft_attempt", "expected"):
        assert secret not in json.dumps(scenario[key])
    for key in ("left_trace", "right_trace"):
        assert secret in json.dumps(scenario[key])


def test_workflow_passes_and_never_returns_the_secret() -> None:
    scenario = synthetic_scenario()
    untouched = deepcopy(scenario)
    report = verify_trajectory_workflow(scenario)
    assert report["ok"], report
    assert set(CHECKS) <= set(checks(report))
    assert report["counts"] == scenario["expected"]
    assert scenario["sentinel_secret"] not in json.dumps(report)
    assert "real zero (0)" in checks(report)["unknown_vs_zero"]["detail"]
    assert "unknown (None, unavailable)" in checks(report)["unknown_vs_zero"]["detail"]
    assert scenario == untouched


@pytest.mark.parametrize("key", sorted(synthetic_scenario()["expected"]))
def test_a_tampered_expected_count_fails(key: str) -> None:
    scenario = synthetic_scenario()
    scenario["expected"][key] += 1
    report = verify_trajectory_workflow(scenario)
    assert report["ok"] is False
    assert checks(report)["known_counts"]["ok"] is False


def test_a_broken_scenario_fails_its_checks_without_raising() -> None:
    scenario = synthetic_scenario()
    scenario["left_trace"] = "not json"
    report = verify_trajectory_workflow(scenario)
    assert report["ok"] is False and checks(report)["attach_trace"]["ok"] is False

    scenario = synthetic_scenario()
    del scenario["native_attempt"]
    report = verify_trajectory_workflow(scenario)
    assert report["ok"] is False
    assert not any(check["ok"] for check in report["checks"])


def test_the_command_exits_by_the_result(capsys: pytest.CaptureFixture[str]) -> None:
    assert main() == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_the_downloadable_example_is_the_validators_example() -> None:
    served = json.loads((APP / "public" / "trajectory-trace-example.json").read_text())
    assert served == example_trace()


def attempts() -> list[dict[str, Any]]:
    scenario = synthetic_scenario()
    return [scenario["native_attempt"], scenario["updraft_attempt"]]


def test_native_calls_align_by_tool_and_path_not_by_step_kind() -> None:
    native = attempts()[0]
    other = deepcopy(native)
    other["steps"] = [other["steps"][0], *other["steps"][2:]]
    result = analyze([native, other])
    assert [row["match"] for row in result["alignment"]["rows"]] == [
        "matched",
        "left_only",
        "matched",
        "matched",
    ]
    assert result["alignment"]["summary_only"] is False


def test_summary_only_is_unknown_until_a_trace_is_attached() -> None:
    result = analyze(attempts())
    assert result["alignment"]["summary_only"] is True
    errors = next(row for row in result["metrics"] if row["metric"] == "tool_errors")
    assert errors["right"] is None and errors["delta"] is None
    assert result["traces"] == {"left": None, "right": None}


def test_attached_traces_filter_share_and_export_without_the_secret() -> None:
    scenario = synthetic_scenario()
    traces = {side: json.dumps(scenario[f"{side}_trace"]) for side in ("left", "right")}
    result = analyze(
        attempts(),
        traces=traces,
        errors_only=True,
        share_base_url="https://example.invalid/",
        export_format="html",
    )
    assert result["counts"] == {
        "left": {"filtered": 1, "total": 4},
        "right": {"filtered": 0, "total": 3},
    }
    assert result["visible_rows"] == [1]
    assert result["share"]["requires_reattachment"] is True
    assert "test_example" not in result["share"]["url"]
    assert "user-supplied trace" in result["export"]["content"]
    assert scenario["sentinel_secret"] not in json.dumps(result)


@pytest.mark.parametrize("payload", ["not json", "[" * 500_000], ids=["not-json", "nested"])
def test_a_refused_trace_is_reported_and_left_out(payload: str) -> None:
    result = analyze(attempts(), traces={"left": payload})
    assert result["traces"]["left"]["ok"] is False
    assert result["traces"]["left"]["errors"][0]["code"] == "malformed_json"
    assert result["counts"]["left"]["total"] == 4


def test_mixed_timestamp_offsets_and_nested_fields_do_not_break_the_analysis() -> None:
    trace = example_trace()
    del trace["attempt"]
    trace["events"][0]["timestamp"] = "2026-01-01T00:00:00"
    trace["events"][0]["path"] = {"token": "password=hunter2"}
    result = analyze(attempts(), traces={"left": json.dumps(trace)}, file="src/example.py")
    edit = next(r for r in result["metrics"] if r["metric"] == "time_to_first_edit_seconds")
    assert edit["left"] == 5
    assert "hunter2" not in json.dumps(result["alignment"])


@pytest.fixture
async def client(tmp_path) -> AsyncIterator[httpx.AsyncClient]:
    db.init_db(str(tmp_path / "verification.db"))
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(agent_jobs.router, prefix="/api/v1")

    @application.middleware("http")
    async def signed_in(request: Request, call_next):
        request.state.user = {"sub": "viewer"}
        return await call_next(request)

    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


async def test_analyze_route_takes_what_compare_returns(client: httpx.AsyncClient) -> None:
    scenario = synthetic_scenario()
    body = {
        "attempts": attempts(),
        "traces": {"left": json.dumps(scenario["left_trace"])},
        "filters": {"action_types": ["edit"]},
        "export": "json",
    }
    response = await client.post("/api/v1/agent-jobs/trajectory-analyze", json=body)
    assert response.status_code == 200
    assert response.json()["counts"]["left"] == {"filtered": 1, "total": 4}
    assert scenario["sentinel_secret"] not in response.text
    body["attempts"] = body["attempts"][:1]
    response = await client.post("/api/v1/agent-jobs/trajectory-analyze", json=body)
    assert response.status_code == 422


async def test_another_users_run_is_refused_by_the_route(client: httpx.AsyncClient) -> None:
    repo = get_history_repo(Settings(_env_file=None))
    run = repo.create_run(
        model_id="synthetic",
        system_prompt="",
        user_prompt="private prompt",
        config={"provider": "bedrock", "user": "someone-else"},
        status="completed",
    )
    response = await client.get(
        "/api/v1/agent-jobs/trajectory-compare",
        params={"left_source": "run", "left_id": run.id, "right_source": "run", "right_id": run.id},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "trajectory_restricted"
    assert run.id not in response.text and "private prompt" not in response.text


class _Jobs:
    """The two reads the compare route makes of the agent-job store."""

    def __init__(self, truncated: bool) -> None:
        tags = {"benchmark_id": "b", "task_id": "c", "team": "t", "trial": 1}
        self.job = {"id": "prod#j", "stack": "prod", "tags": tags, "steps": []}
        self.truncated = truncated

    def get(self, job_id: str) -> dict[str, Any] | None:
        return self.job if job_id == self.job["id"] else None

    def between(self, start: Any, end: Any) -> tuple[list[dict[str, Any]], bool]:
        return [self.job], self.truncated


@pytest.mark.parametrize(
    ("truncated", "right", "status", "code"),
    [
        (False, {"right_source": "job", "right_id": "prod#j"}, 200, None),
        (False, {"right_source": "job", "right_id": "prod#no"}, 404, "not_found"),
        (False, {"right_source": "benchmark", "right_arm": "t"}, 200, None),
        (False, {"right_source": "benchmark", "right_arm": "x"}, 400,
         "trajectory_attempt_not_found"),
        (True, {"right_source": "benchmark", "right_arm": "x"}, 400,
         "trajectory_window_truncated"),
    ],
)
async def test_job_and_benchmark_sides_are_read_from_the_store(
    client: httpx.AsyncClient, truncated: bool, right: dict[str, str], status: int, code: str | None
) -> None:
    app = client._transport.app  # type: ignore[attr-defined]
    app.dependency_overrides[agent_jobs.get_agent_job_store] = lambda: _Jobs(truncated)
    params = {"left_source": "job", "left_id": "prod#j", **right}
    if right["right_source"] == "benchmark":
        params |= {"right_benchmark_id": "b", "right_case_id": "c"}
    response = await client.get("/api/v1/agent-jobs/trajectory-compare", params=params)
    assert response.status_code == status
    if code:
        assert response.json()["error"]["code"] == code


def _trace(*events: Any, **extra: Any) -> dict[str, Any]:
    return {"format": "nimbus.trajectory-trace", "version": 1, "events": list(events), **extra}


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        (b"\xff", "malformed_json"),
        ("[]", "malformed_json"),
        ({"events": "x" * 1_048_576}, "oversized"),
        ({**example_trace(), "format": "other"}, "unsupported_format"),
        ({**example_trace(), "version": True}, "unsupported_version"),
        (_trace(), "malformed_event"),
        (_trace("event"), "malformed_event"),
        (_trace({"id": "a"}), "malformed_event"),
        (_trace({"type": "read", "duration_ms": -1}), "malformed_event"),
        (_trace({"type": "read", "timestamp": "yesterday"}), "malformed_event"),
        (_trace({"id": "a", "type": "read"}, {"id": "a", "type": "read"}), "malformed_event"),
        (_trace(*[{"type": "read"}] * 5_001), "too_many_events"),
    ],
)
def test_each_invalid_attachment_is_refused_by_code(payload: Any, code: str) -> None:
    result = validate_trace(payload)
    assert result["ok"] is False and result["trace"] is None
    assert code in {error["code"] for error in result["errors"]}


def test_an_absent_attempt_or_lane_verifies_nothing_and_shows_nothing() -> None:
    result = validate_trace(example_trace(), attempt="not an attempt")
    assert result["ok"]
    assert {warning["code"] for warning in result["warnings"]} == {"unverifiable_identifier"}
    assert align_timelines(None, {"trace": example_trace()})["lanes"] == {
        "left": {"total": 0, "matched": 0},
        "right": {"total": 3, "matched": 0},
    }


def test_removing_a_trace_keeps_the_other_side() -> None:
    state = attach_trace(None, "left", example_trace())["state"]
    state = attach_trace(state, "right", example_trace())["state"]
    removed = remove_trace(state, "left")
    assert removed["left"] is None and removed["right"] == state["right"]
    assert state["left"] is not None
    for change in (remove_trace, lambda s, side: attach_trace(s, side, example_trace())):
        with pytest.raises(ValueError):
            change(state, "middle")


def test_the_export_command_swaps_and_filters(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = {
        "comparison": {
            "attempts": [
                {"steps": [{"id": "a", "type": "read", "path": "x.py", "input": "raw"}]},
                {"steps": [{"id": "b", "type": "edit", "path": "x.py"}]},
            ]
        },
        "swap": True,
        "filters": {"action_types": ["read"], "file": "x.py"},
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert trajectory_export.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["counts"]["right"] == {"filtered": 1, "total": 1}
    assert result["counts"]["left"] == {"filtered": 0, "total": 1}
    assert result["attempts"][1]["steps"] == [{"id": "a", "type": "read", "path": "x.py"}]


@pytest.mark.parametrize(
    ("params", "code"),
    [
        ({"left_source": "run"}, "trajectory_id_required"),
        ({"left_source": "job"}, "trajectory_id_required"),
        ({"left_source": "benchmark"}, "trajectory_selection_incomplete"),
    ],
)
async def test_an_incomplete_selection_says_what_is_missing(
    client: httpx.AsyncClient, params: dict[str, str], code: str
) -> None:
    response = await client.get(
        "/api/v1/agent-jobs/trajectory-compare", params={**params, "right_source": "run"}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == code
