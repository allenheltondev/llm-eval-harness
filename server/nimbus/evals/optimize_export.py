"""Export a runnable smoke suite and recheck an optimization report for drift (#120).

Pure functions over plain dicts: no reads, no model calls, no writes. The CLI
(``nimbus optimize export`` / ``nimbus optimize recheck``) and any API caller
hand their JSON in and get JSON out, so every door means the same thing.

Export
------
``export_smoke_suite`` takes a stored suite (the shape an evaluation stores:
``name``, ``cases``, ``repeats``, ``pass_threshold``, ``run_config``, plus any
file-level keys such as ``variables``, ``arms``, ``gate`` and ``rubric``) and a
set of selected case ids. It returns two separate documents:

* ``suite`` -- a copy of the source filtered to the selected cases, in the
  source's order, renamed with a ``-smoke`` suffix. Assertions, repeats,
  variables, arms, gate, rubric and run_config are preserved; secrets
  (``api_key``, ``Authorization``, ``password``, ``token`` and friends) are
  redacted everywhere. The source is never mutated and never overwritten:
  everything is a deep copy.
* ``report`` -- a separate, versioned record of what was exported: the source
  suite's name and fingerprints, the selected case ids, the tags those cases
  cover, the constraints that produced the selection, and the evaluation ids
  the selection was based on. It is what ``recheck_optimization_report``
  reads later.

Recheck
-------
``recheck_optimization_report`` takes a report from an earlier export and the
suite as it exists now. It reports drift in five directions:

* ``changed_cases`` -- a selected case's definition fingerprint differs;
* ``missing_cases`` -- a selected case is gone from the current suite;
* ``lost_tag_coverage`` -- a required tag (from the report's constraints,
  unless overridden) is no longer covered by the selected cases;
* ``newly_missed_regressions`` -- a new-history comparison shows a regression
  (reference passed, candidate failed) on a case no present selected case
  catches;
* ``missing_source_configuration`` -- the report carries no source name or
  fingerprint to compare against.

Any drift makes the report ``stale`` and a refresh is offered. A report with
no drift is current.
"""

from __future__ import annotations

import hashlib
import json
import re as _re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

#: The report format version written now. A report with any other version is
#: refused rather than guessed at.
REPORT_VERSION = 1
REPORT_KIND = "nimbus-optimization-report"

#: Case-definition fields that decide what a good answer is. ``category``
#: labels the question without changing it, so it is excluded from a
#: fingerprint -- the same rule as ``nimbus.evals.compare.suite_fingerprint``.
_LABEL_ONLY = frozenset({"category"})

#: Dict keys whose names mark a secret; their values are never exported.
_SECRET_KEY = _re.compile(r"api[_-]?key|authorization|password|secret|token", _re.I)
#: String values that carry a secret inline.
_SECRET_VALUE = _re.compile(
    r"(?i)(api[_-]?key|authorization|password|secret|token)\s*[:=]\s*\S+"
)
_SECRET_BEARER = _re.compile(r"(?i)bearer\s+\S+")


class OptimizeExportError(ValueError):
    """An export or recheck request that cannot be answered as asked.

    ``code`` is one of ``malformed_suite``, ``unknown_case``, ``empty_selection``
    (export) or ``malformed_report``, ``unsupported_report_version`` (recheck).
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- #
# Redaction
# --------------------------------------------------------------------------- #


def _redact(value: Any) -> Any:
    """A deep copy of ``value`` with every secret replaced by ``[redacted]``.

    A dict key whose name looks like a secret has its whole value replaced. A
    string that names a secret and a value inline (``api_key: abc``) or a
    bearer token is rewritten in place. Anything else is copied as-is, so the
    caller's object is never mutated.
    """
    if isinstance(value, Mapping):
        return {
            key: "[redacted]" if _SECRET_KEY.search(str(key)) else _redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        value = _SECRET_VALUE.sub(r"\1=[redacted]", value)
        return _SECRET_BEARER.sub("Bearer [redacted]", value)
    return value


# --------------------------------------------------------------------------- #
# Fingerprints
# --------------------------------------------------------------------------- #


def _fingerprint(value: Any) -> str:
    """A short stable id for a JSON-able value."""
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:16]


def _case_definition(case: Mapping[str, Any]) -> dict[str, Any]:
    """Everything about a case that decides a good answer, minus its label."""
    return {key: value for key, value in case.items() if key not in _LABEL_ONLY}


def _case_fingerprint(case: Mapping[str, Any]) -> str:
    return _fingerprint(_case_definition(case))


def _suite_fingerprint(suite: Mapping[str, Any]) -> str:
    """A short stable id for what a suite asks: its cases, not its model."""
    asked = [_case_definition(case) if isinstance(case, Mapping) else case
             for case in suite.get("cases") or []]
    return _fingerprint(asked)


def _case_tags(case: Mapping[str, Any]) -> set[str]:
    """A case's tags: its own, else its category as a label of one."""
    tags = case.get("tags")
    if isinstance(tags, Sequence) and not isinstance(tags, str):
        return {str(tag) for tag in tags}
    category = case.get("category")
    return {str(category)} if category else set()


# --------------------------------------------------------------------------- #
# Suite reading
# --------------------------------------------------------------------------- #


def _read_cases(source_suite: Any) -> list[Mapping[str, Any]]:
    """The source suite's cases, or refuse as ``malformed_suite``."""
    if not isinstance(source_suite, Mapping):
        raise OptimizeExportError(
            "malformed_suite", "the source suite must be a mapping"
        )
    cases = source_suite.get("cases")
    if not isinstance(cases, list) or not cases:
        raise OptimizeExportError(
            "malformed_suite", "the source suite must have a non-empty `cases` list"
        )
    seen: set[str] = set()
    for case in cases:
        if not isinstance(case, Mapping) or not case.get("id"):
            raise OptimizeExportError(
                "malformed_suite", "every case must be a mapping with an `id`"
            )
        case_id = str(case["id"])
        if case_id in seen:
            raise OptimizeExportError(
                "malformed_suite", f"duplicate case id {case_id!r}"
            )
        seen.add(case_id)
    return cases


# --------------------------------------------------------------------------- #
# Export
# --------------------------------------------------------------------------- #


def export_smoke_suite(
    source_suite: Mapping[str, Any],
    selected_ids: Sequence[str],
    *,
    constraints: Mapping[str, Any] | None = None,
    created_at: str | None = None,
    source_evaluation_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Export a runnable smoke suite and its versioned optimization report.

    ``source_suite`` is the stored suite shape; ``selected_ids`` names the
    cases to keep. Returns ``{suite, report}``: the suite is a redacted copy
    filtered to the selected cases in source order and renamed with a
    ``-smoke`` suffix; the report records the source's fingerprints, the
    selection, its covered tags and its constraints. The source is never
    mutated or overwritten.
    """
    cases = _read_cases(source_suite)
    by_id = {str(case["id"]): case for case in cases}

    selected = [str(case_id) for case_id in selected_ids]
    if not selected:
        raise OptimizeExportError(
            "empty_selection", "select at least one case to export a smoke suite"
        )
    unknown = [case_id for case_id in selected if case_id not in by_id]
    if unknown:
        raise OptimizeExportError(
            "unknown_case",
            "no such case in the source suite: " + ", ".join(sorted(set(unknown))),
        )

    wanted = set(selected)
    kept = [case for case in cases if str(case["id"]) in wanted]

    source_name = source_suite.get("name")
    smoke_name = f"{source_name}-smoke" if source_name else "smoke-suite"

    suite = _redact({key: value for key, value in source_suite.items() if key != "cases"})
    suite["name"] = smoke_name
    suite["cases"] = _redact([dict(case) for case in kept])

    covered: set[str] = set()
    for case in kept:
        covered |= _case_tags(case)

    report: dict[str, Any] = {
        "version": REPORT_VERSION,
        "kind": REPORT_KIND,
        "created_at": created_at or datetime.now(UTC).isoformat(),
        "source": {
            "name": source_name,
            "fingerprint": _suite_fingerprint(source_suite),
            "case_fingerprints": {
                str(case["id"]): _case_fingerprint(case) for case in cases
            },
        },
        "selected_case_ids": selected,
        "covered_tags": sorted(covered),
        "constraints": dict(constraints) if constraints else {},
        "source_evaluation_ids": [str(eid) for eid in (source_evaluation_ids or [])],
    }
    return {"suite": suite, "report": report}


# --------------------------------------------------------------------------- #
# Recheck
# --------------------------------------------------------------------------- #


def _read_report(report: Any) -> Mapping[str, Any]:
    """The report's fields, or refuse as ``malformed_report`` / versioned."""
    if not isinstance(report, Mapping):
        raise OptimizeExportError(
            "malformed_report", "the optimization report must be a mapping"
        )
    version = report.get("version")
    if version != REPORT_VERSION:
        raise OptimizeExportError(
            "unsupported_report_version",
            f"report version {version!r} is not supported; expected {REPORT_VERSION}",
        )
    if report.get("kind") != REPORT_KIND:
        raise OptimizeExportError(
            "malformed_report", f"report kind must be {REPORT_KIND!r}"
        )
    source = report.get("source")
    if not isinstance(source, Mapping):
        raise OptimizeExportError(
            "malformed_report", "the report must carry a `source` mapping"
        )
    selected = report.get("selected_case_ids")
    if not isinstance(selected, list) or not all(isinstance(cid, str) for cid in selected):
        raise OptimizeExportError(
            "malformed_report", "the report must carry a `selected_case_ids` list"
        )
    return report


def _catches(comparison: Mapping[str, Any], case_id: str) -> bool:
    """Whether a comparison shows a regression on ``case_id``."""
    reference = comparison.get("reference") or {}
    candidate = comparison.get("candidate") or {}
    return reference.get(case_id) == "passed" and candidate.get(case_id) == "failed"


def recheck_optimization_report(
    report: Mapping[str, Any],
    current_suite: Mapping[str, Any],
    *,
    new_comparisons: Sequence[Mapping[str, Any]] = (),
    required_tags: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Recheck an earlier export's report against the suite as it exists now.

    Returns ``{stale, refresh_offered, reasons, drift, selected_case_ids}``.
    Any drift makes the report stale and a refresh offered.
    """
    report = _read_report(report)
    cases = _read_cases(current_suite)
    by_id = {str(case["id"]): case for case in cases}

    source = report["source"]
    selected_ids = list(report["selected_case_ids"])
    recorded_fingerprints = source.get("case_fingerprints") or {}
    if not isinstance(recorded_fingerprints, Mapping):
        recorded_fingerprints = {}

    changed: list[str] = []
    missing: list[str] = []
    present_selected: list[str] = []
    for case_id in selected_ids:
        case = by_id.get(case_id)
        if case is None:
            missing.append(case_id)
            continue
        present_selected.append(case_id)
        recorded = recorded_fingerprints.get(case_id)
        if recorded is not None and recorded != _case_fingerprint(case):
            changed.append(case_id)

    # Required tags: the override wins, else the report's constraints.
    if required_tags is not None:
        required = [str(tag) for tag in required_tags]
    else:
        constraints = report.get("constraints") or {}
        required = (
            [str(tag) for tag in constraints.get("required_tags") or []]
            if isinstance(constraints, Mapping)
            else []
        )
    covered: set[str] = set()
    for case_id in present_selected:
        covered |= _case_tags(by_id[case_id])
    lost_tags = sorted(tag for tag in required if tag not in covered)

    # New-history comparisons: a regression on a case the selection does not
    # cover is a regression the smoke suite would miss. The comparison's
    # reference/candidate maps may name cases the current suite no longer
    # defines; those cannot be caught either.
    present = set(present_selected)
    newly_missed: list[dict[str, Any]] = []
    for comparison in new_comparisons:
        if not isinstance(comparison, Mapping):
            continue
        reference = comparison.get("reference") or {}
        candidate = comparison.get("candidate") or {}
        if not isinstance(reference, Mapping) or not isinstance(candidate, Mapping):
            continue
        regression_cases = sorted(
            {
                str(case_id)
                for case_id in set(reference) | set(candidate)
                if reference.get(case_id) == "passed"
                and candidate.get(case_id) == "failed"
                and str(case_id) not in present
            }
        )
        if regression_cases:
            newly_missed.append(
                {"comparison_id": comparison.get("id"), "cases": regression_cases}
            )

    missing_source_configuration = not source.get("name") or not source.get("fingerprint")

    drift = {
        "changed_cases": sorted(changed),
        "missing_cases": sorted(missing),
        "lost_tag_coverage": lost_tags,
        "newly_missed_regressions": newly_missed,
        "missing_source_configuration": missing_source_configuration,
    }
    reasons: list[str] = []
    if changed:
        reasons.append("changed_cases")
    if missing:
        reasons.append("missing_cases")
    if lost_tags:
        reasons.append("lost_tag_coverage")
    if newly_missed:
        reasons.append("newly_missed_regressions")
    if missing_source_configuration:
        reasons.append("missing_source_configuration")
    stale = bool(reasons)
    return {
        "stale": stale,
        "refresh_offered": stale,
        "reasons": reasons,
        "drift": drift,
        "selected_case_ids": selected_ids,
    }
