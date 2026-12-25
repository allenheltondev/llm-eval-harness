"""``/optimize/export`` and ``/optimize/recheck`` (#120): the HTTP shape of the pure core."""

from __future__ import annotations

from collections.abc import AsyncIterator
from copy import deepcopy

import httpx
import pytest
from fastapi import FastAPI

from nimbus.errors import register_exception_handlers
from nimbus.routers import optimize

SUITE = {
    "name": "support",
    "run_config": {"provider": "bedrock", "model_id": "model-a"},
    "repeats": 2,
    "cases": [
        {"id": "refund", "input": "Can I get a refund?", "expected": "14 days.", "category": "api"},
        {"id": "hours", "input": "Sunday hours?", "criteria": "Must say 10am."},
    ],
}


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(optimize.router, prefix="/api/v1")
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


async def test_export_returns_the_smoke_suite_and_its_report(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/v1/optimize/export",
        json={"suite": SUITE, "selected_ids": ["hours"], "required_tags": ["api", "api"]},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["suite"]["name"] == "support-smoke"
    assert [case["id"] for case in body["suite"]["cases"]] == ["hours"]
    assert body["report"]["kind"] == "nimbus-optimization-report"
    assert body["report"]["constraints"] == {"required_tags": ["api"]}


async def test_export_refusals_carry_their_code_in_the_envelope(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/v1/optimize/export", json={"suite": SUITE, "selected_ids": ["nope"]}
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unknown_case"


async def test_export_does_not_change_the_suite_it_was_sent(client: httpx.AsyncClient) -> None:
    before = deepcopy(SUITE)

    await client.post("/api/v1/optimize/export", json={"suite": SUITE, "selected_ids": ["hours"]})

    assert before == SUITE


async def test_recheck_reports_drift_and_offers_a_refresh(client: httpx.AsyncClient) -> None:
    exported = (
        await client.post(
            "/api/v1/optimize/export", json={"suite": SUITE, "selected_ids": ["hours"]}
        )
    ).json()
    changed = deepcopy(SUITE)
    changed["cases"][1]["criteria"] = "Must say 9am."

    response = await client.post(
        "/api/v1/optimize/recheck", json={"report": exported["report"], "suite": changed}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["stale"] is True
    assert body["refresh_offered"] is True
    assert body["drift"]["changed_cases"] == ["hours"]


async def test_recheck_of_a_newer_report_version_is_refused(client: httpx.AsyncClient) -> None:
    exported = (
        await client.post(
            "/api/v1/optimize/export", json={"suite": SUITE, "selected_ids": ["hours"]}
        )
    ).json()
    exported["report"]["version"] = 9

    response = await client.post(
        "/api/v1/optimize/recheck", json={"report": exported["report"], "suite": SUITE}
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unsupported_report_version"


async def test_recheck_with_new_history_names_the_missed_regression(
    client: httpx.AsyncClient,
) -> None:
    exported = (
        await client.post(
            "/api/v1/optimize/export", json={"suite": SUITE, "selected_ids": ["hours"]}
        )
    ).json()
    comparisons = [
        {"id": "eval-1", "reference": {"refund": "passed"}, "candidate": {"refund": "failed"}}
    ]

    response = await client.post(
        "/api/v1/optimize/recheck",
        json={"report": exported["report"], "suite": SUITE, "new_comparisons": comparisons},
    )

    assert response.json()["drift"]["newly_missed_regressions"] == ["eval-1"]
