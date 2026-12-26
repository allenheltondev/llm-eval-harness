"""End-to-end verification of trajectory comparison (#127): no live services."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from nimbus.agentjobs.trajectory_export import export_html
from nimbus.agentjobs.trajectory_trace import example_trace
from nimbus.agentjobs.trajectory_verification import (
    NATIVE_LEFT_ID,
    NATIVE_RIGHT_ID,
    synthetic_scenario,
    verify_trajectory_workflow,
)

CHECKS = {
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
}


def test_the_scenario_states_its_evidence_and_keeps_the_secret_in_raw_fields() -> None:
    scenario = synthetic_scenario()
    secret = scenario["sentinel_secret"]
    assert scenario["native_attempt"]["evidence_level"] == "detailed"
    assert scenario["updraft_attempt"]["evidence_level"] == "step_summary"
    assert secret in json.dumps([scenario["left_trace"], scenario["right_trace"]])
    attempts = [scenario[k] for k in ("native_attempt", "updraft_attempt", "expected")]
    assert secret not in json.dumps(attempts)


def test_every_check_passes_with_the_known_counts_and_never_echoes_the_secret() -> None:
    scenario = synthetic_scenario()
    report = verify_trajectory_workflow()
    assert report["ok"], [c for c in report["checks"] if not c["ok"]]
    assert {c["id"] for c in report["checks"]} >= CHECKS
    assert report["counts"] == scenario["expected"]
    assert scenario["sentinel_secret"] not in json.dumps(report)
    detail = next(c["detail"] for c in report["checks"] if c["id"] == "unknown_vs_zero")
    assert "real zero" in detail and "unknown" in detail


@pytest.mark.parametrize("key", sorted(synthetic_scenario()["expected"]))
def test_a_tampered_expected_count_fails(key: str) -> None:
    scenario = synthetic_scenario()
    scenario["expected"][key] += 1
    report = verify_trajectory_workflow(scenario)
    assert not report["ok"]
    assert not all(c["ok"] for c in report["checks"])


def test_a_secret_in_an_identifier_is_not_echoed() -> None:
    scenario = synthetic_scenario()
    scenario["expected"]["left_events"] = scenario["sentinel_secret"]
    report = verify_trajectory_workflow(scenario)
    assert not report["ok"]
    assert scenario["sentinel_secret"] not in json.dumps(report)


def test_the_downloadable_example_is_the_validators_own() -> None:
    public = Path(__file__).parents[2] / "app" / "public" / "trajectory-trace-example.json"
    assert json.loads(public.read_text()) == example_trace()


def test_html_export_shows_unknown_as_unavailable_and_zero_as_zero() -> None:
    page = export_html({"metrics": [{"metric": "m", "left": 0, "right": None, "delta": None}]})
    assert "<td>m</td><td>0</td><td>unavailable</td><td>unavailable</td>" in page


# --------------------------------------------------------------------------- #
# The route the web app uses, on the server the Playwright journeys run against
# --------------------------------------------------------------------------- #


@pytest.fixture
async def client(monkeypatch, tmp_path) -> AsyncIterator[httpx.AsyncClient]:
    from tests.e2e_server import seeded_app

    monkeypatch.setenv("NIMBUS_DB_PATH", str(tmp_path / "e2e.db"))
    monkeypatch.setenv("NIMBUS_HISTORY_BACKEND", "sqlite")
    transport = httpx.ASGITransport(app=seeded_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


URL = "/api/v1/agent-jobs/trajectory-analysis"
RUNS = {
    "left_source": "run",
    "left_id": NATIVE_LEFT_ID,
    "right_source": "run",
    "right_id": NATIVE_RIGHT_ID,
}


def rows(body: dict) -> dict:
    return {row["metric"]: row for row in body["metrics"]}


async def test_native_analysis_aligns_recorded_calls_without_raw_payloads(client) -> None:
    body = (await client.post(URL, json=RUNS)).json()
    assert body["lanes"]["first_divergence_index"] == 1
    assert [row["match"] for row in body["lanes"]["rows"]] == [
        "matched",
        "left_only",
        "matched",
        "matched",
    ]
    assert rows(body)["recovered_errors"]["left"] == 1
    assert rows(body)["recovered_errors"]["right"] == 0
    assert body["action_types"] == ["edit", "read", "test"]
    assert not any("input" in s or "output" in s for a in body["attempts"] for s in a["steps"])


async def test_analysis_filters_lanes_and_exports_what_is_shown(client) -> None:
    body = (await client.post(URL, json={**RUNS, "file": "src/calc.py"})).json()
    assert body["counts"] == {
        "left": {"filtered": 2, "total": 4},
        "right": {"filtered": 2, "total": 3},
    }
    exported = json.loads(body["exports"]["json"])
    assert [len(a["steps"]) for a in exported["attempts"]] == [2, 2]
    assert exported["filters"]["file"] == "src/calc.py"


async def test_analysis_labels_attached_traces_and_reports_refused_ones(client) -> None:
    scenario = synthetic_scenario()
    body = (
        await client.post(
            URL,
            json={
                **RUNS,
                "left_trace": json.dumps(scenario["left_trace"]),
                # Names another attempt: refused, and the recorded calls stay.
                "right_trace": json.dumps(scenario["left_trace"]),
            },
        )
    ).json()
    assert body["attachments"]["left"]["ok"]
    assert body["attachments"]["right"]["errors"][0]["code"] == "identity_mismatch"
    assert body["counts"]["right"]["total"] == 3
    exported = json.loads(body["exports"]["json"])
    assert [a["timeline_evidence"] for a in exported["attempts"]] == ["user-supplied", "recorded"]
    assert "left timeline is a user-supplied trace" in body["exports"]["html"]
    assert scenario["sentinel_secret"] not in json.dumps(body)


async def test_summary_only_jobs_are_unknown_until_a_trace_is_attached(client) -> None:
    jobs = {
        "left_source": "job",
        "left_id": "updraft-synthetic#trajectory-job",
        "right_source": "benchmark",
        "right_benchmark_id": "trajectory-bench",
        "right_case_id": "case-calc",
        "right_arm": "other-team",
        "right_trial": 1,
    }
    body = (await client.post(URL, json=jobs)).json()
    assert body["lanes"]["summary_only"]
    assert rows(body)["tool_calls"]["left"] is None
    assert rows(body)["cost_usd"]["left"] is None


async def test_analysis_refuses_a_restricted_attempt_without_detail(client) -> None:
    response = await client.post(
        URL,
        json={**RUNS, "right_source": "job", "right_id": "nimbus-smoke-e2e#restricted-job"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "trajectory_restricted"
    assert "restricted-job" not in response.text
    assert NATIVE_LEFT_ID not in response.text


@pytest.mark.parametrize(
    ("side", "status", "code"),
    [
        ({"right_source": "run", "right_id": None}, 400, "trajectory_id_required"),
        ({"right_source": "job", "right_id": None}, 400, "trajectory_id_required"),
        ({"right_source": "job", "right_id": "no#such"}, 404, "not_found"),
        ({"right_source": "benchmark"}, 400, "trajectory_selection_incomplete"),
        (
            {
                "right_source": "benchmark",
                "right_benchmark_id": "trajectory-bench",
                "right_case_id": "case-calc",
                "right_arm": "nobody",
            },
            400,
            "trajectory_attempt_not_found",
        ),
    ],
)
async def test_a_selection_that_names_no_attempt_is_explained(client, side, status, code) -> None:
    response = await client.post(URL, json={**RUNS, **side})
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
