"""``nimbus bench validate`` and ``bench grade``: they ask the stack, and run nothing here."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from nimbus.cli import remote
from tests.test_cli_bench import cli, world  # noqa: F401

VALIDATED = {"task_id": "t1", "state": "validated", "result": {"ok": True}}
FAILED = {
    "task_id": "t2",
    "state": "failed",
    "result": {"failing_gate": "reference", "error": "patch_failed"},
}
GRADED = {"job": "s#j1", "task_id": "t1", "state": "graded", "grade": {"status": "passed"}}
UNGRADED = {"job": "s#j2", "task_id": "t2", "state": "failed", "error": "fixture_retired"}


@pytest.fixture
def asked(world, monkeypatch) -> dict[str, Any]:  # noqa: F811
    """What the stack was asked, and what it answers."""
    found: dict[str, Any] = {"answer": {}, "requests": []}
    handle = world.handle

    def answering(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.startswith("/api/v1/benches/"):
            found["requests"].append((request.url.raw_path.decode(), json.loads(request.content)))
            return httpx.Response(200, json=found["answer"])
        return handle(request)

    monkeypatch.setattr(remote, "transport", httpx.MockTransport(answering))
    return found


def test_validate_asks_the_stack_and_fails_until_every_task_is_validated(asked):
    asked["answer"] = {"tasks": [VALIDATED, FAILED], "all_validated": False}
    done = cli("bench", "validate", "b1")
    assert done.code == 1
    assert "t2" in done.out and "reference" in done.out and "patch_failed" in done.out
    asked["answer"] = {"tasks": [VALIDATED], "all_validated": True}
    done = cli("bench", "validate", "b1", "--task", "t1", "--rerun", "--json")
    assert done.code == 0 and json.loads(done.out) == asked["answer"]
    assert asked["requests"] == [
        ("/api/v1/benches/b1/validate", {"rerun": False}),
        ("/api/v1/benches/b1/validate", {"rerun": True, "task_id": "t1"}),
    ]


def test_grade_asks_the_stack_and_fails_until_every_job_is_graded(asked):
    asked["answer"] = {"jobs": [GRADED, UNGRADED], "all_graded": False, "next_after": "s#j2"}
    done = cli("bench", "grade", "b1")
    assert done.code == 1 and "fixture_retired" in done.out and "--after s#j2" in done.err
    asked["answer"] = {"jobs": [GRADED], "all_graded": True}
    done = cli(
        *("bench", "grade", "b1", "--task", "t1", "--after", "s#j0"),
        *("--regrade-reason", "the cases changed"),
    )
    assert done.code == 0 and "passed" in done.out
    assert asked["requests"] == [
        ("/api/v1/benches/b1/grade", {"rerun": False}),
        (
            "/api/v1/benches/b1/grade",
            {
                "rerun": False,
                "task_id": "t1",
                "after": "s#j0",
                "regrade_reason": "the cases changed",
            },
        ),
    ]


@pytest.mark.parametrize("command", ["validate", "grade"])
def test_neither_takes_a_suite_file(asked, command):
    with pytest.raises(SystemExit) as caught:
        cli("bench", command, "b1", "--suite", "bench.yaml")
    assert caught.value.code == 2
    assert asked["requests"] == []


def test_sync_asks_the_stack_and_fails_while_a_job_is_waited_for(asked):
    kiro = {"job_id": "j2", "task_id": "t1", "team": "kiro", "trial": 1, "reason": "no_event"}
    waiting = [{**kiro, "last_sync": {"state": "failed", "error": "key refused"}}]
    asked["answer"] = {"stored": 1, "error": "key refused", "ingestion": {"waiting": waiting}}
    done = cli("bench", "sync", "b1", "--task", "t1")
    assert done.code == 1 and "j2" in done.out
    assert "1 job(s) stored, 1 still" in done.err and "key refused" in done.err
    asked["answer"] = {"stored": 1, "error": None, "ingestion": {"waiting": []}}
    assert cli("bench", "sync", "b1").code == 0


def test_sync_fails_while_jobs_on_record_cannot_be_graded_and_source_confirms_them(asked):
    found = {"waiting": [], "unverified": 1, "unverified_stacks": ["updraft-cloud"]}
    asked["answer"] = {"stored": 0, "error": None, "ingestion": found}
    done = cli("bench", "sync", "b1")
    assert done.code == 1 and "nimbus bench source b1 STACK" in done.err
    asked["answer"] = {"source": "updraft-cloud", "gradable": 1}
    done = cli("bench", "source", "b1", "updraft-cloud")
    assert done.code == 0 and "updraft-cloud" in done.out
    assert asked["requests"][-1] == ("/api/v1/benches/b1/source", {"stack": "updraft-cloud"})
