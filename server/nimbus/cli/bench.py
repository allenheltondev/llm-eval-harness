"""``nimbus bench``: a paired Updraft benchmark, end to end.

``bench run`` sends one team run per task x trial of a suite file to Updraft's
``POST /api/team-runs`` (with this installation's API key, ``NIMBUS_UPDRAFT_API_KEY``
or the suite's ``updraft.api_key``): one ordinary Updraft job per team (an Updraft pool),
tagged ``{benchmarkId, taskId, team, trial}``. It waits for them to finish by polling the
harness's paired report (``GET /agent-jobs/benchmarks/{benchmark_id}``, where each team is
an arm), and prints it. ``bench report`` and ``bench runs`` read the same routes later.

Updraft starts each (benchmark, task, team, trial) once and answers ``duplicate`` after, so
``--benchmark-id`` resumes a benchmark safely. Every request of a task after the first sends
the commit Updraft answered for it (recorded locally), so all its jobs start from one base.
A refused request is reported and the rest go on. Updraft does not queue a job it has no
room for (``429``, ``throttled``): ``run`` keeps sending those until they start
(:func:`resend_waiting`), so a benchmark may have many more jobs than Updraft runs at once.

The report is read through the same client as every other targeted command:
the signed-in stack, or with ``--local`` (or no login) this machine's own API,
served in-process.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import os
import re
import secrets
import tempfile
import time
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from importlib import resources
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import urlencode

import httpx
import yaml

from nimbus.agentjobs import benches, fixtures, hidden_tests
from nimbus.agentjobs import updraft as contract
from nimbus.agentjobs.benchmark import MAX_ARMS, MAX_CELLS, MAX_TASKS, MAX_TRIALS
from nimbus.cli import remote, render
from nimbus.config import Settings, user_data_dir
from nimbus.errors import AppError

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2

#: A benchmark, task, arm or tag id: what a job's tags carry.
ID = benches.ID
_REPOSITORY = re.compile(r"^[\w.-]{1,100}/[\w.-]{1,100}$")
#: A GitHub login.
_ACTOR = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:\[bot\])?$")

_TOP_KEYS = {
    "updraft",
    "repository",
    "workflow",
    "actor",
    "teams",
    "tasks",
    "timeout_minutes",
    "trials",
    "grading",
}
_REQUIRED = ("updraft", "repository", "workflow", "actor", "teams", "tasks")
_UPDRAFT_KEYS = {"url", "api_key"}
_TASK_KEYS = {
    "id",
    "issue",
    "tags",
    "base",
    "reference",
    "faults",
    "hidden_tests",
    "fixture_source",
}
#: What Updraft and the stack are told of a task. Its hidden tests, reference and faults
#: never leave this machine's grading.
_DISPATCHED_TASK_KEYS = ("id", "issue", "tags")
_GRADING_KEYS = {"remote", "image", "runtime", "network", "timeout_seconds"}
RUNTIMES = ("docker", "podman")
#: The hidden tests' time limit, per run, when the file names none.
DEFAULT_GRADING_TIMEOUT_SECONDS = 600.0
MAX_FAULTS = 20

DEFAULT_TIMEOUT_MINUTES = 180
#: How many dispatch requests are in flight at once.
DISPATCH_CONCURRENCY = 4
#: A throttled (429), failed (5xx) or unreachable request, or the teams of one that
#: Updraft throttled, is sent again this many times -- safe, because Updraft starts each
#: cell once -- after these pauses.
DISPATCH_RETRY_SECONDS = (2.0, 5.0)
#: Jobs Updraft has no room for are sent again this often until they start.
CAPACITY_POLL_SECONDS = 60.0
#: How long they are, with no job starting, before the command gives up on the rest: longer
#: than one Updraft job may run (3 hours), so a slot had time to come free.
CAPACITY_WAIT_MINUTES = 240.0
CAPACITY_WAIT_HELP = (
    "keep sending the jobs Updraft has no room for until they start, giving up when none has "
    f"started for N minutes (default {CAPACITY_WAIT_MINUTES:g}; 0: do not wait)"
)
#: The report is polled at this interval, growing by half each time up to the cap.
POLL_INITIAL_SECONDS = 15.0
POLL_MAX_SECONDS = 120.0
#: The longest window the report routes read.
MAX_WINDOW_DAYS = 366

STARTER_BENCH = "bench-starter.yaml"


class BenchSuiteError(Exception):
    """A suite file that cannot be run, with every problem found in it."""


@dataclass
class Suite:
    #: Updraft's base URL (``https://updraft.<domain>``); :func:`updraft_url` adds a route.
    url: str
    repository: str
    workflow: str
    #: The GitHub login the runs are dispatched as: one of the workflow's ``actors``.
    actor: str
    #: The Updraft teams (pools) compared: each is an arm of the report.
    teams: list[str]
    tasks: list[dict[str, Any]]
    timeout_minutes: float = DEFAULT_TIMEOUT_MINUTES
    #: How many times every task x team is dispatched.
    trials: int = 1
    #: This installation's Updraft API key: ``NIMBUS_UPDRAFT_API_KEY``, else the file's
    #: ``updraft.api_key``. Never printed (not in ``repr`` either).
    api_key: str | None = field(default=None, repr=False)
    #: Where and how hidden tests run (``grading:``): ``remote``, ``image``, ``runtime``,
    #: ``network`` and ``timeout_seconds``, each when the file gives it.
    grading: dict[str, Any] = field(default_factory=dict)


@dataclass
class Cell:
    """One task x team x trial, and what Updraft said to dispatching it."""

    task_id: str
    team: str
    trial: int
    status: int | None = None
    disposition: str | None = None
    job_id: str | None = None
    message: str | None = None
    base_sha: str | None = None
    #: An attempt at its request went unanswered: Updraft may have taken it.
    unheard: bool = False

    @property
    def waits(self) -> bool:
        """Updraft had no room for it (or was starting it): it starts by being sent again."""
        return contract.waits({"status": self.status, "disposition": self.disposition})

    @property
    def dispatched(self) -> bool:
        return self.status is not None and 200 <= self.status < 300

    def as_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "team": self.team,
            "trial": self.trial,
            "status": self.status,
            "disposition": self.disposition,
            "job_id": self.job_id,
            "message": self.message,
            "base_sha": self.base_sha,
        }


# --------------------------------------------------------------------------- #
# The suite file
# --------------------------------------------------------------------------- #


def _positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _unknown(keys: Any, allowed: set[str], where: str, problems: list[str]) -> None:
    for key in sorted(set(keys) - allowed, key=str):
        problems.append(f"{where}unknown key {key!r} (expected: {', '.join(sorted(allowed))})")


def _updraft(spec: dict[str, Any], problems: list[str]) -> tuple[str, str | None]:
    updraft = spec["updraft"]
    if not isinstance(updraft, dict):
        problems.append("updraft: expected a mapping of url (and api_key)")
        return "", None
    _unknown(updraft, _UPDRAFT_KEYS, "updraft: ", problems)
    url, api_key = updraft.get("url"), updraft.get("api_key")
    try:
        if not isinstance(url, str):
            raise ValueError("expected Updraft's https:// URL")
        contract.checked_base_url(url)
    except ValueError as exc:
        problems.append(f"updraft.url: {exc}, e.g. https://updraft.example.com")
    # Never echoed: it is a secret, whatever is wrong with it.
    if api_key is not None and not contract.key_ok(api_key):
        problems.append("updraft.api_key: expected one Updraft API key (no spaces)")
    return url if isinstance(url, str) else "", api_key


def _teams(raw: Any, problems: list[str]) -> list[str]:
    if not isinstance(raw, list) or not raw:
        problems.append("teams: expected a list of Updraft team (pool) names")
        return []
    teams: list[str] = []
    for index, name in enumerate(raw):
        if not (isinstance(name, str) and ID.match(name)):
            problems.append(f"teams[{index}]: a team is 1-64 letters, digits, '_', '.', '-'")
        elif name in teams:
            problems.append(f"teams[{index}]: duplicate team {name!r}")
        else:
            teams.append(name)
    return teams


def _tasks(raw: Any, problems: list[str]) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        problems.append("tasks: expected a list of { id, issue }")
        return []
    tasks: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, task in enumerate(raw):
        where = f"tasks[{index}]"
        if not isinstance(task, dict):
            problems.append(f"{where}: expected {{ id, issue }}")
            continue
        _unknown(task, _TASK_KEYS, f"{where}: ", problems)
        task_id = task.get("id")
        if not (isinstance(task_id, str) and ID.match(task_id)):
            problems.append(f"{where}.id: a task id is 1-64 letters, digits, '_', '.', '-'")
        elif task_id in seen:
            problems.append(f"{where}.id: duplicate task id {task_id!r}")
        else:
            seen.add(task_id)
        if not _positive_int(task.get("issue")):
            problems.append(f"{where}.issue: expected an issue number")
        tags = task.get("tags", [])
        if (
            not isinstance(tags, list)
            or len(tags) > benches.MAX_TASK_TAGS
            or len(set(map(str, tags))) != len(tags)
            or not all(isinstance(tag, str) and ID.match(tag) for tag in tags)
        ):
            problems.append(
                f"{where}.tags: expected a list of at most {benches.MAX_TASK_TAGS} distinct "
                "tags, each 1-64 letters, digits, '_', '.', '-'"
            )
            tags = []
        tasks.append(
            {
                "id": task_id,
                "issue": task.get("issue"),
                "tags": list(tags),
                **_task_grading(task, where, problems),
            }
        )
    return tasks


def _commit_or_ref(value: Any) -> bool:
    return isinstance(value, str) and bool(
        hidden_tests.SHA.match(value) or hidden_tests.ref_ok(value)
    )


def _task_grading(task: dict[str, Any], where: str, problems: list[str]) -> dict[str, Any]:
    """A task's ``base``, and its ``hidden_tests`` with the ``reference`` and ``faults``
    they are validated against: each only when the task names it."""
    found: dict[str, Any] = {}
    base = task.get("base")
    if base is not None:
        if isinstance(base, str) and hidden_tests.SHA.match(base):
            found["base"] = base
        else:
            problems.append(f"{where}.base: expected the full commit SHA every team starts from")
    hidden = task.get("hidden_tests")
    sourced = task.get("fixture_source") is not None
    if sourced:
        source, issues = fixtures.source_problems(task["fixture_source"], f"{where}.fixture_source")
        problems.extend(issues + fixtures.source_conflicts(task, where))
        found["fixture_source"] = source
    if hidden is not None:
        issues = hidden_tests.spec_problems(hidden, f"{where}.hidden_tests", sourced=sourced)
        problems.extend(issues)
        if not issues:
            found["hidden_tests"] = hidden_tests.normalized(hidden)
        if base is None:
            problems.append(
                f"{where}.base: a task with hidden_tests names the commit they were validated on"
            )
    for key in ("reference", "faults", "fixture_source"):
        if task.get(key) is not None and hidden is None:
            problems.append(f"{where}.{key}: only a task with hidden_tests has one")
    reference = task.get("reference")
    if reference is not None:
        if _commit_or_ref(reference):
            found["reference"] = reference
        else:
            problems.append(
                f"{where}.reference: expected a commit SHA or a full ref outside refs/heads, "
                "refs/tags and refs/pull holding a known-good solution"
            )
    faults = task.get("faults")
    if faults is not None:
        if (
            isinstance(faults, list)
            and 1 <= len(faults) <= MAX_FAULTS
            and all(_commit_or_ref(fault) for fault in faults)
            and len(set(faults)) == len(faults)
        ):
            found["faults"] = list(faults)
        else:
            problems.append(
                f"{where}.faults: expected 1-{MAX_FAULTS} distinct commit SHAs or full refs, "
                "each a deliberately broken solution the hidden tests must fail"
            )
    return found


def _grading(raw: Any, problems: list[str]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        problems.append("grading: expected a mapping of remote, image, runtime, network")
        return {}
    _unknown(raw, _GRADING_KEYS, "grading: ", problems)
    found: dict[str, Any] = {}
    for key in ("remote", "image", "network"):
        value = raw.get(key)
        if value is None:
            continue
        if (
            isinstance(value, str)
            and 1 <= len(value) <= 500
            and not value.startswith("-")
            and not re.search(r"[\x00-\x20\x7f]", value)
        ):
            found[key] = value
        else:
            problems.append(f"grading.{key}: expected one word (no spaces, not an option)")
    runtime = raw.get("runtime")
    if runtime is not None:
        if runtime in RUNTIMES:
            found["runtime"] = runtime
        else:
            problems.append(f"grading.runtime: expected one of {', '.join(RUNTIMES)}")
    timeout = raw.get("timeout_seconds")
    if timeout is not None:
        if isinstance(timeout, bool) or not isinstance(timeout, int | float) or timeout <= 0:
            problems.append("grading.timeout_seconds: expected a positive number")
        else:
            found["timeout_seconds"] = float(timeout)
    return found


def parse_suite(spec: Any) -> Suite:
    """Validate a parsed suite file, collecting every problem before giving up."""
    if not isinstance(spec, dict):
        raise BenchSuiteError("expected a mapping at the top level")
    problems: list[str] = []
    _unknown(spec, _TOP_KEYS, "", problems)
    for key in _REQUIRED:
        if key not in spec:
            problems.append(f"missing {key!r}")

    url, api_key = _updraft(spec, problems) if "updraft" in spec else ("", None)
    repository, workflow = spec.get("repository"), spec.get("workflow")
    if "repository" in spec and not (isinstance(repository, str) and _REPOSITORY.match(repository)):
        problems.append("repository: expected owner/name")
    if "workflow" in spec and not (isinstance(workflow, str) and 1 <= len(workflow) <= 160):
        problems.append("workflow: expected a published workflow id")
    actor = spec.get("actor")
    if "actor" in spec and not (isinstance(actor, str) and _ACTOR.match(actor)):
        problems.append("actor: expected the GitHub login the workflow's runs are dispatched as")
    timeout = spec.get("timeout_minutes", DEFAULT_TIMEOUT_MINUTES)
    if isinstance(timeout, bool) or not isinstance(timeout, int | float) or timeout <= 0:
        problems.append("timeout_minutes: expected a positive number")
    trials = spec.get("trials", 1)
    if not _positive_int(trials) or trials > MAX_TRIALS:
        problems.append(f"trials: expected an integer from 1 to {MAX_TRIALS}")
        trials = 1
    teams = _teams(spec["teams"], problems) if "teams" in spec else []
    tasks = _tasks(spec["tasks"], problems) if "tasks" in spec else []
    grading = _grading(spec["grading"], problems) if "grading" in spec else {}

    if len(teams) > MAX_ARMS:
        problems.append(f"teams: at most {MAX_ARMS} (one report covers no more), got {len(teams)}")
    if len(tasks) > MAX_TASKS:
        problems.append(f"tasks: at most {MAX_TASKS} (one report covers no more), got {len(tasks)}")
    if len(teams) * len(tasks) * trials > MAX_CELLS:
        problems.append(
            f"trials: {len(tasks)} task(s) x {len(teams)} team(s) x {trials} trial(s) is "
            f"{len(teams) * len(tasks) * trials} jobs; one benchmark holds at most {MAX_CELLS}"
        )

    if problems:
        raise BenchSuiteError("; ".join(problems))
    return Suite(
        url=url,
        repository=repository,
        workflow=workflow,
        actor=actor,
        teams=teams,
        tasks=tasks,
        timeout_minutes=float(timeout),
        trials=trials,
        api_key=api_key,
        grading=grading,
    )


def load_suite(path: Path) -> Suite:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BenchSuiteError(exc.strerror or str(exc)) from None
    try:
        spec = yaml.safe_load(text)
    except yaml.YAMLError:
        raise BenchSuiteError("not valid YAML or JSON") from None
    return parse_suite(spec)


def new_benchmark_id() -> str:
    """``bench-20261217T153000Z-1a2b3c``: sortable, and a valid tag id."""
    return f"bench-{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"


def as_bench(suite: Suite, benchmark_id: str) -> dict[str, Any]:
    """The suite in a stored bench's shape, as the server's dispatch and preflight read it."""
    return {
        "benchmark_id": benchmark_id,
        "repository": suite.repository,
        "workflow": suite.workflow,
        "actor": suite.actor,
        "trials": suite.trials,
        "teams": list(suite.teams),
        "tasks": [{key: task[key] for key in _DISPATCHED_TASK_KEYS} for task in suite.tasks],
    }


# --------------------------------------------------------------------------- #
# Dispatch
# --------------------------------------------------------------------------- #


def updraft_url(suite: Suite, path: str) -> str:
    """``path`` (one of :mod:`nimbus.agentjobs.updraft`'s routes) on the suite's Updraft."""
    return contract.base_url(suite.url) + path


def updraft_headers(suite: Suite, payload: bytes | None) -> dict[str, str]:
    """The headers of one call to Updraft: its API key, the only way in."""
    if not suite.api_key:
        raise AppError(
            "not connected to Updraft: no API key (set NIMBUS_UPDRAFT_API_KEY with "
            "NIMBUS_UPDRAFT_URL naming the suite's updraft.url, or the suite's updraft.api_key)"
        )
    return contract.headers(suite.api_key, json_body=payload is not None)


async def _post_runs(
    http: httpx.AsyncClient, suite: Suite, body: Mapping[str, Any]
) -> dict[str, Any]:
    """One ``POST /api/team-runs``; a throttled, failed or unanswered request is sent
    again. The answer, with each team's ``runs`` entry; a key problem is said as such."""
    payload = json.dumps(body).encode()
    url = updraft_url(suite, contract.RUNS_PATH)
    result: dict[str, Any] = {}
    unheard = False
    for attempt in range(len(DISPATCH_RETRY_SECONDS) + 1):
        headers = updraft_headers(suite, payload)
        try:
            response = await http.post(url, content=payload, headers=headers)
        except httpx.HTTPError as exc:
            result = {"status": None, "disposition": "unreachable", "message": str(exc)}
            unheard = True
        else:
            try:
                answer = response.json()
            except ValueError:
                answer = {}
            answer = answer if isinstance(answer, dict) else {}
            result = {
                "status": response.status_code,
                "disposition": answer.get("disposition") or answer.get("message"),
                "message": answer.get("message") or answer.get("reason"),
                "team": answer.get("team"),
                "base_sha": answer.get("baseSha"),
                "runs": {
                    run.get("team"): run
                    for run in answer.get("runs") or []
                    if isinstance(run, dict)
                },
            }
            problem = contract.auth_error(response.status_code, contract.RUNS_PATH, answer)
            if problem is not None:
                # The key's problem, said as such: not the request's.
                result["disposition"], result["message"] = problem.code, problem.message
            unheard = unheard or response.status_code >= 500
            if response.status_code != 429 and response.status_code < 500:
                break
        if attempt < len(DISPATCH_RETRY_SECONDS):
            await asyncio.sleep(DISPATCH_RETRY_SECONDS[attempt])
    # An attempt that went unanswered may have been taken, whatever the last one said.
    return {**result, "unheard": True} if unheard and result.get("status") != 200 else result


async def _send(
    http: httpx.AsyncClient, suite: Suite, body: dict[str, Any], *, resend: bool = True
) -> dict[str, Any]:
    """One team run. A team Updraft cannot run refuses the whole request, so it is taken
    out (``rejected``, with its own answer) and the others are sent again under the same
    run key."""
    teams = list(body["teams"])
    rejected: dict[str, dict[str, Any]] = {}
    unheard = False
    while True:
        result = await _send_teams(http, suite, {**body, "teams": teams}, resend)
        unheard = unheard or bool(result.get("unheard"))
        team = benches.rejected_team(result, teams)
        if team is None:
            break
        rejected[team] = result
        teams = [t for t in teams if t != team]
        if not teams:
            break
    if unheard and result.get("status") != 200:
        result = {**result, "unheard": True}
    return {**result, "rejected": rejected} if rejected else result


async def _send_teams(
    http: httpx.AsyncClient, suite: Suite, body: dict[str, Any], resend: bool
) -> dict[str, Any]:
    """One team run; the teams Updraft throttled (429) are sent again, alone, on the same
    base, while retries allow -- unless the caller does (``resend=False``)."""
    result = await _post_runs(http, suite, body)
    if result.get("status") != 200 or not resend:
        return result
    base = result.get("base_sha") or body.get("baseSha")
    for pause in DISPATCH_RETRY_SECONDS:
        throttled = [t for t, run in result["runs"].items() if run.get("status") == 429]
        if not throttled:
            break
        await asyncio.sleep(pause)
        again = await _post_runs(
            http, suite, {**body, "teams": throttled, **({"baseSha": base} if base else {})}
        )
        if again.get("status") != 200:
            break
        result["runs"].update({t: r for t, r in again["runs"].items() if t in result["runs"]})
    return result


def _cell_line(cell: Cell) -> str:
    where = f"{cell.task_id} x {cell.team} #{cell.trial}"
    if cell.dispatched:
        return f"| {where}: {cell.disposition or 'dispatched'} {cell.job_id or ''}".rstrip()
    status = "" if cell.status is None else f"{cell.status} "
    detail = f" ({cell.message})" if cell.message and cell.message != cell.disposition else ""
    return f"| {where}: FAILED {status}{cell.disposition or 'error'}{detail}"


def _fill(cell: Cell, answer: Mapping[str, Any], *, kept: bool = False) -> None:
    """What Updraft said about ``cell`` in the answer to its request; ``kept`` when its run
    keeps the config it was first sent on."""
    refused = (answer.get("rejected") or {}).get(cell.team)
    if refused is not None:
        cell.status, cell.disposition = refused.get("status"), refused.get("disposition")
        # Accepted for the others: the run is pinned, for this team too.
        cell.base_sha = answer.get("base_sha")
        cell.unheard = not cell.base_sha and bool(answer.get("unheard"))
        said = refused.get("message")
        cell.message = benches.refusal_message(
            said if said != cell.disposition else None, started=kept or bool(cell.base_sha)
        )
        return
    if answer.get("status") != 200:
        cell.status, cell.disposition = answer.get("status"), answer.get("disposition")
        cell.unheard = bool(answer.get("unheard"))
        message = answer.get("message")
        notes = [message] if message and message != cell.disposition else []
        notes += [f"team {answer['team']}"] if answer.get("team") else []
        cell.message = "; ".join(notes) or None
        return
    run = answer["runs"].get(cell.team) or {}
    cell.status = run.get("status")
    cell.disposition = run.get("disposition") or ("not_answered" if not run else None)
    cell.job_id = run.get("jobId")
    cell.message = run.get("reason")
    cell.base_sha = answer.get("base_sha")


#: The disposition of a cell not sent because its task waits for an unanswered trial.
HELD = "held"


async def _send_run(
    http: httpx.AsyncClient,
    suite: Suite,
    bench: Mapping[str, Any],
    task: Mapping[str, Any],
    trial: int,
    teams: list[str],
    base: str | None,
    config_version: int | None,
    *,
    resend: bool,
) -> tuple[dict[str, Any], bool]:
    """Send one task and trial's run for ``teams``, on record (see :func:`dispatch`) from
    before its first request. The answer, and whether the run keeps the config it named."""
    benchmark_id = bench["benchmark_id"]
    recorded = load_manifest(benchmark_id) or {}
    run = (recorded.get("runs") or {}).get(_run_id(task["id"], trial)) or {}
    fresh = (task["id"], trial) not in recorded_runs(recorded)
    if fresh:
        run = {"state": benches.ATTEMPTED, "config_version": config_version}
        save_run(benchmark_id, task["id"], trial, run)
    version = run.get("config_version")
    body = benches.dispatch_body(bench, task, teams, trial, base, version)
    answer = await _send(http, suite, body, resend=resend)
    free = fresh and benches.nothing_started(answer)
    if run and answer.get("status") == 200:
        # A later answer of the run (its waiting jobs sent again) names the same base.
        accepted = {"state": benches.STARTED, "base_sha": answer.get("base_sha")}
        save_run(benchmark_id, task["id"], trial, {**run, **accepted})
    elif free:
        save_run(benchmark_id, task["id"], trial, None)
    return answer, version is not None and not free


async def dispatch(
    suite: Suite,
    benchmark_id: str,
    err: TextIO,
    bases: Mapping[str, str] | None = None,
    unanswered: Mapping[str, int] | None = None,
    config_version: int | None = None,
    *,
    resend_later: bool = False,
) -> list[Cell]:
    """One request per task x trial with every team; a refused request does not stop the
    rest. A task's requests go in turn, each on the base the first answer named (or
    ``bases``, from an earlier invocation); tasks go a few at a time.

    While a task's base is unknown, a request with no answer may have pinned its trial to a
    commit not heard yet, so the task's later trials are held (``held``) rather than sent on
    a commit the branch moved to. The next invocation replays that trial first
    (``unanswered``, from the record), with no base, so its answer names the pin.

    Each run is on record (``runs`` in the manifest) before its first request, with the
    config version it names -- ``config_version``, the one the preflight checked -- which
    every later request of it names too. Only a plain refusal of that first request removes
    it, so one lost with this process still counts as possibly started.

    ``resend_later``: the caller goes on with :func:`resend_waiting`, so a job Updraft has
    no room for is neither retried nor reported here. Every request is still sent once: the
    first one of a task and trial pins its commit and config, whether or not a job starts."""
    runs: dict[str, dict[str, Any]] = (load_manifest(benchmark_id) or {}).get("runs") or {}
    bench = as_bench(suite, benchmark_id)
    gate = asyncio.Semaphore(DISPATCH_CONCURRENCY)
    cells: list[Cell] = []

    async def one_task(http: httpx.AsyncClient, task: dict[str, Any]) -> None:
        trials = list(range(1, suite.trials + 1))
        mine = {trial: runs.get(_run_id(task["id"], trial)) or {} for trial in trials}
        base = (bases or {}).get(task["id"]) or next(
            (run["base_sha"] for run in mine.values() if run.get("base_sha")), None
        )
        first = (unanswered or {}).get(task["id"]) or next(
            (trial for trial, run in mine.items() if run.get("state") == benches.ATTEMPTED), None
        )
        first = None if base else first
        if first in trials:
            trials = [first] + [t for t in trials if t != first]
        waiting_on: int | None = None
        async with gate:
            for trial in trials:
                if waiting_on is not None:
                    for team in suite.teams:
                        cell = Cell(task["id"], team, trial, disposition=HELD)
                        cell.message = f"waiting for trial {waiting_on}'s base"
                        cells.append(cell)
                        _write(err, _cell_line(cell) + "\n")
                    continue
                answer, kept = await _send_run(
                    http,
                    suite,
                    bench,
                    task,
                    trial,
                    suite.teams,
                    base,
                    config_version,
                    resend=not resend_later,
                )
                # The recorded unanswered trial stays unresolved until an answer names its
                # base: a refused replay (a 429 included) says nothing of the first request.
                if base is None and (benches.maybe_pinned(answer) or trial == first):
                    waiting_on = None if answer.get("base_sha") else trial
                base = base or answer.get("base_sha")
                for team in suite.teams:
                    cell = Cell(task["id"], team, trial)
                    _fill(cell, answer, kept=kept)
                    cells.append(cell)
                    if not (resend_later and cell.waits):
                        _write(err, _cell_line(cell) + "\n")

    async with remote.http_client() as http:
        await asyncio.gather(*(one_task(http, task) for task in suite.tasks))
    order = {
        benches.cell_key(t["id"], team, trial): n
        for n, (t, team, trial) in enumerate(benches.cells(bench))
    }
    return sorted(cells, key=lambda c: order[benches.cell_key(c.task_id, c.team, c.trial)])


def capacity_wait_minutes(text: str) -> float:
    """``--capacity-wait-minutes``' value."""
    try:
        minutes = float(text)
    except ValueError:
        minutes = math.nan
    if not (math.isfinite(minutes) and minutes >= 0):
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of minutes, 0 or more")
    return minutes


def waiting_line(jobs: int, reason: str | None, started: int) -> str:
    return f"| {started} job(s) started, {jobs} waiting: {contract.throttle_words(reason)}\n"


async def resend_waiting(
    suite: Suite,
    benchmark_id: str,
    cells: list[Cell],
    err: TextIO,
    bases: Mapping[str, str],
    wait_seconds: float,
    record: Callable[[], None],
    config_version: int | None = None,
) -> None:
    """Send the jobs Updraft had no room for again, a round at a time, until each has
    started or been refused, or none has started for ``wait_seconds``. ``cells`` are updated
    in place, and ``record`` is called after a round that changed one, so an interrupted
    command resumes from there.

    Updraft keeps nothing of a throttled job, so asking again is the only way it starts, and
    starts each cell once however often it is asked. A round goes through the waiting cells
    in order and ends at the first answer that says there is no room for any team, so while
    Updraft is full a round is one request. A team whose own agents are full is left out of
    the rest of the round, and the others go on."""
    bench = as_bench(suite, benchmark_id)
    tasks = {task["id"]: task for task in suite.tasks}
    known = dict(bases)
    for cell in cells:
        if cell.base_sha:
            known.setdefault(cell.task_id, cell.base_sha)
    reason = next((c.message for c in cells if c.waits), None)
    said = None
    last_start = time.monotonic()
    async with remote.http_client() as http:
        while waiting := [cell for cell in cells if cell.waits]:
            started = sum(1 for cell in cells if cell.dispatched)
            line = waiting_line(len(waiting), reason, started)
            if line != said:
                _write(err, line)
                said = line
            if time.monotonic() - last_start >= wait_seconds:
                _write(
                    err,
                    f"| gave up on {len(waiting)} job(s): none started for "
                    f"{wait_seconds / 60:g} minutes\n",
                )
                return
            await asyncio.sleep(CAPACITY_POLL_SECONDS)
            changed = await _resend_round(
                http, suite, bench, tasks, waiting, known, err, config_version
            )
            reason = next((c.message for c in cells if c.waits and c.message), reason)
            if any(cell.dispatched for cell in waiting):
                last_start = time.monotonic()
            if changed:
                record()


async def _resend_round(
    http: httpx.AsyncClient,
    suite: Suite,
    bench: Mapping[str, Any],
    tasks: Mapping[str, dict[str, Any]],
    waiting: list[Cell],
    known: dict[str, str],
    err: TextIO,
    config_version: int | None,
) -> bool:
    """One round of :func:`resend_waiting`; whether any cell stopped waiting."""
    requests: dict[tuple[str, int], list[Cell]] = {}
    for cell in waiting:
        requests.setdefault((cell.task_id, cell.trial), []).append(cell)
    busy: set[str] = set()
    #: Tasks with no known base and a request that may have pinned one unheard.
    unheard: dict[str, int] = {}
    changed = False
    for (task_id, trial), asked in requests.items():
        base = known.get(task_id)
        if base is None and task_id in unheard:
            for cell in asked:
                cell.status, cell.disposition = None, HELD
                cell.message = f"waiting for trial {unheard[task_id]}'s base"
                _write(err, _cell_line(cell) + "\n")
            changed = True
            continue
        asked = [cell for cell in asked if cell.team not in busy]
        if not asked:
            continue
        teams = [cell.team for cell in asked]
        answer, kept = await _send_run(
            http, suite, bench, tasks[task_id], trial, teams, base, config_version, resend=False
        )
        status = answer.get("status")
        if base is not None and (status is None or status >= 500):
            # An outage, not an answer about the jobs. They still wait: with the base known,
            # sending them again is safe even if this request was taken.
            return changed
        if answer.get("base_sha"):
            known.setdefault(task_id, answer["base_sha"])
        elif base is None and benches.maybe_pinned(answer):
            unheard[task_id] = trial
        full = status == 429
        for cell in asked:
            _fill(cell, answer, kept=kept)
            if not cell.waits:
                changed = True
                _write(err, _cell_line(cell) + "\n")
            elif cell.status == 429:
                if cell.message == contract.TEAM_REASON:
                    busy.add(cell.team)
                else:
                    full = True
        if full:
            break
    return changed


# --------------------------------------------------------------------------- #
# The report
# --------------------------------------------------------------------------- #


def _local_app() -> Any:
    """This machine's API, served in-process (tests replace this)."""
    from nimbus.main import create_app

    return create_app()


@contextlib.asynccontextmanager
async def report_api(args: argparse.Namespace, err: TextIO) -> AsyncIterator[remote.RemoteApi]:
    """The signed-in stack's API, or this machine's, behind the same client."""
    target: remote.Login | None = getattr(args, "target", None)
    if target is not None:
        who = f" as {target.email}" if target.email else ""
        _write(err, f"| on {target.url}{who}\n")
        async with remote.http_client() as http:
            yield remote.RemoteApi(http, target)
        return
    transport = httpx.ASGITransport(app=_local_app())
    async with httpx.AsyncClient(transport=transport) as http:
        yield remote.RemoteApi(http, remote.Login(url="http://localhost"))


async def fetch_report(
    api: remote.RemoteApi,
    benchmark_id: str,
    *,
    stack: str | None = None,
    since: str | None = None,
    teams: list[str] | None = None,
    tasks: list[str] | None = None,
    trials: int | None = None,
) -> dict[str, Any]:
    """``GET /agent-jobs/benchmarks/{benchmark_id}``.

    ``arm`` (a team) and ``task`` repeat once per dispatched team and task, and ``trials``
    says how many of each: they are what makes a cell with no finished job yet show as
    ``pending`` rather than not at all. ``since`` bounds the window the server reads
    (default: 30 days).
    """
    query = [("since", since), ("stack", stack)]
    query += [("trials", str(trials))] if trials else []
    query += [("arm", team) for team in teams or []]
    query += [("task", task) for task in tasks or []]
    given = urlencode([(key, value) for key, value in query if value is not None])
    path = f"/agent-jobs/benchmarks/{benchmark_id}"
    return await api.get(f"{path}?{given}" if given else path)


#: Jobs finish after they are dispatched; this much slack covers clock skew.
SINCE_SLACK = timedelta(minutes=10)
_ID_TIME = re.compile(r"^bench-(\d{8}T\d{6}Z)-")


def benchmark_since(benchmark_id: str, now: datetime) -> str | None:
    """The report window's start for a benchmark: when it was first dispatched.

    A generated id carries its creation time, so a resumed benchmark still reads the jobs
    its first dispatch started. Any other id leaves the server's default window.
    """
    match = _ID_TIME.match(benchmark_id)
    if match:
        started = datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        if timedelta(0) <= now - started <= timedelta(days=MAX_WINDOW_DAYS):
            return (started - SINCE_SLACK).isoformat()
    return None


# --------------------------------------------------------------------------- #
# The local record of what `bench run` dispatched
# --------------------------------------------------------------------------- #

#: Under the user data directory, beside the history: one file per benchmark id.
MANIFEST_DIR_NAME = "benchmarks"


def manifest_path(benchmark_id: str) -> Path:
    return user_data_dir() / MANIFEST_DIR_NAME / f"{benchmark_id}.json"


def load_manifest(benchmark_id: str) -> dict[str, Any] | None:
    """What ``bench run`` dispatched for this id, or ``None`` (not from here, or unreadable)."""
    try:
        data = json.loads(manifest_path(benchmark_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if not isinstance(data.get("teams"), list) or not isinstance(data.get("tasks"), list):
        return None
    return data


def check_identity(suite: Suite, benchmark_id: str) -> None:
    """Refuse a resumed benchmark that would mean something else under the same tags.

    The repository, workflow and number of trials are fixed, and a task already dispatched
    keeps its issue, or two kinds of job would be reported as one. Any change is refused
    before anything is dispatched. New teams and tasks are fine, as long as the benchmark
    still fits in one report.
    """
    earlier = load_manifest(benchmark_id) or {}
    problems: list[str] = []
    if not earlier:
        return
    if earlier.get("transport") != contract.TRANSPORT:
        # Refused before anything is dispatched: Updraft would not answer `duplicate`. An
        # earlier Nimbus wrote this record before it sent anything and noted what Updraft
        # took only once the whole dispatch returned, so a record that lists nothing sent
        # is no proof that nothing was.
        raise BenchSuiteError(f"benchmark {benchmark_id}: {contract.LEGACY_RESUME}")
    for key in ("repository", "workflow", "trials"):
        if earlier.get(key) != getattr(suite, key):
            problems.append(
                f"{key}: benchmark {benchmark_id} dispatched {earlier.get(key)!r}; "
                "a resumed benchmark cannot change it"
            )
    issues = earlier.get("task_issues") or {}
    for task in suite.tasks:
        if task["id"] in issues and issues[task["id"]] != task["issue"]:
            problems.append(
                f"tasks[{task['id']}].issue: benchmark {benchmark_id} dispatched issue "
                f"{issues[task['id']]}; name a new task instead"
            )
    bases = earlier.get("task_bases") or {}
    for task in suite.tasks:
        recorded = bases.get(task["id"])
        if task.get("base") and recorded and recorded != task["base"]:
            problems.append(
                f"tasks[{task['id']}].base: benchmark {benchmark_id} started it from "
                f"{recorded[:12]}; name a new task instead"
            )
    teams = {*earlier["teams"], *suite.teams}
    tasks = {*earlier["tasks"], *(t["id"] for t in suite.tasks)}
    if len(teams) > MAX_ARMS or len(tasks) > MAX_TASKS:
        problems.append(
            f"benchmark {benchmark_id} would have {len(teams)} teams and {len(tasks)} tasks "
            f"with those already dispatched; one report covers at most {MAX_ARMS} and "
            f"{MAX_TASKS}"
        )
    elif len(teams) * len(tasks) * suite.trials > MAX_CELLS:
        problems.append(
            f"benchmark {benchmark_id} would have {len(teams) * len(tasks) * suite.trials} "
            f"jobs with those already dispatched; one benchmark holds at most {MAX_CELLS}"
        )
    if problems:
        raise BenchSuiteError("; ".join(problems))


def record_manifest(
    suite: Suite, benchmark_id: str, stack: str | None, now: datetime
) -> dict[str, Any]:
    """Record the benchmark's grid before dispatching, merged with what an earlier
    invocation of the same id recorded; written to a temporary file and moved into place."""
    earlier = load_manifest(benchmark_id) or {}
    since = benchmark_since(benchmark_id, now) or (now - SINCE_SLACK).isoformat()
    if earlier.get("since"):
        since = min(since, str(earlier["since"]), key=datetime.fromisoformat)
    manifest = {
        "benchmark_id": benchmark_id,
        "teams": list(dict.fromkeys([*earlier.get("teams", []), *suite.teams])),
        "tasks": list(dict.fromkeys([*earlier.get("tasks", []), *(t["id"] for t in suite.tasks)])),
        "stack": stack if stack is not None else earlier.get("stack"),
        "since": since,
        "repository": suite.repository,
        "workflow": suite.workflow,
        "actor": suite.actor,
        "trials": suite.trials,
        "task_issues": {
            **(earlier.get("task_issues") or {}),
            **{task["id"]: task["issue"] for task in suite.tasks},
        },
        # For the report's per-tag table only: the latest file wins.
        "task_tags": {
            **(earlier.get("task_tags") or {}),
            **{task["id"]: list(task["tags"]) for task in suite.tasks},
        },
        # The commit each task's jobs start from: the one the file pins, else the first
        # Updraft named for it.
        "task_bases": {
            **{task["id"]: task["base"] for task in suite.tasks if task.get("base")},
            **(earlier.get("task_bases") or {}),
        },
        # A trial, per task with no base yet, whose request went unanswered: replayed first.
        "task_unanswered": dict(earlier.get("task_unanswered") or {}),
        # The cells Updraft took (2xx), by cell key: what the preflight counts as sent.
        "dispatched": list(earlier.get("dispatched") or []),
        # Each task and trial sent, from before its first request (:func:`dispatch`).
        "runs": dict(earlier.get("runs") or {}),
        # How its cells reach Updraft (check_identity refuses to resume one sent another way).
        "transport": contract.TRANSPORT,
    }
    _save_manifest(benchmark_id, manifest)
    return manifest


def record_dispatched(benchmark_id: str, cells: list[Cell]) -> None:
    """Add the cells Updraft took in this invocation, and each task's base, to the
    benchmark's record."""
    manifest = load_manifest(benchmark_id)
    if manifest is None:
        return
    taken = [benches.cell_key(c.task_id, c.team, c.trial) for c in cells if c.dispatched]
    manifest["dispatched"] = list(dict.fromkeys([*(manifest.get("dispatched") or []), *taken]))
    bases = dict(manifest.get("task_bases") or {})
    for cell in cells:
        if cell.base_sha:
            bases.setdefault(cell.task_id, cell.base_sha)
    manifest["task_bases"] = bases
    unanswered = {
        task: trial
        for task, trial in (manifest.get("task_unanswered") or {}).items()
        if task not in bases
    }
    for cell in cells:
        if (
            cell.task_id not in bases
            and cell.disposition != HELD
            and (cell.unheard or benches.maybe_pinned(cell.as_dict()))
        ):
            unanswered.setdefault(cell.task_id, cell.trial)
    manifest["task_unanswered"] = unanswered
    _save_manifest(benchmark_id, manifest)


def _run_id(task_id: str, trial: int) -> str:
    return f"{task_id}:{trial}"


def save_run(benchmark_id: str, task_id: str, trial: int, run: dict[str, Any] | None) -> None:
    """Put one run's record in the benchmark's, or take it out."""
    manifest = load_manifest(benchmark_id)
    if manifest is None:
        return
    runs = {**(manifest.get("runs") or {}), _run_id(task_id, trial): run}
    manifest["runs"] = {key: value for key, value in runs.items() if value is not None}
    _save_manifest(benchmark_id, manifest)


def recorded_runs(manifest: Mapping[str, Any]) -> set[tuple[str, int]]:
    """The task and trials that may have started, by the benchmark's record: every one sent
    and not plainly refused and, from before each was recorded, those with a cell Updraft
    took or a request it did not answer."""
    found = {
        (task, int(trial))
        for task, _, trial in (key.rpartition(":") for key in manifest.get("runs") or {})
    }
    for key in manifest.get("dispatched") or []:
        task, _, trial = str(key).removeprefix(benches.CELL_PREFIX).split("#")
        found.add((task, int(trial)))
    return found | set((manifest.get("task_unanswered") or {}).items())


def _save_manifest(benchmark_id: str, manifest: dict[str, Any]) -> None:
    path = manifest_path(benchmark_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".manifest-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, indent=2)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


#: In a report read without the benchmark's record (``observation_only``).
OBSERVATION_ONLY_WARNING = (
    "no dispatch record for this benchmark on this machine: the report shows only the teams "
    "and tasks with finished jobs, so it cannot say whether the benchmark is complete"
)


def _outcome(report: dict[str, Any] | None, task_id: str, arm: str, trial: int) -> str:
    """A cell's outcome in the report: its own trial's."""
    for task in (report or {}).get("tasks") or []:
        if task.get("task_id") == task_id:
            result = (task.get("results") or {}).get(arm) or {}
            listed = result.get("trials")
            if isinstance(listed, list):
                result = next(
                    (t for t in listed if isinstance(t, dict) and t.get("trial") == trial), {}
                )
            return str(result.get("outcome") or "pending")
    return "pending"


def pending_cells(report: dict[str, Any] | None, cells: list[Cell]) -> list[Cell]:
    """The dispatched cells the report does not have a decided outcome for yet.

    The report's own ``complete`` settles it; otherwise each dispatched cell is
    looked up, because a cell Updraft refused stays ``pending`` there forever.
    """
    if (report or {}).get("complete") is True:
        return []
    return [
        cell
        for cell in cells
        if cell.dispatched and _outcome(report, cell.task_id, cell.team, cell.trial) == "pending"
    ]


def progress_line(report: dict[str, Any] | None, cells: list[Cell], elapsed: float) -> str:
    waiting = {id(cell) for cell in pending_cells(report, cells)}
    parts = []
    for team in dict.fromkeys(cell.team for cell in cells):
        mine = [cell for cell in cells if cell.team == team and cell.dispatched]
        done = sum(1 for cell in mine if id(cell) not in waiting)
        parts.append(f"{team} {done}/{len(mine)} done")
    return f"| waiting ({int(elapsed // 60)}m): " + ", ".join(parts)


async def wait_for_report(
    api: remote.RemoteApi,
    benchmark_id: str,
    cells: list[Cell],
    timeout_seconds: float,
    err: TextIO,
    manifest: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, list[Cell]]:
    """Poll the report until no dispatched cell is pending, or the timeout passes."""
    started = time.monotonic()
    interval = POLL_INITIAL_SECONDS
    last_line = None
    report: dict[str, Any] | None = None
    while True:
        # Before the first job is ingested the stack may not know the benchmark at all:
        # that is "everything pending", not an error.
        with contextlib.suppress(remote.RemoteNotFoundError):
            report = await fetch_report(
                api,
                benchmark_id,
                stack=manifest["stack"],
                since=manifest["since"],
                teams=manifest["teams"],
                tasks=manifest["tasks"],
                trials=manifest["trials"],
            )
        waiting = pending_cells(report, cells)
        elapsed = time.monotonic() - started
        line = progress_line(report, cells, elapsed)
        if line != last_line:
            _write(err, line + "\n")
            last_line = line
        if not waiting or elapsed >= timeout_seconds:
            return report, waiting
        await asyncio.sleep(min(interval, max(0.0, timeout_seconds - elapsed)))
        interval = min(interval * 1.5, POLL_MAX_SECONDS)


def _present(
    args: argparse.Namespace,
    report: dict[str, Any],
    out: TextIO,
    err: TextIO,
    task_tags: Any = None,
) -> None:
    """The report: JSON on stdout, the human table on stderr (as `compare` does).

    ``tags`` is added here when the server did not (a benchmark not stored on the stack):
    which task has which tag is in the benchmark's record on this machine.
    """
    if not report.get("tags") and isinstance(task_tags, dict):
        tags = benches.tag_summary(report, task_tags)
        if tags:
            report["tags"] = tags
    if args.json:
        _write(out, json.dumps({"type": "benchmark_report", **report}, default=str) + "\n")
        return
    for line in render.benchmark_report_lines(report):
        _write(err, line + "\n")
    _write(out, render.dumps(report) + "\n")


# --------------------------------------------------------------------------- #
# The commands
# --------------------------------------------------------------------------- #


def _write(stream: TextIO, text: str) -> None:
    stream.write(text)
    stream.flush()


def starter() -> str:
    return resources.files("nimbus.cli").joinpath(STARTER_BENCH).read_text(encoding="utf-8")


async def _init(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    path = args.file
    if path.exists() and not args.force:
        raise AppError(f"{path} already exists; pass --force to replace it")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(starter(), encoding="utf-8")
    if args.json:
        _write(out, render.dumps({"path": str(path)}) + "\n")
    _write(err, f"| wrote {path}: two tasks on two teams; fill in updraft, repository and actor\n")
    _write(err, f"| run it:   nimbus bench run --suite {path}\n")
    return EXIT_OK


async def _run(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    from nimbus.cli import bench_grading, bench_preflight

    suite: Suite = args.bench_suite
    benchmark_id = args.benchmark_id or new_benchmark_id()
    cells_total = len(suite.tasks) * len(suite.teams) * suite.trials
    _write(
        err,
        f"| benchmark {benchmark_id}: {len(suite.tasks)} task(s) x {len(suite.teams)} team(s)"
        + (f" x {suite.trials} trial(s)" if suite.trials > 1 else "")
        + "\n",
    )
    try:
        check_identity(suite, benchmark_id)
    except BenchSuiteError as exc:
        _write(err, f"nimbus: --suite {args.suite}: {exc}\n")
        return EXIT_USAGE
    # Nothing is dispatched or recorded until the preflight has no blocker (#97).
    checked = await bench_preflight.run_preflight(suite, benchmark_id, args)
    for line in bench_preflight.preflight_lines(checked):
        _write(err, line + "\n")
    if args.preflight:
        if args.json:
            _write(out, render.dumps(checked) + "\n")
        return EXIT_OK if checked["ready"] else EXIT_FAILED
    if not bench_preflight.cleared(checked, err, yes=args.yes):
        return EXIT_USAGE
    graded = bench_grading.graded_tasks(suite)
    if graded:
        # Before any job starts, the stack is told which tasks hidden tests grade and under
        # which validation, so the report never ranks them on the reviewer's verdict.
        async with report_api(args, err) as api:
            await api.put(
                f"/agent-jobs/benchmarks/{benchmark_id}/grading",
                bench_grading.grading_expectations(suite, graded),
            )
    manifest = record_manifest(suite, benchmark_id, args.stack, datetime.now(UTC))
    # --no-wait returns at once, unless told to stay until every job has started.
    wait_minutes = args.capacity_wait_minutes
    if wait_minutes is None:
        wait_minutes = 0.0 if args.no_wait else CAPACITY_WAIT_MINUTES
    cells = await dispatch(
        suite,
        benchmark_id,
        err,
        manifest["task_bases"],
        manifest["task_unanswered"],
        checked["config_version"],
        resend_later=wait_minutes > 0,
    )
    record_dispatched(benchmark_id, cells)
    if wait_minutes > 0:
        await resend_waiting(
            suite,
            benchmark_id,
            cells,
            err,
            manifest["task_bases"],
            wait_minutes * 60,
            lambda: record_dispatched(benchmark_id, cells),
            checked["config_version"],
        )
    failed = [cell for cell in cells if not cell.dispatched]
    duplicates = sum(1 for cell in cells if cell.dispatched and cell.disposition == "duplicate")
    _write(
        err,
        f"| dispatched {cells_total - len(failed)} of {cells_total}"
        + (f" ({duplicates} already dispatched)" if duplicates else "")
        + (f"; {len(failed)} failed" if failed else "")
        + "\n",
    )
    resume = f"| resume: nimbus bench run --suite {args.suite} --benchmark-id {benchmark_id}\n"
    if any(cell.waits or cell.disposition == HELD for cell in failed):
        _write(err, resume)
    dispatch_summary = [cell.as_dict() for cell in cells]

    if args.no_wait or len(failed) == cells_total:
        if args.json:
            _write(
                out, json.dumps({"benchmark_id": benchmark_id, "dispatch": dispatch_summary}) + "\n"
            )
        else:
            _write(out, benchmark_id + "\n")
            if not failed:
                _write(err, f"| report later: nimbus bench report {benchmark_id}\n")
                _grade_hint(suite, args.suite, benchmark_id, err)
        return EXIT_FAILED if failed else EXIT_OK

    timeout = (
        args.timeout_minutes if args.timeout_minutes is not None else suite.timeout_minutes
    ) * 60
    async with report_api(args, err) as api:
        report, waiting = await wait_for_report(api, benchmark_id, cells, timeout, err, manifest)
    if report is not None:
        _present(args, report, out, err, manifest["task_tags"])
        _grade_hint(suite, args.suite, benchmark_id, err)
    elif args.json:
        _write(out, json.dumps({"benchmark_id": benchmark_id, "dispatch": dispatch_summary}) + "\n")
    for cell in failed:
        _write(err, _cell_line(cell).replace("| ", "| not dispatched: ", 1) + "\n")
    if waiting:
        _write(err, f"| timed out with {len(waiting)} job(s) still pending:\n")
        for cell in waiting:
            line = f"|   {cell.task_id} x {cell.team} #{cell.trial} {cell.job_id or ''}"
            _write(err, line.rstrip() + "\n")
        _write(err, resume)
    return EXIT_FAILED if (waiting or failed) else EXIT_OK


def _grade_hint(suite: Suite, path: Any, benchmark_id: str, err: TextIO) -> None:
    """Hidden tests run after the jobs, here: say how, when the suite has any."""
    if any(task.get("hidden_tests") for task in suite.tasks):
        _write(err, f"| grade it: nimbus bench grade {benchmark_id} --suite {path}\n")


async def _report(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """The benchmark's report, over the grid ``bench run`` recorded for it.

    Without that record (and not stored on the stack) the report holds only what has
    finished, so it is marked ``observation_only`` and never called complete.
    """
    manifest = load_manifest(args.benchmark_id)
    recorded = manifest or {}
    async with report_api(args, err) as api:
        try:
            report = await fetch_report(
                api,
                args.benchmark_id,
                stack=args.stack or recorded.get("stack"),
                since=args.since
                or recorded.get("since")
                or benchmark_since(args.benchmark_id, datetime.now(UTC)),
                teams=recorded.get("teams"),
                tasks=recorded.get("tasks"),
                trials=recorded.get("trials"),
            )
        except remote.RemoteNotFoundError:
            raise AppError(f"no benchmark {args.benchmark_id!r} has reported yet") from None
    observation_only = manifest is None and not report.get("stored")
    report["observation_only"] = observation_only
    if observation_only:
        report["complete"] = False
        _write(err, f"| warning: {OBSERVATION_ONLY_WARNING}\n")
    _present(args, report, out, err, recorded.get("task_tags"))
    return EXIT_OK


def _when(value: Any) -> str:
    if value is None:
        return "-"
    try:
        return datetime.fromisoformat(str(value)).isoformat(timespec="seconds")
    except ValueError:
        return str(value)


async def _runs(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    async with report_api(args, err) as api:
        page = await api.get(
            "/agent-jobs/benchmarks",
            {"since": args.since, "until": args.until, "stack": args.stack},
        )
    items = (page or {}).get("items") or []
    if args.json:
        _write(out, render.dumps(page) + "\n")
        return EXIT_OK
    rows = [
        [
            str(item.get("benchmark_id", "")),
            ",".join(item.get("arms") or []),
            str(item.get("task_count", "-")),
            str(item.get("trials", "-")),
            str(item.get("jobs", "-")),
            _when(item.get("first_finished_at")),
            _when(item.get("last_finished_at")),
        ]
        for item in items
    ]
    if rows:
        headers = ["BENCHMARK", "ARMS", "TASKS", "TRIALS", "JOBS", "FIRST", "LAST"]
        _write(out, render.table(rows, headers) + "\n")
    else:
        _write(err, "| no benchmarks reported in this window\n")
    return EXIT_OK


async def _production(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    from nimbus.cli import bench_production

    return await bench_production.production(args, out, err)


async def _patch_jobs(
    api: remote.RemoteApi, dataset: Mapping[str, Any], err: TextIO
) -> dict[str, dict[str, Any]]:
    """Each patch's stored job (by patch id), for the patches that name one."""
    from urllib.parse import quote

    found: dict[str, dict[str, Any]] = {}
    for patch in dataset["patches"]:
        if not patch.get("job"):
            continue
        try:
            found[patch["id"]] = await api.get(f"/agent-jobs/{quote(patch['job'], safe='')}")
        except remote.RemoteNotFoundError:
            _write(err, f"| warning: {patch['id']}: no stored job {patch['job']!r}\n")
    return found


def _load_dataset(path: Path, *, reviewed: bool = True) -> dict[str, Any]:
    from nimbus.agentjobs import calibration

    try:
        spec = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise AppError(
            f"{path}: {getattr(exc, 'strerror', None) or 'not valid YAML or JSON'}"
        ) from None
    try:
        return calibration.parse_dataset(spec, reviewed=reviewed)
    except calibration.CalibrationError as exc:
        raise AppError(f"{path}: {exc}") from None


async def _calibrate(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """How the automated review's calls agree with people's on the dataset (#95)."""
    from nimbus.agentjobs import calibration

    dataset = _load_dataset(args.dataset)
    automated: dict[str, Any] = {}
    if any(p["automated"] is None for p in dataset["patches"]):
        async with report_api(args, err) as api:
            jobs = await _patch_jobs(api, dataset, err)
        automated = {
            patch_id: found
            for patch_id, job in jobs.items()
            if (found := calibration.automated_from_job(job)) is not None
        }
    report = calibration.calibration_report(dataset, automated)
    if args.json:
        _write(out, json.dumps({"type": "calibration_report", **report}, default=str) + "\n")
    else:
        for line in render.calibration_report_lines(report):
            _write(err, line + "\n")
        _write(out, render.dumps(report) + "\n")
    return EXIT_OK


async def _blind(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """The review packet for the dataset's patches, with nothing that names a model (#95)."""
    from nimbus.agentjobs import calibration

    # Before anyone has reviewed it: a patch needs no review to be in the packet.
    dataset = _load_dataset(args.dataset, reviewed=False)
    async with report_api(args, err) as api:
        jobs = await _patch_jobs(api, dataset, err)
    packet = calibration.blind_packet(dataset, jobs, seed=args.seed)
    text = json.dumps({"version": dataset["version"], "patches": packet}, indent=2) + "\n"
    if args.out:
        args.out.write_text(text, encoding="utf-8")
        _write(err, f"| wrote {len(packet)} patch(es) for review to {args.out}\n")
    else:
        _write(out, text)
    return EXIT_OK


async def _validate(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    from nimbus.cli import bench_grading

    return await bench_grading.validate(args, out, err)


async def _grade(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    from nimbus.cli import bench_grading

    return await bench_grading.grade(args, out, err)


async def _suite(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    from nimbus.cli import bench_suite

    return await bench_suite.suite(args, out, err)


async def _fixture(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    from nimbus.cli import bench_fixture

    return await bench_fixture.fixture(args, out, err)


_ACTIONS = {
    "init": _init,
    "run": _run,
    "validate": _validate,
    "grade": _grade,
    "report": _report,
    "runs": _runs,
    "calibrate": _calibrate,
    "blind": _blind,
    "production": _production,
    "suite": _suite,
    "fixture": _fixture,
}


async def bench(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    suite = getattr(args, "bench_suite", None)
    if isinstance(suite, Suite) and settings.updraft_api_key:
        _use_environment_key(suite, settings, err)
    return await _ACTIONS[args.bench_command](args, out, err)


def _use_environment_key(suite: Suite, settings: Settings, err: TextIO) -> None:
    """Give the suite ``NIMBUS_UPDRAFT_API_KEY`` -- winning over the file's own key -- only
    when the suite's ``updraft.url`` is the Updraft named by ``NIMBUS_UPDRAFT_URL``: a suite
    file names any host it likes, and a reusable key is never sent to one it was not issued
    for. Elsewhere the file's own key is all the suite has."""
    trusted = settings.updraft_url
    if trusted and contract.same_updraft(suite.url, trusted):
        suite.api_key = contract.require_key(settings.updraft_api_key, "NIMBUS_UPDRAFT_API_KEY")
        return
    if suite.api_key is None:
        _write(
            err,
            "| NIMBUS_UPDRAFT_API_KEY is not sent: the suite's updraft.url is not "
            + ("NIMBUS_UPDRAFT_URL" if trusted else "named by NIMBUS_UPDRAFT_URL (unset)")
            + "\n",
        )
