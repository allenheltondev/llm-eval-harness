"""Benchmarks defined on the stack: created, appended to and dispatched from the app.

A *bench* says what a benchmark dispatches: one repository and workflow, its arms (each an
Updraft agent, or Updraft's own routing with none), its tasks (each an issue) and how many
trials of each. It is kept in the shared table so the Benchmarks tab can build one, add to
it and run it from any device, and the report knows every cell dispatched::

    pk  BENCHMARK#{benchmark_id}   sk  META                        the bench, GSI1 BENCHMARK
    pk  BENCHMARK#{benchmark_id}   sk  CELL#{task}#{arm}#{trial}   how dispatching one cell went

Each cell is an ordinary Updraft job, started by ``POST /api/benchmark/jobs`` with this
installation's API key (:mod:`nimbus.agentjobs.updraft`) and tagged
``{benchmarkId, taskId, arm, trial}``. Its ``idempotencyKey`` is built from those four, so
sending a cell twice starts one job. Nothing is pinned or checked before dispatch: whether
the arms of a task ran the same work is read from each job's ``ran`` once it finishes
(:mod:`nimbus.agentjobs.benchmark`).

Appending may add arms and tasks and change a task's tags (they only group tasks in the
report). An arm's agent and a task's issue may not change: the cells already sent under
those names would mean something else.

One dispatch call sends at most :data:`DISPATCH_BATCH` cells and starts none after
:data:`DISPATCH_BUDGET_SECONDS`, each result stored as soon as it is known, so it returns
inside the API's timeout; the app calls again, with the same *pass*, until nothing is left.
A pass tries each cell at most once, so cells Updraft refuses never hold back the rest.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

import httpx
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from nimbus.agentjobs import updraft as contract
from nimbus.agentjobs.benchmark import MAX_ARMS, MAX_CELLS, MAX_TASKS, MAX_TRIALS
from nimbus.agentjobs.compare import wilson
from nimbus.errors import AppError, BadRequestError, ConflictError, NotFoundError
from nimbus.store import ddb_items
from nimbus.store.ddb_items import GSI1_PK, GSI1_SK, META_SK

BENCH_PARTITION = "BENCHMARK"
CELL_PREFIX = "CELL#"
#: A benchmark, task, arm or tag id: what a job's tags carry.
ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
#: The most tags one task may carry.
MAX_TASK_TAGS = 16
#: The most cells one dispatch call sends.
DISPATCH_BATCH = 40
#: How many cells are sent at once.
DISPATCH_CONCURRENCY = 6
#: Waits between attempts of one cell Updraft throttled or could not answer.
DISPATCH_RETRY_SECONDS = (1.0, 3.0)
#: No cell starts after this long in one call, so the call ends inside the API's timeout.
DISPATCH_BUDGET_SECONDS = 20.0
#: How long one attempt at one cell may take.
DISPATCH_ATTEMPT_SECONDS = 10.0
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


def bench_key(benchmark_id: str) -> str:
    return f"{BENCH_PARTITION}#{benchmark_id}"


def cell_key(task_id: str, arm: str, trial: int) -> str:
    return f"{CELL_PREFIX}{task_id}#{arm}#{trial}"


def idempotency_key(benchmark_id: str, task_id: str, arm: str, trial: int) -> str:
    """One cell's key at Updraft: the same cell always starts the same one job. The ids
    hold no ``/``, so the key is unambiguous."""
    return f"{benchmark_id}/{task_id}/{arm}/{trial}"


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
        "That workflow is not a benchmark workflow in Updraft's published config",
        detail={"workflow": workflow},
    )


def _names(agents: Iterable[Mapping[str, Any]]) -> set[str]:
    return {str(agent.get("name")) for agent in agents}


# --------------------------------------------------------------------------- #
# Creating and appending
# --------------------------------------------------------------------------- #


def new_bench(spec: Mapping[str, Any], catalog: Mapping[str, Any]) -> dict[str, Any]:
    """A new, empty bench on one of the catalog's workflows."""
    benchmark_id = (
        spec.get("benchmark_id") or f"bench-{datetime.now(UTC):%Y%m%d}-{secrets.token_hex(3)}"
    )
    _id(benchmark_id, "benchmark_id")
    workflow = _workflow(catalog, str(spec.get("workflow")))
    trials = spec.get("trials", 1)
    if type(trials) is not int or not 1 <= trials <= MAX_TRIALS:
        raise BadRequestError(f"trials must be a whole number from 1 to {MAX_TRIALS}")
    now = _now()
    return {
        "benchmark_id": benchmark_id,
        "repository": catalog["repository"],
        "workflow": workflow["id"],
        "trials": trials,
        "arms": {},
        "tasks": [],
        "created_at": now,
        "updated_at": now,
        "version": 0,
    }


def _check_cells(arms: int, tasks: int, trials: int) -> None:
    if arms * tasks * trials > MAX_CELLS:
        raise BadRequestError(
            f"That would be {arms * tasks * trials} jobs; one benchmark holds at most {MAX_CELLS}"
        )


def add_arm(
    bench: dict[str, Any], name: Any, agent: Any, catalog: Mapping[str, Any] | None
) -> dict[str, Any]:
    """The bench with arm ``name`` running ``agent`` (``None``: Updraft's own routing).
    Adding an arm that is already there with the same agent changes nothing; with another
    agent it is refused. With a ``catalog`` the agent must be one of the workflow's
    builders."""
    _id(name, "arm")
    if agent is not None and (not isinstance(agent, str) or not agent.strip()):
        raise BadRequestError("agent must be an Updraft agent's name, or null")
    arms: dict[str, str | None] = dict(bench["arms"])
    if name in arms:
        if arms[name] != agent:
            raise ConflictError(
                "That arm already runs another agent; name a new arm instead",
                detail={"arm": name, "agent": arms[name]},
            )
        return bench
    if catalog is not None and agent is not None:
        builders = _names(_workflow(catalog, bench["workflow"]).get("builders") or [])
        if agent not in builders:
            raise BadRequestError(
                "That agent cannot build for this workflow in Updraft's published config",
                detail={"agent": agent},
            )
    if len(arms) >= MAX_ARMS:
        raise BadRequestError(f"One benchmark holds at most {MAX_ARMS} arms")
    _check_cells(len(arms) + 1, len(bench["tasks"]), bench["trials"])
    arms[name] = agent
    return {**bench, "arms": arms}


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


def add_task(bench: dict[str, Any], raw: Mapping[str, Any]) -> dict[str, Any]:
    """The bench with task ``raw`` added -- or, for a task already there, its tags updated;
    a task already there on another issue is refused."""
    task_id = _id(raw.get("id"), "task id")
    issue = raw.get("issue")
    if type(issue) is not int or issue < 1:
        raise BadRequestError("issue must be the number of an issue in the benchmark repository")
    tags = _task_tags(raw.get("tags"))
    tasks = [dict(task) for task in bench["tasks"]]
    existing = next((task for task in tasks if task["id"] == task_id), None)
    if existing is not None:
        if issue != existing["issue"]:
            raise ConflictError(
                "That task is another issue; add it under a new id",
                detail={"task": task_id, "issue": existing["issue"]},
            )
        existing["tags"] = tags
        return {**bench, "tasks": tasks}
    if len(tasks) >= MAX_TASKS:
        raise BadRequestError(f"One benchmark holds at most {MAX_TASKS} tasks")
    _check_cells(len(bench["arms"]), len(tasks) + 1, bench["trials"])
    tasks.append({"id": task_id, "issue": issue, "tags": tags})
    return {**bench, "tasks": tasks}


# --------------------------------------------------------------------------- #
# The cells, and what Updraft is sent for each
# --------------------------------------------------------------------------- #


def cells(bench: Mapping[str, Any]) -> list[tuple[dict[str, Any], str, int]]:
    """Every task x arm x trial."""
    return [
        (task, arm, trial)
        for task in bench["tasks"]
        for arm in bench["arms"]
        for trial in range(1, bench["trials"] + 1)
    ]


def dispatch_body(
    bench: Mapping[str, Any], task: Mapping[str, Any], arm: str, trial: int
) -> dict[str, Any]:
    """The ``POST /api/benchmark/jobs`` body for one cell."""
    body: dict[str, Any] = {
        "repository": bench["repository"],
        "issue": task["issue"],
        "workflow": bench["workflow"],
        "idempotencyKey": idempotency_key(bench["benchmark_id"], task["id"], arm, trial),
        "tags": {
            "benchmarkId": bench["benchmark_id"],
            "taskId": task["id"],
            "arm": arm,
            "trial": trial,
        },
    }
    agent = bench["arms"][arm]
    if agent:
        body["agent"] = agent
    return body


def dispatched(result: Mapping[str, Any]) -> bool:
    status = result.get("status")
    return isinstance(status, int) and 200 <= status < 300


# --------------------------------------------------------------------------- #
# Updraft
# --------------------------------------------------------------------------- #


class UpdraftClient:
    """Updraft's benchmark routes, sent with this installation's API key. The key never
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

    def catalog(self) -> dict[str, Any]:
        url = f"{self._base}{contract.CATALOG_PATH}"
        try:
            response = self._http.get(url, headers=self._headers(None))
        except httpx.HTTPError as exc:
            raise UpdraftError(f"Updraft could not be reached: {exc}") from exc
        self._check_auth(response, contract.CATALOG_PATH)
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code != 200 or not isinstance(body, dict):
            raise UpdraftError(
                "Updraft did not return its benchmark catalog",
                detail={
                    "status": response.status_code,
                    "disposition": (body or {}).get("disposition"),
                },
            )
        return body

    def dispatch(self, body: Mapping[str, Any], *, deadline: float | None = None) -> dict[str, Any]:
        """One cell; a throttle, a 5xx or no answer is retried, but never past ``deadline``
        (on :attr:`clock`). A ``401``/``403`` about the key stops the pass."""
        url = f"{self._base}{contract.JOBS_PATH}"
        payload = json.dumps(body).encode()
        result: dict[str, Any] = {}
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
            else:
                self._check_auth(response, contract.JOBS_PATH)
                try:
                    answer = response.json()
                except ValueError:
                    answer = {}
                answer = answer if isinstance(answer, dict) else {}
                result = {
                    "status": response.status_code,
                    "disposition": answer.get("disposition") or answer.get("message"),
                    "job_id": answer.get("jobId"),
                }
                if response.status_code != 429 and response.status_code < 500:
                    return result
            if attempt == len(DISPATCH_RETRY_SECONDS):
                break
            wait = DISPATCH_RETRY_SECONDS[attempt]
            if deadline is not None and self.clock() + wait + 1.0 > deadline:
                break
            self._sleep(wait)
        return result


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #


class BenchStore:
    """Benches and their dispatched cells on the shared table."""

    def __init__(self, table: Any) -> None:
        self._table = table

    def get(self, benchmark_id: str) -> dict[str, Any] | None:
        item = self._table.get_item(
            Key={"pk": bench_key(benchmark_id), "sk": META_SK}, ConsistentRead=True
        ).get("Item")
        return ddb_items.parse_json(item.get("bench"), default=None) if item else None

    def require(self, benchmark_id: str) -> dict[str, Any]:
        bench = self.get(benchmark_id)
        if bench is None:
            raise NotFoundError(
                "No benchmark with that id", detail={"benchmark_id": benchmark_id}
            )
        return bench

    def list(self) -> list[dict[str, Any]]:
        response = self._table.query(
            IndexName=ddb_items.GSI1_INDEX_NAME,
            KeyConditionExpression=Key(GSI1_PK).eq(BENCH_PARTITION),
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
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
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
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                raise ConflictError(
                    "The benchmark changed while you were editing it; reload and try again",
                    detail={"benchmark_id": bench["benchmark_id"]},
                ) from exc
            raise
        return updated

    def _item(self, bench: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "pk": bench_key(bench["benchmark_id"]),
            "sk": META_SK,
            GSI1_PK: BENCH_PARTITION,
            GSI1_SK: bench["created_at"],
            "version": bench["version"],
            "bench": ddb_items.dump_json(dict(bench)),
        }

    def cells(self, benchmark_id: str) -> dict[str, dict[str, Any]]:
        """Each dispatched cell's last result, by cell key."""
        found: dict[str, dict[str, Any]] = {}
        start: dict[str, Any] | None = None
        while True:
            kwargs: dict[str, Any] = {
                "KeyConditionExpression": Key("pk").eq(bench_key(benchmark_id))
                & Key("sk").begins_with(CELL_PREFIX)
            }
            if start is not None:
                kwargs["ExclusiveStartKey"] = start
            response = self._table.query(**kwargs)
            for item in response.get("Items") or []:
                found[item["sk"]] = ddb_items.parse_json(item.get("result"), default={}) or {}
            start = response.get("LastEvaluatedKey")
            if not start:
                return found

    def put_cell(self, benchmark_id: str, key: str, result: Mapping[str, Any]) -> None:
        self._table.put_item(
            Item={
                "pk": bench_key(benchmark_id),
                "sk": key,
                "result": ddb_items.dump_json({**result, "at": _now()}),
            }
        )


# --------------------------------------------------------------------------- #
# Running
# --------------------------------------------------------------------------- #


def run_bench(
    bench: Mapping[str, Any],
    store: BenchStore,
    updraft: UpdraftClient,
    *,
    batch: int = DISPATCH_BATCH,
    pass_id: str | None = None,
    budget: float = DISPATCH_BUDGET_SECONDS,
) -> dict[str, Any]:
    """Dispatch up to ``batch`` of the cells not yet dispatched; record how each went.

    A cell Updraft refused (a 4xx) is recorded and tried again later: the refusal may have
    been fixed meanwhile. Within one *pass* (``pass_id``, one press of Run) a cell is tried
    once. Cells never sent come before refused ones. No cell starts after ``budget``
    seconds; those left count in ``remaining``.
    """
    if not bench["arms"] or not bench["tasks"]:
        raise BadRequestError("Add at least one arm and one task before running")
    deadline = updraft.clock() + budget
    done = store.cells(bench["benchmark_id"])
    unsent: list[tuple[dict[str, Any], str, int]] = []
    refused: list[tuple[dict[str, Any], str, int]] = []
    for cell in cells(bench):
        result = done.get(cell_key(cell[0]["id"], cell[1], cell[2]))
        if result is None:
            unsent.append(cell)
        elif not dispatched(result) and (pass_id is None or result.get("pass") != pass_id):
            refused.append(cell)
    todo = unsent + refused

    def one(cell: tuple[dict[str, Any], str, int]) -> dict[str, Any] | None:
        if updraft.clock() >= deadline:
            return None
        task, arm, trial = cell
        result = updraft.dispatch(dispatch_body(bench, task, arm, trial), deadline=deadline)
        recorded = {**result, "pass": pass_id} if pass_id else dict(result)
        store.put_cell(bench["benchmark_id"], cell_key(task["id"], arm, trial), recorded)
        return {"task_id": task["id"], "arm": arm, "trial": trial, **result}

    with ThreadPoolExecutor(max_workers=DISPATCH_CONCURRENCY) as pool:
        results = [r for r in pool.map(one, todo[:batch]) if r is not None]
    return {
        "benchmark_id": bench["benchmark_id"],
        "sent": [r for r in results if dispatched(r)],
        "refused": [r for r in results if not dispatched(r)],
        "remaining": len(todo) - len(results),
        "total": len(cells(bench)),
    }


def progress(bench: Mapping[str, Any], store: BenchStore) -> dict[str, int]:
    """How many of the bench's cells have been dispatched, refused, or not sent yet."""
    done = store.cells(bench["benchmark_id"])
    counts = {"dispatched": 0, "refused": 0, "unsent": 0}
    for task, arm, trial in cells(bench):
        result = done.get(cell_key(task["id"], arm, trial))
        key = "unsent" if result is None else "dispatched" if dispatched(result) else "refused"
        counts[key] += 1
    return counts


# --------------------------------------------------------------------------- #
# The report's tag table
# --------------------------------------------------------------------------- #


def tag_summary(report: Mapping[str, Any], task_tags: Mapping[str, list[str]]) -> dict[str, Any]:
    """Each tag's success and merge-ready rate per arm, counted from the report's task
    results as the report counts an arm: decided trials."""
    arms = list(report.get("arms") or [])
    tags: dict[str, dict[str, Any]] = {}
    for task in report.get("tasks") or []:
        for tag in task_tags.get(task.get("task_id")) or []:
            entry = tags.setdefault(
                tag, {"tasks": 0, "counts": {arm: [0, 0, 0, 0] for arm in arms}}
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
    return {
        tag: {
            "tasks": entry["tasks"],
            "arms": {
                arm: {
                    "success_rate": _rate(counts[0], counts[1]),
                    "merge_ready_rate": _rate(counts[2], counts[3]),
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
