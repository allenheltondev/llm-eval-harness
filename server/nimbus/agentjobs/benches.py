"""Benchmarks defined on the stack: created, appended to and dispatched from the app.

A *bench* says what a benchmark dispatches: one repository, workflow and actor, its teams
(each an Updraft pool: a one-agent team is a fixed model), its tasks (each an issue) and how
many trials of each. It is kept in the shared table so the Benchmarks tab can build one,
add to it and run it from any device, and the report knows every cell dispatched::

    pk  BENCHMARK#{benchmark_id}   sk  META                         the bench, GSI1 BENCHMARK
    pk  BENCHMARK#{benchmark_id}   sk  CELL#{task}#{team}#{trial}   how dispatching one went
    pk  BENCHMARK#{benchmark_id}   sk  RUN#{task}#{trial}           a team run sent, or being sent
    pk  BENCHMARK#{benchmark_id}   sk  RETRY#{task}#{team}#{trial}  the jobs its retries superseded

Each task x trial is one Updraft team run, ``POST /api/team-runs`` with this
installation's API key (:mod:`nimbus.agentjobs.updraft`): one ordinary job per team. Updraft
knows nothing of benchmarks: Nimbus names the run (``runKey``, from the benchmark, task and
trial) and tags it ``{benchmarkId, taskId, trial}``; Updraft adds ``team`` and reports the
tags on each job, which is how the report finds a benchmark's jobs. Updraft starts each
team's job once per run key, so sending a request again starts only the teams that have not
started (the rest answer ``duplicate``). The first request of a task that Updraft answers
names the commit its teams start from (``baseSha``); every later request of that task --
another trial, a team appended, a retry -- sends that commit, so all of the task's jobs
start from it. A task that pins its ``base`` sends that commit with every request, its
first included, and never takes one from Updraft. Whether the arms of a task ran the same
work is read from each job's ``ran`` once it finishes (:mod:`nimbus.agentjobs.benchmark`).

Updraft also pins the config of a run key to its first accepted request. So the run's record
(``RUN#``) is written *before* that request: the config version it names (the one whose
catalog was checked) and the pools that had one enabled agent in it. Every later request of
the run names the same version. The record is removed only when Updraft plainly refused the
first request, which pins nothing; whatever else happens, a crash included, the run counts
as possibly started (:func:`maybe_started`).

One dispatch at a time sends a run: it claims the record (:meth:`BenchStore.claim_run`), and
another leaves that run alone until the claim is given up or, after a crash, runs out
(:data:`RUN_CLAIM_SECONDS`). A dispatch that outlives its claim can still not undo what a
later one learned: only the claim's holder may remove the record, ``started`` is never taken
back, and a refusal never replaces a cell whose job was dispatched.

A task may carry a **grading fixture** (:mod:`nimbus.agentjobs.fixtures`): its base, where
its hidden tests live and run, and their ref and commit -- never their content. A bench may
name a default ``grading`` (an image) its tasks share. A graded task is dispatched
only once a validation of exactly its fixture is on record (``ok``); the route works out
which cells are blocked and :func:`run_bench` skips them (``blocked``), sending the rest.

A cell may be **retried** (:mod:`nimbus.agentjobs.retries`): its ``RETRY#`` item lists the jobs
superseded, and how many those are is the cell's *attempt*. Attempt ``n`` is dispatched as a
run of its own (``runKey`` ``...:retryn``) and recorded beside the earlier ones, its cell and
run items' keys ending in ``#retryn``; :meth:`BenchStore.cells` answers with each cell's
current attempt, so one just retried reads as never sent. A retry starts from its task's base
and, when it is on record, on the config version the trial first ran on.

Appending may add teams and tasks and change a task's tags (they only group tasks in the
report). A task's issue may not change: the cells already sent under its id would mean
something else. Its hidden tests change only when they were at fault, by naming a fixture that
corrects them (:func:`replace_fixture`): for every arm at once, on the same base and image, with
the one replaced and why kept on the task (``fixture_history``).

One dispatch call sends at most :data:`DISPATCH_BATCH` requests and starts none after
:data:`DISPATCH_BUDGET_SECONDS`, each result stored as soon as it is known, so it returns
inside the API's timeout; the app calls again, with the same *pass*, until nothing is left.
A pass tries each cell at most once, so cells Updraft refuses never hold back the rest.
"""

from __future__ import annotations

import contextlib
import json
import re
import secrets
import time
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import BotoCoreError, ClientError

from nimbus.agentjobs import fixtures
from nimbus.agentjobs import updraft as contract
from nimbus.agentjobs.benchmark import MAX_ARMS, MAX_CELLS, MAX_TASKS, MAX_TRIALS
from nimbus.agentjobs.compare import wilson
from nimbus.agentjobs.teams import (
    INVALID_TEAM,
    NEEDS_NEW_BENCHMARK,
    config_version,
    single_agent_pools,
)
from nimbus.errors import AppError, BadRequestError, ConflictError, NotFoundError
from nimbus.store import ddb_items
from nimbus.store.ddb_items import GSI1_PK, GSI1_SK, META_SK
from nimbus.tenants import DEFAULT_TENANT, listing, scoped

BENCH_PARTITION = "BENCHMARK"
CELL_PREFIX = "CELL#"
#: What asking Updraft about a dispatched job last found (:mod:`nimbus.agentjobs.sync`).
SYNC_PREFIX = "SYNC#"
#: Which Updraft stack the bench's jobs are on (:mod:`nimbus.agentjobs.dispatches`).
SOURCE_SK = "SOURCE"
STACK_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
RUN_PREFIX = "RUN#"
#: The jobs a cell's retries superseded, oldest first (:mod:`nimbus.agentjobs.retries`).
RETRY_PREFIX = "RETRY#"
#: The key of a retried cell's later attempts.
ATTEMPT_CELL = re.compile(r"CELL#[^#]+#[^#]+#\d+#retry\d+")
#: A run's record: sent with nothing accepted that Nimbus knows of, or accepted.
ATTEMPTED = "attempted"
STARTED = "started"
#: A benchmark, task, arm or tag id: what a job's tags carry.
ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
#: The most tags one task may carry.
MAX_TASK_TAGS = 16
#: The most team runs (one task and trial, its teams together) one dispatch call sends.
DISPATCH_BATCH = 40
#: How many cells are sent at once.
DISPATCH_CONCURRENCY = 6
#: Waits between attempts of one cell Updraft throttled or could not answer.
DISPATCH_RETRY_SECONDS = (1.0, 3.0)
#: No cell starts after this long in one call, so the call ends inside the API's timeout.
DISPATCH_BUDGET_SECONDS = 20.0
#: How long a dispatch has a run to itself: longer than one call takes, so a claim runs out
#: only when its call died.
RUN_CLAIM_SECONDS = 60.0
#: How long one attempt at one cell may take.
DISPATCH_ATTEMPT_SECONDS = 10.0
#: How long asking about one job may take.
JOB_ATTEMPT_SECONDS = 5.0
#: The most of Updraft's own words kept with a refused cell.
MAX_MESSAGE = 1000
#: The most benches listed.
MAX_LISTED = 200


class UpdraftUnavailableError(AppError):
    """This stack is not connected to Updraft."""

    status_code = 400
    code = "updraft_unavailable"


class UpdraftError(AppError):
    """Updraft could not be reached or did not answer as its contract says."""

    status_code = 502
    code = "updraft_error"


class UpdraftRefusedError(AppError):
    """Updraft refused the request (a 4xx other than the key's)."""

    status_code = 409
    code = "updraft_refused"


class UpdraftJobError(UpdraftError):
    """Updraft could not answer for one job; it may for another."""

    code = "updraft_job_error"


def bench_key(benchmark_id: str, tenant: str = DEFAULT_TENANT) -> str:
    return scoped(BENCH_PARTITION, tenant, benchmark_id)


def _attempt_suffix(attempt: int) -> str:
    return f"#retry{attempt}" if attempt else ""


def cell_key(task_id: str, team: str, trial: int, attempt: int = 0) -> str:
    return f"{CELL_PREFIX}{task_id}#{team}#{trial}{_attempt_suffix(attempt)}"


def run_state_key(task_id: str, trial: int, attempt: int = 0) -> str:
    return f"{RUN_PREFIX}{task_id}#{trial}{_attempt_suffix(attempt)}"


def retry_key(task_id: str, team: str, trial: int) -> str:
    return f"{RETRY_PREFIX}{task_id}#{team}#{trial}"


def superseded(
    done: Mapping[str, Mapping[str, Any]], task_id: str, team: str, trial: int
) -> list[dict[str, Any]]:
    """The jobs a cell's retries superseded, oldest first. ``done`` is
    :meth:`BenchStore.records`."""
    return list((done.get(retry_key(task_id, team, trial)) or {}).get("superseded") or [])


def attempt_of(done: Mapping[str, Mapping[str, Any]], task_id: str, team: str, trial: int) -> int:
    """How many times a cell was retried: which attempt its next or current job is."""
    return len(superseded(done, task_id, team, trial))


#: One run: ``(task id, trial)``, and for a retry its attempt too.
RunId = tuple[Any, ...]


def run_id(task_id: str, trial: int, attempt: int = 0) -> RunId:
    return (task_id, trial, attempt) if attempt else (task_id, trial)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _id(value: Any, what: str) -> str:
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise BadRequestError(
            f"{what} must be 1-64 letters, digits, '_', '.' or '-', "
            "starting with a letter or digit",
            detail={"field": what},
        )
    return value


# --------------------------------------------------------------------------- #
# The catalog
# --------------------------------------------------------------------------- #


def _workflow(catalog: Mapping[str, Any], workflow: str) -> Mapping[str, Any]:
    for entry in catalog.get("workflows") or []:
        if entry.get("id") == workflow:
            return entry
    raise BadRequestError(
        "That workflow is not one of the repository's in Updraft's published config",
        detail={"workflow": workflow},
    )


# --------------------------------------------------------------------------- #
# Creating and appending
# --------------------------------------------------------------------------- #


def _actor(workflow: Mapping[str, Any], actor: Any) -> str:
    """The login the workflow's runs are dispatched as: the one asked for, if the catalog
    allows it, else the workflow's only allowed actor."""
    allowed = [str(a) for a in workflow.get("actors") or []]
    if actor is None and len(allowed) == 1:
        return allowed[0]
    if actor is None or actor not in allowed:
        raise BadRequestError(
            "actor must be one of the logins allowed to dispatch this workflow",
            detail={"actors": allowed},
        )
    return str(actor)


def new_bench(spec: Mapping[str, Any], catalog: Mapping[str, Any]) -> dict[str, Any]:
    """A new, empty bench on one of the workflows of the catalog's repository."""
    if not catalog.get("repository"):
        raise BadRequestError(
            "Updraft has several repositories: name the one this benchmark runs in",
            detail={
                "repositories": [
                    entry.get("repository") for entry in catalog.get("repositories") or []
                ]
            },
        )
    benchmark_id = (
        spec.get("benchmark_id") or f"bench-{datetime.now(UTC):%Y%m%d}-{secrets.token_hex(3)}"
    )
    _id(benchmark_id, "benchmark_id")
    workflow = _workflow(catalog, str(spec.get("workflow")))
    trials = spec.get("trials", 1)
    if type(trials) is not int or not 1 <= trials <= MAX_TRIALS:
        raise BadRequestError(f"trials must be a whole number from 1 to {MAX_TRIALS}")
    extra: dict[str, Any] = {}
    if spec.get("grading") is not None:
        grading, problems = fixtures.grading_problems(spec["grading"], "grading")
        if problems:
            raise BadRequestError("; ".join(problems), detail={"problems": problems})
        extra["grading"] = grading
    single = spec.get("single_agent_teams")
    if single is not None:
        if not isinstance(single, bool):
            raise BadRequestError("single_agent_teams must be true or false")
        if single:
            # Each arm is one fixed agent (model): a pool of several is refused at dispatch.
            extra["single_agent_teams"] = True
    now = _now()
    return {
        **extra,
        "benchmark_id": benchmark_id,
        "repository": catalog["repository"],
        "workflow": workflow["id"],
        "actor": _actor(workflow, spec.get("actor")),
        "trials": trials,
        "teams": [],
        "tasks": [],
        "created_at": now,
        "updated_at": now,
        "version": 0,
        # How its cells reach Updraft, on record before any is sent (run_bench).
        "transport": contract.TRANSPORT,
    }


def _check_cells(teams: int, tasks: int, trials: int) -> None:
    if teams * tasks * trials > MAX_CELLS:
        raise BadRequestError(
            f"That would be {teams * tasks * trials} jobs; one benchmark holds at most {MAX_CELLS}"
        )


def add_team(bench: dict[str, Any], name: Any) -> dict[str, Any]:
    """The bench with team ``name`` (an Updraft pool) as an arm. A team already there
    changes nothing. Whether Updraft would run it is the caller's to check against the
    catalog (:func:`nimbus.agentjobs.teams.require_runnable`)."""
    _id(name, "team")
    teams = list(bench["teams"])
    if name in teams:
        return bench
    if len(teams) >= MAX_ARMS:
        raise BadRequestError(f"One benchmark holds at most {MAX_ARMS} teams")
    _check_cells(len(teams) + 1, len(bench["tasks"]), bench["trials"])
    return {**bench, "teams": [*teams, name]}


def _task_tags(raw: Any) -> list[str]:
    tags = raw or []
    if (
        not isinstance(tags, list)
        or len(tags) > MAX_TASK_TAGS
        or not all(isinstance(t, str) and ID.fullmatch(t) for t in tags)
    ):
        raise BadRequestError(
            f"tags must be at most {MAX_TASK_TAGS} ids (letters, digits, '_', '.', '-')"
        )
    return list(dict.fromkeys(tags))


def checked_fixture(
    raw: Mapping[str, Any], task_id: str, default: Mapping[str, Any] | None
) -> dict[str, Any]:
    """A task's grading fixture (:func:`nimbus.agentjobs.fixtures.task_fixture`), with the
    grading it runs under from the task or ``default``; refused naming every problem."""
    where = f"tasks[{task_id}]"
    try:
        found = fixtures.task_fixture(raw, where)
    except fixtures.FixtureError as exc:
        raise BadRequestError(str(exc), detail={"task": task_id, "problems": exc.problems}) from exc
    if fixtures.missing_grading(found, default):
        problem = (
            f"{where}: a task with a grading fixture needs grading (an image), its own or the "
            "benchmark's; missing: grading"
        )
        raise BadRequestError(problem, detail={"task": task_id, "problems": [problem]})
    return found


def add_task(bench: dict[str, Any], raw: Mapping[str, Any]) -> dict[str, Any]:
    """The bench with task ``raw`` added -- or, for a task already there, its tags updated;
    a task already there on another issue, or with another grading fixture, is refused."""
    task_id = _id(raw.get("id"), "task id")
    issue = raw.get("issue")
    if type(issue) is not int or issue < 1:
        raise BadRequestError("issue must be the number of an issue in the benchmark repository")
    tags = _task_tags(raw.get("tags"))
    fixture = checked_fixture(raw, task_id, bench.get("grading"))
    tasks = [dict(task) for task in bench["tasks"]]
    existing = next((task for task in tasks if task["id"] == task_id), None)
    if existing is not None:
        if issue != existing["issue"]:
            raise ConflictError(
                "That task is another issue; add it under a new id",
                detail={"task": task_id, "issue": existing["issue"]},
            )
        named = any(raw.get(key) is not None for key in fixtures.FIXTURE_KEYS)
        if named and fixture != fixtures.fixture_view(existing):
            # Its cells and evidence are of the fixture it was added with.
            raise ConflictError(
                "That task has another grading fixture, which changes only by replacing one "
                "found at fault: add the task under a new id",
                detail={"task": task_id},
            )
        existing["tags"] = tags
        return {**bench, "tasks": tasks}
    if len(tasks) >= MAX_TASKS:
        raise BadRequestError(f"One benchmark holds at most {MAX_TASKS} tasks")
    _check_cells(len(bench["teams"]), len(tasks) + 1, bench["trials"])
    tasks.append({"id": task_id, "issue": issue, "tags": tags, **fixture})
    return {**bench, "tasks": tasks}


def replace_fixture(
    bench: Mapping[str, Any],
    task_id: str,
    *,
    stored_fixture: str,
    hidden_tests: Mapping[str, Any] | None,
    reason: str,
    by: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The bench with ``task_id`` graded by another stored fixture, and that task. The base and
    the image stay: the jobs ran on that commit. Each grade on record names the validation it
    was made under, so none made under the old one counts any more, whatever it said."""
    tasks = [dict(task) for task in bench["tasks"]]
    task = next((task for task in tasks if task["id"] == task_id), None)
    if task is None:
        raise NotFoundError("No task with that id", detail={"task_id": task_id})
    if not fixtures.graded(task):
        raise BadRequestError("That task has no hidden tests to replace")
    if fixtures.retired(task):
        raise BadRequestError(
            "That task's fixture was in a git repository, which is no longer supported: "
            "it cannot be graded again"
        )
    before = fixtures.fixture_view(task)
    after = checked_fixture(
        {
            **before,
            "stored_fixture": stored_fixture,
            "hidden_tests": dict(hidden_tests or before["hidden_tests"]),
        },
        task_id,
        bench.get("grading"),
    )
    if after == before:
        raise BadRequestError("That task is already graded by exactly that fixture")
    history = [
        *task.get("fixture_history", []),
        {
            "stored_fixture": before["stored_fixture"],
            "hidden_tests": before["hidden_tests"],
            "validation": fixtures.validation_key(bench["repository"], task, bench.get("grading")),
            "replaced_by": after["stored_fixture"],
            "reason": reason,
            "by": by,
            "at": _now(),
        },
    ]
    task.update(after, fixture_history=history)
    return {**bench, "tasks": tasks}, task


def fixture_replacements(bench: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Every time a task's hidden tests were replaced, oldest first for each task."""
    return [
        {"task_id": task["id"], **entry}
        for task in (bench or {}).get("tasks") or []
        for entry in task.get("fixture_history") or []
    ]


def decided_on_replaced(
    replacements: Iterable[Mapping[str, Any]], decisions: Iterable[Mapping[str, Any]]
) -> list[str]:
    """The tasks whose merge was decided before their hidden tests were replaced, on grades
    that no longer count."""
    latest: dict[str, datetime] = {}
    for entry in replacements:
        at = datetime.fromisoformat(entry["at"])
        latest[entry["task_id"]] = max(at, latest.get(entry["task_id"], at))
    return sorted(
        row["task_id"]
        for row in decisions
        if row["task_id"] in latest
        and datetime.fromisoformat(row["decided_at"]) < latest[row["task_id"]]
    )


def pinned_base(task: Mapping[str, Any]) -> str | None:
    """The commit a task pins every team to, if it names one."""
    base = task.get("base")
    return base if isinstance(base, str) else None


def enforced(bench: Mapping[str, Any]) -> bool:
    """Whether dispatching the bench is gated (a task pins a base or carries a fixture, or
    the bench requires single-agent teams). A bench with none of these dispatches exactly
    as one always has."""
    return bool(bench.get("single_agent_teams")) or any(
        any(task.get(key) is not None for key in fixtures.FIXTURE_KEYS)
        for task in bench.get("tasks") or []
    )


# --------------------------------------------------------------------------- #
# The cells, and what Updraft is sent for each
# --------------------------------------------------------------------------- #


def cells(bench: Mapping[str, Any]) -> list[tuple[dict[str, Any], str, int]]:
    """Every task x team x trial."""
    return [
        (task, team, trial)
        for task in bench["tasks"]
        for trial in range(1, bench["trials"] + 1)
        for team in bench["teams"]
    ]


def dispatch_body(
    bench: Mapping[str, Any],
    task: Mapping[str, Any],
    teams: list[str],
    trial: int,
    base_sha: str | None = None,
    version: int | None = None,
    attempt: int = 0,
) -> dict[str, Any]:
    """The ``POST /api/team-runs`` body for some teams of one task and trial, on config
    ``version`` when given (else Updraft's active one, or the run's pinned one). The tags are
    the cell's whatever the ``attempt``: its job is the cell's like the one before."""
    body: dict[str, Any] = {
        "repository": bench["repository"],
        "issue": task["issue"],
        "workflow": bench["workflow"],
        "actor": bench["actor"],
        "teams": list(teams),
        "runKey": contract.run_key(bench["benchmark_id"], task["id"], trial, attempt),
        "tags": {"benchmarkId": bench["benchmark_id"], "taskId": task["id"], "trial": trial},
    }
    if base_sha:
        body["baseSha"] = base_sha
    if version is not None:
        body["configVersion"] = version
    return body


def dispatched(result: Mapping[str, Any]) -> bool:
    """Whether a cell's job started (``launched``) or already had (``duplicate``)."""
    status = result.get("status")
    return isinstance(status, int) and 200 <= status < 300


def rejected_team(answer: Mapping[str, Any], teams: list[str]) -> str | None:
    """The one of ``teams`` that made Updraft refuse the whole request (``400
    invalid_team`` naming it), else ``None``. Nothing of that request started."""
    team = answer.get("team")
    if answer.get("status") == 400 and answer.get("disposition") == INVALID_TEAM and team in teams:
        return team
    return None


def nothing_started(answer: Mapping[str, Any]) -> bool:
    """Whether Updraft plainly refused a run's *first* request, which pins nothing: a 4xx
    with no attempt unanswered, and not a conflict with a pin already there."""
    status = answer.get("status")
    return (
        isinstance(status, int)
        and 400 <= status < 500
        and not answer.get("unheard")
        and answer.get("disposition") != "team_run_conflict"
    )


def refusal_message(message: Any, *, started: bool) -> str | None:
    """Updraft's words for an ``invalid_team`` and, when the run has ``started``, that only
    a new benchmark helps."""
    parts = [message[:MAX_MESSAGE]] if isinstance(message, str) and message else []
    return "; ".join([*parts, *([NEEDS_NEW_BENCHMARK] if started else [])]) or None


# --------------------------------------------------------------------------- #
# Updraft
# --------------------------------------------------------------------------- #


class UpdraftClient:
    """Updraft's team run routes, sent with this installation's API key. The key never
    leaves the headers of a request: it is not logged, and not in any error."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str,
        http: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._base = contract.base_url(base_url)
        # Checked before anything is built with it: an invalid value is never sent.
        self._api_key = contract.require_key(api_key, "this request")
        self._http = http or httpx.Client(timeout=30.0)
        self._sleep = sleep
        self.clock = clock

    def _check_auth(self, response: httpx.Response, path: str) -> None:
        """A ``401`` or scope ``403`` is the key's problem, not a refusal of the request."""
        if response.status_code in (401, 403):
            try:
                body = response.json()
            except ValueError:
                body = None
            error = contract.auth_error(response.status_code, path, body)
            if error is not None:
                raise error

    def _headers(self, payload: bytes | None) -> dict[str, str]:
        return contract.headers(self._api_key, json_body=payload is not None)

    def catalog(self, repository: str | None = None) -> dict[str, Any]:
        """What Updraft can run: its teams and repositories and, for ``repository`` (or the
        only one it has), that repository's workflows and labeled issues."""
        url = f"{self._base}{contract.CATALOG_PATH}"
        params = {"repository": repository} if repository else None
        try:
            response = self._http.get(url, headers=self._headers(None), params=params)
        except httpx.HTTPError as exc:
            raise UpdraftError(f"Updraft could not be reached: {exc}") from exc
        self._check_auth(response, contract.CATALOG_PATH)
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code != 200 or not isinstance(body, dict):
            raise UpdraftError(
                "Updraft did not return its catalog",
                detail={
                    "status": response.status_code,
                    "disposition": (body or {}).get("disposition"),
                },
            )
        return body

    def job(self, job_id: str, *, deadline: float | None = None) -> dict[str, Any] | None:
        """How one team run job stands: ``{"jobId", "state": "running"}``, or ``"finished"``
        with its ``job``, the detail its ``Job Finished`` event has. ``None`` when this key's
        installation has no such job.

        Raises:
            UpdraftJobError: The answer for this job is not usable.
            AppError: No job can be asked for: the key's, no answer, or an Updraft from
                before the route."""
        path = f"{contract.JOBS_PATH}/{quote(job_id, safe='')}"
        timeout = JOB_ATTEMPT_SECONDS
        if deadline is not None:
            timeout = min(timeout, max(deadline - self.clock(), 1.0))
        try:
            response = self._http.get(
                f"{self._base}{path}", headers=self._headers(None), timeout=timeout
            )
        except httpx.HTTPError as exc:
            raise UpdraftError(f"Updraft could not be reached: {exc}") from exc
        try:
            body = response.json()
        except ValueError:
            body = None
        body = body if isinstance(body, dict) else {}
        status = response.status_code
        if status == 404 and body.get("disposition") == "job_not_found":
            return None
        # A route API Gateway does not have is its own 403, and behind CloudFront may be the
        # console's page: neither says anything of the key.
        if (
            (status == 403 and body.get("message") == "Missing Authentication Token")
            or status == 404
            or (status == 200 and not body)
        ):
            raise UpdraftError(
                "This Updraft does not answer for single jobs yet: it needs the "
                f"GET {contract.JOBS_PATH}/{{jobId}} route",
                detail={"status": status},
            )
        self._check_auth(response, path)
        if status != 200:
            raise UpdraftJobError(
                f"Updraft answered {status} for the job", detail={"status": status}
            )
        finished = body.get("state") == "finished" and isinstance(body.get("job"), dict)
        if body.get("jobId") != job_id or not (finished or body.get("state") == "running"):
            raise UpdraftJobError("Updraft's answer for the job is not what its contract says")
        return body

    def _post_runs(self, body: Mapping[str, Any], deadline: float | None) -> dict[str, Any]:
        """One request; a throttle, a 5xx or no answer is retried, never past ``deadline``."""
        url = f"{self._base}{contract.RUNS_PATH}"
        payload = json.dumps(body).encode()
        result: dict[str, Any] = {}
        unheard = False
        for attempt in range(len(DISPATCH_RETRY_SECONDS) + 1):
            timeout = DISPATCH_ATTEMPT_SECONDS
            if deadline is not None:
                timeout = min(timeout, max(deadline - self.clock(), 1.0))
            try:
                response = self._http.post(
                    url, content=payload, headers=self._headers(payload), timeout=timeout
                )
            except httpx.HTTPError as exc:
                result = {"status": None, "disposition": "unreachable", "message": str(exc)}
                unheard = True
            else:
                try:
                    self._check_auth(response, contract.RUNS_PATH)
                except AppError as exc:
                    # Said with it: an earlier attempt may have been taken all the same.
                    exc.unheard = unheard  # type: ignore[attr-defined]
                    raise
                try:
                    answer = response.json()
                except ValueError:
                    answer = {}
                answer = answer if isinstance(answer, dict) else {}
                result = {
                    "status": response.status_code,
                    "disposition": answer.get("disposition") or answer.get("message"),
                    "message": answer.get("message") if answer.get("disposition") else None,
                    "team": answer.get("team"),
                    "base_sha": answer.get("baseSha"),
                    # Only a newer Updraft says which stack it is.
                    **({"stack": stack} if _is_stack(stack := answer.get("stack")) else {}),
                    "runs": [
                        {
                            "team": run.get("team"),
                            "status": run.get("status"),
                            "disposition": run.get("disposition"),
                            "job_id": run.get("jobId"),
                            **({"reason": run["reason"]} if run.get("reason") else {}),
                        }
                        for run in answer.get("runs") or []
                        if isinstance(run, dict)
                    ],
                }
                unheard = unheard or response.status_code >= 500
                if response.status_code != 429 and response.status_code < 500:
                    break
            if not self._wait(attempt, deadline):
                break
        # An attempt that went unanswered may have been taken, whatever the last one said.
        return {**result, "unheard": True} if unheard and result.get("status") != 200 else result

    def _wait(self, attempt: int, deadline: float | None) -> bool:
        """Sleep before retry ``attempt + 1``; ``False`` when there is none left in time."""
        if attempt >= len(DISPATCH_RETRY_SECONDS):
            return False
        wait = DISPATCH_RETRY_SECONDS[attempt]
        if deadline is not None and self.clock() + wait + 1.0 > deadline:
            return False
        self._sleep(wait)
        return True

    def dispatch(
        self, body: Mapping[str, Any], *, deadline: float | None = None, resend: bool = True
    ) -> dict[str, Any]:
        """One team run. The answer's ``runs`` say how each team went; teams Updraft
        throttled (429) are sent again, alone, with the same tags and base, while retries
        and ``deadline`` (on :attr:`clock`) allow, unless the caller resends them itself
        (``resend=False``). A ``401``/``403`` about the key stops the pass; when it came
        after the run was accepted, the error's ``accepted`` is the answer so far, and its
        ``unheard`` says whether an earlier request went unanswered.

        A team Updraft cannot run refuses the whole request, so it is taken out and the
        others are sent again under the same run key. ``rejected`` then has each such
        team's own answer, the rest of the result is the last request's, and ``unsent``
        names the teams there was no time to send again."""
        teams = list(body.get("teams") or [])
        rejected: dict[str, dict[str, Any]] = {}
        unheard = False
        while True:
            try:
                result = self._dispatch_teams(
                    {**body, "teams": teams} if rejected else body, deadline, resend
                )
            except AppError as exc:
                # Said with it: what the requests before it did to the run.
                exc.unheard = unheard or getattr(exc, "unheard", False)  # type: ignore[attr-defined]
                accepted = getattr(exc, "accepted", None)
                if accepted and rejected:
                    accepted.update(rejected=rejected, unsent=[])
                raise
            unheard = unheard or bool(result.get("unheard"))
            team = rejected_team(result, teams)
            if team is None:
                teams = []
                break
            rejected[team] = {k: result.get(k) for k in ("status", "disposition", "message")}
            teams = [t for t in teams if t != team]
            if not teams or (deadline is not None and self.clock() >= deadline):
                break
        if unheard and result.get("status") != 200:
            result = {**result, "unheard": True}
        return {**result, "rejected": rejected, "unsent": teams} if rejected else result

    def _dispatch_teams(
        self, body: Mapping[str, Any], deadline: float | None, resend: bool
    ) -> dict[str, Any]:
        result = self._post_runs(body, deadline)
        if result.get("status") != 200 or not resend:
            return result
        runs = {run["team"]: run for run in result["runs"]}
        base = result.get("base_sha")
        for attempt in range(len(DISPATCH_RETRY_SECONDS)):
            throttled = [team for team, run in runs.items() if run.get("status") == 429]
            if not throttled or not self._wait(attempt, deadline):
                break
            try:
                again = self._post_runs(
                    {**body, "teams": throttled, **({"baseSha": base} if base else {})}, deadline
                )
            except AppError as exc:
                exc.accepted = {**result, "runs": list(runs.values())}  # type: ignore[attr-defined]
                raise
            if again.get("status") != 200:
                break
            runs.update({run["team"]: run for run in again["runs"] if run["team"] in runs})
        return {**result, "runs": [runs[team] for team in runs]}


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #


class BenchStore:
    """One tenant's benches and their dispatched cells on the shared table."""

    def __init__(
        self,
        table: Any,
        *,
        tenant: str = DEFAULT_TENANT,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._table = table
        self.tenant = tenant
        self._clock = clock

    @property
    def table(self) -> Any:
        """The table the benches are on: where their validations and grades are kept too."""
        return self._table

    def _pk(self, benchmark_id: str) -> str:
        return bench_key(benchmark_id, self.tenant)

    def get(self, benchmark_id: str) -> dict[str, Any] | None:
        item = self._table.get_item(
            Key={"pk": self._pk(benchmark_id), "sk": META_SK}, ConsistentRead=True
        ).get("Item")
        return ddb_items.parse_json(item.get("bench"), default=None) if item else None

    def require(self, benchmark_id: str) -> dict[str, Any]:
        bench = self.get(benchmark_id)
        if bench is None:
            raise NotFoundError("No benchmark with that id", detail={"benchmark_id": benchmark_id})
        return bench

    def list(self) -> list[dict[str, Any]]:
        response = self._table.query(
            IndexName=ddb_items.GSI1_INDEX_NAME,
            KeyConditionExpression=Key(GSI1_PK).eq(listing(BENCH_PARTITION, self.tenant)),
            ScanIndexForward=False,
            Limit=MAX_LISTED,
        )
        return [
            bench
            for item in response.get("Items") or []
            if (bench := ddb_items.parse_json(item.get("bench"), default=None))
        ]

    def create(self, bench: dict[str, Any]) -> dict[str, Any]:
        """Store a new bench; an id already taken is a conflict."""
        try:
            self._table.put_item(
                Item=self._item(bench), ConditionExpression=Attr("pk").not_exists()
            )
        except ClientError as exc:
            if _condition_failed(exc):
                raise ConflictError(
                    "A benchmark with that id already exists",
                    detail={"benchmark_id": bench["benchmark_id"]},
                ) from exc
            raise
        return bench

    def save(self, bench: dict[str, Any], *, expected_version: int) -> dict[str, Any]:
        """Store a changed bench, unless someone else changed it since it was read."""
        updated = {**bench, "version": expected_version + 1, "updated_at": _now()}
        try:
            self._table.put_item(
                Item=self._item(updated), ConditionExpression=Attr("version").eq(expected_version)
            )
        except ClientError as exc:
            if _condition_failed(exc):
                raise ConflictError(
                    "The benchmark changed while you were editing it; reload and try again",
                    detail={"benchmark_id": bench["benchmark_id"]},
                ) from exc
            raise
        return updated

    def _item(self, bench: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "pk": self._pk(bench["benchmark_id"]),
            "sk": META_SK,
            GSI1_PK: listing(BENCH_PARTITION, self.tenant),
            GSI1_SK: bench["created_at"],
            "version": bench["version"],
            "bench": ddb_items.dump_json(dict(bench)),
        }

    def cells(self, benchmark_id: str) -> dict[str, dict[str, Any]]:
        """Each dispatched cell's last result, by cell key: of its current attempt, so
        nothing for one retried and not sent again yet."""
        # The cells first: a retry made in between leaves a cell to send, which is harmless
        # (Updraft starts a run key once), and never shows a superseded job as the current.
        found = self._results(benchmark_id, CELL_PREFIX)
        return _current_cells(found, self._results(benchmark_id, RETRY_PREFIX))

    def records(self, benchmark_id: str) -> dict[str, dict[str, Any]]:
        """The cells' last results, the retried ones' superseded jobs (:func:`superseded`) and
        each run's record (:func:`run_state_key`): what the rules about a run that may have
        started read."""
        # The runs last: a run seen here with no cells is one still being sent, or lost.
        found = self._results(benchmark_id, CELL_PREFIX)
        retried = self._results(benchmark_id, RETRY_PREFIX)
        return {
            **_current_cells(found, retried),
            **retried,
            **self._results(benchmark_id, RUN_PREFIX),
        }

    def supersede(
        self, benchmark_id: str, key: str, before: list[dict[str, Any]], entry: Mapping[str, Any]
    ) -> bool:
        """Add ``entry`` to a cell's superseded jobs (``key`` its :func:`retry_key`), which
        makes its next attempt the current one. One write, so a cell is never half retried.
        ``False`` when the cell was retried since ``before`` was read."""
        entries = [*before, dict(entry)]
        unchanged = Attr("retries").eq(len(before)) if before else Attr("pk").not_exists()
        try:
            self._table.put_item(
                Item={
                    "pk": self._pk(benchmark_id),
                    "sk": key,
                    "retries": len(entries),
                    "result": ddb_items.dump_json(
                        {"superseded": entries, "transport": contract.TRANSPORT, "at": _now()}
                    ),
                },
                ConditionExpression=unchanged,
            )
        except ClientError as exc:
            if _condition_failed(exc):
                return False
            raise
        return True

    def superseded_jobs(self, benchmark_id: str) -> set[str]:
        """The ids of every job of the bench that a retry superseded."""
        return {
            job_id
            for retried in self._results(benchmark_id, RETRY_PREFIX).values()
            for entry in retried.get("superseded") or []
            for job_id in entry["job_ids"]
        }

    def without_superseded(self, jobs: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        """``jobs``, of any benchmarks or none, without those a retry superseded. Only a job on
        its bench's source is one: another stack's can have the same id."""

        def key(job: Mapping[str, Any]) -> tuple[Any, Any, Any]:
            return (job.get("tags") or {}).get("benchmark_id"), job.get("stack"), job.get("job_id")

        jobs = list(jobs)
        gone = {
            (name, self.source(name), job_id)
            for name in {key(job)[0] for job in jobs} - {None}
            for job_id in self.superseded_jobs(name)
        }
        return [job for job in jobs if key(job) not in gone]

    def put_sync(self, benchmark_id: str, job_id: str, result: Mapping[str, Any]) -> None:
        """Record what asking Updraft about a dispatched job found, in place of the last."""
        self._table.put_item(
            Item={
                "pk": self._pk(benchmark_id),
                "sk": f"{SYNC_PREFIX}{job_id}",
                "result": ddb_items.dump_json({**result, "at": _now()}),
            }
        )

    def source(self, benchmark_id: str) -> str | None:
        """The Updraft stack the bench's jobs are on, once known."""
        item = self._table.get_item(
            Key={"pk": self._pk(benchmark_id), "sk": SOURCE_SK}, ConsistentRead=True
        ).get("Item")
        return item["stack"] if item else None

    def claim_source(self, benchmark_id: str, stack: str, *, by: str | None = None) -> str:
        """Record the bench's source unless it has one; returns the one on record. ``by`` is
        who confirmed it, when Updraft itself did not."""
        try:
            self._table.put_item(
                Item={
                    "pk": self._pk(benchmark_id),
                    "sk": SOURCE_SK,
                    "stack": stack,
                    "at": _now(),
                    **({"confirmed_by": by} if by else {}),
                },
                ConditionExpression=Attr("pk").not_exists(),
            )
        except ClientError as exc:
            if not _condition_failed(exc):
                raise
            return self.source(benchmark_id) or stack
        return stack

    def syncs(self, benchmark_id: str) -> dict[str, dict[str, Any]]:
        """What asking about each dispatched job last found, by job id."""
        found = self._results(benchmark_id, SYNC_PREFIX)
        return {key.removeprefix(SYNC_PREFIX): result for key, result in found.items()}

    def _results(self, benchmark_id: str, prefix: str) -> dict[str, dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        start: dict[str, Any] | None = None
        while True:
            kwargs: dict[str, Any] = {
                "KeyConditionExpression": Key("pk").eq(self._pk(benchmark_id))
                & Key("sk").begins_with(prefix),
                "ConsistentRead": True,
            }
            if start is not None:
                kwargs["ExclusiveStartKey"] = start
            response = self._table.query(**kwargs)
            for item in response.get("Items") or []:
                found[item["sk"]] = ddb_items.parse_json(item.get("result"), default={}) or {}
            start = response.get("LastEvaluatedKey")
            if not start:
                return found

    def claim_run(
        self,
        benchmark_id: str,
        key: str,
        record: Mapping[str, Any],
        seen: Mapping[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Take a run for this dispatch, before any request of it: its record, written with
        a new ``claim``. ``seen`` is the record as last read (``None``: there was none).
        ``None`` when another dispatch has the run, or changed its record since."""
        if seen is not None and (seen.get("claimed_until") or 0) > self._clock():
            return None
        claimed = {
            **record,
            "claim": secrets.token_hex(8),
            "claimed_until": self._clock() + RUN_CLAIM_SECONDS,
        }
        if seen is None:
            unchanged = Attr("pk").not_exists()
        elif seen.get("claim"):
            unchanged = Attr("claim").eq(seen["claim"])
        else:
            unchanged = Attr("claim").not_exists()
        try:
            self._put_run(benchmark_id, key, claimed, ConditionExpression=unchanged)
        except ClientError as exc:
            if _condition_failed(exc):
                return None
            raise
        return claimed

    def start_run(
        self, benchmark_id: str, key: str, record: Mapping[str, Any], base_sha: str | None
    ) -> None:
        """Record that Updraft accepted a run, and give up the claim. Unconditional: it is
        true whoever has the run by now."""
        started = {**record, "state": STARTED, "base_sha": base_sha}
        self._put_run(
            benchmark_id, key, {**started, "claim": secrets.token_hex(8), "claimed_until": 0}
        )

    def release_run(self, benchmark_id: str, key: str, claimed: Mapping[str, Any]) -> None:
        """Give up a claim, the run's record otherwise as it was; nothing when it is no
        longer this dispatch's. A claim that cannot be given up runs out by itself."""
        with contextlib.suppress(ClientError, BotoCoreError):
            self._put_run(
                benchmark_id,
                key,
                {**claimed, "claimed_until": 0},
                ConditionExpression=Attr("claim").eq(claimed["claim"]),
            )

    def clear_run(self, benchmark_id: str, key: str, claimed: Mapping[str, Any]) -> None:
        """Remove a run's record, unless another dispatch has taken the run since."""
        try:
            self._table.delete_item(
                Key={"pk": self._pk(benchmark_id), "sk": key},
                ConditionExpression=Attr("claim").eq(claimed["claim"]),
            )
        except ClientError as exc:
            if not _condition_failed(exc):
                raise

    def _put_run(
        self, benchmark_id: str, key: str, record: Mapping[str, Any], **condition: Any
    ) -> None:
        item = {
            "pk": self._pk(benchmark_id),
            "sk": key,
            "claim": record["claim"],
            "result": ddb_items.dump_json(
                {**record, "transport": contract.TRANSPORT, "at": _now()}
            ),
        }
        self._table.put_item(Item=item, **condition)

    def put_cell(self, benchmark_id: str, key: str, result: Mapping[str, Any]) -> dict[str, Any]:
        """Record how dispatching a cell went; returns what is on record for it. A cell
        whose job was dispatched keeps that result: a refusal another dispatch was given
        says nothing of it."""
        item = {
            "pk": self._pk(benchmark_id),
            "sk": key,
            "result": ddb_items.dump_json(
                {**result, "transport": contract.TRANSPORT, "at": _now()}
            ),
        }
        if dispatched(result):
            self._table.put_item(Item={**item, "dispatched": True})
            return dict(result)
        try:
            self._table.put_item(Item=item, ConditionExpression=Attr("dispatched").not_exists())
        except ClientError as exc:
            if not _condition_failed(exc):
                raise
            stored = self._table.get_item(
                Key={"pk": item["pk"], "sk": key}, ConsistentRead=True
            ).get("Item")
            kept = ddb_items.parse_json((stored or {}).get("result"), default={}) or {}
            return {k: v for k, v in kept.items() if k not in ("transport", "at")}
        return dict(result)


def _current_cells(
    found: Mapping[str, dict[str, Any]], retried: Mapping[str, Mapping[str, Any]]
) -> dict[str, dict[str, Any]]:
    """Of every stored attempt of the cells, each cell's current one, under the cell's own
    key."""
    current = {key: result for key, result in found.items() if ATTEMPT_CELL.fullmatch(key) is None}
    for key, entry in retried.items():
        cell = CELL_PREFIX + key.removeprefix(RETRY_PREFIX)
        current.pop(cell, None)
        latest = found.get(cell + _attempt_suffix(len(entry.get("superseded") or [])))
        if latest is not None:
            current[cell] = latest
    return current


def _is_stack(value: Any) -> bool:
    """Whether an answer names the Updraft stack it is from, as its jobs' events do."""
    return isinstance(value, str) and bool(STACK_PATTERN.fullmatch(value))


def _condition_failed(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


# --------------------------------------------------------------------------- #
# Running
# --------------------------------------------------------------------------- #


def maybe_pinned(result: Mapping[str, Any]) -> bool:
    """Whether Updraft may have taken a request whose answer never came, so its trial may be
    pinned to a commit Nimbus has not heard: no answer or a 5xx, now or on an earlier attempt
    (``unheard``), and no base named since. A later refusal, a 429 included, only describes
    the later request, so ``unheard`` stays until an answer names the base."""
    status = result.get("status")
    unanswered = status is None or (isinstance(status, int) and status >= 500)
    return (unanswered or bool(result.get("unheard"))) and not result.get("base_sha")


def _runs(done: Mapping[str, Mapping[str, Any]], bench: Mapping[str, Any]) -> set[RunId]:
    """Every run of the bench: each task and trial, and each of their retries."""
    return {
        run_id(task["id"], trial, attempt)
        for task, team, trial in cells(bench)
        for attempt in range(attempt_of(done, task["id"], team, trial) + 1)
    } | {(t["id"], trial) for t in bench["tasks"] for trial in range(1, bench["trials"] + 1)}


def run_of(done: Mapping[str, Mapping[str, Any]], task_id: str, team: str, trial: int) -> RunId:
    """The run a cell's current attempt is part of."""
    return run_id(task_id, trial, attempt_of(done, task_id, team, trial))


def run_record(
    done: Mapping[str, Mapping[str, Any]], task_id: str, trial: int, attempt: int = 0
) -> Mapping[str, Any]:
    """What is on record of a run. A retry not sent yet has the config of the trial's first
    run, when that is known: it takes that job's place, so it runs what that job ran."""
    record = done.get(run_state_key(task_id, trial, attempt))
    if record is not None or not attempt:
        return record or {}
    first = done.get(run_state_key(task_id, trial)) or {}
    if first.get("config_version") is None:
        return {}
    return {key: first.get(key) for key in ("config_version", "single_agent_teams")}


def started(done: Mapping[str, Mapping[str, Any]], bench: Mapping[str, Any]) -> set[RunId]:
    """The runs (:data:`RunId`) Updraft has pinned to a commit and config: one of
    their requests was accepted, whatever became of each team. ``done`` is
    :meth:`BenchStore.records`, here and below."""
    return {
        run
        for run in _runs(done, bench)
        if (done.get(run_state_key(*run)) or {}).get("state") == STARTED
    } | {
        run_of(done, task["id"], team, trial)
        for task, team, trial in cells(bench)
        if (result := done.get(cell_key(task["id"], team, trial))) is not None
        and (dispatched(result) or result.get("base_sha"))
    }


def keeps_config(done: Mapping[str, Mapping[str, Any]], bench: Mapping[str, Any]) -> set[RunId]:
    """The runs whose config no longer changes: :func:`started`, those that may have and
    whose every request names the version the first did, and the retries of one
    (:func:`run_record`)."""
    return started(done, bench) | {
        run
        for run in _runs(done, bench)
        if run_record(done, *run).get("config_version") is not None
    }


def maybe_started(done: Mapping[str, Mapping[str, Any]], bench: Mapping[str, Any]) -> set[RunId]:
    """The runs Updraft has pinned or may have: :func:`started`, those on record as sent
    (written before the request, so a crash after it counts), and those with a request that
    went unanswered (:func:`maybe_pinned`) or conflicted with a pin. The active config says
    nothing of these."""
    return (
        started(done, bench)
        | {run for run in _runs(done, bench) if run_state_key(*run) in done}
        | {
            run_of(done, task["id"], team, trial)
            for task, team, trial in cells(bench)
            if (result := done.get(cell_key(task["id"], team, trial))) is not None
            and (maybe_pinned(result) or result.get("disposition") == "team_run_conflict")
        }
    )


def _task_base(done: Mapping[str, Mapping[str, Any]], bench: Mapping[str, Any], task_id: str):
    """The commit a task's teams start from: the one it pins, else the first Updraft named
    for it, if any."""
    task = next((t for t in bench["tasks"] if t["id"] == task_id), None)
    if task is not None and pinned_base(task):
        return pinned_base(task)
    for _, team, trial in (c for c in cells(bench) if c[0]["id"] == task_id):
        base = (done.get(cell_key(task_id, team, trial)) or {}).get("base_sha")
        if base:
            return base
    for trial in range(1, bench["trials"] + 1):
        # Accepted, and its cells were never recorded.
        base = (done.get(run_state_key(task_id, trial)) or {}).get("base_sha")
        if base:
            return base
    for _, team, trial in (c for c in cells(bench) if c[0]["id"] == task_id):
        # Every cell retried, and dispatched before runs were recorded.
        for entry in superseded(done, task_id, team, trial):
            if entry.get("base_sha"):
                return entry["base_sha"]
    return None


def _stuck_trial(
    done: Mapping[str, Mapping[str, Any]], bench: Mapping[str, Any], task_id: str
) -> int | None:
    """The first trial of a task with no known base whose request may have been taken
    unheard (:func:`maybe_pinned`, or a run on record as sent), else ``None``."""
    if _task_base(done, bench, task_id) is not None:
        return None
    for task, team, trial in cells(bench):
        result = done.get(cell_key(task_id, team, trial))
        if task["id"] == task_id and (
            (result is not None and maybe_pinned(result)) or run_state_key(task_id, trial) in done
        ):
            return trial
    return None


def require_team_runs(bench: Mapping[str, Any], done: Mapping[str, Mapping[str, Any]]) -> None:
    """Refuse a bench from before team runs, or with a cell of one."""
    # A cell is recorded only after Updraft answers, so a bench with no cells may still
    # have had requests taken; only the mark it was created with says it never did.
    if bench.get("transport") != contract.TRANSPORT or any(
        result.get("transport") != contract.TRANSPORT for result in done.values()
    ):
        raise ConflictError(
            contract.LEGACY_RESUME[0].upper() + contract.LEGACY_RESUME[1:],
            detail={"benchmark_id": bench["benchmark_id"], "reason": "legacy_transport"},
        )


def run_bench(
    bench: Mapping[str, Any],
    store: BenchStore,
    updraft: UpdraftClient,
    *,
    batch: int = DISPATCH_BATCH,
    pass_id: str | None = None,
    budget: float = DISPATCH_BUDGET_SECONDS,
    blocked: Mapping[str, list[dict[str, Any]]] | None = None,
    catalog: Mapping[str, Any] | None = None,
    done: Mapping[str, Mapping[str, Any]] | None = None,
    until_full: bool = False,
) -> dict[str, Any]:
    """Send up to ``batch`` team runs, one per task and trial, of the teams not yet
    dispatched there; record how each team went.

    A cell Updraft refused is recorded and tried again later: the refusal may have been
    fixed meanwhile. Within one *pass* (``pass_id``, one press of Run) a cell is tried once.
    Requests with a cell never sent come before those that only retry refused ones. The
    requests of one task are sent in turn, so each carries the commit the first answer
    named. No request starts after ``budget`` seconds; the cells left count in
    ``remaining``.

    Until a task's base is known, a request with no answer may still have pinned its trial
    to a commit Nimbus never heard (:func:`maybe_pinned`). Sending another trial then could
    start it from a later commit, and a retry carrying that commit would conflict with the
    first pin. So the task is held: only the unanswered trial is replayed, with the same tags
    and no base, until an answer names the commit. Held cells count in ``held``, not
    ``remaining``: they wait for a later pass, as do those of a run another dispatch is
    sending now. A task that pins its base is never held:
    every request names that commit.

    A team Updraft cannot run (``invalid_team``) is refused alone, with Updraft's reason:
    the request's other teams are sent again without it (:meth:`UpdraftClient.dispatch`).

    ``catalog`` is the one ``blocked`` was worked out from: a run not started yet names its
    config version, so Updraft runs exactly what was checked, and so does every later
    request of that run. ``done`` is the :meth:`BenchStore.records` it was worked out from,
    read here when left out. Each run is on record before its first request (module docstring).

    ``blocked`` maps a cell key to why it may not be dispatched now (its task's hidden
    tests not validated, its team has no enabled agent, ...): those cells are neither sent
    nor recorded, and are listed in ``blocked`` with their reasons; every other cell goes
    as usual.

    ``until_full`` is for a caller that keeps calling until every job has started, however
    long Updraft takes to have room. Updraft throttles a job it has no room for and keeps
    nothing of it, so a throttled cell then stays in the pass: it counts in ``remaining``,
    not ``refused``, and the next call sends it again. Once Updraft says it is full, no more
    requests start (nor, for a team whose own agents are, more of that team's), and
    ``capacity`` gives the ``reason`` and how many ``jobs`` wait: call again, with the same
    pass, in a minute or more. A request Updraft did not answer (or answered 5xx) is no
    refusal either: its cells wait too, with ``reason`` ``updraft_unavailable``, and are sent
    again under the same run key, base and config. ``batch`` does not apply; ``budget`` does.
    """
    blocked = blocked or {}
    if not bench["teams"] or not bench["tasks"]:
        raise BadRequestError("Add at least one team and one task before running")
    deadline = updraft.clock() + budget
    done = store.records(bench["benchmark_id"]) if done is None else done
    # Before anything is sent.
    require_team_runs(bench, done)
    #: A task, a trial, which attempt of it, and the teams: one team run.
    Request = tuple[dict[str, Any], int, int, list[str]]
    fresh: list[list[Request]] = []
    retry: list[list[Request]] = []
    held = 0
    for task in bench["tasks"]:
        requests: list[tuple[Request, bool]] = []
        for trial in range(1, bench["trials"] + 1):
            # The teams retried as often as each other are one run, under one run key.
            attempts: dict[int, tuple[list[str], bool]] = {}
            for team in bench["teams"]:
                if cell_key(task["id"], team, trial) in blocked:
                    continue
                result = done.get(cell_key(task["id"], team, trial))
                if result is None or (
                    not dispatched(result)
                    and (
                        pass_id is None
                        or result.get("pass") != pass_id
                        or (until_full and (contract.waits(result) or result.get("waiting")))
                    )
                ):
                    attempt = attempt_of(done, task["id"], team, trial)
                    teams, unsent = attempts.get(attempt, ([], False))
                    attempts[attempt] = ([*teams, team], unsent or result is None)
            requests += [
                ((task, trial, attempt, teams), unsent)
                for attempt, (teams, unsent) in sorted(attempts.items())
            ]
        stuck = _stuck_trial(done, bench, task["id"])
        if stuck is None:
            for request, unsent in requests:
                (fresh if unsent else retry).append([request])
            continue
        # The unanswered trial goes first, and the task's other requests only behind it,
        # in one unit: they go out once its replay names the base.
        first = [r for r, _ in requests if r[1] == stuck]
        if not first:
            # Already replayed in this pass: the rest wait for the next one.
            held += sum(
                not dispatched(done.get(cell_key(task["id"], team, trial)) or {})
                for _, team, trial in (c for c in cells(bench) if c[0]["id"] == task["id"])
                if trial != stuck and cell_key(task["id"], team, trial) not in blocked
            )
            continue
        unit = first + [r for r, _ in requests if r[1] != stuck]
        (fresh if any(unsent for _, unsent in requests) else retry).append(unit)
    # A batch takes a prefix, so a held task's unit is never sent without its replay first.
    todo = [request for unit in fresh + retry for request in unit]
    chosen = todo if until_full else todo[:batch]
    #: With ``until_full``: why no job of any team can start now, and the teams none of whose can.
    full: list[str | None] = []
    full_teams: set[str] = set()
    sent_before = maybe_started(done, bench)
    pinned = started(done, bench)
    config_kept = pinned | {
        run for run in _runs(done, bench) if len(run) > 2 and run_record(done, *run)
    }
    by_task: dict[str, list[Request]] = {}
    for request in chosen:
        by_task.setdefault(request[0]["id"], []).append(request)

    def one_task(requests: list[Request]) -> tuple[list[dict[str, Any]], int]:
        out: list[dict[str, Any]] = []
        busy = 0
        base = _task_base(done, bench, requests[0][0]["id"])
        for n, (task, trial, attempt, teams) in enumerate(requests):
            if updraft.clock() >= deadline or full:
                break
            teams = [team for team in teams if team not in full_teams]
            if not teams:
                if base is None:
                    # Its later trials would go out before this one named the task's base.
                    break
                continue
            run_key = run_state_key(task["id"], trial, attempt)
            seen = done.get(run_key)
            run = run_id(task["id"], trial, attempt)
            fresh = run not in sent_before
            record = seen or {
                # Not fresh: sent before runs were recorded, on a config nobody wrote down.
                "state": STARTED if run in pinned else ATTEMPTED,
                "config_version": config_version(catalog) if fresh else None,
                "single_agent_teams": single_agent_pools(catalog) if fresh else None,
                # A retry's is the one its trial first ran on.
                **run_record(done, *run),
            }
            claimed = store.claim_run(bench["benchmark_id"], run_key, record, seen)
            if claimed is None:
                # Another dispatch is sending it, maybe on another config: a later pass reads
                # what became of it. Until the task's base is known, its other trials wait too.
                busy += len(teams)
                if base is None:
                    return out, busy + sum(len(later) for *_, later in requests[n + 1 :])
                continue
            try:
                base, stop = send_run(out, task, trial, attempt, teams, base, claimed, fresh)
            finally:
                # Does nothing once the run was recorded as started, or removed.
                store.release_run(bench["benchmark_id"], run_key, claimed)
            if stop:
                # This trial may be pinned to a commit not heard yet: hold the task's
                # other trials until a replay names it.
                return out, busy + sum(len(later) for *_, later in requests[n + 1 :])
        return out, busy

    def send_run(
        out: list[dict[str, Any]],
        task: dict[str, Any],
        trial: int,
        attempt: int,
        teams: list[str],
        base: str | None,
        record: dict[str, Any],
        fresh: bool,
    ) -> tuple[str | None, bool]:
        """Send one claimed run and record how it went, in ``out`` too. The task's base as
        known now, and whether its other trials must wait for it."""
        run_key = run_state_key(task["id"], trial, attempt)
        version = record.get("config_version")
        #: Whether the run is on the config its trial first ran on, whatever is published now.
        kept = run_id(task["id"], trial, attempt) in config_kept
        refused_key: AppError | None = None
        try:
            answer = updraft.dispatch(
                dispatch_body(bench, task, teams, trial, base, version, attempt),
                deadline=deadline,
                resend=not until_full,
            )
        except AppError as exc:
            accepted = getattr(exc, "accepted", None)
            if accepted is None:
                if fresh and not getattr(exc, "unheard", False):
                    store.clear_run(bench["benchmark_id"], run_key, record)
                raise
            # The key was refused only once the run had started: recorded, then raised.
            answer, refused_key = accepted, exc
        status = answer.get("status")
        #: No answer about any team's job (those taken out were answered before it).
        outage = until_full and (status is None or status >= 500)
        if until_full:
            if outage:
                full.append(contract.UNAVAILABLE)
            elif status == 429:
                full.append(None)
            for run in answer.get("runs") or []:
                if run.get("status") != 429:
                    continue
                if run.get("reason") == contract.TEAM_REASON:
                    full_teams.add(run["team"])
                else:
                    full.append(run.get("reason"))
        if answer.get("status") == 200:
            store.start_run(bench["benchmark_id"], run_key, record, answer.get("base_sha"))
        #: Set when the jobs just started are on another stack than the bench's others.
        elsewhere: str | None = None
        if (stack := answer.get("stack")) and any(
            dispatched(run) for run in answer.get("runs") or []
        ):
            source = store.claim_source(bench["benchmark_id"], stack)
            if source != stack:
                elsewhere = (
                    f"Dispatched to the Updraft stack {stack}, but this bench's jobs are on "
                    f"{source}: this job's result will not count"
                )
        free = fresh and nothing_started(answer)
        #: Sent before with no answer known: what is refused now says nothing of that.
        lost = not fresh and record.get("state") == ATTEMPTED
        unknown = base is None
        base = base or answer.get("base_sha")
        runs = {run["team"]: run for run in answer.get("runs") or []}
        rejected = answer.get("rejected") or {}
        for team in teams:
            if team in (answer.get("unsent") or ()):
                # No time to send it without the rejected one: it stays in `remaining`.
                continue
            earlier = done.get(cell_key(task["id"], team, trial))
            unheard = (
                lost or maybe_pinned(answer) or (earlier is not None and maybe_pinned(earlier))
            )
            if team in rejected:
                accepted = answer.get("base_sha")
                message = refusal_message(
                    rejected[team].get("message"),
                    started=bool(accepted) or kept or (version is not None and not free),
                )
                result = {
                    "status": rejected[team]["status"],
                    "disposition": rejected[team]["disposition"],
                    "job_id": None,
                    "team": team,
                    **({"message": message} if message else {}),
                    # The others were accepted: the run is pinned for this team too.
                    **({"base_sha": accepted} if accepted else {}),
                }
                if not accepted and unheard:
                    result["unheard"] = True
            elif answer.get("status") == 200:
                run = runs.get(team) or {"status": None, "disposition": "not_answered"}
                result = {
                    "status": run.get("status"),
                    "disposition": run.get("disposition"),
                    "job_id": run.get("job_id"),
                    "base_sha": answer.get("base_sha"),
                    **({"reason": run["reason"]} if run.get("reason") else {}),
                    **({"message": elsewhere} if elsewhere and dispatched(run) else {}),
                }
            else:
                result = {
                    "status": answer.get("status"),
                    "disposition": answer.get("disposition"),
                    "job_id": None,
                    **({"team": answer["team"]} if answer.get("team") else {}),
                    **(
                        {"message": str(answer["message"])[:MAX_MESSAGE]}
                        if answer.get("message")
                        else {}
                    ),
                }
                if unheard:
                    result["unheard"] = True
                if outage:
                    # It says nothing of the job, which waits as before, on the base it had.
                    result["waiting"] = True
                    if (earlier or {}).get("base_sha"):
                        result["base_sha"] = earlier["base_sha"]
            if pass_id:
                result["pass"] = pass_id
            if attempt:
                result["attempt"] = attempt
            result = store.put_cell(
                bench["benchmark_id"], cell_key(task["id"], team, trial, attempt), result
            )
            out.append({"task_id": task["id"], "team": team, "trial": trial, **result})
        if free:
            # Last: until here a crash leaves the run counted as possibly started.
            store.clear_run(bench["benchmark_id"], run_key, record)
        if refused_key is not None:
            raise refused_key
        return base, unknown and any(r.get("unheard") for r in out if r["trial"] == trial)

    with ThreadPoolExecutor(max_workers=DISPATCH_CONCURRENCY) as pool:
        answers = list(pool.map(one_task, by_task.values()))
    results = [{k: v for k, v in r.items() if k != "pass"} for rs, _ in answers for r in rs]
    stopped = sum(n for _, n in answers)
    held += stopped
    left = sum(len(teams) for *_, teams in todo) - len(results) - stopped
    waiting = [r for r in results if until_full and (contract.waits(r) or r.get("waiting"))]
    left += len(waiting)
    answer: dict[str, Any] = {
        "benchmark_id": bench["benchmark_id"],
        "sent": [r for r in results if dispatched(r)],
        "refused": [r for r in results if not dispatched(r) and r not in waiting],
        "remaining": left,
        "held": held,
        "total": len(cells(bench)),
    }
    if waiting or (left and (full or full_teams)):
        reason = next((r for r in full if r), None)
        if not full and full_teams:
            reason = contract.TEAM_REASON
        # A team's own limit (or a job another request is starting) leaves the others going:
        # only when nothing else is left to send is it what the caller waits for.
        if full or updraft.clock() < deadline:
            answer["capacity"] = {"reason": reason, "jobs": left}
    if blocked:
        answer["blocked"] = [
            {"task_id": task["id"], "team": team, "trial": trial, "reasons": reasons}
            for task, team, trial in cells(bench)
            if (reasons := blocked.get(cell_key(task["id"], team, trial))) is not None
            and not dispatched(done.get(cell_key(task["id"], team, trial)) or {})
        ]
    return answer


def progress(bench: Mapping[str, Any], store: BenchStore) -> dict[str, int]:
    """How many of the bench's cells have been dispatched, refused, or not sent yet."""
    done = store.cells(bench["benchmark_id"])
    counts = {"dispatched": 0, "refused": 0, "unsent": 0}
    for task, team, trial in cells(bench):
        result = done.get(cell_key(task["id"], team, trial))
        key = "unsent" if result is None else "dispatched" if dispatched(result) else "refused"
        counts[key] += 1
    return counts


# --------------------------------------------------------------------------- #
# The report's tag table
# --------------------------------------------------------------------------- #


def tag_summary(report: Mapping[str, Any], task_tags: Mapping[str, list[str]]) -> dict[str, Any]:
    """Each tag's success, merge-ready and hidden-test pass rate per arm, counted from the
    report's task results as the report counts an arm: decided trials."""
    arms = list(report.get("arms") or [])
    tags: dict[str, dict[str, Any]] = {}
    for task in report.get("tasks") or []:
        for tag in task_tags.get(task.get("task_id")) or []:
            entry = tags.setdefault(
                tag, {"tasks": 0, "counts": {arm: [0, 0, 0, 0, 0, 0] for arm in arms}}
            )
            entry["tasks"] += 1
            for arm in arms:
                result = (task.get("results") or {}).get(arm) or {}
                counts = entry["counts"][arm]
                for trial in result.get("trials") or [result]:
                    if trial.get("outcome") not in ("success", "failure"):
                        continue
                    counts[0] += trial["outcome"] == "success"
                    counts[1] += 1
                    if trial.get("merge_ready") is not None:
                        counts[2] += bool(trial["merge_ready"])
                        counts[3] += 1
                    if trial.get("hidden_tests_passed") is not None:
                        counts[4] += bool(trial["hidden_tests_passed"])
                        counts[5] += 1
    return {
        tag: {
            "tasks": entry["tasks"],
            "arms": {
                arm: {
                    "success_rate": _rate(counts[0], counts[1]),
                    "merge_ready_rate": _rate(counts[2], counts[3]),
                    "hidden_test_pass_rate": _rate(counts[4], counts[5]),
                }
                for arm, counts in entry["counts"].items()
            },
        }
        for tag, entry in sorted(tags.items())
    }


def _rate(successes: int, trials: int) -> dict[str, Any] | None:
    """A rate in the report's own shape, or ``None`` with nothing to count."""
    interval = wilson(successes, trials)
    if interval is None:
        return None
    return {
        "rate": successes / trials,
        "interval": list(interval),
        "successes": successes,
        "trials": trials,
    }
