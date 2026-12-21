"""Bench tools that build, preflight and dispatch benchmarks (#134).

Each tool is one of the ``/benches`` or ``/suites`` routes, called in-process as the
key's user (:mod:`nimbus.mcpserver.backend`), so the safety design is the route's own:

- ``POST /benches/{benchmark_id}/preflight`` writes and dispatches nothing. It answers what
  a dispatch would send and may cost, and its blockers and warnings. It informs; it does
  not gate the dispatch.
- ``POST /benches/{benchmark_id}/dispatch`` sends cells in time-budgeted batches: the
  caller calls again with the same ``pass`` while ``remaining``. A pass tries each cell
  once, and Updraft starts one job per cell however often it is sent (a cell is a
  benchmark, task, team and trial).

:func:`dispatch_bench` calls that route until nothing remains or this request's own time
is nearly spent (:data:`REQUEST_LIMIT_SECONDS`), then says to call again.

The one tool that makes Updraft spend is ``bench:write``: it is the only scope that
reaches it (:data:`SPENDING_TOOLS`). The Updraft key is the stack's configuration, read
by the route; no tool takes it.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Annotated, Any, Literal
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field

from nimbus.agentjobs.benches import DISPATCH_BUDGET_SECONDS
from nimbus.agentjobs.benchmark import MAX_TRIALS
from nimbus.mcpserver.shared import (
    READ,
    WRITE,
    IdempotencyKey,
    ToolContext,
    ToolError,
    deployed_table,
    updraft_connected,
)

if TYPE_CHECKING:
    from nimbus.mcpserver.server import ScopedRegistrar

API = "/api/v1"

#: The tools that can make Updraft run something that costs money: a benchmark job.
#: Only ``bench:write`` reaches them.
SPENDING_TOOLS: tuple[str, ...] = ("dispatch_bench",)

#: How long one MCP request may take in all: the Lambda behind CloudFront and API Gateway
#: is cut off at about 30 seconds; this leaves room for the MCP exchange around the tool.
REQUEST_LIMIT_SECONDS = 27.0
#: How far past :data:`DISPATCH_BUDGET_SECONDS` one dispatch call may run: a cell started
#: just before the route's deadline gets at least a second, then its result is stored.
DISPATCH_CALL_SLACK_SECONDS = 3.0
#: Tasks one ``add_bench_tasks`` call adds (each is one route call).
MAX_TASKS_PER_CALL = 50

#: The clock the time budget is measured on (replaced in tests).
clock: Callable[[], float] = time.monotonic


def _path(*parts: str) -> str:
    """An API path with each caller-given part escaped, so no id can leave its segment."""
    return API + "".join(f"/{quote(part, safe='')}" for part in parts)


def _requires_bench_stack(ctx: ToolContext) -> bool:
    """Benches live in the deployed table and are built against Updraft's catalog."""
    return deployed_table(ctx) and updraft_connected(ctx)


# --------------------------------------------------------------------------- #
# Arguments
# --------------------------------------------------------------------------- #

BenchmarkId = Annotated[
    str,
    Field(
        min_length=1,
        max_length=64,
        description="The benchmark's id (create_bench or launch_bench_suite returns it).",
    ),
]
PassId = Annotated[
    str | None,
    Field(
        default=None,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$",
        description=(
            "The dispatch pass to continue. Leave it out to start one (the result returns "
            "its id); pass the returned id to continue it."
        ),
    ),
]
#: A benchmark's trials: the stored bench's own limit.
Trials = Annotated[
    int | None, Field(default=None, ge=1, le=MAX_TRIALS, description="Trials per cell (1).")
]


class BenchTask(BaseModel):
    """One task: an issue in the benchmark repository every team is given."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(description="The task's id (letters, digits, '_', '.', '-').")
    issue: int = Field(description="The issue number in the benchmark repository.")
    tags: list[str] | None = Field(default=None, description="Optional report tags.")


# --------------------------------------------------------------------------- #
# Building a bench
# --------------------------------------------------------------------------- #


def register(registrar: ScopedRegistrar, ctx: ToolContext) -> None:
    backend = ctx.backend

    async def create_bench(
        workflow: Annotated[str, Field(description="One of the repository's workflows.")],
        benchmark_id: Annotated[
            str | None, Field(default=None, description="Optional id; one is made if left out.")
        ] = None,
        trials: Trials = None,
        actor: Annotated[
            str | None,
            Field(
                default=None,
                description="The GitHub login runs are dispatched as: one of the workflow's "
                "actors in the catalog. May be left out when the workflow has exactly one.",
            ),
        ] = None,
        repository: Annotated[
            str | None,
            Field(
                default=None,
                description="owner/name of the repository the benchmark runs in. May be "
                "left out when Updraft has only one.",
            ),
        ] = None,
    ) -> Any:
        spec = {
            "workflow": workflow,
            "repository": repository,
            "benchmark_id": benchmark_id,
            "trials": trials,
            "actor": actor,
        }
        body = {key: value for key, value in spec.items() if value is not None}
        return await backend.request("POST", _path("benches"), json=body)

    registrar.register(
        "create_bench",
        create_bench,
        title="Create a bench",
        description=(
            "Create a new, empty benchmark (a bench) on one of the workflows of one of "
            "Updraft's repositories. Then add teams "
            "(add_bench_team) and tasks (add_bench_tasks), preflight_bench, and "
            "dispatch_bench. Dispatches nothing."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )

    async def add_bench_team(
        benchmark_id: BenchmarkId,
        name: Annotated[
            str, Field(description="The Updraft team (pool) to compare, e.g. sonnet-high.")
        ],
    ) -> Any:
        return await backend.request(
            "POST", _path("benches", benchmark_id, "teams"), json={"name": name}
        )

    registrar.register(
        "add_bench_team",
        add_bench_team,
        title="Add a team to a bench",
        description=(
            "Add an Updraft team (a pool; a one-agent team is a fixed model) to a bench as "
            "an arm; it runs every task on the next dispatch. Adding the same team again "
            "changes nothing. The name is not checked here, so an unknown one is "
            "only refused when dispatched. Dispatches nothing."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )

    async def add_bench_tasks(
        benchmark_id: BenchmarkId,
        tasks: Annotated[
            list[BenchTask],
            Field(min_length=1, max_length=MAX_TASKS_PER_CALL, description="Tasks to add."),
        ],
    ) -> Any:
        added: list[str] = []
        bench: Any = None
        for task in tasks:
            try:
                bench = await backend.request(
                    "POST",
                    _path("benches", benchmark_id, "tasks"),
                    json=task.model_dump(exclude_none=True),
                )
            except ToolError as exc:
                kept = f"Added {', '.join(added)}; " if added else "Nothing was added; "
                raise ToolError(
                    f"Task {task.id} was refused: {exc}. {kept}fix that task and call "
                    "add_bench_tasks again with it and the tasks after it."
                ) from exc
            added.append(task.id)
        return {"added": added, "bench": bench}

    registrar.register(
        "add_bench_tasks",
        add_bench_tasks,
        title="Add tasks to a bench",
        description=(
            "Add tasks (an issue, optionally tags) to a bench, in order; every team runs each "
            "on the next dispatch. Sending a task that is already there only updates its "
            "tags. If one is refused, the ones before it are kept and the error says which. "
            "Dispatches nothing."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )

    # ----------------------------------------------------------------------- #
    # Preflight and dispatch
    # ----------------------------------------------------------------------- #

    async def preflight_bench(benchmark_id: BenchmarkId) -> Any:
        return await backend.request("POST", _path("benches", benchmark_id, "preflight"))

    registrar.register(
        "preflight_bench",
        preflight_bench,
        title="Preflight a bench",
        description=(
            "What dispatching a bench now would send (cells per team), whether its workflow "
            "and actor are still allowed, what it may cost (estimates from each team's past "
            "jobs), its "
            "blockers and its warnings. Writes and dispatches nothing. Before dispatching, "
            "show the user the cells to send, the cost estimate and every blocker and "
            "warning, and ask them to confirm; then call dispatch_bench."
        ),
        annotations=READ,
        requires=_requires_bench_stack,
    )

    async def dispatch_bench(
        benchmark_id: BenchmarkId,
        pass_id: PassId = None,
        idempotency_key: IdempotencyKey = None,
    ) -> dict[str, Any]:
        if pass_id is None:
            # A retried request with the same key continues the same pass: nothing is
            # sent twice. Without a key, a fresh pass.
            pass_id = (
                "mcp-" + hashlib.sha256(idempotency_key.encode()).hexdigest()[:20]
                if idempotency_key
                else f"mcp-{secrets.token_hex(10)}"
            )
        started = clock()
        sent: list[Any] = []
        refused: list[Any] = []
        answer: dict[str, Any] = {}
        calls = 0
        while True:
            try:
                answer = await backend.request(
                    "POST",
                    _path("benches", benchmark_id, "dispatch"),
                    json={"pass": pass_id},
                    idempotency_key=idempotency_key,
                )
            except ToolError as exc:
                if not calls:
                    raise
                raise ToolError(
                    f"{exc} ({len(sent)} cells were sent and {len(refused)} refused in pass "
                    f"{pass_id} before this; none is ever sent twice.)"
                ) from exc
            calls += 1
            sent.extend(answer.get("sent") or [])
            refused.extend(answer.get("refused") or [])
            progressed = answer.get("sent") or answer.get("refused")
            elapsed = clock() - started
            room = REQUEST_LIMIT_SECONDS - DISPATCH_BUDGET_SECONDS - DISPATCH_CALL_SLACK_SECONDS
            if not answer.get("remaining") or not progressed or elapsed > room:
                break
        remaining = answer.get("remaining") or 0
        held = answer.get("held") or 0
        result: dict[str, Any] = {
            "benchmark_id": answer.get("benchmark_id", benchmark_id),
            "pass": pass_id,
            "sent": sent,
            "refused": refused,
            "remaining": remaining,
            # Cells waiting for an unanswered trial of their task to name its base.
            "held": held,
            "total": answer.get("total"),
            "calls": calls,
            "done": remaining == 0 and not held,
        }
        if remaining:
            result["next"] = (
                f"{remaining} cells remain in this pass: call this tool again with "
                f"benchmark_id {benchmark_id!r} and pass_id {pass_id!r} (this result's pass). "
                "It is safe to repeat and never sends a cell twice."
            )
        elif held:
            result["next"] = (
                f"{held} cells wait for a trial whose request got no answer: a new pass replays "
                "it and then sends them. Call this tool again with benchmark_id "
                f"{benchmark_id!r}, without pass_id, and without idempotency_key or with a new one."
            )
        elif refused:
            result["next"] = (
                "Updraft refused some cells (see each one's disposition). Once the cause is "
                "fixed, retry only them in a new pass: call this tool again with benchmark_id "
                f"{benchmark_id!r}, without pass_id, and without idempotency_key or with a new "
                "one. Do not reuse this call's idempotency_key: it names this finished pass, "
                "which sends nothing."
            )
        return result

    registrar.register(
        "dispatch_bench",
        dispatch_bench,
        title="Dispatch a bench",
        description=(
            "Send a bench's cells not yet dispatched to Updraft as ordinary jobs tagged with "
            "the benchmark, task, team and trial (one request per task and trial; every job of a "
            "task starts from the same commit). This spends money: only after "
            "preflight_bench, with the user's confirmation of its cells, cost and warnings. "
            "Sends batches until nothing remains or this request's time is nearly spent, "
            "then returns what was sent and refused and how many cells remain; while any "
            "remain, call again with the same benchmark_id and pass_id set to the returned "
            "pass. Repeating is safe: Updraft starts one job per cell however often it is "
            "sent, and a finished pass sends nothing. To retry refused cells, start a new "
            "pass: omit pass_id, and omit idempotency_key or use a new one. If Updraft "
            "rejects this stack's API key or its scope, dispatching cannot work until an "
            "admin sets a valid key under Settings: tell the user, do not retry. The Updraft "
            "key is never an argument."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )

    # ----------------------------------------------------------------------- #
    # Suite versions
    # ----------------------------------------------------------------------- #

    async def launch_bench_suite(
        suite_id: Annotated[str, Field(min_length=1, max_length=64, description="The suite.")],
        workflow: Annotated[str, Field(description="One of the repository's workflows.")],
        teams: Annotated[
            list[str],
            Field(min_length=1, description="The Updraft teams (pools) to compare."),
        ],
        revision: Annotated[
            int | Literal["latest"],
            Field(description="The suite version's revision number, or latest."),
        ] = "latest",
        benchmark_id: Annotated[
            str | None, Field(default=None, description="Optional id; one is made if left out.")
        ] = None,
        trials: Trials = None,
        actor: Annotated[
            str | None,
            Field(
                default=None,
                description="The login runs are dispatched as (default: the workflow's only "
                "allowed actor).",
            ),
        ] = None,
    ) -> Any:
        spec: dict[str, Any] = {"benchmark_id": benchmark_id, "trials": trials, "actor": actor}
        body = {
            "workflow": workflow,
            "teams": teams,
            **{key: value for key, value in spec.items() if value is not None},
        }
        launched = await backend.request(
            "POST",
            _path("suites", suite_id, "revisions", str(revision), "launch"),
            json=body,
        )
        return {
            **launched,
            "next": (
                f"Nothing is dispatched yet. Call preflight_bench with benchmark_id "
                f"{launched.get('benchmark_id')!r}, show the user its cost and warnings, "
                "then dispatch_bench."
            ),
        }

    registrar.register(
        "launch_bench_suite",
        launch_bench_suite,
        title="Launch a suite version",
        description=(
            "Create a new benchmark of a stored suite version's tasks on the given teams. "
            "Dispatches nothing: then preflight_bench and dispatch_bench."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )
