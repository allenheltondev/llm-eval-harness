"""``nimbus bench run``'s preflight: checked, printed and confirmed before dispatch (#97)."""

from __future__ import annotations

import io
import json
import types
from typing import Any

import httpx
import pytest

from nimbus.cli import bench, bench_preflight
from tests import test_cli_bench
from tests.test_cli_bench import SHA_A, SUITE, UPDRAFT, cli

# The same Updraft and harness, from memory, as `bench run`'s own tests.
world = test_cli_bench.world
suite_file = test_cli_bench.suite_file


def catalog(**overrides: Any) -> dict[str, Any]:
    body = {
        "repository": "owner/benchmark-repo",
        "private": True,
        "configVersion": 12,
        "workflows": [
            {
                "id": "implement",
                "builders": [{"name": "vibe-m5-flash"}, {"name": "claude-opus"}],
                "judges": [],
                "actors": ["allenheltondev"],
            }
        ],
        "hiddenRefs": [{"ref": "refs/updraft/hidden/add-retry-backoff", "sha": SHA_A}],
        "hiddenRefsTruncated": False,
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
    world.history = {"agents": {"vibe-m5-flash": stats(1.0), "claude-opus": stats(3.0)}}
    result = cli("bench", "run", "--suite", suite_file(), "--run-id", "r1", "--preflight", "--json")
    assert result.code == 0
    assert world.dispatched == [] and bench.load_manifest("r1") is None
    checked = json.loads(result.out)
    assert checked["cells"]["to_send"] == 4
    assert checked["estimates"]["total"]["cost_usd"] == pytest.approx(8.0)
    assert checked["availability"]["arms"] == {"flash": "available", "baseline": "available"}
    assert "| preflight: 4 of 4 job(s) to send; 2 case(s) x 2 arm(s)" in result.err
    assert "|   total: $8.00 [" in result.err
    # The catalog is read signed, beside the jobs route; the history from the stack.
    catalog_read, history_read = world.preflight_reads
    assert catalog_read.url.path == "/api/benchmark/catalog"
    assert "AWS4-HMAC-SHA256" in catalog_read.headers["authorization"]
    assert sorted(history_read.url.params.get_list("agent")) == ["claude-opus", "vibe-m5-flash"]


def test_preflight_only_with_a_blocker_fails(world, suite_file):
    world.catalog = catalog(workflows=[])
    result = cli("bench", "run", "--suite", suite_file(), "--preflight")
    assert result.code == 1 and world.dispatched == []
    assert "| blocker: implement is no longer a benchmark workflow" in result.err


def test_warnings_need_a_yes_and_nothing_is_dispatched_or_recorded_without_one(
    world, suite_file, monkeypatch
):
    refuse(monkeypatch)
    path = suite_file()
    # No catalog and no history: unchecked agents and an unknown cost.
    refused = cli("bench", "run", "--suite", path, "--run-id", "r1", "--no-wait")
    assert refused.code == 2
    assert "confirm the preflight's warnings, or pass --yes" in refused.err
    assert "| warning: Updraft's catalog could not be read" in refused.err
    assert "|   total: unknown ($0.00 known; no cost history for baseline, flash)" in refused.err
    assert world.dispatched == [] and bench.load_manifest("r1") is None

    accepted = cli("bench", "run", "--suite", path, "--run-id", "r1", "--no-wait", "--yes")
    assert accepted.code == 0 and len(world.dispatched) == 4


def test_a_blocker_is_never_dispatched_even_with_yes(world, suite_file):
    gone = catalog()
    gone["workflows"][0]["builders"] = [{"name": "claude-opus"}]
    world.catalog = gone
    result = cli("bench", "run", "--suite", suite_file(), "--no-wait", "--yes")
    assert result.code == 2
    assert "the preflight found blockers" in result.err
    assert "flash (vibe-m5-flash)" in result.err
    assert world.dispatched == []


def test_a_clean_preflight_dispatches_without_asking(world, suite_file, monkeypatch):
    asked: list[str] = []
    monkeypatch.setattr(bench_preflight, "confirm", lambda q, err: asked.append(q) or False)
    world.catalog = catalog()
    world.history = {"agents": {"vibe-m5-flash": stats(1.0), "claude-opus": stats(3.0)}}
    spec = {**SUITE, "cases": [{"id": f"c{i}", "issue": 15} for i in range(20)]}
    result = cli("bench", "run", "--suite", suite_file(spec), "--no-wait")
    assert result.code == 0 and asked == [] and len(world.dispatched) == 40
    assert "| warning:" not in result.err


def test_a_resume_counts_only_what_updraft_took(world, suite_file):
    world.catalog = catalog()
    world.history = {"agents": {"vibe-m5-flash": stats(1.0), "claude-opus": stats(3.0)}}
    world.refuse[("fix-pagination", "flash")] = [(409, {"disposition": "nope"})] * 3
    path = suite_file()
    assert cli("bench", "run", "--suite", path, "--run-id", "r1", "--no-wait").code == 1
    checked = json.loads(
        cli("bench", "run", "--suite", path, "--run-id", "r1", "--preflight", "--json").out
    )
    # The refused cell is still to send, and costed; the three Updraft took are not.
    assert checked["cells"]["dispatched"] == 3 and checked["cells"]["to_send"] == 1
    assert checked["estimates"]["per_arm"]["flash"]["cells"] == 1
    assert checked["estimates"]["total"]["cost_usd"] == pytest.approx(1.0)


def test_an_interrupted_run_counts_nothing_as_sent(world, suite_file, monkeypatch):
    world.catalog = catalog()
    path = suite_file()

    async def interrupted(*args: Any) -> list[Any]:
        raise KeyboardInterrupt

    monkeypatch.setattr(bench, "dispatch", interrupted)
    assert cli("bench", "run", "--suite", path, "--run-id", "r1", "--no-wait").code == 130
    # The grid was recorded before dispatching; none of it counts as sent.
    assert bench.load_manifest("r1")["dispatched"] == []
    checked = json.loads(
        cli("bench", "run", "--suite", path, "--run-id", "r1", "--preflight", "--json").out
    )
    assert checked["cells"]["dispatched"] == 0 and checked["cells"]["to_send"] == 4
    assert "validation_unvalidated" in [w["code"] for w in checked["warnings"]]


def test_a_resumed_run_counts_what_it_recorded_as_sent(world, suite_file):
    world.catalog = catalog()
    world.history = {"agents": {"vibe-m5-flash": stats(1.0), "claude-opus": stats(3.0)}}
    path = suite_file()
    assert cli("bench", "run", "--suite", path, "--run-id", "r1", "--no-wait").code == 0
    again = cli("bench", "run", "--suite", path, "--run-id", "r1", "--preflight", "--json")
    checked = json.loads(again.out)
    assert checked["cells"]["dispatched"] == 4 and checked["cells"]["to_send"] == 0
    assert checked["estimates"]["total"]["cost_usd"] == 0
    assert "(4 recorded already)" in again.err


def test_an_arm_with_partial_history_says_so(world, suite_file):
    world.catalog = catalog()
    partial = {**stats(1.0), "costed": 2}
    world.history = {"agents": {"vibe-m5-flash": partial}}
    checked = json.loads(cli("bench", "run", "--suite", suite_file(), "--preflight", "--json").out)
    codes = [w["code"] for w in checked["warnings"]]
    assert "partial_cost" in codes and "unknown_cost" in codes
    assert checked["estimates"]["per_arm"]["baseline"]["coverage"] == {"jobs": 0, "costed": 0}


def test_the_catalog_url_is_on_the_suites_updraft(monkeypatch):
    suite = types.SimpleNamespace(url=UPDRAFT, region="us-east-1")
    assert bench_preflight.catalog_url(suite) == (
        "https://updraft.example.com/api/benchmark/catalog"
    )
    # Updraft's base URL, as suite files name it since API keys (#105).
    suite.url = "https://updraft.example.com/"
    assert bench_preflight.catalog_url(suite) == (
        "https://updraft.example.com/api/benchmark/catalog"
    )


async def test_an_unreadable_catalog_is_none(world, monkeypatch):
    from nimbus.cli import remote

    suite = types.SimpleNamespace(
        url="https://x.example.com/jobs", region="us-east-1", api_key=None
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
    [(401, "rejected the API key"), (403, "lacks the benchmark:read scope")],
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
    result = cli("bench", "run", "--suite", suite_file(), "--run-id", "r1", "--preflight")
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
