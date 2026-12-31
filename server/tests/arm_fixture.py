"""A made-up benchmark with the shape and totals of the one completed on 2026-12-30.

56 issues, three arms and three trials each: 504 cells that count, over 12 v5 benches and 3
v6 reruns that replace 72 of theirs, plus a pilot. The totals are that benchmark's (234 full
passes, 229 partial, 41 with no submission; merge wins 30, 6 and 5, 15 all failed). Which
issue, arm or trial has which result is invented: nothing here is a finding.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from nimbus.agentjobs import merges
from nimbus.agentjobs.benches import BenchStore, cell_key, new_bench
from nimbus.agentjobs.grades import GRADE_PREFIX, bench_key
from nimbus.agentjobs.schemas import JobFinished
from nimbus.agentjobs.store import AgentJobStore
from nimbus.store import ddb_items
from tests.fake_table import FakeTable
from tests.test_agentjobs_benchmark import bench_detail
from tests.test_benches import catalog

REPOS = {
    "audio-enhancer": 19,
    "kids-and-dragons": 13,
    "llm-eval-harness": 13,
    "olivias-garden-foundation": 11,
}
TIERS = ("easy", "medium", "hard")
#: Each tier's teams: Mistral's, Claude's and the constant.
TEAMS = {
    "easy": ("mistral-nano", "claude-haiku", "kiro-ergo"),
    "medium": ("mistral-flash", "claude-sonnet", "kiro-ergo"),
    "hard": ("mistral-flash-max", "claude-opus", "kiro-ergo"),
}
TYPES = ("ui", "algorithm", "backend", "integration")
WINS = {"kiro": 30, "claude": 6, "mistral": 5}
FAMILY = ("mistral", "claude", "kiro")
#: The reruns: a repo, a tier and how many of its issues ran again.
RERUNS = (("audio-enhancer", "easy", 3), ("kids-and-dragons", "medium", 3),
          ("llm-eval-harness", "hard", 2))  # fmt: skip
#: How the 41 cells with no submission ended.
NOTHING = (
    ["timed_out"] * 20
    + ["microvm_gone"] * 6
    + ["throttled"] * 5
    + ["refused"] * 4
    + ["unsent"] * 3
    + ["unknown"] * 3
)
SET_ID = "mistral-5"
PILOT = "mistral5-pilot"
TESTS = 10


def issues() -> list[dict[str, Any]]:
    """The 56 issues, with who won each (``None``: all failed)."""
    winners = [family for family, count in WINS.items() for _ in range(count)]
    found = []
    for repo, count in REPOS.items():
        for index in range(count):
            found.append(
                {
                    "id": f"{repo}-{index + 1}",
                    "repo": repo,
                    "issue": index + 1,
                    "tier": TIERS[index % 3],
                    "issue_type": TYPES[len(found) % 4],
                }
            )
    # Spread the 15 all-failed issues through the list.
    failed = {round(n * 56 / 15) for n in range(15)}
    for index, issue in enumerate(found):
        issue["winner"] = None if index in failed else winners.pop(0)
    return found


def cells(all_issues: list[dict[str, Any]]) -> dict[tuple[str, str, int], str]:
    """Each counted cell's result: ``full``, ``partial``, or one of ``NOTHING``."""
    results: dict[tuple[str, str, int], str] = {}
    nothing, merged = list(NOTHING), 0
    for issue in all_issues:
        teams = list(TEAMS[issue["tier"]])
        if issue["winner"]:
            first = teams[FAMILY.index(issue["winner"])]
            teams = [first, *(t for t in teams if t != first)]
        keys = [(issue["id"], team, trial) for team in teams for trial in (1, 2, 3)]
        if issue["winner"]:
            passes = 6 if merged < 29 else 5
            merged += 1
            results |= {key: "full" if n < passes else "partial" for n, key in enumerate(keys)}
        else:
            # Three of the nine at most, one an arm, while any are left.
            results |= {
                key: nothing.pop() if nothing and n % 3 == 0 else "partial"
                for n, key in enumerate(keys)
            }
    assert not nothing
    return results


def _job(bench: str, key: tuple[str, str, int], result: str, at: datetime) -> dict[str, Any]:
    task, team, trial = key
    kiro = team == "kiro-ergo"
    body: dict[str, Any] = {
        "jobId": f"{bench}-{task}-{team}-{trial}",
        "tags": {"benchmarkId": bench, "taskId": task, "team": team, "trial": trial},
        "createdAt": at.isoformat(),
        "finishedAt": (at + timedelta(minutes=10)).isoformat(),
        "pr": {"number": 100, "headSha": "a" * 40},
        # Kiro's adapter reported no model, effort or cost.
        "steps": [
            {
                "kind": "implement",
                "agent": team,
                "adapter": "kiro" if kiro else "claude",
                **({} if kiro else {"model": f"model-{team}", "effort": "high"}),
            }
        ],
        "telemetry": {"durationMs": 600_000, **({} if kiro else {"costUsd": 0.5})},
    }
    if result not in ("full", "partial"):
        body["pr"] = None
        body["outcome"] = "succeeded" if result == "unknown" else result
        body["updraftOutcome"] = None
    return bench_detail(task, team, run=bench, **body)


class Loader:
    def __init__(self, table: FakeTable) -> None:
        self.table = table
        self.benches, self.jobs = BenchStore(table), AgentJobStore(table)
        self.start = datetime.now(UTC) - timedelta(days=5)

    def bench(self, name: str, tier: str, rows: list[dict[str, Any]], day: int) -> None:
        made = new_bench({"benchmark_id": name, "workflow": "build", "trials": 3}, catalog())
        self.benches.create(
            {
                **made,
                "repository": f"acme/{rows[0]['repo']}",
                "teams": list(TEAMS[tier]),
                "tasks": [{"id": r["id"], "issue": r["issue"], "tags": []} for r in rows],
                "created_at": (self.start + timedelta(days=day)).isoformat(),
            }
        )

    def put(self, bench: str, key: tuple[str, str, int], result: str, day: int) -> None:
        if result == "unsent":
            return
        if result == "refused":
            self.benches.put_cell(bench, cell_key(*key), {"status": 400, "message": "no"})
            return
        at = self.start + timedelta(days=day, hours=1)
        event = JobFinished.model_validate(_job(bench, key, result, at))
        self.jobs.put(event, received_at=at)
        if result not in ("full", "partial"):
            return
        passed = TESTS if result == "full" else 5
        grade = {
            "status": "passed" if result == "full" else "failed",
            "passed": passed,
            "failed": TESTS - passed,
            "total": TESTS,
            "sha": "b" * 40,
            "head_sha": "a" * 40,
            "validation": "v1",
            "graded_at": at.isoformat(),
        }
        self.table.items.append(
            {
                "pk": bench_key(bench, "default"),
                "sk": f"{GRADE_PREFIX}{event.stack}#{event.job_id}",
                "grade": ddb_items.dump_json({"hidden_tests": grade}),
            }
        )


def load(table: FakeTable) -> dict[str, Any]:
    """Put the whole benchmark on ``table``; the canonical set's body and the backfill."""
    rows = issues()
    results = cells(rows)
    loader = Loader(table)
    rerun: dict[str, str] = {}
    supersedes, names, benches_of = [], [], {}
    for repo, tier, count in RERUNS:
        name = f"mistral5-{repo}-{tier}-v6"
        mine = [r for r in rows if (r["repo"], r["tier"]) == (repo, tier)][:count]
        rerun |= {r["id"]: name for r in mine}
        supersedes.append(
            {"benchmark_id": name.replace("-v6", "-v5"), "by": name, "reason": "fixed fixture"}
        )
        loader.bench(name, tier, mine, day=2)
        names.append(name)
    for repo in REPOS:
        for tier in TIERS:
            name = f"mistral5-{repo}-{tier}-v5"
            mine = [r for r in rows if (r["repo"], r["tier"]) == (repo, tier)]
            loader.bench(name, tier, mine, day=1)
            names.append(name)
            benches_of |= {r["id"]: name for r in mine}
    for key, result in results.items():
        if replaced_by := rerun.get(key[0]):
            loader.put(benches_of[key[0]], key, "partial", 1)
            loader.put(replaced_by, key, result, 2)
        else:
            loader.put(benches_of[key[0]], key, result, 1)
    loader.bench(PILOT, "easy", rows[:1], day=0)
    loader.put(PILOT, (rows[0]["id"], "mistral-nano", 1), "full", 0)
    for r in rows:
        ids = [benches_of[r["id"]], *([rerun[r["id"]]] if r["id"] in rerun else [])]
        decision: dict[str, Any] = {"outcome": "all_failed"}
        if r["winner"]:
            arm = TEAMS[r["tier"]][FAMILY.index(r["winner"])]
            decision = {"arm": arm, "pr_number": 100}
        merges.record(
            table,
            "default",
            merges.MergeDecision(task_id=r["id"], benchmark_ids=ids, rationale="x", **decision),
        )
    return {
        "set": {
            "set_id": SET_ID,
            "label": "Mistral 5 (synthetic)",
            "benchmark_ids": sorted(names),
            "supersedes": supersedes,
            "excluded": [{"benchmark_id": PILOT, "reason": "pilot"}],
        },
        "tags": [
            {"task_id": r["id"], "tier": r["tier"], "issue_type": r["issue_type"]} for r in rows
        ],
    }
