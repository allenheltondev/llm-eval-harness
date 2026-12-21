"""``nimbus bench run``'s preflight: checked, printed and confirmed before dispatch (#97)."""

from __future__ import annotations

import contextlib
import io
import json
import types
from typing import Any

import httpx
import pytest

from nimbus.cli import bench, bench_preflight, remote
from tests import test_cli_bench
from tests.test_cli_bench import KEY as SUITE_KEY
from tests.test_cli_bench import SUITE, UPDRAFT, cli

# The same Updraft and harness, from memory, as `bench run`'s own tests.
world = test_cli_bench.world
suite_file = test_cli_bench.suite_file


def catalog(**overrides: Any) -> dict[str, Any]:
    body = {
        "repository": "owner/benchmark-repo",
        "private": True,
        "workflows": [{"id": "implement", "actors": ["octocat"]}],
        "issues": [{"number": 14, "title": "Retry"}, {"number": 15, "title": "Pages"}],
    }
    body.update(overrides)
    return body


def stats(mean: float, jobs: int = 4) -> dict[str, Any]:
    return {
        "source": "benchmark",
        "jobs": jobs,
        "costed": jobs,
        "mean_cost_usd": mean,
        "sd_cost_usd": 0.5,
        "timed": jobs,
        "mean_duration_ms": 600_000.0,
        "duration_ms_p50": 600_000.0,
        "duration_ms_p90": 900_000.0,
    }


def refuse(monkeypatch) -> None:
    """Nobody at the terminal says yes."""
    monkeypatch.setattr(bench_preflight, "confirm", lambda question, err: False)


def test_preflight_only_prints_and_dispatches_nothing(world, suite_file):
    world.catalog = catalog()
    world.history = {"teams": {"flash": stats(1.0), "baseline": stats(3.0)}}
    result = cli(
        "bench", "run", "--suite", suite_file(), "--benchmark-id", "r1", "--preflight", "--json"
    )
    assert result.code == 0
    assert world.dispatched == [] and bench.load_manifest("r1") is None
    checked = json.loads(result.out)
    assert checked["cells"]["to_send"] == 4
    assert checked["estimates"]["total"]["cost_usd"] == pytest.approx(8.0)
    assert "availability" not in checked
    assert "| preflight: 4 of 4 job(s) to send; 2 task(s) x 2 team(s)" in result.err
    assert "|   flash: 2 job(s), $2.00 [" in result.err
    assert "|   total: $8.00 [" in result.err
    # The catalog is read with the key, beside the jobs route; the history from the stack.
    catalog_read, history_read = world.preflight_reads
    assert catalog_read.url.path == "/api/team-runs/catalog"
    assert catalog_read.url.params["repository"] == "owner/benchmark-repo"
    assert catalog_read.headers["x-api-key"] == SUITE_KEY
    assert sorted(history_read.url.params.get_list("team")) == ["baseline", "flash"]


def test_preflight_only_with_a_blocker_fails(world, suite_file):
    world.catalog = catalog(workflows=[])
    result = cli("bench", "run", "--suite", suite_file(), "--preflight")
    assert result.code == 1 and world.dispatched == []
    assert "| blocker: implement is not a workflow of owner/benchmark-repo" in result.err


def test_warnings_need_a_yes_and_nothing_is_dispatched_or_recorded_without_one(
    world, suite_file, monkeypatch
):
    refuse(monkeypatch)
    path = suite_file()
    # No catalog and no history: an unchecked workflow and an unknown cost.
    refused = cli("bench", "run", "--suite", path, "--benchmark-id", "r1", "--no-wait")
    assert refused.code == 2
    assert "confirm the preflight's warnings, or pass --yes" in refused.err
    assert "| warning: Updraft's catalog could not be read" in refused.err
    assert "|   total: unknown ($0.00 known; no cost history for baseline, flash)" in refused.err
    assert world.dispatched == [] and bench.load_manifest("r1") is None

    accepted = cli("bench", "run", "--suite", path, "--benchmark-id", "r1", "--no-wait", "--yes")
    assert accepted.code == 0 and len(world.dispatched) == 2


def test_a_blocker_is_never_dispatched_even_with_yes(world, suite_file):
    gone = catalog()
    gone["workflows"][0]["actors"] = ["someone-else"]
    world.catalog = gone
    result = cli("bench", "run", "--suite", suite_file(), "--no-wait", "--yes")
    assert result.code == 2
    assert "the preflight found blockers" in result.err
    assert "| blocker: octocat may no longer dispatch implement" in result.err
    assert world.dispatched == []


def test_a_clean_preflight_dispatches_without_asking(world, suite_file, monkeypatch):
    asked: list[str] = []
    monkeypatch.setattr(bench_preflight, "confirm", lambda q, err: asked.append(q) or False)
    world.catalog = catalog()
    world.history = {"teams": {"flash": stats(1.0), "baseline": stats(3.0)}}
    spec = {**SUITE, "tasks": [{"id": f"c{i}", "issue": 15} for i in range(20)]}
    result = cli("bench", "run", "--suite", suite_file(spec), "--no-wait")
    assert result.code == 0 and asked == [] and len(world.dispatched) == 20
    assert "| warning:" not in result.err


def test_a_resume_counts_only_what_updraft_took(world, suite_file):
    world.catalog = catalog()
    world.history = {"teams": {"flash": stats(1.0), "baseline": stats(3.0)}}
    world.refuse_team[("fix-pagination", "flash")] = [(409, "nope")]
    path = suite_file()
    assert cli("bench", "run", "--suite", path, "--benchmark-id", "r1", "--no-wait").code == 1
    checked = json.loads(
        cli("bench", "run", "--suite", path, "--benchmark-id", "r1", "--preflight", "--json").out
    )
    # The refused cell is still to send, and costed; the three Updraft took are not.
    assert checked["cells"]["dispatched"] == 3 and checked["cells"]["to_send"] == 1
    assert checked["estimates"]["per_team"]["flash"]["cells"] == 1
    assert checked["estimates"]["total"]["cost_usd"] == pytest.approx(1.0)


def test_an_interrupted_run_counts_nothing_as_sent(world, suite_file, monkeypatch):
    world.catalog = catalog()
    path = suite_file()

    async def interrupted(*args: Any, **kwargs: Any) -> list[Any]:
        raise KeyboardInterrupt

    monkeypatch.setattr(bench, "dispatch", interrupted)
    assert cli("bench", "run", "--suite", path, "--benchmark-id", "r1", "--no-wait").code == 130
    # The grid was recorded before dispatching; none of it counts as sent.
    assert bench.load_manifest("r1")["dispatched"] == []
    checked = json.loads(
        cli("bench", "run", "--suite", path, "--benchmark-id", "r1", "--preflight", "--json").out
    )
    assert checked["cells"]["dispatched"] == 0 and checked["cells"]["to_send"] == 4


def test_a_resumed_run_counts_what_it_recorded_as_sent(world, suite_file):
    world.catalog = catalog()
    world.history = {"teams": {"flash": stats(1.0), "baseline": stats(3.0)}}
    path = suite_file()
    assert cli("bench", "run", "--suite", path, "--benchmark-id", "r1", "--no-wait").code == 0
    again = cli("bench", "run", "--suite", path, "--benchmark-id", "r1", "--preflight", "--json")
    checked = json.loads(again.out)
    assert checked["cells"]["dispatched"] == 4 and checked["cells"]["to_send"] == 0
    assert checked["estimates"]["total"]["cost_usd"] == 0
    assert "(4 recorded already)" in again.err


def test_a_team_with_partial_history_says_so(world, suite_file):
    world.catalog = catalog()
    partial = {**stats(1.0), "costed": 2}
    world.history = {"teams": {"flash": partial}}
    checked = json.loads(cli("bench", "run", "--suite", suite_file(), "--preflight", "--json").out)
    codes = [w["code"] for w in checked["warnings"]]
    assert "partial_cost" in codes and "unknown_cost" in codes
    assert checked["estimates"]["per_team"]["baseline"]["coverage"] == {"jobs": 0, "costed": 0}


async def test_an_unreadable_catalog_is_none(world, monkeypatch):
    from nimbus.cli import remote

    suite = types.SimpleNamespace(
        url="https://x.example.com/jobs", api_key=SUITE_KEY, repository="owner/benchmark-repo"
    )
    assert await bench_preflight.fetch_catalog(suite) is None
    monkeypatch.setattr(
        remote, "transport", httpx.MockTransport(lambda r: httpx.Response(200, text="nope"))
    )
    suite.url = UPDRAFT
    assert await bench_preflight.fetch_catalog(suite) is None

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    monkeypatch.setattr(remote, "transport", httpx.MockTransport(down))
    assert await bench_preflight.fetch_catalog(suite) is None


@pytest.mark.parametrize(
    ("status", "words"),
    [(401, "rejected the API key"), (403, "lacks the team-runs:read scope")],
)
def test_a_keyed_catalog_refused_for_the_key_stops_the_run(
    world, suite_file, monkeypatch, status, words
):
    from nimbus.cli import remote

    seen: list[httpx.Request] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json={"message": "no"})

    monkeypatch.setattr(remote, "transport", httpx.MockTransport(refuse))
    monkeypatch.setenv("NIMBUS_UPDRAFT_API_KEY", "upd_live_secretvalue")
    monkeypatch.setenv("NIMBUS_UPDRAFT_URL", UPDRAFT)
    result = cli("bench", "run", "--suite", suite_file(), "--benchmark-id", "r1", "--preflight")
    assert result.code == 1
    assert words in result.err and "NIMBUS_UPDRAFT_API_KEY" in result.err
    assert "upd_live_secretvalue" not in result.err + result.out
    assert seen[0].headers["x-api-key"] == "upd_live_secretvalue"
    assert "authorization" not in seen[0].headers


def test_confirm_asks_only_a_terminal(monkeypatch):
    err = io.StringIO()
    monkeypatch.setattr(bench_preflight.sys, "stdin", io.StringIO("y\n"))
    assert bench_preflight.confirm("go? ", err) is False and err.getvalue() == ""

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(bench_preflight.sys, "stdin", Terminal("yes\n"))
    assert bench_preflight.confirm("go? ", err) is True and err.getvalue() == "go? "
    monkeypatch.setattr(bench_preflight.sys, "stdin", Terminal("\n"))
    assert bench_preflight.confirm("go? ", err) is False


def test_a_team_with_no_enabled_agent_stops_the_run(world, suite_file):
    world.catalog = catalog(
        teams=[
            {"name": "flash", "agents": [{"name": "f1", "enabled": False}]},
            {"name": "baseline", "agents": [{"name": "b1", "enabled": True}]},
        ]
    )
    result = cli("bench", "run", "--suite", suite_file(), "--no-wait", "--yes")
    assert result.code == 2 and world.dispatched == []
    assert "| blocker: flash: no enabled agent in Updraft (disabled: f1)" in result.err


def test_a_resume_leaves_runs_that_may_have_started_to_updraft(world, suite_file):
    on = [{"name": n, "agents": [{"name": n, "enabled": True}]} for n in ("flash", "baseline")]
    world.catalog = catalog(pools=on)
    # One run is accepted with flash throttled, the other's answers are all lost.
    tasks = [task["id"] for task in SUITE["tasks"]]
    world.refuse_team[(tasks[0], "flash")] = [(429, "throttled")] * 3
    world.refuse[tasks[1]] = [(None, {})] * 3
    path = suite_file()
    first = cli("bench", "run", "--suite", path, "--benchmark-id", "r1", "--no-wait", "--yes")
    assert first.code == 1
    recorded = bench.load_manifest("r1")
    assert {key: run["state"] for key, run in recorded["runs"].items()} == {
        f"{tasks[0]}:1": "started",
        f"{tasks[1]}:1": "attempted",
    }
    assert recorded["task_unanswered"] == {tasks[1]: 1}

    world.catalog = catalog(pools=[{"name": "flash", "agents": []}, on[1]])
    again = cli("bench", "run", "--suite", path, "--benchmark-id", "r1", "--no-wait", "--yes")
    assert "| warning: Updraft's current config would not run these teams" in again.err
    assert again.code == 0, again.err
    # A benchmark that has not started is stopped.
    fresh = cli("bench", "run", "--suite", path, "--benchmark-id", "r2", "--no-wait", "--yes")
    assert fresh.code == 2 and "| blocker: flash: no enabled agent" in fresh.err


def _pools(version: int, *on: str) -> dict[str, Any]:
    return catalog(
        configVersion=version,
        pools=[
            {"name": n, "agents": [{"name": n, "enabled": n in on}]} for n in ("flash", "baseline")
        ],
    )


def test_a_later_trial_lost_after_the_base_is_known_is_replayed_on_its_own_config(
    world, suite_file, monkeypatch
):
    world.catalog = _pools(1, "flash", "baseline")
    task = SUITE["tasks"][0]
    path = suite_file({**SUITE, "tasks": [task], "trials": 2})
    handle, posts = world.handle, []

    def lose_the_second(request: httpx.Request) -> httpx.Response:
        answer = handle(request)
        if request.url.path.endswith("/api/team-runs"):
            posts.append(json.loads(request.content))
            if posts[-1]["tags"]["trial"] == 2 and len(posts) <= 4:
                raise httpx.ReadTimeout("lost", request=request)
        return answer

    monkeypatch.setattr(remote, "transport", httpx.MockTransport(lose_the_second))
    run = ("bench", "run", "--suite", path, "--benchmark-id", "r1", "--no-wait", "--yes")
    assert cli(*run).code == 1
    recorded = bench.load_manifest("r1")
    assert recorded["task_bases"] and recorded["task_unanswered"] == {}
    assert recorded["runs"][f"{task['id']}:2"]["state"] == "attempted"

    world.catalog = _pools(2, "baseline")
    again = cli(*run)
    assert again.code == 0, again.err
    assert {post["configVersion"] for post in posts} == {1}
    assert "| blocker: flash" in cli(*run[:5], "r2", *run[6:]).err


def test_a_run_that_died_before_recording_its_answers_is_replayed(world, suite_file, monkeypatch):
    world.catalog = _pools(1, "flash", "baseline")
    path = suite_file({**SUITE, "tasks": SUITE["tasks"][:1], "trials": 2})
    run = ("bench", "run", "--suite", path, "--benchmark-id", "r1", "--no-wait", "--yes")
    send = bench._send

    async def die(*args: Any, **kwargs: Any) -> dict[str, Any]:
        await send(*args, **kwargs)
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(bench, "_send", die)
        with contextlib.suppress(KeyboardInterrupt):
            cli(*run)
    assert len(world.dispatched) == 1
    recorded = bench.load_manifest("r1")
    assert recorded["dispatched"] == [] and len(recorded["runs"]) == 1

    # Off now, and the branch moved: the accepted trial is replayed first, naming no base.
    world.catalog = _pools(2, "baseline")
    world.heads = ["d" * 40]
    blocked = cli(*run)
    # Its second trial never started, so flash still blocks that one.
    assert blocked.code == 2 and "| blocker: flash" in blocked.err
    assert "| warning: Updraft's current config would not run these teams" in blocked.err
    world.catalog = _pools(3, "flash", "baseline")
    assert cli(*run).code == 0
    replay, second = (body for body, _ in world.dispatched[1:])
    assert "baseSha" not in replay and replay["configVersion"] == 1
    assert second["baseSha"] == "c" * 40 and second["configVersion"] == 3


def test_jobs_sent_again_name_the_config_their_run_was_pinned_to(world, suite_file):
    world.catalog = _pools(1, "flash", "baseline")
    world.slots = 1
    path = suite_file({**SUITE, "tasks": SUITE["tasks"][:1], "trials": 3})
    run = ("bench", "run", "--suite", path, "--benchmark-id", "r1", "--no-wait", "--yes")
    assert cli(*run).code == 1 and len(world.seen) == 1
    # Resumed after another config was published, with room for one more job a round.
    world.catalog = _pools(2, "flash", "baseline")
    world.finish_each = 1
    resumed = cli(*run, "--capacity-wait-minutes", "60")
    assert resumed.code == 0, resumed.err
    assert len(world.seen) == 6 and world.most_running == 1
    assert {post["configVersion"] for post, _ in world.dispatched} == {1}
