"""Export a smoke suite and its optimization report, and check the report for drift (#120).

Pure functions over JSON-able dicts: no reads, no writes, no model calls. The
CLI (:mod:`nimbus.cli.optimize`) does the file I/O around them, so every front
door means the same thing by "drift".

Export
------
:func:`export_smoke_suite` takes a stored suite (the shape an evaluation keeps
under ``config.suite``) and the case ids an optimization selected. It returns:

* ``suite`` -- a copy holding only those cases, in suite order, renamed with a
  ``-smoke`` suffix. Everything else the suite says is kept as it was: repeats,
  pass threshold, ``run_config``, each case's assertions, and any
  ``variables``, ``arms``, ``gate`` or ``rubric`` it carries.
* ``report`` -- a separate, versioned record of what the selection was about:
  the source suite's fingerprint, each selected case's definition fingerprint,
  the tags the selected cases cover, and the constraints the selection ran under.

The source is never mutated and never overwritten: the export is built from a
copy, and a file is only ever written by the caller, to a path of its choosing.

Secrets are never exported. A key named like a credential (``api_key``,
``Authorization``, ``password``, ``token``, ``secret``) is dropped wherever it
appears, and its path is recorded in the report. Only *keys* are matched, never
values: a case's ``input`` is the user's text and is exported exactly.

Recheck
-------
:func:`recheck_optimization_report` compares a report with the suite as it is
now and with new evaluation history. It lists every way the smoke suite has
drifted:

* ``changed_cases`` -- a selected case's definition no longer matches the
  fingerprint recorded at export (the ``category`` label is not part of it);
* ``missing_cases`` -- a selected case is no longer in the suite;
* ``lost_tag_coverage`` -- a required tag (the report's constraints, unless the
  caller overrides them) is no longer carried by any selected case;
* ``newly_missed_regressions`` -- a new comparison shows a regression on a case
  of the suite, and no selected case still in the suite catches it;
* ``missing_source_configuration`` -- the report lacks the source name or a
  fingerprint it needs to be checked.

Any drift makes the report stale, and a refresh is offered.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from nimbus.errors import AppError
from nimbus.evals.compare import suite_fingerprint

#: The report's format version and kind; a report with another is refused.
REPORT_VERSION = 1
REPORT_KIND = "nimbus-optimization-report"

#: Appended to the source suite's name for the exported suite.
SMOKE_SUFFIX = "-smoke"

#: Keys that name a credential, matched whole (``max_tokens`` is not a secret).
_SECRET_KEY = re.compile(
    r"(?i)^(?:.*[_.-])?(?:api[_-]?key|authorization|password|passwd|secret|token"
    r"|secret[_-]?key|access[_-]?key)$"
)

#: Case fields that label a question without changing it; left out of its fingerprint.
_LABEL_ONLY = frozenset({"category"})


class OptimizeExportError(AppError):
    """A refusal, with a ``code`` saying why.

    Export raises ``malformed_suite``, ``unknown_case``, ``empty_selection`` and
    ``uncovered_required_tag`` (a required tag no selected case carries).
    Recheck raises ``malformed_report``, ``unsupported_report_version`` and
    ``malformed_suite`` (for the suite as it is now).
    """

    status_code = 400
    code = "optimize_export_refused"

    def __init__(self, code: str, message: str, detail: Any = None) -> None:
        super().__init__(message, detail, code=code)


# --------------------------------------------------------------------------- #
# Fingerprints and tags
# --------------------------------------------------------------------------- #


def case_fingerprint(case: Mapping[str, Any]) -> str:
    """A short stable id for one case's definition (its ``category`` excluded).

    The same rule as :func:`nimbus.evals.compare.suite_fingerprint`, applied to
    one case, so a case's fingerprint and its suite's agree about what counts.
    """
    asked = {key: value for key, value in case.items() if key not in _LABEL_ONLY}
    return hashlib.sha256(json.dumps(asked, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _tags(case: Mapping[str, Any]) -> set[str]:
    """The tags a case covers: its ``tags``, else its ``category``."""
    return set(case.get("tags") or ([case["category"]] if case.get("category") else []))


# --------------------------------------------------------------------------- #
# Validation and redaction
# --------------------------------------------------------------------------- #


def _malformed_suite(message: str) -> OptimizeExportError:
    return OptimizeExportError("malformed_suite", message)


def _check_suite(suite: Any) -> None:
    """Raise ``malformed_suite`` unless ``suite`` is a stored suite an export can use."""
    if not isinstance(suite, Mapping):
        raise _malformed_suite("the suite must be a mapping")
    name = suite.get("name")
    if not isinstance(name, str) or not name.strip():
        raise _malformed_suite("the suite needs a name: a smoke suite is named after it")
    if not isinstance(suite.get("run_config"), Mapping):
        raise _malformed_suite("the suite needs a run_config mapping")
    repeats = suite.get("repeats")
    if isinstance(repeats, bool) or not isinstance(repeats, int) or repeats < 1:
        raise _malformed_suite("repeats must be a whole number of at least 1")
    threshold = suite.get("pass_threshold")
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, int | float)
        or not 0 <= threshold <= 1
    ):
        raise _malformed_suite("pass_threshold must be a number from 0 to 1")
    cases = suite.get("cases")
    if not isinstance(cases, list) or not cases:
        raise _malformed_suite("the suite needs at least one case")
    seen: set[str] = set()
    for position, case in enumerate(cases, start=1):
        if not isinstance(case, Mapping):
            raise _malformed_suite(f"case {position} is not a mapping")
        case_id = case.get("id")
        if not isinstance(case_id, str) or not case_id:
            raise _malformed_suite(f"case {position} has no id")
        if case_id in seen:
            raise _malformed_suite(f"case id {case_id!r} is repeated")
        seen.add(case_id)
        text = case.get("input")
        if not isinstance(text, str) or not text.strip():
            raise _malformed_suite(f"case {case_id!r} has no input")
        tags = case.get("tags")
        if tags is not None and not (
            isinstance(tags, list) and all(isinstance(tag, str) for tag in tags)
        ):
            raise _malformed_suite(f"case {case_id!r}: tags must be a list of names")
        category = case.get("category")
        if category is not None and not isinstance(category, str):
            raise _malformed_suite(f"case {case_id!r}: category must be a name")


def _scrub(value: Any, path: str, redacted: list[str]) -> Any:
    """A copy of ``value`` without credential-named keys; their paths go in ``redacted``."""
    if isinstance(value, Mapping):
        clean: dict[Any, Any] = {}
        for key, item in value.items():
            where = f"{path}.{key}" if path else str(key)
            if isinstance(key, str) and _SECRET_KEY.match(key):
                redacted.append(where)
                continue
            clean[key] = _scrub(item, where, redacted)
        return clean
    if isinstance(value, list):
        return [_scrub(item, f"{path}[{index}]", redacted) for index, item in enumerate(value)]
    return value


def _timestamp(value: datetime | str | None) -> str:
    if value is None:
        return datetime.now(UTC).isoformat()
    if isinstance(value, datetime):
        return (value.replace(tzinfo=UTC) if value.tzinfo is None else value).isoformat()
    if isinstance(value, str):
        return value
    raise TypeError("created_at must be a datetime, an ISO string or None")


# --------------------------------------------------------------------------- #
# Export
# --------------------------------------------------------------------------- #


def _selection(clean: Mapping[str, Any], selected_ids: Iterable[str]) -> list[str]:
    """The selected ids, deduplicated, in suite order; refuses an empty or unknown selection."""
    requested = [selected_ids] if isinstance(selected_ids, str) else list(selected_ids or [])
    wanted = set(requested)
    if not wanted:
        raise OptimizeExportError("empty_selection", "select at least one case to export")
    known = [case["id"] for case in clean["cases"]]
    unknown = sorted(str(case_id) for case_id in wanted if case_id not in known)
    if unknown:
        raise OptimizeExportError(
            "unknown_case",
            f"the suite {clean['name']!r} has no case {', '.join(repr(c) for c in unknown)}",
            detail={"case_ids": unknown},
        )
    return [case_id for case_id in known if case_id in wanted]


def export_smoke_suite(
    source_suite: Mapping[str, Any],
    selected_ids: Iterable[str],
    *,
    constraints: Mapping[str, Any] | None = None,
    created_at: datetime | str | None = None,
    source_evaluation_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """The runnable smoke suite and its report, as ``{"suite": ..., "report": ...}``.

    Raises :class:`OptimizeExportError`: ``malformed_suite`` for a suite that is
    not a stored suite, ``empty_selection`` for no cases, ``unknown_case`` for a
    selected id the suite does not define.
    """
    _check_suite(source_suite)
    redacted: list[str] = []
    clean = _scrub(source_suite, "", redacted)
    selected = _selection(clean, selected_ids)
    keep = set(selected)
    cases = [case for case in clean["cases"] if case["id"] in keep]

    suite = {**clean, "name": f"{clean['name']}{SMOKE_SUFFIX}", "cases": cases}
    covered = set().union(*(_tags(case) for case in cases))
    required = list((constraints or {}).get("required_tags") or [])
    uncovered = sorted({tag for tag in required if tag not in covered})
    if uncovered:
        # Recheck would call this report stale the moment it was written.
        raise OptimizeExportError(
            "uncovered_required_tag",
            "no selected case carries required tag " + ", ".join(repr(t) for t in uncovered),
            detail={"tags": uncovered},
        )
    report = {
        "version": REPORT_VERSION,
        "kind": REPORT_KIND,
        "created_at": _timestamp(created_at),
        "source": {
            "name": clean["name"],
            "fingerprint": suite_fingerprint(clean),
            "case_fingerprints": {case["id"]: case_fingerprint(case) for case in cases},
        },
        "selected_case_ids": selected,
        "covered_tags": sorted(covered),
        "constraints": _scrub(dict(constraints or {}), "", []),
        "source_evaluation_ids": [str(item) for item in source_evaluation_ids or []],
        "redacted_fields": redacted,
    }
    return {"suite": suite, "report": report}


# --------------------------------------------------------------------------- #
# Recheck
# --------------------------------------------------------------------------- #


def _check_report(report: Any) -> None:
    """Raise unless ``report`` is an optimization report this version reads."""
    if not isinstance(report, Mapping):
        raise OptimizeExportError("malformed_report", "the report must be a mapping")
    if report.get("kind") != REPORT_KIND:
        raise OptimizeExportError("malformed_report", "this is not an optimization report")
    version = report.get("version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise OptimizeExportError("malformed_report", "the report has no version number")
    if version != REPORT_VERSION:
        raise OptimizeExportError(
            "unsupported_report_version",
            f"report version {version} is not one this Nimbus reads (version {REPORT_VERSION})",
            detail={"version": version, "supported": REPORT_VERSION},
        )
    source = report.get("source")
    if not isinstance(source, Mapping):
        raise OptimizeExportError("malformed_report", "the report has no source mapping")
    recorded = source.get("case_fingerprints", {})
    if not isinstance(recorded, Mapping):
        raise OptimizeExportError("malformed_report", "source.case_fingerprints must be a mapping")
    selected = report.get("selected_case_ids")
    if (
        not isinstance(selected, list)
        or not selected
        or not all(isinstance(case_id, str) for case_id in selected)
    ):
        raise OptimizeExportError(
            "malformed_report", "selected_case_ids must be a non-empty list of case ids"
        )
    constraints = report.get("constraints", {})
    if not isinstance(constraints, Mapping):
        raise OptimizeExportError("malformed_report", "constraints must be a mapping")
    required = constraints.get("required_tags", [])
    if not isinstance(required, list) or not all(isinstance(tag, str) for tag in required):
        raise OptimizeExportError("malformed_report", "constraints.required_tags must be a list")


def _comparison_regressions(
    comparisons: Iterable[Any], case_ids: Iterable[str], present_selected: set[str]
) -> list[str]:
    """Ids of comparisons that show a regression no present selected case catches."""
    suite_ids = list(case_ids)
    missed: list[str] = []
    for position, comparison in enumerate(comparisons, start=1):
        if not isinstance(comparison, Mapping) or not comparison.get("id"):
            raise OptimizeExportError(
                "malformed_report", f"new comparison {position} has no id to report it by"
            )
        reference = comparison.get("reference") or {}
        candidate = comparison.get("candidate") or {}
        if not isinstance(reference, Mapping) or not isinstance(candidate, Mapping):
            raise OptimizeExportError(
                "malformed_report", f"new comparison {comparison['id']!r} has no per-case outcomes"
            )
        caught = {
            case_id
            for case_id in suite_ids
            if reference.get(case_id) == "passed" and candidate.get(case_id) == "failed"
        }
        if caught and not caught & present_selected:
            missed.append(str(comparison["id"]))
    return list(dict.fromkeys(missed))


def recheck_optimization_report(
    report: Mapping[str, Any],
    current_suite: Mapping[str, Any],
    *,
    new_comparisons: Iterable[Mapping[str, Any]] = (),
    required_tags: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Whether ``report`` still describes ``current_suite``, and what has drifted.

    ``new_comparisons`` are comparisons in the backtest's shape (``id``, and
    per-case ``reference`` / ``candidate`` outcomes). ``required_tags``, when
    given, replaces the report's own required tags. Returns ``stale``,
    ``refresh_offered``, ``reasons``, ``drift`` and ``selected_case_ids``, plus
    ``source_fingerprint_changed`` for information (it does not make a report stale).
    """
    _check_report(report)
    _check_suite(current_suite)
    current = _scrub(current_suite, "", [])
    source = report["source"]
    selected = list(dict.fromkeys(report["selected_case_ids"]))
    recorded = source.get("case_fingerprints", {})
    cases_now = {case["id"]: case for case in current["cases"]}
    present = [case_id for case_id in selected if case_id in cases_now]

    missing_config: list[str] = []
    if not isinstance(source.get("name"), str) or not source["name"].strip():
        missing_config.append("source.name")
    recorded_print = source.get("fingerprint")
    if not isinstance(recorded_print, str) or not recorded_print:
        missing_config.append("source.fingerprint")
    changed: list[str] = []
    for case_id in present:
        fingerprint = recorded.get(case_id)
        if not isinstance(fingerprint, str) or not fingerprint:
            missing_config.append(f"source.case_fingerprints.{case_id}")
        elif fingerprint != case_fingerprint(cases_now[case_id]):
            changed.append(case_id)

    if required_tags is None:
        required = list(report.get("constraints", {}).get("required_tags", []))
    else:
        required = list(required_tags)
    covered_now = set().union(*(_tags(cases_now[case_id]) for case_id in present))
    lost = sorted({tag for tag in required if tag not in covered_now})

    regressions = _comparison_regressions(new_comparisons, cases_now, set(present))

    drift = {
        "changed_cases": changed,
        "missing_cases": [case_id for case_id in selected if case_id not in cases_now],
        "lost_tag_coverage": lost,
        "newly_missed_regressions": regressions,
        "missing_source_configuration": missing_config,
    }
    messages = {
        "changed_cases": "selected cases changed since the report was made",
        "missing_cases": "selected cases are no longer in the suite",
        "lost_tag_coverage": "required tags are no longer covered by the selected cases",
        "newly_missed_regressions": "new history shows regressions no selected case catches",
        "missing_source_configuration": "the report lacks source configuration to check against",
    }
    reasons = [
        {"code": code, "message": messages[code], "items": items}
        for code, items in drift.items()
        if items
    ]
    stale = bool(reasons)
    current_print = suite_fingerprint(current)
    return {
        "stale": stale,
        "refresh_offered": stale,
        "reasons": reasons,
        "drift": drift,
        "selected_case_ids": selected,
        "source_fingerprint_changed": (
            recorded_print != current_print
            if isinstance(recorded_print, str) and recorded_print
            else None
        ),
        "current_source_fingerprint": current_print,
    }
