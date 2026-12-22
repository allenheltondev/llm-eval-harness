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

Grading evidence is recorded by ``bench:write`` tools too (:data:`EVIDENCE_TOOLS`):
``record_bench_validation`` and ``record_bench_grades`` store what ``nimbus bench
validate`` / ``bench grade`` produced wherever they ran. They take refs, SHAs, counts and
digests -- never test content, a patch or a grading-remote credential -- and run nothing.
``validate_bench`` has the stack run the validation itself, on a machine of its own, and is
answered in counts, hashes and error names (:mod:`nimbus.agentjobs.validation_runs`).
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Annotated, Any, Literal
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, WithJsonSchema

from nimbus.agentjobs import updraft as contract
from nimbus.agentjobs.benches import DISPATCH_BUDGET_SECONDS
from nimbus.agentjobs.benchmark import MAX_TRIALS
from nimbus.agentjobs.evidence import MAX_GRADES_PER_REQUEST, MAX_JUSTIFICATION, GradeEntry
from nimbus.agentjobs.fixture_store import hashes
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
#: The tools that write grading evidence a ranking rests on. Only ``bench:write`` too.
EVIDENCE_TOOLS: tuple[str, ...] = (
    "validate_bench",
    "grade_bench",
    "record_bench_validation",
    "record_bench_grades",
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
    """Where a task's hidden tests live and run. Never a credential."""

    model_config = ConfigDict(extra="forbid")

    remote: str | None = Field(
        default=None,
        description="The private grading repository's git URL (not the benchmark repository; "
        "no credentials in it): where the hidden tests, reference and faults live. Required "
        "unless every graded task has a stored_fixture.",
    )
    image: str = Field(
        description="The container image grading runs in, pinned by digest (name@sha256:<64 hex>)."
    )
    runtime: Literal["docker", "podman"] | None = Field(default=None, description="docker.")
    network: str | None = Field(default=None, description="The container network (none).")


class FixtureSource(BaseModel):
    """One case of a freeze commit: where it is, never what it holds."""

    model_config = ConfigDict(extra="forbid")

    repo: str = Field(
        description="The private grading repository's git URL (not the benchmark repository; "
        "no credentials in it)."
    )
    commit: str = Field(description="The freeze commit's full 40-character SHA.")
    case_path: str = Field(
        description="The case's directory in that commit: hidden/ (files at repository-relative "
        "paths), reference.patch and faults/*.patch."
    )


class HiddenTestsSpec(BaseModel):
    """A task's hidden tests by ref and commit: never their content. With a fixture_source
    or a stored_fixture, only command, report and expected_total."""

    model_config = ConfigDict(extra="forbid")

    ref: str | None = Field(
        default=None,
        description="The ref in the grading remote, e.g. refs/nimbus/hidden/x-v1. Required, "
        "with sha and paths, unless the task has a fixture_source or a stored_fixture.",
    )
    sha: str | None = Field(default=None, description="The full commit SHA the ref is frozen at.")
    paths: list[str] | None = Field(
        default=None, description="The paths overlaid from that commit."
    )
    command: str = Field(
        description="The command that runs them; it starts from hidden files or calls the "
        "test runner directly."
    )
    report: str = Field(description="The JUnit XML report the command writes.")
    expected_total: int = Field(description="A pass needs exactly this many test cases.")


class BenchTask(BaseModel):
    """One task: an issue in the benchmark repository every team is given, optionally with
    its grading fixture (refs and SHAs only)."""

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
        description="Optional grading fixture: with it, base and one of reference, "
        "fixture_source and stored_fixture are required.",
    )
    fixture_source: FixtureSource | None = Field(
        default=None,
        description="Instead of hidden_tests' ref, sha and paths, reference and faults: the "
        "freeze commit and case directory holding all of them.",
    )
    stored_fixture: str | None = Field(
        default=None,
        description="Instead of fixture_source: the id of a fixture kept in Nimbus "
        "(list_bench_fixtures).",
    )
    reference: str | None = Field(
        default=None, description="A ref in the grading remote holding a known-good solution."
    )
    faults: list[str] | None = Field(
        default=None,
        description="Refs in the grading remote holding broken solutions the tests must fail.",
    )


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


_FIXTURE_FILES = TypeAdapter(list[FixtureFile])


def fixture_files(raw: Any) -> dict[str, dict[str, Any]]:
    """The upload the route takes. A refusal says what is wrong and where, and quotes
    nothing: what it was given is a hidden test."""
    try:
        given = _FIXTURE_FILES.validate_python(raw)
    except ValidationError as exc:
        problems = [
            f"files.{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors(include_input=False, include_url=False)[:5]
        ]
        raise ToolError("Not a fixture's files: " + "; ".join(problems)) from None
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
                description="Optional: the grading remote and digest-pinned image graded "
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
            "hidden_tests by ref and SHA, reference, faults, grading; or a fixture_source, one "
            "case directory of a freeze commit, or a stored_fixture, in place of the refs): refs, "
            "SHAs, ids and paths only, never test content; a partial fixture is refused naming "
            "what is missing, and a fixture never changes once added. A graded task is dispatched "
            "only once validate_bench (or record_bench_validation) has an ok validation of "
            "exactly its fixture. If one is "
            "refused, the ones before it are kept and the error says which. Dispatches nothing."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )

    async def upload_bench_fixture(
        # Checked by fixture_files: the SDK's own refusal would quote what it was given.
        files: Annotated[
            Any,
            WithJsonSchema(
                {
                    "type": "array",
                    "minItems": 1,
                    "items": FixtureFile.model_json_schema(),
                    "description": "Every file of the fixture, in one call.",
                }
            ),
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
            "the same fixture; a fixture never changes. No tool reads the content back. You see "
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
                "Each failed task names its failing_gate and error. A fixture never changes: "
                "one that is wrong needs a new freeze commit under a new task or bench. When "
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
            "pinned image with no network, the gates of `nimbus bench validate`: the fixture "
            "is not retrievable from the benchmark repository, a hidden test fails by "
            "assertion on base, the reference passes exactly expected_total, both the same on "
            "every repeat, and every fault is caught. Answers at once: each task is validated, "
            "queued, running, failed (with failing_gate and error) or not_started; call again "
            "to follow it. An ok is recorded as record_bench_validation records one, and "
            "preflight_bench stops blocking the task; a failure records no evidence. A task "
            "already validated for exactly its fixture runs nothing, and concurrent calls "
            "start one run. Results are counts, hashes and error names, never test content. "
            "Calls no model and dispatches nothing."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )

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
                "true."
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
        return answer

    registrar.register(
        "grade_bench",
        grade_bench,
        title="Grade a bench's finished jobs",
        description=(
            "Run each finished job's code against its task's hidden tests on this stack, with "
            "no CLI, docker or credential of your own: what `nimbus bench grade` does, on a "
            "MicroVM per job, in the task's pinned image with no network. Answers at once: each "
            "job is graded (with its grade), queued, running, failed (with error), not_started, "
            "not_validated, or stale (it passed other test cases than the validation now names); "
            "call again to follow it and to record the grades that are ready. "
            "A job that left no pull request is graded not-run. A grade on record is replaced "
            "only when stale and a regrade_reason is given. The answer holds statuses and "
            "counts, never test content. Calls no model and dispatches nothing."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )

    async def record_bench_validation(
        task_id: Annotated[str, Field(min_length=1, max_length=64, description="The task.")],
        evidence: Annotated[
            dict[str, Any],
            Field(
                description="The task's entry of `nimbus bench validate --json` (its "
                "`tasks[]` item: status, ok, key, identity, ref, sha, base_sha, reference, "
                "reference_sha, expected_total, tests_digest, image, isolation, base_runs, "
                "reference_runs, faults, error), plus validated_at (ISO 8601) and "
                "validated_by (who ran it). Refs, SHAs, counts and digests only."
            ),
        ],
        benchmark_id: Annotated[
            str | None,
            Field(default=None, max_length=64, description="The bench the task is in."),
        ] = None,
        suite_id: Annotated[
            str | None,
            Field(default=None, max_length=64, description="Or the suite the task is in."),
        ] = None,
        revision: Annotated[
            int | Literal["latest"] | None,
            Field(default=None, description="With suite_id: the version (latest)."),
        ] = None,
    ) -> Any:
        if (benchmark_id is None) == (suite_id is None):
            raise ToolError("Name exactly one of benchmark_id or suite_id.")
        if revision is not None and suite_id is None:
            raise ToolError("revision goes with suite_id.")
        body = {"task_id": task_id, "evidence": evidence}
        if benchmark_id is not None:
            return await backend.request(
                "POST", _path("benches", benchmark_id, "validations"), json=body
            )
        assert suite_id is not None
        return await backend.request(
            "POST",
            _path("suites", suite_id, "revisions", str(revision or "latest"), "validations"),
            json=body,
        )

    registrar.register(
        "record_bench_validation",
        record_bench_validation,
        title="Record a hidden-test validation",
        description=(
            "Record the evidence `nimbus bench validate` produced elsewhere for one graded "
            "task (this tool runs nothing and fetches nothing; validate_bench has the stack "
            "run it instead). The "
            "evidence's identity must match the task's frozen fixture exactly, and an ok "
            "must hold together: isolated, a hidden test failing by assertion on base every "
            "repeat, the reference passing exactly expected_total with none skipped, every "
            "fault caught; a mismatch is refused naming the field. Recording the same "
            "evidence again changes nothing; a newer validation supersedes, history kept. "
            "A task is validated (and can be dispatched) only when an ok record matches its "
            "current fixture."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )

    async def record_bench_grades(
        benchmark_id: BenchmarkId,
        grades: Annotated[
            list[GradeEntry],
            Field(
                min_length=1,
                max_length=MAX_GRADES_PER_REQUEST,
                description="Per job, `nimbus bench grade`'s record: job ({stack}#{jobId}), "
                "optional cell {task_id, team, trial}, and hidden_tests {status: passed | "
                "failed | not-run | error, reason, passed, failed, errored, total, sha, "
                "head_sha, validation, tests_digest, graded_at, graded_by, duration_ms}.",
            ),
        ],
        regrade: Annotated[
            bool,
            Field(
                description="Replace a different grade already on record for the same "
                "head and validation. Needs justification."
            ),
        ] = False,
        justification: Annotated[
            str | None,
            Field(
                default=None,
                max_length=MAX_JUSTIFICATION,
                description="Why the regrade: stored with the grade it supersedes.",
            ),
        ] = None,
    ) -> Any:
        body: dict[str, Any] = {
            "grades": [entry.model_dump(exclude_none=True) for entry in grades],
            "regrade": regrade,
        }
        if justification is not None:
            body["justification"] = justification
        return await backend.request("POST", _path("benches", benchmark_id, "grades"), json=body)

    registrar.register(
        "record_bench_grades",
        record_bench_grades,
        title="Record hidden-test grades",
        description=(
            "Record jobs' hidden-test grades `nimbus bench grade` produced (it runs outside "
            "the stack: this tool runs nothing). Each grade must be of a job of this "
            "benchmark, of that job's own head, under its task's current validated "
            "fixture, with counts that fit its outcome (passed = every expected test case "
            "passed, none skipped); one that does not is refused, naming job and field, and "
            "nothing in the batch is recorded. The same grade again returns the one on "
            "record; a different grade of the same head and validation is refused unless "
            "regrade is true with a justification (history kept). An error is kept as an "
            "attempt, not a grade: the job stays ungraded. get_bench_report ranks only once "
            "every decided job of a graded task has a grade under its one current validation."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )
