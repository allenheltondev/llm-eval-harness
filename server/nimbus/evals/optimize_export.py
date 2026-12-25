"""Smoke-suite export and drift recheck for suite optimization (#120).

Pure functions over JSON-able dicts: no reads, no writes, no model calls. The
CLI (``nimbus optimize``) and any future caller use these, so they mean the same
thing by "exported" and "stale".

Export
------
:func:`export_smoke_suite` keeps the selected cases of a stored suite, in suite
order, under a ``-smoke`` name. Everything else the suite carries -- run config,
repeats, pass threshold, assertions, gate, rubric, arms, variables -- is copied
as it is. Credentials never leave: a key that names one (an API key, an
``Authorization`` header, a password, a token) has its value replaced with
``"[redacted]"``, and its path is listed in the report's ``redacted_fields``.
Matching is on whole key segments, so ``max_tokens`` is not a token. The source
is deep-copied first and never mutated, and nothing here writes it anywhere.

The report is a separate, versioned document: what was selected, and from what
(the source's name and fingerprints, each case's definition fingerprint, the
constraints the selection ran under, and the tags it covers).

Recheck
-------
:func:`recheck_optimization_report` compares a report with the suite as it is
now. A case's *definition* is everything except its labels (``category`` and
``tags``), as in :mod:`nimbus.evals.optimize_history`, so relabelling a case is
not drift but changing what it asks is. Any drift makes the report stale and
offers a refresh (export again); nothing is refreshed here.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from nimbus.arms import FILE_KEYS
from nimbus.errors import AppError
from nimbus.evals.schemas import Suite

REPORT_KIND = "nimbus-optimization-report"
REPORT_VERSION = 1
SMOKE_SUFFIX = "-smoke"
REDACTED = "[redacted]"

#: Refusal codes, as they appear on :attr:`OptimizeExportError.code`.
MALFORMED_SUITE = "malformed_suite"
UNKNOWN_CASE = "unknown_case"
EMPTY_SELECTION = "empty_selection"
MALFORMED_REPORT = "malformed_report"
UNSUPPORTED_REPORT_VERSION = "unsupported_report_version"

#: A key whose value is a credential, matched on whole ``_``/``-`` separated segments.
_SECRET_KEY = re.compile(
    r"^(?:.*[_-])?(?:api[_-]?key|authorization|password|passwd|secret|token"
    r"|access[_-]?token|auth[_-]?token)$",
    re.IGNORECASE,
)
#: Top-level keys that describe the request or the suite file, not the suite the
#: engine runs. They are carried in exports but not checked by the suite loader.
#: ``variables`` and each case's ``tags`` are not loader fields yet; they are
#: carried verbatim on the same basis.
_NOT_ENGINE_KEYS = frozenset({"rubric", "grader", "panel", "max_cost_usd", "variables", *FILE_KEYS})
_NOT_ENGINE_CASE_KEYS = frozenset({"tags"})
#: Case fields that label a case rather than define it.
_LABEL_ONLY = frozenset({"category", "tags"})


class OptimizeExportError(AppError):
    """An export or recheck that cannot be answered as asked; ``code`` says why."""

    status_code = 400
    code = "optimize_export_failed"


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:16]


def _case_definition(case: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in case.items() if key not in _LABEL_ONLY}


def case_fingerprint(case: Mapping[str, Any]) -> str:
    """A short stable id for what one case asks; labels (category, tags) do not count."""
    return _digest(_case_definition(case))


def source_fingerprint(cases: Iterable[Mapping[str, Any]]) -> str:
    """A short stable id for what a whole suite asks: its case definitions, by id."""
    return _digest(sorted(([c["id"], _case_definition(c)] for c in cases), key=lambda p: p[0]))


def _case_tags(case: Mapping[str, Any]) -> set[str]:
    # The same reading as optimize_selection: a case's tags, else its category.
    tags = case.get("tags")
    if isinstance(tags, list) and tags:
        return {str(tag) for tag in tags}
    return {str(case["category"])} if case.get("category") else set()


def _redact(value: Any, path: str, found: list[str]) -> Any:
    """A deep copy of ``value`` with credential values replaced; ``found`` gets their paths."""
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            where = f"{path}.{key}" if path else str(key)
            if isinstance(key, str) and _SECRET_KEY.match(key):
                found.append(where)
                out[key] = REDACTED
            else:
                out[key] = _redact(item, where, found)
        return out
    if isinstance(value, list):
        return [_redact(item, f"{path}[{index}]", found) for index, item in enumerate(value)]
    return copy.deepcopy(value)


def _checked_suite(source: Any) -> tuple[dict[str, Any], list[str]]:
    """A redacted copy of ``source`` that the suite loader accepts, and the redacted paths.

    Raises ``malformed_suite`` when the suite does not load (the loader's own
    checks: a name, cases with unique ids, known fields and valid values).
    """
    if not isinstance(source, Mapping):
        raise OptimizeExportError(
            "The suite must be a mapping (name, run_config, cases, ...)", code=MALFORMED_SUITE
        )
    found: list[str] = []
    copied: dict[str, Any] = _redact(dict(source), "", found)
    name = copied.get("name")
    if not isinstance(name, str) or not name.strip():
        raise OptimizeExportError(
            "The suite has no name; a smoke suite and its report are keyed on it",
            code=MALFORMED_SUITE,
        )
    probe = {key: value for key, value in copied.items() if key not in _NOT_ENGINE_KEYS}
    if isinstance(probe.get("cases"), list):
        probe["cases"] = [
            {k: v for k, v in case.items() if k not in _NOT_ENGINE_CASE_KEYS}
            if isinstance(case, Mapping)
            else case
            for case in probe["cases"]
        ]
    try:
        Suite.model_validate(probe)
    except ValidationError as exc:
        problems = [
            {"loc": [str(part) for part in error["loc"]], "message": error["msg"]}
            for error in exc.errors()
        ]
        raise OptimizeExportError(
            "The suite does not load: " + "; ".join(p["message"] for p in problems[:3]),
            detail={"problems": problems},
            code=MALFORMED_SUITE,
        ) from None
    except AppError as exc:
        raise OptimizeExportError(
            f"The suite does not load: {exc.message}", code=MALFORMED_SUITE
        ) from None
    return copied, found


def _cases_by_id(suite: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    return {case["id"]: case for case in suite["cases"]}


def _jsonable(value: Any, what: str) -> Any:
    try:
        return json.loads(json.dumps(value))
    except (TypeError, ValueError):
        raise OptimizeExportError(
            f"{what} must be plain JSON values", code=MALFORMED_REPORT
        ) from None


def _timestamp(value: datetime | str | None) -> str:
    if value is None:
        value = datetime.now(UTC)
    if isinstance(value, datetime):
        value = (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()
    if not isinstance(value, str) or not value:
        raise OptimizeExportError(
            "created_at must be a datetime or ISO string", code=MALFORMED_REPORT
        )
    return value


def export_smoke_suite(
    source_suite: Mapping[str, Any],
    selected_ids: Iterable[str] | str,
    *,
    constraints: Mapping[str, Any] | None = None,
    created_at: datetime | str | None = None,
    source_evaluation_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """``{"suite": ..., "report": ...}`` for the selected cases of ``source_suite``.

    ``suite`` is a runnable copy: the selected cases in suite order, renamed
    ``<name>-smoke``, everything else as the source had it (credentials
    redacted). ``report`` is the separate, versioned record of the selection.
    Refuses with an :class:`OptimizeExportError` whose ``code`` is one of
    ``malformed_suite``, ``empty_selection``, ``unknown_case`` or
    ``malformed_report`` (for constraints or evaluation ids that are not JSON).
    """
    copied, redacted = _checked_suite(source_suite)
    cases = copied["cases"]
    by_id = _cases_by_id(copied)

    if selected_ids is None:
        wanted: list[str] = []
    elif isinstance(selected_ids, str):
        wanted = [selected_ids]
    else:
        wanted = list(dict.fromkeys(str(case_id) for case_id in selected_ids))
    if not wanted:
        raise OptimizeExportError("No cases were selected", code=EMPTY_SELECTION)
    unknown = [case_id for case_id in wanted if case_id not in by_id]
    if unknown:
        raise OptimizeExportError(
            "Not cases of this suite: " + ", ".join(unknown),
            detail={"case_ids": unknown},
            code=UNKNOWN_CASE,
        )

    chosen = [case for case in cases if case["id"] in set(wanted)]
    name = copied["name"]
    suite = {**copied, "name": f"{name}{SMOKE_SUFFIX}", "cases": chosen}

    constraint_found: list[str] = []
    if constraints is not None and not isinstance(constraints, Mapping):
        raise OptimizeExportError("constraints must be a mapping", code=MALFORMED_REPORT)
    kept_constraints = _redact(dict(constraints or {}), "constraints", constraint_found)
    kept_constraints = _jsonable(kept_constraints, "constraints")
    evaluation_ids = _jsonable(list(source_evaluation_ids or []), "source_evaluation_ids")

    report = {
        "version": REPORT_VERSION,
        "kind": REPORT_KIND,
        "created_at": _timestamp(created_at),
        "source": {
            "name": name,
            "fingerprint": source_fingerprint(cases),
            "case_fingerprints": {case["id"]: case_fingerprint(case) for case in cases},
        },
        "selected_case_ids": [case["id"] for case in chosen],
        "covered_tags": sorted(set().union(*(_case_tags(case) for case in chosen))),
        "constraints": kept_constraints,
        "source_evaluation_ids": evaluation_ids,
        # Paths only, never values: a reader can see what to re-supply.
        "redacted_fields": redacted + constraint_found,
    }
    return {"suite": copy.deepcopy(suite), "report": report}


def _required(report: Mapping[str, Any], key: str, kind: type, what: str) -> Any:
    value = report.get(key)
    if not isinstance(value, kind):
        raise OptimizeExportError(f"The report has no usable {what}", code=MALFORMED_REPORT)
    return value


def _checked_report(report: Any) -> dict[str, Any]:
    if not isinstance(report, Mapping):
        raise OptimizeExportError("The report must be a JSON object", code=MALFORMED_REPORT)
    if report.get("kind") != REPORT_KIND:
        raise OptimizeExportError(
            f"Not a nimbus optimization report (kind: {report.get('kind')!r})",
            code=MALFORMED_REPORT,
        )
    version = report.get("version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise OptimizeExportError("The report has no integer version", code=MALFORMED_REPORT)
    if version != REPORT_VERSION:
        raise OptimizeExportError(
            f"Report version {version} is not supported; this reads version {REPORT_VERSION}",
            detail={"version": version, "supported": REPORT_VERSION},
            code=UNSUPPORTED_REPORT_VERSION,
        )
    selected = _required(report, "selected_case_ids", list, "selected_case_ids")
    if not selected or not all(isinstance(i, str) and i for i in selected):
        raise OptimizeExportError(
            "selected_case_ids must be a non-empty list of case ids", code=MALFORMED_REPORT
        )
    if len(set(selected)) != len(selected):
        raise OptimizeExportError("selected_case_ids repeats a case", code=MALFORMED_REPORT)
    source = _required(report, "source", Mapping, "source")
    recorded = source.get("case_fingerprints", {})
    if not isinstance(recorded, Mapping):
        raise OptimizeExportError(
            "source.case_fingerprints must be a mapping", code=MALFORMED_REPORT
        )
    constraints = report.get("constraints", {})
    if constraints is None:
        constraints = {}
    if not isinstance(constraints, Mapping):
        raise OptimizeExportError("constraints must be a mapping", code=MALFORMED_REPORT)
    report_tags = constraints.get("required_tags") or []
    if not isinstance(report_tags, list) or not all(isinstance(t, str) for t in report_tags):
        raise OptimizeExportError(
            "constraints.required_tags must be a list of tags", code=MALFORMED_REPORT
        )
    return {
        "selected": list(selected),
        "source": source,
        "recorded": recorded,
        "required_tags": list(report_tags),
    }


def _comparison_id(comparison: Any) -> str:
    if not isinstance(comparison, Mapping) or not isinstance(comparison.get("id"), str):
        raise OptimizeExportError(
            "Each new comparison must be a mapping with a string id", code=MALFORMED_REPORT
        )
    return comparison["id"]


def _outcomes(comparison: Mapping[str, Any], side: str) -> Mapping[str, Any]:
    value = comparison.get(side) or {}
    if not isinstance(value, Mapping):
        raise OptimizeExportError(
            f"Comparison {comparison.get('id')!r}: {side} must be a mapping", code=MALFORMED_REPORT
        )
    return value


def _regressions(reference: Mapping[str, Any], candidate: Mapping[str, Any]) -> set[str]:
    """Case ids that passed on the reference and failed on the candidate."""
    return {
        case_id
        for case_id in set(reference) | set(candidate)
        if reference.get(case_id) == "passed" and candidate.get(case_id) == "failed"
    }


def recheck_optimization_report(
    report: Mapping[str, Any],
    current_suite: Mapping[str, Any],
    *,
    new_comparisons: Iterable[Mapping[str, Any]] = (),
    required_tags: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Whether ``report`` still describes ``current_suite``; nothing is refreshed.

    ``new_comparisons`` are comparisons recorded since the export, each shaped
    like the backtest's: ``{"id", "reference": {case_id: outcome}, "candidate":
    {...}}`` with outcomes ``passed``/``failed``. A comparison has a regression
    when a case passed on the reference and failed on the candidate; it is
    newly missed when no selected case still in the suite catches it.

    ``required_tags`` overrides the report's ``constraints.required_tags``.

    Returns ``stale``, ``refresh_offered`` (both true when any drift is found),
    ``reasons`` (one ``{code, message}`` per kind of drift), ``drift`` (lists:
    ``changed_cases``, ``missing_cases``, ``lost_tag_coverage``,
    ``newly_missed_regressions`` and ``missing_source_configuration``) and
    ``selected_case_ids``. Refuses with ``malformed_report``,
    ``unsupported_report_version`` or ``malformed_suite``.
    """
    checked = _checked_report(report)
    current, _ = _checked_suite(current_suite)
    present = _cases_by_id(current)
    selected = checked["selected"]
    recorded = checked["recorded"]
    source = checked["source"]

    missing_configuration: list[str] = []
    for field in ("name", "fingerprint"):
        value = source.get(field)
        if not isinstance(value, str) or not value:
            missing_configuration.append(f"source.{field}")
    for case_id in selected:
        if not isinstance(recorded.get(case_id), str) or not recorded[case_id]:
            missing_configuration.append(f"source.case_fingerprints.{case_id}")

    missing_cases = [case_id for case_id in selected if case_id not in present]
    changed_cases = [
        case_id
        for case_id in selected
        if case_id in present
        and isinstance(recorded.get(case_id), str)
        and recorded[case_id]
        and recorded[case_id] != case_fingerprint(present[case_id])
    ]

    wanted_tags = checked["required_tags"] if required_tags is None else list(required_tags)
    if any(not isinstance(tag, str) for tag in wanted_tags):
        raise OptimizeExportError("required tags must be strings", code=MALFORMED_REPORT)
    still_selected = [present[case_id] for case_id in selected if case_id in present]
    covered_now = (
        set().union(*(_case_tags(case) for case in still_selected)) if still_selected else set()
    )
    lost_tags = list(dict.fromkeys(tag for tag in wanted_tags if tag not in covered_now))

    selected_ids_now = {case["id"] for case in still_selected}
    missed: list[str] = []
    for comparison in new_comparisons:
        comparison_id = _comparison_id(comparison)
        reference = _outcomes(comparison, "reference")
        candidate = _outcomes(comparison, "candidate")
        regressions = _regressions(reference, candidate)
        caught = bool(regressions & selected_ids_now)
        if regressions and not caught and comparison_id not in missed:
            missed.append(comparison_id)

    drift = {
        "changed_cases": changed_cases,
        "missing_cases": missing_cases,
        "lost_tag_coverage": lost_tags,
        "newly_missed_regressions": missed,
        "missing_source_configuration": missing_configuration,
    }
    messages = {
        "changed_cases": "selected case(s) changed since the export: {}",
        "missing_cases": "selected case(s) are no longer in the suite: {}",
        "lost_tag_coverage": "required tag(s) are no longer covered by the selection: {}",
        "newly_missed_regressions": "new history has regression(s) no selected case catches: {}",
        "missing_source_configuration": "the report does not record: {}",
    }
    reasons = [
        {"code": key, "message": messages[key].format(", ".join(values))}
        for key, values in drift.items()
        if values
    ]
    stale = bool(reasons)
    return {
        "stale": stale,
        "refresh_offered": stale,
        "reasons": reasons,
        "drift": drift,
        "selected_case_ids": list(selected),
    }
