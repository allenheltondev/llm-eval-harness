"""``nimbus bench suite``: suite versions, launching and dispatching benchmarks, comparing.

The stack is answered from memory through ``remote.transport``; the routes themselves are
tested with the server (``test_suites.py``, ``test_benches.py``).
"""

from __future__ import annotations

import json
import types
from typing import Any

import httpx
import pytest

from nimbus.cli import bench_preflight, bench_suite, remote
from tests.test_cli_bench import STACK, cli

VERSION = {
    "format": "nimbus.suite/v2",
    "suite_id": "core",
    "revision": 1,
    "hash": "sha256:" + "f" * 64,
    "repository": "acme/sandbox",
    "tasks": [
        {"id": "retry", "issue": 17, "issue_title": "Retry", "tags": ["ui"], "difficulty": "hard"},
        {"id": "docs", "issue": 18, "issue_title": None, "tags": [], "difficulty": None},
    ],
}


def preflight(**overrides: Any) -> dict[str, Any]:
    body = {
        "benchmark_id": "b1",
        "ready": True,
        "cells": {"total": 2, "dispatched": 0, "refused": 0, "unsent": 2, "to_send": 2},
        "sample": {"tasks": 2, "teams": 1, "trials": 1, "trials_per_team": 2},
        "estimates": {
            "total": {
                "cost_usd": 2.0,
                "known_cost_usd": 2.0,
                "unknown_teams": [],
                "interval": None,
            },
            "per_team": {
                "a": {
                    "cells": 2,
                    "cost_usd": 2.0,
                    "interval": None,
                    "coverage": {"jobs": 4, "costed": 4},
                    "duration_ms_p50": None,
                    "duration_ms_p90": None,
                }
            },
        },
        "blockers": [],
        "warnings": [],
    }
    body.update(overrides)
    return body


class Stack:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.preflight = preflight()
        #: Each dispatch call's answer; a number is a failure's status.
        self.batches: list[Any] = [
            {
                "sent": [{"task_id": "retry", "team": "a", "trial": 1}],
                "refused": [],
                "remaining": 1,
            },
            {"sent": [{"task_id": "docs", "team": "a", "trial": 1}], "refused": [], "remaining": 0},
        ]
        self.comparison: dict[str, Any] = {
            "comparable": True,
            "reasons": [],
            "benchmarks": [
                {"benchmark_id": "b1", "tasks": {"retry": ["a", "b"]}, "reviewer": "rev",
                 "complete": True},
                {"benchmark_id": "b2", "tasks": {"retry": ["a", "b"]}, "reviewer": "rev",
                 "complete": False},
            ],
        }  # fmt: skip

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.removeprefix("/api/v1")
        if path == "/suites" and request.method == "GET":
            return httpx.Response(200, json={"items": [{**VERSION, "task_count": 2}]})
        if path == "/suites":
            return httpx.Response(201, json={**VERSION, "created": True})
        if path.startswith("/suites/core/revisions/") and path.endswith("/launch"):
            body = json.loads(request.content)
            bench = {
                "benchmark_id": body.get("benchmark_id") or "b1",
                "workflow": body["workflow"],
                "actor": body.get("actor") or "octocat",
                "teams": body["teams"],
                "trials": body["trials"],
                "tasks": VERSION["tasks"],
                "suite": {"suite_id": "core", "revision": 1, "hash": VERSION["hash"]},
            }
            return httpx.Response(201, json=bench)
        if path.startswith("/suites/core/revisions/"):
            return httpx.Response(200, json=VERSION)
        if path.endswith("/preflight"):
            return httpx.Response(200, json=self.preflight)
        if path.endswith("/dispatch"):
            batch = self.batches.pop(0)
            if isinstance(batch, int):
                return httpx.Response(batch, json={"error": {"message": "stack is down"}})
            return httpx.Response(200, json={"benchmark_id": "b1", "total": 2, **batch})
        if path == "/agent-jobs/benchmark-comparison":
            return httpx.Response(200, json=self.comparison)
        return httpx.Response(404, json={"error": {"message": "not found"}})

    def posted(self, suffix: str) -> list[dict[str, Any]]:
        return [
            json.loads(r.content)
            for r in self.requests
            if r.method == "POST" and r.url.path.endswith(suffix)
        ]


@pytest.fixture
def stack(tmp_path, monkeypatch) -> Stack:
    monkeypatch.setenv("NIMBUS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.delenv("EVALHARNESS_CONFIG_DIR", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    remote.save_login(remote.Login(url=STACK))
    stack = Stack()
    monkeypatch.setattr(remote, "transport", httpx.MockTransport(stack.handle))
    monkeypatch.setattr(bench_preflight, "confirm", lambda question, err: False)
    monkeypatch.setattr(bench_suite, "CAPACITY_POLL_SECONDS", 0.0)
    return stack


def test_list_show_and_snapshot(stack):
    listed = cli("bench", "suite", "list")
    assert "core@1" in listed.out and "TASKS" in listed.out
    shown = cli("bench", "suite", "show", "core@1")
    assert "retry" in shown.out and "#17" in shown.out and "hard" in shown.out
    assert "Retry" in shown.out
    made = cli(
        "bench", "suite", "snapshot", "b1", "--suite-id", "core", "--difficulty", "retry=hard"
    )
    assert made.code == 0 and made.out == "core@1\n" and "2 task(s)" in made.err
    assert stack.posted("/suites")[-1] == {
        "suite_id": "core",
        "bench": "b1",
        "difficulty": {"retry": "hard"},
        "description": None,
    }


def test_launch_sends_teams_and_trials_then_preflights_and_dispatches_every_batch(stack):
    result = cli(
        "bench", "suite", "launch", "core@1", "--workflow", "build", "--team", "a",
        "--team", "b", "--team", "a", "--actor", "octocat", "--trials", "2",
        "--benchmark-id", "b1", "--yes",
    )  # fmt: skip
    assert result.code == 0, result.err
    assert result.out == "b1\n"
    assert stack.posted("/launch") == [
        {
            "workflow": "build",
            "teams": ["a", "b"],
            "trials": 2,
            "actor": "octocat",
            "benchmark_id": "b1",
        }
    ]
    assert "launched b1 from core@1: 8 cell(s)" in result.err
    assert "| preflight: 2 of 2 job(s) to send; 2 task(s) x 1 team(s)" in result.err
    assert "|   a: 2 job(s), $2.00" in result.err
    passes = {body["pass"] for body in stack.posted("/dispatch")}
    assert len(stack.posted("/dispatch")) == 2 and len(passes) == 1
    assert stack.posted("/dispatch")[0] == {"pass": passes.pop(), "until_full": True}
    assert "b1: 2 cell(s) sent this pass of 2" in result.err


def test_launch_without_dispatch_sends_nothing(stack):
    argv = ("bench", "suite", "launch", "core", "--workflow", "w", "--team", "a")
    result = cli(*argv, "--no-dispatch", "--json")
    assert result.code == 0
    assert json.loads(result.out)["dispatch"] is None
    assert "actor" not in stack.posted("/launch")[0]
    assert stack.posted("/dispatch") == [] and stack.posted("/preflight") == []


def test_warnings_need_a_yes_and_blockers_stop_the_dispatch(stack):
    stack.preflight = preflight(warnings=[{"code": "small_sample", "message": "2 task(s)"}])
    declined = cli("bench", "suite", "dispatch", "b1")
    assert declined.code == 2 and "confirm the preflight's warnings" in declined.err
    assert stack.posted("/dispatch") == []
    stack.preflight = preflight(blockers=[{"code": "workflow_missing", "message": "gone"}])
    blocked = cli("bench", "suite", "dispatch", "b1", "--yes")
    assert blocked.code == 2 and "| blocker: gone" in blocked.err
    assert stack.posted("/dispatch") == []


def batch(sent: int, remaining: int, reason: str | None = None) -> dict[str, Any]:
    cells = [{"task_id": f"t{n}", "team": "a", "trial": 1} for n in range(sent)]
    capacity = {"capacity": {"reason": reason, "jobs": remaining}} if reason else {}
    return {"sent": cells, "refused": [], "remaining": remaining, **capacity}


def test_dispatch_waits_for_room_until_every_cell_started(stack):
    full = [batch(0, 4, "concurrent_jobs")] * 300
    stack.batches = [batch(2, 4, "concurrent_jobs"), *full, batch(4, 0)]
    result = cli("bench", "suite", "dispatch", "b1", "--yes")
    assert result.code == 0, result.err
    assert stack.batches == [] and len({b["pass"] for b in stack.posted("/dispatch")}) == 1
    # Said once, not at every round.
    assert result.err.count("2 job(s) started, 4 waiting") == 1
    assert "6 cell(s) sent" in result.err


def test_dispatch_gives_up_when_nothing_starts(stack, monkeypatch):
    now = iter(range(0, 100_000, 60))
    monkeypatch.setattr(bench_suite, "time", types.SimpleNamespace(monotonic=lambda: next(now)))
    stack.batches = [batch(0, 4, "jobs_per_day")] * 50
    argv = ("bench", "suite", "dispatch", "b1", "--yes", "--capacity-wait-minutes", "10")
    result = cli(*argv)
    assert result.code == 1 and len(stack.posted("/dispatch")) == 10
    assert "resets at 00:00 UTC" in result.err
    assert "gave up on 4 job(s): none started for 10 minutes" in result.err


def test_a_failed_call_does_not_end_a_dispatch_under_way(stack):
    stack.batches = [batch(1, 4, "concurrent_jobs"), 503, 502, batch(4, 0)]
    result = cli("bench", "suite", "dispatch", "b1", "--yes")
    assert result.code == 0, result.err
    assert "5 cell(s) sent" in result.err and result.err.count("trying again") == 2

    # The first call's failure does, and so does one that lasts.
    stack.batches = [503]
    assert cli("bench", "suite", "dispatch", "b1", "--yes").code != 0
    stack.batches = [batch(1, 4, "concurrent_jobs"), *[503] * 50]
    assert cli("bench", "suite", "dispatch", "b1", "--yes").code != 0
    assert len(stack.batches) == 50 - bench_suite.MAX_DISPATCH_FAILURES - 1


def test_dispatch_without_waiting_tries_each_cell_once(stack):
    cli("bench", "suite", "dispatch", "b1", "--yes", "--capacity-wait-minutes", "0")
    assert all("until_full" not in b for b in stack.posted("/dispatch"))


def test_a_refused_cell_fails_the_dispatch_and_is_named(stack):
    stack.batches = [
        {
            "sent": [],
            "refused": [{"task_id": "docs", "team": "a", "trial": 1, "disposition": "nope"}],
            "remaining": 0,
        }
    ]
    result = cli("bench", "suite", "dispatch", "b1", "--yes", "--json")
    assert result.code == 1
    assert "refused docs x a #1: nope" in result.err
    assert json.loads(result.out)["refused"][0]["task_id"] == "docs"


def test_compare_reads_the_comparison_and_exits_on_its_verdict(stack):
    result = cli("bench", "suite", "compare", "b1", "b2")
    assert result.code == 0
    asked = stack.requests[-1]
    assert asked.url.path == "/api/v1/agent-jobs/benchmark-comparison"
    assert asked.url.params.get_list("benchmark") == ["b1", "b2"]
    assert "b1: 1/1 task(s) ran one base and issue, reviewer rev" in result.out
    assert "b2: 1/1 task(s) ran one base and issue, reviewer rev, incomplete" in result.out
    assert result.out.rstrip().endswith("comparable")
    stack.comparison = {**stack.comparison, "comparable": False, "reasons": ["other reviewer"]}
    differs = cli("bench", "suite", "compare", "b1", "b2")
    assert differs.code == 1 and "NOT comparable" in differs.out and "other reviewer" in differs.out
    assert (
        json.loads(cli("bench", "suite", "compare", "b1", "b2", "--json").out)["comparable"]
        is False
    )


def test_references():
    assert bench_suite.parse_ref("core") == ("core", "latest")
    assert bench_suite.parse_ref("core@4") == ("core", "4")
    for bad in ("core@x", "@1", "no spaces"):
        with pytest.raises(Exception, match="expected SUITE_ID"):
            bench_suite.parse_ref(bad)


def test_a_dispatch_names_the_cells_that_were_not_sent(stack):
    message = "off: no enabled agent in Updraft (disabled: a)"
    cell = {
        "task_id": "retry",
        "team": "off",
        "trial": 1,
        "reasons": [{"code": "team_no_enabled_agent", "message": message}],
    }
    refused = {
        "task_id": "docs",
        "team": "b",
        "trial": 1,
        "disposition": "invalid_team",
        "message": "it would review itself",
    }
    stack.batches = [{"sent": [], "refused": [refused], "remaining": 0, "blocked": [cell]}]
    result = cli("bench", "suite", "dispatch", "b1", "--yes", "--json")
    assert result.code == 1
    assert f"|   not sent retry x off #1: {message}" in result.err
    assert "|   refused docs x b #1: invalid_team (it would review itself)" in result.err
    assert json.loads(result.out)["blocked"] == [cell]
