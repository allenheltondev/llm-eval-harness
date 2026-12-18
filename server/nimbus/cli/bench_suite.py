"""``nimbus bench suite``: immutable suite versions on the stack, and runs launched from them.

A suite version (:mod:`nimbus.agentjobs.suites`) is a content-hashed snapshot of a set of
benchmark cases, written once and never changed. These commands go through the same
client as ``bench report``: the signed-in stack, or this machine's API with ``--local``.

* ``list`` / ``show ID[@REV]`` -- the stored suites, and one version's cases.
* ``snapshot RUN_ID --suite-id ID`` -- a new version from a stored bench's pinned cases.
* ``clone ID[@REV] --to ID`` -- a copy under another id, or (``--to`` the same id, with
  ``--difficulty`` / ``--tags`` / ``--drop``) the suite's next revision.
* ``export ID[@REV]`` / ``import FILE --suite-id ID`` -- the version as JSON, and back.
* ``launch ID[@REV] --workflow W --arm NAME=AGENT ...`` -- a new run of the version, its
  experiment manifest frozen, dispatched until every cell has been tried once.
* ``dispatch RUN_ID`` -- resume a run: send the cells not yet dispatched.
* ``compare RUN_ID RUN_ID ...`` -- whether runs compare (same suite and grading identity).
"""

from __future__ import annotations

import argparse
import json
import secrets
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import quote

from nimbus.agentjobs import suites
from nimbus.cli import remote, render
from nimbus.cli.bench import EXIT_FAILED, EXIT_OK, EXIT_USAGE, ID, _write, report_api
from nimbus.errors import AppError

#: Batches one ``launch`` or ``dispatch`` sends at most (each up to 40 cells).
MAX_DISPATCH_ROUNDS = 250


def parse_ref(text: str) -> tuple[str, str]:
    """``ID`` or ``ID@REV`` -> ``(id, revision)``, the revision ``latest`` when not given."""
    suite_id, _, revision = text.partition("@")
    revision = revision or "latest"
    if not ID.fullmatch(suite_id) or not (revision == "latest" or revision.isdigit()):
        raise AppError(f"{text!r}: expected SUITE_ID or SUITE_ID@REVISION")
    return suite_id, revision


def _pairs(values: list[str] | None, flag: str) -> dict[str, str]:
    """``CASE=VALUE`` options, as a map."""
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
        _write(err, f"| saved {ref} ({_short(version['hash'])}), {len(version['cases'])} case(s)\n")
    else:
        _write(err, f"| unchanged: {ref} already holds exactly these cases\n")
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
                str(item.get("case_count", "-")),
                item.get("repository", "-"),
                _short(item.get("hash")),
            ]
            for item in items
        ]
        _write(out, render.table(rows, ["SUITE", "REVS", "CASES", "REPOSITORY", "HASH"]) + "\n")
    else:
        _write(err, "| no suites stored yet: nimbus bench suite snapshot RUN_ID --suite-id ID\n")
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
            case["id"],
            f"#{case['issue']}",
            case["base_sha"][:12],
            ((case.get("hidden_tests") or {}).get("sha") or "-")[:12],
            str((case.get("hidden_tests") or {}).get("expectedTotal", "-")),
            ((case.get("validation") or {}).get("result") or {}).get("status", "-"),
            case.get("difficulty") or "-",
            ",".join(case.get("tags") or []) or "-",
        ]
        for case in version["cases"]
    ]
    headers = ["CASE", "ISSUE", "BASE", "HIDDEN", "EXPECTED", "VALIDATED", "DIFFICULTY", "TAGS"]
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
        "bench": args.run_id,
        "difficulty": _pairs(args.difficulty, "--difficulty") or None,
        "description": args.description,
    }
    async with report_api(args, err) as api:
        version = await api.post("/suites", body)
    return _saved(args, version, out, err)


async def _clone(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    suite_id, revision = parse_ref(args.ref)
    tags = {
        case: [t for t in value.split(",") if t]
        for case, value in _pairs(args.tags, "--tags").items()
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


async def clear(
    api: remote.RemoteApi, run_id: str, err: TextIO, *, yes: bool
) -> dict[str, Any] | None:
    """The run's preflight (#97), printed as ``nimbus bench run`` prints it; ``None`` when
    it may not be dispatched: a blocker, or warnings neither ``yes`` nor the person at the
    terminal confirmed."""
    from nimbus.cli import bench_preflight

    checked = await api.post(f"/benches/{quote(run_id)}/preflight")
    for line in bench_preflight.preflight_lines(checked):
        _write(err, line + "\n")
    if checked["blockers"]:
        _write(err, "nimbus: not dispatched: the preflight found blockers\n")
        return None
    if checked["warnings"] and not (
        yes
        or bench_preflight.confirm(
            f"| dispatch {checked['cells']['to_send']} job(s) despite "
            f"{len(checked['warnings'])} warning(s)? [y/N] ",
            err,
        )
    ):
        _write(err, "nimbus: not dispatched: confirm the preflight's warnings, or pass --yes\n")
        return None
    return checked


async def dispatch_all(
    api: remote.RemoteApi,
    run_id: str,
    err: TextIO,
    clearance: dict[str, Any],
    *,
    accept_issue_drift: bool = False,
) -> dict[str, Any]:
    """Send every cell of a stored run not yet dispatched, a batch at a time, under one
    pass (each cell tried once), each batch naming the ``plan`` its preflight
    (``clearance``, :func:`clear`) checked and the warnings it confirmed; how many went,
    and what was refused. A run whose issues changed since its suite version captured them
    is refused unless ``accept_issue_drift`` (it is then recorded as not comparable)."""
    pass_id = f"cli-{secrets.token_hex(4)}"
    sent, refused, total = 0, [], 0
    remaining = 0
    unverified: dict[str, str] = {}
    for _ in range(MAX_DISPATCH_ROUNDS):
        batch = await api.post(
            f"/benches/{quote(run_id)}/dispatch",
            {
                "pass": pass_id,
                "plan": clearance["plan"],
                **(
                    {"acknowledge": clearance["acknowledge"]}
                    if clearance.get("acknowledge") is not None
                    else {}
                ),
                **({"accept_issue_drift": True} if accept_issue_drift else {}),
            },
        )
        sent += len(batch.get("sent") or [])
        refused += batch.get("refused") or []
        total = batch.get("total", total)
        remaining = batch.get("remaining", 0)
        unverified = batch.get("task_unverified") or unverified
        if not remaining:
            break
    _write(err, f"| {run_id}: {sent} cell(s) sent this pass of {total}")
    _write(err, (f"; {len(refused)} refused" if refused else "") + "\n")
    if unverified:
        _write(err, f"| warning: {suites.unverified_text(unverified)}\n")
        for case_id, why in sorted(unverified.items()):
            _write(err, f"|   {case_id}: {why}\n")
    for cell in refused:
        trial = f" #{cell['trial']}" if cell.get("trial") else ""
        _write(
            err,
            f"|   refused {cell['case_id']} x {cell['arm']}{trial}: "
            f"{cell.get('disposition') or cell.get('status')}\n",
        )
    return {
        "run_id": run_id,
        "sent": sent,
        "refused": refused,
        "remaining": remaining,
        "task_unverified": unverified,
    }


async def _launch(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    suite_id, revision = parse_ref(args.ref)
    arms = _pairs(args.arm, "--arm")
    if not arms:
        raise AppError("name at least one --arm NAME=AGENT")
    body: dict[str, Any] = {
        "workflow": args.workflow,
        "arms": arms,
        "trials": args.trials,
        **({"run_id": args.run_id} if args.run_id else {}),
        **({"actor": args.actor} if args.actor else {}),
        **({"judge": args.judge} if args.judge else {}),
        **({"accept_issue_drift": True} if args.accept_issue_drift else {}),
    }
    async with report_api(args, err) as api:
        bench = await api.post(f"{_version_path(suite_id, revision)}/launch", body)
        run_id = bench["run_id"]
        manifest = bench.get("manifest") or {}
        _write(
            err,
            f"| launched {run_id} from {suite_id}@{bench['suite']['revision']}: manifest "
            f"{_short(manifest.get('hash'))}, {manifest.get('plan', {}).get('cells', 0)} cell(s)\n",
        )
        for warning in bench.get("warnings") or []:
            _write(err, f"| warning: {warning}\n")
        result = None
        if not args.no_dispatch:
            clearance = await clear(api, run_id, err, yes=args.yes)
            if clearance is None:
                _write(err, f"| launched, not dispatched: nimbus bench suite dispatch {run_id}\n")
                _write(
                    out,
                    (render.dumps({"bench": bench, "dispatch": None}) if args.json else run_id)
                    + "\n",
                )
                return EXIT_USAGE
            result = await dispatch_all(
                api, run_id, err, clearance, accept_issue_drift=args.accept_issue_drift
            )
    if args.json:
        _write(out, render.dumps({"bench": bench, "dispatch": result}) + "\n")
    else:
        _write(out, run_id + "\n")
        _write(err, f"| report: nimbus bench report {run_id}\n")
    return EXIT_FAILED if result and (result["refused"] or result["remaining"]) else EXIT_OK


async def _dispatch(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    async with report_api(args, err) as api:
        clearance = await clear(api, args.run_id, err, yes=args.yes)
        if clearance is None:
            return EXIT_USAGE
        result = await dispatch_all(
            api, args.run_id, err, clearance, accept_issue_drift=args.accept_issue_drift
        )
    _write(out, (render.dumps(result) if args.json else args.run_id) + "\n")
    return EXIT_FAILED if result["refused"] or result["remaining"] else EXIT_OK


async def _compare(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    async with report_api(args, err) as api:
        result = await api.get("/suites/compare", {"run": args.run_ids})
    if args.json:
        _write(out, render.dumps(result) + "\n")
    else:
        for run in result["runs"]:
            suite = run.get("suite")
            where = f"{suite['suite_id']}@{suite['revision']}" if suite else "no suite version"
            grading = _short((run.get("grading") or {}).get("hash"))
            _write(out, f"{run['run_id']}: {where}, grading {grading}\n")
        verdict = "comparable" if result["comparable"] else "NOT comparable"
        _write(out, f"{verdict}\n")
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
    show = commands.add_parser("show", parents=[output], help="one version's cases")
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
        "snapshot", parents=[output], help="a new version from a stored bench's pinned cases"
    )
    snapshot.add_argument("run_id", metavar="RUN_ID", help="the stored bench")
    snapshot.add_argument("--suite-id", required=True, help="store it as this suite")
    snapshot.add_argument("--description", **description)
    clone = commands.add_parser(
        "clone", parents=[output], help="a copy under another id, or the suite's next revision"
    )
    clone.add_argument("ref", metavar="REF", help=ref_help)
    clone.add_argument("--to", required=True, help="the suite to store it as (the same: revise)")
    clone.add_argument("--tags", action="append", metavar="CASE=T1,T2", help="replace tags")
    clone.add_argument("--drop", action="append", metavar="CASE", help="leave a case out")
    clone.add_argument("--description", **description)
    for command in (snapshot, clone):
        command.add_argument(
            "--difficulty", action="append", metavar="CASE=LEVEL", help="easy, medium or hard"
        )
    launch = commands.add_parser(
        "launch", parents=[output], help="a new run of a version, its plan frozen, dispatched"
    )
    launch.add_argument("ref", metavar="REF", help=ref_help)
    launch.add_argument("--workflow", required=True, help="the Updraft benchmark workflow")
    launch.add_argument(
        "--arm", action="append", required=True, metavar="NAME=AGENT", help="an arm (repeat)"
    )
    launch.add_argument("--actor", help="the GitHub login that dispatches (when several may)")
    launch.add_argument("--judge", help="the agent that reviews every arm's result")
    launch.add_argument("--trials", type=int, default=1, help="runs of each case x arm")
    launch.add_argument("--run-id", help="the new run's id (default: generated)")
    launch.add_argument(
        "--no-dispatch", action="store_true", help="create the run; dispatch it later"
    )
    dispatch = commands.add_parser(
        "dispatch", parents=[output], help="resume a stored run: send what was not dispatched"
    )
    dispatch.add_argument("run_id", metavar="RUN_ID", help="the stored run")
    for command in (launch, dispatch):
        command.add_argument(
            "--accept-issue-drift",
            action="store_true",
            help="run even if an issue changed since its case was captured (the run is "
            "then recorded as not comparable)",
        )
        command.add_argument(
            "--yes", action="store_true", help="dispatch despite the preflight's warnings"
        )
    compare = commands.add_parser(
        "compare", parents=[output], help="whether runs compare: same suite and grading"
    )
    compare.add_argument("run_ids", nargs="+", metavar="RUN_ID", help="two or more runs")
