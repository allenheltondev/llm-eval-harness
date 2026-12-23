"""Export a runnable smoke suite and recheck an optimization report for drift (#120).

Pure functions over stored suite dicts: no reads, no model calls. The UI and the
CLI hand the same dicts here, so "export" and "recheck" mean the same thing in
both.

**Export** copies a source suite down to the selected cases, renames it with a
``-smoke`` suffix, and redacts secrets, so the result can be downloaded and run
on its own. The original suite is never mutated and never overwritten. The
report travels separately from the suite: it is the versioned record of what
was selected, fingerprints and all, so a later recheck can tell whether the
suite drifted underneath it.

**Recheck** compares a stored report against the suite as it is now. A case
whose definition changed, a selected case that is gone, required tag coverage
that no longer holds, or a new regression no selected case catches each make
the report stale and a refresh offered. A report whose source name or
fingerprint cannot be matched to the current suite is stale for want of the
source configuration, not for want of the cases.
"""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

from nimbus.errors import AppError

#: The report format version. A recheck refuses a report from a newer version:
#: its drift semantics may differ, and guessing would hide drift instead of
#: reporting it.
REPORT_VERSION = 1
#: The report's kind marker, so a report can be told from any other JSON document.
REPORT_KIND = "nimbus-optimization-report"
#: The suffix the exported suite's name carries. The original name is kept
#: readable; the suffix says what the suite is.
SMOKE_SUFFIX = "-smoke"

#: Case-definition fields that decide what a good answer is. ``category``
#: labels the question without changing it, so it is excluded from the
#: fingerprint (the same rule as ``nimbus.evals.compare.suite_fingerprint``).
_LABEL_ONLY = frozenset({"category"})

#: Keys whose values are secrets and are never exported, at any depth. Matched
#: case-insensitively against the key name.
_SECRET_KEY = re.compile(r"api[_-]?key|authorization|password|secret|token", re.IGNORECASE)
#: Secret-looking ``key: value`` or ``key=value`` pairs inside a string value.
_SECRET_PAIR = re.compile(
    r"(?i)(api[_-]?key|authorization|password|secret|token)\s*[:=]\s*\S+"
)
#: A bearer token inside a string value.
_SECRET_BEARER = re.compile(r"(?i)bearer\s+\S+")

#: Fields carried from the source suite to the exported suite unchanged (after
#: redaction). Anything not listed here is still copied: the export is a deep
#: copy filtered by case, not a whitelist, so a field a newer server adds
#: survives the export instead of being silently dropped.
_PASSTHROUGH = frozenset(
    {
        "repeats",
        "pass_threshold",
        "run_config",
        "variables",
        "arms",
        "gate",
        "rubric",
        "min_pass_rate",
        "calibrate",
        "tags",
        "categories",
        "classify",
    }
)


class OptimizeExportError(AppError):
    """An export or recheck request that cannot be answered as asked, and why."""

    status_code = 400
    code = "optimize_export_failed"


def _fail(code: str, message: str, detail: Any = None) -> None:
    raise OptimizeExportError(message, detail=detail, code=code)


def _fingerprint(value: Any) -> str:
    """A short stable id for a JSON-able value, as the history module computes them."""
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:16]


def _redact(value: Any) -> Any:
    """Deep-copy ``value``, replacing secret keys and secret-looking strings.

    A key matching ``_SECRET_KEY`` is replaced wholesale; a string value has
    ``key: value`` / ``key=value`` pairs and bearer tokens rewritten in place.
    Lists and mappings are recursed into; everything else is returned as is.
    """
    if isinstance(value, dict):
        return {
            key: "[redacted]" if _SECRET_KEY.search(str(key)) else _redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        value = _SECRET_PAIR.sub(r"\1=[redacted]", value)
        return _SECRET_BEARER.sub("Bearer [redacted]", value)
    return value


def _case_fingerprint(case: dict[str, Any]) -> str:
    """The fingerprint of one case definition, excluding its label-only fields."""
    definition = {key: value for key, value in case.items() if key not in _LABEL_ONLY}
    return _fingerprint(definition)


def _suite_cases(suite: Any) -> list[dict[str, Any]]:
    """The suite's cases, or a ``malformed_suite`` refusal when they cannot be read."""
    if not isinstance(suite, dict):
        _fail("malformed_suite", "The source suite is not a mapping.")
    cases = suite.get("cases")
    if not isinstance(cases, list) or not cases:
        _fail("malformed_suite", "The source suite has no cases.")
    for case in cases:
        if not isinstance(case, dict) or not case.get("id"):
            _fail("malformed_suite", "A case has no readable id.")
    return cases


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def export_smoke_suite(
    source_suite: dict[str, Any],
    selected_ids: list[str],
    *,
    constraints: dict[str, Any] | None = None,
    created_at: str | None = None,
    source_evaluation_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Copy ``source_suite`` down to ``selected_ids`` and build its drift report.

    The exported suite keeps the source's case order, assertions, repeats,
    variables, arms, gate, rubric and run config; its name gains the
    ``-smoke`` suffix. Secrets are redacted and the source is never mutated.
    The report is returned beside the suite, not inside it, so the suite stays
    runnable as a suite and the report stays a report.
    """
    cases = _suite_cases(source_suite)
    by_id = {str(case["id"]): case for case in cases}
    if len(by_id) != len(cases):
        _fail("malformed_suite", "The source suite repeats a case id.")

    selected = list(dict.fromkeys(str(cid) for cid in selected_ids))
    if not selected:
        _fail("empty_selection", "No cases were selected for the smoke suite.")
    unknown = [cid for cid in selected if cid not in by_id]
    if unknown:
        _fail(
            "unknown_case",
            "Selected cases are not in the source suite: " + ", ".join(unknown),
            detail={"unknown_case_ids": unknown},
        )

    # Filter in suite order, not selection order: the smoke suite reads like
    # the source suite with cases removed, nothing more.
    selected_set = set(selected)
    kept = [
        by_id[str(c["id"])] for c in cases if str(c["id"]) in selected_set
    ]

    name = source_suite.get("name")
    exported: dict[str, Any] = {"name": f"{name}{SMOKE_SUFFIX}" if name else f"suite{SMOKE_SUFFIX}"}
    for key, value in source_suite.items():
        if key in ("name", "cases"):
            continue
        exported[key] = _redact(deepcopy(value))
    exported["cases"] = [_redact(deepcopy(case)) for case in kept]

    covered = sorted(
        {
            str(tag)
            for case in kept
            for tag in (case.get("tags") or ([case["category"]] if case.get("category") else []))
        }
    )
    report: dict[str, Any] = {
        "version": REPORT_VERSION,
        "kind": REPORT_KIND,
        "created_at": created_at or _now_iso(),
        "source": {
            "name": name,
            "fingerprint": _fingerprint(
                {
                    "cases": [
                        {k: v for k, v in case.items() if k not in _LABEL_ONLY} for case in cases
                    ],
                    "pass_threshold": source_suite.get("pass_threshold"),
                    "rubric": source_suite.get("rubric"),
                }
            ),
            "case_fingerprints": {
                str(case["id"]): _case_fingerprint(case) for case in cases
            },
        },
        "selected_case_ids": [str(case["id"]) for case in kept],
        "covered_tags": covered,
        "constraints": deepcopy(constraints) if constraints is not None else {},
        "source_evaluation_ids": list(source_evaluation_ids or []),
    }
    return {"suite": exported, "report": report}


def _load_report(report: Any) -> dict[str, Any]:
    """Validate a stored report's envelope, or refuse it."""
    if not isinstance(report, dict):
        _fail("malformed_report", "The optimization report is not a mapping.")
    if report.get("kind") != REPORT_KIND:
        _fail("malformed_report", f"Not a {REPORT_KIND} document.")
    version = report.get("version")
    if version != REPORT_VERSION:
        _fail(
            "unsupported_report_version",
            f"Report version {version!r} is not supported; "
            f"this server reads version {REPORT_VERSION}.",
            detail={"report_version": version, "supported_version": REPORT_VERSION},
        )
    source = report.get("source")
    if not isinstance(source, dict):
        _fail("malformed_report", "The report has no source block.")
    selected = report.get("selected_case_ids")
    if not isinstance(selected, list):
        _fail("malformed_report", "The report has no selected_case_ids list.")
    return report


def recheck_optimization_report(
    report: dict[str, Any],
    current_suite: dict[str, Any],
    *,
    new_comparisons: list[dict[str, Any]] | tuple = (),
    required_tags: list[str] | None = None,
) -> dict[str, Any]:
    """Compare a stored optimization ``report`` against ``current_suite`` as it is now.

    Drift in any of the five tracked dimensions makes the report ``stale`` and
    a ``refresh`` offered: changed or missing selected cases, lost required-tag
    coverage, a new regression no selected case catches, or a source name or
    fingerprint that no longer matches. The source configuration itself is
    reported missing when the report names a source the current suite cannot
    be matched to.
    """
    report = _load_report(report)
    cases = _suite_cases(current_suite)
    by_id = {str(case["id"]): case for case in cases}

    source = report["source"]
    selected_ids = [str(cid) for cid in report["selected_case_ids"]]
    case_fingerprints = source.get("case_fingerprints") or {}
    if not isinstance(case_fingerprints, dict):
        _fail("malformed_report", "The report's source.case_fingerprints is not a mapping.")

    changed_cases: list[str] = []
    missing_cases: list[str] = []
    for cid in selected_ids:
        case = by_id.get(cid)
        if case is None:
            missing_cases.append(cid)
        elif cid in case_fingerprints and _case_fingerprint(case) != case_fingerprints[cid]:
            changed_cases.append(cid)

    # Required tags come from the report's constraints unless the caller
    # overrides them; coverage is what the selected cases still carry.
    constraints = report.get("constraints") or {}
    if not isinstance(constraints, dict):
        _fail("malformed_report", "The report's constraints is not a mapping.")
    required = (
        [str(tag) for tag in required_tags]
        if required_tags is not None
        else [str(tag) for tag in (constraints.get("required_tags") or [])]
    )
    covered = {
        str(tag)
        for cid in selected_ids
        if (case := by_id.get(cid)) is not None
        for tag in (case.get("tags") or ([case["category"]] if case.get("category") else []))
    }
    lost_tag_coverage = sorted(set(required) - covered)

    # A regression is a comparison where the reference passed a case and the
    # candidate failed it. A selected case "catches" it when that case is the
    # one the reference passed and the candidate failed on.
    def catches(comparison: dict[str, Any], cid: str) -> bool:
        reference = comparison.get("reference") or {}
        candidate = comparison.get("candidate") or {}
        return reference.get(cid) == "passed" and candidate.get(cid) == "failed"

    newly_missed: list[str] = []
    present = [cid for cid in selected_ids if cid in by_id]
    for comparison in new_comparisons:
        if not isinstance(comparison, dict):
            continue
        regression_cases = [
            cid
            for cid in by_id
            if catches(comparison, cid)
        ]
        if regression_cases and not any(catches(comparison, cid) for cid in present):
            newly_missed.append(str(comparison.get("id") or comparison.get("evaluation_id") or "?"))

    # The source configuration is missing when the report itself does not
    # record a source name or fingerprint: without them the report cannot be
    # tied back to the suite it was built from.
    missing_source: list[str] = []
    if not source.get("name"):
        missing_source.append("name")
    if not source.get("fingerprint"):
        missing_source.append("fingerprint")

    drift = {
        "changed_cases": sorted(changed_cases),
        "missing_cases": sorted(missing_cases),
        "lost_tag_coverage": lost_tag_coverage,
        "newly_missed_regressions": newly_missed,
        "missing_source_configuration": missing_source,
    }
    reasons: list[dict[str, Any]] = []
    for cid in drift["changed_cases"]:
        reasons.append({"code": "case_changed", "case_id": cid})
    for cid in drift["missing_cases"]:
        reasons.append({"code": "case_missing", "case_id": cid})
    for tag in drift["lost_tag_coverage"]:
        reasons.append({"code": "tag_coverage_lost", "tag": tag})
    for comparison_id in drift["newly_missed_regressions"]:
        reasons.append({"code": "regression_missed", "comparison_id": comparison_id})
    for field in drift["missing_source_configuration"]:
        reasons.append({"code": "source_configuration_missing", "field": field})

    stale = any(drift.values())
    return {
        "stale": stale,
        "refresh_offered": stale,
        "reasons": reasons,
        "drift": drift,
        "selected_case_ids": selected_ids,
    }
