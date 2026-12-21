"""``nimbus bench production`` (#98)."""

from __future__ import annotations

import json

from nimbus.cli import bench_production
from tests.test_agentjobs_benchmark import tier_run
from tests.test_agentjobs_production import compare, many
from tests.test_cli_bench import cli, world  # noqa: F401  (the fixture)


def comparison() -> dict:
    result = compare(tier_run(n=72), many(30, "routine", "m-dear", fail_every=15))
    result["window"] = {"since": "2026-11-01T00:00:00+00:00", "until": "2026-11-30T00:00:00+00:00"}
    return result


def test_production_prints_the_comparison_and_never_applies_it(world):  # noqa: F811
    world.reports = [comparison()]
    result = cli("bench", "production", "run-1", "--since", "2026-11-01", "--kind", "implement")
    assert result.code == 0
    asked = world.harness[-1]
    assert asked.url.path == "/api/v1/agent-jobs/benchmarks/run-1/production"
    assert asked.url.params["since"] == "2026-11-01"
    assert asked.url.params["kind"] == "implement"
    assert "until" not in asked.url.params
    assert json.loads(result.out)["benchmark_id"] == "run-1"
    assert "Observational, not causal" in result.err
    assert "routine / m-cheap * [benchmark_only]" in result.err
    assert "production: -" in result.err
    assert "proposal routine: proposed -- m-dear -> m-cheap" in result.err
    assert "not applied" in result.err
    assert "rollback: Roll back if the 95% upper bound" in result.err
    assert "flags: selection_bias" in result.err
    assert "production - benchmark:" in result.err


def test_production_json_is_typed(world):  # noqa: F811
    world.reports = [comparison()]
    printed = json.loads(cli("bench", "production", "run-1", "--json").out)
    assert printed["type"] == "production_comparison"
    assert all(p["applied"] is False for p in printed["proposals"])


def test_an_unknown_benchmark_is_an_error(world):  # noqa: F811
    world.reports = [404]
    result = cli("bench", "production", "nope")
    assert result.code != 0
    assert "no benchmark 'nope'" in result.err


def test_lines_handle_an_empty_comparison():
    lines = bench_production.production_lines(
        {
            "benchmark_id": "b",
            "kind": "implement",
            "caveat": "c",
            "coverage": {"rate": None},
            "rows": [
                {
                    "tier": "routine",
                    "model": "m",
                    "population": "production_only",
                    "benchmark": None,
                    "production": {"decided": 2, "duration_seconds": {"median": None}},
                    "difference": None,
                    "flags": [],
                }
            ],
            "proposals": [{"tier": "complex", "status": "none", "recommended": {}}],
            "warnings": ["w"],
        }
    )
    assert "coverage: 0 of 0 joinable production jobs ran" in lines[2]
    assert "  benchmark:  -" in lines
    assert any(line.startswith("  production: n=2") and "p50 -" in line for line in lines)
    assert "proposal complex: none -- - -> - (needs a person's approval; not applied)" in lines
    assert lines[-1] == "warning: w"
