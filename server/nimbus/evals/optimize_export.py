"""Runnable smoke-suite export and drift recheck for suite optimization (#120).

Pure and JSON-able: nothing here reads the network or mutates its inputs. The CLI
wrappers at the bottom only add file I/O.
"""

import copy
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path

REPORT_VERSION = 1
REPORT_KIND = "nimbus-optimization-report"

_SECRET_KEY = re.compile(
    r"api[_-]?key|authorization|password|passwd|secret|(^|[_-])token$", re.I
)
_SECRET_TEXT = re.compile(r"(?i)(api[_-]?key|authorization|password|secret|token)\s*[:=]\s*\S+")


class OptimizeExportError(ValueError):
    """A refusal. ``code`` is one of the stable codes in the module docs."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _redact(value):
    if isinstance(value, dict):
        return {
            k: ("[redacted]" if _SECRET_KEY.search(str(k)) else _redact(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact(v) for v in value]
    if isinstance(value, str):
        value = _SECRET_TEXT.sub(r"\1=[redacted]", value)
        return re.sub(r"(?i)bearer\s+\S+", "Bearer [redacted]", value)
    return value


def _fingerprint(value):
    blob = json.dumps(value, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def _tags(case):
    tags = set(case.get("tags") or [])
    if case.get("category"):
        tags.add(case["category"])
    return tags


def _validate_suite(suite):
    if not isinstance(suite, dict):
        raise OptimizeExportError("malformed_suite", "suite must be a mapping")
    cases = suite.get("cases")
    if not isinstance(cases, list):
        raise OptimizeExportError("malformed_suite", "suite.cases must be a list")
    seen = set()
    for case in cases:
        if not isinstance(case, dict) or not isinstance(case.get("id"), str) or not case["id"]:
            raise OptimizeExportError("malformed_suite", "every case needs a string id")
        if case["id"] in seen:
            raise OptimizeExportError("malformed_suite", f"duplicate case id {case['id']}")
        seen.add(case["id"])
    return cases


def export_smoke_suite(
    source_suite,
    selected_ids,
    *,
    constraints=None,
    created_at=None,
    source_evaluation_ids=None,
):
    """Return ``{suite, report}``; the source suite is never modified."""
    cases = _validate_suite(source_suite)
    if isinstance(selected_ids, str) or selected_ids is None:
        raise OptimizeExportError("empty_selection", "no cases selected")
    wanted = list(dict.fromkeys(selected_ids))
    if not wanted:
        raise OptimizeExportError("empty_selection", "no cases selected")
    known = {c["id"] for c in cases}
    unknown = [i for i in wanted if i not in known]
    if unknown:
        raise OptimizeExportError("unknown_case", f"unknown case ids: {', '.join(map(str, unknown))}")

    source = copy.deepcopy(source_suite)
    picked = [c for c in source["cases"] if c["id"] in set(wanted)]
    suite = _redact({**source, "cases": picked})
    name = source.get("name")
    suite["name"] = f"{name}-smoke" if isinstance(name, str) and name else "suite-smoke"

    covered = sorted(set().union(*[_tags(c) for c in picked]))
    report = {
        "version": REPORT_VERSION,
        "kind": REPORT_KIND,
        "created_at": created_at or datetime.now(UTC).isoformat(),
        "source": {
            "name": source.get("name"),
            "fingerprint": _fingerprint(source),
            "case_fingerprints": {c["id"]: _fingerprint(c) for c in picked},
        },
        "selected_case_ids": [c["id"] for c in picked],
        "covered_tags": covered,
        "constraints": _redact(copy.deepcopy(constraints)) if constraints else {},
        "source_evaluation_ids": list(source_evaluation_ids or []),
    }
    return {"suite": suite, "report": report}


def _check_report(report):
    if not isinstance(report, dict) or report.get("kind") != REPORT_KIND:
        raise OptimizeExportError("malformed_report", "not a Nimbus optimization report")
    if report.get("version") != REPORT_VERSION:
        raise OptimizeExportError(
            "unsupported_report_version", f"report version {report.get('version')!r} is not supported"
        )
    ids = report.get("selected_case_ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise OptimizeExportError("malformed_report", "selected_case_ids must be a list of strings")
    source = report.get("source", {})
    if not isinstance(source, dict):
        raise OptimizeExportError("malformed_report", "source must be a mapping")
    if not isinstance(source.get("case_fingerprints", {}), dict):
        raise OptimizeExportError("malformed_report", "source.case_fingerprints must be a mapping")
    if not isinstance(report.get("constraints") or {}, dict):
        raise OptimizeExportError("malformed_report", "constraints must be a mapping")


def _catches(comp, case_id):
    return (comp.get("reference") or {}).get(case_id) == "passed" and (
        comp.get("candidate") or {}
    ).get(case_id) == "failed"


def recheck_optimization_report(report, current_suite, *, new_comparisons=(), required_tags=None):
    """Compare a report with the suite as it is now and say whether it is stale."""
    _check_report(report)
    cases = _validate_suite(current_suite)
    by_id = {c["id"]: c for c in cases}
    source = report.get("source") or {}
    fingerprints = source.get("case_fingerprints") or {}
    selected = list(report["selected_case_ids"])
    present = [i for i in selected if i in by_id]

    missing = [i for i in selected if i not in by_id]
    changed = [i for i in present if fingerprints.get(i) != _fingerprint(by_id[i])]

    if required_tags is None:
        required_tags = (report.get("constraints") or {}).get("required_tags") or []
    required = list(dict.fromkeys(required_tags))
    covered = set().union(*[_tags(by_id[i]) for i in present]) if present else set()
    lost = [t for t in required if t not in covered]

    missed = []
    for index, comp in enumerate(new_comparisons or ()):
        if not isinstance(comp, dict):
            continue
        reference, candidate = comp.get("reference") or {}, comp.get("candidate") or {}
        regressed = [
            i for i in reference if reference.get(i) == "passed" and candidate.get(i) == "failed"
        ]
        if regressed and not any(_catches(comp, i) for i in present):
            missed.append(comp.get("id", index))

    no_config = []
    if not source.get("name"):
        no_config.append("source.name")
    if not source.get("fingerprint"):
        no_config.append("source.fingerprint")

    drift = {
        "changed_cases": changed,
        "missing_cases": missing,
        "lost_tag_coverage": lost,
        "newly_missed_regressions": missed,
        "missing_source_configuration": no_config,
    }
    reasons = [
        {"code": key, "items": items, "message": f"{key.replace('_', ' ')}: {', '.join(map(str, items))}"}
        for key, items in drift.items()
        if items
    ]
    stale = bool(reasons)
    return {
        "stale": stale,
        "refresh_offered": stale,
        "reasons": reasons,
        "drift": drift,
        "selected_case_ids": selected,
        "source_changed": bool(source.get("fingerprint"))
        and source.get("fingerprint") != _fingerprint(current_suite),
    }


# --------------------------------------------------------------------------- #
# CLI: `nimbus optimize export` / `nimbus optimize recheck`
# --------------------------------------------------------------------------- #


def _load(path):
    import yaml

    text = Path(path).read_text(encoding="utf-8")
    return yaml.safe_load(text)


def _emit(out, args, payload, text):
    out.write((json.dumps(payload, indent=2, default=str) if getattr(args, "json", False) else text) + "\n")


def cli_optimize_export(args, settings, out, err):
    try:
        suite_path, out_path, report_path = Path(args.suite), Path(args.out), Path(args.report)
        for target in (out_path, report_path):
            if target.resolve() == suite_path.resolve():
                err.write("nimbus: refusing to overwrite the source suite\n")
                return 2
            if target.exists() and not getattr(args, "force", False):
                err.write(f"nimbus: {target} exists; pass --force to replace it\n")
                return 2
        if out_path.resolve() == report_path.resolve():
            err.write("nimbus: --out and --report must be different files\n")
            return 2
        constraints = {}
        if getattr(args, "required_tag", None):
            constraints["required_tags"] = list(args.required_tag)
        result = export_smoke_suite(
            _load(suite_path),
            args.case,
            constraints=constraints or None,
            source_evaluation_ids=getattr(args, "evaluation", None),
        )
    except OSError as exc:
        err.write(f"nimbus: {exc.strerror}: {exc.filename}\n")
        return 2
    except OptimizeExportError as exc:
        err.write(f"nimbus: {exc.code}: {exc}\n")
        return 2
    out_path.write_text(json.dumps(result["suite"], indent=2), encoding="utf-8")
    report_path.write_text(json.dumps(result["report"], indent=2), encoding="utf-8")
    _emit(
        out, args, {"suite": str(out_path), "report": str(report_path), **result},
        f"wrote {out_path} ({len(result['suite']['cases'])} cases) and {report_path}",
    )
    return 0


def cli_optimize_recheck(args, settings, out, err):
    try:
        comparisons = _load(args.history) if getattr(args, "history", None) else []
        result = recheck_optimization_report(
            _load(args.report),
            _load(args.suite),
            new_comparisons=comparisons or [],
            required_tags=args.required_tag or None,
        )
    except OSError as exc:
        err.write(f"nimbus: {exc.strerror}: {exc.filename}\n")
        return 2
    except OptimizeExportError as exc:
        err.write(f"nimbus: {exc.code}: {exc}\n")
        return 2
    if result["stale"]:
        lines = ["stale: " + "; ".join(r["message"] for r in result["reasons"]),
                 "refresh the selection: nimbus optimize export"]
    else:
        lines = ["up to date"]
    _emit(out, args, result, "\n".join(lines))
    return 1 if result["stale"] else 0


def optimize(args, settings, out, err):
    handler = cli_optimize_export if args.optimize_command == "export" else cli_optimize_recheck
    return handler(args, settings, out, err)
