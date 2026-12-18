"""``nimbus bench run``'s preflight: what the run will dispatch, before anything is.

The suite, as a bench, goes through the same checks the app's Run does
(:mod:`nimbus.agentjobs.preflight`): Updraft's catalog for its agents, judge and hidden
refs (with the same API key, or credentials, as the dispatch), this machine's validation
records, and the stack's stored jobs (``GET /benchmark-cost-history``) for its cost.
Blockers stop the run; warnings need ``--yes``, or a "yes" at the terminal.

A resumed run counts as already dispatched only the cells its manifest records Updraft
took (``dispatched``); a cell refused, unreachable or never attempted -- an interrupted run
-- is still to send, and estimated. A known ``passes_on_base`` validation at the case's
pinned base and hidden commit is an incompatible base, a blocker, as in the app.
"""

from __future__ import annotations

import argparse
import io
import sys
from typing import Any, TextIO

import httpx

from nimbus.agentjobs import preflight as checks
from nimbus.agentjobs import updraft as contract
from nimbus.cli import bench, remote
from nimbus.errors import AppError


def catalog_url(suite: bench.Suite) -> str:
    """Updraft's catalog, on the suite's Updraft."""
    return bench.updraft_url(suite, contract.CATALOG_PATH)


async def fetch_catalog(suite: bench.Suite) -> dict[str, Any] | None:
    """Updraft's catalog, or ``None`` when it cannot be read: the checks it backs are then
    reported unchecked, not failed. A keyed call's ``401``/``403`` is raised instead: every
    dispatch would be refused the same way."""
    url = catalog_url(suite)
    headers = bench.updraft_headers(suite, "GET", url, None)
    try:
        async with remote.http_client() as http:
            response = await http.get(url, headers=headers)
    except httpx.HTTPError:
        return None
    try:
        body = response.json()
    except ValueError:
        body = None
    problem = contract.auth_error(response.status_code, contract.CATALOG_PATH, body)
    if suite.api_key and problem is not None:
        problem.message += " (NIMBUS_UPDRAFT_API_KEY, or the suite's updraft.api_key)"
        raise problem
    return body if response.status_code == 200 and isinstance(body, dict) else None


async def fetch_history(args: argparse.Namespace, agents: list[str]) -> dict[str, Any]:
    """The agents' cost history from the stack's stored jobs; none known if it has none."""
    try:
        async with bench.report_api(args, io.StringIO()) as api:
            answer = await api.get("/benchmark-cost-history", {"agent": sorted(set(agents))})
    except AppError:
        answer = None
    history = (answer or {}).get("agents") or {}
    empty = checks.agent_history([], agents)
    return {agent: history.get(agent) or empty[agent] for agent in agents}


def as_bench(suite: bench.Suite, run_id: str) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "repository": suite.repository,
        "workflow": suite.workflow,
        "config_version": suite.config_version,
        "trials": suite.trials,
        "judge": suite.judge,
        "arms": dict(suite.arms),
        "cases": suite.cases,
    }


def recorded_cells(suite: bench.Suite, run_id: str) -> dict[str, dict[str, Any]]:
    """The cells an earlier invocation of this run saw Updraft take. Only those: the
    manifest's grid is what was planned, and a manifest from before outcomes were recorded
    counts nothing as sent."""
    earlier = bench.load_manifest(run_id) or {}
    return {
        key: {"status": 200, "disposition": "recorded"}
        for key in earlier.get("dispatched") or []
        if isinstance(key, str)
    }


async def run_preflight(
    suite: bench.Suite, run_id: str, unvalidated: list[str], args: argparse.Namespace
) -> dict[str, Any]:
    """The suite's preflight (call after its hidden tests and bases are pinned)."""
    from nimbus.cli import bench_validate

    outcomes = bench_validate.base_outcomes(suite)
    validation = {}
    for case in suite.cases:
        if case.get("hidden_tests") is None:
            validation[case["id"]] = checks.NO_HIDDEN_TESTS
        elif outcomes.get(case["id"]) == bench_validate.PASSES_ON_BASE:
            validation[case["id"]] = checks.INCOMPATIBLE_BASE
        elif case["id"] in unvalidated:
            failed = outcomes.get(case["id"]) not in (None, bench_validate.OK)
            validation[case["id"]] = checks.FAILED if failed else checks.UNVALIDATED
        else:
            validation[case["id"]] = checks.VALID
    return checks.preflight(
        as_bench(suite, run_id),
        recorded_cells(suite, run_id),
        catalog=await fetch_catalog(suite),
        history=await fetch_history(args, list(suite.arms.values())),
        validation=validation,
        max_cells=bench.MAX_CELLS,
    )


def _usd(value: float | None) -> str:
    return "unknown" if value is None else f"${value:,.2f}"


def _minutes(ms: float | None) -> str:
    return "-" if ms is None else f"{ms / 60000:.0f} min"


def preflight_lines(result: dict[str, Any]) -> list[str]:
    """The preflight, for a person deciding whether to dispatch."""
    cells, sample, estimates = result["cells"], result["sample"], result["estimates"]
    lines = [
        f"| preflight: {cells['to_send']} of {cells['total']} job(s) to send"
        + (f" ({cells['dispatched']} recorded already)" if cells["dispatched"] else "")
        + f"; {sample['cases']} case(s) x {sample['arms']} arm(s)"
        + (f" x {sample['trials']} trials" if sample["trials"] > 1 else ""),
    ]
    coverage = result["validation"]["coverage"]
    hidden = sum(n for status, n in coverage.items() if status != checks.NO_HIDDEN_TESTS)
    lines.append(f"|   validation: {coverage[checks.VALID]} of {hidden} hidden-test case(s) valid")
    availability = result["availability"]
    version = availability["config_version"]
    lines.append(
        f"|   config: pinned {version['pinned'] if version['pinned'] is not None else 'active'}"
        f", Updraft on {version['active'] if version['active'] is not None else 'unknown'}"
    )
    for arm, row in estimates["per_arm"].items():
        interval = row["interval"]
        lines.append(
            f"|   {arm} ({row['agent']}, {availability['arms'].get(arm, 'unknown')}): "
            f"{row['cells']} job(s), {_usd(row['cost_usd'])}"
            + (f" [{_usd(interval[0])}-{_usd(interval[1])}]" if interval else "")
            + f" from {row['coverage']['costed']} of {row['coverage']['jobs']} costed job(s);"
            f" p50 {_minutes(row['duration_ms_p50'])}, p90 {_minutes(row['duration_ms_p90'])}"
        )
    total = estimates["total"]
    if total["cost_usd"] is not None:
        interval = total["interval"]
        lines.append(
            f"|   total: {_usd(total['cost_usd'])}"
            + (f" [{_usd(interval[0])}-{_usd(interval[1])}]" if interval else "")
        )
    else:
        lines.append(
            f"|   total: unknown ({_usd(total['known_cost_usd'])} known; no cost history for "
            + ", ".join(total["unknown_arms"])
            + ")"
        )
    lines += [f"| blocker: {issue['message']}" for issue in result["blockers"]]
    lines += [f"| warning: {issue['message']}" for issue in result["warnings"]]
    return lines


def confirm(question: str, err: TextIO) -> bool:
    """Ask the person at the terminal; ``False`` when there is none (tests replace this)."""
    if not sys.stdin.isatty():
        return False
    err.write(question)
    err.flush()
    return sys.stdin.readline().strip().lower() in ("y", "yes")
