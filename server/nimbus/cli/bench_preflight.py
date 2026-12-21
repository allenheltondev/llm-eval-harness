"""``nimbus bench run``'s preflight: what the benchmark will dispatch, before anything is.

The suite, as a bench, goes through the same checks the app's Run shows
(:mod:`nimbus.agentjobs.preflight`): Updraft's catalog for its repository, workflow,
actor, teams and labeled issues (read with the same API key as the dispatch), and the
stack's stored jobs (``GET /benchmark-cost-history``) for each team's cost. It informs: blockers
(what Updraft would refuse) stop the run, and warnings need ``--yes`` or a "yes" at the
terminal.

A resumed benchmark counts as already dispatched only the cells its record says Updraft
took; anything else is still to send, and estimated.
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


async def fetch_catalog(suite: bench.Suite) -> dict[str, Any] | None:
    """Updraft's catalog, or ``None`` when it cannot be read: the checks it backs are then
    reported unchecked, not failed. A ``401``/``403`` (the key's problem) is raised instead:
    every dispatch would be refused the same way."""
    url = bench.updraft_url(suite, contract.CATALOG_PATH)
    headers = bench.updraft_headers(suite, None)
    try:
        async with remote.http_client() as http:
            response = await http.get(url, headers=headers, params={"repository": suite.repository})
    except httpx.HTTPError:
        return None
    try:
        body = response.json()
    except ValueError:
        body = None
    problem = contract.auth_error(response.status_code, contract.CATALOG_PATH, body)
    if problem is not None:
        problem.message += " (NIMBUS_UPDRAFT_API_KEY, or the suite's updraft.api_key)"
        raise problem
    return body if response.status_code == 200 and isinstance(body, dict) else None


async def fetch_history(args: argparse.Namespace, teams: list[str]) -> dict[str, Any]:
    """The teams' cost history from the stack's stored jobs; none known if it has none."""
    if not teams:
        return {}
    try:
        async with bench.report_api(args, io.StringIO()) as api:
            answer = await api.get("/benchmark-cost-history", {"team": sorted(set(teams))})
    except AppError:
        answer = None
    history = (answer or {}).get("teams") or {}
    empty = checks.team_history([], teams)
    return {team: history.get(team) or empty[team] for team in teams}


def recorded_cells(benchmark_id: str) -> dict[str, dict[str, Any]]:
    """The cells an earlier invocation of this benchmark saw Updraft take."""
    earlier = bench.load_manifest(benchmark_id) or {}
    return {
        key: {"status": 200, "disposition": "recorded"}
        for key in earlier.get("dispatched") or []
        if isinstance(key, str)
    }


def recorded_runs(benchmark_id: str) -> set[tuple[str, int]]:
    """The task and trials that may have started in an earlier invocation: accepted, or
    asked for with no answer heard."""
    earlier = bench.load_manifest(benchmark_id) or {}
    return {
        (task, trial)
        for task, trials in (earlier.get("task_started") or {}).items()
        for trial in trials
    } | set((earlier.get("task_unanswered") or {}).items())


async def run_preflight(
    suite: bench.Suite, benchmark_id: str, args: argparse.Namespace
) -> dict[str, Any]:
    checked = checks.preflight(
        bench.as_bench(suite, benchmark_id),
        recorded_cells(benchmark_id),
        catalog=await fetch_catalog(suite),
        history=await fetch_history(args, suite.teams),
        max_cells=bench.MAX_CELLS,
        pinned=recorded_runs(benchmark_id),
    )
    return with_grading(checked, suite, args.suite)


def with_grading(checked: dict[str, Any], suite: bench.Suite, suite_path: Any) -> dict[str, Any]:
    """The preflight with what Nimbus itself requires of a graded task: hidden tests
    qualified by ``bench validate`` for exactly what the file names (a blocker), and a
    warning for tasks that will have no objective grade at all."""
    from nimbus.cli import bench_grading

    graded = bench_grading.graded_tasks(suite)
    unvalidated = bench_grading.unvalidated_tasks(suite)
    if unvalidated:
        checked["blockers"].append(
            {
                "code": "hidden_tests_not_validated",
                "message": f"Hidden tests not validated for {len(unvalidated)} task(s) "
                f"({', '.join(unvalidated)}): nimbus bench validate --suite {suite_path}",
                "subjects": sorted(unvalidated),
            }
        )
        checked["ready"] = False
    ungraded = sorted(task["id"] for task in suite.tasks if task not in graded)
    if graded and ungraded:
        checked["warnings"].append(
            {
                "code": "tasks_without_hidden_tests",
                "message": f"{len(ungraded)} task(s) have no hidden_tests and will have no "
                f"objective grade ({', '.join(ungraded)}): no quality ranking",
                "subjects": ungraded,
            }
        )
    checked["grading"] = {
        "tasks_with_hidden_tests": len(graded),
        "validated": len(graded) - len(unvalidated),
        "tasks": len(suite.tasks),
    }
    return checked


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
        + f"; {sample['tasks']} task(s) x {sample['teams']} team(s)"
        + (f" x {sample['trials']} trials" if sample["trials"] > 1 else ""),
    ]
    for team, row in estimates["per_team"].items():
        interval = row["interval"]
        lines.append(
            f"|   {team}: {row['cells']} job(s), {_usd(row['cost_usd'])}"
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
            + ", ".join(total["unknown_teams"])
            + ")"
        )
    grading = result.get("grading") or {}
    if grading.get("tasks_with_hidden_tests"):
        lines.append(
            f"|   hidden tests: {grading['validated']} of {grading['tasks']} task(s) ready "
            f"({grading['tasks_with_hidden_tests']} with hidden_tests)"
        )
    lines += [f"| blocker: {issue['message']}" for issue in result["blockers"]]
    lines += [f"| warning: {issue['message']}" for issue in result["warnings"]]
    return lines


def cleared(checked: dict[str, Any], err: TextIO, *, yes: bool) -> bool:
    """Whether to dispatch after this preflight: no blocker, and its warnings (if any)
    confirmed by ``yes`` or the person at the terminal."""
    if checked["blockers"]:
        err.write("nimbus: not dispatched: the preflight found blockers\n")
        return False
    if checked["warnings"] and not (
        yes
        or confirm(
            f"| dispatch {checked['cells']['to_send']} job(s) despite "
            f"{len(checked['warnings'])} warning(s)? [y/N] ",
            err,
        )
    ):
        err.write("nimbus: not dispatched: confirm the preflight's warnings, or pass --yes\n")
        return False
    return True


def confirm(question: str, err: TextIO) -> bool:
    """Ask the person at the terminal; ``False`` when there is none (tests replace this)."""
    if not sys.stdin.isatty():
        return False
    err.write(question)
    err.flush()
    return sys.stdin.readline().strip().lower() in ("y", "yes")
