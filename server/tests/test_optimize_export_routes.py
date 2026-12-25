"""The optimize export and recheck routes (#120), over the same stored history as the preview."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.config import Settings
from nimbus.errors import register_exception_handlers
from nimbus.routers import runs
from nimbus.store import db
from nimbus.store.repo import get_history_repo
from tests.test_optimize_history import CASES, evaluation

PREFIX = "/api/v1/evaluations"


@pytest.fixture
def initialized_db(tmp_path):
    return db.init_db(str(tmp_path / "optimize-export-api.db"))


@pytest.fixture
async def client(initialized_db) -> AsyncIterator[httpx.AsyncClient]:
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(runs.router, prefix="/api/v1")
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


def store(stored: dict[str, Any], ts: datetime) -> str:
    """Store a completed evaluation as the history repo would, and return its id."""
    repo = get_history_repo(Settings(_env_file=None))
    record = repo.create_evaluation(
        kind="suite", run_ids=[], config=stored["config"], status="pending", ts=ts
    )
    repo.update_evaluation(record.id, status="completed", result=stored["result"])
    return record.id


async def test_export_returns_a_smoke_suite_and_its_report(client) -> None:
    evaluation_id = store(evaluation("stored-1"), datetime(2026, 12, 1, tzinfo=UTC))

    response = await client.post(
        f"{PREFIX}/optimize-export",
        json={"evaluation_id": evaluation_id, "selected_ids": ["refund"], "required_tags": ["api"]},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["suite"]["name"] == "support-smoke"
    assert [case["id"] for case in body["suite"]["cases"]] == ["refund"]
    assert body["suite"]["cases"][0]["input"] == CASES[0]["input"]
    assert body["report"]["kind"] == "nimbus-optimization-report"
    assert body["report"]["source_evaluation_ids"] == [evaluation_id]
    assert body["report"]["constraints"] == {"required_tags": ["api"]}


async def test_export_carries_the_rubric_and_judge_the_evaluation_used(client) -> None:
    stored = evaluation("stored-2")
    stored["config"]["rubric"] = "Answers must cite the policy."
    evaluation_id = store(stored, datetime(2026, 12, 1, tzinfo=UTC))

    body = (
        await client.post(
            f"{PREFIX}/optimize-export",
            json={"evaluation_id": evaluation_id, "selected_ids": ["refund"]},
        )
    ).json()

    assert body["suite"]["rubric"] == "Answers must cite the policy."
    assert body["suite"]["grader"]["model_id"] == "judge-1"


@pytest.mark.parametrize(
    ("selected", "code"),
    [([], "empty_selection"), (["nope"], "unknown_case")],
)
async def test_export_refusals_are_400_with_their_code(client, selected, code) -> None:
    evaluation_id = store(evaluation("stored-3"), datetime(2026, 12, 1, tzinfo=UTC))

    response = await client.post(
        f"{PREFIX}/optimize-export",
        json={"evaluation_id": evaluation_id, "selected_ids": selected},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == code


async def test_export_of_an_unknown_evaluation_is_not_found(client) -> None:
    response = await client.post(
        f"{PREFIX}/optimize-export",
        json={"evaluation_id": "no-such-evaluation", "selected_ids": ["refund"]},
    )

    assert response.status_code == 404


async def test_export_rejects_fields_it_does_not_know(client) -> None:
    response = await client.post(
        f"{PREFIX}/optimize-export",
        json={"evaluation_id": "x", "selected_ids": ["refund"], "api_key": "nope"},
    )

    assert response.status_code == 422


async def test_recheck_of_an_unchanged_suite_is_current(client) -> None:
    evaluation_id = store(evaluation("stored-4"), datetime(2026, 12, 1, tzinfo=UTC))
    report = (
        await client.post(
            f"{PREFIX}/optimize-export",
            json={"evaluation_id": evaluation_id, "selected_ids": ["refund"]},
        )
    ).json()["report"]

    response = await client.post(
        f"{PREFIX}/optimize-recheck",
        json={"evaluation_id": evaluation_id, "report": report},
    )

    assert response.status_code == 200
    assert response.json()["stale"] is False
    assert response.json()["refresh_offered"] is False


async def test_recheck_against_a_later_suite_with_a_changed_case_is_stale(client) -> None:
    first = store(evaluation("stored-5"), datetime(2026, 12, 1, tzinfo=UTC))
    report = (
        await client.post(
            f"{PREFIX}/optimize-export",
            json={"evaluation_id": first, "selected_ids": ["refund"]},
        )
    ).json()["report"]
    changed_cases = [dict(CASES[0], expected="Thirty days."), CASES[1]]
    later = store(evaluation("stored-6", cases=changed_cases), datetime(2026, 12, 2, tzinfo=UTC))

    response = await client.post(
        f"{PREFIX}/optimize-recheck",
        json={"evaluation_id": later, "report": report},
    )

    body = response.json()
    assert response.status_code == 200
    assert body["stale"] is True
    assert body["drift"]["changed_cases"] == ["refund"]


async def test_recheck_finds_regressions_no_selected_case_catches_in_the_new_history(
    client,
) -> None:
    reference_results = [
        {"id": "refund", "status": "passed", "score": 1.0, "scores": [1.0], "repeats": []},
        {"id": "hours", "status": "passed", "score": 1.0, "scores": [1.0], "repeats": []},
    ]
    candidate_results = [
        {"id": "refund", "status": "passed", "score": 1.0, "scores": [1.0], "repeats": []},
        {"id": "hours", "status": "failed", "score": 0.0, "scores": [0.0], "repeats": []},
    ]
    reference = dict(evaluation("ref-1", arm="reference", result_cases=reference_results))
    candidate = dict(evaluation("cand-1", arm="candidate", result_cases=candidate_results))
    reference_id = store(reference, datetime(2026, 12, 1, tzinfo=UTC))
    candidate_id = store(candidate, datetime(2026, 12, 2, tzinfo=UTC))
    report = (
        await client.post(
            f"{PREFIX}/optimize-export",
            json={"evaluation_id": candidate_id, "selected_ids": ["refund"]},
        )
    ).json()["report"]

    response = await client.post(
        f"{PREFIX}/optimize-recheck",
        json={
            "evaluation_id": candidate_id,
            "report": report,
            "reference_arm": "reference",
            "candidate_arm": "candidate",
            "since": "2020-01-01T00:00:00Z",
        },
    )

    body = response.json()
    assert response.status_code == 200
    assert body["drift"]["newly_missed_regressions"] == [f"{reference_id} vs {candidate_id}"]
    assert body["stale"] is True


async def test_recheck_of_something_that_is_not_a_report_is_400(client) -> None:
    evaluation_id = store(evaluation("stored-7"), datetime(2026, 12, 1, tzinfo=UTC))

    response = await client.post(
        f"{PREFIX}/optimize-recheck",
        json={"evaluation_id": evaluation_id, "report": {"kind": "other"}},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "malformed_report"
