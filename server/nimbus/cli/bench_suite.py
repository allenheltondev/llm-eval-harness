"""``nimbus bench suite``: immutable suite versions on the stack, and benchmarks launched
from them.

A suite version (:mod:`nimbus.agentjobs.suites`) is a content-hashed set of benchmark tasks
(issues), written once and never changed. These commands go through the same client as
``bench report``: the signed-in stack, or this machine's API with ``--local``.

* ``list`` / ``show ID[@REV]`` -- the stored suites, and one version's tasks.
* ``snapshot BENCHMARK_ID --suite-id ID`` -- a new version from a stored benchmark's tasks.
* ``clone ID[@REV] --to ID`` -- a copy under another id, or (``--to`` the same id, with
  ``--difficulty`` / ``--tags`` / ``--drop``) the suite's next revision.
* ``export ID[@REV]`` / ``import FILE --suite-id ID`` -- the version as JSON, and back.
* ``launch ID[@REV] --workflow W --team NAME ...`` -- a new benchmark of the version on
  those Updraft teams, dispatched until every cell has started or been refused.
* ``dispatch BENCHMARK_ID`` -- resume a benchmark: send the cells not yet dispatched.
* ``compare BENCHMARK_ID BENCHMARK_ID ...`` -- whether benchmarks compare: each task ran on
  the same base commit and issue text everywhere, under one reviewer.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import time
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import quote

from nimbus.cli import remote, render
from nimbus.cli.bench import (
    CAPACITY_POLL_SECONDS,
    CAPACITY_WAIT_HELP,
    CAPACITY_WAIT_MINUTES,
    EXIT_FAILED,
    EXIT_OK,
    EXIT_USAGE,
    ID,
    _write,
    capacity_wait_minutes,
    report_api,
    waiting_line,
)
from nimbus.errors import AppError

#: Batches one ``launch`` or ``dispatch`` sends at most between waits for room on Updraft.
MAX_DISPATCH_ROUNDS = 250
#: Failed calls in a row a dispatch that is under way waits out, a poll apart, before it stops.
MAX_DISPATCH_FAILURES = 10


def parse_ref(text: str) -> tuple[str, str]:
    """``ID`` or ``ID@REV`` -> ``(id, revision)``, the revision ``latest`` when not given."""
    suite_id, _, revision = text.partition("@")
    revision = revision or "latest"
    if not ID.fullmatch(suite_id) or not (revision == "latest" or revision.isdigit()):
        raise AppError(f"{text!r}: expected SUITE_ID or SUITE_ID@REVISION")
    return suite_id, revision


def _pairs(values: list[str] | None, flag: str) -> dict[str, str]:
    """``TASK=VALUE`` options, as a map."""
    found: dict[str, str] = {}
    for value in values or []:
        key, sep, given = value.partition("=")
        if not sep or not key:
            raise AppError(f"{flag} {value!r}: expected NAME=VALUE")
        found[key] = given
    return found


def _version_path(suite_id: str, revision: str) -> str:
    return f"/suites/{quote(suite_id)}/revisions/{revision}"


def _short(digest: Any) -> str:
    return str(digest or "-").removeprefix("sha256:")[:12]


def _saved(args: argparse.Namespace, version: dict[str, Any], out: TextIO, err: TextIO) -> int:
    ref = f"{version['suite_id']}@{version['revision']}"
    if version.get("created"):
        _write(err, f"| saved {ref} ({_short(version['hash'])}), {len(version['tasks'])} task(s)\n")
    else:
        _write(err, f"| unchanged: {ref} already holds exactly these tasks\n")
    _write(out, (render.dumps(version) if args.json else ref) + "\n")
    return EXIT_OK


async def _list(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    async with report_api(args, err) as api:
        page = await api.get("/suites")
    items = (page or {}).get("items") or []
    if args.json:
        _write(out, render.dumps(page) + "\n")
    elif items:
        rows = [
            [
                f"{item['suite_id']}@{item['revision']}",
                str(item.get("revisions", 1)),
                str(item.get("task_count", "-")),
                item.get("repository", "-"),
                _short(item.get("hash")),
            ]
            for item in items
        ]
        _write(out, render.table(rows, ["SUITE", "REVS", "TASKS", "REPOSITORY", "HASH"]) + "\n")
    else:
        _write(
            err, "| no suites stored yet: nimbus bench suite snapshot BENCHMARK_ID --suite-id ID\n"
        )
    return EXIT_OK


async def _show(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    suite_id, revision = parse_ref(args.ref)
    async with report_api(args, err) as api:
        version = await api.get(_version_path(suite_id, revision))
    if args.json:
        _write(out, render.dumps(version) + "\n")
        return EXIT_OK
    _write(
        err,
        f"| {version['suite_id']}@{version['revision']} on {version['repository']}, "
        f"hash {version['hash']}\n",
    )
    rows = [
        [
            task["id"],
            f"#{task['issue']}",
            task.get("difficulty") or "-",
            ",".join(task.get("tags") or []) or "-",
            task.get("issue_title") or "-",
        ]
        for task in version["tasks"]
    ]
    headers = ["TASK", "ISSUE", "DIFFICULTY", "TAGS", "TITLE"]
    _write(out, render.table(rows, headers) + "\n")
    return EXIT_OK


async def _export(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    suite_id, revision = parse_ref(args.ref)
    async with report_api(args, err) as api:
        version = await api.get(_version_path(suite_id, revision))
    text = json.dumps(version, indent=2) + "\n"
    if args.out:
        args.out.write_text(text, encoding="utf-8")
        _write(err, f"| wrote {version['suite_id']}@{version['revision']} to {args.out}\n")
    else:
        _write(out, text)
    return EXIT_OK


async def _import(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    try:
        document = json.loads(args.file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AppError(f"{args.file}: {getattr(exc, 'strerror', None) or 'not JSON'}") from None
    body = {"suite_id": args.suite_id, "document": document, "description": args.description}
    async with report_api(args, err) as api:
        version = await api.post("/suites", body)
    return _saved(args, version, out, err)


async def _snapshot(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    body = {
        "suite_id": args.suite_id,
        "bench": args.benchmark_id,
        "difficulty": _pairs(args.difficulty, "--difficulty") or None,
        "description": args.description,
    }
    async with report_api(args, err) as api:
        version = await api.post("/suites", body)
    return _saved(args, version, out, err)


async def _clone(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    suite_id, revision = parse_ref(args.ref)
    tags = {
        task: [t for t in value.split(",") if t]
        for task, value in _pairs(args.tags, "--tags").items()
    }
    body = {
        "suite_id": args.to,
        "from": {"suite_id": suite_id, "revision": revision},
        "difficulty": _pairs(args.difficulty, "--difficulty") or None,
        "tags": tags or None,
        "drop": args.drop or None,
        "description": args.description,
    }
    async with report_api(args, err) as api:
        version = await api.post("/suites", body)
    return _saved(args, version, out, err)


async def dispatch_all(
    api: remote.RemoteApi, benchmark_id: str, err: TextIO, *, yes: bool, wait_seconds: float
) -> dict[str, Any] | None:
    """Preflight a stored benchmark (printed as ``nimbus bench run`` prints it), then send
    every cell not yet dispatched, a batch at a time, under one pass (each cell tried once,
    but one Updraft had no room for until it starts, or nothing has for ``wait_seconds``).
    ``None`` when it was not dispatched: a blocker, or warnings neither ``yes`` nor the
    person at the terminal confirmed."""
    from nimbus.cli import bench_preflight

    checked = await api.post(f"/benches/{quote(benchmark_id)}/preflight")
    for line in bench_preflight.preflight_lines(checked):
        _write(err, line + "\n")
    if not bench_preflight.cleared(checked, err, yes=yes):
        return None
    pass_id = f"cli-{secrets.token_hex(4)}"
    sent, refused, total, remaining, held = 0, [], 0, 0, 0
    blocked: list[dict[str, Any]] = []
    # Without waiting, a cell Updraft throttles is refused like any other.
    body = {"pass": pass_id, **({"until_full": True} if wait_seconds > 0 else {})}
    capacity: dict[str, Any] | None = None
    said = None
    rounds = failures = 0
    last_start = time.monotonic()
    while rounds < MAX_DISPATCH_ROUNDS:
        rounds += 1
        try:
            batch = await api.post(f"/benches/{quote(benchmark_id)}/dispatch", body)
        except (remote.UnreachableError, remote.RemoteServerError) as exc:
            # Waiting for room can take days, and sending a cell twice starts it once: one
            # lost call is not worth stopping for. The first call's failure is.
            failures += 1
            if wait_seconds <= 0 or not total or failures > MAX_DISPATCH_FAILURES:
                raise
            _write(err, f"| {exc}; trying again\n")
            await asyncio.sleep(CAPACITY_POLL_SECONDS)
            continue
        failures = 0
        sent += len(batch.get("sent") or [])
        capacity = batch.get("capacity")
        refused += batch.get("refused") or []
        total = batch.get("total", total)
        remaining = batch.get("remaining", 0)
        held = batch.get("held", 0)
        # The same cells on every call: the last answer says which still are.
        blocked = batch.get("blocked") or []
        if not remaining:
            break
        if batch.get("sent"):
            last_start = time.monotonic()
        if capacity:
            rounds = 0
            line = waiting_line(remaining, capacity.get("reason"), sent)
            if line != said:
                _write(err, line)
                said = line
            if time.monotonic() - last_start >= wait_seconds:
                break
            await asyncio.sleep(CAPACITY_POLL_SECONDS)
    if capacity:
        _write(
            err,
            f"| gave up on {remaining} job(s): none started for {wait_seconds / 60:g} minutes; "
            f"resume: nimbus bench suite dispatch {benchmark_id}\n",
        )
    _write(err, f"| {benchmark_id}: {sent} cell(s) sent this pass of {total}")
    _write(err, (f"; {len(refused)} refused" if refused else ""))
    waiting = "a trial's base is unknown, or another dispatch is sending them"
    _write(err, (f"; {held} held ({waiting}): run again in a minute" if held else "") + "\n")
    for cell in refused:
        _write(
            err,
            f"|   refused {cell['task_id']} x {cell['team']} #{cell['trial']}: "
            f"{cell.get('disposition') or cell.get('status')}"
            + (f" ({cell['message']})" if cell.get("message") else "")
            + "\n",
        )
    for cell in blocked:
        _write(
            err,
            f"|   not sent {cell['task_id']} x {cell['team']} #{cell['trial']}: "
            + "; ".join(reason["message"] for reason in cell["reasons"])
            + "\n",
        )
    return {
        "benchmark_id": benchmark_id,
        "sent": sent,
        "refused": refused,
        "blocked": blocked,
        "remaining": remaining + held,
    }


async def _launch(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    suite_id, revision = parse_ref(args.ref)
    body: dict[str, Any] = {
        "workflow": args.workflow,
        "teams": list(dict.fromkeys(args.team)),
        "trials": args.trials,
        **({"actor": args.actor} if args.actor else {}),
        **({"benchmark_id": args.benchmark_id} if args.benchmark_id else {}),
    }
    async with report_api(args, err) as api:
        bench = await api.post(f"{_version_path(suite_id, revision)}/launch", body)
        benchmark_id = bench["benchmark_id"]
        cells = len(bench["tasks"]) * len(bench["teams"]) * bench["trials"]
        _write(
            err,
            f"| launched {benchmark_id} from {suite_id}@{bench['suite']['revision']}: "
            f"{cells} cell(s)\n",
        )
        result = None
        if not args.no_dispatch:
            result = await dispatch_all(
                api,
                benchmark_id,
                err,
                yes=args.yes,
                wait_seconds=args.capacity_wait_minutes * 60,
            )
            if result is None:
                _write(
                    err, f"| launched, not dispatched: nimbus bench suite dispatch {benchmark_id}\n"
                )
                _write(
                    out,
                    (
                        render.dumps({"bench": bench, "dispatch": None})
                        if args.json
                        else benchmark_id
                    )
                    + "\n",
                )
                return EXIT_USAGE
    if args.json:
        _write(out, render.dumps({"bench": bench, "dispatch": result}) + "\n")
    else:
        _write(out, benchmark_id + "\n")
        _write(err, f"| report: nimbus bench report {benchmark_id}\n")
    return (
        EXIT_FAILED
        if result and (result["refused"] or result["blocked"] or result["remaining"])
        else EXIT_OK
    )


async def _dispatch(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    async with report_api(args, err) as api:
        result = await dispatch_all(
            api,
            args.benchmark_id,
            err,
            yes=args.yes,
            wait_seconds=args.capacity_wait_minutes * 60,
        )
    if result is None:
        return EXIT_USAGE
    _write(out, (render.dumps(result) if args.json else args.benchmark_id) + "\n")
    return EXIT_FAILED if result["refused"] or result["blocked"] or result["remaining"] else EXIT_OK


async def _compare(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    async with report_api(args, err) as api:
        result = await api.get(
            "/agent-jobs/benchmark-comparison", {"benchmark": args.benchmark_ids}
        )
    if args.json:
        _write(out, render.dumps(result) + "\n")
    else:
        for entry in result["benchmarks"]:
            tasks = entry.get("tasks") or {}
            ran = sum(1 for value in tasks.values() if value)
            _write(
                out,
                f"{entry['benchmark_id']}: {ran}/{len(tasks)} task(s) ran one base and issue, "
                f"reviewer {entry.get('reviewer') or '-'}"
                + ("" if entry.get("complete") else ", incomplete")
                + "\n",
            )
        _write(out, ("comparable" if result["comparable"] else "NOT comparable") + "\n")
        for reason in result["reasons"]:
            _write(out, f"  - {reason}\n")
    return EXIT_OK if result["comparable"] else EXIT_FAILED


_ACTIONS = {
    "list": _list,
    "show": _show,
    "export": _export,
    "import": _import,
    "snapshot": _snapshot,
    "clone": _clone,
    "launch": _launch,
    "dispatch": _dispatch,
    "compare": _compare,
}


async def suite(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    return await _ACTIONS[args.suite_command](args, out, err)


def add_parser(actions: Any, output: argparse.ArgumentParser) -> None:
    """``nimbus bench suite ACTION``."""
    parser = actions.add_parser(
        "suite",
        parents=[output],
        help="immutable suite versions on the stack: snapshot, clone, import/export, launch",
    )
    commands = parser.add_subparsers(dest="suite_command", metavar="ACTION", required=True)
    commands.add_parser("list", parents=[output], help="the stored suites, latest revisions")
    ref_help = "SUITE_ID or SUITE_ID@REVISION (default: the latest)"
    show = commands.add_parser("show", parents=[output], help="one version's tasks")
    show.add_argument("ref", metavar="REF", help=ref_help)
    export = commands.add_parser("export", parents=[output], help="one version as JSON")
    export.add_argument("ref", metavar="REF", help=ref_help)
    export.add_argument("--out", type=Path, metavar="FILE", help="write it here")
    description = {"help": "a note kept on the new version", "default": None}
    imported = commands.add_parser(
        "import", parents=[output], help="store an exported (or hand-written) version"
    )
    imported.add_argument("file", type=Path, metavar="FILE", help="the JSON document")
    imported.add_argument("--suite-id", required=True, help="store it as this suite")
    imported.add_argument("--description", **description)
    snapshot = commands.add_parser(
        "snapshot", parents=[output], help="a new version from a stored benchmark's tasks"
    )
    snapshot.add_argument("benchmark_id", metavar="BENCHMARK_ID", help="the stored benchmark")
    snapshot.add_argument("--suite-id", required=True, help="store it as this suite")
    snapshot.add_argument("--description", **description)
    clone = commands.add_parser(
        "clone", parents=[output], help="a copy under another id, or the suite's next revision"
    )
    clone.add_argument("ref", metavar="REF", help=ref_help)
    clone.add_argument("--to", required=True, help="the suite to store it as (the same: revise)")
    clone.add_argument("--tags", action="append", metavar="TASK=T1,T2", help="replace tags")
    clone.add_argument("--drop", action="append", metavar="TASK", help="leave a task out")
    clone.add_argument("--description", **description)
    for command in (snapshot, clone):
        command.add_argument(
            "--difficulty", action="append", metavar="TASK=LEVEL", help="easy, medium or hard"
        )
    launch = commands.add_parser(
        "launch", parents=[output], help="a new benchmark of a version, dispatched"
    )
    launch.add_argument("ref", metavar="REF", help=ref_help)
    launch.add_argument("--workflow", required=True, help="the Updraft workflow the jobs run")
    launch.add_argument(
        "--team", action="append", required=True, metavar="NAME", help="an Updraft team (repeat)"
    )
    launch.add_argument(
        "--actor", help="the login runs are dispatched as (default: the workflow's only one)"
    )
    launch.add_argument("--trials", type=int, default=1, help="runs of each task x team")
    launch.add_argument("--benchmark-id", help="the new benchmark's id (default: generated)")
    launch.add_argument(
        "--no-dispatch", action="store_true", help="create the benchmark; dispatch it later"
    )
    dispatch = commands.add_parser(
        "dispatch", parents=[output], help="resume a stored benchmark: send what was not sent"
    )
    dispatch.add_argument("benchmark_id", metavar="BENCHMARK_ID", help="the stored benchmark")
    for command in (launch, dispatch):
        command.add_argument(
            "--yes", action="store_true", help="dispatch despite the preflight's warnings"
        )
        command.add_argument(
            "--capacity-wait-minutes",
            type=capacity_wait_minutes,
            default=CAPACITY_WAIT_MINUTES,
            metavar="N",
            help=CAPACITY_WAIT_HELP,
        )
    compare = commands.add_parser(
        "compare",
        parents=[output],
        help="whether benchmarks compare: same base commit and issue text, one reviewer",
    )
    compare.add_argument(
        "benchmark_ids", nargs="+", metavar="BENCHMARK_ID", help="two or more benchmarks"
    )
