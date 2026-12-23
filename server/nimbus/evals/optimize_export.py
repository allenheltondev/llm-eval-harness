"""Export a runnable smoke suite and recheck its report for drift (#120).

Pure and JSON-able: nothing here touches the network or the history store. The
suite is a filtered copy of the source in the stored suite shape, so Nimbus's
suite loader reads it back unchanged. The optimization report is a separate,
versioned document. The source suite is never mutated or overwritten.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re as _re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

import yaml

REPORT_VERSION = 1
REPORT_KIND = "nimbus-optimization-report"
SMOKE_SUFFIX = "-smoke"

# Keys that hold credentials. `max_tokens` and friends must survive, so "token"
# only matches as a whole word at the end of a key.
_SECRET_KEY = _re.compile(r"api[_-]?key|authorization|password|passwd|secret|(^|[_-])token$", _re.I)


class OptimizeExportError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: ("[redacted]" if _SECRET_KEY.search(str(k)) else _redact(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact(v) for v in value]
    return value


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:16]


def _case_tags(case: Mapping[str, Any]) -> set[str]:
    tags = {t for t in (case.get("tags") or []) if isinstance(t, str)}
    if isinstance(case.get("category"), str) and case["category"]:
        tags.add(case["category"])
    return tags


def _cases_of(suite: Any) -> list[Mapping[str, Any]]:
    if not isinstance(suite, Mapping):
        raise OptimizeExportError("malformed_suite", "suite must be an object")
    cases = suite.get("cases")
    if not isinstance(cases, list) or not cases:
        raise OptimizeExportError("malformed_suite", "suite.cases must be a non-empty list")
    seen: set[str] = set()
    for case in cases:
        cid = case.get("id") if isinstance(case, Mapping) else None
        if not isinstance(cid, str) or not cid:
            raise OptimizeExportError("malformed_suite", "every case needs a string id")
        if cid in seen:
            raise OptimizeExportError("malformed_suite", f"duplicate case id {cid}")
        seen.add(cid)
    return cases


def export_smoke_suite(
    source_suite: Mapping[str, Any],
    selected_ids: Sequence[str],
    *,
    constraints: Mapping[str, Any] | None = None,
    created_at: str | None = None,
    source_evaluation_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Return ``{suite, report}`` for the selected cases. Never mutates the input."""
    cases = _cases_of(source_suite)
    if isinstance(selected_ids, str) or not isinstance(selected_ids, (list, tuple, set, frozenset)):
        raise OptimizeExportError("empty_selection", "selected_ids must be a list of case ids")
    wanted = list(dict.fromkeys(selected_ids))
    if not wanted:
        raise OptimizeExportError("empty_selection", "select at least one case")
    known = {c["id"] for c in cases}
    unknown = [i for i in wanted if i not in known]
    if unknown:
        raise OptimizeExportError(
            "unknown_case", f"unknown case ids: {', '.join(map(str, unknown))}"
        )

    chosen = [c for c in cases if c["id"] in set(wanted)]
    source = copy.deepcopy(dict(source_suite))
    name = (
        source.get("name") if isinstance(source.get("name"), str) and source.get("name") else None
    )
    suite = _redact(source)
    suite["cases"] = [_redact(copy.deepcopy(dict(c))) for c in chosen]
    suite["name"] = (name or "suite") + SMOKE_SUFFIX

    covered: set[str] = set()
    for c in chosen:
        covered |= _case_tags(c)
    ids = [c["id"] for c in chosen]
    report = {
        "version": REPORT_VERSION,
        "kind": REPORT_KIND,
        "created_at": created_at or datetime.now(UTC).isoformat(),
        "source": {
            "name": name,
            "fingerprint": _fingerprint(source),
            "case_fingerprints": {c["id"]: _fingerprint(c) for c in chosen},
        },
        "selected_case_ids": ids,
        "covered_tags": sorted(covered),
        "constraints": _redact(copy.deepcopy(dict(constraints or {}))),
        "source_evaluation_ids": list(source_evaluation_ids or []),
    }
    return {"suite": suite, "report": report}


def _check_report(report: Any) -> None:
    if not isinstance(report, Mapping) or report.get("kind") != REPORT_KIND:
        raise OptimizeExportError("malformed_report", "not a nimbus optimization report")
    version = report.get("version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise OptimizeExportError("malformed_report", "report version is missing or not a number")
    if version != REPORT_VERSION:
        raise OptimizeExportError(
            "unsupported_report_version", f"unsupported report version {version}"
        )
    ids = report.get("selected_case_ids")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
        raise OptimizeExportError(
            "malformed_report", "selected_case_ids must be a non-empty list of ids"
        )
    if not isinstance(report.get("source"), Mapping):
        raise OptimizeExportError("malformed_report", "report source must be an object")
    if report.get("constraints") is not None and not isinstance(report["constraints"], Mapping):
        raise OptimizeExportError("malformed_report", "report constraints must be an object")


def _catches(comp: Mapping[str, Any], cid: str) -> bool:
    return (comp.get("reference") or {}).get(cid) == "passed" and (comp.get("candidate") or {}).get(
        cid
    ) == "failed"


def _has_regression(comp: Mapping[str, Any]) -> bool:
    ref, cand = comp.get("reference") or {}, comp.get("candidate") or {}
    return any(ref.get(c) == "passed" and cand.get(c) == "failed" for c in set(ref) | set(cand))


def recheck_optimization_report(
    report: Mapping[str, Any],
    current_suite: Mapping[str, Any],
    *,
    new_comparisons: Sequence[Mapping[str, Any]] = (),
    required_tags: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Compare a saved report with the suite as it is now."""
    _check_report(report)
    current = {c["id"]: c for c in _cases_of(current_suite)}
    selected = list(report["selected_case_ids"])
    source = report["source"]
    prints = source.get("case_fingerprints")
    prints = prints if isinstance(prints, Mapping) else {}

    present = [i for i in selected if i in current]
    missing = [i for i in selected if i not in current]
    changed = [i for i in present if prints.get(i) != _fingerprint(current[i])]

    if required_tags is None:
        required_tags = (report.get("constraints") or {}).get("required_tags") or []
    covered: set[str] = set()
    for i in present:
        covered |= _case_tags(current[i])
    lost = sorted(t for t in dict.fromkeys(required_tags) if t not in covered)

    missed: list[str] = []
    for n, comp in enumerate(new_comparisons or ()):
        if not isinstance(comp, Mapping) or not _has_regression(comp):
            continue
        if not any(_catches(comp, i) for i in present):
            missed.append(str(comp.get("id", f"comparison-{n}")))

    no_source = [k for k in ("name", "fingerprint") if not source.get(k)]
    drift = {
        "changed_cases": changed,
        "missing_cases": missing,
        "lost_tag_coverage": lost,
        "newly_missed_regressions": missed,
        "missing_source_configuration": no_source,
    }
    reasons = [f"{k}: {', '.join(v)}" for k, v in drift.items() if v]
    stale = bool(reasons)
    source_fp = source.get("fingerprint")
    return {
        "stale": stale,
        "refresh_offered": stale,
        "reasons": reasons,
        "drift": drift,
        "selected_case_ids": selected,
        "source_changed": bool(source_fp) and source_fp != _fingerprint(dict(current_suite)),
    }


# --- CLI: `nimbus optimize export` / `nimbus optimize recheck` -------------------

EXIT_STALE = 1
EXIT_USAGE = 2


def _load(path: str) -> Any:
    try:
        return yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise OptimizeExportError("unreadable_file", f"{path}: {exc.strerror}") from None
    except yaml.YAMLError:
        raise OptimizeExportError("malformed_suite", f"{path}: not valid YAML or JSON") from None


def _write_new(path: Path, data: Any, force: bool) -> None:
    if path.exists() and not force:
        raise OptimizeExportError("exists", f"{path} exists; pass --force to replace it")
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _ids(raw: Sequence[str] | None) -> list[str]:
    return [p.strip() for item in raw or [] for p in item.split(",") if p.strip()]


def cli_optimize_export(args: argparse.Namespace, settings: Any, out: TextIO, err: TextIO) -> int:
    try:
        source = _load(args.suite)
        constraints = {}
        if getattr(args, "required_tag", None):
            constraints["required_tags"] = _ids(args.required_tag)
        result = export_smoke_suite(
            source if isinstance(source, Mapping) else {},
            _ids(args.select),
            constraints=constraints,
            source_evaluation_ids=_ids(getattr(args, "evaluation", None)),
        )
        suite_path = Path(args.out)
        report_path = (
            Path(args.report)
            if args.report
            else suite_path.with_name(suite_path.stem + ".report.json")
        )
        originals = Path(args.suite).resolve()
        if (
            originals in (suite_path.resolve(), report_path.resolve())
            or suite_path.resolve() == report_path.resolve()
        ):
            raise OptimizeExportError("would_overwrite", "refusing to overwrite the source suite")
        force = bool(getattr(args, "force", False))
        _write_new(suite_path, result["suite"], force)
        _write_new(report_path, result["report"], force)
    except OptimizeExportError as exc:
        err.write(f"nimbus: {exc.code}: {exc}\n")
        return EXIT_USAGE
    summary = {
        "suite": str(suite_path),
        "report": str(report_path),
        "selected_case_ids": result["report"]["selected_case_ids"],
    }
    out.write(
        json.dumps(summary, indent=2) + "\n"
        if args.json
        else f"wrote {suite_path} and {report_path}\n"
    )
    return 0


def cli_optimize_recheck(args: argparse.Namespace, settings: Any, out: TextIO, err: TextIO) -> int:
    try:
        report = _load(args.report)
        suite = _load(args.suite)
        comps: list[Any] = []
        if getattr(args, "comparisons", None):
            loaded = _load(args.comparisons)
            if not isinstance(loaded, list):
                raise OptimizeExportError("malformed_report", "comparisons file must be a list")
            comps = loaded
        result = recheck_optimization_report(
            report,
            suite if isinstance(suite, Mapping) else {},
            new_comparisons=comps,
            required_tags=_ids(args.required_tag) if getattr(args, "required_tag", None) else None,
        )
    except OptimizeExportError as exc:
        err.write(f"nimbus: {exc.code}: {exc}\n")
        return EXIT_USAGE
    if args.json:
        out.write(json.dumps(result, indent=2) + "\n")
    elif result["stale"]:
        out.write(
            "stale: "
            + "; ".join(result["reasons"])
            + "\nRe-run `nimbus optimize export` to refresh.\n"
        )
    else:
        out.write("up to date\n")
    return EXIT_STALE if result["stale"] else 0


def optimize(args: argparse.Namespace, settings: Any, out: TextIO, err: TextIO) -> int:
    handler = cli_optimize_export if args.optimize_command == "export" else cli_optimize_recheck
    return handler(args, settings, out, err)
