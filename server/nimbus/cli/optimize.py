"""``nimbus optimize``: export a runnable smoke suite and its report, and recheck the report (#120).

``export`` keeps the selected cases of a suite file in a new smoke suite, written
beside the source by default, and a separate, versioned report that says what the
selection was about. ``recheck`` reads that report back against the suite as it is
now, and against any new history given with ``--comparisons``, and says what has
drifted. It calls no model and costs nothing.

Conventions:

* The source is never overwritten. Both outputs must be new files; an existing
  file, or the suite itself, is refused.
* The smoke suite is checked with the same loader ``nimbus eval --suite`` uses
  before it is written, and it must read back to exactly what was written.
* A smoke suite that points at prompt files (``arms:`` with ``system_prompt_file``)
  must be written beside the suite, because those paths are relative to it.
* ``recheck`` exits ``3`` when the report is stale, as ``plan check`` does, and
  ``0`` when it still holds. ``--json`` prints the whole result on stdout.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, TextIO

import yaml

from nimbus import arms as arms_module
from nimbus.cli import render
from nimbus.cli.gating import EXIT_GATE_FAILED
from nimbus.config import Settings
from nimbus.errors import AppError
from nimbus.evals import optimize_export
from nimbus.evals.optimize_export import OptimizeExportError
from nimbus.suite_edit import SuiteEditError, stored_suite, validate_suite_text

EXIT_OK = 0
EXIT_USAGE = 2

#: Suite-file keys that belong to the evaluation request, not the suite proper; they
#: are carried through to the smoke suite as they were written.
_REQUEST_KEYS = ("rubric", "grader", "panel", "max_cost_usd", *arms_module.FILE_KEYS)


class _Usage(Exception):
    """A bad invocation, or an input that cannot be used as given."""


def add_parser(subparsers: Any, output: argparse.ArgumentParser) -> None:
    """``nimbus optimize`` and its actions."""
    optimize = subparsers.add_parser(
        "optimize",
        parents=[output],
        help="export a smoke suite of selected cases with its report; recheck the report",
        description=(
            "Keep the selected cases of a suite file as a runnable smoke suite, and write "
            "the report that says what the selection was about. `recheck` reads that report "
            "back against the suite as it is now and any new history, and exits 3 when it "
            "has drifted and a refresh is due. Nothing is overwritten, and no model is called."
        ),
    )
    actions = optimize.add_subparsers(dest="optimize_command", metavar="ACTION", required=True)

    export = actions.add_parser(
        "export",
        parents=[output],
        help="write a smoke suite of the chosen cases, and its report",
    )
    export.add_argument(
        "suite", type=Path, metavar="SUITE", help="the suite file to take cases from"
    )
    export.add_argument(
        "--case",
        dest="cases",
        action="append",
        metavar="ID",
        help="a case to keep (repeatable); the smoke suite keeps them in suite order",
    )
    export.add_argument(
        "--out",
        type=Path,
        metavar="FILE",
        help="the smoke suite to write (default: NAME-smoke.yaml beside SUITE)",
    )
    export.add_argument(
        "--report",
        type=Path,
        metavar="FILE",
        help="the report to write (default: NAME-smoke.report.json beside SUITE)",
    )
    export.add_argument(
        "--require-tag",
        action="append",
        metavar="TAG",
        help="a tag the smoke suite must keep covering; recorded in the report (repeatable)",
    )
    export.add_argument(
        "--evaluation",
        action="append",
        metavar="ID",
        help="an evaluation the selection came from; recorded in the report (repeatable)",
    )

    recheck = actions.add_parser(
        "recheck",
        parents=[output],
        help="check a report against the suite as it is now; exit 3 when stale",
    )
    recheck.add_argument("report", type=Path, metavar="REPORT", help="the report file")
    recheck.add_argument("suite", type=Path, metavar="SUITE", help="the suite file as it is now")
    recheck.add_argument(
        "--comparisons",
        type=Path,
        metavar="FILE",
        help="new history: a JSON or YAML list of comparisons, each {id, reference, candidate} "
        "with per-case outcomes (passed, failed, ...)",
    )
    recheck.add_argument(
        "--require-tag",
        action="append",
        metavar="TAG",
        help="check against these required tags instead of the report's (repeatable)",
    )


def optimize(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    """Dispatch ``nimbus optimize``: export or recheck."""
    try:
        if args.optimize_command == "export":
            return cli_optimize_export(args, settings, out, err)
        return cli_optimize_recheck(args, settings, out, err)
    except _Usage as exc:
        err.write(f"nimbus: {exc}\n")
        return EXIT_USAGE
    except OptimizeExportError as exc:
        err.write(f"nimbus: {exc.code}: {exc.message}\n")
        return EXIT_USAGE
    except AppError as exc:
        err.write(f"nimbus: {exc.message}\n")
        return EXIT_USAGE


# --------------------------------------------------------------------------- #
# Reading inputs
# --------------------------------------------------------------------------- #


def _read_document(path: Path, role: str) -> Any:
    """A YAML or JSON file's parsed contents (JSON is YAML), or a usage error."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise _Usage(f"{role} {path}: {exc.strerror}") from None
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError:
        raise _Usage(f"{role} {path}: not valid YAML or JSON") from None


def _stored_source(path: Path) -> dict[str, Any]:
    """The suite file as the stored suite it means, with its request-level keys kept as written.

    Validated by the same loader ``eval --suite`` uses, so a file that is refused here
    is one the evaluation would refuse too.
    """
    spec = _read_document(path, "SUITE")
    if not isinstance(spec, dict):
        raise _Usage(f"SUITE {path}: expected a mapping at the top level (name, run_config, cases)")
    try:
        source = stored_suite(dict(spec))
    except SuiteEditError as exc:
        raise _Usage(f"SUITE {path}: {exc}") from None
    for key in _REQUEST_KEYS:
        if key in spec:
            source[key] = spec[key]
    return source


def _read_comparisons(path: Path | None) -> list[dict[str, Any]]:
    if path is None:
        return []
    document = _read_document(path, "--comparisons")
    if isinstance(document, dict) and "comparisons" in document:
        document = document["comparisons"]
    if not isinstance(document, list):
        raise _Usage(f"--comparisons {path}: expected a list of comparisons")
    return document


# --------------------------------------------------------------------------- #
# Export
# --------------------------------------------------------------------------- #


def _names_prompt_files(node: Any) -> bool:
    """Whether a suite file refers to prompt files, which are relative to the file."""
    if isinstance(node, dict):
        return "system_prompt_file" in node or any(_names_prompt_files(v) for v in node.values())
    if isinstance(node, list):
        return any(_names_prompt_files(item) for item in node)
    return False


def _render(suite: dict[str, Any], path: Path) -> str:
    """The suite as text for ``path``: JSON for a ``.json`` name, else YAML."""
    if path.suffix.lower() == ".json":
        return json.dumps(suite, indent=2, ensure_ascii=False) + "\n"
    return yaml.safe_dump(suite, sort_keys=False, allow_unicode=True, default_flow_style=False)


def _write_new(path: Path, text: str) -> None:
    """Create ``path`` with ``text``; never replace a file that is already there."""
    try:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(text)
    except FileExistsError:
        raise _Usage(
            f"{path} already exists; nothing is overwritten. Choose another path"
        ) from None


def cli_optimize_export(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO
) -> int:
    """Write the smoke suite and its report for ``args.cases`` of ``args.suite``."""
    source_path: Path = args.suite
    source = _stored_source(source_path)
    result = optimize_export.export_smoke_suite(
        source,
        args.cases or [],
        constraints={"required_tags": list(args.require_tag or [])},
        source_evaluation_ids=args.evaluation or [],
    )
    smoke, report = result["suite"], result["report"]

    directory = source_path.parent
    stem = source_path.stem
    out_path = args.out or directory / f"{stem}{optimize_export.SMOKE_SUFFIX}.yaml"
    report_path = args.report or directory / f"{stem}{optimize_export.SMOKE_SUFFIX}.report.json"
    _check_targets(source_path, out_path, report_path)
    if out_path.parent.resolve() != directory.resolve() and _names_prompt_files(source):
        raise _Usage(
            "the suite's arms read prompt files beside it; write the smoke suite into "
            f"{directory} (the default) so those paths still resolve"
        )

    text = _render(smoke, out_path)
    _check_round_trip(text, out_path, smoke)
    report_text = json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n"
    _write_new(out_path, text)
    _write_new(report_path, report_text)

    summary = {
        "suite": str(out_path),
        "report": str(report_path),
        "selected_case_ids": report["selected_case_ids"],
        "covered_tags": report["covered_tags"],
        "source": report["source"]["name"],
    }
    if args.json:
        out.write(render.dumps(summary) + "\n")
    count = len(report["selected_case_ids"])
    total = len(source["cases"])
    err.write(f"| smoke suite: {count} of {total} cases -> {out_path}\n")
    err.write(f"| report -> {report_path}\n")
    return EXIT_OK


def _check_targets(source: Path, out_path: Path, report_path: Path) -> None:
    """Refuse outputs that would overwrite the source, each other, or an existing file."""
    for path in (out_path, report_path):
        if path.resolve() == source.resolve():
            raise _Usage(f"{path} is the suite itself; nothing is overwritten")
    if out_path.resolve() == report_path.resolve():
        raise _Usage("the smoke suite and its report need different paths")
    for path in (out_path, report_path):
        if not path.parent.is_dir():
            raise _Usage(f"{path.parent} is not a directory")
        if path.exists() or path.is_symlink():
            raise _Usage(f"{path} already exists; nothing is overwritten. Choose another path")


def _check_round_trip(text: str, path: Path, smoke: dict[str, Any]) -> None:
    """The text must load through the suite loader and read back as the suite it was made from."""
    try:
        validate_suite_text(text)
    except SuiteEditError as exc:
        raise _Usage(f"the smoke suite would not load, so nothing was written: {exc}") from None
    if yaml.safe_load(text) != json.loads(json.dumps(smoke, default=str)):
        raise _Usage(f"{path}: the smoke suite does not read back as written; nothing was written")


# --------------------------------------------------------------------------- #
# Recheck
# --------------------------------------------------------------------------- #


def cli_optimize_recheck(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO
) -> int:
    """Check ``args.report`` against ``args.suite`` and any ``--comparisons``."""
    report = _read_document(args.report, "REPORT")
    current = _stored_source(args.suite)
    result = optimize_export.recheck_optimization_report(
        report,
        current,
        new_comparisons=_read_comparisons(args.comparisons),
        required_tags=args.require_tag or None,
    )
    if args.json:
        out.write(render.dumps(result) + "\n")
    else:
        out.write(_human(result))
    if result["stale"]:
        err.write("| report is stale: re-export the smoke suite from the current suite\n")
        return EXIT_GATE_FAILED
    err.write("| report still holds\n")
    return EXIT_OK


_LABELS = {
    "changed_cases": "changed cases",
    "missing_cases": "missing cases",
    "lost_tag_coverage": "lost tag coverage",
    "newly_missed_regressions": "newly missed regressions",
    "missing_source_configuration": "missing source configuration",
}


def _human(result: dict[str, Any]) -> str:
    if not result["stale"]:
        return "fresh: nothing has drifted\n"
    lines = ["stale: refresh offered (re-export the smoke suite from the current suite)"]
    for reason in result["reasons"]:
        lines.append(
            f"  {_LABELS.get(reason['code'], reason['code'])}: {', '.join(reason['items'])}"
        )
    return "\n".join(lines) + "\n"
