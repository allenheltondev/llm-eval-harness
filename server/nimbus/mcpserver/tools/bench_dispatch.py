"""Bench tools that build, validate, preflight and dispatch benchmarks (#134).

Each tool is one of the ``/benches`` or ``/suites`` routes, called in-process as the
key's user (:mod:`nimbus.mcpserver.backend`), so the safety design is the route's own:

- ``POST /benches/{run_id}/preflight`` writes and dispatches nothing. It answers what a
  dispatch would send and may cost, its blockers and warnings, a ``plan`` (a fingerprint
  of what would be sent) and an ``acknowledge`` (a fingerprint of the warnings, for that
  plan). That pair is the "preflight token": this module adds no second mechanism.
- ``POST /benches/{run_id}/dispatch`` needs that ``plan``, is refused (409
  ``preflight_plan_changed``) once the bench is another plan, starts a pass only when
  ``acknowledge`` names the warnings as they are now, and sends cells in time-budgeted
  batches: the caller calls again with the same ``pass`` while ``remaining``. A pass tries
  each cell once, and a dispatched cell is never sent again.

:func:`dispatch_bench` calls that route until nothing remains or this request's own time
is nearly spent (:data:`REQUEST_LIMIT_SECONDS`), then says to call again.

Every tool that can make Updraft spend (a dispatch, a validation) is ``bench:write``:
it is the only scope that reaches one (:data:`SPENDING_TOOLS`). The Updraft key is the
stack's configuration, read by the route; no tool takes it.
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

#: The tools that can make Updraft run something that costs money: a benchmark job or a
#: hidden-test validation. Only ``bench:write`` reaches them.
SPENDING_TOOLS: tuple[str, ...] = ("dispatch_bench", "dispatch_bench_suite", "validate_bench_case")

#: How long one MCP request may take in all: the Lambda behind CloudFront and API Gateway
#: is cut off at about 30 seconds; this leaves room for the MCP exchange around the tool.
REQUEST_LIMIT_SECONDS = 27.0
#: How far past :data:`DISPATCH_BUDGET_SECONDS` one dispatch call may run: a cell started
#: just before the route's deadline gets at least a second, then its result is stored.
DISPATCH_CALL_SLACK_SECONDS = 3.0
#: Cases one ``add_bench_cases`` call adds (each is a route call that reads the catalog).
MAX_CASES_PER_CALL = 50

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

RunId = Annotated[
    str,
    Field(
        min_length=1,
        max_length=64,
        description="The bench's run id (create_bench or launch_bench_suite returns it).",
    ),
]
CaseId = Annotated[str, Field(min_length=1, max_length=64, description="The case's id.")]
Plan = Annotated[
    str,
    Field(
        min_length=1,
        max_length=64,
        description=(
            "Required: the `plan` preflight_bench returned for this bench. A dispatch is "
            "refused when the bench is no longer that plan."
        ),
    ),
]
Acknowledge = Annotated[
    str | None,
    Field(
        default=None,
        max_length=64,
        description=(
            "The `acknowledge` preflight_bench returned, once the user has seen and accepted "
            "its warnings. Needed whenever the preflight had warnings."
        ),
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


class HiddenTests(BaseModel):
    """A case's hidden tests, as Updraft runs them."""

    model_config = ConfigDict(extra="forbid")

    ref: str = Field(description="A full ref, such as refs/updraft/hidden/<case>.")
    paths: list[str] = Field(description="The relative paths the hidden tests live at.")
    command: str = Field(description="One line that runs them.")
    expectedTotal: int | None = Field(  # noqa: N815 - the route's own field name
        default=None, description="How many tests the command runs; needed to validate."
    )


class BenchCase(BaseModel):
    """One case: an issue in the benchmark repository every arm is given."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(description="The case's id (letters, digits, '_', '.', '-').")
    issue: int = Field(description="The issue number in the benchmark repository.")
    hidden_tests: HiddenTests | None = Field(
        default=None, description="Optional hidden tests that grade the case."
    )
    tags: list[str] | None = Field(default=None, description="Optional report tags.")
    base_sha: str | None = Field(
        default=None, description="Optional full commit SHA every arm starts from."
    )


# --------------------------------------------------------------------------- #
# Building a bench
# --------------------------------------------------------------------------- #


def register(registrar: ScopedRegistrar, ctx: ToolContext) -> None:
    backend = ctx.backend

    async def create_bench(
        workflow: Annotated[str, Field(description="One of the catalog's benchmark workflows.")],
        run_id: Annotated[
            str | None, Field(default=None, description="Optional id; one is made if left out.")
        ] = None,
        actor: Annotated[
            str | None,
            Field(default=None, description="The GitHub login allowed to dispatch, if several."),
        ] = None,
        trials: Annotated[
            int | None, Field(default=None, ge=1, le=10, description="Trials per cell (1).")
        ] = None,
        judge: Annotated[
            str | None, Field(default=None, description="Optional judge agent.")
        ] = None,
    ) -> Any:
        spec = {
            "workflow": workflow,
            "run_id": run_id,
            "actor": actor,
            "trials": trials,
            "judge": judge,
        }
        body = {key: value for key, value in spec.items() if value is not None}
        return await backend.request("POST", _path("benches"), json=body)

    registrar.register(
        "create_bench",
        create_bench,
        title="Create a bench",
        description=(
            "Create a new, empty benchmark (a bench) on one of Updraft's benchmark "
            "workflows, pinned to the repository and config version Updraft has now. Then "
            "add arms (add_bench_arm) and cases (add_bench_cases), preflight_bench, and "
            "dispatch_bench. Dispatches nothing."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )

    async def add_bench_arm(
        run_id: RunId,
        name: Annotated[str, Field(description="The arm's name, e.g. sonnet-high.")],
        agent: Annotated[str, Field(description="The catalog agent the arm builds with.")],
    ) -> Any:
        return await backend.request(
            "POST", _path("benches", run_id, "arms"), json={"name": name, "agent": agent}
        )

    registrar.register(
        "add_bench_arm",
        add_bench_arm,
        title="Add an arm to a bench",
        description=(
            "Add an arm (a named agent) to a bench; it runs every case on the next dispatch. "
            "Adding the same arm again changes nothing. Dispatches nothing, but changes the "
            "bench's plan: preflight it again before dispatching."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )

    async def add_bench_cases(
        run_id: RunId,
        cases: Annotated[
            list[BenchCase],
            Field(min_length=1, max_length=MAX_CASES_PER_CALL, description="Cases to add."),
        ],
    ) -> Any:
        added: list[str] = []
        bench: Any = None
        for case in cases:
            try:
                bench = await backend.request(
                    "POST",
                    _path("benches", run_id, "cases"),
                    json=case.model_dump(exclude_none=True),
                )
            except ToolError as exc:
                kept = f"Added {', '.join(added)}; " if added else "Nothing was added; "
                raise ToolError(
                    f"Case {case.id} was refused: {exc}. {kept}fix that case and call "
                    "add_bench_cases again with it and the cases after it."
                ) from exc
            added.append(case.id)
        return {"added": added, "bench": bench}

    registrar.register(
        "add_bench_cases",
        add_bench_cases,
        title="Add cases to a bench",
        description=(
            "Add cases (an issue, optionally hidden tests, tags and a base commit) to a "
            "bench, in order; every arm runs each on the next dispatch. Sending a case that "
            "is already there only updates its tags. If one is refused, the ones before it "
            "are kept and the error says which. Dispatches nothing, but changes the plan: "
            "preflight again before dispatching."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )

    # ----------------------------------------------------------------------- #
    # Validating a case's hidden tests
    # ----------------------------------------------------------------------- #

    async def validate_bench_case(
        run_id: RunId,
        case_id: CaseId,
        reference: Annotated[
            str, Field(description="A branch, tag or commit with the fix: tests must pass.")
        ],
        base: Annotated[
            str | None,
            Field(
                default=None,
                description="The branch, tag or commit to start from: tests must fail. A "
                "case pinned to a base is validated there.",
            ),
        ] = None,
    ) -> Any:
        body = {"reference": reference, **({"base": base} if base is not None else {})}
        return await backend.request(
            "POST", _path("benches", run_id, "cases", case_id, "validate"), json=body
        )

    registrar.register(
        "validate_bench_case",
        validate_bench_case,
        title="Validate a case's hidden tests",
        description=(
            "Ask Updraft to run a case's hidden tests at base (they must fail) and at "
            "reference (they must pass), with no agent; this runs a job on Updraft, so ask "
            "the user first. The answer is kept on the case, usually still pending: call "
            "refresh_bench_case_validation later. A valid result pins the case's base."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )

    async def refresh_bench_case_validation(run_id: RunId, case_id: CaseId) -> Any:
        return await backend.request(
            "POST", _path("benches", run_id, "cases", case_id, "validation", "refresh")
        )

    registrar.register(
        "refresh_bench_case_validation",
        refresh_bench_case_validation,
        title="Refresh a case's validation",
        description=(
            "Read a case's hidden-test validation from Updraft again and keep what it says "
            "now (a finished one is returned as is). Starts nothing on Updraft."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )

    # ----------------------------------------------------------------------- #
    # Preflight and dispatch
    # ----------------------------------------------------------------------- #

    async def preflight_bench(run_id: RunId) -> Any:
        return await backend.request("POST", _path("benches", run_id, "preflight"))

    registrar.register(
        "preflight_bench",
        preflight_bench,
        title="Preflight a bench",
        description=(
            "What dispatching a bench now would send (cells per arm), what it rests on "
            "(validations, availability), what it may cost (estimates from past jobs), its "
            "blockers and its warnings. Writes and dispatches nothing. Before dispatching, "
            "show the user the cells to send, the cost estimate and every blocker and "
            "warning, and ask them to confirm. Then call dispatch_bench (or "
            "dispatch_bench_suite) with this answer's `plan`, and with its `acknowledge` "
            "only if the user accepted the warnings. Blockers must be fixed first."
        ),
        annotations=READ,
        requires=_requires_bench_stack,
    )

    async def _dispatch(
        run_id: str,
        plan: str,
        acknowledge: str | None,
        pass_id: str | None,
        idempotency_key: str | None,
        extra: dict[str, Any],
    ) -> dict[str, Any]:
        if pass_id is None:
            # A retried request with the same key continues the same pass: nothing is
            # sent twice. Without a key, a fresh pass.
            pass_id = (
                "mcp-" + hashlib.sha256(idempotency_key.encode()).hexdigest()[:20]
                if idempotency_key
                else f"mcp-{secrets.token_hex(10)}"
            )
        body: dict[str, Any] = {"plan": plan, "pass": pass_id, **extra}
        if acknowledge is not None:
            body["acknowledge"] = acknowledge
        started = clock()
        sent: list[Any] = []
        refused: list[Any] = []
        answer: dict[str, Any] = {}
        calls = 0
        while True:
            try:
                answer = await backend.request(
                    "POST",
                    _path("benches", run_id, "dispatch"),
                    json=body,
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
        result: dict[str, Any] = {
            "run_id": answer.get("run_id", run_id),
            "pass": pass_id,
            "plan": plan,
            "sent": sent,
            "refused": refused,
            "remaining": remaining,
            "total": answer.get("total"),
            "calls": calls,
            "done": remaining == 0,
        }
        if "task_unverified" in answer:
            result["task_unverified"] = answer["task_unverified"]
        if remaining:
            result["next"] = (
                f"{remaining} cells remain in this pass: call this tool again with run_id "
                f"{run_id!r}, plan {plan!r} and pass_id {pass_id!r} (this result's pass). It "
                "is safe to repeat and never sends a cell twice."
            )
        elif refused:
            result["next"] = (
                "Updraft refused some cells (see each one's disposition). Once the cause is "
                f"fixed, retry only them in a new pass: call this tool again with run_id "
                f"{run_id!r} and plan {plan!r}, without pass_id, and without idempotency_key "
                "or with a new one. Do not reuse this call's idempotency_key: it names this "
                "finished pass, which sends nothing. If the new pass is refused as changed or "
                "for its warnings, run preflight_bench again."
            )
        return result

    dispatch_guidance = (
        " Refusals say what to do: 'changed since its preflight' means the bench is "
        "another plan now (call preflight_bench again, show the user, and use the new plan); "
        "'Review the preflight's warnings' means acknowledge is missing or no longer names "
        "the current warnings (call preflight_bench, show the user its warnings, and pass "
        "its acknowledge if they accept); 'found what makes this dispatch wrong' lists "
        "blockers to fix first. If Updraft rejects this stack's API key or its scope, "
        "dispatching cannot work until an admin sets a valid key under Settings: tell the "
        "user, do not retry. The Updraft key is never an argument."
    )

    async def dispatch_bench(
        run_id: RunId,
        plan: Plan,
        acknowledge: Acknowledge = None,
        pass_id: PassId = None,
        idempotency_key: IdempotencyKey = None,
    ) -> dict[str, Any]:
        return await _dispatch(run_id, plan, acknowledge, pass_id, idempotency_key, {})

    registrar.register(
        "dispatch_bench",
        dispatch_bench,
        title="Dispatch a bench",
        description=(
            "Send a bench's cells not yet dispatched to Updraft as benchmark jobs. This "
            "spends money: only after preflight_bench, with the user's confirmation of its "
            "cells, cost and warnings. Needs the preflight's plan, and its acknowledge when "
            "it had warnings. Sends batches until nothing remains or this request's time is "
            "nearly spent, then returns what was sent and refused and how many cells remain; "
            "while any remain, call again with the same run_id and plan and pass_id set to "
            "the returned pass. Repeating is safe: a dispatched cell is never sent again, "
            "and a finished pass sends nothing. To retry refused cells, start a new pass: "
            "omit pass_id, and omit idempotency_key or use a new one (the old key continues "
            "the finished pass)." + dispatch_guidance
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )

    # ----------------------------------------------------------------------- #
    # Suite versions
    # ----------------------------------------------------------------------- #

    async def launch_bench_suite(
        suite_id: Annotated[str, Field(min_length=1, max_length=64, description="The suite.")],
        workflow: Annotated[str, Field(description="One of the catalog's benchmark workflows.")],
        arms: Annotated[
            dict[str, str],
            Field(min_length=1, description="The arms to run: {arm name: catalog agent}."),
        ],
        revision: Annotated[
            int | Literal["latest"],
            Field(description="The suite version's revision number, or latest."),
        ] = "latest",
        run_id: Annotated[
            str | None, Field(default=None, description="Optional id; one is made if left out.")
        ] = None,
        judge: Annotated[
            str | None, Field(default=None, description="Optional judge agent.")
        ] = None,
        trials: Annotated[
            int | None, Field(default=None, ge=1, le=10, description="Trials per cell (1).")
        ] = None,
        actor: Annotated[
            str | None,
            Field(default=None, description="The GitHub login allowed to dispatch, if several."),
        ] = None,
        accept_issue_drift: Annotated[
            bool,
            Field(
                description="Launch even though an issue changed since the suite captured it; "
                "the run is then never comparable. Only when the user agrees."
            ),
        ] = False,
    ) -> Any:
        spec: dict[str, Any] = {
            "workflow": workflow,
            "arms": arms,
            "run_id": run_id,
            "judge": judge,
            "trials": trials,
            "actor": actor,
        }
        body = {key: value for key, value in spec.items() if value is not None}
        if accept_issue_drift:
            body["accept_issue_drift"] = True
        launched = await backend.request(
            "POST",
            _path("suites", suite_id, "revisions", str(revision), "launch"),
            json=body,
        )
        return {
            **launched,
            "next": (
                f"Nothing is dispatched yet. Call preflight_bench with run_id "
                f"{launched.get('run_id')!r}, show the user its cost and warnings, then "
                "dispatch_bench_suite with its plan."
            ),
        }

    registrar.register(
        "launch_bench_suite",
        launch_bench_suite,
        title="Launch a suite version",
        description=(
            "Create a new run of a stored suite version with the given arms: a bench whose "
            "cases are frozen as the version captured them, with its experiment manifest "
            "recorded, so runs of the same version compare. Dispatches nothing: then "
            "preflight_bench and dispatch_bench_suite. A launch refused for issue drift may "
            "be retried with accept_issue_drift only if the user agrees."
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )

    async def dispatch_bench_suite(
        run_id: RunId,
        plan: Plan,
        acknowledge: Acknowledge = None,
        pass_id: PassId = None,
        accept_issue_drift: Annotated[
            bool,
            Field(
                description="Dispatch even though an issue changed since the suite captured "
                "it; recorded on the run, which is then never comparable. Only when the user "
                "agrees."
            ),
        ] = False,
        idempotency_key: IdempotencyKey = None,
    ) -> dict[str, Any]:
        extra = {"accept_issue_drift": True} if accept_issue_drift else {}
        return await _dispatch(run_id, plan, acknowledge, pass_id, idempotency_key, extra)

    registrar.register(
        "dispatch_bench_suite",
        dispatch_bench_suite,
        title="Dispatch a launched suite run",
        description=(
            "Dispatch a run launched from a suite version (launch_bench_suite), exactly as "
            "its manifest planned. Spends money: only after preflight_bench and the user's "
            "confirmation. Works as dispatch_bench (plan, acknowledge, pass_id set to the "
            "returned pass while cells remain, a new pass to retry refused cells), and also "
            "refuses a run whose issues changed since the suite captured them unless "
            "accept_issue_drift." + dispatch_guidance
        ),
        annotations=WRITE,
        requires=_requires_bench_stack,
    )
