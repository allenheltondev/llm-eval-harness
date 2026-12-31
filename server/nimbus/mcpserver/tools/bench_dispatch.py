"""Bench tools that build, preflight and dispatch benchmarks (#134).

Each tool is one of the ``/benches`` or ``/suites`` routes, called in-process as the
key's user (:mod:`nimbus.mcpserver.backend`), so the safety design is the route's own:

- ``POST /benches/{benchmark_id}/preflight`` writes and dispatches nothing. It answers what
  a dispatch would send and may cost, and its blockers and warnings. It informs; it does
  not gate the dispatch.
- ``POST /benches/{benchmark_id}/dispatch`` sends cells in time-budgeted batches: the
  caller calls again with the same ``pass`` while ``remaining``. A pass tries each cell
  once (one Updraft had no room for goes again on later calls, ``until_full``), and
  Updraft starts one job per cell however often it is sent (a cell is a benchmark, task,
  team and trial).

:func:`dispatch_bench` calls that route until nothing remains or this request's own time
is nearly spent (:data:`REQUEST_LIMIT_SECONDS`), then says to call again.

The one tool that makes Updraft spend is ``bench:write``: it is the only scope that
reaches it (:data:`SPENDING_TOOLS`). The Updraft key is the stack's configuration, read
by the route; no tool takes it.

``retry_bench_cell`` sends nothing: it supersedes finished jobs, so that the next
:func:`dispatch_bench` sends their cells again. It decides which jobs a ranking counts, so it is
listed with the tools that write evidence.

Grading evidence is written by two ``bench:write`` tools (:data:`EVIDENCE_TOOLS`):
``validate_bench`` and ``grade_bench``, which have the stack run the hidden tests itself, on
machines of its own. A validation missing its report includes a command output tail
(:mod:`nimbus.agentjobs.validation_runs`, :mod:`nimbus.agentjobs.grade_runs`).
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Annotated, Any, Literal
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field

from nimbus.agentjobs import updraft as contract
from nimbus.agentjobs.benches import DISPATCH_BUDGET_SECONDS
from nimbus.agentjobs.benchmark import MAX_TRIALS
from nimbus.agentjobs.fixture_store import hashes
from nimbus.agentjobs.retries import MAX_CELLS_PER_RETRY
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
#: The tools that write the evidence a ranking rests on, or choose which jobs it counts. Only
#: ``bench:write`` too.
EVIDENCE_TOOLS: tuple[str, ...] = (
    "validate_bench",
    "grade_bench",
    "retry_bench_cell",
    "replace_bench_fixture",
)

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
SingleAgentTeams = Annotated[
    bool | None,
    Field(
        default=None,
        description="Optional: every team must be one enabled agent (a fixed model); a "
        "team that is not is refused at dispatch.",
    ),
]
#: A benchmark's trials: the stored bench's own limit.
Trials = Annotated[
    int | None, Field(default=None, ge=1, le=MAX_TRIALS, description="Trials per cell (1).")
]


class GradingSpec(BaseModel):
    """What a task's hidden tests run in."""

    model_config = ConfigDict(extra="forbid")

    image: str = Field(
        description="The container image grading runs in, pinned by digest (name@sha256:<64 hex>)."
    )
    runtime: Literal["docker", "podman"] | None = Field(default=None, description="docker.")
    network: str | None = Field(default=None, description="The container network (none).")


class HiddenTestsSpec(BaseModel):
    """How a task's hidden tests are run: never their content."""

    model_config = ConfigDict(extra="forbid")

    command: str = Field(
        description="The command that runs them; it starts from hidden files or calls the "
        "test runner directly."
    )
    report: str = Field(description="The JUnit XML report the command writes.")
    expected_total: int = Field(description="A pass needs exactly this many test cases.")


class BenchTask(BaseModel):
    """One task: an issue in the benchmark repository every team is given, optionally with
    its grading fixture (named by id only)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(description="The task's id (letters, digits, '_', '.', '-').")
    issue: int = Field(description="The issue number in the benchmark repository.")
    tags: list[str] | None = Field(default=None, description="Optional report tags.")
    base: str | None = Field(
        default=None,
        description="Optional: the full 40-character commit every team starts from. Required "
        "with a grading fixture.",
    )
    grading: GradingSpec | None = Field(
        default=None, description="Optional: this task's own grading, over the bench's."
    )
    hidden_tests: HiddenTestsSpec | None = Field(
        default=None,
        description="Optional grading fixture: with it, base and stored_fixture are required.",
    )
    stored_fixture: str | None = Field(
        default=None,
        description="The id of the task's fixture kept in Nimbus: its hidden tests, reference "
        "and faults (list_bench_fixtures).",
    )


class CellRef(BaseModel):
    """One cell of a bench."""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1, max_length=64, description="The task's id.")
    team: str = Field(min_length=1, max_length=64, description="The team (the report's arm).")
    trial: int = Field(ge=1, le=MAX_TRIALS, description="The trial, from 1.")


class FixtureFile(BaseModel):
    """One file of a grading fixture, as text or, when it is not UTF-8 text, base64."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(
        description="hidden/<path in the repository>, reference.patch or faults/<name>.patch."
    )
    text: str | None = Field(
        default=None,
        description="The file's exact text, final newline included (a patch needs one).",
    )
    content_base64: str | None = Field(
        default=None, description="Instead of text: the file's bytes, for one that is not text."
    )
    executable: bool = Field(default=False, description="Whether the file is executable.")


def fixture_files(given: list[FixtureFile]) -> dict[str, dict[str, Any]]:
    """The upload the route takes. A refusal says what is wrong and where, and quotes
    nothing: what it was given is a hidden test."""
    found: dict[str, dict[str, Any]] = {}
    for index, file in enumerate(given):
        if (file.text is None) == (file.content_base64 is None):
            raise ToolError(f"files.{index}: give exactly one of text and content_base64")
        if file.path in found:
            raise ToolError(f"files.{index}: an earlier file has the same path")
        content = file.content_base64
        if content is None:
            try:
                content = base64.b64encode(str(file.text).encode()).decode()
            except UnicodeEncodeError:
                raise ToolError(
                    f"files.{index}: its text is not valid Unicode; send content_base64"
                ) from None
        found[file.path] = {"content": content, "executable": file.executable}
    return found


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
        grading: Annotated[
            GradingSpec | None,
            Field(
                default=None,
                description="Optional: the digest-pinned image graded "
                "tasks share (a task may name its own).",
            ),
        ] = None,
        single_agent_teams: SingleAgentTeams = None,
    ) -> Any:
        spec = {
            "workflow": workflow,
            "repository": repository,
            "benchmark_id": benchmark_id,
            "trials": trials,
            "actor": actor,
            "grading": grading.model_dump(exclude_none=True) if grading else None,
            "single_agent_teams": single_agent_teams,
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
            "changes nothing. A team that is not a pool in Updraft's catalog, or none of "
            "whose agents is enabled, is refused. Dispatches nothing."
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
            "tags. A task may pin its base commit and carry a grading fixture (base, "
            "stored_fixture, hidden_tests, grading): ids, SHAs and commands only, never test "
            "content; a partial fixture is refused naming what is missing, and a fixture is "
            "changed later only by replace_bench_fixture. A graded task is dispatched "
            "only once validate_bench has an ok validation of "
            "exactly its fixture. If one is "
            "refused, the ones before it are kept and the error says which. Dispatches nothing."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )

    async def upload_bench_fixture(
        files: Annotated[
            list[FixtureFile],
            Field(min_length=1, description="Every file of the fixture, in one call."),
        ],
        label: Annotated[
            str | None,
            Field(default=None, max_length=100, description="Optional: a name to list it by."),
        ] = None,
    ) -> Any:
        given = fixture_files(files)
        kept = await backend.request(
            "POST", _path("fixtures"), json={"label": label, "files": given}
        )
        return {**kept, "sha256": hashes(given)}

    registrar.register(
        "upload_bench_fixture",
        upload_bench_fixture,
        title="Upload a grading fixture",
        description=(
            "Keep one task's hidden tests in Nimbus: hidden/** (files at repository-relative "
            "paths, laid over the checkout), reference.patch (the known-good solution, as a patch "
            "of the task's base) and, optionally, faults/*.patch (broken solutions the tests must "
            "fail). At most 3.5 MB in all. Returns the fixture's id, which a task names as "
            "stored_fixture, with counts and each file's SHA-256: compare those with the "
            "originals', since one changed character is another fixture. The same files again are "
            "the same fixture. No tool reads the content back. You see "
            "the hidden tests by sending them, so do not use this from an agent or model session "
            "that takes part in the benchmark. `nimbus bench fixture push` uploads a directory "
            "without that. Runs and dispatches nothing."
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
            "blockers and its warnings, and for graded tasks whether each is validated. "
            "Writes and dispatches nothing. A team Updraft has no pool for, or with no enabled "
            "agent (named with its disabled agents), is a blocker, and dispatch_bench will "
            "not send its cells, except in a task and trial that may have started: Updraft "
            "checks those against the config they started with. A blocker of a "
            "graded or pinned bench (an "
            "unvalidated fixture, an unusable base, an unlabeled issue, a team that is not "
            "one agent when required) is a cell dispatch_bench will refuse. Before "
            "dispatching, show the user the cells to send, the cost estimate and every "
            "blocker and warning, and ask them to confirm; then call dispatch_bench."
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
        blocked: list[Any] = []
        answer: dict[str, Any] = {}
        calls = 0
        while True:
            try:
                answer = await backend.request(
                    "POST",
                    _path("benches", benchmark_id, "dispatch"),
                    json={"pass": pass_id, "until_full": True},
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
            # The same blocked cells on every call: the last answer says which still are.
            blocked = list(answer.get("blocked") or [])
            progressed = answer.get("sent") or answer.get("refused")
            elapsed = clock() - started
            room = REQUEST_LIMIT_SECONDS - DISPATCH_BUDGET_SECONDS - DISPATCH_CALL_SLACK_SECONDS
            if (
                not answer.get("remaining")
                or answer.get("capacity")
                or not progressed
                or elapsed > room
            ):
                break
        remaining = answer.get("remaining") or 0
        held = answer.get("held") or 0
        result: dict[str, Any] = {
            "benchmark_id": answer.get("benchmark_id", benchmark_id),
            "pass": pass_id,
            "sent": sent,
            "refused": refused,
            "remaining": remaining,
            # Cells waiting for an unanswered trial of their task to name its base, or that
            # another dispatch is sending.
            "held": held,
            "total": answer.get("total"),
            "calls": calls,
            "done": remaining == 0 and not held and not blocked,
        }
        if blocked:
            # Refused before Updraft, each with its reasons: never sent, no override.
            result["blocked"] = blocked
        capacity = answer.get("capacity")
        if remaining and capacity:
            result["capacity"] = capacity
            result["next"] = (
                f"{remaining} cells wait for room on Updraft: "
                f"{contract.throttle_words(capacity.get('reason'))}. Updraft does not queue them: "
                "they start only when sent again. Wait about 5 minutes (jobs take minutes to "
                "hours), then call this tool again with benchmark_id "
                f"{benchmark_id!r} and pass_id {pass_id!r}, and so on until done. For a long "
                f"benchmark, `nimbus bench suite dispatch {benchmark_id}` on a machine that "
                "stays on does this by itself."
            )
        elif remaining:
            result["next"] = (
                f"{remaining} cells remain in this pass: call this tool again with "
                f"benchmark_id {benchmark_id!r} and pass_id {pass_id!r} (this result's pass). "
                "It is safe to repeat and never sends a cell twice."
            )
        elif held:
            result["next"] = (
                f"{held} cells wait for a trial whose request got no answer, or are being sent by "
                "another dispatch: a new pass, a minute from now, settles them. Call this "
                f"tool again with benchmark_id {benchmark_id!r}, without pass_id, and without "
                "idempotency_key or with a new one."
            )
        elif blocked:
            result["next"] = (
                f"{len(blocked)} cells were not sent: each one's reasons say why (hidden "
                "tests not validated for exactly the task's fixture, a pinned base Updraft "
                "cannot use, an issue without the team run label, a team Updraft has no "
                "pool for or with no enabled agent, a team that is not one agent). "
                "Fix the cause (for a validation: validate_bench), then call this tool again "
                "with benchmark_id "
                f"{benchmark_id!r} and without pass_id. There is no override."
            )
        elif refused:
            result["next"] = (
                "Updraft refused some cells (see each one's disposition and message). A "
                "message that says to run the team in a new benchmark means a retry here "
                "cannot help: Updraft keeps the config the task and trial started with. "
                "For the others, once the cause is fixed, retry only them in a new "
                "pass: call this tool again with benchmark_id "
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
            "pass. When capacity is in the result, Updraft is running as many jobs as it may: "
            "the rest wait to be sent again, so call again after a few minutes, not at once. "
            "Repeating is safe: Updraft starts one job per cell however often it is "
            "sent, and a finished pass sends nothing. To retry refused cells, start a new "
            "pass: omit pass_id, and omit idempotency_key or use a new one. Cells the "
            "preflight blocks (a team with no enabled agent or no pool, a graded "
            "task with no ok validation of its fixture, an "
            "unusable pinned base, an unlabeled issue, a team that is not one agent when "
            "the bench requires it) are refused and listed in blocked with their reasons; "
            "the rest still go. A task that pins its base names it in every request. If "
            "Updraft rejects this stack's API key or its scope, dispatching cannot work until "
            "an admin sets a valid key under Settings: tell the user, do not retry. The "
            "Updraft key is never an argument."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )

    async def retry_bench_cell(
        benchmark_id: BenchmarkId,
        reason: Annotated[
            str,
            Field(
                min_length=1,
                max_length=2000,
                description="Why these jobs say nothing of their agent; kept with each and shown "
                "in the report.",
            ),
        ],
        task_id: Annotated[
            str | None,
            Field(default=None, min_length=1, max_length=64, description="One cell: its task."),
        ] = None,
        team: Annotated[
            str | None,
            Field(default=None, min_length=1, max_length=64, description="One cell: its team."),
        ] = None,
        trial: Annotated[
            int | None,
            Field(default=None, ge=1, le=MAX_TRIALS, description="One cell: its trial, from 1."),
        ] = None,
        cells: Annotated[
            list[CellRef] | None,
            Field(
                default=None,
                min_length=1,
                max_length=MAX_CELLS_PER_RETRY,
                description="Several cells at once, in place of task_id, team and trial.",
            ),
        ] = None,
        force: Annotated[
            bool,
            Field(
                description="Also replace a job that was graded, or that succeeded with a "
                "submission. Only when the user asks for exactly that: the report shows it."
            ),
        ] = False,
        idempotency_key: IdempotencyKey = None,
    ) -> Any:
        one = (task_id, team, trial)
        if cells is not None and any(part is not None for part in one):
            raise ToolError("Give either task_id, team and trial, or cells, not both")
        if cells is None and any(part is None for part in one):
            raise ToolError("Name the cell with all of task_id, team and trial, or give cells")
        named = (
            [cell.model_dump() for cell in cells]
            if cells is not None
            else [{"task_id": task_id, "team": team, "trial": trial}]
        )
        answer = await backend.request(
            "POST",
            _path("benches", benchmark_id, "retry"),
            json={"cells": named, "reason": reason, "force": force},
            idempotency_key=idempotency_key,
        )
        counts = answer["counts"]
        steps = []
        if counts["refused"]:
            steps.append(
                f"{counts['refused']} cells were not retried: each one's code and message say why."
            )
        if counts["superseded"] or counts["already_requested"]:
            steps.append(
                "Nothing was dispatched. Call preflight_bench, show the user the cells and cost, "
                f"then call dispatch_bench with benchmark_id {benchmark_id!r}, without pass_id, "
                "and without idempotency_key or with a new one: it sends the retried cells that "
                "are still to go, with any others the bench has not sent."
            )
        answer["next"] = " ".join(steps)
        return answer

    registrar.register(
        "retry_bench_cell",
        retry_bench_cell,
        title="Retry cells of a bench",
        description=(
            "Set aside the finished job of one cell (task_id, team, trial) or of several "
            "(cells), so that the next dispatch_bench sends exactly those cells again as new "
            "jobs. For a job the infrastructure failed, such as a provider's usage cap that "
            "stopped it after seconds at no cost, not for a result one would rather not have: "
            "ask the user which cells, and why. The old job is superseded, with the reason and "
            "time: get_bench_report keeps listing it (superseded_jobs) and counts it in no "
            "rate, pair or ranking. Only a job that failed or left no submission is retried; one "
            "graded, or that succeeded, needs force. Each cell has a limited number of retries "
            "(max_retries). Answers per cell: superseded, already_requested or refused, with "
            "why. Repeating a request is safe: a cell whose retry is still to be sent, or is "
            "running, is left as it is. Dispatches nothing itself."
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
        single_agent_teams: SingleAgentTeams = None,
    ) -> Any:
        spec: dict[str, Any] = {
            "benchmark_id": benchmark_id,
            "trials": trials,
            "actor": actor,
            "single_agent_teams": single_agent_teams,
        }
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
            "Create a new benchmark of a stored suite version's tasks on the given teams, "
            "each an Updraft pool with an enabled agent. "
            "Its tasks keep their grading fixtures and pinned bases, and the version's "
            "grading. Dispatches nothing: then preflight_bench and dispatch_bench."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )

    # ----------------------------------------------------------------------- #
    # Grading evidence
    # ----------------------------------------------------------------------- #

    async def validate_bench(
        benchmark_id: BenchmarkId,
        task_id: Annotated[
            str | None,
            Field(
                default=None,
                min_length=1,
                max_length=64,
                description="Only this task (default: every task with hidden tests).",
            ),
        ] = None,
        rerun: Annotated[
            bool,
            Field(
                description="Start over the tasks whose last validation failed. Leave it out "
                "to follow a validation: a call without it repeats none, except a retry already "
                "asked for that did not fit in that call (not_started)."
            ),
        ] = False,
    ) -> Any:
        body: dict[str, Any] = {"rerun": rerun}
        if task_id is not None:
            body["task_id"] = task_id
        answer = await backend.request(
            "POST", _path("benches", benchmark_id, "validate"), json=body
        )
        counts = answer["counts"]
        if counts.get("not_started"):
            answer["next"] = (
                f"{counts['not_started']} tasks were not started in this call: call this tool "
                "again with the same arguments, without rerun. A retry asked for with rerun is "
                "remembered for them."
            )
        elif counts.get("queued") or counts.get("running"):
            answer["next"] = (
                "Validations take minutes. Call this tool again in a minute or two, with the "
                "same arguments and without rerun, until no task is queued or running."
            )
        elif counts.get("failed"):
            answer["next"] = (
                "Each failed task names its failing_gate and error. Fixtures are not edited: "
                "one that is wrong is corrected, uploaded with upload_bench_fixture and named "
                "as stored_fixture by a new task or bench, or by replace_bench_fixture when "
                "jobs already ran (fixture_retired: the fixture was in "
                "a git repository, which is no longer supported, and is uploaded too). When "
                "the cause was not the fixture (a credential, an image pull, a runner that "
                "stopped), fix it and call this tool again with rerun true."
            )
        else:
            answer["next"] = "Every task asked for is validated: call preflight_bench."
        return answer

    registrar.register(
        "validate_bench",
        validate_bench,
        title="Validate a bench's hidden tests",
        description=(
            "Qualify a bench's hidden tests on this stack, with no CLI, docker or credential "
            "of your own: for each graded task, on a machine started for it and in the task's "
            "pinned image with no network: the fixture "
            "is not retrievable from the benchmark repository, a hidden test fails by "
            "assertion on base, the reference passes exactly expected_total, both the same on "
            "every repeat, and every fault is caught. Answers at once: each task is validated, "
            "queued, running, failed (with failing_gate and error) or not_started; call again "
            "to follow it. An ok is recorded as evidence, and "
            "preflight_bench stops blocking the task; a failure records no evidence. A task "
            "already validated for exactly its fixture runs nothing, and concurrent calls "
            "start one run. For no_report, output_tail includes untrusted test output. "
            "Calls no model and dispatches nothing."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )

    async def sync_bench(
        benchmark_id: BenchmarkId,
        task_id: Annotated[
            str | None,
            Field(
                default=None,
                min_length=1,
                max_length=64,
                description="Only this task's jobs (default: every task).",
            ),
        ] = None,
    ) -> Any:
        body = {"task_id": task_id} if task_id is not None else {}
        answer = await backend.request("POST", _path("benches", benchmark_id, "sync"), json=body)
        if answer["error"] is not None:
            answer["next"] = f"Updraft could not be asked: {answer['error']}. Tell the user."
        elif answer["not_asked"]:
            answer["next"] = "There was no time for the not_asked jobs: call this again."
        elif answer["ingestion"]["waiting"]:
            answer["next"] = answer["ingestion"]["message"]
        elif not answer["ingestion"].get("unverified_note"):
            answer["next"] = "Every dispatched job is on record: call grade_bench."
        if note := answer["ingestion"].get("unverified_note"):
            answer["next"] = f"{answer['next']} {note}" if answer.get("next") else note
        return answer

    async def confirm_bench_source(
        benchmark_id: BenchmarkId,
        stack: Annotated[
            str,
            Field(
                min_length=1,
                max_length=128,
                description="The Updraft stack, one of ingestion's unverified_stacks, as the "
                "user named it.",
            ),
        ],
    ) -> Any:
        answer = await backend.request(
            "POST", _path("benches", benchmark_id, "source"), json={"stack": stack}
        )
        answer["next"] = "Call grade_bench."
        return answer

    async def grade_bench(
        benchmark_id: BenchmarkId,
        task_id: Annotated[
            str | None,
            Field(
                default=None,
                min_length=1,
                max_length=64,
                description="Only this task's jobs (default: every task with hidden tests).",
            ),
        ] = None,
        rerun: Annotated[
            bool,
            Field(
                description="Start over the jobs whose last grading failed. Leave it out to "
                "follow a grading."
            ),
        ] = False,
        regrade_reason: Annotated[
            str | None,
            Field(
                default=None,
                min_length=1,
                max_length=2000,
                description="Grade the stale jobs again, and why; stored with each new grade. "
                "Only when the user asks for it: it replaces grades on record (their history is "
                "kept). Other grades are never replaced.",
            ),
        ] = None,
        after: Annotated[
            str | None,
            Field(
                default=None,
                min_length=1,
                max_length=512,
                description="The last answer's next_after, to look into the jobs beyond it.",
            ),
        ] = None,
    ) -> Any:
        body: dict[str, Any] = {"rerun": rerun}
        if regrade_reason is not None:
            body["regrade_reason"] = regrade_reason
        if after is not None:
            body["after"] = after
        if task_id is not None:
            body["task_id"] = task_id
        answer = await backend.request("POST", _path("benches", benchmark_id, "grade"), json=body)
        counts = answer["counts"]
        if not answer["jobs"]:
            answer["next"] = "No job of these tasks has finished yet: call this again when one has."
        elif counts.get("queued") or counts.get("running") or counts.get("not_started"):
            answer["next"] = (
                "Grading takes minutes, and a grade is recorded only when this tool is called "
                "after it is ready. Call it again in a minute or two, with the same arguments, "
                "until no job is queued, running or not_started"
                + (" (without rerun)." if not counts.get("not_started") else ".")
            )
        elif answer.get("next_after"):
            answer["next"] = (
                "Nothing here is waiting on a machine, but there are jobs this call did not look "
                "into: call it again with after set to next_after."
            )
        elif counts.get("not_validated"):
            answer["next"] = "Some tasks have no ok validation: call validate_bench, then this."
        elif counts.get("failed"):
            answer["next"] = (
                "Each failed job names its error and has no grade. When its cause is fixed (a "
                "credential, an image pull, a runner that stopped), call this again with rerun "
                "true. fixture_retired has no such cause: the task's fixture was in a git "
                "repository, which is no longer supported. A new bench with it uploaded, as "
                "stored_fixture, can be graded."
            )
        elif counts.get("stale"):
            answer["next"] = (
                "The stale jobs passed other test cases than their task's validation now names, "
                "and the report does not count them. Ask the user whether to grade them again; "
                "if so, call this with a regrade_reason."
            )
        elif counts.get("not_looked_into"):
            answer["next"] = (
                "That was the last of the jobs. The ones before after are as the earlier calls "
                "said: once those are graded, or their failures are accounted for, call "
                "get_bench_report."
            )
        else:
            answer["next"] = "Every finished job is graded: call get_bench_report."
        if answer["ingestion"].get("unverified_note"):
            answer["next"] += " " + answer["ingestion"]["unverified_note"]
            if answer["sync"].get("error"):
                answer["next"] += f" Updraft could not be asked: {answer['sync']['error']}."
        if answer["ingestion"]["waiting"]:
            answer["next"] += " " + answer["ingestion"]["message"]
            if "if_finished_in_updraft" in answer["ingestion"]:
                answer["next"] += (
                    " If Updraft shows them finished and sync_bench does not fetch them, tell "
                    "the user its error and what ingestion's if_finished_in_updraft says; "
                    "dispatching again would not help."
                )
        return answer

    async def replace_bench_fixture(
        benchmark_id: BenchmarkId,
        task_id: Annotated[str, Field(min_length=1, max_length=64)],
        stored_fixture: Annotated[
            str,
            Field(
                pattern=r"^[0-9a-f]{64}$",
                description="The corrected fixture's id, from upload_bench_fixture.",
            ),
        ],
        reason: Annotated[
            str,
            Field(
                min_length=1,
                max_length=2000,
                description="What was wrong with the old tests. Kept and shown in every report.",
            ),
        ],
        hidden_tests: Annotated[
            HiddenTestsSpec | None,
            Field(
                default=None,
                description="Only when the command, report or test count changed too "
                "(default: the task's own).",
            ),
        ] = None,
    ) -> Any:
        body: dict[str, Any] = {
            "task_id": task_id,
            "stored_fixture": stored_fixture,
            "reason": reason,
        }
        if hidden_tests is not None:
            body["hidden_tests"] = hidden_tests.model_dump(exclude_none=True)
        answer = await backend.request("POST", _path("benches", benchmark_id, "fixture"), json=body)
        answer["next"] = (
            "This task's earlier grades no longer count. Call grade_bench with this task_id until "
            "every job is graded, then get_bench_report. A merge decided on the old grades stays "
            "as recorded: tell the user, and record another only as they decide."
        )
        return answer

    registrar.register(
        "replace_bench_fixture",
        replace_bench_fixture,
        title="Replace a task's faulty hidden tests",
        description=(
            "Grade a task of a bench by a corrected fixture, when its hidden tests were at fault. "
            "Only when the user asks for it. For every arm alike, on the same base commit and "
            "image. The new fixture must already have an ok validation for them: validate it on "
            "another bench first. The task's grades stop counting until grade_bench grades the "
            "same heads again. The old fixture, the reason and every old grade are kept, and "
            "reports say the tests were replaced. Dispatches nothing, and changes no job or "
            "merge decision."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )
    registrar.register(
        "sync_bench",
        sync_bench,
        title="Fetch a bench's finished jobs from Updraft",
        description=(
            "Ask Updraft about each dispatched job of the bench that has no result on this "
            "stack, and store the finished ones (outcome, pull request and head, cost, "
            "duration), as their Job Finished event would have been. For cells that stay "
            "pending though Updraft shows their jobs finished. Answers in counts, with "
            "ingestion naming what is still missing and why. Only jobs this bench dispatched, "
            "and only what Updraft itself answers. Calls no model and dispatches nothing; "
            "grade_bench does the same before it grades."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )
    registrar.register(
        "confirm_bench_source",
        confirm_bench_source,
        title="Confirm which Updraft stack a bench ran on",
        description=(
            "Record the Updraft stack a bench was dispatched to, so that its jobs on record can "
            "be graded. Only when ingestion says unverified and sync_bench cannot settle it, as "
            "for jobs older than the 30 days Updraft keeps them, and only with the stack the "
            "user names: never choose it yourself, even when there is one. It cannot be changed "
            "afterwards. Takes no result: the stack must be one that sent stored jobs of this "
            "bench's dispatches."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )
    registrar.register(
        "grade_bench",
        grade_bench,
        title="Grade a bench's finished jobs",
        description=(
            "Run each finished job's code against its task's hidden tests on this stack, with "
            "no CLI, docker or credential of your own, on a "
            "MicroVM per job, in the task's pinned image with no network. Answers at once: each "
            "job is graded (with its grade), queued, running, failed (with error), not_started, "
            "not_validated, or stale (it passed other test cases than the validation now names); "
            "call again to follow it and to record the grades that are ready. "
            "A job that left no pull request is graded not-run (no_submission), which counts as "
            "not passed. It first asks Updraft about the dispatched jobs with no result here, as "
            "sync_bench does; ingestion names those still missing, and why. "
            "A grade on record is replaced only when stale and a regrade_reason is given. "
            "The answer holds statuses and counts, never test content. "
            "Calls no model and dispatches nothing."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )
