"""``nimbus optimize``: export a smoke suite and recheck a report for drift (#120).

``optimize export`` reads a suite file and a list of selected case ids and
writes two files: the smoke suite (a redacted copy filtered to those cases)
and a separate versioned optimization report recording what was exported.
``optimize recheck`` reads a report and the suite as it exists now and reports
drift: changed or missing cases, lost tag coverage, newly missed regressions,
or a missing source configuration. Any drift makes the report stale and a
refresh offered.

Both commands are pure translations of
:mod:`nimbus.evals.optimize_export`: they read files and write JSON, call no
model, and store nothing.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, TextIO

import yaml

from nimbus.config import Settings
from nimbus.errors import AppError
from nimbus.evals.optimize_export import (
    OptimizeExportError,
    export_smoke_suite,
    recheck_optimization_report,
)

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2


def _write(stream: TextIO, text: str) -> None:
    stream.write(text)
    stream.flush()


def _read_yaml(path: Path, what: str) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AppError(f"{what} {path}: {exc.strerror or exc}") from None
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError:
        raise AppError(f"{what} {path}: not valid YAML or JSON") from None


def _read_json(path: Path, what: str) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AppError(f"{what} {path}: {exc.strerror or exc}") from None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        raise AppError(f"{what} {path}: not valid JSON") from None


def _write_json(path: Path, document: Any) -> None:
    try:
        path.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    except OSError as exc:
        raise AppError(f"cannot write {path}: {exc.strerror or exc}") from None


def _load_suite(path: Path) -> dict[str, Any]:
    spec = _read_yaml(path, "suite")
    if not isinstance(spec, dict):
        raise AppError(f"suite {path}: expected a mapping at the top level")
    return spec


def cli_optimize_export(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO
) -> int:
    """``nimbus optimize export``: write a smoke suite and its report."""
    suite = _load_suite(args.suite)
    selected = list(args.case or [])
    constraints: dict[str, Any] = {}
    if args.required_tag:
        constraints["required_tags"] = list(args.required_tag)
    if args.max_cases is not None:
        constraints["max_cases"] = args.max_cases
    try:
        result = export_smoke_suite(
            suite,
            selected,
            constraints=constraints or None,
            source_evaluation_ids=list(args.source_evaluation or []),
        )
    except OptimizeExportError as exc:
        raise AppError(str(exc), code=exc.code) from None
    _write_json(args.out_suite, result["suite"])
    _write_json(args.out_report, result["report"])
    _write(
        err,
        f"wrote smoke suite {args.out_suite} ({len(result['suite']['cases'])} cases) "
        f"and report {args.out_report}\n",
    )
    if args.json:
        _write(out, json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    return EXIT_OK


def cli_optimize_recheck(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO
) -> int:
    """``nimbus optimize recheck``: check a report against the current suite."""
    report = _read_json(args.report, "report")
    suite = _load_suite(args.suite)
    new_comparisons: list[dict[str, Any]] = []
    for path in args.comparison or []:
        comp = _read_json(path, "comparison")
        if not isinstance(comp, dict):
            raise AppError(f"comparison {path}: expected a mapping at the top level")
        new_comparisons.append(comp)
    try:
        result = recheck_optimization_report(
            report,
            suite,
            new_comparisons=new_comparisons,
            required_tags=list(args.required_tag) if args.required_tag else None,
        )
    except OptimizeExportError as exc:
        raise AppError(str(exc), code=exc.code) from None
    if args.json:
        _write(out, json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    else:
        drift = result["drift"]
        if result["stale"]:
            _write(err, "report is STALE; a refresh is offered\n")
            for reason in result["reasons"]:
                _write(err, f"  drift: {reason}\n")
            if drift["changed_cases"]:
                _write(err, "  changed cases: " + ", ".join(drift["changed_cases"]) + "\n")
            if drift["missing_cases"]:
                _write(err, "  missing cases: " + ", ".join(drift["missing_cases"]) + "\n")
            if drift["lost_tag_coverage"]:
                _write(err, "  lost tag coverage: " + ", ".join(drift["lost_tag_coverage"]) + "\n")
            for entry in drift["newly_missed_regressions"]:
                _write(
                    err,
                    f"  newly missed regression in {entry['comparison_id']}: "
                    + ", ".join(entry["cases"])
                    + "\n",
                )
            if drift["missing_source_configuration"]:
                _write(err, "  missing source configuration in the report\n")
        else:
            _write(err, "report is current; no drift\n")
    return EXIT_OK if not result["stale"] else 3


def optimize(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """Dispatch `nimbus optimize export` or `nimbus optimize recheck`."""
    if args.optimize_command == "export":
        return cli_optimize_export(args, settings, out, err)
    return cli_optimize_recheck(args, settings, out, err)


def add_parser(subparsers: Any, output: argparse.ArgumentParser) -> None:
    """``nimbus optimize`` and its actions."""
    optimize = subparsers.add_parser(
        "optimize",
        parents=[output],
        help="export a smoke suite from a selection, or recheck a report for drift",
        description=(
            "Suite optimization exports: `export` writes a runnable smoke suite "
            "(a redacted copy filtered to the selected cases) and a separate "
            "versioned report; `recheck` reads a report and the suite as it now "
            "exists and reports drift."
        ),
    )
    actions = optimize.add_subparsers(dest="optimize_command", metavar="ACTION", required=True)

    export = actions.add_parser(
        "export",
        parents=[output],
        help="write a smoke suite and an optimization report from a selection",
    )
    export.add_argument(
        "--suite", type=Path, required=True, metavar="FILE", help="the source suite file"
    )
    export.add_argument(
        "--case",
        action="append",
        metavar="ID",
        help="a case id to keep in the smoke suite (repeatable; at least one)",
    )
    export.add_argument(
        "--out-suite",
        type=Path,
        required=True,
        metavar="FILE",
        help="where to write the smoke suite",
    )
    export.add_argument(
        "--out-report",
        type=Path,
        required=True,
        metavar="FILE",
        help="where to write the optimization report",
    )
    export.add_argument(
        "--required-tag",
        action="append",
        metavar="TAG",
        help="a tag the selection must cover (repeatable)",
    )
    export.add_argument(
        "--max-cases", type=int, default=None, metavar="N", help="record a case-count constraint"
    )
    export.add_argument(
        "--source-evaluation",
        action="append",
        metavar="ID",
        help="an evaluation id the selection was based on (repeatable)",
    )

    recheck = actions.add_parser(
        "recheck",
        parents=[output],
        help="check an optimization report against the current suite for drift",
    )
    recheck.add_argument(
        "--report",
        type=Path,
        required=True,
        metavar="FILE",
        help="the optimization report to recheck",
    )
    recheck.add_argument(
        "--suite", type=Path, required=True, metavar="FILE", help="the suite as it exists now"
    )
    recheck.add_argument(
        "--comparison",
        action="append",
        type=Path,
        metavar="FILE",
        help="a new-history comparison JSON to check for newly missed regressions (repeatable)",
    )
    recheck.add_argument(
        "--required-tag",
        action="append",
        metavar="TAG",
        help="override the required tags (repeatable)",
    )
