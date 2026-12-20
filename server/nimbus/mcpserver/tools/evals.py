"""Evaluation tools (#135): start an evaluation, follow it, list and compare them.

``start_evaluation`` is ``POST /evaluations``, which never holds the request for the
evaluation's work: it answers ``202`` with the ``pending`` row and the work goes on
elsewhere. In the local lane (``nimbus serve``, ``make dev``) that is a background
task in the server process (:func:`nimbus.evals.engine.start`); in the cloud lane
(every deployed stack, where ``NIMBUS_LOCAL_EVALS`` is off) it is an asynchronous
invoke of the worker Lambda (:func:`nimbus.evals.cloud.submit`). The tool picks the
lane this server can run unless told otherwise, as the web app does, and answers with
the id at once. ``get_evaluation`` is polled for the outcome, and holds a finished
one to the same bar ``nimbus eval`` gates on (:mod:`nimbus.cli.gating`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any, Literal

import yaml
from pydantic import Field

from nimbus import arms, deployment
from nimbus.cli import gating
from nimbus.mcpserver.shared import READ, WRITE, ToolContext, ToolError

if TYPE_CHECKING:
    from nimbus.mcpserver.server import ScopedRegistrar

API = "/api/v1"

#: Statuses an evaluation leaves; any other is final.
UNFINISHED = ("pending", "running")

#: A suite file's top-level keys that belong to the request, not to the suite.
_REQUEST_KEYS = ("rubric", "grader", "panel", "max_cost_usd")

EvaluationId = Annotated[
    str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$", description="An evaluation id.")
]


def _suite_document(suite: dict[str, Any] | str) -> dict[str, Any]:
    """A suite file's mapping, from the object or its YAML (or JSON) text."""
    if isinstance(suite, str):
        try:
            suite = yaml.safe_load(suite)
        except yaml.YAMLError as exc:
            raise ToolError(f"suite is not valid YAML: {exc}") from None
    if not isinstance(suite, dict):
        raise ToolError("suite must be a suite file's mapping (name, run_config, cases, ...)")
    return dict(suite)


def _suite_body(document: dict[str, Any]) -> dict[str, Any]:
    """The request a suite file describes, as ``nimbus eval --suite FILE`` builds it
    without flags: the file's ``rubric``/``grader``/``panel``/``max_cost_usd`` are the
    request's, its ``readiness`` is kept, and its arms are not run (only ``run_config``)."""
    spec, arm_keys = arms.split_file_keys(document)
    body: dict[str, Any] = {key: spec.pop(key) for key in _REQUEST_KEYS if key in spec}
    body["kind"] = "suite"
    body["suite"] = spec
    if arm_keys.get("readiness") is not None:
        body["readiness"] = arm_keys["readiness"]
    return body


def _gate(
    detail: dict[str, Any],
    fail_under: float | None,
    fail_on_case_failure: bool,
    use_suite_gate: bool,
) -> gating.Gate:
    """The bar, as ``nimbus eval`` sets it: ``--gate`` brings in the suite's own
    ``min_pass_rate`` (every case when it sets none)."""
    min_pass_rate = None
    suite = (detail.get("config") or {}).get("suite")
    if use_suite_gate and isinstance(suite, dict):
        stored = suite.get("min_pass_rate")
        min_pass_rate = 1.0 if stored is None else float(stored)
    return gating.Gate(
        fail_under=fail_under,
        fail_on_case_failure=fail_on_case_failure,
        min_pass_rate=min_pass_rate,
    )


def _gate_verdict(gate: gating.Gate, detail: dict[str, Any]) -> dict[str, Any]:
    status = detail.get("status")
    if status != "completed":
        # The harness's own verdict first, as the CLI's exit code: nothing to hold to a bar.
        return {
            "passed": False,
            "reasons": [f"the evaluation ended {status}: there is no result to hold to the bar"],
            "failed_cases": [],
        }
    result = detail.get("result") or {}
    reasons = gating.check(gate, result)
    return {"passed": not reasons, "reasons": reasons, "failed_cases": gating.failed_cases(result)}


def register(registrar: ScopedRegistrar, ctx: ToolContext) -> None:
    backend = ctx.backend

    async def start_evaluation(
        suite: Annotated[
            dict[str, Any] | str | None,
            Field(
                description=(
                    "A suite file (docs/suites.md): the mapping, or its YAML text. "
                    "Its rubric, grader, panel and max_cost_usd apply; arms are not run."
                )
            ),
        ] = None,
        cases: Annotated[
            list[dict[str, Any]] | None,
            Field(
                description=(
                    "Inline suite cases ({id, input, expected?, criteria?, assert?, "
                    "category?}); needs run_config."
                )
            ),
        ] = None,
        run_config: Annotated[
            dict[str, Any] | None,
            Field(
                description=(
                    "With cases: what every case runs with (model_id, provider, "
                    "system_prompt, inference, toolset, ...), as a run but without user_prompt."
                )
            ),
        ] = None,
        repeats: Annotated[int | None, Field(ge=1, le=10, description="With cases.")] = None,
        pass_threshold: Annotated[
            float | None, Field(ge=0.0, le=1.0, description="With cases. Default 0.7.")
        ] = None,
        name: Annotated[str | None, Field(description="With cases: the suite's name.")] = None,
        run_ids: Annotated[
            list[str] | None,
            Field(description="Grade these existing runs instead of running anything."),
        ] = None,
        rubric: Annotated[str | None, Field(description="How answers are judged.")] = None,
        grader: Annotated[
            dict[str, Any] | None,
            Field(description="The judge: {model_id, provider, system_prompt}."),
        ] = None,
        max_cost_usd: Annotated[
            float | None,
            Field(gt=0, description="Stop starting new runs once this much would be spent."),
        ] = None,
        execution: Annotated[
            Literal["local", "cloud"] | None,
            Field(description="Which lane runs it. Default: the one this server offers."),
        ] = None,
        tags: Annotated[
            list[str] | None,
            Field(
                max_length=20,
                description=(
                    "Labels to find it by later (e.g. repo:owner/name, suite:name); "
                    "a suite's own tags are added."
                ),
            ),
        ] = None,
    ) -> dict[str, Any]:
        sources = [given for given in (suite, cases, run_ids) if given is not None]
        if len(sources) != 1:
            raise ToolError("Give exactly one of suite, cases (with run_config) or run_ids.")
        if run_config is not None and cases is None:
            raise ToolError("run_config goes with cases; a suite file carries its own.")

        if suite is not None:
            body = _suite_body(_suite_document(suite))
        elif cases is not None:
            inline = {
                "name": name,
                "run_config": run_config,
                "cases": cases,
                "repeats": repeats,
                "pass_threshold": pass_threshold,
            }
            body = {
                "kind": "suite",
                "suite": {key: value for key, value in inline.items() if value is not None},
            }
        else:
            body = {"kind": "grade", "run_ids": run_ids}

        for key, value in (
            ("rubric", rubric),
            ("grader", grader),
            ("max_cost_usd", max_cost_usd),
            ("tags", tags),
        ):
            if value is not None:
                body[key] = value
        if execution is None:
            execution = "local" if deployment.local_evals_available(ctx.settings) else "cloud"
        body["execution"] = execution

        created = await backend.request("POST", f"{API}/evaluations", json=body)
        return {
            "evaluation_id": created["id"],
            "kind": created["kind"],
            "status": created["status"],
            "execution": created.get("execution", execution),
            "run_ids": created.get("run_ids", []),
            "tags": created.get("tags", []),
            "next": "Call get_evaluation with this id until finished is true.",
        }

    async def get_evaluation(
        evaluation_id: EvaluationId,
        fail_under: Annotated[
            float | None,
            Field(ge=0, le=100, description="Gate: fail when the score (0-100) is below this."),
        ] = None,
        fail_on_case_failure: Annotated[
            bool, Field(description="Gate (suites): fail when any case did not pass.")
        ] = False,
        gate: Annotated[
            bool,
            Field(
                description=(
                    "Gate (suites): fail when the pass rate is under the suite's "
                    "min_pass_rate (every case when it sets none)."
                )
            ),
        ] = False,
    ) -> dict[str, Any]:
        detail = await backend.request("GET", f"{API}/evaluations/{evaluation_id}")
        finished = detail.get("status") not in UNFINISHED
        answer = {**detail, "finished": finished}
        if not finished:
            answer["next"] = "Still running: call get_evaluation again in a few seconds."
            return answer
        bar = _gate(detail, fail_under, fail_on_case_failure, gate)
        if bar.active:
            answer["gate"] = _gate_verdict(bar, detail)
        return answer

    async def list_evaluations(
        kind: Literal["determinism", "grade", "suite"] | None = None,
        status: Literal["pending", "running", "completed", "error", "cancelled"] | None = None,
        execution: Annotated[
            Literal["cloud"] | None,
            Field(description="cloud lists the cloud lane's evaluations."),
        ] = None,
        cursor: Annotated[
            str | None, Field(description="next_cursor from the previous page.")
        ] = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 25,
        tags: Annotated[
            list[str] | None,
            Field(
                description=(
                    "Only evaluations carrying every one of these tags. On DynamoDB a "
                    "page may come back short: follow next_cursor."
                )
            ),
        ] = None,
    ) -> Any:
        query = {
            "kind": kind,
            "status": status,
            "tag": tags or None,
            "execution": execution,
            "cursor": cursor,
            "limit": limit,
        }
        return await backend.request("GET", f"{API}/evaluations", query=query)

    async def compare_evaluations(
        evaluation_ids: Annotated[
            list[EvaluationId],
            Field(min_length=2, max_length=12, description="Suite evaluations of the same suite."),
        ],
        baseline: Annotated[
            str | None,
            Field(description="The evaluation id or arm name to measure the others against."),
        ] = None,
    ) -> Any:
        query = {"ids": evaluation_ids, "baseline": baseline}
        return await backend.request("GET", f"{API}/evaluations/compare", query=query)

    registrar.register(
        "start_evaluation",
        start_evaluation,
        title="Start an evaluation",
        description=(
            "Start an evaluation from a suite file, inline cases, or by grading existing runs, "
            "and return its id at once; follow it with get_evaluation. Spends money on model "
            "and judge calls (grading existing runs only on the judge)."
        ),
        annotations=WRITE,
    )
    registrar.register(
        "get_evaluation",
        get_evaluation,
        title="Get an evaluation",
        description=(
            "An evaluation's status and progress, and once finished its graded result. "
            "Poll it after start_evaluation; with fail_under, fail_on_case_failure or gate "
            "it also says whether the result passes, as nimbus eval's CI gate does."
        ),
        annotations=READ,
    )
    registrar.register(
        "list_evaluations",
        list_evaluations,
        title="List evaluations",
        description=(
            "Evaluations newest first, a page at a time, optionally by kind, status or tags."
        ),
        annotations=READ,
    )
    registrar.register(
        "compare_evaluations",
        compare_evaluations,
        title="Compare evaluations",
        description=(
            "Compare suite evaluations that ran the same suite as different arms (models or "
            "prompts): per-case differences, each arm's pass rate per category of work, and, "
            "with a baseline, what each arm breaks and whether it is ready as a fallback. "
            "Reads stored results only."
        ),
        annotations=READ,
    )
