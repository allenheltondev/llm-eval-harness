"""The command bodies, one coroutine per subcommand.

Every command drives the *same* engine the HTTP API drives -- ``execute_run``
for a run, ``execute_evaluation_with_seam`` for an evaluation -- with no server
in the path and no HTTP client. The API and the CLI are two front doors onto
one core, which is the point: anything the UI can do is reachable from a shell,
and neither door can drift into being the "real" one.

Each command takes its parsed arguments plus the two output streams and returns
a process exit code. Nothing here calls ``sys.exit`` or touches ``sys.stdout``
directly, so the whole surface is testable with two ``StringIO``s.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import getpass
import json
import os
import platform
import time
from collections.abc import AsyncIterator
from contextlib import aclosing
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Annotated, Any, TextIO

import yaml
from pydantic import Field, TypeAdapter, ValidationError

from nimbus import arms as arms_module
from nimbus import plan as plan_module
from nimbus import suite_edit
from nimbus.awscat.catalog import ModelCatalog
from nimbus.cli import auto_tags, diagnose, gating, remote, render
from nimbus.config import Settings
from nimbus.engine.events import (
    ErrorEvent,
    MetricsEvent,
    RunCompleteEvent,
    RunEvent,
    TextDeltaEvent,
)
from nimbus.engine.model_factory import build_model
from nimbus.engine.runner import execute_run
from nimbus.engine.schemas import GuardrailConfig, InferenceConfig, RunRequest
from nimbus.errors import AppError, NotFoundError
from nimbus.evals import budget
from nimbus.evals.compare import Arm, build_comparison
from nimbus.evals.engine import (
    EvalDeps,
    LocalEvalStore,
    execute_evaluation_with_seam,
    planned_jobs,
)
from nimbus.evals.jobs import to_json_line
from nimbus.evals.judge import build_judge_model
from nimbus.evals.schemas import (
    DEFAULT_DETERMINISM_RUNS,
    EvaluationRequest,
    GraderConfig,
)
from nimbus.models_catalog import ProviderCatalog
from nimbus.providers import DEFAULT_PROVIDER, PROVIDERS
from nimbus.schemas.runs import EvaluationDetail, RunDetail
from nimbus.store.repo import HistoryRepo, get_history_repo
from nimbus.tools.registry import list_handlers

#: The run or evaluation finished, whatever its verdict.
EXIT_OK = 0
#: The run or evaluation settled as ``error``. A *grade* of F is still ``0``:
#: the harness did its job. This code means the harness could not.
EXIT_FAILED = 1
# (``3`` -- ran, but missed the bar a gate flag set -- is
# :data:`nimbus.cli.gating.EXIT_GATE_FAILED`; without a gate flag an F is ``0``.)
#: Cancelled, by Ctrl-C or otherwise. Matches the shell's 128+SIGINT.
EXIT_CANCELLED = 130

#: The events that only ever arrive once the model has stopped producing text.
#: Seeing one is what tells the renderer it is safe to terminate stdout's line
#: before progress starts printing, so the summary does not run on from the
#: end of the answer on a shared terminal. Tool results are deliberately absent:
#: a tool call happens *between* stretches of text, and breaking the line there
#: would put a newline into the middle of redirected output.
_ENDS_TEXT = (MetricsEvent, ErrorEvent, RunCompleteEvent)

#: Terminal statuses mapped to the exit code they produce.
_EXIT_FOR_STATUS = {
    "completed": EXIT_OK,
    "error": EXIT_FAILED,
    "cancelled": EXIT_CANCELLED,
}


def _write(stream: TextIO, text: str) -> None:
    """Write and flush, so a streaming run actually streams."""
    stream.write(text)
    stream.flush()


def _note(err: TextIO, line: str | None) -> None:
    if line is not None:
        _write(err, line + "\n")


def _on_stack(err: TextIO, login: remote.Login) -> None:
    """Say where a command is running, when it is not running here."""
    who = f" as {login.email}" if login.email else ""
    _note(err, f"| on {login.url}{who}")


#: Parses one NDJSON line of a run's stream back into the engine's own event.
_RUN_EVENT: TypeAdapter[RunEvent] = TypeAdapter(Annotated[RunEvent, Field(discriminator="type")])


async def _remote_run_events(login: remote.Login, body: dict[str, Any]) -> AsyncIterator[RunEvent]:
    """A run on the stack, as the same events a local run yields.

    An event type this CLI does not know (a newer server) is skipped rather
    than fatal: the stream's text and its ending are what matter here.
    """
    async with remote.http_client() as http:
        api = remote.RemoteApi(http, login)
        async for entry in api.run(body):
            try:
                yield _RUN_EVENT.validate_python(entry)
            except ValidationError:
                continue


# --------------------------------------------------------------------------- #
# Building engine requests from parsed arguments
# --------------------------------------------------------------------------- #


def build_run_request(args: argparse.Namespace) -> RunRequest:
    """The ``RunRequest`` these arguments describe.

    Deliberately produces the very model ``POST /runs`` validates, so an
    invalid combination (a guardrail on a non-Bedrock provider, say) fails here
    with the same message and the same reasoning as it would over HTTP.
    """
    guardrail = (
        GuardrailConfig(id=args.guardrail_id, version=args.guardrail_version)
        if args.guardrail_id
        else None
    )
    return RunRequest(
        model_id=args.model,
        provider=args.provider or DEFAULT_PROVIDER,
        system_prompt=args.system or "",
        user_prompt=args.prompt,
        inference=InferenceConfig(
            temperature=args.temperature,
            top_p=args.top_p,
            max_tokens=args.max_tokens,
        ),
        toolset=args.toolset,
        mcp_servers=getattr(args, "mcp_server", None) or [],
        **(
            {"max_tool_iterations": args.max_tool_iterations}
            if args.max_tool_iterations is not None
            else {}
        ),
        guardrail=guardrail,
        # A CLI run is always consumed as a stream: that is what makes the text
        # appear as it is generated rather than in one lump at the end.
        stream=True,
    )


def _run_overrides(args: argparse.Namespace) -> dict[str, Any]:
    """The run settings actually given on the command line, as run_config fields.

    Only what was passed: every run option defaults to ``None`` precisely so
    this can tell "not given" from "given the default", and a suite file's own
    choice is never overridden by a flag nobody typed.
    """
    overrides: dict[str, Any] = {}
    for field, value in (
        ("model_id", args.model),
        ("provider", args.provider),
        ("system_prompt", args.system),
        ("toolset", args.toolset),
        ("mcp_servers", getattr(args, "mcp_server", None)),
        ("max_tool_iterations", args.max_tool_iterations),
    ):
        if value is not None:
            overrides[field] = value
    inference = {
        name: value
        for name, value in (
            ("temperature", args.temperature),
            ("top_p", args.top_p),
            ("max_tokens", args.max_tokens),
        )
        if value is not None
    }
    if inference:
        overrides["inference"] = inference
    if args.guardrail_id:
        overrides["guardrail"] = {"id": args.guardrail_id, "version": args.guardrail_version}
    return overrides


def _merge_run_config(base: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """``overrides`` laid over ``base``; ``inference`` merges setting by setting."""
    merged = {**base, **overrides}
    if "inference" in overrides:
        merged["inference"] = {**(base.get("inference") or {}), **overrides["inference"]}
    return merged


def build_suite_request(
    args: argparse.Namespace, arm: arms_module.ArmSpec | None = None
) -> EvaluationRequest:
    """The ``kind="suite"`` request for ``eval --suite FILE``.

    The file supplies the suite; flags override it. ``rubric`` and ``grader``
    live at the file's top level (they are the request's, not the suite's), and
    ``--rubric`` / ``--grader-*`` override those. Validation is the same model
    ``POST /evaluations`` uses, so a file that works here works over HTTP.

    ``arm`` (from the file's ``arms:`` or ``matrix:``) lays that variant's model
    and prompt over the suite's ``run_config`` and tags the request with the
    arm's name, so a comparison built later knows which it was. The file's
    arm keys are dropped either way: without ``--all-arms`` a file that declares
    arms simply runs its ``run_config``.
    """
    spec, arm_keys = arms_module.split_file_keys(dict(args.suite_spec))
    readiness = arms_module.readiness_bar(arm_keys)
    rubric = spec.pop("rubric", None)
    grader = dict(spec.pop("grader", None) or {})
    max_cost = spec.pop("max_cost_usd", None)
    if getattr(args, "max_cost", None) is not None:
        max_cost = args.max_cost
    panel = list(spec.pop("panel", None) or [])
    if getattr(args, "panel_judge", None):
        panel = [_panel_entry(text) for text in args.panel_judge]
    if getattr(args, "calibrate", False):
        spec["calibrate"] = True

    run_config = dict(spec.get("run_config") or {})
    if arm is not None:
        run_config = _merge_run_config(run_config, arm.overrides)
    spec["run_config"] = _merge_run_config(run_config, _run_overrides(args))

    for field, value in (
        ("model_id", args.grader_model),
        ("provider", args.grader_provider),
        ("system_prompt", args.grader_system),
    ):
        if value is not None:
            grader[field] = value

    return EvaluationRequest.model_validate(
        {
            "kind": "suite",
            "tags": cli_tags(args, spec.get("name")),
            "suite": spec,
            "rubric": args.rubric if args.rubric is not None else rubric,
            "grader": grader,
            "panel": panel,
            "source": "cli",
            "max_cost_usd": max_cost,
            "arm": (
                {"name": arm.name, "baseline": arm.baseline, "axes": arm.axes} if arm else None
            ),
            "readiness": readiness.model_dump(exclude_none=True) if readiness else None,
        }
    )


def cli_tags(args: argparse.Namespace, suite_name: Any = None) -> list[str]:
    """``--tag`` values, then (unless ``--no-auto-tags``) the automatic ones.

    The automatic ones are ``repo:<owner>/<name>`` and ``suite:<name>``; see
    :mod:`nimbus.cli.auto_tags`. The repository is looked for from the suite
    file's directory, else from the working directory.
    """
    tags = list(getattr(args, "tag", None) or [])
    if getattr(args, "no_auto_tags", False):
        return tags
    suite_file = getattr(args, "suite", None)
    directory = Path(suite_file).parent if suite_file else Path.cwd()
    name = suite_name if isinstance(suite_name, str) else None
    return [*tags, *auto_tags.automatic(directory, name)]


def _panel_entry(text: str) -> dict[str, str]:
    """``--panel-judge openai=gpt-4o`` as a ``panel`` entry; a bare id is a Bedrock judge."""
    provider, model_id = _split_arm(text)
    return {"model_id": model_id, **({"provider": provider} if provider else {})}


def build_eval_request(args: argparse.Namespace) -> EvaluationRequest:
    """The ``EvaluationRequest`` these arguments describe.

    ``--suite FILE`` runs a test suite; ``--run`` (repeatable) selects
    ``kind="grade"`` over already-stored runs; otherwise this is a determinism
    experiment over ``-n`` fresh repeats.
    """
    if getattr(args, "suite_spec", None) is not None:
        return build_suite_request(args)
    # `model_id` is only passed when it was actually given: GraderConfig's own
    # default is the built-in judge model, and handing it an explicit None
    # would fail validation rather than fall back to it.
    grader = GraderConfig(
        provider=args.grader_provider or DEFAULT_PROVIDER,
        system_prompt=args.grader_system,
        **({"model_id": args.grader_model} if args.grader_model else {}),
    )
    if args.run:
        return EvaluationRequest(
            kind="grade",
            run_ids=list(args.run),
            rubric=args.rubric,
            grader=grader,
            source="cli",
            tags=cli_tags(args),
        )
    return EvaluationRequest(
        max_cost_usd=getattr(args, "max_cost", None),
        kind="determinism",
        run_config=build_run_request(args),
        n=args.n if args.n is not None else DEFAULT_DETERMINISM_RUNS,
        rubric=args.rubric,
        grader=grader,
        source="cli",
        tags=cli_tags(args),
    )


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #


async def run(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """Execute one run, streaming its text to stdout and its progress to stderr.

    ``aclosing`` is load-bearing exactly as it is in the router: on Ctrl-C the
    generator must be closed promptly so the engine's cancellation path runs
    and the row is persisted as ``cancelled`` rather than left ``running``.
    """
    request = build_run_request(args)
    target: remote.Login | None = getattr(args, "target", None)
    if target is not None:
        _on_stack(err, target)
        events = _remote_run_events(target, request.model_dump(mode="json", by_alias=True))
    else:
        events = execute_run(request, settings=settings, repo=get_history_repo(settings))
    status = "error"
    # True when text has been written whose last character is not a newline.
    # Tracked rather than "has any text been written" because a model that ends
    # its answer with a newline -- markdown and code answers routinely do --
    # needs no second one, and adding it would break the answer-plus-exactly-
    # one-newline contract that makes `run ... > answer.txt` produce a clean
    # file.
    needs_newline = False

    async with aclosing(events):
        async for event in events:
            if args.json:
                _write(out, event.to_json_line())
            elif isinstance(event, TextDeltaEvent):
                if event.text:
                    _write(out, event.text)
                    needs_newline = not event.text.endswith("\n")
            else:
                if needs_newline and isinstance(event, _ENDS_TEXT):
                    _write(out, "\n")
                    needs_newline = False
                _note(err, render.run_progress_line(event))

            if isinstance(event, RunCompleteEvent):
                status = event.status

    # No fallback newline is needed after the loop: `run_complete` is in
    # _ENDS_TEXT and the engine always yields it on every path that reaches
    # here. (The paths that do not -- disconnect, cancellation -- re-raise out
    # of the generator, so nothing after this block would run anyway.)
    return _EXIT_FOR_STATUS.get(status, EXIT_FAILED)


# --------------------------------------------------------------------------- #
# eval
# --------------------------------------------------------------------------- #


async def evaluate(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """Run one evaluation in the foreground and print its result.

    The HTTP API answers ``202`` and runs the job in the background because a
    request cannot wait fifteen minutes. A CLI invocation *is* the job, so this
    drives the engine's seam directly: no job registry, no polling, and Ctrl-C
    means cancel this evaluation rather than "stop watching it".
    """
    if getattr(args, "arm", None) or getattr(args, "all_arms", False):
        return await compare_arms(args, settings, out, err)
    request = build_eval_request(args)
    if getattr(args, "target", None) is not None or getattr(args, "remote", False):
        try:
            return await evaluate_remote(args, request, out, err)
        except _RunsNotOnStack as missing:
            # `eval --run` with ids from this machine's history: the stack has
            # never seen them, so grade them where they are -- and say so.
            _note(err, f"| {missing} on {args.target.url}; grading on this machine instead")
    terminal = await _evaluate_locally(args, request, settings, out, err)
    if request.tags:
        terminal["tags"] = list(request.tags)

    if not args.json:
        for line in render.eval_result_lines(terminal.get("result")):
            _write(err, line + "\n")
        _write(out, render.dumps(terminal) + "\n")

    return _settle(args, request, terminal, err)


async def _evaluate_locally(
    args: argparse.Namespace,
    request: EvaluationRequest,
    settings: Settings,
    out: TextIO,
    err: TextIO,
) -> dict[str, Any]:
    """Create the evaluation's history row, run it here, and return its terminal state."""
    repo = get_history_repo(settings)

    if request.kind == "grade":
        # Same synchronous check the router makes: an unknown run id is an error
        # now, not a job that fails a few seconds in.
        for run_id in request.run_ids:
            repo.get_run(run_id)

    record = repo.create_evaluation(
        kind=request.kind,
        run_ids=request.run_ids if request.kind == "grade" else [],
        config=request.stored_config(),
        status="pending",
    )

    def emit(entry: dict[str, Any]) -> None:
        if args.json:
            # The job log's own serializer, so `--json` emits byte-for-byte the
            # lines `GET /evaluations/{id}/events` serves.
            _write(out, to_json_line(entry))
        else:
            _note(err, render.eval_progress_line(entry))

    terminal = await execute_evaluation_with_seam(
        request,
        emit,
        LocalEvalStore(record.id, repo),
        deps=EvalDeps(
            settings=settings,
            model_factory=lambda req: build_model(req, settings),
            judge_factory=lambda model_id, provider="bedrock": build_judge_model(
                model_id, settings, provider
            ),
            repo=repo,
        ),
        evaluation_id=record.id,
    )
    return terminal


# --------------------------------------------------------------------------- #
# eval --arm: one suite, several models
# --------------------------------------------------------------------------- #


def _split_arm(text: str) -> tuple[str | None, str]:
    """``openai=gpt-4o`` -> ``("openai", "gpt-4o")``; a bare model id has no provider.

    The provider is only taken from a prefix that names one, because model ids
    themselves contain ``:`` and ``.`` (``llama3.1:8b``) and, on some gateways,
    ``=``.
    """
    provider, separator, model_id = text.partition("=")
    if separator and provider in PROVIDERS and model_id:
        return provider, model_id
    return None, text


def declared_plan(args: argparse.Namespace) -> arms_module.ArmPlan | None:
    """The arms the suite file declares (``--baseline`` applied), or ``None`` for none."""
    _, keys = arms_module.split_file_keys(dict(args.suite_spec))
    plan = arms_module.expand(keys, Path(args.suite).parent)
    if plan is not None and getattr(args, "baseline", None):
        plan = arms_module.with_baseline(plan, args.baseline)
    return plan


def build_arm_requests(args: argparse.Namespace) -> list[EvaluationRequest]:
    """One ``kind="suite"`` request per arm: the same suite, a different variant.

    With ``--all-arms`` the variants are the file's ``arms:`` / ``matrix:`` (a
    model and a prompt each). With ``--arm`` they are ad-hoc models, each exactly
    what ``eval --suite FILE -m MODEL`` builds. Either way an arm is an ordinary
    evaluation with its own history row, cost and budget, and naming the same
    arm twice is refused up front rather than after the first one ran.
    """
    if getattr(args, "all_arms", False):
        plan = declared_plan(args)
        if plan is None:
            raise AppError("--all-arms needs `arms:` or `matrix:` in the suite file")
        return [build_suite_request(args, arm=spec) for spec in plan.arms]

    requests: list[EvaluationRequest] = []
    labels: set[str] = set()
    for text in args.arm:
        provider, model_id = _split_arm(text)
        arm_args = argparse.Namespace(**vars(args))
        arm_args.model = model_id
        if provider is not None:
            arm_args.provider = provider
        request = build_suite_request(arm_args)
        assert request.suite is not None
        label = Arm(request.suite.run_config.provider, model_id, None, "pending", None).label
        if label in labels:
            raise AppError(
                f"--arm {text}: {label} is already an arm; each must be a different model"
            )
        labels.add(label)
        requests.append(request)
    baseline_reference(args, requests)  # a bad --baseline is a usage error, not a late surprise
    return requests


def _label(request: EvaluationRequest) -> str:
    """What a request's arm is called in a comparison: its name, else ``provider:model``."""
    if request.arm is not None:
        return request.arm.name
    assert request.suite is not None
    config = request.suite.run_config
    return f"{config.provider}:{config.model_id}"


def baseline_reference(args: argparse.Namespace, requests: list[EvaluationRequest]) -> str | None:
    """The arm to measure against, as a comparison label, or ``None`` to only rank.

    For ``--all-arms`` the baseline is already tagged on the requests (the file's
    choice, or ``--baseline``). For ad-hoc ``--arm`` models it is whichever
    ``--baseline`` names, as it was typed after ``--arm`` or as a label.
    """
    wanted = getattr(args, "baseline", None)
    if wanted is None or getattr(args, "all_arms", False):
        return None
    labels = [_label(request) for request in requests]
    for text, label in zip(args.arm, labels, strict=True):
        if wanted in (text, label):
            return label
    raise AppError(f"--baseline {wanted}: not one of the --arm models ({', '.join(labels)})")


def _estimate_lines(requests: list[EvaluationRequest]) -> list[str]:
    """What the whole comparison is about to do, before it does it."""
    runs = sum(request.planned_runs for request in requests)
    prior = sum(
        budget.prior_per_run(job.run_config for job in planned_jobs(request)) * request.planned_runs
        for request in requests
    )
    cost = f"; the runs alone ~{render.usd(prior)} before judging (estimate)" if prior else ""
    classifying = sum(
        request.suite.planned_classifications for request in requests if request.suite is not None
    )
    judged = f"; {classifying} judge calls to classify the cases" if classifying else ""
    return [f"| {len(requests)} arms, {runs} runs in all{cost}{judged}"]


async def compare_arms(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO
) -> int:
    """Run the suite once per arm, one after another, and print how they compare.

    Arms run in sequence so each keeps the engine's own concurrency limit and
    ``--max-cost`` bounds each arm separately. An arm that fails does not stop
    the others: the comparison says which produced a result. The exit code is
    ``0`` when every arm completed and the first failing arm's otherwise, and
    ``3`` with ``--require-ready`` when a candidate is not ready.
    """
    requests = build_arm_requests(args)
    for line in _estimate_lines(requests):
        _note(err, line)
    evaluations: list[dict[str, Any]] = []
    code = EXIT_OK
    for request in requests:
        _note(err, f"| arm {_label(request)}")
        terminal = await _evaluate_locally(args, request, settings, out, err)
        status = str(terminal.get("status"))
        if code == EXIT_OK:
            code = _EXIT_FOR_STATUS.get(status, EXIT_FAILED)
        if not args.json:
            for line in render.eval_result_lines(terminal.get("result")):
                _write(err, line + "\n")
        # The shape the API serves, so this comparison is the one the web app would show.
        evaluations.append(
            {
                "id": terminal.get("evaluation_id"),
                "kind": "suite",
                "status": status,
                "config": request.stored_config(),
                "result": terminal.get("result"),
            }
        )

    comparison = build_comparison(evaluations, baseline=baseline_reference(args, requests))
    return _present(args, comparison, code, out, err)


def _present(
    args: argparse.Namespace, comparison: dict[str, Any], code: int, out: TextIO, err: TextIO
) -> int:
    """Print a comparison (JSON to stdout, the human table to stderr) and settle the exit code."""
    if args.json:
        _write(out, json.dumps({"type": "comparison", **comparison}, default=str) + "\n")
    else:
        for line in render.comparison_lines(comparison):
            _write(err, line + "\n")
        _write(out, render.dumps(comparison) + "\n")
    if getattr(args, "require_ready", False) and code == EXIT_OK:
        unready = readiness_failures(comparison)
        for line in unready:
            _note(err, f"| not ready: {line}")
        if unready:
            _save_plan(args, comparison, err)
            return gating.EXIT_GATE_FAILED
        _note(err, "| every candidate is ready")
    _save_plan(args, comparison, err)
    return code


def _save_plan(args: argparse.Namespace, comparison: dict[str, Any], err: TextIO) -> None:
    """Write the fallback plan the comparison supports, when ``--save`` asked for one."""
    path: Path | None = getattr(args, "save", None)
    if path is None:
        return
    suite: Path | None = getattr(args, "suite", None)
    document = plan_module.build(
        comparison,
        suite_file=Path(os.path.relpath(suite, path.resolve().parent)).as_posix()
        if suite is not None
        else None,
        max_age_days=args.max_age_days or plan_module.DEFAULT_MAX_AGE_DAYS,
    )
    try:
        path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        raise AppError(f"--save {path}: {exc.strerror or exc}") from None
    ready = [entry["label"] for entry in document["fallbacks"]]
    _note(
        err,
        f"| plan written to {path}: "
        + (
            f"ready to stand in for {document['baseline']['label']}: {', '.join(ready)}"
            if ready
            else "no arm is ready"
        ),
    )


async def plan(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """``plan check``: does a saved fallback plan still describe what would run?

    Offline: reads the plan and the suite file, calls no model. Exit ``3`` when
    the plan is stale, so a CI job or a deploy can hold on it.
    """
    try:
        document = plan_module.load(json.loads(args.file.read_text(encoding="utf-8")))
    except OSError as exc:
        raise AppError(f"{args.file}: {exc.strerror or exc}") from None
    except json.JSONDecodeError:
        raise AppError(f"{args.file}: not valid JSON") from None
    recorded = document["suite"].get("file")
    suite_path: Path | None = args.suite or (
        args.file.resolve().parent / recorded if recorded else None
    )
    spec = None
    if suite_path is not None and suite_path.is_file():
        try:
            spec = yaml.safe_load(suite_path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise AppError(f"{suite_path}: cannot read the suite: {exc}") from None
        if not isinstance(spec, dict):
            raise AppError(f"{suite_path}: expected a mapping at the top level")
    base_dir = suite_path.parent if suite_path is not None else args.file.resolve().parent
    findings = plan_module.check(document, spec, base_dir, datetime.now(UTC))
    stale = [finding for finding in findings if finding.stale]
    if args.json:
        payload = {
            "type": "plan_check",
            "stale": bool(stale),
            "findings": [dataclasses.asdict(finding) for finding in findings],
        }
        _write(out, json.dumps(payload) + "\n")
    else:
        for finding in findings:
            _write(err, f"{'stale' if finding.stale else 'note'}: {finding.message}\n")
        if not stale:
            ready = ", ".join(entry["label"] for entry in document["fallbacks"]) or "none"
            _write(err, f"plan is current; ready fallbacks: {ready}\n")
    return gating.EXIT_GATE_FAILED if stale else EXIT_OK


def readiness_failures(comparison: dict[str, Any]) -> list[str]:
    """``label: status`` for every candidate that is not ``ready`` (or cannot be measured)."""
    return [
        f"{arm['label']} ({(arm.get('vs_baseline') or {}).get('status', 'not measured')})"
        for arm in comparison["arms"]
        if comparison["baseline"]
        and not arm["baseline"]
        and (arm.get("vs_baseline") or {}).get("status") != "ready"
    ]


async def compare_stored(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO
) -> int:
    """Compare evaluations that have already run: no model calls, no cost.

    Reads them from this machine's history, or from the signed-in stack (which
    runs the same comparison the web app shows). Useful for choosing a
    different baseline, or judging by a different bar, without re-running.
    """
    target: remote.Login | None = getattr(args, "target", None)
    if target is not None:
        _on_stack(err, target)
        async with remote.http_client() as http:
            comparison = await remote.RemoteApi(http, target).get(
                "/evaluations/compare", {"ids": args.ids, "baseline": args.baseline}
            )
    else:
        repo = get_history_repo(settings)
        loaded = [
            EvaluationDetail.model_validate(repo.get_evaluation(evaluation_id)).model_dump()
            for evaluation_id in args.ids
        ]
        comparison = build_comparison(loaded, baseline=args.baseline)
    return _present(args, comparison, EXIT_OK, out, err)


def _gate_for(args: argparse.Namespace, request: EvaluationRequest) -> gating.Gate:
    """The bar this invocation set. ``--gate`` brings in the suite file's own."""
    min_pass_rate = None
    if getattr(args, "gate", False) and request.suite is not None:
        min_pass_rate = 1.0 if request.suite.min_pass_rate is None else request.suite.min_pass_rate
    return gating.Gate(
        fail_under=getattr(args, "fail_under", None),
        fail_on_case_failure=getattr(args, "fail_on_case_failure", False),
        min_pass_rate=min_pass_rate,
    )


def _settle(
    args: argparse.Namespace, request: EvaluationRequest, terminal: dict[str, Any], err: TextIO
) -> int:
    """The exit code for a finished evaluation, after the JUnit report and the gate.

    The harness's own verdict comes first: an evaluation that errored is ``1``
    and a cancelled one ``130`` whatever the gate says, because there is no
    result to hold to a bar. Only a completed one can be ``3``.
    """
    junit = getattr(args, "junit", None)
    if junit is not None:
        try:
            junit.write_text(gating.junit_xml(terminal), encoding="utf-8")
        except OSError as exc:
            raise AppError(f"--junit {junit}: {exc.strerror or exc}") from None
        _note(err, f"| JUnit report written to {junit}")
    status = str(terminal.get("status"))
    code = _EXIT_FOR_STATUS.get(status, EXIT_FAILED)
    gate = _gate_for(args, request)
    if code != EXIT_OK or not gate.active:
        return code
    reasons = gating.check(gate, terminal.get("result"))
    if reasons:
        for reason in reasons:
            _note(err, f"| gate failed: {reason}")
        return gating.EXIT_GATE_FAILED
    _note(err, "| gate passed")
    return EXIT_OK


# --------------------------------------------------------------------------- #
# eval on a stack, login, logout, whoami
# --------------------------------------------------------------------------- #


class _RunsNotOnStack(Exception):
    """``eval --run`` named runs the stack does not have; the message is the stack's."""


def _choose_lane(health: dict[str, Any], url: str) -> str:
    """The lane the server's own UI would pick: the cloud one when it has it.

    A deployed server has no local lane at all; a laptop's ``serve`` usually
    has no cloud lane. Asked rather than assumed, so ``--remote`` works against
    either without a flag.
    """
    if (health.get("cloud_evals") or {}).get("configured"):
        return "cloud"
    if (health.get("local_evals") or {}).get("available", True):
        return "local"
    raise remote.RemoteError(f"{url} has no evaluation lane configured")


def _remote_payload(request: EvaluationRequest) -> dict[str, Any]:
    """The evaluation request as sent to a stack: without CLI-only settings.

    ``min_pass_rate`` is read by the CLI's own gate (on the local ``request``,
    after the result comes back) and never by the server. ``Suite`` forbids
    unknown fields, so a stack running older server code would reject a
    suite that carried it; it is always left out of what is sent.

    The suite's ``tags`` are left out for the same reason: the request's own
    ``tags`` already hold them (validation merged them in), and the request
    ignores unknown fields, so an older stack just runs it untagged.
    """
    body = request.model_dump(mode="json")
    if isinstance(body.get("suite"), dict):
        body["suite"].pop("min_pass_rate", None)
        body["suite"].pop("tags", None)
    if not body.get("tags"):
        body.pop("tags", None)
    return body


async def evaluate_remote(
    args: argparse.Namespace, request: EvaluationRequest, out: TextIO, err: TextIO
) -> int:
    """Run the evaluation on the signed-in stack and follow it from here.

    The server owns it -- it runs there, is stored there, and is listed in that
    server's UI -- and this command renders its event stream exactly as it
    renders a local one. Ctrl-C cancels it on the server, as it would locally;
    ``--detach`` submits and returns instead of following.
    """
    login = getattr(args, "target", None)
    if login is None:
        raise remote.NotSignedInError(
            "not signed in to a stack: run `nimbus login --url https://<your-stack>`"
        )

    async with remote.http_client() as http:
        api = remote.RemoteApi(http, login)
        execution = _choose_lane(await api.health(), login.url)
        body = _remote_payload(request.model_copy(update={"execution": execution}))
        try:
            created = await api.submit(body)
        except remote.RemoteNotFoundError as exc:
            # Refused before anything started, so falling back cannot run
            # anything twice. Only when the stack was the default, not asked for.
            if request.kind == "grade" and not getattr(args, "remote", False):
                raise _RunsNotOnStack(exc.message) from None
            raise
        evaluation_id = created["id"]
        link = remote.evaluation_link(login.url, evaluation_id)
        _note(err, f"| evaluation {evaluation_id} submitted to {login.url} ({execution} lane)")
        _note(err, f"| {link}")

        if args.detach:
            detached = {"evaluation_id": evaluation_id, "url": link}
            if request.tags:
                detached["tags"] = list(request.tags)
            _write(out, render.dumps(detached) + "\n")
            return EXIT_OK

        try:
            async for entry in api.events(evaluation_id):
                if args.json:
                    _write(out, to_json_line(entry))
                else:
                    _note(err, render.eval_progress_line(entry))
        except asyncio.CancelledError:
            # Ctrl-C: the evaluation is the server's, so stopping here would
            # leave it running with nobody watching. Cancel it there too.
            _note(err, f"| cancelling {evaluation_id} on the server")
            with contextlib.suppress(Exception):
                await asyncio.wait_for(api.cancel(evaluation_id), timeout=10)
            raise

        final = await api.evaluation(evaluation_id)

    terminal = {
        "evaluation_id": evaluation_id,
        "status": final.get("status"),
        "result": final.get("result"),
        "error": final.get("error"),
        "run_ids": final.get("run_ids") or [],
        "url": link,
    }
    if request.tags:
        terminal["tags"] = list(request.tags)
    if not args.json:
        for line in render.eval_result_lines(terminal["result"]):
            _write(err, line + "\n")
        _write(out, render.dumps(terminal) + "\n")
        _note(err, f"| {link}")
    return _settle(args, request, terminal, err)


def _prompt(err: TextIO, stdin: TextIO, label: str) -> str:
    _write(err, label)
    err.flush()
    return stdin.readline().strip()


async def login(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """Sign in to a stack and save the login; commands run there from then on.

    The password comes from the terminal without echo, or from stdin with
    ``--password-stdin`` (for scripts); it is sent to the user pool and never
    stored. An invited user's first sign-in sets their permanent password here.
    """
    stdin: TextIO = args.stdin
    previous = remote.load_login()
    raw_url = args.url or (previous.url if previous else None)
    if not raw_url:
        raise remote.RemoteError("which server? pass --url https://<your-stack>")
    url = remote.normalize_url(raw_url)

    async with remote.http_client() as http:
        health = await remote.discover(http, url)
        auth = health.get("auth") or {}
        if not auth.get("required"):
            remote.save_login(remote.Login(url=url))
            _note(err, f"| {url} does not require sign-in; commands now run there")
            _note(err, "| pass --local to use this machine, or `nimbus logout` to stop")
            if args.json:
                _write(out, render.dumps({"url": url, "email": None}) + "\n")
            return EXIT_OK

        # Before anything is asked for: a pool this server made up gets no password.
        pool = remote.checked_pool(auth, url)
        email = args.email or (previous.email if previous and previous.url == url else None)
        if not email:
            if not stdin.isatty():
                raise remote.RemoteError("pass --email when not signing in from a terminal")
            email = _prompt(err, stdin, "Email: ")
        if args.password_stdin:
            password = stdin.readline().rstrip("\n")
        elif stdin.isatty():
            password = getpass.getpass("Password: ", stream=err)
        else:
            raise remote.RemoteError("pass --password-stdin to read the password from stdin")
        if not email or not password:
            raise remote.RemoteError("an email and a password are required")

        cognito = remote.Cognito(http, pool["region"], pool["client_id"])
        outcome = await cognito.sign_in(email, password)
        if isinstance(outcome, remote.NewPasswordRequired):
            if not stdin.isatty():
                raise remote.RemoteError(
                    "this account must set a new password first: sign in once from a "
                    "terminal (or the web UI) to choose one"
                )
            _note(err, "| this is your first sign-in: choose a new password")
            new_password = getpass.getpass("New password: ", stream=err)
            if new_password != getpass.getpass("Repeat new password: ", stream=err):
                raise remote.RemoteError("the two passwords did not match")
            outcome = await cognito.set_new_password(email, new_password, outcome.session)

    remote.save_login(
        remote.Login(
            url=url,
            auth=pool,
            email=email,
            id_token=outcome.id_token,
            refresh_token=outcome.refresh_token,
            expires_at=outcome.expires_at,
        )
    )
    _note(err, f"| signed in to {url} as {email}; commands now run there")
    await _warn_if_not_granted(url, err)
    _note(err, "| pass --local to use this machine, or `nimbus logout` to stop")
    if args.json:
        _write(out, render.dumps({"url": url, "email": email}) + "\n")
    return EXIT_OK


async def _warn_if_not_granted(url: str, err: TextIO) -> None:
    """Say so now if the stack will refuse this account, not on its first command.

    A shared user pool signs anyone in who has an account; the stack may still
    require a group this account is not in. Best effort: anything other than a
    clear refusal (the stack is slow, say) is left for the first real command.
    """
    login = remote.load_login()
    if login is None:
        return
    try:
        async with remote.http_client() as http:
            probe = remote.RemoteApi(http, login, refresh_on_401=False)
            await probe.get("/runs", {"limit": 1})
    except remote.RemoteForbiddenError as exc:
        _note(err, f"| but {url} refuses this account: {exc.message}")
        _note(err, "| ask the stack's owner to grant you access (`make grant-access EMAIL=...`)")
    except remote.RemoteError:
        return


async def logout(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """Forget the saved login, revoking its refresh token first (best effort)."""
    saved = remote.load_login()
    if saved is None:
        _note(err, "| not signed in")
        return EXIT_OK
    if saved.auth is not None and saved.refresh_token:
        # Best effort: an unreachable pool must not stop someone signing out
        # of this machine, which is what the file deletion does.
        with contextlib.suppress(remote.RemoteError):
            async with remote.http_client() as http:
                await remote.cognito_for(http, saved).revoke(saved.refresh_token)
    remote.clear_login()
    _note(err, f"| signed out of {saved.url}; commands run on this machine again")
    return EXIT_OK


async def whoami(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """Where commands run: which stack, and as whom. Offline."""
    saved = remote.load_login()
    if saved is None:
        raise remote.NotSignedInError(
            "not signed in: commands run on this machine (`nimbus login --url https://...` "
            "to use a stack)"
        )
    remaining = None if saved.expires_at is None else int(saved.expires_at - time.time())
    if args.json:
        _write(
            out,
            render.dumps({"url": saved.url, "email": saved.email, "expires_in": remaining}) + "\n",
        )
        return EXIT_OK
    who = saved.email or "(no sign-in required)"
    _write(out, f"{who} @ {saved.url}\n")
    if remaining is not None:
        state = f"valid for {remaining // 60} more minutes" if remaining > 0 else "expired"
        _note(err, f"| token {state}; it is refreshed automatically")
    _note(err, "| commands run on this stack; pass --local to use this machine")
    return EXIT_OK


# --------------------------------------------------------------------------- #
# Discovery: models, tools
# --------------------------------------------------------------------------- #


async def models(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """List every model reachable from this machine, across every provider.

    Same aggregation as ``GET /models``, including its degrade-to-empty
    behaviour: a provider that fails to list contributes nothing and does not
    fail the command.
    """
    target: remote.Login | None = getattr(args, "target", None)
    if target is not None:
        return await _models_on_stack(args, target, out, err)
    result = await ProviderCatalog().collect(settings, ModelCatalog())

    if args.json:
        _write(
            out,
            render.dumps(
                {"models": result.models, "providers": result.providers, "cached": result.cached}
            )
            + "\n",
        )
        return EXIT_OK

    rows = _model_rows(result.models)
    if rows:
        _write(out, render.table(rows, ["PROVIDER", "MODEL ID", "NAME"]) + "\n")

    checks = diagnose.provider_checks(settings, result)
    for check in checks:
        if check.status == "fail":
            _note(err, f"| {check.name}: {check.detail}")
            _note(err, f"|   fix: {check.fix}")
    unconfigured = [check for check in checks if check.status == "off"]
    if unconfigured:
        listed = ", ".join(f"{check.name} ({check.fix})" for check in unconfigured)
        _note(err, f"| not configured: {listed}")
    if not rows:
        _note(err, "| no models available: `nimbus doctor` checks your setup")
    return EXIT_OK


def _model_rows(entries: list[dict[str, Any]]) -> list[list[str]]:
    return [
        [entry.get("source", ""), entry.get("model_id", ""), entry.get("name", "")]
        for entry in entries
    ]


async def _models_on_stack(
    args: argparse.Namespace, login: remote.Login, out: TextIO, err: TextIO
) -> int:
    """The stack's ``GET /models``: what runs *there* can use, not what this machine can."""
    _on_stack(err, login)
    async with remote.http_client() as http:
        payload = await remote.RemoteApi(http, login).get("/models")
    if args.json:
        _write(out, render.dumps(payload) + "\n")
        return EXIT_OK
    rows = _model_rows(payload.get("models") or [])
    if rows:
        _write(out, render.table(rows, ["PROVIDER", "MODEL ID", "NAME"]) + "\n")
    unconfigured = [
        name
        for name, block in (payload.get("providers") or {}).items()
        if not (block or {}).get("configured")
    ]
    if unconfigured:
        _note(err, f"| not configured on the stack: {', '.join(unconfigured)}")
    if not rows:
        _note(err, "| the stack offers no models")
    return EXIT_OK


async def tools(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """List the toolsets a run may name with ``--toolset``."""
    target: remote.Login | None = getattr(args, "target", None)
    if target is not None:
        _on_stack(err, target)
        async with remote.http_client() as http:
            payload = await remote.RemoteApi(http, target).get("/tools")
        toolsets = payload.get("toolsets") or []
    else:
        toolsets = [{"name": name, "tools": names} for name, names in list_handlers().items()]
    if args.json:
        _write(out, render.dumps({"toolsets": toolsets}) + "\n")
        return EXIT_OK

    rows = [[entry["name"], ", ".join(entry["tools"])] for entry in toolsets]
    if rows:
        _write(out, render.table(rows, ["TOOLSET", "TOOLS"]) + "\n")
    else:
        _note(err, "| no toolsets registered")
    return EXIT_OK


# --------------------------------------------------------------------------- #
# History: runs, show
# --------------------------------------------------------------------------- #


async def runs(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """List stored runs, newest first."""
    target: remote.Login | None = getattr(args, "target", None)
    if target is not None:
        return await _runs_on_stack(args, target, out, err)
    repo: HistoryRepo = get_history_repo(settings)
    records, next_cursor = repo.list_runs(
        model_id=args.model, status=args.status, limit=args.limit, cursor=args.cursor
    )

    if args.json:
        items = [RunDetail.model_validate(record).model_dump() for record in records]
        _write(out, render.dumps({"items": items, "next_cursor": next_cursor}) + "\n")
        return EXIT_OK

    rows = [
        [
            record.id,
            record.ts.isoformat(timespec="seconds"),
            record.status,
            record.model_id,
        ]
        for record in records
    ]
    _run_table(rows, next_cursor, out, err)
    return EXIT_OK


def _run_table(rows: list[list[str]], next_cursor: str | None, out: TextIO, err: TextIO) -> None:
    if rows:
        _write(out, render.table(rows, ["ID", "WHEN", "STATUS", "MODEL"]) + "\n")
    else:
        _note(err, "| no runs stored")
    if next_cursor:
        _note(err, f"| more: --cursor {next_cursor}")


def _when(value: Any) -> str:
    """A server timestamp as the local table shows one: to the second."""
    try:
        return datetime.fromisoformat(str(value)).isoformat(timespec="seconds")
    except ValueError:
        return str(value)


async def _runs_on_stack(
    args: argparse.Namespace, login: remote.Login, out: TextIO, err: TextIO
) -> int:
    _on_stack(err, login)
    async with remote.http_client() as http:
        page = await remote.RemoteApi(http, login).get(
            "/runs",
            {
                "limit": args.limit,
                "model_id": args.model,
                "status": args.status,
                "cursor": args.cursor,
            },
        )
    items, next_cursor = page.get("items") or [], page.get("next_cursor")
    if args.json:
        _write(out, render.dumps({"items": items, "next_cursor": next_cursor}) + "\n")
        return EXIT_OK
    rows = [
        [item["id"], _when(item.get("ts")), item.get("status", ""), item.get("model_id", "")]
        for item in items
    ]
    _run_table(rows, next_cursor, out, err)
    return EXIT_OK


async def show(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """Print one stored run or evaluation as JSON.

    Runs and evaluations share an id namespace from the caller's point of view
    -- they have an id and they want to see it -- so this looks in both rather
    than making them remember which kind of thing they are holding.
    """
    target: remote.Login | None = getattr(args, "target", None)
    if target is not None:
        _on_stack(err, target)
        async with remote.http_client() as http:
            api = remote.RemoteApi(http, target)
            for path in (f"/runs/{args.id}", f"/evaluations/{args.id}"):
                with contextlib.suppress(remote.RemoteNotFoundError):
                    _write(out, render.dumps(await api.get(path)) + "\n")
                    return EXIT_OK
        raise NotFoundError(f"No run or evaluation with id {args.id!r} on {target.url}")

    repo: HistoryRepo = get_history_repo(settings)
    try:
        record = repo.get_run(args.id)
    except NotFoundError:
        try:
            evaluation = repo.get_evaluation(args.id)
        except NotFoundError:
            # Report what was actually asked. "No evaluation with that id" is a
            # confusing thing to hear back when you typed a run id.
            raise NotFoundError(f"No run or evaluation with id {args.id!r}") from None
        _write(out, render.dumps(EvaluationDetail.model_validate(evaluation).model_dump()) + "\n")
        return EXIT_OK

    _write(out, render.dumps(RunDetail.model_validate(record).model_dump()) + "\n")
    return EXIT_OK


async def _fetch_run(
    run_id: str, args: argparse.Namespace, settings: Settings, err: TextIO
) -> dict[str, Any]:
    """One stored run as a plain dict, from the signed-in stack or this machine."""
    target: remote.Login | None = getattr(args, "target", None)
    if target is not None:
        _on_stack(err, target)
        async with remote.http_client() as http:
            try:
                return await remote.RemoteApi(http, target).get(f"/runs/{run_id}")
            except remote.RemoteNotFoundError:
                raise NotFoundError(f"No run with id {run_id!r} on {target.url}") from None
    return RunDetail.model_validate(get_history_repo(settings).get_run(run_id)).model_dump()


async def promote(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """Turn a stored run into a suite case.

    Without ``--suite`` the case is printed, ready to paste. With it, the case
    is appended to that file (created if missing), which is only done when the
    result reads back exactly as intended: see :mod:`nimbus.suite_edit`.
    """
    run = await _fetch_run(args.run_id, args, settings, err)
    case = suite_edit.case_from_run(
        run,
        case_id=args.case_id,
        expected=args.expected,
        criteria=args.criteria,
        critical=args.critical,
    )
    path = args.suite
    if path is None:
        _write(out, suite_edit.render_case(case))
        return EXIT_OK

    as_json = path.suffix.lower() == ".json"
    try:
        existing = path.read_text(encoding="utf-8") if path.exists() else None
        if existing is None:
            updated = suite_edit.new_suite_text(run, case, as_json=as_json)
        else:
            updated = suite_edit.append_case(existing, case, as_json=as_json)
        path.write_text(updated, encoding="utf-8")
    except suite_edit.SuiteEditError as exc:
        raise AppError(
            f"--suite {path}: {exc.message}; `nimbus promote {args.run_id}` prints the case to add"
        ) from None
    except OSError as exc:
        raise AppError(f"--suite {path}: {exc.strerror or exc}") from None
    verb = "created" if existing is None else "added case to"
    _note(err, f"| {verb} {path}: {case['id']}")
    return EXIT_OK


# --------------------------------------------------------------------------- #
# Getting started: init, doctor
# --------------------------------------------------------------------------- #

#: The starter suite `init` writes -- byte for byte the documented example
#: (docs/examples/support-suite.yaml), which a test keeps true.
STARTER_SUITE = "starter-suite.yaml"
_STARTER_MODEL_LINE = "  model_id: amazon.nova-lite-v1:0\n"


def starter_suite(model: str | None = None) -> str:
    text = resources.files("nimbus.cli").joinpath(STARTER_SUITE).read_text(encoding="utf-8")
    if model:
        text = text.replace(_STARTER_MODEL_LINE, f"  model_id: {model}\n", 1)
    return text


async def init(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """Write a commented starter suite to edit into your own; never over an existing file."""
    path = args.file
    if path.exists() and not args.force:
        raise AppError(f"{path} already exists; pass --force to replace it")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(starter_suite(args.model), encoding="utf-8")
    if args.json:
        _write(out, render.dumps({"path": str(path)}) + "\n")
    _note(err, f"| wrote {path}: four example cases for a support prompt")
    _note(err, f"| run it:   nimbus eval --suite {path}")
    _note(err, "| models:   nimbus models   (then -m <model id>, or edit run_config.model_id)")
    return EXIT_OK


_DOCTOR_MARK = {"ok": "ok", "off": "--", "fail": "!!"}


async def doctor(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """Check everything nimbus needs, and say what to do about what is missing.

    Exits ``1`` when something that is set up is broken, so it can gate a
    script; things that are simply not set up (a provider you do not use) are
    listed, not failures -- unless nothing at all can run a model.
    """
    from nimbus.cli.main import version

    catalog = await ProviderCatalog().collect(settings, ModelCatalog())
    local = diagnose.provider_checks(settings, catalog)
    login = remote.load_login()
    stack = await diagnose.stack_checks(login)
    checks = [diagnose.history_check(settings), *local, *stack]
    if not any(check.status == "ok" for check in (*local, *stack)):
        checks.append(
            diagnose.Check(
                "models",
                "fail",
                "nothing can run a model: no provider here, no stack",
                "set up one provider above, or sign in to a stack",
            )
        )
    healthy = not any(check.status == "fail" for check in checks)

    if args.json:
        _write(
            out,
            render.dumps(
                {
                    "version": version(),
                    "ok": healthy,
                    "checks": [
                        {"name": c.name, "status": c.status, "detail": c.detail, "fix": c.fix}
                        for c in checks
                    ],
                }
            )
            + "\n",
        )
    else:
        _write(out, f"nimbus {version()} (Python {platform.python_version()})\n\n")
        width = max(len(check.name) for check in checks)
        for check in checks:
            mark = _DOCTOR_MARK[check.status]
            _write(out, f"{mark}  {check.name.ljust(width)}  {check.detail}\n")
            if check.fix and check.status != "ok":
                _write(out, f"{' ' * (width + 6)}-> {check.fix}\n")
        problems = sum(1 for check in checks if check.status == "fail")
        _note(err, "| all good" if healthy else f"| {problems} problem{'s' * (problems != 1)}")
    return EXIT_OK if healthy else EXIT_FAILED


# --------------------------------------------------------------------------- #
# serve
# --------------------------------------------------------------------------- #


def serve(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """Boot the HTTP API, which is what the web UI talks to.

    The UI is one way to use the harness, not the way, so starting it is a
    subcommand rather than a separate entry point people have to learn.

    **Deliberately not a coroutine.** ``uvicorn.run`` is the synchronous
    runner: it calls ``asyncio.run`` itself, and with ``--reload`` it forks a
    supervisor. Called from inside an already-running loop it raises
    ``RuntimeError: asyncio.run() cannot be called from a running event loop``,
    so this is the one command the dispatcher must invoke directly rather than
    through ``asyncio.run`` -- which is why it is declared ``def``, not
    ``async def``, and why the dispatcher branches on that.
    """
    import uvicorn

    _note(err, f"| serving nimbus on http://{args.host}:{args.port}")
    uvicorn.run(
        "nimbus.main:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        log_level=args.log_level,
    )
    return EXIT_OK
