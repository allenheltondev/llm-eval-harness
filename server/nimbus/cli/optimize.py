"""``nimbus optimize``: export a runnable smoke suite and check it for drift (#120).

* ``export SUITE --case ID ...`` -- writes the selected cases as a runnable suite
  (``SUITE-smoke.yaml``) and a separate, versioned report beside it
  (``SUITE-smoke.report.json``). The source suite is never written to. Outputs
  that already exist are refused unless ``--force``.
* ``recheck REPORT --suite FILE`` -- says whether the report still describes the
  suite as it is: changed or missing cases, lost required tags, and (with
  ``--comparisons``) new history with a regression no selected case catches.
  Exit ``3`` when anything drifted, so a CI job can hold on it.

Both run offline: they read files and call no model. The logic lives in
:mod:`nimbus.evals.optimize_export`; this module only reads and writes files.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, TextIO

import yaml

from nimbus.cli import gating
from nimbus.cli.commands import EXIT_OK, _write
from nimbus.config import Settings
from nimbus.errors import AppError
from nimbus.evals import optimize_export
from nimbus.evals.optimize_export import OptimizeExportError

#: Suffixes the default output names take, beside the source suite.
SMOKE_SUFFIX = optimize_export.SMOKE_SUFFIX
REPORT_SUFFIX = ".report.json"


def add_parser(subparsers: Any, output: argparse.ArgumentParser) -> None:
    """``nimbus optimize export`` and ``nimbus optimize recheck``."""
    parser = subparsers.add_parser(
        "optimize",
        parents=[output],
        help="export a smoke suite from selected cases, and check a report for drift",
        description=(
            "Export the selected cases of a suite as a runnable smoke suite, with a separate "
            "optimization report recording what was selected and from what. `recheck` says "
            "whether that report still describes the suite: changed or missing cases, lost "
            "required tags, or new history with a regression no selected case catches. It "
            "calls no model; exit 3 when the report is stale."
        ),
    )
    actions = parser.add_subparsers(dest="optimize_command", metavar="ACTION", required=True)

    export = actions.add_parser(
        "export", parents=[output], help="write a smoke suite and its report"
    )
    export.add_argument("suite", type=Path, metavar="SUITE", help="the suite file to export from")
    export.add_argument(
        "--case",
        dest="cases",
        action="append",
        required=True,
        metavar="ID",
        help="a case to keep (repeatable); cases keep their order in the suite",
    )
    export.add_argument(
        "--required-tag",
        dest="required_tags",
        action="append",
        metavar="TAG",
        help="a tag the selection must keep covering (repeatable); recheck uses it",
    )
    export.add_argument(
        "-o",
        "--out",
        type=Path,
        metavar="FILE",
        help="the smoke suite (default: SUITE-smoke.yaml beside SUITE)",
    )
    export.add_argument(
        "--report",
        type=Path,
        metavar="FILE",
        help="the report (default: SUITE-smoke.report.json beside SUITE)",
    )
    export.add_argument(
        "--force", action="store_true", help="overwrite existing outputs (never SUITE itself)"
    )

    recheck = actions.add_parser(
        "recheck", parents=[output], help="check a report against the suite as it is now"
    )
    recheck.add_argument("report", type=Path, metavar="REPORT", help="the report JSON")
    recheck.add_argument(
        "--suite", type=Path, metavar="FILE", required=True, help="the suite to check it against"
    )
    recheck.add_argument(
        "--required-tag",
        dest="required_tags",
        action="append",
        metavar="TAG",
        help="required tags to check, instead of the report's (repeatable)",
    )
    recheck.add_argument(
        "--comparisons",
        type=Path,
        metavar="FILE",
        help=(
            "new history since the export: a JSON list of comparisons, each with an id and "
            "reference/candidate outcomes per case (or an object with a 'comparisons' list)"
        ),
    )


def optimize(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """Dispatch ``nimbus optimize ACTION``."""
    if args.optimize_command == "export":
        return cli_optimize_export(args, settings, out, err)
    return cli_optimize_recheck(args, settings, out, err)


def _read_suite(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise AppError(f"{path}: {exc.strerror or exc}") from None
    except (UnicodeDecodeError, yaml.YAMLError):
        raise AppError(f"{path}: not valid YAML or JSON") from None
    if not isinstance(data, dict):
        raise AppError(f"{path}: expected a mapping at the top level (name, run_config, cases)")
    return data


def _read_json(path: Path, what: str) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise AppError(f"{path}: {exc.strerror or exc}") from None
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise AppError(f"{path}: {what} is not valid JSON") from None


def _read_comparisons(path: Path) -> list[dict[str, Any]]:
    data = _read_json(path, "the comparisons file")
    if isinstance(data, dict) and isinstance(data.get("comparisons"), list):
        data = data["comparisons"]
    if not isinstance(data, list):
        raise AppError(f"{path}: expected a list of comparisons")
    return data


def _refusal(exc: OptimizeExportError) -> AppError:
    return AppError(f"{exc.message} ({exc.code})")


def _check_targets(suite: Path, targets: list[Path], force: bool) -> None:
    source = suite.resolve()
    for target in targets:
        if target.resolve() == source:
            raise AppError(f"refusing to write over the source suite: {suite}")
        if target.exists() and not force:
            raise AppError(f"{target} already exists; pass --force to overwrite it")
    if len({target.resolve() for target in targets}) != len(targets):
        raise AppError("the suite and the report need different output paths")


def cli_optimize_export(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO
) -> int:
    """``optimize export``: write the smoke suite and its report, never the source."""
    source = _read_suite(args.suite)
    stem = args.suite.stem
    suite_out = args.out or args.suite.with_name(f"{stem}{SMOKE_SUFFIX}.yaml")
    report_out = args.report or args.suite.with_name(f"{stem}{SMOKE_SUFFIX}{REPORT_SUFFIX}")
    _check_targets(args.suite, [suite_out, report_out], args.force)

    constraints: dict[str, Any] = {}
    if args.required_tags:
        constraints["required_tags"] = list(dict.fromkeys(args.required_tags))
    try:
        result = optimize_export.export_smoke_suite(source, args.cases, constraints=constraints)
    except OptimizeExportError as exc:
        raise _refusal(exc) from None

    suite_out.write_text(
        yaml.safe_dump(result["suite"], sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    report_out.write_text(json.dumps(result["report"], indent=2) + "\n", encoding="utf-8")
    selected = result["report"]["selected_case_ids"]
    total = len(source.get("cases") or [])
    if args.json:
        payload = {
            "type": "optimize_export",
            "suite": str(suite_out),
            "report": str(report_out),
            "selected_case_ids": selected,
        }
        _write(out, json.dumps(payload) + "\n")
    else:
        _write(
            err,
            f"wrote {suite_out} ({len(selected)} of {total} cases) and {report_out}\n",
        )
    return EXIT_OK


def cli_optimize_recheck(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO
) -> int:
    """``optimize recheck``: is the report still good for this suite? Exit 3 when stale."""
    report = _read_json(args.report, "the report")
    suite = _read_suite(args.suite)
    comparisons = _read_comparisons(args.comparisons) if args.comparisons else []
    try:
        result = optimize_export.recheck_optimization_report(
            report,
            suite,
            new_comparisons=comparisons,
            required_tags=args.required_tags,
        )
    except OptimizeExportError as exc:
        raise _refusal(exc) from None

    if args.json:
        _write(out, json.dumps({"type": "optimize_recheck", **result}) + "\n")
    else:
        for reason in result["reasons"]:
            _write(err, f"stale: {reason['message']}\n")
        if not result["stale"]:
            count = len(result["selected_case_ids"])
            _write(err, f"report is current; {count} selected case(s) unchanged\n")
        else:
            _write(err, "refresh offered: run `nimbus optimize export` again\n")
    return gating.EXIT_GATE_FAILED if result["stale"] else EXIT_OK
