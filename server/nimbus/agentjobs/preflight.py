"""Before a benchmark is dispatched: what will run, and what it may cost.

``preflight`` is pure: it is handed the bench (or, for ``nimbus bench run``, the suite file
as a bench), the cells already dispatched, Updraft's catalog and the stored jobs' history,
and reads or writes nothing itself. Its answer::

    cells        how many task x team x trial cells there are, how many are already
                 dispatched (a resumed run) and how many a dispatch now would send, per team
    sample       tasks, teams and trials: the paired comparison's sample size
    estimates    each team's and the total cost and job time of the cells to send, from the
                 stored jobs of the same teams, with their coverage and a 95% interval
    blockers     what Updraft would refuse or the bench cannot run with
    warnings     what makes the results weaker or the cost unknown

Whether the arms of a task ran the same work is decided after the run from each job's
``ran`` (:mod:`nimbus.agentjobs.benchmark`). What Updraft's catalog shows it would refuse is
a blocker: a repository or workflow it does not have, an actor it does not allow, a team
that is no pool, a pool with no enabled agent (both :mod:`nimbus.agentjobs.teams`), and an
issue still to be sent that is not open with the ``updraft:team-run`` label.

A team Updraft would not run is refused by :func:`cell_blocks` for every bench, gated or
not: Updraft would refuse the whole request, the other teams' jobs included. That holds only
for a task and trial that cannot have started: Updraft checks one that has against the config
it started with, which the catalog does not show, so those are sent and Updraft decides
(warnings ``team_config_pinned`` and ``new_benchmark_needed``).

A bench that pins a base, carries a grading fixture or requires single-agent teams is
**gated** (:func:`nimbus.agentjobs.benches.enforced`): :func:`cell_blocks` says which of its
cells may not be dispatched and why -- a graded task with no ``ok`` validation of exactly
its fixture, a pinned base that is not a full SHA or that Updraft answered
``base_unavailable`` for (the stack cannot fetch the repository itself: Updraft's answer is
the evidence), an issue without the team run label, a team that is not one enabled agent
when the bench requires that. Those are blockers here, and the dispatch route refuses the
cells they name, with no override, while the rest go. A bench with none of these is
informed, not gated: only a team Updraft would not run is held back.

**Cost** is the whole job's ``telemetry.cost_usd``, of the same team's finished implement
jobs -- its benchmark jobs (``tags.team``) only, when it has any, else the production jobs
its pool ran (``routing.pool``). A job that reported no cost is *missing*, never zero: the
mean is over the jobs that reported one, the coverage says how many that was, and a team
none of whose jobs did has no estimate -- nor then does the total.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable, Mapping
from typing import Any

from nimbus.agentjobs import fixtures
from nimbus.agentjobs.benches import (
    cell_key,
    cells,
    dispatched,
    enforced,
    keeps_config,
    maybe_pinned,
    maybe_started,
    pinned_base,
    run_of,
    run_record,
)
from nimbus.agentjobs.benchmark import _duration_ms, _percentile, arm_of
from nimbus.agentjobs.schemas import is_benchmark, is_synthetic
from nimbus.agentjobs.teams import (
    CONFIG_KEPT,
    INVALID_TEAM,
    NEEDS_NEW_BENCHMARK,
    TEAM_DISABLED,
    TEAM_UNKNOWN,
    agent_names,
    agents_by_state,
    config_version,
    listed_teams,
    team_problems,
)
from nimbus.agentjobs.updraft import TEAM_RUN_LABEL

#: How far back the stored jobs are read for cost and duration.
HISTORY_DAYS = 90
#: Fewer tasks than this and a paired comparison can only find a large difference.
SMALL_SAMPLE_TASKS = 20
#: With fewer tasks, no exact McNemar test reaches p < 0.05 (2 * 0.5**5 > 0.05).
MIN_SIGNIFICANT_TASKS = 6
#: The z of a two-sided 95% interval.
Z95 = 1.96


# --------------------------------------------------------------------------- #
# History
# --------------------------------------------------------------------------- #


def team_history(jobs: Iterable[Mapping[str, Any]], teams: Iterable[str]) -> dict[str, Any]:
    """Each team's cost and duration per job, from stored jobs (``record_of`` shape).

    A job counts for the team that ran it: a benchmark job's ``tags.team``, else the pool
    it was routed to (``routing.pool``). Synthetic and non-implement jobs never count.
    Benchmark jobs are what a benchmark cell is most like, so when a team has any, only
    they count (``source``: ``benchmark``)."""
    wanted = set(teams)
    found: dict[str, list[Mapping[str, Any]]] = {team: [] for team in wanted}
    for job in jobs:
        if is_synthetic(job.get("stack")) or job.get("kind") not in (None, "implement"):
            continue
        if (job.get("tags") or {}).get("benchmark_id"):
            team = arm_of(job)
        elif is_benchmark(job):
            # Updraft's dispatch before tags ran a per-agent arm, not a team.
            continue
        else:
            team = (job.get("routing") or {}).get("pool")
        if team in wanted:
            found[team].append(job)
    return {team: _stats(found[team]) for team in sorted(wanted)}


def _stats(jobs: list[Mapping[str, Any]]) -> dict[str, Any]:
    benchmark = [job for job in jobs if (job.get("tags") or {}).get("benchmark_id")]
    source = "benchmark" if benchmark else "all" if jobs else None
    jobs = benchmark or jobs
    costs = [
        float(cost)
        for job in jobs
        if (cost := (job.get("telemetry") or {}).get("cost_usd")) is not None
    ]
    durations = [float(d) for job in jobs if (d := _duration_ms(job)) is not None]
    return {
        "source": source,
        "jobs": len(jobs),
        "costed": len(costs),
        "mean_cost_usd": statistics.fmean(costs) if costs else None,
        "sd_cost_usd": statistics.stdev(costs) if len(costs) > 1 else None,
        "timed": len(durations),
        "mean_duration_ms": statistics.fmean(durations) if durations else None,
        "duration_ms_p50": _percentile(durations, 0.5),
        "duration_ms_p90": _percentile(durations, 0.9),
    }


# --------------------------------------------------------------------------- #
# Estimates
# --------------------------------------------------------------------------- #


def _interval(n: int, stats: Mapping[str, Any]) -> tuple[float, float] | None:
    """A 95% interval for the sum of ``n`` more jobs' cost: the jobs' own spread plus the
    uncertainty of the mean, from ``costed`` samples. ``None`` from fewer than two."""
    sd = stats.get("sd_cost_usd")
    if sd is None:
        return None
    mean, k = stats["mean_cost_usd"], stats["costed"]
    half = Z95 * math.sqrt(n * sd**2 * (1 + n / k))
    return max(0.0, n * mean - half), n * mean + half


def estimate(to_send: Mapping[str, int], history: Mapping[str, Any]) -> dict[str, Any]:
    """Each team's and the total cost and job time of ``to_send`` cells per team."""
    per_team: dict[str, Any] = {}
    for arm, n in to_send.items():
        stats = history.get(arm) or _stats([])
        known = stats["mean_cost_usd"] is not None
        interval = _interval(n, stats) if known and n else (0.0, 0.0) if known else None
        per_team[arm] = {
            "cells": n,
            "cost_usd": n * stats["mean_cost_usd"] if known else None,
            "interval": list(interval) if interval else None,
            "coverage": {"jobs": stats["jobs"], "costed": stats["costed"]},
            "source": stats["source"],
            "mean_cost_usd": stats["mean_cost_usd"],
            "job_ms": n * stats["mean_duration_ms"]
            if stats["mean_duration_ms"] is not None
            else None,
            "duration_ms_p50": stats["duration_ms_p50"],
            "duration_ms_p90": stats["duration_ms_p90"],
        }
    known = [a for a in per_team.values() if a["cost_usd"] is not None]
    unknown = sorted(arm for arm, a in per_team.items() if a["cost_usd"] is None and a["cells"])
    intervals = [a["interval"] for a in per_team.values() if a["cells"]]
    total_interval = None
    if not unknown and all(intervals):
        # Teams' costs are independent: the halves add in quadrature around the sum.
        centre = sum(a["cost_usd"] for a in known)
        half = math.sqrt(sum(((hi - lo) / 2) ** 2 for lo, hi in intervals))
        total_interval = [max(0.0, centre - half), centre + half]
    cells = sum(to_send.values())
    return {
        "total": {
            "cost_usd": None if unknown else sum(a["cost_usd"] for a in known),
            "known_cost_usd": sum(a["cost_usd"] for a in known),
            "unknown_teams": unknown,
            "interval": total_interval,
        },
        "per_team": per_team,
        "coverage": {
            "cells": cells,
            "cells_estimated": sum(a["cells"] for a in known),
            "jobs": sum(a["coverage"]["jobs"] for a in per_team.values()),
            "costed": sum(a["coverage"]["costed"] for a in per_team.values()),
        },
        "job_ms": sum(a["job_ms"] for a in per_team.values() if a["job_ms"] is not None)
        if all(a["job_ms"] is not None for a in per_team.values() if a["cells"])
        else None,
        "history_days": HISTORY_DAYS,
    }


# --------------------------------------------------------------------------- #
# The preflight
# --------------------------------------------------------------------------- #


#: Warning codes about how much dispatch enforces.
UNGATED = "ungated"
UNGRADED_TASKS = "tasks_without_hidden_tests"


def _issue(code: str, message: str, subjects: Iterable[str] = ()) -> dict[str, Any]:
    return {"code": code, "message": message, "subjects": sorted(set(subjects))}


#: Warning codes about a run that keeps the config it started with.
TEAM_CONFIG_PINNED = "team_config_pinned"
NEW_BENCHMARK_NEEDED = "new_benchmark_needed"


def _check_teams(
    bench: Mapping[str, Any],
    done: Mapping[str, Mapping[str, Any]],
    pinned: set[tuple[Any, ...]],
    catalog: Mapping[str, Any] | None,
    blockers: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
) -> None:
    """The teams Updraft would not run: a blocker for the runs still to start, and only a
    warning for those that may have, which Updraft checks against their own config. A team
    with every cell sent is in no request, so nothing is said of it."""
    grid = cells(bench)
    waiting = [c for c in grid if not dispatched(done.get(cell_key(c[0]["id"], c[1], c[2])) or {})]
    fresh = {
        team for task, team, trial in waiting if run_of(done, task["id"], team, trial) not in pinned
    }
    kept = {
        team for task, team, trial in waiting if run_of(done, task["id"], team, trial) in pinned
    }
    problems = team_problems(bench["teams"], catalog)
    blocking = {t: p for t, p in problems.items() if t in fresh or not grid}
    note = f". {CONFIG_KEPT}" if len(bench["teams"]) > 1 else ""
    unknown = [team for team, problem in blocking.items() if problem["code"] == TEAM_UNKNOWN]
    disabled = [team for team, problem in blocking.items() if problem["code"] == TEAM_DISABLED]
    if unknown:
        blockers.append(
            _issue(
                TEAM_UNKNOWN,
                f"Not a pool in Updraft's catalog: {', '.join(unknown)}{note}",
                unknown,
            )
        )
    if disabled:
        messages = "; ".join(problems[team]["message"] for team in disabled)
        blockers.append(_issue(TEAM_DISABLED, messages + note, disabled))
    deferred = [team for team in problems if team in kept]
    if deferred:
        warnings.append(
            _issue(
                TEAM_CONFIG_PINNED,
                "Updraft's current config would not run these teams, but jobs of tasks and "
                "trials that may have started are sent anyway: Updraft checks those against "
                "the config they started with: " + ", ".join(deferred),
                deferred,
            )
        )
    known = keeps_config(done, bench)
    refused = [
        (task["id"], team, trial)
        for task, team, trial in waiting
        if run_of(done, task["id"], team, trial) in known
        and (done.get(cell_key(task["id"], team, trial)) or {}).get("disposition") == INVALID_TEAM
    ]
    if refused:
        warnings.append(
            _issue(
                NEW_BENCHMARK_NEEDED,
                "Updraft cannot run these under the config their task and trial started with, "
                "and it keeps that config: changing Updraft now does not help, run the team in "
                "a new benchmark: "
                + ", ".join(f"{task} x {team} #{trial}" for task, team, trial in refused),
                [team for _, team, _ in refused],
            )
        )


def _check_catalog(
    bench: Mapping[str, Any],
    catalog: Mapping[str, Any] | None,
    blockers: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    pending: Iterable[Mapping[str, Any]] = (),
) -> None:
    """What Updraft's catalog says it would refuse: another repository, a workflow it no
    longer has, an actor not allowed to dispatch it, and an issue of ``pending`` (the tasks
    with cells still to send) it would not start on."""
    if catalog is None:
        warnings.append(
            _issue(
                "catalog_unavailable",
                "Updraft's catalog could not be read: the workflow, actor and teams are unchecked",
            )
        )
        return
    if catalog.get("repository") != bench["repository"]:
        blockers.append(
            _issue(
                "repository_changed",
                f"Updraft's catalog is for {catalog.get('repository')}, not "
                f"{bench['repository']}: create a new benchmark",
            )
        )
        return
    workflow = next(
        (w for w in catalog.get("workflows") or [] if w.get("id") == bench["workflow"]), None
    )
    if workflow is None:
        blockers.append(
            _issue(
                "workflow_missing",
                f"{bench['workflow']} is not a workflow of {bench['repository']} in Updraft's "
                "config",
                [bench["workflow"]],
            )
        )
        return
    if bench.get("actor") not in (workflow.get("actors") or []):
        blockers.append(
            _issue(
                "actor_not_allowed",
                f"{bench.get('actor')} may no longer dispatch {bench['workflow']}",
                [str(bench.get("actor"))],
            )
        )
    issues = catalog.get("issues")
    if isinstance(issues, list) and not catalog.get("issuesTruncated"):
        startable = {issue.get("number") for issue in issues if isinstance(issue, Mapping)}
        unlabeled = [task for task in pending if task.get("issue") not in startable]
        if unlabeled:
            blockers.append(
                _issue(
                    "issue_not_labeled",
                    f"Not an open issue labeled {TEAM_RUN_LABEL} in {bench['repository']}: "
                    + ", ".join(f"#{task.get('issue')} ({task['id']})" for task in unlabeled)
                    + f". Apply the label as {bench.get('actor')}",
                    [str(task["id"]) for task in unlabeled],
                )
            )


#: Why a gated bench's cell may not be dispatched now (any bench's: ``TEAM_UNKNOWN`` and
#: ``TEAM_DISABLED``).
NOT_VALIDATED = "hidden_tests_not_validated"
BASE_INVALID = "base_invalid"
BASE_UNAVAILABLE = "base_unavailable"
NOT_LABELED = "issue_not_labeled"
NOT_SINGLE_AGENT = "team_not_single_agent"
TEAMS_UNCHECKED = "teams_unchecked"
#: In a run that may have started, nothing shows the team was one agent in its config.
TEAM_UNVERIFIED = "team_unverified"
_TEAM_CODES = (NOT_SINGLE_AGENT, TEAMS_UNCHECKED, TEAM_UNVERIFIED)


def task_validations(
    bench: Mapping[str, Any], records: Mapping[str, Mapping[str, Any] | None]
) -> dict[str, dict[str, Any]]:
    """Each graded task's validation key and whether its current record is ``ok``, from
    ``records`` (the current record by key, ``ValidationStore.current_many``)."""
    found: dict[str, dict[str, Any]] = {}
    for task in bench["tasks"]:
        key = fixtures.validation_key(bench["repository"], task, bench.get("grading"))
        if key is None:
            continue
        record = records.get(key) or {}
        found[task["id"]] = {
            "key": key,
            "status": record.get("status"),
            "validated": record.get("status") == "ok" and bool(record.get("ok")),
        }
    return found


def cell_blocks(
    bench: Mapping[str, Any],
    done: Mapping[str, Mapping[str, Any]],
    *,
    catalog: Mapping[str, Any] | None,
    validations: Mapping[str, Mapping[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """The not-yet-dispatched cells that may not be dispatched now, each with its reasons
    (``{code, message}``): in any bench those of a team Updraft would not run, in a gated
    one also those its gates refuse.

    The catalog is of the active config, so it decides only for runs that cannot have
    started. In one that may have, whether Updraft can run a team is its own to say, and a
    team is a single agent only by what was recorded of the run's own config
    (:func:`_verified_single`): with no such evidence it is held back."""
    task_reasons = _task_blocks(bench, done, catalog, validations) if enforced(bench) else {}
    note = f". {CONFIG_KEPT}" if len(bench["teams"]) > 1 else ""
    unrunnable = {
        team: [{**problem, "message": problem["message"] + note}]
        for team, problem in team_problems(bench["teams"], catalog).items()
    }
    not_single = _single_agent_blocks(bench, catalog)
    # A retry keeps its trial's config, so the active one says nothing of it either.
    pinned = maybe_started(done, bench) | keeps_config(done, bench)
    blocked: dict[str, list[dict[str, Any]]] = {}
    for task, team, trial in cells(bench):
        key = cell_key(task["id"], team, trial)
        if dispatched(done.get(key) or {}):
            continue
        run = run_of(done, task["id"], team, trial)
        if run not in pinned:
            team_reasons = unrunnable.get(team) or not_single.get(team, [])
        else:
            verified = not bench.get("single_agent_teams") or _verified_single(
                run_record(done, *run), done.get(key), team
            )
            team_reasons = [] if verified else [_unverified(team)]
        reasons = task_reasons.get(task["id"], []) + team_reasons
        if reasons:
            blocked[key] = reasons
    return blocked


def _verified_single(
    run: Mapping[str, Any] | None, cell: Mapping[str, Any] | None, team: str
) -> bool:
    """Whether ``team`` was one enabled agent in the config its run was sent on: as recorded
    with the run or, for a run from before that was, because the team was in a request that
    was or may have been accepted, which it had to be checked for."""
    pools = (run or {}).get("single_agent_teams")
    if pools is not None:
        return team in pools
    return cell is not None and (bool(cell.get("base_sha")) or maybe_pinned(cell))


def _unverified(team: str) -> dict[str, Any]:
    return {
        "code": TEAM_UNVERIFIED,
        "message": f"{team}: the bench compares single agents, and nothing shows this team was "
        f"one enabled agent in the config the run was sent on; {NEEDS_NEW_BENCHMARK}",
    }


def _task_blocks(
    bench: Mapping[str, Any],
    done: Mapping[str, Mapping[str, Any]],
    catalog: Mapping[str, Any] | None,
    validations: Mapping[str, Mapping[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Why each task of a gated bench may not be dispatched now."""
    task_reasons: dict[str, list[dict[str, Any]]] = {}
    for task in bench["tasks"]:
        reasons = task_reasons.setdefault(task["id"], [])
        validation = validations.get(task["id"])
        if fixtures.retired(task):
            # Validated or not: a job of it could never be graded.
            reasons.append(
                {
                    "code": fixtures.FIXTURE_RETIRED,
                    "message": f"{task['id']}: its hidden tests are in a git repository Nimbus "
                    f"no longer reads; {fixtures.USE_STORED}, in a new benchmark",
                }
            )
        elif fixtures.graded(task) and not (validation or {}).get("validated"):
            status = (validation or {}).get("status")
            here = (validation or {}).get("validate_bench") or {}
            if here.get("state") == "failed":
                last = (
                    f". validate_bench last failed at the {here.get('failing_gate')} gate "
                    f"({here.get('error')})"
                )
            else:
                last = f". A validation of it is {here['state']}" if here else ""
            reasons.append(
                {
                    "code": NOT_VALIDATED,
                    "message": f"{task['id']}: its hidden tests have no ok validation of "
                    "exactly this fixture"
                    + (f" (the current one is {status})" if status else "")
                    + ": call validate_bench"
                    + last,
                }
            )
        base = task.get("base")
        if base is not None and pinned_base(task) is not None:
            if not fixtures.hidden_tests.SHA.match(base):
                reasons.append(
                    {
                        "code": BASE_INVALID,
                        "message": f"{task['id']}: the pinned base is not a full 40-character "
                        "commit SHA",
                    }
                )
            elif any(
                (done.get(cell_key(task["id"], team, trial)) or {}).get("disposition")
                == BASE_UNAVAILABLE
                for _, team, trial in (c for c in cells(bench) if c[0]["id"] == task["id"])
            ):
                reasons.append(
                    {
                        "code": BASE_UNAVAILABLE,
                        "message": f"{task['id']}: Updraft could not fetch the pinned base "
                        f"{base[:12]} from {bench['repository']}",
                    }
                )
    issues = (catalog or {}).get("issues")
    if (
        catalog is not None
        and catalog.get("repository") == bench["repository"]
        and isinstance(issues, list)
        and not catalog.get("issuesTruncated")
    ):
        startable = {issue.get("number") for issue in issues if isinstance(issue, Mapping)}
        for task in bench["tasks"]:
            if task.get("issue") not in startable:
                task_reasons[task["id"]].append(
                    {
                        "code": NOT_LABELED,
                        "message": f"#{task.get('issue')} ({task['id']}) is not an open issue "
                        f"labeled {TEAM_RUN_LABEL}",
                    }
                )
    return task_reasons


def _single_agent_blocks(
    bench: Mapping[str, Any], catalog: Mapping[str, Any] | None
) -> dict[str, list[dict[str, Any]]]:
    """In a bench that requires single-agent teams, why each team that is not one enabled
    agent may not be dispatched now."""
    if not bench.get("single_agent_teams"):
        return {}
    reasons: dict[str, list[dict[str, Any]]] = {}
    listed = listed_teams(catalog)
    for team in bench["teams"]:
        if listed is None:
            reasons[team] = [
                {
                    "code": TEAMS_UNCHECKED,
                    "message": f"{team}: Updraft's catalog could not be read, so it is "
                    "unknown whether the team is one enabled agent",
                }
            ]
            continue
        enabled, disabled = agents_by_state(listed.get(team) or {}) or ([], [])
        if len(enabled) != 1:
            reasons[team] = [
                {
                    "code": NOT_SINGLE_AGENT,
                    "message": f"{team}: the bench compares single agents, and this "
                    f"team has {len(enabled)} enabled agent(s)"
                    + (f" (not counting disabled: {agent_names(disabled)})" if disabled else ""),
                }
            ]
    return reasons


def _block_issues(
    bench: Mapping[str, Any], blocked: Mapping[str, list[dict[str, Any]]]
) -> list[dict[str, Any]]:
    """The blockers :func:`cell_blocks` found, one per reason, naming its tasks or teams.
    The label and the teams Updraft would not run are left to the catalog checks, which
    report them for every bench."""
    by_code: dict[str, dict[str, Any]] = {}
    for task, team, trial in cells(bench):
        for reason in blocked.get(cell_key(task["id"], team, trial), []):
            if reason["code"] in (NOT_LABELED, TEAM_UNKNOWN, TEAM_DISABLED):
                continue
            subject = team if reason["code"] in _TEAM_CODES else task["id"]
            entry = by_code.setdefault(reason["code"], {"messages": {}, "subjects": set()})
            entry["messages"][subject] = reason["message"]
            entry["subjects"].add(subject)
    return [
        _issue(
            code,
            "; ".join(entry["messages"][s] for s in sorted(entry["subjects"])),
            entry["subjects"],
        )
        for code, entry in by_code.items()
    ]


def preflight(
    bench: Mapping[str, Any],
    done: Mapping[str, Mapping[str, Any]],
    *,
    catalog: Mapping[str, Any] | None,
    history: Mapping[str, Any],
    max_cells: int | None = None,
    validations: Mapping[str, Mapping[str, Any]] | None = None,
    pinned: Iterable[tuple[str, int]] = (),
) -> dict[str, Any]:
    """What dispatching ``bench`` now would do (module docstring).

    Args:
        bench: A stored bench, or a suite file in its shape.
        done: Each dispatched cell's last result and each run's record (``BenchStore.records``).
        catalog: Updraft's catalog, or ``None`` when it could not be read.
        history: :func:`team_history` of the bench's teams.
        max_cells: The most cells one benchmark holds, when checked here.
        validations: For a stored bench, each graded task's :func:`task_validations`:
            the bench's blocked cells are then worked out (:func:`cell_blocks`). ``None``
            (the CLI's suite file, which checks its own) gates nothing here.
        pinned: The ``(task id, trial)`` runs that may have started, beyond those ``done``
            shows (the CLI's record keeps only the cells Updraft took).
    """
    blockers: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    teams: list[str] = list(bench["teams"])
    tasks: list[Mapping[str, Any]] = list(bench["tasks"])
    trials = list(range(1, bench["trials"] + 1))

    if not teams:
        blockers.append(_issue("no_teams", "Add at least one team"))
    if not tasks:
        blockers.append(_issue("no_tasks", "Add at least one task"))
    total = len(teams) * len(tasks) * len(trials)
    if max_cells is not None and total > max_cells:
        blockers.append(
            _issue("too_many_cells", f"{total} jobs; one benchmark holds at most {max_cells}")
        )

    per_team = {team: {"total": 0, "to_send": 0} for team in teams}
    counts = {"dispatched": 0, "refused": 0, "unsent": 0}
    pending: dict[str, Mapping[str, Any]] = {}
    for task in tasks:
        for team in teams:
            for trial in trials:
                result = done.get(cell_key(task["id"], team, trial))
                per_team[team]["total"] += 1
                if result is not None and dispatched(result):
                    counts["dispatched"] += 1
                    continue
                counts["refused" if result is not None else "unsent"] += 1
                per_team[team]["to_send"] += 1
                pending[task["id"]] = task

    kept = maybe_started(done, bench) | keeps_config(done, bench) | set(pinned)
    _check_teams(bench, done, kept, catalog, blockers, warnings)
    _check_catalog(bench, catalog, blockers, warnings, pending.values())
    blocked: dict[str, list[dict[str, Any]]] = {}
    if validations is not None:
        blocked = cell_blocks(bench, done, catalog=catalog, validations=validations)
        blockers += _block_issues(bench, blocked)
        if not enforced(bench):
            warnings.append(
                _issue(
                    UNGATED,
                    "This bench is UNGATED: no task names a pinned base or a grading fixture "
                    "and single_agent_teams is off, so dispatch refuses no cell beyond what "
                    "Updraft refuses, each team run starts from whatever commit the first job "
                    "ran, and no hidden-test grade is required before ranking. To gate it, "
                    "create it with each task's base and grading fixture (and "
                    "single_agent_teams where arms are compared).",
                )
            )
        else:
            ungraded = [t["id"] for t in tasks if t["id"] not in validations]
            if ungraded and validations:
                warnings.append(
                    _issue(
                        UNGRADED_TASKS,
                        "These tasks of a graded bench have no grading fixture, so the report "
                        "ranks no team on them by hidden tests: " + ", ".join(ungraded),
                        ungraded,
                    )
                )

    if tasks and len(tasks) < SMALL_SAMPLE_TASKS:
        detail = (
            f"; with fewer than {MIN_SIGNIFICANT_TASKS} no difference between teams can be "
            "significant"
            if len(tasks) < MIN_SIGNIFICANT_TASKS
            else ": only a large difference between teams can be significant"
        )
        warnings.append(_issue("small_sample", f"{len(tasks)} task(s){detail}"))

    estimates = estimate({team: t["to_send"] for team, t in per_team.items()}, history)
    unknown = estimates["total"]["unknown_teams"]
    if unknown:
        warnings.append(
            _issue(
                "unknown_cost",
                "No stored job of these teams reported a cost, so the total is not known: "
                + ", ".join(unknown),
                unknown,
            )
        )
    partial = sorted(
        team
        for team, t in estimates["per_team"].items()
        if t["cells"]
        and t["cost_usd"] is not None
        and t["coverage"]["costed"] < t["coverage"]["jobs"]
    )
    if partial:
        warnings.append(
            _issue(
                "partial_cost",
                "Some stored jobs of these teams reported no cost; their estimate is from "
                "the jobs that did: " + ", ".join(partial),
                partial,
            )
        )
    return {
        "benchmark_id": bench.get("benchmark_id"),
        "ready": not blockers,
        # The config checked: what a run not started yet is sent on.
        "config_version": config_version(catalog),
        "cells": {
            "total": total,
            **counts,
            "to_send": counts["refused"] + counts["unsent"],
            "per_team": per_team,
        },
        "sample": {
            "tasks": len(tasks),
            "teams": len(teams),
            "trials": len(trials),
            "trials_per_team": len(tasks) * len(trials),
        },
        "estimates": estimates,
        "blockers": blockers,
        "warnings": warnings,
        **(
            {
                "grading": {
                    "gated": enforced(bench),
                    "tasks_with_hidden_tests": len(validations),
                    "validated": sum(1 for v in validations.values() if v["validated"]),
                    "tasks": dict(validations),
                    "pinned_bases": {
                        t["id"]: t["base"] for t in tasks if pinned_base(t) is not None
                    },
                },
                "blocked_cells": len(blocked),
            }
            if validations is not None
            else {}
        ),
    }
