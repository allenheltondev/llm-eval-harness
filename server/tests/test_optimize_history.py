"""Compatible-history selection for suite optimization (#115)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.config import Settings
from nimbus.errors import register_exception_handlers
from nimbus.evals.optimize_history import OptimizeHistoryError, select_compatible_history
from nimbus.routers import runs
from nimbus.store import db
from nimbus.store.repo import get_history_repo

CASES = [
    {"id": "refund", "input": "Can I get a refund?", "expected": "14 days."},
    {"id": "hours", "input": "Sunday hours?", "criteria": "Must say 10am."},
]


def evaluation(
    evaluation_id: str,
    *,
    ts: str = "2026-12-01T00:00:00+00:00",
    arm: str | None = "reference",
    cases: list[dict[str, Any]] | None = None,
    result_cases: list[dict[str, Any]] | None = None,
    **config_overrides: Any,
) -> dict[str, Any]:
    suite = {
        "name": "support",
        "run_config": {"provider": "bedrock", "model_id": "model-a"},
        "cases": deepcopy(cases if cases is not None else CASES),
        "repeats": 2,
        "pass_threshold": 0.7,
    }
    suite.update(config_overrides.pop("suite", {}))
    config: dict[str, Any] = {
        "kind": "suite",
        "rubric": None,
        "grader": {"provider": "bedrock", "model_id": "judge-1", "system_prompt": None},
        "suite": suite,
    }
    if arm is not None:
        config["arm"] = {"name": arm}
    config.update(config_overrides)
    if result_cases is None:
        result_cases = [
            {
                "id": "refund",
                "status": "passed",
                "score": 0.9,
                "scores": [0.9, 0.9],
                "repeats": [
                    {"run_id": "r1", "ran": True, "score": 0.9},
                    {"run_id": "r2", "ran": True, "score": 0.9},
                ],
                "run_ids": ["r1", "r2"],
            },
            {
                "id": "hours",
                "status": "failed",
                "score": 0.4,
                "scores": [0.4, 0.4],
                "repeats": [
                    {"run_id": "r3", "ran": True, "score": 0.4},
                    {"run_id": "r4", "ran": True, "score": 0.4},
                ],
                "run_ids": ["r3", "r4"],
            },
        ]
    return {
        "id": evaluation_id,
        "ts": ts,
        "kind": "suite",
        "status": "completed",
        "config": config,
        "run_ids": [],
        "result": {"cases": result_cases},
    }


def reasons(preview: dict[str, Any]) -> dict[str | None, str]:
    return {entry["evaluation_id"]: entry["reason"] for entry in preview["exclusions"]}


def test_reordered_cases_and_category_labels_stay_compatible() -> None:
    older = evaluation(
        "old", ts="2026-11-01T00:00:00+00:00", cases=[dict(CASES[1], category="ui"), CASES[0]]
    )
    latest = evaluation("new", arm="candidate")
    preview = select_compatible_history([older, latest], suite_name="support")
    assert [e["evaluation_id"] for e in preview["compatible"]] == ["old", "new"]
    assert preview["source"]["case_ids"] == ["hours", "refund"]
    assert preview["source"]["canonical_evaluation_id"] == "new"
    assert preview["arms"] == [
        {"arm": "candidate", "evaluations": ["new"], "count": 1},
        {"arm": "reference", "evaluations": ["old"], "count": 1},
    ]


def test_changed_prompt_rubric_and_threshold_are_excluded_with_reasons() -> None:
    changed = deepcopy(CASES)
    changed[0]["input"] = "A different question?"
    preview = select_compatible_history(
        [
            evaluation("changed", ts="2026-11-01T00:00:00+00:00", cases=changed),
            evaluation("rubric", ts="2026-11-02T00:00:00+00:00", rubric="Grade strictly."),
            evaluation(
                "judge",
                ts="2026-11-03T00:00:00+00:00",
                grader={"provider": "bedrock", "model_id": "judge-2", "system_prompt": None},
            ),
            evaluation("threshold", ts="2026-11-04T00:00:00+00:00", suite={"pass_threshold": 0.8}),
            evaluation("latest"),
        ],
        suite_name="support",
    )
    assert [e["evaluation_id"] for e in preview["compatible"]] == ["latest"]
    assert reasons(preview) == {
        "changed": "incompatible_case_definition",
        "rubric": "incompatible_rubric",
        "judge": "incompatible_rubric",
        "threshold": "incompatible_threshold",
    }
    changed_entry = preview["exclusions"][0]
    assert changed_entry["detail"]["changed_cases"] == ["refund"]


def test_missing_error_and_failure_are_distinct_and_repeats_stay_put() -> None:
    result_cases = [
        {
            "id": "refund",
            "status": "judge_error",
            "score": None,
            "scores": [0.9, None],
            "repeats": [
                {"run_id": "r1", "ran": True, "score": 0.9},
                {"run_id": "r2", "ran": True, "score": None},
            ],
            "run_ids": ["r1", "r2"],
            "error": {"code": "judge_error", "message": "no verdict"},
        },
        # "hours" absent entirely: missing, not failed.
    ]
    preview = select_compatible_history(
        [evaluation("only", result_cases=result_cases)], suite_name="support"
    )
    entry = preview["compatible"][0]
    by_id = {case["id"]: case for case in entry["cases"]}
    assert by_id["refund"]["outcome"] == "error"
    assert by_id["refund"]["status"] == "judge_error"
    assert [r["run_id"] for r in by_id["refund"]["repeats"]] == ["r1", "r2"]
    assert by_id["hours"]["outcome"] == "missing"
    assert entry["counts"] == {"passed": 0, "failed": 0, "error": 1, "missing": 1}


def test_window_suite_kind_and_incomplete_exclusions() -> None:
    other = evaluation("other")
    other["config"]["suite"]["name"] = "billing"
    running = evaluation("running", ts="2026-11-20T00:00:00+00:00")
    running["status"] = "running"
    preview = select_compatible_history(
        [
            evaluation("early", ts="2026-10-01T00:00:00+00:00"),
            other,
            running,
            {
                "id": "det",
                "ts": "2026-11-21T00:00:00+00:00",
                "kind": "determinism",
                "status": "completed",
                "config": {},
                "result": {},
            },
            evaluation("latest"),
        ],
        suite_name="support",
        since=datetime(2026, 11, 1, tzinfo=UTC),
        until=datetime(2026, 12, 31, tzinfo=UTC),
    )
    assert reasons(preview) == {
        "early": "outside_window",
        "other": "different_suite",
        "running": "incomplete",
        "det": "not_suite",
    }


def test_restricted_history_leaks_no_identity() -> None:
    theirs = evaluation("secret", user="someone-else")
    mine = evaluation("mine", ts="2026-11-01T00:00:00+00:00", user="me")
    preview = select_compatible_history([theirs, mine], suite_name="support", viewer_user="me")
    assert [e["evaluation_id"] for e in preview["compatible"]] == ["mine"]
    assert preview["exclusions"] == [
        {
            "evaluation_id": None,
            "reason": "restricted",
            "message": "Recorded by another user; its history is not shown.",
        }
    ]
    # Local history (no viewer) restricts nothing.
    local = select_compatible_history([theirs], suite_name="support")
    assert [e["evaluation_id"] for e in local["compatible"]] == ["secret"]


def test_paired_arms_keep_each_evaluations_repeats_separate() -> None:
    preview = select_compatible_history(
        [
            evaluation("ref-1", ts="2026-11-01T00:00:00+00:00"),
            evaluation("ref-2", ts="2026-11-02T00:00:00+00:00"),
            evaluation("cand-1", arm="candidate"),
        ],
        suite_name="support",
        reference_arm="reference",
        candidate_arm="candidate",
    )
    paired = preview["paired"]
    assert paired["reference_evaluations"] == ["ref-1", "ref-2"]
    refund = next(row for row in paired["cases"] if row["id"] == "refund")
    assert [o["evaluation_id"] for o in refund["reference"]] == ["ref-1", "ref-2"]
    assert all(len(o["repeats"]) == 2 for o in refund["reference"])
    # Two reference evaluations: no single pair to call decidable.
    assert refund["paired"] is False
    assert paired["paired_cases"] == 0


def test_arm_selection_errors() -> None:
    history = [evaluation("only")]
    with pytest.raises(OptimizeHistoryError) as same:
        select_compatible_history(
            history, suite_name="support", reference_arm="reference", candidate_arm="reference"
        )
    assert same.value.code == "optimize_same_arm"
    with pytest.raises(OptimizeHistoryError) as unknown:
        select_compatible_history(
            history, suite_name="support", reference_arm="reference", candidate_arm="nope"
        )
    assert unknown.value.code == "optimize_unknown_arm"
    with pytest.raises(OptimizeHistoryError):
        select_compatible_history(history, suite_name="support", reference_arm="reference")


def test_no_compatible_history_is_an_empty_preview_not_an_error() -> None:
    preview = select_compatible_history([], suite_name="support")
    assert preview["source"] is None
    assert preview["compatible"] == [] and preview["arms"] == []


@pytest.fixture
def initialized_db(tmp_path):
    return db.init_db(str(tmp_path / "optimize-api.db"))


@pytest.fixture
async def client(initialized_db) -> AsyncIterator[httpx.AsyncClient]:
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(runs.router, prefix="/api/v1")
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


async def test_optimize_history_route(client: httpx.AsyncClient) -> None:
    repo = get_history_repo(Settings(_env_file=None))
    for arm in ("reference", "candidate"):
        stored = evaluation(f"stored-{arm}", arm=arm)
        record = repo.create_evaluation(
            kind="suite", run_ids=[], config=stored["config"], status="pending"
        )
        repo.update_evaluation(record.id, status="completed", result=stored["result"])
    response = await client.get(
        "/api/v1/evaluations/optimize-history",
        params={
            "suite_name": "support",
            "reference_arm": "reference",
            "candidate_arm": "candidate",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["source"]["suite_name"] == "support"
    assert len(body["compatible"]) == 2
    assert body["paired"]["paired_cases"] == 2
    assert body["truncated"] is False
