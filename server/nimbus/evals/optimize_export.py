"""Export a runnable smoke suite and check it for drift (#120).

Pure and JSON-able: nothing here reads history or calls a model, and the source
suite is never mutated. ``export_smoke_suite`` returns ``{suite, report}``: the
suite is the source filtered to the selected cases (in suite order, renamed with
a ``-smoke`` suffix) and loads like any other suite; the report is a separate,
versioned record of where it came from. ``recheck_optimization_report`` compares
a report with the current source suite and any new comparison history.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from nimbus.evals.compare import suite_fingerprint

REPORT_VERSION = 1
REPORT_KIND = "nimbus-optimization-report"

_SECRET_KEY = re.compile(
    r"(?:.*[_-])?(?:api[_-]?key|authorization|password|secret|(?:access[_-]?|auth[_-]?)?token)",
    re.IGNORECASE,
)
_BEARER = re.compile(r"(?i)bearer\s+[^\s\"']+")


class OptimizeExportError(ValueError):
    """A refusal; ``code`` says why."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: "[redacted]"
            if isinstance(key, str) and _SECRET_KEY.fullmatch(key)
            else _redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        return _BEARER.sub("Bearer [redacted]", value)
    return value


def _digest(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _case_fingerprint(case: dict[str, Any]) -> str:
    """What a case asks and checks; its ``category`` label does not count."""
    return _digest({k: v for k, v in case.items() if k != "category"})


def _tags(case: dict[str, Any]) -> set[str]:
    tags = case.get("tags")
    if isinstance(tags, list) and tags:
        return {t for t in tags if isinstance(t, str)}
    category = case.get("category")
    return {category} if isinstance(category, str) and category else set()


def _check_suite(suite: Any) -> list[dict[str, Any]]:
    if not isinstance(suite, dict):
        raise OptimizeExportError("malformed_suite", "suite must be a mapping")
    cases = suite.get("cases")
    if not isinstance(cases, list) or not cases:
        raise OptimizeExportError("malformed_suite", "suite needs a non-empty cases list")
    seen: set[str] = set()
    for case in cases:
        cid = case.get("id") if isinstance(case, dict) else None
        if not isinstance(cid, str) or not cid:
            raise OptimizeExportError("malformed_suite", "every case needs a string id")
        if cid in seen:
            raise OptimizeExportError("malformed_suite", f"duplicate case id {cid}")
        seen.add(cid)
    return cases


def export_smoke_suite(
    source_suite: dict[str, Any],
    selected_ids: Any,
    *,
    constraints: dict[str, Any] | None = None,
    created_at: str | None = None,
    source_evaluation_ids: Any = None,
) -> dict[str, Any]:
    cases = _check_suite(source_suite)
    if isinstance(selected_ids, str) or selected_ids is None:
        raise OptimizeExportError("empty_selection", "select at least one case")
    wanted = list(dict.fromkeys(selected_ids))
    if not wanted:
        raise OptimizeExportError("empty_selection", "select at least one case")
    known = {case["id"] for case in cases}
    unknown = [cid for cid in wanted if cid not in known]
    if unknown:
        raise OptimizeExportError(
            "unknown_case", f"unknown case id: {', '.join(map(str, unknown))}"
        )
    chosen = [case for case in cases if case["id"] in set(wanted)]

    suite = copy.deepcopy(source_suite)
    suite["cases"] = copy.deepcopy(chosen)
    suite["name"] = f"{source_suite.get('name') or 'suite'}-smoke"
    suite = _redact(suite)

    covered = sorted(set().union(*[_tags(case) for case in chosen]))
    report = {
        "version": REPORT_VERSION,
        "kind": REPORT_KIND,
        "created_at": created_at or datetime.now(UTC).isoformat(),
        "source": {
            "name": source_suite.get("name"),
            "fingerprint": suite_fingerprint(source_suite),
            "case_fingerprints": {case["id"]: _case_fingerprint(case) for case in cases},
        },
        "selected_case_ids": [case["id"] for case in chosen],
        "covered_tags": covered,
        "constraints": _redact(copy.deepcopy(constraints or {})),
        "source_evaluation_ids": list(source_evaluation_ids or []),
    }
    return {"suite": suite, "report": report}


def _check_report(report: Any) -> None:
    if not isinstance(report, dict) or report.get("kind") != REPORT_KIND:
        raise OptimizeExportError("malformed_report", "not a nimbus optimization report")
    version = report.get("version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise OptimizeExportError("malformed_report", "report has no integer version")
    if version != REPORT_VERSION:
        raise OptimizeExportError(
            "unsupported_report_version", f"report version {version} is not supported"
        )
    ids = report.get("selected_case_ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise OptimizeExportError("malformed_report", "selected_case_ids must be a list of ids")
    if not isinstance(report.get("source"), dict):
        raise OptimizeExportError("malformed_report", "report has no source")


def _catches(comparison: dict[str, Any], cid: str) -> bool:
    reference = comparison.get("reference") or {}
    candidate = comparison.get("candidate") or {}
    return reference.get(cid) == "passed" and candidate.get(cid) == "failed"


def recheck_optimization_report(
    report: dict[str, Any],
    current_suite: dict[str, Any],
    *,
    new_comparisons: Any = (),
    required_tags: Any = None,
) -> dict[str, Any]:
    _check_report(report)
    cases = _check_suite(current_suite)
    by_id = {case["id"]: case for case in cases}
    selected = list(report["selected_case_ids"])
    source = report["source"]
    fingerprints = source.get("case_fingerprints")
    fingerprints = fingerprints if isinstance(fingerprints, dict) else {}

    missing = [cid for cid in selected if cid not in by_id]
    present = [cid for cid in selected if cid in by_id]
    changed = [
        cid
        for cid in present
        if fingerprints.get(cid) is None or fingerprints[cid] != _case_fingerprint(by_id[cid])
    ]

    if required_tags is None:
        required_tags = (report.get("constraints") or {}).get("required_tags") or []
    covered = set().union(*[_tags(by_id[cid]) for cid in present]) if present else set()
    lost = [tag for tag in dict.fromkeys(required_tags) if tag not in covered]

    missed: list[Any] = []
    for index, comparison in enumerate(new_comparisons or ()):
        if not isinstance(comparison, dict):
            continue
        ids = set(comparison.get("reference") or {}) | set(comparison.get("candidate") or {})
        regressions = [cid for cid in ids if _catches(comparison, cid)]
        if regressions and not any(_catches(comparison, cid) for cid in present):
            missed.append(comparison.get("id", index))

    no_config = [field for field in ("name", "fingerprint") if not source.get(field)]

    drift = {
        "changed_cases": changed,
        "missing_cases": missing,
        "lost_tag_coverage": lost,
        "newly_missed_regressions": missed,
        "missing_source_configuration": no_config,
    }
    messages = {
        "changed_cases": "selected cases changed since the report",
        "missing_cases": "selected cases are gone from the suite",
        "lost_tag_coverage": "required tags are no longer covered",
        "newly_missed_regressions": "new regressions are caught by no selected case",
        "missing_source_configuration": "the report does not name its source suite",
    }
    reasons = [{"code": k, "message": messages[k]} for k, v in drift.items() if v]
    stale = bool(reasons)
    return {
        "stale": stale,
        "refresh_offered": stale,
        "reasons": reasons,
        "drift": drift,
        "selected_case_ids": selected,
    }


# --------------------------------------------------------------------------- #
# CLI: `nimbus optimize export` / `nimbus optimize recheck`


def _load(path: Path) -> Any:
    import yaml

    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise OptimizeExportError("malformed_suite", f"{path}: cannot read ({exc})") from None


def _write_new(path: Path, data: Any) -> None:
    """Write JSON; never replace an existing file (so never the original suite)."""
    try:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2) + "\n")
    except FileExistsError:
        raise OptimizeExportError("exists", f"{path} already exists; not overwriting") from None


def add_parser(subparsers: Any, output: argparse.ArgumentParser) -> None:
    optimize = subparsers.add_parser(
        "optimize", parents=[output], help="export a smoke suite and check it for drift"
    )
    actions = optimize.add_subparsers(dest="optimize_command", metavar="ACTION", required=True)
    export = actions.add_parser("export", parents=[output], help="write a smoke suite and report")
    export.add_argument("--suite", type=Path, required=True, metavar="FILE")
    export.add_argument("--case", dest="cases", action="append", default=[], metavar="ID")
    export.add_argument("--out", type=Path, required=True, metavar="FILE", help="smoke suite")
    export.add_argument("--report", type=Path, required=True, metavar="FILE")
    export.add_argument("--required-tag", dest="required_tags", action="append", default=[])
    export.add_argument("--evaluation", dest="evaluations", action="append", default=[])
    recheck = actions.add_parser("recheck", parents=[output], help="check a report for drift")
    recheck.add_argument("--report", type=Path, required=True, metavar="FILE")
    recheck.add_argument("--suite", type=Path, required=True, metavar="FILE")
    recheck.add_argument("--comparisons", type=Path, metavar="FILE", help="JSON list")
    recheck.add_argument("--required-tag", dest="required_tags", action="append", default=None)


def cli_optimize_export(args: argparse.Namespace, settings: Any, out: TextIO, err: TextIO) -> int:
    try:
        source = _load(args.suite)
        result = export_smoke_suite(
            source,
            args.cases,
            constraints={"required_tags": list(args.required_tags)} if args.required_tags else None,
            source_evaluation_ids=args.evaluations,
        )
        _write_new(args.out, result["suite"])
        _write_new(args.report, result["report"])
    except OptimizeExportError as exc:
        err.write(f"nimbus: {exc.code}: {exc.message}\n")
        return 2
    out.write(json.dumps({"suite": str(args.out), "report": str(args.report)}) + "\n")
    return 0


def cli_optimize_recheck(args: argparse.Namespace, settings: Any, out: TextIO, err: TextIO) -> int:
    try:
        report = _load(args.report)
        suite = _load(args.suite)
        comparisons = _load(args.comparisons) if args.comparisons else []
        result = recheck_optimization_report(
            report, suite, new_comparisons=comparisons or [], required_tags=args.required_tags
        )
    except OptimizeExportError as exc:
        err.write(f"nimbus: {exc.code}: {exc.message}\n")
        return 2
    out.write(json.dumps(result, indent=2) + "\n")
    return 3 if result["stale"] else 0


def optimize(args: argparse.Namespace, settings: Any, out: TextIO, err: TextIO) -> int:
    handler = cli_optimize_export if args.optimize_command == "export" else cli_optimize_recheck
    return handler(args, settings, out, err)
