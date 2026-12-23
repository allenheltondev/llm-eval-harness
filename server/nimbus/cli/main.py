"""``nimbus`` -- the command-line entry point.

The CLI is the primary way to drive the harness: one run, one evaluation, the
history behind them, and the model/toolset catalogues that say what is
available. ``nimbus serve`` starts the HTTP API for anyone who would
rather click, which makes the web UI one front door rather than the front door.

On this machine, commands call the same engine functions the routers call,
against the same history store. Signed in to a stack (``nimbus login``), they
call that stack's API instead and render its answers the same way, so a local
run and a run on a deployed stack differ in where they execute and nothing else.

Conventions this file exists to enforce:

* **stdout is the product, stderr is the commentary.** Redirecting stdout gets
  you the model's text, the JSON document, or the table -- never progress.
* **``--json`` on every command.** Human output is for humans; ``--json`` is
  the contract for scripts and for anything wrapping this as an MCP server.
* **Exit codes mean something.** ``0`` finished, ``1`` the harness failed,
  ``2`` the invocation was wrong, ``3`` an evaluation ran but missed the bar a
  gate flag set (``--fail-under``, ``--fail-on-case-failure``, ``--gate``),
  ``130`` cancelled. Without a gate flag an ``F`` grade is ``0``: the
  evaluation succeeded in telling you the answer is bad.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import logging
import os
import sys
from collections.abc import Awaitable, Callable
from importlib import metadata
from pathlib import Path
from typing import TextIO

import yaml
from pydantic import ValidationError

from nimbus.cli import (
    auto_tags,
    bench,
    bench_grading,
    bench_suite,
    commands,
    keys_commands,
    mcp_commands,
    remote,
)
from nimbus.cli.commands import EXIT_CANCELLED, EXIT_FAILED
from nimbus.config import Settings
from nimbus.errors import AppError
from nimbus.evals import optimize_export
from nimbus.evals.judge import DEFAULT_JUDGE_MODEL_ID
from nimbus.providers import PROVIDERS
from nimbus.store.db import init_db

#: Exit code argparse itself uses for a bad invocation; reused for the checks
#: argparse cannot express (a prompt that is required only sometimes).
EXIT_USAGE = 2

#: A command returns an exit code, or a coroutine yielding one. Both shapes are
#: allowed because `serve` has to run *outside* the asyncio wrapper -- see the
#: note on it in `commands.py`.
Command = Callable[[argparse.Namespace, Settings, TextIO, TextIO], int | Awaitable[int]]

COMMANDS: dict[str, Command] = {
    "run": commands.run,
    "eval": commands.evaluate,
    "models": commands.models,
    "tools": commands.tools,
    "mcp": mcp_commands.mcp,
    "keys": keys_commands.keys,
    "bench": bench.bench,
    "optimize": optimize_export.optimize,
    "runs": commands.runs,
    "show": commands.show,
    "promote": commands.promote,
    "compare": commands.compare_stored,
    "plan": commands.plan,
    "serve": commands.serve,
    "login": commands.login,
    "logout": commands.logout,
    "whoami": commands.whoami,
    "init": commands.init,
    "doctor": commands.doctor,
}


#: The distribution ``nimbus`` is installed as (``uv tool install``, pip).
DISTRIBUTION = "nimbus-evals"


def version() -> str:
    """The installed version; ``dev`` when running from a tree that is not installed."""
    try:
        return metadata.version(DISTRIBUTION)
    except metadata.PackageNotFoundError:
        return "dev"


class UsageError(Exception):
    """A bad invocation that argparse's own declarations cannot catch."""


# --------------------------------------------------------------------------- #
# The parser
# --------------------------------------------------------------------------- #


#: Help text kept in one place: the global options are declared twice (once on
#: the root parser, once on every subcommand) so that both `nimbus --json
#: run ...` and `nimbus run --json ...` work. People type both.
_JSON_HELP = "machine-readable output on stdout (NDJSON for streams, JSON otherwise)"
_LOCAL_HELP = (
    "use this machine even when signed in to a stack (the default then is the stack; "
    "see `nimbus whoami`)"
)
_VERBOSE_HELP = "also show the log: provider and AWS diagnostics, on stderr"
_DB_HELP = "sqlite history file (default: NIMBUS_DB_PATH, else ~/.local/share/nimbus/history.db)"


def _global_options() -> argparse.ArgumentParser:
    """``--db``, ``--json``, ``--verbose`` and ``--local`` as accepted *after* the subcommand.

    ``default=SUPPRESS`` is what makes the duplication safe: these only set an
    attribute when actually passed, so a subcommand that does not mention them
    leaves the root parser's value standing instead of overwriting it with a
    fresh default.
    """
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument("--db", type=Path, default=argparse.SUPPRESS, help=_DB_HELP)
    parent.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=_JSON_HELP)
    parent.add_argument(
        "-v", "--verbose", action="store_true", default=argparse.SUPPRESS, help=_VERBOSE_HELP
    )
    parent.add_argument("--local", action="store_true", default=argparse.SUPPRESS, help=_LOCAL_HELP)
    return parent


def _run_options() -> argparse.ArgumentParser:
    """Everything that describes a single run -- shared by ``run`` and ``eval``.

    ``--model`` is optional here rather than required because ``eval --run ID``
    grades stored runs and needs no model of its own; the commands that do need
    it say so themselves.
    """
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument("-m", "--model", help="model id, as listed by `nimbus models`")
    # Options below default to None, with the real default applied when the
    # request is built, so "was this passed?" is answerable: `eval --suite`
    # overrides the file's run_config with exactly the options given, and a
    # non-None default would silently override a file's own choice.
    parent.add_argument(
        "--provider",
        choices=PROVIDERS,
        default=None,
        help="which SDK executes the run (default: bedrock)",
    )
    parent.add_argument(
        "-p",
        "--prompt",
        help="the user prompt; '-' or omitted reads stdin",
    )
    parent.add_argument("-s", "--system", help="the system prompt")
    parent.add_argument(
        "--system-file",
        type=Path,
        help="read the system prompt from a file",
    )
    parent.add_argument("--toolset", help="a toolset from `nimbus tools`")
    parent.add_argument(
        "--mcp-server",
        action="append",
        metavar="ID",
        help="a saved MCP server's id whose tools the run may call (repeatable; "
        "save servers on the Tools page)",
    )
    parent.add_argument(
        "--max-tool-iterations",
        type=int,
        default=None,
        help="cap on agent loop turns (default: 10)",
    )
    parent.add_argument("--temperature", type=float, help="sampling temperature")
    parent.add_argument("--top-p", type=float, help="nucleus sampling cutoff")
    parent.add_argument("--max-tokens", type=int, help="cap on generated tokens")
    parent.add_argument("--guardrail-id", help="Bedrock guardrail id (Bedrock provider only)")
    parent.add_argument(
        "--guardrail-version",
        default="DRAFT",
        help="Bedrock guardrail version (default: DRAFT)",
    )
    return parent


def _score(text: str) -> float:
    """``--fail-under``'s value: a score on the same 0-100 scale results use."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if not 0 <= value <= 100:
        raise argparse.ArgumentTypeError(f"a score is 0-100, not {text}")
    return value


def _tag(text: str) -> str:
    """``--tag``'s value: refused here, not by the server after a round trip."""
    if not auto_tags.valid(text):
        raise argparse.ArgumentTypeError(
            f"not a tag: {text!r} (1-100 of A-Z a-z 0-9 . _ : / @ -, starting with a letter "
            "or digit)"
        )
    return text


def build_parser() -> argparse.ArgumentParser:
    """The whole command tree."""
    output = _global_options()
    run_options = _run_options()

    parser = argparse.ArgumentParser(
        prog="nimbus",
        description=(
            "Run, evaluate and compare LLM prompts: on this machine, or on a Nimbus "
            "stack you have signed in to. New here? `nimbus doctor` checks your setup."
        ),
    )
    parser.add_argument("--version", action="version", version=f"nimbus {version()}")
    parser.add_argument("--db", type=Path, default=None, help=_DB_HELP)
    parser.add_argument("--json", action="store_true", default=False, help=_JSON_HELP)
    parser.add_argument("-v", "--verbose", action="store_true", default=False, help=_VERBOSE_HELP)
    parser.add_argument("--local", action="store_true", default=False, help=_LOCAL_HELP)
    subparsers = parser.add_subparsers(dest="command", metavar="<command>")

    run = subparsers.add_parser(
        "run",
        parents=[run_options, output],
        help="execute one run",
        description="Execute one run. The model's text goes to stdout, progress to stderr.",
    )
    run.set_defaults(requires_model=True)

    evaluate = subparsers.add_parser(
        "eval",
        parents=[run_options, output],
        help="run a determinism experiment, grade stored runs, or run a test suite",
        description=(
            "Repeat a prompt N times and grade the batch for determinism; with --run, "
            "grade runs that are already stored; with --suite, run a file of test cases "
            "and grade each one."
        ),
    )
    evaluate.add_argument(
        "-n",
        type=int,
        default=None,
        dest="n",
        help="repeats for a determinism experiment, 2-25 (default: 10)",
    )
    evaluate.add_argument(
        "--suite",
        type=Path,
        metavar="FILE",
        help=(
            "run a test suite from a YAML or JSON file (see docs/suites.md); "
            "run options given here override the file's run_config"
        ),
    )
    evaluate.add_argument(
        "--arm",
        action="append",
        metavar="MODEL",
        help=(
            "with --suite: run the suite on this model, and compare the models side by "
            "side (repeatable; PROVIDER=MODEL, e.g. openai=gpt-4o, picks the provider). "
            "Each arm is a separate stored evaluation; --max-cost applies to each; runs "
            "on this machine"
        ),
    )
    evaluate.add_argument(
        "--all-arms",
        action="store_true",
        help=(
            "with --suite: run every arm the file declares (`arms:` or `matrix:`: a model "
            "and a prompt each) and compare them against the baseline. Run options such as "
            "--temperature apply to every arm"
        ),
    )
    evaluate.add_argument(
        "--baseline",
        metavar="ARM",
        help=(
            "with --all-arms or --arm: the arm the others are measured against (default: "
            "the file's baseline, else the first arm); turns on the fallback analysis"
        ),
    )
    _add_plan_flags(evaluate, "with --all-arms or --arm and a baseline: ")
    evaluate.add_argument(
        "--require-ready",
        action="store_true",
        help=(
            "with a baseline: exit 3 unless every other arm is ready to stand in for it "
            "(inconclusive counts as not ready)"
        ),
    )
    evaluate.add_argument(
        "--run",
        action="append",
        metavar="RUN_ID",
        help="grade this stored run instead of executing new ones; repeatable",
    )
    evaluate.add_argument("--rubric", help="extra rubric text for the judge")
    evaluate.add_argument(
        "--tag",
        action="append",
        type=_tag,
        metavar="TAG",
        help=(
            "label the evaluation, to find it again with ?tag= (repeatable; e.g. "
            "team:search). repo:OWNER/NAME and suite:NAME are added on their own"
        ),
    )
    evaluate.add_argument(
        "--no-auto-tags",
        action="store_true",
        help="do not add the repo:OWNER/NAME and suite:NAME tags",
    )
    evaluate.add_argument(
        "--calibrate",
        action="store_true",
        help=(
            "suites: also have the judge score each case's expected answer and an empty one, "
            "and flag cases where it cannot tell them apart (see docs/suites.md)"
        ),
    )
    evaluate.add_argument(
        "--grader-model",
        default=None,
        help="the judge's model id (default: the built-in judge model)",
    )
    evaluate.add_argument(
        "--grader-provider",
        choices=PROVIDERS,
        default=None,
        help="which SDK runs the judge (default: bedrock)",
    )
    evaluate.add_argument("--grader-system", help="override the judge's system prompt")
    evaluate.add_argument(
        "--panel-judge",
        action="append",
        metavar="MODEL",
        help=(
            "with --suite: add a judge to the panel (repeatable; PROVIDER=MODEL picks "
            "the provider, a bare id is a Bedrock model). Each judge grades every "
            "answer; a case's score is their mean. Replaces the file's `panel`"
        ),
    )
    evaluate.add_argument(
        "--max-cost",
        type=float,
        metavar="USD",
        default=None,
        help=(
            "stop starting new runs once the estimated spend would pass this many USD; "
            "the evaluation completes with the runs it made (see docs/suites.md)"
        ),
    )
    evaluate.add_argument(
        "--remote",
        action="store_true",
        help=(
            "insist on the stack you signed in to (already the default once signed in); "
            "fails rather than running here when you are not"
        ),
    )
    evaluate.add_argument(
        "--detach",
        action="store_true",
        help="on a stack: submit, print the evaluation's id and link, and return",
    )
    gating = evaluate.add_argument_group(
        "CI gating", "exit 3 when the evaluation ran but did not meet the bar"
    )
    gating.add_argument(
        "--fail-under",
        type=_score,
        metavar="SCORE",
        help="exit 3 when the overall score (0-100) is below SCORE",
    )
    gating.add_argument(
        "--fail-on-case-failure",
        action="store_true",
        help="suites: exit 3 when any case does not pass",
    )
    gating.add_argument(
        "--gate",
        action="store_true",
        help=(
            "suites: exit 3 when the pass rate is under the file's min_pass_rate "
            "(every case, when it sets none); cases pass at the file's pass_threshold"
        ),
    )
    gating.add_argument(
        "--junit",
        type=Path,
        metavar="PATH",
        help="suites: write a JUnit XML report, one testcase per case, to PATH",
    )

    subparsers.add_parser(
        "models", parents=[output], help="list available models across every provider"
    )
    subparsers.add_parser("tools", parents=[output], help="list the registered toolsets")

    mcp = subparsers.add_parser(
        "mcp",
        parents=[output],
        help="save, test and remove remote MCP servers a run can use as tools",
        description=(
            "Remote MCP servers (streamable HTTP) whose tools a run may call: save one, "
            "then name its id with `run`/`eval --mcp-server ID`. Works on the signed-in "
            "stack, or here with --local. Header values are secrets: pass "
            "--header 'Name: value', or --header Name to be asked for the value without "
            "echo. They are never shown again."
        ),
    )
    mcp_actions = mcp.add_subparsers(dest="mcp_command", metavar="ACTION", required=True)
    mcp_actions.add_parser("list", parents=[output], help="list saved MCP servers")
    header_help = "an auth header: 'Name: value', or Name to be prompted (repeatable)"
    mcp_add = mcp_actions.add_parser("add", parents=[output], help="save an MCP server")
    mcp_add.add_argument("name", help="a display name; its tools are prefixed with a slug of it")
    mcp_add.add_argument("url", help="the server's streamable HTTP endpoint, e.g. https://host/mcp")
    mcp_add.add_argument("--header", action="append", metavar="HEADER", help=header_help)
    mcp_update = mcp_actions.add_parser(
        "update", parents=[output], help="change a saved MCP server; unnamed headers are kept"
    )
    mcp_update.add_argument("id", help="the server's id (`nimbus mcp list`)")
    mcp_update.add_argument("--name", help="a new display name")
    mcp_update.add_argument("--url", help="a new endpoint URL")
    mcp_update.add_argument("--header", action="append", metavar="HEADER", help=header_help)
    mcp_update.add_argument(
        "--remove-header", action="append", metavar="NAME", help="drop a header (repeatable)"
    )
    mcp_remove = mcp_actions.add_parser(
        "remove", parents=[output], help="delete a saved MCP server"
    )
    mcp_remove.add_argument("id", help="the server's id")
    mcp_test = mcp_actions.add_parser(
        "test", parents=[output], help="connect with the saved headers and list the server's tools"
    )
    mcp_test.add_argument("id", help="the server's id")

    keys_commands.add_parser(subparsers, output)

    optimize = subparsers.add_parser(
        "optimize",
        parents=[output],
        help="export a smoke suite and check its report for drift",
    )
    optimize_actions = optimize.add_subparsers(
        dest="optimize_command", metavar="ACTION", required=True
    )
    opt_export = optimize_actions.add_parser(
        "export", parents=[output], help="write a smoke suite and a separate optimization report"
    )
    opt_export.add_argument("suite", type=Path, help="the source suite file (never modified)")
    opt_export.add_argument("--case", action="append", required=True, metavar="ID",
                            help="a case to keep (repeatable)")
    opt_export.add_argument("--out", type=Path, required=True, help="where to write the smoke suite")
    opt_export.add_argument("--report", type=Path, required=True, help="where to write the report")
    opt_export.add_argument("--required-tag", action="append", metavar="TAG",
                            help="a tag the selection must keep covering (repeatable)")
    opt_export.add_argument("--evaluation", action="append", metavar="ID",
                            help="a source evaluation id to record (repeatable)")
    opt_export.add_argument("--force", action="store_true", help="replace existing output files")
    opt_recheck = optimize_actions.add_parser(
        "recheck", parents=[output], help="check a report against the current suite; exit 1 if stale"
    )
    opt_recheck.add_argument("report", type=Path, help="the optimization report file")
    opt_recheck.add_argument("suite", type=Path, help="the current suite file")
    opt_recheck.add_argument("--history", type=Path,
                             help="JSON/YAML list of new comparisons {id, reference, candidate}")
    opt_recheck.add_argument("--required-tag", action="append", metavar="TAG",
                             help="override the report's required tags (repeatable)")

    bench_parser = subparsers.add_parser(
        "bench",
        parents=[output],
        help="run a paired Updraft benchmark: dispatch, wait, report",
        description=(
            "Dispatch every task x arm of a benchmark file to Updraft (with its API key), "
            "wait for the jobs, and print the paired report. The "
            "report is read from the signed-in stack, or here with --local."
        ),
    )
    bench_actions = bench_parser.add_subparsers(
        dest="bench_command", metavar="ACTION", required=True
    )
    bench_init = bench_actions.add_parser(
        "init", parents=[output], help="write a starter benchmark file"
    )
    bench_init.add_argument(
        "file", nargs="?", type=Path, default=Path("bench.yaml"), help="(default: bench.yaml)"
    )
    bench_init.add_argument("--force", action="store_true", help="replace the file if it exists")
    stack_help = "only jobs from this Updraft stack (the report's `stack` filter)"
    bench_run = bench_actions.add_parser(
        "run", parents=[output], help="dispatch a benchmark, wait for it, print the report"
    )
    bench_run.add_argument(
        "--suite", type=Path, required=True, metavar="FILE", help="the benchmark file"
    )
    bench_run.add_argument(
        "--benchmark-id",
        help="resume this benchmark: cells already dispatched start no new job",
    )
    bench_run.add_argument(
        "--no-wait", action="store_true", help="dispatch, print the benchmark id, and return"
    )
    bench_run.add_argument(
        "--timeout-minutes",
        type=float,
        metavar="N",
        help="how long to wait for the jobs (default: the file's timeout_minutes, else 180)",
    )
    bench_run.add_argument(
        "--capacity-wait-minutes",
        type=bench.capacity_wait_minutes,
        metavar="N",
        help=bench.CAPACITY_WAIT_HELP + ". With --no-wait the default is 0",
    )
    bench_run.add_argument("--stack", help=stack_help)
    bench_run.add_argument(
        "--preflight",
        action="store_true",
        help="print what would be dispatched, its blockers, warnings and estimated cost; "
        "dispatch nothing",
    )
    bench_run.add_argument(
        "--yes", action="store_true", help="dispatch despite the preflight's warnings"
    )
    bench_validate = bench_actions.add_parser(
        "validate",
        parents=[output],
        help="qualify a benchmark file's hidden tests on this machine; dispatches nothing",
    )
    bench_grade = bench_actions.add_parser(
        "grade",
        parents=[output],
        help="run the hidden tests on each finished job's head and record the grades",
    )
    bench_grade.add_argument("benchmark_id", metavar="BENCHMARK_ID", help="the benchmark id")
    for graded in (bench_validate, bench_grade):
        graded.add_argument(
            "--suite", type=Path, required=True, metavar="FILE", help="the benchmark file"
        )
        graded.add_argument(
            "--task",
            action="append",
            metavar="ID",
            help="only this task (repeatable; default: every task with hidden_tests)",
        )
        graded.add_argument(
            "--timeout-seconds",
            type=float,
            metavar="N",
            help="the test command's time limit, per run (default: the file's "
            "grading.timeout_seconds, else 600)",
        )
    bench_validate.add_argument(
        "--repeats",
        type=int,
        default=bench_grading.DEFAULT_REPEATS,
        metavar="N",
        help="run the base and reference gates this many times; every run must agree "
        f"(default: {bench_grading.DEFAULT_REPEATS})",
    )
    bench_grade.add_argument(
        "--regrade",
        action="store_true",
        help="grade again the jobs that already have a grade; a different result replaces "
        "the one on record only with --justification",
    )
    bench_grade.add_argument(
        "--justification",
        metavar="TEXT",
        help="why a regrade replaces grades on record; stored with each superseding grade "
        "(required with --regrade)",
    )
    bench_grade.add_argument(
        "--host",
        action="store_true",
        help="with no grading.image: run entrant code on this machine, unsandboxed",
    )
    bench_grade.add_argument(
        "--since", help="read jobs finished after this ISO time (default: the last 30 days)"
    )
    bench_grade.add_argument("--stack", help=stack_help)
    bench_report = bench_actions.add_parser(
        "report", parents=[output], help="print a benchmark's paired report"
    )
    bench_report.add_argument("benchmark_id", metavar="BENCHMARK_ID", help="the benchmark id")
    bench_report.add_argument(
        "--since", help="read jobs finished after this ISO time (default: the last 30 days)"
    )
    bench_report.add_argument("--stack", help=stack_help)
    bench_calibrate = bench_actions.add_parser(
        "calibrate",
        parents=[output],
        help="measure the automated review against human reviews of the same patches",
    )
    bench_calibrate.add_argument(
        "dataset", type=Path, metavar="FILE", help="the calibration dataset (YAML or JSON)"
    )
    bench_blind = bench_actions.add_parser(
        "blind",
        parents=[output],
        help="write a review packet for a calibration dataset, with no model or score in it",
    )
    bench_blind.add_argument(
        "dataset", type=Path, metavar="FILE", help="the calibration dataset (YAML or JSON)"
    )
    bench_blind.add_argument("--out", type=Path, metavar="FILE", help="write it here")
    bench_blind.add_argument(
        "--seed", type=int, default=95, help="the order patches are shuffled into (default: 95)"
    )
    bench_production = bench_actions.add_parser(
        "production",
        parents=[output],
        help="compare a benchmark's difficulty-tier routes with production outcomes (read-only)",
    )
    bench_production.add_argument("benchmark_id", metavar="BENCHMARK_ID", help="the benchmark id")
    bench_production.add_argument(
        "--since", help="production jobs finished after this ISO time (default: the last 30 days)"
    )
    bench_production.add_argument("--until", help="production jobs finished before this ISO time")
    bench_production.add_argument("--stack", help=stack_help)
    bench_production.add_argument("--repository", help="only production jobs on this repository")
    bench_production.add_argument(
        "--kind",
        choices=["implement", "revision", "review"],
        help="the production job kind (default: the kind the benchmark's jobs ran as)",
    )
    bench_runs = bench_actions.add_parser("runs", parents=[output], help="list recent benchmarks")
    bench_runs.add_argument("--since", help="only benchmarks finishing after this ISO time")
    bench_runs.add_argument("--until", help="only benchmarks finishing before this ISO time")
    bench_runs.add_argument("--stack", help=stack_help)
    bench_suite.add_parser(bench_actions, output)

    compare = subparsers.add_parser(
        "compare",
        parents=[output],
        help="compare suite evaluations that already ran: no model calls, no cost",
        description=(
            "Compare two or more stored suite evaluations of the same suite: which cases a "
            "candidate breaks, whether a suite this size can say it is ready, what differs "
            "between the arms. Works on the signed-in stack, or here with --local."
        ),
    )
    compare.add_argument("ids", nargs="+", metavar="EVALUATION_ID", help="two or more evaluations")
    compare.add_argument(
        "--baseline",
        metavar="ARM",
        help="the arm (its name, or its evaluation id) to measure the others against",
    )
    compare.add_argument(
        "--require-ready",
        action="store_true",
        help="exit 3 unless every other arm is ready to stand in for the baseline",
    )
    _add_plan_flags(compare, "")
    compare.add_argument(
        "--suite",
        type=Path,
        metavar="FILE",
        help="the suite file these evaluations ran, recorded in the plan so `plan check` finds it",
    )

    plan = subparsers.add_parser(
        "plan",
        parents=[output],
        help="check a saved fallback plan against the suite as it is now",
        description=(
            "A fallback plan (written by `eval --save` or `compare --save`) pins which "
            "variants were shown ready to stand in for the baseline. `plan check` says "
            "whether that still holds: the suite's cases, each arm's model and prompt, "
            "the readiness bar, and the plan's age. It calls no model and costs nothing; "
            "exit 3 when the plan is stale."
        ),
    )
    plan_actions = plan.add_subparsers(dest="plan_command", metavar="ACTION", required=True)
    plan_check = plan_actions.add_parser("check", parents=[output], help="is the plan still good?")
    plan_check.add_argument("file", type=Path, metavar="PLAN", help="the plan file")
    plan_check.add_argument(
        "--suite",
        type=Path,
        metavar="FILE",
        help="the suite file to check against (default: the one the plan recorded)",
    )

    runs = subparsers.add_parser("runs", parents=[output], help="list stored runs, newest first")
    runs.add_argument("--limit", type=int, default=20, help="rows per page (default: 20)")
    runs.add_argument("--model", help="only runs on this model id")
    runs.add_argument("--status", help="only runs with this status")
    runs.add_argument("--cursor", help="continue from a previous page")

    show = subparsers.add_parser(
        "show", parents=[output], help="print one stored run or evaluation as JSON"
    )
    show.add_argument("id", help="a run id or an evaluation id")

    promote = subparsers.add_parser(
        "promote",
        parents=[output],
        help="turn a stored run into a suite case",
        description=(
            "Take a run's prompt as a new test case. Prints the case to paste; with "
            "--suite FILE, adds it to that suite (created if it does not exist) without "
            "touching the rest of the file. The run's answer is not treated as correct "
            "unless you say so with --expected."
        ),
    )
    promote.add_argument("run_id", help="the run's id (`nimbus runs`)")
    promote.add_argument(
        "--suite", type=Path, metavar="FILE", help="add the case to this suite file"
    )
    promote.add_argument(
        "--id", dest="case_id", metavar="CASE_ID", help="the case's id (default: run-<run id>)"
    )
    promote.add_argument(
        "--expected",
        action="store_true",
        help="use the run's output as the case's reference answer (check it is right first)",
    )
    promote.add_argument("--criteria", help="what a good answer to this case must satisfy")
    promote.add_argument(
        "--critical",
        action="store_true",
        help="mark the case critical: a fallback that breaks it is never ready",
    )

    login = subparsers.add_parser(
        "login",
        parents=[output],
        help="sign in to a deployed Nimbus stack; commands then run there",
        description=(
            "Sign in to a Nimbus stack (the URL of its web UI). From then on run, eval, "
            "runs, show, models, tools and mcp use that stack, and what you run shows in its "
            "web UI; --local uses this machine for one command, `nimbus logout` for good. "
            "The password is read without echo, or from stdin with --password-stdin; it "
            "is never stored."
        ),
    )
    login.add_argument("--url", help="the stack's URL (default: the one you last signed in to)")
    login.add_argument("--email", help="your email (prompted for when omitted)")
    login.add_argument("--password-stdin", action="store_true", help="read the password from stdin")
    subparsers.add_parser(
        "logout", parents=[output], help="sign out; commands run on this machine again"
    )
    subparsers.add_parser(
        "whoami", parents=[output], help="show where commands run: which stack, and as whom"
    )

    init = subparsers.add_parser(
        "init",
        parents=[output],
        help="write a starter test suite to edit into your own",
        description=(
            "Write a commented example suite -- four cases for a support prompt -- "
            "to edit into your own, then run it with `nimbus eval --suite FILE`."
        ),
    )
    init.add_argument(
        "file", nargs="?", type=Path, default=Path("suite.yaml"), help="(default: suite.yaml)"
    )
    init.add_argument("-m", "--model", help="the model id to put in run_config")
    init.add_argument("--force", action="store_true", help="replace the file if it exists")
    subparsers.add_parser(
        "doctor",
        parents=[output],
        help="check your setup: history, model providers, the signed-in stack",
        description=(
            "Check everything nimbus needs and say what to do about anything missing. "
            "Exits 1 when something set up is broken."
        ),
    )

    serve = subparsers.add_parser(
        "serve", parents=[output], help="start the HTTP API the web UI talks to"
    )
    serve.add_argument("--host", default="127.0.0.1", help="bind address (default: 127.0.0.1)")
    serve.add_argument("--port", type=int, default=8000, help="bind port (default: 8000)")
    serve.add_argument("--reload", action="store_true", help="reload on source changes")
    serve.add_argument("--log-level", default="info", help="uvicorn log level (default: info)")

    return parser


# --------------------------------------------------------------------------- #
# Argument resolution
# --------------------------------------------------------------------------- #


def _read_system_file(args: argparse.Namespace) -> None:
    if args.system_file is not None:
        try:
            args.system = args.system_file.read_text(encoding="utf-8")
        except OSError as exc:
            raise UsageError(f"--system-file: {exc.strerror}: {args.system_file}") from None


def resolve_prompts(args: argparse.Namespace, stdin: TextIO) -> None:
    """Fill in ``prompt`` and ``system`` from stdin and ``--system-file``.

    Reading the prompt from stdin when it was not given makes the harness a
    normal member of a pipeline (``cat prompt.txt | nimbus run -m ...``).
    It is skipped when stdin is a terminal, because silently blocking on an
    invisible read is the single most confusing thing a CLI can do -- there the
    missing prompt is reported as the usage error it is.
    """
    _read_system_file(args)

    if args.prompt is not None and args.prompt != "-":
        return
    if args.prompt is None and stdin.isatty():
        raise UsageError("a prompt is required: pass --prompt, or pipe one in on stdin")

    piped = stdin.read()
    if not piped.strip():
        raise UsageError("the prompt read from stdin was empty")
    # Kept verbatim, stripped only for the emptiness test above. Indentation and
    # trailing newlines are meaningful in the things people pipe in -- code,
    # markdown, delimiter-based templates -- and `--prompt` does not tidy its
    # argument either, so trimming here would make the same prompt mean two
    # different things depending on how it arrived.
    args.prompt = piped


def load_suite_file(path: Path) -> dict:
    """Read a suite file: YAML, which makes JSON work too (JSON is valid YAML).

    Only the *shape* is checked here -- that it is a mapping. What goes in it is
    ``EvaluationRequest``'s to decide, so the CLI and ``POST /evaluations``
    accept exactly the same suites.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise UsageError(f"--suite: {exc.strerror}: {path}") from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise UsageError(f"--suite {path}: not valid YAML or JSON{where}") from None
    if not isinstance(data, dict):
        raise UsageError(
            f"--suite {path}: expected a mapping at the top level "
            "(name, run_config, cases, ...), not a list or a scalar"
        )
    return data


def _suite_problem(path: Path, exc: Exception) -> UsageError:
    """One line naming the file and every field that is wrong in it."""
    if isinstance(exc, ValidationError):
        problems = []
        for error in exc.errors():
            location = [str(part) for part in error["loc"]]
            if location[:1] == ["suite"]:
                location = location[1:]  # the file *is* the suite
            problems.append(f"{'.'.join(location) or '(top level)'}: {error['msg']}")
        return UsageError(f"--suite {path}: " + "; ".join(problems))
    assert isinstance(exc, AppError)
    return UsageError(f"--suite {path}: {exc.message}")


def _prepare_suite(args: argparse.Namespace) -> None:
    """Reject what does not apply to a suite, then load and validate the file.

    Validated here, in the usage phase, so a bad file is a one-line exit-2
    error naming the file and the field -- not a failure halfway into a run.
    Flags that cannot apply are rejected rather than ignored: silently dropping
    -n or --prompt would run something other than what was asked for.
    """
    if args.run:
        raise UsageError("--suite and --run are different evaluations; pass one or the other")
    if args.prompt is not None:
        raise UsageError("--suite brings its own prompts: each case's `input` is the prompt")
    if args.n is not None:
        raise UsageError(
            "-n repeats a determinism experiment; a suite repeats each case `repeats` "
            "times, set in the suite file"
        )
    _read_system_file(args)
    args.suite_spec = load_suite_file(args.suite)
    try:
        commands.build_suite_request(args)
        if args.arm or args.all_arms:
            commands.build_arm_requests(args)
    except (ValidationError, AppError) as exc:
        raise _suite_problem(args.suite, exc) from None


def _prepare_bench(args: argparse.Namespace) -> None:
    """``bench run``, ``validate`` and ``grade``: check the benchmark id and the whole suite
    file before anything is dispatched or run."""
    if args.bench_command not in ("run", "validate", "grade"):
        return
    if args.bench_command == "run":
        if args.benchmark_id is not None and not bench.ID.match(args.benchmark_id):
            raise UsageError(
                f"--benchmark-id {args.benchmark_id!r}: 1-64 letters, digits, '_', '.', '-', "
                "starting with a letter or digit"
            )
        if args.timeout_minutes is not None and args.timeout_minutes <= 0:
            raise UsageError("--timeout-minutes must be positive")
    else:
        if args.timeout_seconds is not None and args.timeout_seconds <= 0:
            raise UsageError("--timeout-seconds must be positive")
        if args.bench_command == "validate" and not (
            1 <= args.repeats <= bench_grading.MAX_REPEATS
        ):
            raise UsageError(f"--repeats must be from 1 to {bench_grading.MAX_REPEATS}")
        if args.bench_command == "grade" and not bench.ID.match(args.benchmark_id):
            raise UsageError(f"{args.benchmark_id!r} is not a benchmark id")
    try:
        args.bench_suite = bench.load_suite(args.suite)
    except bench.BenchSuiteError as exc:
        raise UsageError(f"--suite {args.suite}: {exc}") from None


def _add_plan_flags(parser: argparse.ArgumentParser, when: str) -> None:
    """``--save`` and ``--max-age-days``: write the comparison's fallback plan."""
    parser.add_argument(
        "--save",
        type=Path,
        metavar="PLAN",
        help=(
            f"{when}write a fallback plan: the arms shown ready to stand in for the baseline, "
            "pinned to this suite, these prompts and this bar (see `nimbus plan check`)"
        ),
    )
    parser.add_argument(
        "--max-age-days",
        type=int,
        metavar="DAYS",
        default=None,
        help="with --save: how long the plan stays good before it must be re-run (default: 30)",
    )


def _check_panel(args: argparse.Namespace) -> None:
    """A panel grades a suite's answers; nothing else has one to add to."""
    if args.panel_judge and args.suite is None:
        raise UsageError("--panel-judge adds judges to a suite's grading: pass --suite FILE")


def _check_arms(args: argparse.Namespace) -> None:
    """``--arm`` / ``--all-arms`` compare variants of a suite; the ambiguous is refused."""
    comparing = bool(args.arm) or args.all_arms
    if not comparing:
        if args.baseline:
            raise UsageError(
                "--baseline names an arm to measure against: use it with --all-arms or --arm"
            )
        if args.require_ready:
            raise UsageError(
                "--require-ready judges arms against a baseline: use --all-arms or --arm"
            )
        if args.save is not None:
            raise UsageError("--save writes a comparison's plan: use --all-arms or --arm")
        return
    flag = "--all-arms" if args.all_arms else "--arm"
    if args.arm and args.all_arms:
        raise UsageError("--arm names models ad hoc and --all-arms runs the file's; pass one")
    if args.suite is None:
        raise UsageError(f"{flag} compares variants of a suite: pass --suite FILE")
    if args.model:
        raise UsageError(f"{flag} names each model to compare; drop --model")
    if args.all_arms:
        varied = [
            name
            for name, given in (
                ("--provider", args.provider is not None),
                ("--system", args.system is not None),
                ("--system-file", args.system_file is not None),
            )
            if given
        ]
        if varied:
            raise UsageError(
                f"{', '.join(varied)} would override what every arm varies; set it in the "
                "file's arms instead"
            )
    if args.require_ready and not (args.all_arms or args.baseline):
        raise UsageError("--require-ready needs a baseline: pass --baseline ARM")
    if args.save is not None and not (args.all_arms or args.baseline):
        raise UsageError("--save records who can stand in for a baseline: pass --baseline ARM")
    conflicts = [
        name
        for name, given in (
            ("--detach", args.detach),
            ("--remote", args.remote),
            ("--junit", args.junit is not None),
            ("--gate", args.gate),
            ("--fail-on-case-failure", args.fail_on_case_failure),
            ("--fail-under", args.fail_under is not None),
        )
        if given
    ]
    if conflicts:
        raise UsageError(
            f"{', '.join(conflicts)} cannot apply to a comparison: it ranks variants, "
            "it does not gate one (--require-ready gates on readiness)"
        )
    if args.target is not None:
        raise UsageError(
            f"{flag} runs on this machine, not on the stack you are signed in to: add --local"
        )


def _check_gating(args: argparse.Namespace) -> None:
    """Gate flags need a result to judge, and the suite-only ones need a suite."""
    suite_only = [
        flag
        for flag, given in (
            ("--fail-on-case-failure", args.fail_on_case_failure),
            ("--gate", args.gate),
            ("--junit", args.junit is not None),
        )
        if given
    ]
    if args.detach and (suite_only or args.fail_under is not None):
        flags = suite_only + (["--fail-under"] if args.fail_under is not None else [])
        raise UsageError(
            f"--detach returns before there is a result, so {', '.join(flags)} "
            "cannot judge it; drop --detach to wait for the evaluation"
        )
    if suite_only and args.suite is None:
        raise UsageError(f"{', '.join(suite_only)} judges the cases of a suite: pass --suite FILE")


def _check_required(args: argparse.Namespace) -> None:
    """The requirements that depend on other arguments."""
    if args.command == "run" and not args.model:
        raise UsageError("run needs a model: pass --model (see `nimbus models`)")
    if args.command == "compare" and len(args.ids) < 2:
        raise UsageError("compare needs at least two evaluation ids")
    if args.command in ("eval", "compare") and args.max_age_days is not None:
        if args.save is None:
            raise UsageError("--max-age-days sets how long a saved plan lasts: pass --save PLAN")
        if args.max_age_days < 1:
            raise UsageError("--max-age-days must be at least 1")
    if args.command == "eval" and not (args.run or args.model or args.suite):
        raise UsageError(
            "eval needs --model (to execute new runs), --run (to grade stored ones), "
            "or --suite (to run a test suite)"
        )
    if args.command == "eval":
        _check_panel(args)
        _check_arms(args)
        _check_gating(args)
        if args.calibrate and args.suite is None:
            raise UsageError(
                "--calibrate checks the judge against a suite's cases: pass --suite FILE"
            )
    if (
        args.command == "eval"
        and args.suite is None  # a suite file may name the model; checked once merged
        and args.grader_provider not in (None, "bedrock")
        and not args.grader_model
    ):
        # `GraderConfig` enforces this same invariant for every caller, so the
        # rule has one home and the HTTP API cannot drift from it. This check
        # is not that rule: it is the *invocation* shape, caught early so the
        # message names the flags the user actually typed and the process exits
        # 2 (bad invocation) rather than 1 (the harness failed).
        raise UsageError(
            f"--grader-provider {args.grader_provider} needs an explicit --grader-model: "
            f"the default judge model ({DEFAULT_JUDGE_MODEL_ID}) is a Bedrock model id"
        )


#: The commands that run wherever the target is: a signed-in stack, or here.
TARGETED = frozenset(
    {"run", "eval", "compare", "runs", "show", "promote", "models", "tools", "mcp", "bench"}
)


def resolve_target(args: argparse.Namespace) -> None:
    """Decide where this command runs: ``args.target`` is a login, or ``None`` for here.

    Signed in to a stack, the stack is the default -- that is what signing in
    is for, and it is what puts a run from the terminal in that stack's web UI.
    ``--local`` and ``--db`` (a local history file) choose this machine for one
    command. ``eval --remote`` insists on the stack: without a login it fails
    rather than quietly running here.
    """
    args.target = None
    if args.command not in TARGETED:
        return
    wants_remote = getattr(args, "remote", False)
    if wants_remote and args.local:
        raise UsageError("--local and --remote contradict each other; pass one")
    if wants_remote and args.db is not None:
        raise UsageError("--remote runs on the server and is stored there; --db is local only")
    if not (args.local or args.db is not None):
        login = remote.load_login()
        if login is not None and login.signed_in:
            args.target = login
    if getattr(args, "detach", False) and args.target is None and not wants_remote:
        raise UsageError(
            "--detach needs a stack to leave the evaluation running on: sign in with "
            "`nimbus login`; an evaluation on this machine ends when the command does"
        )


def prepare(args: argparse.Namespace, stdin: TextIO) -> None:
    """Resolve and validate everything argparse could not decide on its own."""
    if args.command == "login":
        # Prompts (email, password) read from here; the command runs later.
        args.stdin = stdin
        return
    resolve_target(args)
    _check_required(args)
    if args.command == "eval" and args.suite is not None:
        _prepare_suite(args)
        return
    if args.command == "bench":
        _prepare_bench(args)
        return
    # `eval --run` grades stored runs, so it needs no prompt of its own; every
    # other run-shaped invocation does.
    if args.command == "run" or (args.command == "eval" and not args.run):
        resolve_prompts(args, stdin)


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #

#: The handler the last ``main`` call installed, removed by the next one so
#: repeated calls (the tests make thousands) never stack handlers.
_log_handler: logging.Handler | None = None


def configure_logging(err: TextIO, verbose: bool) -> None:
    """Library logging, as a CLI should show it: errors only, unless ``--verbose``.

    Without this, Python's last-resort handler prints every library warning --
    a raw boto exception for each provider that is not set up -- on top of the
    command's own, readable account of the same thing. ``serve`` is left alone:
    uvicorn configures logging for the server it runs.
    """
    global _log_handler
    root = logging.getLogger()
    if _log_handler is not None:
        root.removeHandler(_log_handler)
    handler = logging.StreamHandler(err)
    handler.setFormatter(logging.Formatter("| log %(levelname)s %(name)s: %(message)s"))
    handler.setLevel(logging.INFO if verbose else logging.ERROR)
    root.addHandler(handler)
    if verbose and root.getEffectiveLevel() > logging.INFO:
        root.setLevel(logging.INFO)
    _log_handler = handler


def main(
    argv: list[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Parse ``argv`` and run the named command. Returns the process exit code.

    The three streams are injectable so the whole CLI is testable without
    touching the process's own.
    """
    stdin = stdin if stdin is not None else sys.stdin
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help(err)
        return EXIT_USAGE

    if args.command != "serve":
        configure_logging(err, args.verbose)

    try:
        prepare(args, stdin)
    except UsageError as exc:
        err.write(f"nimbus: {exc}\n")
        return EXIT_USAGE

    # Settings() parses the whole NIMBUS_ environment and raises on a
    # malformed value, so it is built inside the guarded block: a typo in a
    # shell profile should reach the user as one diagnostic line and exit 2,
    # the same as any other bad input, rather than as a traceback out of a
    # command that had not started yet.
    try:
        if args.db is not None:
            # Exported, not just held in our own Settings: `serve` hands the app
            # to uvicorn by import string, and with --reload to a whole child
            # process, and the app's lifespan builds its own Settings from the
            # environment. The environment is the only override all three of
            # those can see, so anything less would have the CLI and the server
            # it just started reading different history stores.
            os.environ["NIMBUS_DB_PATH"] = str(args.db)
            # --db names a SQLite file, so it pins the backend too. Without
            # this, an environment carrying NIMBUS_HISTORY_BACKEND=dynamodb
            # would create the file and then write every run to DynamoDB
            # anyway -- the opposite of the isolated scratch store --db exists
            # to give you.
            os.environ["NIMBUS_HISTORY_BACKEND"] = "sqlite"
            init_db(str(args.db))
        settings = Settings()

        outcome = COMMANDS[args.command](args, settings, out, err)
        # `serve` is synchronous on purpose (uvicorn.run starts its own loop and
        # forks a reloader); everything else is a coroutine to be driven here.
        return asyncio.run(outcome) if inspect.isawaitable(outcome) else outcome
    except KeyboardInterrupt:
        err.write("\nnimbus: cancelled\n")
        return EXIT_CANCELLED
    except AppError as exc:
        err.write(f"nimbus: {exc.message}\n")
        return EXIT_FAILED
    except ValidationError as exc:
        # The request models enforce bounds argparse knows nothing about (a
        # temperature over 1.0, an empty prompt). Those are bad invocations, so
        # they read like one instead of like a crash.
        for problem in exc.errors():
            location = ".".join(str(part) for part in problem["loc"]) or "argument"
            err.write(f"nimbus: {location}: {problem['msg']}\n")
        return EXIT_USAGE


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
