"""``nimbus bench validate`` and ``nimbus bench grade``: a stored bench's hidden tests, on the
stack.

* ``validate BENCHMARK_ID`` -- ``POST /benches/{id}/validate``, the MCP tool ``validate_bench``:
  qualify each graded task's hidden tests before any paid run.
* ``grade BENCHMARK_ID`` -- ``POST /benches/{id}/grade``, the MCP tool ``grade_bench``: run them
  on each finished job's head and record the grades.

Both answer at once with where each task or job stands: run the command again to follow it.
Exit 0 only when every one of them is validated or graded. Nothing runs on this machine.
"""

from __future__ import annotations

import argparse
from typing import Any, TextIO
from urllib.parse import quote

from nimbus.cli import render
from nimbus.cli.bench import EXIT_FAILED, EXIT_OK, _write, report_api


async def validate(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    body: dict[str, Any] = {"rerun": args.rerun}
    if args.task:
        body["task_id"] = args.task
    async with report_api(args, err) as api:
        answer = await api.post(f"/benches/{quote(args.benchmark_id, safe='')}/validate", body)
    rows = [
        [
            task["task_id"],
            task["state"],
            (task.get("result") or {}).get("failing_gate") or "-",
            (task.get("result") or {}).get("error") or "-",
        ]
        for task in answer["tasks"]
    ]
    _print(args, answer, rows, ["TASK", "STATE", "GATE", "ERROR"], out)
    if answer.get("next"):
        _write(err, f"| {answer['next']}\n")
    return EXIT_OK if answer["all_validated"] else EXIT_FAILED


async def grade(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    body: dict[str, Any] = {"rerun": args.rerun}
    for name, value in (
        ("task_id", args.task),
        ("regrade_reason", args.regrade_reason),
        ("after", args.after),
    ):
        if value:
            body[name] = value
    async with report_api(args, err) as api:
        answer = await api.post(f"/benches/{quote(args.benchmark_id, safe='')}/grade", body)
    rows = [
        [
            job["job"],
            job["task_id"],
            job["state"],
            (job.get("grade") or {}).get("status") or job.get("error") or "-",
        ]
        for job in answer["jobs"]
    ]
    _print(args, answer, rows, ["JOB", "TASK", "STATE", "GRADE"], out)
    if answer.get("next_after"):
        _write(err, f"| more jobs: --after {answer['next_after']}\n")
    if (answer.get("ingestion") or {}).get("waiting"):
        _write(err, f"| {answer['ingestion']['message']}\n")
    if not answer["all_graded"]:
        _write(err, "| run it again to follow the rest\n")
    return EXIT_OK if answer["all_graded"] else EXIT_FAILED


def _print(
    args: argparse.Namespace,
    answer: dict[str, Any],
    rows: list[list[str]],
    headers: list[str],
    out: TextIO,
) -> None:
    _write(out, (render.dumps(answer) if args.json else render.table(rows, headers)) + "\n")


def add_parsers(actions: Any, output: argparse.ArgumentParser) -> None:
    for name, what in (
        ("validate", "qualify a stored bench's hidden tests on the stack; dispatches nothing"),
        ("grade", "run a stored bench's hidden tests on each finished job, on the stack"),
    ):
        parser = actions.add_parser(name, parents=[output], help=what)
        parser.add_argument("benchmark_id", metavar="BENCHMARK_ID", help="the bench's id")
        parser.add_argument("--task", metavar="ID", help="only this task (default: every one)")
        parser.add_argument(
            "--rerun", action="store_true", help="start over what failed (a success is kept)"
        )
        if name == "grade":
            parser.add_argument(
                "--regrade-reason",
                metavar="TEXT",
                help="replace the stale grades, and why; stored with each new grade",
            )
            parser.add_argument(
                "--after", metavar="JOB", help="go on from this job, as the last call said"
            )
