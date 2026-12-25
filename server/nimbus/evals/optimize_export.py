"""Smoke-suite export and drift recheck for suite optimization (#120).

Pure functions over JSON-able dicts: no reads, no writes, no model calls. The
CLI (``nimbus optimize export`` / ``recheck``), the HTTP routes and the web app
all call these, so they agree on what "changed", "lost" and "stale" mean.

Export
------
:func:`export_smoke_suite` returns ``{"suite": ..., "report": ...}``.

* ``suite`` is a copy of the source suite filtered to the selected cases, in
  the source's order, and renamed ``<name>-smoke``. Everything else is carried
  over unchanged: assertions, repeats, pass threshold, run config, rubric, arms
  and the gate settings (``min_pass_rate``, ``readiness``). It must load through
  the suite loader (:func:`nimbus.suite_edit.stored_suite`), or the export is
  refused: a smoke suite Nimbus cannot read is not a smoke suite.
* ``report`` is a separate, versioned record of what the selection was made
  from: the source's name and fingerprints, one definition fingerprint per case,
  the selected ids, the tags they cover, and the constraints the selection was
  made under.

The source is never mutated, and nothing is written: the caller decides where
(and whether) either document goes. Secrets are removed by key (``api_key``,
``authorization``, ``password``, ``token``, ``secret``) before anything is
returned, wherever they sit in the suite or the constraints; the key names
removed are listed in ``report["redacted_keys"]``. Free text is never edited,
so every ``input`` is exactly as it was written.

Recheck
-------
:func:`recheck_optimization_report` compares a report with the source suite as
it is now. Any drift makes the report stale and offers a refresh:

* ``changed_cases`` -- a selected case's definition no longer matches its
  fingerprint. Category is not part of a definition (it labels the question).
* ``missing_cases`` -- a selected case is no longer in the source suite.
* ``lost_tag_coverage`` -- a required tag (the report's ``constraints`` unless
  the caller overrides them) is no longer carried by any selected case.
* ``newly_missed_regressions`` -- a new comparison shows a regression on a case
  of the source suite that no selected case that is still present catches.
* ``missing_source_configuration`` -- the report does not say what it was made
  from (no source name or fingerprint, or no fingerprint for a selected case),
  so nothing about it can be verified.

A regression and a catch follow :mod:`nimbus.evals.optimize_backtest`: a case
catches a comparison when its reference arm passed and its candidate failed.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from nimbus.errors import AppError
from nimbus.evals.compare import suite_fingerprint
from nimbus.suite_edit import SuiteEditError, stored_suite

#: The report's format version, and the only one this build reads.
VERSION = 1
#: The ``kind`` every optimization report carries, so it is not mistaken for another file.
KIND = "nimbus-optimization-report"
#: Appended to the source suite's name for the smoke suite.
SMOKE_SUFFIX = "-smoke"

#: Keys a report must carry to be read at all. ``source`` may lack its name or
#: fingerprint: that is a drift finding, not a malformed report.
REPORT_KEYS = (
    "version",
    "kind",
    "created_at",
    "source",
    "selected_case_ids",
    "covered_tags",
    "constraints",
    "source_evaluation_ids",
)

#: A key that names a secret, as a whole word: ``api_key``, ``x-api-key``,
#: ``Authorization``, ``auth_token`` -- but not ``max_tokens``.
_SECRET_KEY = re.compile(
    r"(?:^|[\s_.\-])(?:api[_-]?key|authorization|password|passwd|secret|token|access[_-]?token)"
    r"(?:$|[\s_.\-])",
    re.IGNORECASE,
)

#: The refusal codes, each on an :class:`OptimizeExportError` as ``.code``.
MALFORMED_SUITE = "malformed_suite"
UNKNOWN_CASE = "unknown_case"
EMPTY_SELECTION = "empty_selection"
MALFORMED_REPORT = "malformed_report"
UNSUPPORTED_REPORT_VERSION = "unsupported_report_version"


class OptimizeExportError(AppError):
    """An export or recheck that cannot be done as asked, with a ``code`` saying why."""

    status_code = 400
    code = "optimize_export_failed"


def _refuse(code: str, message: str, detail: Any = None) -> OptimizeExportError:
    return OptimizeExportError(message, detail, code=code)


def _digest(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:16]


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _redact(value: Any, found: set[str]) -> Any:
    """A copy of ``value`` with every secret-named key removed; the key names go in ``found``.

    Only mapping keys are looked at. String values are copied as they are, so a
    prompt, an expected answer or an input is never edited.
    """
    if isinstance(value, Mapping):
        kept: dict[Any, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) and _SECRET_KEY.search(key):
                found.add(key)
                continue
            kept[key] = _redact(item, found)
        return kept
    if isinstance(value, list):
        return [_redact(item, found) for item in value]
    return value


def _checked_suite(raw: Any, code: str = MALFORMED_SUITE) -> tuple[dict[str, Any], set[str]]:
    """A redacted copy of ``raw`` that the suite loader accepts, and the keys redacted.

    Raises ``code`` (``malformed_suite`` for a suite the caller supplied) when the
    suite cannot be read. The loader's own message is kept, so the reason is the
    one the engine would give.
    """
    if not isinstance(raw, Mapping):
        raise _refuse(code, "the suite must be a mapping (name, run_config, cases, ...)")
    if not _text(raw.get("name")):
        raise _refuse(code, "the suite needs a name: the smoke suite is named after it")
    cases = raw.get("cases")
    if not isinstance(cases, list) or not cases:
        raise _refuse(code, "the suite needs a non-empty `cases` list")
    seen: set[str] = set()
    for index, case in enumerate(cases):
        if not isinstance(case, Mapping) or not _text(case.get("id")):
            raise _refuse(code, f"case {index} needs an `id`")
        if case["id"] in seen:
            raise _refuse(code, f"the suite repeats the case id {case['id']!r}")
        seen.add(case["id"])

    found: set[str] = set()
    suite = _redact(dict(raw), found)
    try:
        stored_suite(copy.deepcopy(suite))
    except SuiteEditError as exc:
        raise _refuse(code, f"the suite does not load: {exc.message}") from None
    return suite, found


def _selection(selected_ids: Any) -> list[str]:
    """The requested case ids, de-duplicated, in the order asked for."""
    if selected_ids is None:
        return []
    if isinstance(selected_ids, str | bytes | Mapping) or not isinstance(selected_ids, Iterable):
        raise _refuse(UNKNOWN_CASE, "the selection must be a list of case ids")
    ids = list(selected_ids)
    if not all(isinstance(case_id, str) for case_id in ids):
        raise _refuse(UNKNOWN_CASE, "the selection must be a list of case ids (strings)")
    return list(dict.fromkeys(ids))


def _tags_of(case: Mapping[str, Any]) -> list[str]:
    """The tags a case covers. The loader has no case ``tags``, so this is the ``category``."""
    category = case.get("category")
    return [str(category)] if category else []


def _covered(cases: Iterable[Mapping[str, Any]]) -> set[str]:
    return {tag for case in cases for tag in _tags_of(case)}


def _case_fingerprint(case: Mapping[str, Any]) -> str:
    """What a case asks, not how it is labelled: the same rule as ``suite_fingerprint``."""
    return _digest({key: value for key, value in case.items() if key != "category"})


def _timestamp(created_at: Any) -> str:
    if created_at is None:
        moment = datetime.now(UTC)
    elif isinstance(created_at, datetime):
        moment = created_at.astimezone(UTC) if created_at.tzinfo else created_at.replace(tzinfo=UTC)
    else:
        return str(created_at)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def export_smoke_suite(
    source_suite: Mapping[str, Any],
    selected_ids: Sequence[str],
    *,
    constraints: Mapping[str, Any] | None = None,
    created_at: datetime | str | None = None,
    source_evaluation_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """The smoke suite holding ``selected_ids`` and the report that says how it was chosen.

    Raises :class:`OptimizeExportError`: ``malformed_suite`` when the source does
    not load, ``empty_selection`` when nothing is selected, ``unknown_case`` when
    a selected id is not in the source. ``source_suite`` is not modified.
    """
    source, found = _checked_suite(source_suite)
    wanted = _selection(selected_ids)
    if not wanted:
        raise _refuse(EMPTY_SELECTION, "select at least one case for the smoke suite")
    known = {case["id"] for case in source["cases"]}
    unknown = sorted(case_id for case_id in wanted if case_id not in known)
    if unknown:
        raise _refuse(
            UNKNOWN_CASE,
            "not cases of this suite: " + ", ".join(unknown),
            detail={"unknown": unknown},
        )

    chosen = set(wanted)
    cases = [case for case in source["cases"] if case["id"] in chosen]
    suite = {**source, "name": f"{source['name']}{SMOKE_SUFFIX}", "cases": cases}
    # The smoke suite must load as it stands, and loading it must not reshape it.
    try:
        stored_suite(copy.deepcopy(suite))
    except SuiteEditError as exc:  # pragma: no cover - a subset of a loadable suite loads
        raise _refuse(MALFORMED_SUITE, f"the smoke suite does not load: {exc.message}") from None

    kept_constraints = _redact(dict(constraints or {}), found)
    report = {
        "version": VERSION,
        "kind": KIND,
        "created_at": _timestamp(created_at),
        "source": {
            "name": source["name"],
            "fingerprint": suite_fingerprint({"cases": source["cases"]}),
            "case_fingerprints": {case["id"]: _case_fingerprint(case) for case in source["cases"]},
        },
        "selected_case_ids": [case["id"] for case in cases],
        "covered_tags": sorted(_covered(cases)),
        "constraints": kept_constraints,
        "source_evaluation_ids": [str(item) for item in source_evaluation_ids or []],
        "redacted_keys": sorted(found),
    }
    return {"suite": suite, "report": report}


def source_suite_of(config: Mapping[str, Any]) -> dict[str, Any]:
    """The source suite a stored evaluation ran, in the file's shape, for export or recheck.

    A stored evaluation keeps its suite under ``config.suite`` and the rest of what
    graded it beside it: the rubric, the judge and any panel, and the readiness bar.
    Those are put back as file keys, so the export carries the same grading the
    evaluation used. Raises ``malformed_suite`` when the evaluation kept no suite.
    """
    suite = config.get("suite")
    if not isinstance(suite, Mapping):
        raise _refuse(MALFORMED_SUITE, "this evaluation kept no suite to select cases from")
    source = copy.deepcopy(dict(suite))
    for key in ("rubric", "grader", "panel", "readiness"):
        if config.get(key) not in (None, [], {}):
            source[key] = copy.deepcopy(config[key])
    return source


def comparisons_from_paired(paired: Mapping[str, Any]) -> list[dict[str, Any]]:
    """One comparison per reference/candidate evaluation pair of a paired history (#115).

    Each comparison maps every case to its outcome on the reference and on the
    candidate side, in the shape :func:`recheck_optimization_report` reads.
    """
    rows = paired.get("cases") or []
    comparisons: list[dict[str, Any]] = []
    for reference_id in paired.get("reference_evaluations") or []:
        for candidate_id in paired.get("candidate_evaluations") or []:
            reference: dict[str, str] = {}
            candidate: dict[str, str] = {}
            for row in rows:
                for side, evaluation_id, into in (
                    ("reference", reference_id, reference),
                    ("candidate", candidate_id, candidate),
                ):
                    outcome = next(
                        (o for o in row.get(side) or [] if o.get("evaluation_id") == evaluation_id),
                        None,
                    )
                    if outcome is not None:
                        into[row["id"]] = outcome.get("outcome")
            comparisons.append(
                {
                    "id": f"{reference_id} vs {candidate_id}",
                    "reference": reference,
                    "candidate": candidate,
                }
            )
    return comparisons


def _checked_report(report: Any) -> None:
    """Raise unless ``report`` is an optimization report this build can read."""
    if not isinstance(report, Mapping):
        raise _refuse(MALFORMED_REPORT, "an optimization report is a JSON object")
    if report.get("kind") != KIND:
        raise _refuse(MALFORMED_REPORT, f"not an optimization report (kind {report.get('kind')!r})")
    if "version" not in report:
        raise _refuse(MALFORMED_REPORT, "the report has no version")
    version = report["version"]
    if isinstance(version, bool):
        raise _refuse(MALFORMED_REPORT, "the report's version must be a number")
    if version != VERSION:
        raise _refuse(
            UNSUPPORTED_REPORT_VERSION,
            f"report version {version!r} is not supported; this build reads version {VERSION}",
            detail={"version": version, "supported": VERSION},
        )
    missing = [key for key in REPORT_KEYS if key not in report]
    if missing:
        raise _refuse(MALFORMED_REPORT, "the report is missing: " + ", ".join(missing))
    selected = report["selected_case_ids"]
    if (
        not isinstance(selected, list)
        or not selected
        or not all(isinstance(case_id, str) for case_id in selected)
        or len(set(selected)) != len(selected)
    ):
        raise _refuse(MALFORMED_REPORT, "selected_case_ids must be a list of distinct case ids")
    if not isinstance(report["source"], Mapping):
        raise _refuse(MALFORMED_REPORT, "source must be an object")
    fingerprints = report["source"].get("case_fingerprints")
    if fingerprints is not None and not isinstance(fingerprints, Mapping):
        raise _refuse(MALFORMED_REPORT, "source.case_fingerprints must be an object")
    constraints = report["constraints"]
    if not isinstance(constraints, Mapping):
        raise _refuse(MALFORMED_REPORT, "constraints must be an object")
    required = constraints.get("required_tags")
    if required is not None and not (
        isinstance(required, list) and all(isinstance(tag, str) for tag in required)
    ):
        raise _refuse(MALFORMED_REPORT, "constraints.required_tags must be a list of tags")
    if not isinstance(report["covered_tags"], list) or not isinstance(
        report["source_evaluation_ids"], list
    ):
        raise _refuse(MALFORMED_REPORT, "covered_tags and source_evaluation_ids must be lists")


def _catches(comparison: Mapping[str, Any], case_id: str) -> bool:
    """A case catches a comparison when its reference passed and its candidate failed."""

    def outcome(side: str) -> Any:
        value = (comparison.get(side) or {}).get(case_id)
        return value.get("outcome") if isinstance(value, Mapping) else value

    return outcome("reference") == "passed" and outcome("candidate") == "failed"


def recheck_optimization_report(
    report: Mapping[str, Any],
    current_suite: Mapping[str, Any],
    *,
    new_comparisons: Iterable[Mapping[str, Any]] = (),
    required_tags: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Compare ``report`` with the source suite as it is now, and say what has drifted.

    ``current_suite`` is the source suite (the full one the report selected from),
    not the smoke suite. ``new_comparisons`` are comparisons made since the report
    (see :func:`nimbus.evals.optimize_backtest`). ``required_tags`` overrides the
    report's ``constraints.required_tags`` when given. Returns ``stale`` (any drift),
    ``refresh_offered`` (the same), ``reasons`` (one per drifted kind),
    ``drift`` (each kind's findings) and ``selected_case_ids``.
    """
    _checked_report(report)
    current, _ = _checked_suite(current_suite)
    now = {case["id"]: case for case in current["cases"]}
    selected = list(report["selected_case_ids"])
    source = report["source"]
    fingerprints = source.get("case_fingerprints") or {}

    present = [case_id for case_id in selected if case_id in now]
    missing = [case_id for case_id in selected if case_id not in now]
    changed = sorted(
        case_id
        for case_id in present
        if case_id in fingerprints and fingerprints[case_id] != _case_fingerprint(now[case_id])
    )

    configuration = []
    if not _text(source.get("name")):
        configuration.append("source.name")
    if not _text(source.get("fingerprint")):
        configuration.append("source.fingerprint")
    configuration += [
        f"source.case_fingerprints.{case_id}" for case_id in selected if case_id not in fingerprints
    ]

    if required_tags is None:
        required = list(report["constraints"].get("required_tags") or [])
    else:
        required = list(required_tags)
    covered = _covered(now[case_id] for case_id in present)
    lost = sorted({tag for tag in required if tag not in covered})

    kept = set(present)
    newly_missed: list[Any] = []
    for comparison in new_comparisons:
        if not isinstance(comparison, Mapping):
            raise _refuse(MALFORMED_REPORT, "each new comparison must be an object")
        regressing = {case_id for case_id in now if _catches(comparison, case_id)}
        if regressing and not regressing & kept:
            newly_missed.append(comparison.get("id"))

    drift = {
        "changed_cases": changed,
        "missing_cases": missing,
        "lost_tag_coverage": lost,
        "newly_missed_regressions": newly_missed,
        "missing_source_configuration": configuration,
    }
    messages = {
        "changed_cases": "selected cases changed since the report: ",
        "missing_cases": "selected cases are no longer in the suite: ",
        "lost_tag_coverage": "required tags are no longer covered: ",
        "newly_missed_regressions": "new comparisons show regressions no selected case catches: ",
        "missing_source_configuration": "the report does not record its source: ",
    }
    reasons = [
        {"code": code, "message": messages[code] + ", ".join(str(item) for item in items)}
        for code, items in drift.items()
        if items
    ]
    stale = bool(reasons)
    return {
        "stale": stale,
        "refresh_offered": stale,
        "reasons": reasons,
        "drift": drift,
        "selected_case_ids": selected,
    }
