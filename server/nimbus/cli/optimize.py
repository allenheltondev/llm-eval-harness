"""``nimbus optimize``: export a smoke suite and recheck an optimization report (#120).

* ``export`` reads a suite file, filters it to the selected cases, redacts
  secrets, and writes the smoke suite and its versioned optimization report as
  two JSON documents.
* ``recheck`` reads a stored report and the suite as it is now, and reports
  whether the selection has drifted: changed or missing cases, lost tag
  coverage, new regressions no selected case catches, or a source configuration
  that can no longer be matched.

Both are pure operations over JSON files: no model calls, no history reads.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, TextIO

from nimbus.cli import render
from nimbus.config import Settings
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


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise OptimizeExportError(exc.strerror or str(exc), code="malformed_suite") from None
    except json.JSONDecodeError:
        raise OptimizeExportError(f"{path}: not valid JSON", code="malformed_suite") from None


def _write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def add_parser(subparsers: Any, output: argparse.ArgumentParser) -> None:
    """``nimbus optimize`` and its actions."""
    optimize = subparsers.add_parser(
        "optimize",
        parents=[output],
        help="export a smoke suite and recheck an optimization report for drift",
        description=(
            "Export a runnable smoke suite from a suite file and its selected cases, "
            "with a separate versioned optimization report; recheck a stored report "
            "against the suite as it is now for drift."
        ),
    )
    actions = optimize.add_subparsers(dest="optimize_command", metavar="ACTION", required=True)

    export = actions.add_parser(
        "export", parents=[output], help="write a smoke suite and its optimization report"
    )
    export.add_argument("suite", type=Path, metavar="FILE", help="the source suite file (JSON)")
    export.add_argument(
        "--case",
        action="append",
        required=True,
        metavar="ID",
        help="a case to keep in the smoke suite (repeatable)",
    )
    export.add_argument(
        "--out", type=Path, required=True, metavar="FILE", help="write the smoke suite here"
    )
    export.add_argument(
        "--report-out",
        type=Path,
        required=True,
        metavar="FILE",
        help="write the optimization report here",
    )
    export.add_argument(
        "--evaluation-id",
        action="append",
        metavar="ID",
        help="a source evaluation id to record in the report (repeatable)",
    )

    recheck = actions.add_parser(
        "recheck",
        parents=[output],
        help="check a stored report against the current suite for drift",
    )
    recheck.add_argument(
        "report", type=Path, metavar="FILE", help="the stored optimization report (JSON)"
    )
    recheck.add_argument("suite", type=Path, metavar="FILE", help="the current suite file (JSON)")
    recheck.add_argument(
        "--tag",
        action="append",
        metavar="TAG",
        help="a required tag to check coverage of (repeatable; default: the report's constraints)",
    )


def _export(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    source_suite = _read_json(args.suite)
    result = export_smoke_suite(
        source_suite,
        args.case,
        source_evaluation_ids=args.evaluation_id,
    )
    _write_json(args.out, result["suite"])
    _write_json(args.report_out, result["report"])
    if args.json:
        _write(out, render.dumps(result) + "\n")
    else:
        _write(
            err,
            f"| wrote {args.out} ({len(result['suite']['cases'])} case(s)) and "
            f"{args.report_out} (report v{result['report']['version']})\n",
        )
    return EXIT_OK


def _recheck(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    report = _read_json(args.report)
    current_suite = _read_json(args.suite)
    result = recheck_optimization_report(
        report,
        current_suite,
        required_tags=args.tag,
    )
    if args.json:
        _write(out, render.dumps(result) + "\n")
    elif result["stale"]:
        _write(err, "| report is stale; a refresh is offered\n")
        for reason in result["reasons"]:
            _write(err, f"|   {reason['code']}: {reason}\n")
    else:
        _write(err, "| report is current; no drift detected\n")
    return EXIT_OK if not result["stale"] else EXIT_FAILED


def optimize(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """Export a smoke suite or recheck an optimization report."""
    try:
        if args.optimize_command == "export":
            return _export(args, out, err)
        return _recheck(args, out, err)
    except OptimizeExportError as exc:
        _write(err, f"nimbus: {exc.message}\n")
        return EXIT_USAGE
