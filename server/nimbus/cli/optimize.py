"""``nimbus optimize``: a smoke suite from some of a suite's cases, and a check that it still holds.

Both commands work on files, offline: no model is called and nothing is sent anywhere.
The decisions are :mod:`nimbus.evals.optimize_export`'s; this module reads the files,
writes the outputs and says what happened.

* ``export FILE --case ID ...`` -- write the selected cases as a runnable smoke suite,
  beside a separate versioned report that says what they were chosen from. The source
  file is never written, and nothing is overwritten without ``--force``.
* ``recheck REPORT --suite FILE`` -- compare a report with the suite as it is now:
  changed cases, missing cases, lost tag coverage, newly missed regressions and missing
  source configuration. Exit ``3`` when anything has drifted, so a CI job can hold on it.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, TextIO

import yaml

from nimbus.cli import render
from nimbus.cli.bench import EXIT_USAGE
from nimbus.cli.commands import EXIT_FAILED, EXIT_OK, _write
from nimbus.cli.gating import EXIT_GATE_FAILED
from nimbus.config import Settings
from nimbus.evals.optimize_export import (
    SMOKE_SUFFIX,
    OptimizeExportError,
    export_smoke_suite,
    recheck_optimization_report,
)

#: Suffixes a smoke suite may be written with; anything else is written as YAML.
_SUITE_SUFFIXES = (".yaml", ".yml", ".json")


class _Refused(Exception):
    """An input this command cannot use: the message is one line for stderr."""


def _read_document(path: Path, what: str) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise _Refused(f"{what} {path}: {exc.strerror or exc}") from None
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError:
        raise _Refused(f"{what} {path}: not valid YAML or JSON") from None


def _read_json(path: Path, what: str) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise _Refused(f"{what} {path}: {exc.strerror or exc}") from None
    except json.JSONDecodeError:
        raise _Refused(f"{what} {path}: not valid JSON") from None


def _comparisons(path: Path | None) -> list[dict[str, Any]]:
    """``--comparisons``: a JSON list of comparisons, or an object with a ``comparisons`` list."""
    if path is None:
        return []
    document = _read_json(path, "--comparisons")
    items = document.get("comparisons") if isinstance(document, dict) else document
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise _Refused(
            f"--comparisons {path}: expected a list of comparison objects, "
            'or an object with a "comparisons" list'
        )
    return items


def _default_outputs(source: Path) -> tuple[Path, Path]:
    """``NAME-smoke.EXT`` and ``NAME-smoke.report.json``, beside the source file."""
    suffix = source.suffix if source.suffix.lower() in _SUITE_SUFFIXES else ".yaml"
    stem = f"{source.stem}{SMOKE_SUFFIX}"
    return source.with_name(f"{stem}{suffix}"), source.with_name(f"{stem}.report.json")


def _suite_text(suite: dict[str, Any], path: Path) -> str:
    if path.suffix.lower() == ".json":
        return json.dumps(suite, indent=2, ensure_ascii=False) + "\n"
    return yaml.safe_dump(suite, sort_keys=False, allow_unicode=True, default_flow_style=False)


def _check_targets(source: Path, targets: list[Path], force: bool) -> None:
    """Refuse outputs that would overwrite the source, or that exist and were not asked for."""
    resolved_source = source.resolve()
    if len({target.resolve() for target in targets}) != len(targets):
        raise _Refused("the suite and the report need different paths")
    for target in targets:
        if target.resolve() == resolved_source:
            raise _Refused(f"{target} is the source suite: it is never overwritten")
        if target.exists() and not force:
            raise _Refused(f"{target} already exists; pass --force to replace it")


def cli_optimize_export(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO
) -> int:
    """``nimbus optimize export``: write the smoke suite and its report."""
    source: Path = args.file
    try:
        document = _read_document(source, "suite")
        if not isinstance(document, dict):
            raise _Refused(f"suite {source}: expected a mapping at the top level")
        suite_path, report_path = _default_outputs(source)
        suite_path = args.out or suite_path
        report_path = args.report or report_path
        _check_targets(source, [suite_path, report_path], args.force)
        result = export_smoke_suite(
            document,
            args.case_ids,
            constraints={"required_tags": args.required_tags} if args.required_tags else None,
            source_evaluation_ids=args.evaluation_ids,
        )
    except _Refused as exc:
        _write(err, f"nimbus: {exc}\n")
        return EXIT_USAGE
    except OptimizeExportError as exc:
        _write(err, f"nimbus: {exc.message}\n")
        return EXIT_USAGE

    suite, report = result["suite"], result["report"]
    try:
        suite_path.write_text(_suite_text(suite, suite_path), encoding="utf-8")
        report_path.write_text(render.dumps(report) + "\n", encoding="utf-8")
    except OSError as exc:
        _write(err, f"nimbus: could not write the export: {exc.strerror or exc}\n")
        return EXIT_FAILED

    _write(
        err,
        f"| smoke suite {suite['name']}: {len(suite['cases'])} of "
        f"{len(report['source']['case_fingerprints'])} case(s), written to {suite_path}\n"
        f"| optimization report: {report_path}\n",
    )
    if args.json:
        _write(
            out,
            render.dumps(
                {
                    "suite_path": str(suite_path),
                    "report_path": str(report_path),
                    "suite": suite,
                    "report": report,
                }
            )
            + "\n",
        )
    else:
        _write(out, f"{suite_path}\n{report_path}\n")
    return EXIT_OK


def cli_optimize_recheck(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO
) -> int:
    """``nimbus optimize recheck``: compare a report with the suite as it is now."""
    try:
        report = _read_json(args.report, "report")
        suite = _read_document(args.suite, "--suite")
        if not isinstance(suite, dict):
            raise _Refused(f"--suite {args.suite}: expected a mapping at the top level")
        result = recheck_optimization_report(
            report,
            suite,
            new_comparisons=_comparisons(args.comparisons),
            required_tags=args.required_tags or None,
        )
    except _Refused as exc:
        _write(err, f"nimbus: {exc}\n")
        return EXIT_USAGE
    except OptimizeExportError as exc:
        _write(err, f"nimbus: {exc.message}\n")
        return EXIT_USAGE

    if args.json:
        _write(out, render.dumps(result) + "\n")
    if result["stale"]:
        for reason in result["reasons"]:
            _write(err, f"stale: {reason['message']}\n")
        drift = result["drift"]
        gone = set(drift["missing_cases"])
        kept = [case_id for case_id in result["selected_case_ids"] if case_id not in gone]
        refresh = " ".join(f"--case {case_id}" for case_id in kept)
        _write(err, f"refresh offered: nimbus optimize export {args.suite} {refresh}\n")
        return EXIT_GATE_FAILED
    _write(
        err,
        f"report is current: all {len(result['selected_case_ids'])} selected case(s) still match "
        "the suite\n",
    )
    return EXIT_OK


def optimize(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """Dispatch to the ``optimize`` action the user named."""
    actions = {"export": cli_optimize_export, "recheck": cli_optimize_recheck}
    return actions[args.optimize_command](args, settings, out, err)


def add_parser(subparsers: Any, output: argparse.ArgumentParser) -> None:
    """Register ``nimbus optimize`` and its actions."""
    parser = subparsers.add_parser(
        "optimize",
        parents=[output],
        help="export a smoke suite from some cases, and check it still matches the suite",
        description=(
            "Write the selected cases of a suite as a runnable smoke suite, with a separate "
            "versioned report of how they were chosen, and check that report later for drift: "
            "changed or missing cases, lost tag coverage, newly missed regressions. Offline: no "
            "model is called. The source file is never overwritten."
        ),
    )
    actions = parser.add_subparsers(dest="optimize_command", metavar="ACTION", required=True)

    export = actions.add_parser(
        "export",
        parents=[output],
        help="write a smoke suite of the selected cases, and its report",
        description=(
            "Write the cases named with --case as <name>-smoke, keeping everything else the "
            "suite sets (assertions, repeats, run config, rubric, arms, gate settings), and a "
            "versioned report beside it. Both are written beside the source unless --out or "
            "--report says otherwise."
        ),
    )
    export.add_argument("file", type=Path, metavar="FILE", help="the suite file to select from")
    export.add_argument(
        "--case",
        action="append",
        required=True,
        dest="case_ids",
        metavar="ID",
        help="a case to keep (repeatable; the smoke suite keeps the suite's own order)",
    )
    export.add_argument(
        "--out", type=Path, metavar="FILE", help="where to write the smoke suite (.yaml or .json)"
    )
    export.add_argument(
        "--report", type=Path, metavar="FILE", help="where to write the optimization report"
    )
    export.add_argument(
        "--required-tag",
        action="append",
        dest="required_tags",
        metavar="TAG",
        help="a tag the smoke suite must keep covering; recorded in the report (repeatable)",
    )
    export.add_argument(
        "--evaluation",
        action="append",
        dest="evaluation_ids",
        metavar="ID",
        help="an evaluation the selection drew on; recorded in the report (repeatable)",
    )
    export.add_argument("--force", action="store_true", help="replace existing output files")

    recheck = actions.add_parser(
        "recheck",
        parents=[output],
        help="check a report against the suite as it is now",
        description=(
            "Compare an optimization report with its suite as it is now. Exit 3 when anything "
            "has drifted (the report is stale); 0 when it still holds; 2 when a file cannot be "
            "used. Nothing is rewritten: the refresh is a new `optimize export`."
        ),
    )
    recheck.add_argument("report", type=Path, metavar="REPORT", help="the optimization report")
    recheck.add_argument(
        "--suite",
        type=Path,
        required=True,
        metavar="FILE",
        help="the source suite file, as it is now (not the smoke suite)",
    )
    recheck.add_argument(
        "--require-tag",
        action="append",
        dest="required_tags",
        metavar="TAG",
        help="required tags to check, in place of the report's (repeatable)",
    )
    recheck.add_argument(
        "--comparisons",
        type=Path,
        metavar="FILE",
        help="comparisons made since the report, as JSON, to check for newly missed regressions",
    )
