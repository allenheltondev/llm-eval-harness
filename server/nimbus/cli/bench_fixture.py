"""``nimbus bench fixture``: grading fixtures kept in Nimbus.

A fixture is a directory holding ``hidden/`` (files at repository-relative paths),
``reference.patch`` and, optionally, ``faults/*.patch``.

* ``push DIR`` -- keep it; prints the id a task names as ``stored_fixture``.
* ``list`` -- the fixtures you keep: ids, labels and counts.
* ``pull ID --to DIR`` -- write one back out, into a directory that does not exist yet.
"""

from __future__ import annotations

import argparse
import base64
import os
from pathlib import Path
from typing import Any, TextIO

from nimbus.agentjobs import fixture_store, fixtures
from nimbus.cli import render
from nimbus.cli.bench import EXIT_OK, _write, report_api
from nimbus.errors import AppError


def read_directory(directory: Path) -> dict[str, dict[str, Any]]:
    """The case's files in ``directory``. Anything else at its top is left out; a link is
    refused, as what it names is not what would be kept."""
    if not directory.is_dir():
        raise AppError(f"{directory} is not a directory")
    found: dict[str, dict[str, Any]] = {}
    for root, directories, names in os.walk(directory):
        for name in (*directories, *names):
            path = Path(root, name)
            relative = path.relative_to(directory).as_posix()
            wanted = relative.split("/")[0] in (fixtures.HIDDEN_DIR, fixtures.FAULTS_DIR)
            if path.is_symlink() and (wanted or relative == fixtures.REFERENCE_PATCH):
                raise AppError(f"{relative} is a link: a fixture holds files only")
            if name in names and fixtures.case_file(relative):
                found[relative] = {
                    "content": base64.b64encode(path.read_bytes()).decode(),
                    "executable": os.access(path, os.X_OK),
                }
    return fixture_store.checked_files(found)


def write_directory(directory: Path, files: fixture_store.Files) -> None:
    """The files, under a directory made for them."""
    checked = fixture_store.checked_files(files)
    try:
        directory.mkdir(parents=True)
    except FileExistsError:
        raise AppError(f"{directory} exists already: name a new directory") from None
    for relative, file in checked.items():
        path = directory / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(fixture_store.content_of(file))
        if file["executable"]:
            path.chmod(0o755)


async def _push(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    files = read_directory(args.directory)
    async with report_api(args, err) as api:
        kept = await api.post("/fixtures", {"files": files, "label": args.label})
    if kept["id"] != fixture_store.fixture_id(files):
        raise AppError("the server kept other files than were sent; do not use this fixture")
    if args.json:
        _write(out, render.dumps(kept) + "\n")
        return EXIT_OK
    known = "" if kept["added"] else " (kept already)"
    _write(err, f"| {kept['hidden_files']} hidden files, {kept['faults']} faults{known}\n")
    _write(out, kept["id"] + "\n")
    return EXIT_OK


async def _list(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    async with report_api(args, err) as api:
        page = await api.get("/fixtures")
    if args.json:
        _write(out, render.dumps(page) + "\n")
    elif page["items"]:
        rows = [
            [
                item["id"],
                item.get("label") or "-",
                str(item["hidden_files"]),
                str(item["faults"]),
                item["added_at"][:10],
            ]
            for item in page["items"]
        ]
        _write(out, render.table(rows, ["FIXTURE", "LABEL", "HIDDEN", "FAULTS", "ADDED"]) + "\n")
    else:
        _write(err, "| no fixtures kept yet: nimbus bench fixture push DIR\n")
    return EXIT_OK


async def _pull(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    if not fixtures.VALIDATION_KEY.fullmatch(args.id):
        raise AppError(f"{args.id!r} is not a fixture's id (64 hex)")
    async with report_api(args, err) as api:
        kept = await api.get(f"/fixtures/{args.id}/content")
    if fixture_store.fixture_id(kept["files"]) != args.id:
        raise AppError("the files the server sent are not that fixture's")
    write_directory(args.to, kept["files"])
    _write(err, f"| {len(kept['files'])} files in {args.to}\n")
    return EXIT_OK


_ACTIONS = {"push": _push, "list": _list, "pull": _pull}


async def fixture(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    return await _ACTIONS[args.fixture_command](args, out, err)


def add_parser(actions: Any, output: argparse.ArgumentParser) -> None:
    """``nimbus bench fixture ACTION``."""
    parser = actions.add_parser(
        "fixture", parents=[output], help="hidden tests kept in Nimbus: push, list, pull"
    )
    commands = parser.add_subparsers(dest="fixture_command", metavar="ACTION", required=True)
    push = commands.add_parser("push", parents=[output], help="keep a directory as a fixture")
    push.add_argument(
        "directory",
        type=Path,
        metavar="DIR",
        help="holds hidden/, reference.patch and, optionally, faults/*.patch",
    )
    push.add_argument("--label", help="a name of your own for it")
    commands.add_parser("list", parents=[output], help="the fixtures you keep")
    pull = commands.add_parser("pull", parents=[output], help="write a fixture back out")
    pull.add_argument("id", metavar="ID", help="the fixture's id")
    pull.add_argument(
        "--to", type=Path, required=True, metavar="DIR", help="a directory to make for it"
    )
