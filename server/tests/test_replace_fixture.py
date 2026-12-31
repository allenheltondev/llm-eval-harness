"""``replace_bench_fixture``: a task's faulty hidden tests replaced after its jobs ran, over the
real routes, tools, broker and grader (as ``test_grade_bench``)."""

# ruff: noqa: F811 - the fixtures are imported, then named as parameters
from __future__ import annotations

from typing import Any

import pytest

from nimbus.agentjobs.benches import BenchStore, decided_on_replaced
from nimbus.agentjobs.grades import GradeStore
from nimbus.agentjobs.merges import MergeDecision
from nimbus.agentjobs.merges import record as decide
from nimbus.config import Settings, get_settings
from nimbus.mcpserver import server as server_module
from nimbus.mcpserver.backend import InProcessBackend
from nimbus.mcpserver.grant import local_grant
from nimbus.mcpserver.server import ServerDeps, build_server
from nimbus.mcpserver.tools import bench_dispatch, bench_groupings, bench_reports
from nimbus.routers import agent_jobs, benches
from nimbus.routers import bench_groupings as groupings_router
from nimbus.routers.agent_jobs import get_optional_bench_store
from tests.test_benches import FakeUpdraft
from tests.test_cli_bench_grading import CHECK, IMAGE, case, file, repos  # noqa: F401
from tests.test_grade_bench import FIXED, HALF, grade, graded, job, ready  # noqa: F401
from tests.test_mcpserver_bench_dispatch import call, refused
from tests.test_stored_fixtures import (  # noqa: F401
    bucket,
    docker,
    machines,
    s3,
    settings,
    store,
    table,
)
from tests.test_suites import make_app
from tests.test_validate_bench import stored_task


@pytest.fixture
def server(table, machines, monkeypatch):
    """The bench tools, the comparison's among them."""
    modules = [("bench", m) for m in (bench_dispatch, bench_reports, bench_groupings)]
    monkeypatch.setattr(server_module, "TOOL_MODULES", modules)
    monkeypatch.setattr(server_module, "requirement_met", lambda requires, ctx: True)
    app = make_app(table, FakeUpdraft())
    app.include_router(groupings_router.router, prefix="/api/v1")
    app.include_router(agent_jobs.router, prefix="/api/v1")
    app.dependency_overrides[benches.get_validation_starter] = lambda: machines
    app.dependency_overrides[get_settings] = settings
    app.dependency_overrides[get_optional_bench_store] = lambda: BenchStore(table)
    backend = InProcessBackend(app, local_grant(), "cid")
    return build_server(local_grant(), ServerDeps(Settings(), backend, "cid"))


#: Right, but not in the letter case the first tests looked for.
SHAPED = "FIRST\nSECOND\n"
WHY = "The tests looked for one letter case the issue does not ask for."
TOOL = "replace_bench_fixture"


async def corrected(server, repos, table, s3, machines, *, validate: bool = True) -> str:
    """The corrected fixture, kept and validated on a bench of its own."""
    files = case(**{"hidden/hidden/check.sh": file(CHECK.replace("grep -q", "grep -qi"))})
    kept, _ = store(table, s3).add(files, label="corrected", added_by="allen")
    if validate:
        spec = {"benchmark_id": "fix", "workflow": "build", "grading": {"image": IMAGE}}
        await call(server, "create_bench", spec)
        tasks = [stored_task(repos.base, kept["id"])]
        await call(server, "add_bench_tasks", {"benchmark_id": "fix", "tasks": tasks})
        await call(server, "validate_bench", {"benchmark_id": "fix"})
        machines.report()
        done = await call(server, "validate_bench", {"benchmark_id": "fix"})
        assert done["tasks"][0]["state"] == "validated", done
    return kept["id"]


def asked(found: str, **more: Any) -> dict[str, Any]:
    return {"benchmark_id": "b1", "task_id": "t1", "stored_fixture": found, "reason": WHY, **more}


async def compared(server) -> dict[str, Any]:
    return await call(
        server, "compare_bench_arms", {"benchmark_ids": ["b1"], "include_cells": True}
    )


async def test_the_same_heads_are_graded_again_by_the_corrected_tests(
    server, repos, table, s3, ready
):
    right, shaped, half = (
        job(table, repos, app, n) for n, app in enumerate((FIXED, SHAPED, HALF), 1)
    )
    before = await graded(server, ready)
    assert [before[j]["grade"]["status"] for j in (right, shaped, half)] == [
        "passed",
        "failed",
        "failed",
    ]
    old = before[right]["grade"]["validation"]
    decide(
        table,
        "default",
        MergeDecision(task_id="t1", benchmark_id="b1", outcome="all_failed", rationale="none"),
    )
    assert (await compared(server))["merges"]["decided_on_replaced_tests"] == []

    found = await corrected(server, repos, table, s3, ready)
    answer = await call(server, TOOL, asked(found))
    assert answer["replaced"]["validation"] == old != answer["validation"]
    assert answer["replaced"]["reason"] == WHY and answer["replaced"]["by"]
    assert "grade_bench" in answer["next"] and "merge" in answer["next"]

    # No grade by the old tests counts any more, the pass included.
    now = await compared(server)
    outcomes = now["totals"]["outcomes"]
    assert outcomes["ungraded"] == 3 and outcomes["full_pass"] == 0

    after = await graded(server, ready)
    assert [after[j]["grade"]["status"] for j in (right, shaped, half)] == [
        "passed",
        "passed",
        "failed",
    ]
    for each in (right, shaped, half):
        assert after[each]["head_sha"] == before[each]["head_sha"]
        assert after[each]["grade"]["validation"] == answer["validation"]
        kept = [e["hidden_tests"]["validation"] for e in GradeStore(table).history("b1", each)]
        assert kept == [old, answer["validation"]]

    report = await call(server, "get_bench_report", {"benchmark_id": "b1"})
    assert [e["reason"] for e in report["fixture_replacements"]] == [WHY]
    assert report["merges"]["decided_on_replaced_tests"] == ["t1"]
    assert any("Hidden tests were replaced" in w for w in report["warnings"])
    now = await compared(server)
    assert (now["totals"]["outcomes"]["full_pass"], now["totals"]["outcomes"]["partial"]) == (2, 1)
    # What was decided stays decided, and says what it was decided on.
    assert now["merges"]["all_failed"] == 1
    assert now["merges"]["decided_on_replaced_tests"] == ["t1"]
    assert now["fixture_replacements"][0]["benchmark_id"] == "b1"
    [said] = [w for w in now["warnings"] if w.startswith("These merge decisions")]
    assert said.endswith("counted as recorded: t1.")

    # Decided again, on the new grades.
    decide(
        table,
        "default",
        MergeDecision(
            task_id="t1", benchmark_id="b1", pr_number=34, arm="flash", rationale="passed"
        ),
    )
    assert (await compared(server))["merges"]["decided_on_replaced_tests"] == []


async def test_only_a_fixture_validated_for_this_very_task_replaces_one(
    server, repos, table, s3, ready
):
    bench = await call(server, "get_bench", {"benchmark_id": "b1"})
    current = bench["tasks"][0]["stored_fixture"]
    assert "already graded by exactly" in await refused(server, TOOL, asked(current))
    assert "No task" in await refused(server, TOOL, asked(current, task_id="nope"))

    found = await corrected(server, repos, table, s3, ready, validate=False)
    assert "no ok validation" in await refused(server, TOOL, asked(found))
    await corrected(server, repos, table, s3, ready)
    # Validated, but run by another command than it was validated with.
    other = {**bench["tasks"][0]["hidden_tests"], "command": "sh hidden/check.sh -v"}
    assert "no ok validation" in await refused(server, TOOL, asked(found, hidden_tests=other))
    assert await call(server, "get_bench", {"benchmark_id": "b1"}) == bench

    await call(server, TOOL, asked(found))
    changed = await call(server, "get_bench", {"benchmark_id": "b1"})
    [task] = changed["tasks"]
    assert task["stored_fixture"] == found and task["validation"]["validated"] is True
    assert task["base"] == bench["tasks"][0]["base"]
    # Its tags still change, and naming the first fixture again is still refused.
    again = [{**stored_task(repos.base, found), "tags": ["x"]}]
    await call(server, "add_bench_tasks", {"benchmark_id": "b1", "tasks": again})
    [task] = (await call(server, "get_bench", {"benchmark_id": "b1"}))["tasks"]
    assert task["tags"] == ["x"] and len(task["fixture_history"]) == 1
    # And back, with both changes kept.
    await call(server, TOOL, asked(current, reason="It was right after all."))
    [task] = (await call(server, "get_bench", {"benchmark_id": "b1"}))["tasks"]
    assert [e["replaced_by"] for e in task["fixture_history"]] == [found, current]


async def test_an_ungraded_task_has_nothing_to_replace(server, repos, table, s3, ready):
    tasks = [{"id": "plain", "issue": 3}]
    await call(server, "add_bench_tasks", {"benchmark_id": "b1", "tasks": tasks})
    said = await refused(server, TOOL, asked("a" * 64, task_id="plain"))
    assert "no hidden tests" in said


def test_only_decisions_older_than_the_last_replacement_are_named():
    replaced = [
        {"task_id": "a", "at": "2026-12-30T00:00:00+00:00"},
        {"task_id": "a", "at": "2026-12-31T12:00:00+00:00"},
    ]
    rows = [
        {"task_id": "a", "decided_at": "2026-12-31T11:00:00Z"},
        {"task_id": "b", "decided_at": "2026-12-01T00:00:00Z"},
    ]
    assert decided_on_replaced(replaced, rows) == ["a"]
    assert decided_on_replaced(replaced, [{**rows[0], "decided_at": "2026-12-31T13:00:00Z"}]) == []
