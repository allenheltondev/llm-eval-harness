"""``nimbus bench``: the suite file, team runs dispatched to Updraft, waiting, the report.

Nothing here touches the network: Updraft and the harness are both answered by
one ``httpx.MockTransport`` swapped in through ``remote.transport``, and the wait
loop runs on a fake clock.
"""

from __future__ import annotations

import copy
import io
import json
import types
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import yaml
from fastapi import FastAPI

from nimbus.cli import bench, bench_preflight, remote, render
from nimbus.cli.main import main

UPDRAFT = "https://updraft.example.com"
STACK = "https://harness.example.com"
KEY = "upd_live_0123456789abcdef"
OTHER = "upd_live_fedcba9876543210"

SUITE = {
    "updraft": {"url": UPDRAFT, "api_key": KEY},
    "repository": "owner/benchmark-repo",
    "workflow": "implement",
    "actor": "octocat",
    "teams": ["flash", "baseline"],
    "tasks": [
        {"id": "add-retry-backoff", "issue": 14, "tags": ["payments"]},
        {"id": "fix-pagination", "issue": 15},
    ],
    "timeout_minutes": 30,
}
#: The suite with no key of its own.
KEYED = {**SUITE, "updraft": {"url": UPDRAFT}}
TASKS = ("add-retry-backoff", "fix-pagination")
ARMS = ("flash", "baseline")


def result_of(outcome: str, task_id: str, arm: str, trial: int = 1) -> dict[str, Any]:
    done = outcome != "pending"
    return {
        "job_id": f"job_{task_id}_{arm}_{trial}" if done else None,
        "outcome": outcome,
        "merge_ready": outcome == "success" if done else None,
        "acceptance_met": True if done else None,
        "ci_passed": True if done else None,
        "reviewer": "rev" if done else None,
        "rounds": 1,
        "cost_usd": 0.12,
        "duration_ms": 61000,
        "trial": trial,
    }


def report(
    benchmark_id: str, outcomes: dict[tuple[str, str], str], trials: int = 1
) -> dict[str, Any]:
    """A report in the server's shape; a (task, arm) missing from ``outcomes`` has no job
    yet. With trials, ``outcomes`` may also key ``(task, arm, trial)``."""
    tasks = []
    pending = 0
    for task_id in TASKS:
        results = {}
        for arm in ARMS:
            listed = [
                result_of(
                    outcomes.get((task_id, arm, n), outcomes.get((task_id, arm), "pending")),
                    task_id,
                    arm,
                    n,
                )
                for n in range(1, trials + 1)
            ]
            pending += sum(1 for t in listed if t["outcome"] == "pending")
            outcome = "pending" if any(t["outcome"] == "pending" for t in listed) else "success"
            results[arm] = {**listed[0], "outcome": outcome, "trials": listed}
        tasks.append(
            {
                "task_id": task_id,
                "tier": None,
                "ran": {
                    "status": "comparable",
                    "base_sha": "a" * 40,
                    "issue_fingerprint": "b" * 16,
                    "base_shas": ["a" * 40],
                    "issue_fingerprints": ["b" * 16],
                },
                "results": results,
            }
        )
    rate = {"rate": 1.0, "interval": [0.34, 1.0], "successes": 2, "trials": 2}
    summary = {
        arm: {
            "success_rate": {"rate": 0.5, "interval": [0.09, 0.91], "successes": 1, "trials": 2},
            "merge_ready_rate": rate,
            "acceptance_met_rate": rate,
            "ci_pass_rate": rate,
            "headline": "merge_ready_rate",
            "mean_rounds": 1.0,
            "cost_per_success": 0.24,
            "median_duration_ms": 61000,
            "completed": 2,
            "pending": 0,
        }
        for arm in ARMS
    }
    return {
        "benchmark_id": benchmark_id,
        "basis": "paired",
        "primary_metric": "merge_ready_rate",
        "grading_issues": [],
        "complete": pending == 0,
        "pending": pending,
        "window": {"since": "2026-12-01T00:00:00+00:00", "until": "2026-12-17T00:00:00+00:00"},
        "truncated": False,
        "arms": list(ARMS),
        "trials": trials,
        "tasks": tasks,
        "summary": summary,
        "pairs": [
            {
                "a": "flash",
                "b": "baseline",
                "metric": "merge_ready",
                "a_only": 0,
                "b_only": 1,
                "both": 1,
                "neither": 0,
                "mcnemar_p": 1.0,
                "distinguishable": False,
            }
        ],
        "warnings": ["2 paired tasks: too few to tell the arms apart"],
    }


ALL_DONE = {
    ("add-retry-backoff", "flash"): "success",
    ("add-retry-backoff", "baseline"): "success",
    ("fix-pagination", "flash"): "failure",
    ("fix-pagination", "baseline"): "success",
}


class World:
    """Updraft's catalog and runs routes and the harness's report routes, from memory."""

    def __init__(self) -> None:
        self.dispatched: list[tuple[dict[str, Any], httpx.Headers]] = []
        self.harness: list[httpx.Request] = []
        #: What the stack answers a batch of grades with, when not just a bare 200.
        self.grades_answer: dict[str, Any] | None = None
        #: taskId -> (status, body) answers to a whole request, in turn; default 200. A
        #: ``None`` status takes the request and loses its answer.
        self.refuse: dict[str, list[tuple[int, dict[str, Any]]]] = {}
        #: (taskId, team) -> (status, disposition) of that team's run, in turn.
        self.refuse_team: dict[tuple[str, str], list[tuple[int, str]]] = {}
        #: The commits Updraft answers when a request names none, in turn (then the last).
        self.heads: list[str] = ["c" * 40]
        self.seen: set[tuple[str, str, str, int]] = set()
        #: How many jobs Updraft runs at once (``None``: no limit), and per team; and how
        #: many finish, oldest first, before each request after the first pass.
        self.slots: int | None = None
        self.team_slots: dict[str, int] = {}
        self.finish_each = 0
        self.running: list[tuple[str, str, str, int]] = []
        self.most_running = 0
        #: The base each (benchmarkId, taskId, trial) was first started from.
        self.pins: dict[tuple[str, str, int], str] = {}
        #: How many answers to lose after the request was taken; the head moves on each.
        self.lose = 0
        #: Successive answers to the report route: a dict, or 404.
        self.reports: list[dict[str, Any] | int] = []
        self.refuse_records = False
        self.runs_page: dict[str, Any] = {"items": []}
        #: Updraft's catalog (``None``: 404) and the stack's cost history (``None``: 404),
        #: read by the preflight (#97).
        self.catalog: dict[str, Any] | None = None
        self.history: dict[str, Any] | None = None
        self.preflight_reads: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(("/api/team-runs/catalog", "/benchmark-cost-history")):
            self.preflight_reads.append(request)
            answer = self.catalog if request.url.path.endswith("catalog") else self.history
            if answer is None:
                return httpx.Response(404, json={"error": {"message": "not found"}})
            return httpx.Response(200, json=answer)
        if request.url.host == "updraft.example.com":
            body = json.loads(request.content)
            self.dispatched.append((body, request.headers))
            tags = body["tags"]
            task, trial = tags["taskId"], tags["trial"]
            lost = False
            if self.refuse.get(task):
                status, answer = self.refuse[task].pop(0)
                if status is not None:
                    return httpx.Response(status, json=answer)
                lost = True
            pin = (tags["benchmarkId"], task, trial)
            if pin in self.pins and body.get("baseSha") not in (None, self.pins[pin]):
                return httpx.Response(409, json={"disposition": "team_run_conflict"})
            runs = []
            if len(self.dispatched) > len(TASKS):
                del self.running[: self.finish_each]
            for team in body["teams"]:
                if self.refuse_team.get((task, team)):
                    status, disposition = self.refuse_team[(task, team)].pop(0)
                    runs.append({"team": team, "status": status, "disposition": disposition})
                    continue
                cell = (tags["benchmarkId"], task, team, trial)
                if cell not in self.seen:
                    mine = sum(1 for c in self.running if c[2] == team)
                    reason = None
                    if self.slots is not None and len(self.running) >= self.slots:
                        reason = "concurrent_jobs"
                    elif mine >= self.team_slots.get(team, mine + 1):
                        reason = "agent_concurrency"
                    if reason:
                        runs.append(
                            {
                                "team": team,
                                "status": 429,
                                "disposition": "throttled",
                                "reason": reason,
                            }
                        )
                        continue
                    self.running.append(cell)
                    self.most_running = max(self.most_running, len(self.running))
                disposition = "duplicate" if cell in self.seen else "launched"
                self.seen.add(cell)
                job = f"job_{task}_{team}_{trial}"
                runs.append({"team": team, "status": 200, "disposition": disposition, "jobId": job})
            base = (
                self.pins.get(pin)
                or body.get("baseSha")
                or (self.heads.pop(0) if len(self.heads) > 1 else self.heads[0])
            )
            self.pins[pin] = base
            if self.lose and not lost:
                self.lose -= 1
                lost = True
            if lost:
                raise httpx.ReadTimeout("the answer was lost", request=request)
            return httpx.Response(
                200, json={"disposition": "dispatched", "baseSha": base, "runs": runs}
            )
        self.harness.append(request)
        path = request.url.path
        if request.method == "PUT":
            # What the CLI records on the stack: grades, and which tasks are graded.
            if self.refuse_records:
                return httpx.Response(400, json={"error": {"message": "no table configured"}})
            if path.endswith("/grades") and self.grades_answer is not None:
                return httpx.Response(200, json=self.grades_answer)
            return httpx.Response(200, json={"benchmark_id": path.split("/")[-2]})
        if path == "/api/v1/agent-jobs/benchmarks":
            return httpx.Response(200, json=self.runs_page)
        if path.startswith("/api/v1/agent-jobs/benchmarks/"):
            answer = self.reports.pop(0) if len(self.reports) > 1 else self.reports[0]
            if answer == 404:
                return httpx.Response(404, json={"error": {"message": "no such benchmark"}})
            return httpx.Response(200, json=copy.deepcopy(answer))
        return httpx.Response(404, json={"error": {"message": "not found"}})


@pytest.fixture
def world(tmp_path, monkeypatch) -> World:
    monkeypatch.setenv("NIMBUS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.delenv("EVALHARNESS_CONFIG_DIR", raising=False)
    monkeypatch.delenv("NIMBUS_UPDRAFT_API_KEY", raising=False)
    monkeypatch.delenv("NIMBUS_UPDRAFT_URL", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    remote.save_login(remote.Login(url=STACK))
    world = World()
    monkeypatch.setattr(remote, "transport", httpx.MockTransport(world.handle))
    monkeypatch.setattr(bench, "DISPATCH_RETRY_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(bench, "POLL_INITIAL_SECONDS", 0.0)
    monkeypatch.setattr(bench, "CAPACITY_POLL_SECONDS", 0.0)
    # The person at the terminal confirms the preflight's warnings (#97).
    monkeypatch.setattr(bench_preflight, "confirm", lambda question, err: True)
    # A clock that moves a minute every time it is read, so waiting is instant
    # and the timeout is reached in a known number of polls.
    now = {"t": 0.0}

    def tick() -> float:
        now["t"] += 60.0
        return now["t"]

    monkeypatch.setattr(bench, "time", types.SimpleNamespace(monotonic=tick))
    return world


@pytest.fixture
def suite_file(tmp_path):
    def write(spec: dict[str, Any] | None = None) -> str:
        path = tmp_path / "bench.yaml"
        path.write_text(yaml.safe_dump(SUITE if spec is None else spec), encoding="utf-8")
        return str(path)

    return write


def cli(*argv: str) -> types.SimpleNamespace:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err)
    return types.SimpleNamespace(code=code, out=out.getvalue(), err=err.getvalue())


# --------------------------------------------------------------------------- #
# The suite file
# --------------------------------------------------------------------------- #


class TestSuite:
    def test_init_writes_a_starter_that_validates(self, tmp_path, world):
        path = tmp_path / "bench.yaml"
        result = cli("bench", "init", str(path))
        assert result.code == 0
        assert "nimbus bench run --suite" in result.err
        suite = bench.load_suite(path)
        assert suite.teams == ["candidate", "baseline"] and suite.actor == "octocat"
        assert suite.tasks[0]["tags"] == ["domain-payments", "long-context"]
        assert cli("bench", "init", str(path)).code == 1  # never over an existing file
        assert cli("bench", "init", str(path), "--force").code == 0

    def test_a_valid_file_parses(self):
        suite = bench.parse_suite(SUITE)
        assert suite.teams == ["flash", "baseline"] and suite.actor == "octocat"
        assert suite.tasks == [
            {"id": "add-retry-backoff", "issue": 14, "tags": ["payments"]},
            {"id": "fix-pagination", "issue": 15, "tags": []},
        ]
        assert suite.trials == 1 and suite.timeout_minutes == 30

    @pytest.mark.parametrize(
        ("change", "message"),
        [
            ({"updraft": "nope"}, "updraft: expected a mapping"),
            ({"updraft": {"url": "http://updraft.example.com"}}, "updraft.url"),
            ({"repository": "nope"}, "repository: expected owner/name"),
            ({"workflow": ""}, "workflow: expected"),
            ({"teams": []}, "teams: expected a list"),
            ({"teams": {"a": {"agent": "x"}}}, "teams: expected a list"),
            ({"teams": ["bad name"]}, "teams[0]: a team is"),
            ({"teams": ["a", "a"]}, "duplicate team 'a'"),
            ({"actor": "has space"}, "actor: expected"),
            ({"arms": {"a": {}}}, "unknown key 'arms'"),
            ({"tasks": []}, "tasks: expected a list"),
            ({"tasks": [{"id": "t", "issue": 0}]}, "tasks[0].issue"),
            ({"tasks": [{"id": "t", "issue": 1}, {"id": "t", "issue": 2}]}, "duplicate task"),
            ({"tasks": [{"id": "t", "issue": 1, "judge": {}}]}, "unknown key"),
            ({"tasks": [{"id": "t", "issue": 1, "tags": ["a", "a"]}]}, "tasks[0].tags"),
            ({"cases": []}, "unknown key 'cases'"),
            ({"judge": {"agent": "j"}}, "unknown key 'judge'"),
            ({"timeout_minutes": 0}, "timeout_minutes"),
            ({"trials": 21}, "trials: expected an integer from 1 to 20"),
            ({"trials": True}, "trials: expected an integer"),
        ],
    )
    def test_problems_are_named(self, change, message):
        with pytest.raises(bench.BenchSuiteError) as caught:
            bench.parse_suite({**SUITE, **change})
        assert message in str(caught.value)

    def test_every_problem_is_reported_at_once(self):
        with pytest.raises(bench.BenchSuiteError) as caught:
            bench.parse_suite({"repository": "x", "workflow": "w"})
        text = str(caught.value)
        for needed in ("missing 'updraft'", "missing 'teams'", "missing 'actor'", "repository"):
            assert needed in text

    def test_a_suite_past_what_one_benchmark_holds_dispatches_nothing(self, world, suite_file):
        teams = [f"a{n}" for n in range(16)]
        tasks = [{"id": f"t{n}", "issue": n + 1} for n in range(26)]
        spec = {**SUITE, "teams": teams, "tasks": tasks, "trials": 20}
        result = cli("bench", "run", "--suite", suite_file(spec))
        assert result.code == 2
        assert "one benchmark holds at most" in result.err
        assert world.dispatched == []

    def test_a_bad_file_is_a_usage_error_and_dispatches_nothing(self, world, suite_file):
        result = cli("bench", "run", "--suite", suite_file({**SUITE, "repository": "x"}))
        assert result.code == 2 and "repository" in result.err
        assert world.dispatched == []

    def test_unreadable_files(self, world, tmp_path):
        assert cli("bench", "run", "--suite", str(tmp_path / "missing.yaml")).code == 2
        bad = tmp_path / "bad.yaml"
        bad.write_text("a: [", encoding="utf-8")
        assert "not valid YAML" in cli("bench", "run", "--suite", str(bad)).err

    def test_a_bad_benchmark_id_or_timeout_is_a_usage_error(self, world, suite_file):
        path = suite_file()
        result = cli("bench", "run", "--suite", path, "--benchmark-id", "no spaces")
        assert result.code == 2 and "--benchmark-id" in result.err
        assert cli("bench", "run", "--suite", path, "--timeout-minutes", "0").code == 2
        assert world.dispatched == []


# --------------------------------------------------------------------------- #
# Dispatch
# --------------------------------------------------------------------------- #


class TestDispatch:
    def test_one_team_run_per_task_and_trial(self, world, suite_file):
        result = cli("bench", "run", "--suite", suite_file(), "--benchmark-id", "b1", "--no-wait")
        assert result.code == 0, result.err
        assert result.out == "b1\n"
        bodies = sorted((body for body, _ in world.dispatched), key=lambda b: b["issue"])
        assert bodies[0] == {
            "repository": "owner/benchmark-repo",
            "issue": 14,
            "workflow": "implement",
            "actor": "octocat",
            "teams": ["flash", "baseline"],
            "runKey": "b1:add-retry-backoff:1",
            "tags": {"benchmarkId": "b1", "taskId": "add-retry-backoff", "trial": 1},
        }
        assert len(bodies) == 2
        for _, headers in world.dispatched:
            assert headers["x-api-key"] == KEY
        assert "| dispatched 4 of 4" in result.err
        assert "add-retry-backoff x flash #1: launched job_add-retry-backoff_flash_1" in result.err

    def test_a_tasks_later_trials_start_from_its_first_base(self, world, suite_file):
        world.heads = ["1" * 40, "2" * 40, "3" * 40]
        spec = {**SUITE, "trials": 3, "tasks": SUITE["tasks"][:1]}
        result = cli(
            "bench", "run", "--suite", suite_file(spec), "--benchmark-id", "b", "--no-wait"
        )
        assert result.code == 0, result.err
        bodies = [body for body, _ in world.dispatched]
        assert [body["tags"]["trial"] for body in bodies] == [1, 2, 3]
        assert "baseSha" not in bodies[0]
        assert [body["baseSha"] for body in bodies[1:]] == ["1" * 40] * 2
        assert bench.load_manifest("b")["task_bases"] == {"add-retry-backoff": "1" * 40}

    def test_a_trial_taken_unheard_holds_its_task_and_is_replayed_first(self, world, suite_file):
        # Trial 1 is taken on 1..., every answer to it is lost, and the branch moves on.
        world.heads = ["1" * 40, "2" * 40]
        world.lose = 3
        spec = {**SUITE, "trials": 3, "tasks": SUITE["tasks"][:1]}
        path = suite_file(spec)
        first = cli("bench", "run", "--suite", path, "--benchmark-id", "b", "--no-wait")
        assert {body["tags"]["trial"] for body, _ in world.dispatched} == {1}
        assert "waiting for trial 1's base" in first.err
        assert bench.load_manifest("b")["task_unanswered"] == {"add-retry-backoff": 1}

        # A replay throttled on every attempt says nothing of the first request.
        world.dispatched.clear()
        world.refuse["add-retry-backoff"] = [(429, {"disposition": "throttled"})] * 3
        throttled = cli("bench", "run", "--suite", path, "--benchmark-id", "b", "--no-wait")
        assert {body["tags"]["trial"] for body, _ in world.dispatched} == {1}
        assert "waiting for trial 1's base" in throttled.err
        assert bench.load_manifest("b")["task_unanswered"] == {"add-retry-backoff": 1}

        world.dispatched.clear()
        again = cli("bench", "run", "--suite", path, "--benchmark-id", "b", "--no-wait")
        assert again.code == 0, again.err
        bodies = [body for body, _ in world.dispatched]
        assert [body["tags"]["trial"] for body in bodies] == [1, 2, 3]
        # The replay names no base, so Updraft answers with trial 1's pin.
        assert "baseSha" not in bodies[0]
        assert [body["baseSha"] for body in bodies[1:]] == ["1" * 40] * 2
        assert set(world.pins.values()) == {"1" * 40}
        manifest = bench.load_manifest("b")
        assert manifest["task_bases"] == {"add-retry-backoff": "1" * 40}
        assert manifest["task_unanswered"] == {}

    def test_an_unanswered_later_trial_is_replayed_before_the_first(self, world, suite_file):
        # Trial 1 is refused as a whole; trial 2 is taken unheard on 1...; the branch moves.
        world.refuse["add-retry-backoff"] = [(409, {"disposition": "base_unavailable"})]
        world.heads = ["1" * 40, "2" * 40]
        world.lose = 3
        spec = {**SUITE, "trials": 3, "tasks": SUITE["tasks"][:1]}
        path = suite_file(spec)
        cli("bench", "run", "--suite", path, "--benchmark-id", "b", "--no-wait")
        assert bench.load_manifest("b")["task_unanswered"] == {"add-retry-backoff": 2}
        world.dispatched.clear()
        assert cli("bench", "run", "--suite", path, "--benchmark-id", "b", "--no-wait").code == 0
        bodies = [body for body, _ in world.dispatched]
        assert [body["tags"]["trial"] for body in bodies] == [2, 1, 3]
        assert [body.get("baseSha") for body in bodies] == [None, "1" * 40, "1" * 40]

    def test_an_unanswered_attempt_then_throttled_retries_hold_the_task(self, world, suite_file):
        world.heads = ["1" * 40, "2" * 40]
        world.refuse["add-retry-backoff"] = [(None, {})] + [(429, {"disposition": "throttled"})] * 2
        spec = {**SUITE, "trials": 2, "tasks": SUITE["tasks"][:1]}
        path = suite_file(spec)
        result = cli("bench", "run", "--suite", path, "--benchmark-id", "b", "--no-wait")
        assert {body["tags"]["trial"] for body, _ in world.dispatched} == {1}
        assert "waiting for trial 1's base" in result.err
        assert bench.load_manifest("b")["task_unanswered"] == {"add-retry-backoff": 1}

    def test_a_resume_sends_the_recorded_base(self, world, suite_file):
        path = suite_file()
        assert cli("bench", "run", "--suite", path, "--benchmark-id", "b1", "--no-wait").code == 0
        world.dispatched.clear()
        world.heads = ["9" * 40]
        assert cli("bench", "run", "--suite", path, "--benchmark-id", "b1", "--no-wait").code == 0
        assert {body["baseSha"] for body, _ in world.dispatched} == {"c" * 40}

    def test_a_generated_benchmark_id_is_printed_and_valid(self, world, suite_file):
        result = cli("bench", "run", "--suite", suite_file(), "--no-wait")
        benchmark_id = result.out.strip()
        assert bench.ID.match(benchmark_id) and benchmark_id.startswith("bench-")
        assert {body["tags"]["benchmarkId"] for body, _ in world.dispatched} == {benchmark_id}

    def test_a_refused_request_is_reported_and_the_rest_go_on(self, world, suite_file):
        world.refuse["fix-pagination"] = [
            (400, {"message": "invalid_team", "team": "flash"}),
        ]
        result = cli("bench", "run", "--suite", suite_file(), "--no-wait", "--json")
        assert result.code == 1
        # Only the team Updraft named is refused: the other is sent again without it.
        sent = [b["teams"] for b, _ in world.dispatched if b["tags"]["taskId"] == "fix-pagination"]
        assert len(sent) == 2 and sent[1] == ["baseline"]
        assert "fix-pagination x flash #1: FAILED 400 invalid_team (this task and" in result.err
        assert "run the team in a new benchmark" in result.err
        printed = json.loads(result.out)
        failed = [c for c in printed["dispatch"] if c["status"] != 200]
        assert [(c["task_id"], c["team"]) for c in failed] == [
            ("fix-pagination", "flash"),
        ]

    def test_a_refused_team_is_reported(self, world, suite_file):
        world.refuse_team[("fix-pagination", "flash")] = [(409, "conflict")]
        result = cli("bench", "run", "--suite", suite_file(), "--no-wait")
        assert result.code == 1
        assert "fix-pagination x flash #1: FAILED 409 conflict" in result.err
        assert "| dispatched 3 of 4; 1 failed" in result.err

    def test_every_request_refused_does_not_wait(self, world, suite_file):
        for task in TASKS:
            world.refuse[task] = [(409, {"message": "issue_needs_team_run_label"})]
        result = cli("bench", "run", "--suite", suite_file())
        assert result.code == 1
        assert world.harness == []

    def test_throttling_and_outages_are_retried(self, world, suite_file):
        world.refuse["fix-pagination"] = [(429, {}), (503, {})]
        result = cli("bench", "run", "--suite", suite_file(), "--no-wait")
        assert result.code == 0, result.err
        assert len(world.dispatched) == 4

    def test_throttled_teams_are_sent_again_alone_on_the_same_base(self, world, suite_file):
        world.refuse_team[("fix-pagination", "flash")] = [(429, "throttled")]
        result = cli("bench", "run", "--suite", suite_file(), "--no-wait")
        assert result.code == 0, result.err
        again = [b for b, _ in world.dispatched if b["teams"] == ["flash"]]
        assert len(again) == 1 and again[0]["baseSha"] == "c" * 40
        assert "fix-pagination x flash #1: launched" in result.err

    def test_jobs_updraft_has_no_room_for_are_sent_until_they_start(self, world, suite_file):
        world.slots, world.finish_each = 1, 1
        world.reports = [report("b1", ALL_DONE)]
        result = cli("bench", "run", "--suite", suite_file(), "--benchmark-id", "b1")
        assert result.code == 0, result.err
        assert len(world.seen) == 4 and world.most_running == 1
        assert "dispatched 4 of 4" in result.err and "FAILED" not in result.err
        assert "waiting: the installation is running as many jobs as it may" in result.err
        # Each task and trial's commit is pinned in the first pass, and kept.
        bases = {}
        for body, _ in world.dispatched:
            if "baseSha" in body:
                bases.setdefault(body["tags"]["taskId"], set()).add(body["baseSha"])
        assert all(len(found) == 1 for found in bases.values())
        assert len(bench.load_manifest("b1")["dispatched"]) == 4

    def test_while_updraft_is_full_a_round_is_one_request(self, world, suite_file):
        world.slots = 0
        result = cli(
            *("bench", "run", "--suite", suite_file({**SUITE, "trials": 5})),
            *("--benchmark-id", "b1", "--capacity-wait-minutes", "5"),
        )
        assert result.code == 1
        rounds = len(world.dispatched) - 10
        assert 1 <= rounds <= 5
        assert "gave up on 20 job(s): none started for 5 minutes" in result.err
        assert "resume: nimbus bench run --suite" in result.err

    def test_giving_up_is_since_the_last_start_and_a_resume_sends_the_rest(self, world, suite_file):
        world.slots = 3
        first = cli(
            *("bench", "run", "--suite", suite_file(), "--benchmark-id", "b1"),
            *("--no-wait", "--capacity-wait-minutes", "3"),
        )
        assert first.code == 1 and len(world.seen) == 3
        assert "dispatched 3 of 4; 1 failed" in first.err
        world.slots = None
        again = cli("bench", "run", "--suite", suite_file(), "--benchmark-id", "b1", "--no-wait")
        assert again.code == 0 and len(world.seen) == 4

    def test_a_team_at_its_own_limit_does_not_hold_up_the_others(self, world, suite_file):
        world.team_slots = {"flash": 1}
        result = cli(
            *("bench", "run", "--suite", suite_file({**SUITE, "trials": 2})),
            *("--benchmark-id", "b1", "--no-wait", "--capacity-wait-minutes", "5"),
        )
        assert sorted(team for _, _, team, _ in world.seen) == ["baseline"] * 4 + ["flash"]
        assert "gave up on 3 job(s)" in result.err
        assert "a team's agents are running as many jobs as they may" in result.err

    def test_an_outage_while_waiting_is_waited_out(self, world, suite_file):
        world.slots, world.finish_each = 3, 1
        path = suite_file()

        def out(*_: Any) -> httpx.Response:
            return httpx.Response(503, json={})

        send = world.handle
        calls = {"n": 0}

        def handle(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/api/team-runs"):
                calls["n"] += 1
                # The first resend round: every attempt of it.
                if 3 <= calls["n"] <= 5:
                    return out()
            return send(request)

        world.reports = [report("b1", ALL_DONE)]
        remote.transport = httpx.MockTransport(handle)
        result = cli("bench", "run", "--suite", path, "--benchmark-id", "b1")
        assert result.code == 0, result.err
        assert calls["n"] == 6 and len(world.seen) == 4

    def test_a_job_refused_after_waiting_is_reported(self, world, suite_file):
        world.refuse_team[("fix-pagination", "flash")] = [
            (429, "throttled"),
            (409, "missing_key"),
        ]
        result = cli("bench", "run", "--suite", suite_file(), "--no-wait",
                     "--capacity-wait-minutes", "60")  # fmt: skip
        assert result.code == 1
        assert "fix-pagination x flash #1: FAILED 409 missing_key" in result.err

    def test_no_wait_returns_without_waiting_for_room(self, world, suite_file):
        world.slots = 1
        result = cli("bench", "run", "--suite", suite_file(), "--no-wait")
        assert result.code == 1 and len(world.seen) == 1
        assert "FAILED 429 throttled (concurrent_jobs)" in result.err

    def test_a_bad_capacity_wait_is_a_usage_error(self, world, suite_file):
        for value in ("-1", "nan", "soon"):
            wait = f"--capacity-wait-minutes={value}"
            with pytest.raises(SystemExit) as stopped:
                cli("bench", "run", "--suite", suite_file(), wait)
            assert stopped.value.code == 2
        assert world.dispatched == []

    def test_an_unreachable_updraft_is_a_failed_cell(self, world, suite_file, monkeypatch):
        def down(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/team-runs":
                raise httpx.ConnectError("down")
            return world.handle(request)

        monkeypatch.setattr(remote, "transport", httpx.MockTransport(down))
        result = cli("bench", "run", "--suite", suite_file(), "--no-wait")
        assert result.code == 1
        assert "FAILED unreachable (down)" in result.err

    def test_resuming_is_idempotent(self, world, suite_file):
        path = suite_file()
        assert cli("bench", "run", "--suite", path, "--benchmark-id", "b1", "--no-wait").code == 0
        result = cli("bench", "run", "--suite", path, "--benchmark-id", "b1", "--no-wait")
        assert result.code == 0
        assert "(4 already dispatched)" in result.err
        recorded = bench.load_manifest("b1")
        assert len(recorded["dispatched"]) == 4


class TestResume:
    def run(self, suite_file, spec: dict[str, Any]) -> types.SimpleNamespace:
        return cli("bench", "run", "--suite", suite_file(spec), "--benchmark-id", "b1", "--no-wait")

    def test_a_benchmark_dispatched_through_the_retired_routes_is_not_resumed(
        self, world, suite_file
    ):
        """Its record names no transport: Updraft started those jobs under other identities
        and would start every one again, at whatever the config is now."""
        path = suite_file()
        assert cli("bench", "run", "--suite", path, "--benchmark-id", "b1", "--no-wait").code == 0
        sent = len(world.dispatched)
        recorded = bench.load_manifest("b1")
        assert recorded["transport"] == "team-runs"
        legacy = {k: v for k, v in recorded.items() if k != "transport"}
        bench.manifest_path("b1").write_text(json.dumps(legacy), encoding="utf-8")

        result = cli("bench", "run", "--suite", path, "--benchmark-id", "b1", "--no-wait")
        assert result.code == 2
        assert "start them all a second time" in result.err
        assert "under a new benchmark id" in result.err
        # Nothing was sent, not even the preflight's catalog read, and the record is as it was.
        assert len(world.dispatched) == sent
        assert "transport" not in bench.load_manifest("b1")
        # Its report is still read.
        world.reports = [{"benchmark_id": "b1", "tasks": [], "arms": [], "warnings": []}]
        assert "start them all" not in cli("bench", "report", "b1", "--json").err

    @pytest.mark.parametrize(
        "left",
        [
            {"dispatched": [], "task_unanswered": {"add-retry-backoff": 1}},
            # A record from before it listed what was sent: nothing says it sent nothing.
            {"task_unanswered": {}},
        ],
    )
    def test_a_legacy_record_that_may_have_started_jobs_is_not_resumed(
        self, world, suite_file, left
    ):
        path = suite_file()
        assert cli("bench", "run", "--suite", path, "--benchmark-id", "b1", "--no-wait").code == 0
        sent = len(world.dispatched)
        recorded = bench.load_manifest("b1")
        legacy = {
            k: v
            for k, v in recorded.items()
            if k not in ("transport", "dispatched", "task_unanswered")
        }
        bench.manifest_path("b1").write_text(json.dumps({**legacy, **left}), encoding="utf-8")
        result = cli("bench", "run", "--suite", path, "--benchmark-id", "b1", "--no-wait")
        assert result.code == 2 and len(world.dispatched) == sent

    def test_a_legacy_record_interrupted_before_it_noted_what_was_sent_is_not_resumed(
        self, world, suite_file
    ):
        """An earlier Nimbus wrote the record, sent its requests, and noted what Updraft
        took only when the whole dispatch returned. Stopped in between, the record lists
        nothing sent though Updraft started jobs: it proves nothing, and is refused."""
        path = suite_file()
        assert cli("bench", "run", "--suite", path, "--benchmark-id", "b1", "--no-wait").code == 0
        sent = len(world.dispatched)
        recorded = bench.load_manifest("b1")
        legacy = {k: v for k, v in recorded.items() if k != "transport"}
        legacy.update(dispatched=[], task_unanswered={}, task_bases={})
        bench.manifest_path("b1").write_text(json.dumps(legacy), encoding="utf-8")
        result = cli("bench", "run", "--suite", path, "--benchmark-id", "b1", "--no-wait")
        assert result.code == 2 and "under a new benchmark id" in result.err
        assert len(world.dispatched) == sent
        assert "transport" not in bench.load_manifest("b1")

    def test_the_record_names_its_transport_before_anything_is_sent(
        self, world, suite_file, monkeypatch
    ):
        """So a dispatch that is cut short still leaves a record that can be resumed."""
        seen = []
        real = world.handle

        def watch(request):
            if request.method == "POST" and request.url.path.endswith("/api/team-runs"):
                seen.append((bench.load_manifest("b1") or {}).get("transport"))
            return real(request)

        monkeypatch.setattr(remote, "transport", httpx.MockTransport(watch))
        path = suite_file()
        assert cli("bench", "run", "--suite", path, "--benchmark-id", "b1", "--no-wait").code == 0
        assert seen and set(seen) == {"team-runs"}

    def test_a_resume_records_and_widens_the_grid(self, world, suite_file):
        assert self.run(suite_file, SUITE).code == 0
        more = {
            **SUITE,
            "teams": [*SUITE["teams"], "routed"],
            "tasks": [*SUITE["tasks"], {"id": "new", "issue": 99, "tags": ["x"]}],
        }
        assert self.run(suite_file, more).code == 0
        recorded = bench.load_manifest("b1")
        assert recorded["teams"] == ["flash", "baseline", "routed"]
        assert recorded["tasks"] == [*TASKS, "new"]
        assert recorded["actor"] == "octocat"
        assert recorded["task_issues"]["new"] == 99
        assert recorded["task_tags"]["new"] == ["x"]

    @pytest.mark.parametrize(
        ("change", "message"),
        [
            ({"repository": "owner/other"}, "repository: benchmark b1 dispatched"),
            ({"workflow": "other"}, "workflow: benchmark b1 dispatched"),
            ({"trials": 2}, "trials: benchmark b1 dispatched"),
            ({"tasks": [{"id": "fix-pagination", "issue": 16}]}, "tasks[fix-pagination].issue"),
        ],
    )
    def test_a_resume_cannot_change_what_a_tag_means(self, world, suite_file, change, message):
        assert self.run(suite_file, SUITE).code == 0
        sent = len(world.dispatched)
        result = self.run(suite_file, {**SUITE, **change})
        assert result.code == 2
        assert message in result.err
        assert len(world.dispatched) == sent

    def test_a_resume_may_change_tags(self, world, suite_file):
        assert self.run(suite_file, SUITE).code == 0
        tasks = [{"id": "add-retry-backoff", "issue": 14, "tags": ["other"]}]
        assert self.run(suite_file, {**SUITE, "tasks": tasks}).code == 0
        assert bench.load_manifest("b1")["task_tags"]["add-retry-backoff"] == ["other"]

    def test_a_resume_that_would_pass_the_report_limit_dispatches_nothing(self, world, suite_file):
        tasks = [{"id": f"t{n}", "issue": n + 1} for n in range(300)]
        assert self.run(suite_file, {**SUITE, "tasks": tasks}).code == 0
        sent = len(world.dispatched)
        others = [{"id": f"u{n}", "issue": n + 1} for n in range(300)]
        result = self.run(suite_file, {**SUITE, "tasks": others})
        assert result.code == 2 and "one report covers at most" in result.err
        assert len(world.dispatched) == sent

    def test_an_unreadable_record_is_no_record(self, world):
        path = bench.manifest_path("b1")
        path.parent.mkdir(parents=True)
        path.write_text("{", encoding="utf-8")
        assert bench.load_manifest("b1") is None
        path.write_text(json.dumps({"teams": "x", "tasks": []}), encoding="utf-8")
        assert bench.load_manifest("b1") is None


# --------------------------------------------------------------------------- #
# The API key
# --------------------------------------------------------------------------- #


class TestApiKey:
    def test_the_url_is_updrafts_base(self):
        suite = bench.parse_suite(KEYED)
        assert suite.api_key is None
        assert bench.updraft_url(suite, "/api/team-runs") == f"{UPDRAFT}/api/team-runs"

    def test_a_key_in_the_file_is_never_shown(self):
        suite = bench.parse_suite(SUITE)
        assert suite.api_key == KEY and KEY not in repr(suite)
        with pytest.raises(bench.BenchSuiteError) as caught:
            bench.parse_suite({**SUITE, "updraft": {"url": UPDRAFT, "api_key": "has space"}})
        assert "updraft.api_key" in str(caught.value) and "has space" not in str(caught.value)

    def test_the_environments_key_is_sent(self, world, suite_file, monkeypatch):
        monkeypatch.setenv("NIMBUS_UPDRAFT_API_KEY", KEY)
        monkeypatch.setenv("NIMBUS_UPDRAFT_URL", "https://updraft.example.com/")
        # The file's own key loses to the environment's.
        spec = {**KEYED, "updraft": {"url": UPDRAFT, "api_key": OTHER}}
        result = cli("bench", "run", "--suite", suite_file(spec), "--no-wait")
        assert result.code == 0, result.err
        assert {headers["x-api-key"] for _, headers in world.dispatched} == {KEY}
        for _, headers in world.dispatched:
            assert "authorization" not in headers
            assert headers["content-type"] == "application/json"
        assert world.preflight_reads[0].headers["x-api-key"] == KEY
        assert KEY not in result.err + result.out

    def test_no_key_is_not_connected_to_updraft(self, world, suite_file):
        result = cli("bench", "run", "--suite", suite_file(KEYED), "--no-wait")
        assert result.code == 1
        assert "not connected to Updraft: no API key (set NIMBUS_UPDRAFT_API_KEY" in result.err
        assert world.dispatched == []

    def test_a_scope_refusal_is_said_as_such(self, world, suite_file):
        world.refuse["fix-pagination"] = [(403, {"message": "Forbidden"})]
        world.refuse["add-retry-backoff"] = [(401, {"message": "Unauthorized"})]
        result = cli("bench", "run", "--suite", suite_file(), "--no-wait")
        assert result.code == 1
        assert "FAILED 403 updraft_scope_missing" in result.err
        assert "FAILED 401 updraft_key_rejected" in result.err
        assert KEY not in result.err + result.out

    @pytest.mark.parametrize("trusted", [None, "https://evil.example"])
    def test_the_environments_key_never_goes_to_another_updraft(
        self, world, suite_file, monkeypatch, trusted
    ):
        seen: list[httpx.Request] = []

        def record(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return world.handle(request)

        monkeypatch.setattr(remote, "transport", httpx.MockTransport(record))
        monkeypatch.setenv("NIMBUS_UPDRAFT_API_KEY", KEY)
        if trusted:
            monkeypatch.setenv("NIMBUS_UPDRAFT_URL", trusted)
        result = cli("bench", "run", "--suite", suite_file(KEYED), "--preflight")
        assert result.code == 1
        assert "NIMBUS_UPDRAFT_API_KEY is not sent" in result.err
        assert not [r for r in seen if "x-api-key" in r.headers]


# --------------------------------------------------------------------------- #
# Waiting, and the report
# --------------------------------------------------------------------------- #


class TestWait:
    def test_polls_until_nothing_is_pending_then_prints_the_report(self, world, suite_file):
        partial = dict(list(ALL_DONE.items())[:2])
        world.reports = [404, report("b1", partial), report("b1", ALL_DONE)]
        result = cli(
            "bench", "run", "--suite", suite_file(), "--benchmark-id", "b1", "--stack", "prod"
        )
        assert result.code == 0, result.err
        paths = [r.url.path for r in world.harness]
        assert paths == ["/api/v1/agent-jobs/benchmarks/b1"] * 3
        params = world.harness[0].url.params
        assert params["stack"] == "prod"
        # Every dispatched arm, task and trial is named, so unfinished cells show as pending.
        assert params.get_list("arm") == ["flash", "baseline"]
        assert params.get_list("task") == list(TASKS)
        assert params["trials"] == "1"
        assert params["since"] == bench.load_manifest("b1")["since"]
        assert "| waiting (1m): flash 0/2 done, baseline 0/2 done" in result.err
        assert "flash 1/2 done, baseline 1/2 done" in result.err
        assert "| benchmark b1" in result.err
        assert "MERGE READY" in result.err
        assert "flash vs baseline on merge_ready" in result.err
        assert "warning: 2 paired tasks" in result.err
        printed = json.loads(result.out)
        assert printed["benchmark_id"] == "b1"
        # The tag table comes from this machine's record: the stack does not know the tags.
        assert printed["tags"]["payments"]["tasks"] == 1

    def test_the_wait_is_per_trial(self, world, suite_file):
        done = {(t, a, 1): "success" for t in TASKS for a in ARMS}
        world.reports = [report("b", done, trials=2), report("b", ALL_DONE, trials=2)]
        spec = {**SUITE, "trials": 2}
        result = cli("bench", "run", "--suite", suite_file(spec), "--benchmark-id", "b")
        assert result.code == 0, result.err
        assert len(world.harness) == 2
        assert world.harness[0].url.params["trials"] == "2"
        assert "flash 2/4 done" in result.err

    def test_a_generated_id_bounds_the_window(self, world, suite_file):
        world.reports = [report("b", ALL_DONE)]
        assert cli("bench", "run", "--suite", suite_file()).code == 0
        since = datetime.fromisoformat(world.harness[0].url.params["since"])
        assert timedelta(0) < datetime.now(UTC) - since < timedelta(minutes=15)

    def test_benchmark_since(self):
        now = datetime(2026, 12, 17, 12, tzinfo=UTC)
        assert bench.benchmark_since("bench-20261217T110000Z-abc123", now) == (
            "2026-12-17T10:50:00+00:00"
        )
        assert bench.benchmark_since("my-benchmark", now) is None
        assert bench.benchmark_since("bench-20240101T000000Z-abc123", now) is None
        assert bench.benchmark_since("bench-20271217T110000Z-abc123", now) is None

    def test_the_reports_complete_flag_ends_the_wait(self, world, suite_file):
        document = report("b1", dict(list(ALL_DONE.items())[:3]))
        document["complete"] = True
        world.reports = [document]
        assert cli("bench", "run", "--suite", suite_file(), "--benchmark-id", "b1").code == 0
        assert len(world.harness) == 1

    def test_json_prints_the_report_document(self, world, suite_file):
        world.reports = [report("b1", ALL_DONE)]
        result = cli("bench", "run", "--suite", suite_file(), "--benchmark-id", "b1", "--json")
        assert result.code == 0
        document = json.loads(result.out)
        assert document["type"] == "benchmark_report"
        assert document["pairs"][0]["a"] == "flash"

    def test_a_timeout_exits_non_zero_and_names_what_is_pending(self, world, suite_file):
        world.reports = [report("b1", dict(list(ALL_DONE.items())[:3]))]
        result = cli(
            "bench",
            "run",
            "--suite",
            suite_file(),
            "--benchmark-id",
            "b1",
            "--timeout-minutes",
            "5",
        )
        assert result.code == 1
        assert "timed out with 1 job(s) still pending" in result.err
        assert "fix-pagination x baseline #1 job_fix-pagination_baseline_1" in result.err
        assert "--benchmark-id b1" in result.err  # how to resume
        assert "| benchmark b1" in result.err  # what finished is still shown

    def test_a_benchmark_never_reported_times_out_without_a_report(self, world, suite_file):
        world.reports = [404]
        result = cli(
            "bench",
            "run",
            "--suite",
            suite_file(),
            "--benchmark-id",
            "b1",
            "--timeout-minutes",
            "3",
            "--json",
        )
        assert result.code == 1
        assert "4 job(s) still pending" in result.err
        assert json.loads(result.out)["benchmark_id"] == "b1"


class TestReportAndRuns:
    def test_report_on_the_stack_without_a_record_is_observation_only(self, world):
        world.reports = [report("b9", ALL_DONE)]
        result = cli("bench", "report", "b9")
        assert result.code == 0
        assert f"| on {STACK}" in result.err
        assert "no dispatch record for this benchmark" in result.err
        printed = json.loads(result.out)
        assert printed["observation_only"] is True and printed["complete"] is False

    def test_a_stored_benchmark_is_not_observation_only(self, world):
        stored = {**report("b9", ALL_DONE), "stored": True, "tags": {"t": {"tasks": 1}}}
        world.reports = [stored]
        printed = json.loads(cli("bench", "report", "b9", "--json").out)
        assert printed["observation_only"] is False and printed["complete"] is True
        assert printed["tags"] == {"t": {"tasks": 1}}

    def test_no_wait_then_report_uses_the_recorded_grid(self, world, suite_file):
        path = suite_file()
        cli("bench", "run", "--suite", path, "--benchmark-id", "b1", "--no-wait", "--stack", "s")
        world.reports = [report("b1", ALL_DONE)]
        result = cli("bench", "report", "b1", "--json")
        assert result.code == 0
        params = world.harness[-1].url.params
        assert params.get_list("task") == list(TASKS)
        assert params["stack"] == "s"
        printed = json.loads(result.out)
        assert printed["observation_only"] is False
        assert printed["tags"]["payments"]["arms"]["flash"]["merge_ready_rate"]["rate"] == 1.0

    def test_report_for_an_unknown_benchmark(self, world):
        world.reports = [404]
        result = cli("bench", "report", "nope")
        assert result.code == 1
        assert "no benchmark 'nope' has reported yet" in result.err

    def test_runs_lists_recent_benchmarks(self, world):
        world.runs_page = {
            "items": [
                {
                    "benchmark_id": "b1",
                    "arms": ["a", "b"],
                    "task_count": 3,
                    "trials": 2,
                    "jobs": 12,
                    "first_finished_at": "2026-12-01T10:00:00+00:00",
                    "last_finished_at": "2026-12-01T12:00:00+00:00",
                }
            ]
        }
        result = cli("bench", "runs", "--since", "2026-11-01")
        assert result.code == 0
        assert "BENCHMARK" in result.out and "TASKS" in result.out
        assert "b1" in result.out and "a,b" in result.out and "12" in result.out
        assert world.harness[0].url.params["since"] == "2026-11-01"
        assert json.loads(cli("bench", "runs", "--json").out)["items"][0]["benchmark_id"] == "b1"

    def test_no_runs(self, world):
        result = cli("bench", "runs")
        assert result.code == 0 and "no benchmarks reported" in result.err

    def test_local_reads_this_machines_api_in_process(self, world, monkeypatch):
        app = FastAPI()

        @app.get("/api/v1/agent-jobs/benchmarks/{benchmark_id}")
        def one(benchmark_id: str) -> dict[str, Any]:
            return report(benchmark_id, ALL_DONE)

        monkeypatch.setattr(bench, "_local_app", lambda: app)
        result = cli("bench", "report", "b5", "--local")
        assert result.code == 0
        assert "| on " not in result.err
        assert json.loads(result.out)["benchmark_id"] == "b5"
        assert world.harness == []


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #


class TestRender:
    def test_the_report_renders_its_rates_and_what_ran(self):
        document = report("b1", ALL_DONE, trials=2)
        document["tasks"][1]["ran"] = {
            "status": "differs",
            "base_shas": ["a" * 40, "c" * 40],
            "issue_fingerprints": ["b" * 16],
        }
        document["grading_issues"] = ["only one reviewer"]
        text = "\n".join(render.benchmark_report_lines(document))
        assert "primary metric: merge_ready_rate" in text
        assert "2 trials of each task and arm" in text
        for header in ("HIDDEN TESTS", "MERGE READY", "SUCCESS", "ACCEPTANCE", "CI"):
            assert header in text
        assert "ran: fix-pagination differs: base aaaaaaaaaaaa, cccccccccccc" in text
        assert "grading: only one reviewer" in text
        assert "JUDGE" not in text

    def test_every_task_comparable_is_one_line(self):
        text = "\n".join(render.benchmark_report_lines(report("b1", ALL_DONE)))
        assert "ran: every task's arms ran the same base commit and issue text (2)" in text
