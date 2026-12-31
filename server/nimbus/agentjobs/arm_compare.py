"""Several benchmarks' arms compared as one result.

Pure functions over the reports :func:`nimbus.agentjobs.benchmark.benchmark_report` gives,
the jobs behind them and the groupings of :mod:`nimbus.agentjobs.groupings`. Outcomes and
grades are the reports' own: nothing is graded, or judged comparable, a second way here.

**A cell** is one task, arm and trial. Every cell of the benches' grids is in exactly one
state, and every state is counted in every answer:

* ``submitted``: it left a pull request or a head. ``graded`` when its hidden tests count.
  A head with a grade that counts is a submission **whatever its job's outcome**: Updraft
  reports a job as ``deferred`` or ``not-started`` when only its review was, after the agent
  had finished and published. Such a cell's ``attribution`` is ``grade``.
* ``failed``: its agent ran and submitted nothing (a timeout).
* ``not_run``: it never started, with why (not dispatched, refused, throttled).
* ``not_attributable``: stopped by the infrastructure or a person, not by its agent.
* ``unresolved``: nothing says how it ended.
* ``pending``: still running when last asked about.

A cell may be given another state by a person (:mod:`nimbus.agentjobs.attributions`): its
``attribution`` is then ``manual``. ``reported_state`` always keeps what was found without.

**Scores.** A graded cell scores the share of its task's hidden tests it passed. The
denominator is the most tests any graded cell of the task reported, so a run that crashed
part way is not scored on the tests it reached. Three means, with what each rests on:

* ``submitted_mean``: over graded cells only. How good the work was when there was some.
* ``reliability_adjusted``: over graded cells and, at 0, every cell with no submission. What
  asking the arm got you. Only pending and ungraded cells are left out, and counted.
* ``attributable_adjusted``: the same without the cells that say nothing about the arm
  (``not_run``, ``not_attributable``, ``unresolved``).

**Duplicates.** A task and arm in several benches counts once: in the bench a set says
supersedes the other, else in the one created last. Either way it is listed.

**Pairs** are issue by issue: each task's mean over its trials for one arm less the other's,
with the bootstrap interval the benchmark report uses, resampling tasks. A task whose arms
did not all run one base commit and issue text is left out of the pairs and named.

**Ranking.** An arm is ``ranking_eligible`` only when every job of it that ran reported one
model and one effort, and no cell is pending or ungraded. Merge wins are decisions already
made, and are shown whatever the arm's eligibility.
"""

from __future__ import annotations

import itertools
import statistics
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

from nimbus.agentjobs import attributions
from nimbus.agentjobs.benches import decided_on_replaced, fixture_replacements
from nimbus.agentjobs.benchmark import BOOTSTRAP_RESAMPLES, bootstrap_mean_interval
from nimbus.agentjobs.compare import MIN_SAMPLE
from nimbus.agentjobs.groupings import ISSUE_TYPES, TIERS, ArmMap, task_metadata
from nimbus.agentjobs.store import primary_step

STATES = ("submitted", "failed", "not_run", "not_attributable", "unresolved", "pending")
#: The states that are no submission and count 0 in ``reliability_adjusted``.
NO_SUBMISSION = ("failed", "not_run", "not_attributable", "unresolved")
#: Outcomes under which a job was sent and its agent never started.
NEVER_STARTED = frozenset(
    {"launch_failed", "throttled", "deferred", "not-started", "nothing-to-do"}
)
UNTAGGED = "untagged"
UNMAPPED = "unmapped"
#: The metrics arms are paired on, by the cell field each averages.
PAIR_METRICS = ("reliability_adjusted", "submitted_mean", "full_pass")
SLICES = {"tier": "tier", "repo": "repo", "issue_type": "issue_type"}


# --------------------------------------------------------------------------- #
# Cells
# --------------------------------------------------------------------------- #


def _outcomes(job: Mapping[str, Any] | None) -> list[str]:
    """What Updraft, then its runner, said of the whole job."""
    job = job or {}
    return [o for o in (job.get("updraft_outcome"), job.get("outcome")) if o]


def cell_state(
    trial: Mapping[str, Any], job: Mapping[str, Any] | None, undelivered: str | None
) -> tuple[str, str | None]:
    """One trial's state and why. ``undelivered`` says where a cell with no job stands."""
    if trial["outcome"] == "pending":
        if undelivered in ("running", "just_stored"):
            return "pending", undelivered
        if undelivered in ("no_event", "event_rejected"):
            return "unresolved", undelivered
        return "not_run", undelivered or "no_job_on_record"
    if trial.get("grade_passed") is not None:
        return "submitted", None
    job = job or {}
    outcomes = _outcomes(job)
    if trial.get("excluded_reason") == "not_attributable":
        started = next((o for o in outcomes if o in NEVER_STARTED), None)
        if started:
            return "not_run", started
        return "not_attributable", next(
            (o for o in outcomes if o not in ("succeeded", "failed")), "not_attributable"
        )
    if trial["outcome"] == "excluded":
        return "unresolved", trial.get("excluded_reason") or "unresolved_outcome"
    if trial.get("head_sha") is None and trial.get("pull_request") is None:
        ended = job.get("outcome")
        return "failed", ended if ended and ended != "succeeded" else "no_submission"
    return "submitted", None


def _tests(grade: Mapping[str, Any]) -> int:
    counted = sum(grade.get(key) or 0 for key in ("passed", "failed", "errored"))
    return max(grade.get("total") or 0, counted)


def _score_cells(cells: list[dict[str, Any]]) -> None:
    """Settle which cells are ``graded``, and give each of those its ``score``, against its
    task's fullest test count."""
    most: dict[str, int] = {}
    for cell in cells:
        verdict = cell.pop("verdict")
        cell["graded"] = cell["state"] == "submitted" and verdict is not None
        cell["full_pass"] = bool(verdict) if cell["graded"] else None
        cell["score"] = None
    for cell in cells:
        if cell["graded"]:
            most[cell["task_id"]] = max(most.get(cell["task_id"], 0), _tests(cell["grade"]))
    for cell in cells:
        grade = cell.pop("grade")
        if not cell["graded"]:
            continue
        total = most[cell["task_id"]]
        passed = grade.get("passed") or 0
        cell["tests_passed"], cell["tests_total"] = passed, total
        # A failed grade never reads as a full pass, whatever its counts say.
        cell["score"] = 1.0 if cell["full_pass"] else (min(passed, total) / total if total else 0.0)


def bench_cells(
    report: Mapping[str, Any],
    jobs: Mapping[str, Mapping[str, Any]],
    undelivered: Mapping[tuple[str, str, int], str],
) -> list[dict[str, Any]]:
    """Every cell of one report. ``jobs`` are by stored id."""
    found = []
    for task in report["tasks"]:
        for team, result in task["results"].items():
            for trial in result["trials"]:
                number = trial["trial"]
                job = jobs.get(str(trial.get("id")))
                state, reason = cell_state(
                    trial, job, undelivered.get((task["task_id"], team, number))
                )
                verdict = trial.get("grade_passed")
                by_grade = state == "submitted" and trial["outcome"] == "excluded"
                step = primary_step(job) or {} if job else {}
                found.append(
                    {
                        "benchmark_id": report["benchmark_id"],
                        "task_id": task["task_id"],
                        "team": team,
                        "trial": number,
                        "job": trial.get("id"),
                        "state": state,
                        "reason": reason,
                        "reported_state": state,
                        "reported_reason": reason,
                        "attribution": "grade" if by_grade else "reported",
                        "job_outcomes": _outcomes(job),
                        "verdict": verdict,
                        "pull_request": trial.get("pull_request"),
                        "pull_request_url": ((job or {}).get("pr") or {}).get("url"),
                        "grade": trial.get("hidden_tests") or {},
                        "cost_usd": trial.get("cost_usd"),
                        "duration_ms": trial.get("duration_ms"),
                        "model": step.get("model"),
                        "effort": step.get("effort"),
                    }
                )
    return found


# --------------------------------------------------------------------------- #
# Duplicates
# --------------------------------------------------------------------------- #


def dedupe(
    cells: list[dict[str, Any]],
    order: list[str],
    declared: Iterable[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The cells that count, and what was superseded by what.

    ``order`` is the benches, the oldest first; ``declared`` a set's ``supersedes``. A
    declared replacement holds only for tasks the replacing bench has: one that would leave
    a task with no result is not made, and is listed in ``unused``."""
    tasks_of: dict[str, set[str]] = {}
    for cell in cells:
        tasks_of.setdefault(cell["benchmark_id"], set()).add(cell["task_id"])
    replaced: dict[tuple[str, str], tuple[str, str | None]] = {}
    unused = []
    for entry in declared:
        old, new = entry["benchmark_id"], entry["by"]
        ours, theirs = tasks_of.get(old, set()), tasks_of.get(new, set())
        wanted = set(entry.get("task_ids") or ours & theirs)
        for task in sorted(wanted):
            if task in ours and task in theirs:
                replaced[(old, task)] = (new, entry.get("reason"))
            else:
                unused.append({"benchmark_id": old, "by": new, "task_id": task})
        if not wanted:
            unused.append({"benchmark_id": old, "by": new, "task_id": None})
    kept, dropped = [], []
    for cell in cells:
        by = replaced.get((cell["benchmark_id"], cell["task_id"]))
        if by is None:
            kept.append(cell)
        else:
            dropped.append((cell, by[0], "declared", by[1]))
    # What nobody declared: the same task and arm in two benches, the last created counts.
    rank = {name: index for index, name in enumerate(order)}
    latest: dict[tuple[str, str], str] = {}
    for cell in kept:
        key = (cell["task_id"], cell["arm"])
        if key not in latest or rank[cell["benchmark_id"]] > rank[latest[key]]:
            latest[key] = cell["benchmark_id"]
    counted = []
    for cell in kept:
        winner = latest[(cell["task_id"], cell["arm"])]
        if winner == cell["benchmark_id"]:
            counted.append(cell)
        else:
            dropped.append((cell, winner, "latest_bench", None))
    groups: dict[tuple[Any, ...], dict[str, Any]] = {}
    for cell, by, basis, reason in dropped:
        group = groups.setdefault(
            (cell["benchmark_id"], by, basis),
            {
                "benchmark_id": cell["benchmark_id"],
                "by": by,
                "basis": basis,
                "reason": reason,
                "cells": 0,
                "task_ids": set(),
            },
        )
        group["cells"] += 1
        group["task_ids"].add(cell["task_id"])
    return counted, {
        "superseded_cells": len(dropped),
        "superseded": [
            {**group, "task_ids": sorted(group["task_ids"])} for group in groups.values()
        ],
        "unused": unused,
    }


# --------------------------------------------------------------------------- #
# Summaries
# --------------------------------------------------------------------------- #


def _mean(values: list[float]) -> dict[str, Any]:
    return {"value": statistics.fmean(values) if values else None, "n": len(values)}


def adjusted(cell: Mapping[str, Any]) -> float | None:
    """A cell's score with no submission as 0; ``None`` when it is pending or ungraded."""
    return 0.0 if cell["state"] in NO_SUBMISSION else cell["score"]


def summarize(cells: list[dict[str, Any]]) -> dict[str, Any]:
    """What some cells came to: every cell in ``states``, and what each mean rests on."""
    states = Counter(cell["state"] for cell in cells)
    reasons: dict[str, Counter[str]] = {}
    for cell in cells:
        if cell["state"] != "submitted":
            reasons.setdefault(cell["state"], Counter())[str(cell["reason"])] += 1
    graded = [cell for cell in cells if cell["graded"]]
    full = sum(1 for cell in graded if cell["full_pass"])
    none = sum(states[state] for state in NO_SUBMISSION)
    ran = [cell for cell in cells if cell["job"] is not None]
    costs = [float(cell["cost_usd"]) for cell in ran if cell["cost_usd"] is not None]
    times = [float(cell["duration_ms"]) for cell in ran if cell["duration_ms"] is not None]
    scored = [cell["score"] for cell in graded]
    ungraded = states["submitted"] - len(graded)
    return {
        "tasks": len({cell["task_id"] for cell in cells}),
        "cells": len(cells),
        "states": {state: states[state] for state in STATES},
        "reasons": {state: dict(sorted(found.items())) for state, found in reasons.items()},
        "outcomes": {
            "full_pass": full,
            "partial": len(graded) - full,
            "no_submission": none,
            "ungraded": ungraded,
            "pending": states["pending"],
        },
        "submitted_mean": _mean(scored),
        "reliability_adjusted": {
            **_mean(scored + [0.0] * none),
            "zero_filled": none,
            "left_out": ungraded + states["pending"],
        },
        "attributable_adjusted": {
            **_mean(scored + [0.0] * states["failed"]),
            "zero_filled": states["failed"],
            "left_out": len(cells) - len(graded) - states["failed"],
        },
        "full_pass": {
            "value": full / (len(graded) + none) if graded or none else None,
            "n": len(graded) + none,
            "passes": full,
            "of_submitted": full / len(graded) if graded else None,
        },
        "cost": {
            "mean_usd": statistics.fmean(costs) if costs else None,
            "total_usd": sum(costs) if costs else None,
            "reported": len(costs),
            "jobs": len(ran),
            "coverage": len(costs) / len(ran) if ran else None,
        },
        "duration": {
            "median_ms": statistics.median(times) if times else None,
            "mean_ms": statistics.fmean(times) if times else None,
            "reported": len(times),
            "jobs": len(ran),
        },
    }


def eligibility(cells: list[dict[str, Any]]) -> dict[str, Any]:
    """Whether an arm may be ranked, and each reason it may not."""
    # A job that never got to its agent has no model to report.
    ran = [cell for cell in cells if cell["state"] in ("submitted", "failed")]
    reasons = []
    found: dict[str, list[str]] = {}
    for field in ("model", "effort"):
        found[field] = sorted({str(cell[field]) for cell in ran if cell[field]})
        missing = sum(1 for cell in ran if not cell[field])
        if missing:
            reasons.append({"code": f"{field}_unreported", "cells": missing})
        if len(found[field]) > 1:
            reasons.append({"code": f"{field}_mixed", "cells": len(ran)})
    if not ran:
        reasons.append({"code": "nothing_ran", "cells": len(cells)})
    for code, count in (
        ("ungraded", sum(c["state"] == "submitted" and not c["graded"] for c in cells)),
        ("pending", sum(c["state"] == "pending" for c in cells)),
    ):
        if count:
            reasons.append({"code": code, "cells": count})
    return {
        "ranking_eligible": not reasons,
        "ineligible_reasons": reasons,
        "models": found["model"],
        "efforts": found["effort"],
    }


# --------------------------------------------------------------------------- #
# Pairs
# --------------------------------------------------------------------------- #


def _task_value(cells: list[dict[str, Any]], metric: str) -> float | None:
    """One task's mean over an arm's trials; ``None`` when the metric has none. A pending or
    ungraded trial leaves the task out of the metrics that count every cell."""
    if metric == "submitted_mean":
        return _mean([cell["score"] for cell in cells if cell["graded"]])["value"]
    values = [adjusted(cell) for cell in cells]
    if not values or None in values:
        return None
    if metric == "full_pass":
        return statistics.fmean(float(bool(cell["full_pass"])) for cell in cells)
    return statistics.fmean(value for value in values if value is not None)


def pair(
    a: str,
    b: str,
    by_task: Mapping[str, Mapping[str, list[dict[str, Any]]]],
    comparable: Mapping[str, bool],
    eligible: Mapping[str, bool],
) -> dict[str, Any] | None:
    """``a`` less ``b`` on the tasks both have; ``None`` when they share none."""
    shared = [task for task, arms in by_task.items() if arms.get(a) and arms.get(b)]
    if not shared:
        return None
    used = [task for task in shared if comparable[task]]
    metrics = {}
    for metric in PAIR_METRICS:
        differences = [
            left - right
            for task in used
            if (left := _task_value(by_task[task][a], metric)) is not None
            and (right := _task_value(by_task[task][b], metric)) is not None
        ]
        interval = bootstrap_mean_interval(differences)
        metrics[metric] = {
            "mean_difference": statistics.fmean(differences) if differences else None,
            "interval": list(interval) if interval else None,
            "tasks": len(differences),
            "left_out": len(shared) - len(differences),
            "a_better": sum(d > 0 for d in differences),
            "b_better": sum(d < 0 for d in differences),
            "tied": sum(d == 0 for d in differences),
            "small_sample": len(differences) < MIN_SAMPLE,
        }
    return {
        "a": a,
        "b": b,
        "shared_tasks": len(shared),
        "not_comparable_tasks": len(shared) - len(used),
        "ranking_eligible": eligible[a] and eligible[b],
        "metrics": metrics,
    }


def _pairs(
    cells: list[dict[str, Any]],
    key: str,
    names: list[str],
    comparable: Mapping[str, bool],
    eligible: Mapping[str, bool],
) -> list[dict[str, Any]]:
    by_task: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for cell in cells:
        by_task.setdefault(cell["task_id"], {}).setdefault(cell[key], []).append(cell)
    return [
        found
        for a, b in itertools.combinations(names, 2)
        if (found := pair(a, b, by_task, comparable, eligible)) is not None
    ]


# --------------------------------------------------------------------------- #
# Merge wins
# --------------------------------------------------------------------------- #


def merge_wins(
    decisions: Iterable[Mapping[str, Any]], tasks: Iterable[str], arms: ArmMap
) -> dict[str, Any]:
    """The issue decisions on the compared tasks, as recorded, each counted once."""
    wanted = set(tasks)
    issues = {row["task_id"]: row for row in decisions if row["task_id"] in wanted}
    by_arm: Counter[str] = Counter()
    by_family: Counter[str] = Counter()
    unattributed = []
    merged = [row for row in issues.values() if row["outcome"] == "merged"]
    for row in merged:
        arm, _ = arms.resolve(row["arm"]) if row.get("arm") else (None, UNMAPPED)
        if arm is None:
            unattributed.append({"task_id": row["task_id"], "arm": row.get("arm")})
        else:
            by_arm[arm.id] += 1
            by_family[arm.family] += 1
    return {
        "tasks": len(wanted),
        "merged": len(merged),
        "all_failed": len(issues) - len(merged),
        "undecided": sorted(wanted - set(issues)),
        "by_arm": dict(by_arm),
        "by_family": dict(by_family),
        "unattributed": sorted(unattributed, key=lambda row: row["task_id"]),
        "winners": {
            task: arm.id
            for task, row in issues.items()
            if row.get("arm") and (arm := arms.resolve(row["arm"])[0]) is not None
        },
    }


# --------------------------------------------------------------------------- #
# The whole comparison
# --------------------------------------------------------------------------- #


def _attribute(
    cells: list[dict[str, Any]], given: Mapping[attributions.CellKey, Mapping[str, Any]]
) -> dict[str, Any]:
    """Apply the states people gave, and list every cell that is not what its job reported."""
    by_grade, manual, not_applied = [], [], []
    for cell in cells:
        key = attributions.cell_key(cell)
        record = given.get(key)
        why = attributions.apply(cell, record)
        row = {field: cell[field] for field in ("benchmark_id", "task_id", "arm", "team", "trial")}
        row |= {"job": cell["job"], "job_outcomes": cell["job_outcomes"]}
        if cell["attribution"] == "grade":
            by_grade.append(row)
        if record and (cell["attribution"] == "manual" or why):
            row |= {"from": cell["reported_state"], "to": record["state"]}
            row |= {name: record[name] for name in ("reason", "by", "at")}
            if why:
                not_applied.append({**row, "why": why})
            else:
                manual.append(row)
    return {"by_grade": by_grade, "manual": manual, "not_applied": not_applied}


def _comparable(rans: list[Mapping[str, Any]]) -> bool:
    """Whether a task's cells, from one bench or several, all ran the same thing."""
    return all(ran["status"] == "comparable" for ran in rans) and (
        len({(ran["base_sha"], ran["issue_fingerprint"]) for ran in rans}) == 1
    )


def _slice_order(field: str, keys: Iterable[str]) -> list[str]:
    known = {"tier": TIERS, "issue_type": tuple(ISSUE_TYPES)}.get(field, ())
    keys = set(keys)
    return [key for key in known if key in keys] + sorted(
        keys - set(known), key=lambda key: (key == UNTAGGED, key)
    )


def compare_arms(
    sources: list[Mapping[str, Any]],
    *,
    arms: ArmMap,
    tags: Mapping[str, Mapping[str, Any]],
    decisions: Iterable[Mapping[str, Any]],
    supersedes: Iterable[Mapping[str, Any]] = (),
    given: Mapping[attributions.CellKey, Mapping[str, Any]] | None = None,
    include_cells: bool = False,
) -> dict[str, Any]:
    """Compare every arm over ``sources``, the benches oldest first: each a ``report``, the
    stored ``bench`` or ``None``, its ``jobs`` by id and where its cells with no job stand
    (``undelivered``). ``given`` are the states people gave cells."""
    raw: list[dict[str, Any]] = []
    for source in sources:
        raw += bench_cells(source["report"], source["jobs"], source["undelivered"])
    mapping: dict[str, dict[str, Any]] = {}
    for cell in raw:
        team = cell["team"]
        if team not in mapping:
            arm, how = arms.resolve(team)
            mapping[team] = {
                "arm": arm.id if arm else team,
                "family": arm.family if arm else UNMAPPED,
                "tier": arm.tier if arm else None,
                "mapping": how,
            }
        cell["arm"], cell["family"] = mapping[team]["arm"], mapping[team]["family"]
    order = [source["report"]["benchmark_id"] for source in sources]
    cells, duplicates = dedupe(raw, order, supersedes)
    attribution = _attribute(cells, given or {})
    _score_cells(cells)

    # What each task is, and whether its arms ran the same thing, from the benches it counts in.
    counted_in: dict[str, list[str]] = {}
    for cell in cells:
        benches = counted_in.setdefault(cell["task_id"], [])
        if cell["benchmark_id"] not in benches:
            benches.append(cell["benchmark_id"])
    by_id = {source["report"]["benchmark_id"]: source for source in sources}
    paired_tiers: dict[str, set[str]] = {}
    for cell in cells:
        if tier := mapping[cell["team"]]["tier"]:
            paired_tiers.setdefault(cell["task_id"], set()).add(tier)
    tasks, comparable = [], {}
    for task_id in sorted(counted_in):
        benches = counted_in[task_id]
        rans = [
            task["ran"]
            for name in benches
            for task in by_id[name]["report"]["tasks"]
            if task["task_id"] == task_id
        ]
        comparable[task_id] = _comparable(rans)
        bench = by_id[benches[-1]].get("bench") or {}
        stored = next((t for t in bench.get("tasks") or [] if t["id"] == task_id), None)
        tasks.append(
            {
                "task_id": task_id,
                "benchmark_ids": benches,
                "issue": (stored or {}).get("issue"),
                **task_metadata(
                    tags.get(task_id),
                    repository=bench.get("repository"),
                    task=stored,
                    arm_tiers=paired_tiers.get(task_id, ()),
                ),
                "comparable": comparable[task_id],
            }
        )
    decisions = list(decisions)
    wins = merge_wins(decisions, counted_in, arms)
    replaced = [
        {"benchmark_id": name, **entry}
        for name in order
        for entry in fixture_replacements(by_id[name].get("bench"))
        if name in counted_in.get(entry["task_id"], ())
    ]
    wins["decided_on_replaced_tests"] = decided_on_replaced(
        replaced, [row for row in decisions if row["task_id"] in counted_in]
    )
    winners = wins.pop("winners")
    for task in tasks:
        task["winner"] = winners.get(task["task_id"])

    def grouped(key: str, name: str, some: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [cell for cell in some if cell[key] == name]

    seen = {cell["arm"] for cell in cells}
    arm_ids = [id_ for id_ in arms.arms if id_ in seen]
    arm_ids += sorted(seen - set(arm_ids))
    arm_rows = []
    for id_ in arm_ids:
        mine = grouped("arm", id_, cells)
        known = arms.arms.get(id_)
        arm_rows.append(
            {
                "id": id_,
                "label": known.label if known else id_,
                "family": mine[0]["family"],
                "paired_tier": known.tier if known else None,
                "teams": {
                    team: mapping[team]["mapping"] for team in sorted({c["team"] for c in mine})
                },
                **eligibility(mine),
                **summarize(mine),
                "merge_wins": wins["by_arm"].get(id_, 0),
            }
        )
    families = list(dict.fromkeys(arm["family"] for arm in arm_rows))
    labels = {arm.family: arm.family_label for arm in arms.arms.values()}
    family_rows = []
    for family in families:
        members = [arm for arm in arm_rows if arm["family"] == family]
        family_rows.append(
            {
                "id": family,
                "label": labels.get(family, "Unmapped arms"),
                "arms": [arm["id"] for arm in members],
                # A family mixes models by design: it is as eligible as its arms.
                "ranking_eligible": family != UNMAPPED
                and all(arm["ranking_eligible"] for arm in members),
                **summarize(grouped("family", family, cells)),
                "merge_wins": wins["by_family"].get(family, 0),
            }
        )
    values = {
        field: {task["task_id"]: task[field]["value"] or UNTAGGED for task in tasks}
        for field in SLICES
    }
    slices = {}
    for field in SLICES:
        slices[field] = []
        for key in _slice_order(field, values[field].values()):
            inside = [cell for cell in cells if values[field][cell["task_id"]] == key]
            slices[field].append(
                {
                    "key": key,
                    "label": ISSUE_TYPES.get(key, key) if field == "issue_type" else key,
                    "tasks": len({cell["task_id"] for cell in inside}),
                    "cells": len(inside),
                    "families": {
                        family: {
                            **summarize(mine),
                            "merge_wins": sum(
                                1
                                for task, arm in winners.items()
                                if values[field][task] == key and arms.arms[arm].family == family
                            ),
                        }
                        for family in families
                        if (mine := grouped("family", family, inside))
                    },
                }
            )
    result = {
        "type": "arm_comparison",
        "benchmark_ids": order,
        "totals": {**summarize(cells), "all_cells": len(raw)},
        "duplicates": duplicates,
        "attribution": attribution,
        "fixture_replacements": replaced,
        "arms": arm_rows,
        "families": family_rows,
        "slices": slices,
        "merges": wins,
        "pairs": {
            "arms": _pairs(
                cells,
                "arm",
                arm_ids,
                comparable,
                {arm["id"]: arm["ranking_eligible"] for arm in arm_rows},
            ),
            "families": _pairs(
                cells,
                "family",
                families,
                comparable,
                {row["id"]: row["ranking_eligible"] for row in family_rows},
            ),
            "method": (
                "a minus b, task by task (each task's mean over its trials), with a "
                f"{BOOTSTRAP_RESAMPLES}-resample percentile bootstrap 95% interval over tasks. "
                "Not adjusted for the number of pairs."
            ),
        },
        "tasks": tasks,
    }
    result["warnings"] = _warnings(result, mapping)
    if include_cells:
        result["cells"] = cells
    return result


def _warnings(result: Mapping[str, Any], mapping: Mapping[str, Mapping[str, Any]]) -> list[str]:
    totals, tasks = result["totals"], result["tasks"]
    found = []
    undeclared = [g for g in result["duplicates"]["superseded"] if g["basis"] == "latest_bench"]
    if undeclared:
        found.append(
            f"{sum(g['cells'] for g in undeclared)} duplicate cell(s) were superseded by the "
            "benchmark created last, because no set declares which counts."
        )
    if unused := result["duplicates"]["unused"]:
        found.append(
            f"{len(unused)} declared replacement(s) were not made: the two benchmarks do not "
            "both have the task."
        )
    attribution = result["attribution"]
    if by_grade := attribution["by_grade"]:
        ended = sorted({outcome for row in by_grade for outcome in row["job_outcomes"]})
        found.append(
            f"{len(by_grade)} cell(s) count as submitted on their hidden-test grade, though "
            f"their jobs ended {', '.join(ended)}: the agent's work was already published."
        )
    if manual := attribution["manual"]:
        found.append(f"{len(manual)} cell(s) were reclassified by hand; attribution says why.")
    if stale := attribution["not_applied"]:
        found.append(f"{len(stale)} reclassification(s) on record no longer apply to their cell.")
    if replaced := result["fixture_replacements"]:
        found.append(
            "Hidden tests found at fault were replaced after the jobs ran, for every arm alike, "
            "and only grades under the new ones count: "
            + ", ".join(dict.fromkeys(entry["task_id"] for entry in replaced))
            + "."
        )
    if undone := result["merges"]["decided_on_replaced_tests"]:
        found.append(
            "These merge decisions were made on grades by hidden tests since replaced, and are "
            "counted as recorded: " + ", ".join(undone) + "."
        )
    if unmapped := sorted(team for team, m in mapping.items() if m["mapping"] == UNMAPPED):
        found.append("These teams are in no arm group: " + ", ".join(unmapped) + ".")
    if totals["states"]["pending"] or totals["outcomes"]["ungraded"]:
        found.append(
            f"{totals['states']['pending']} pending and {totals['outcomes']['ungraded']} "
            "ungraded cell(s) are in no mean."
        )
    if apart := [task["task_id"] for task in tasks if not task["comparable"]]:
        found.append(
            f"{len(apart)} task(s) are left out of the pairs, their arms not known to have run "
            "one base commit and issue text: " + ", ".join(apart[:5]) + ("..." if apart[5:] else "")
        )
    for field, name in (("tier", "tier"), ("repo", "repo"), ("issue_type", "issue type")):
        if missing := sum(task[field]["value"] is None for task in tasks):
            found.append(f"{missing} task(s) have no {name} and are shown as untagged.")
    if barred := [arm["label"] for arm in result["arms"] if not arm["ranking_eligible"]]:
        found.append("Not eligible for ranking: " + ", ".join(barred) + ".")
    return found
