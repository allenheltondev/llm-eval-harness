"""Per-case reliability for suite optimization (#116).

Pure functions over paired comparison records: no reads, no model calls, JSON
out. :func:`summarize_case_reliability` is the one core that any API, web UI or
CLI caller should use, so they all mean the same thing by a number (#113).

Inputs
------
``cases`` define the rows: ``{id, tags?, category?, critical?}``. Observations
for ids the suite does not define are ignored.

Each comparison is one reference run paired with one candidate run of the same
suite: ``{id, ts, reference: {case_id: outcome}, candidate: {case_id: outcome},
usage?: {case_id: {cost_usd, duration_s}}, repeats?: {case_id: {reference:
[outcome], candidate: [outcome]}}, failure_reasons?: {case_id: str}, user?}``.

An outcome is ``passed``, ``failed``, ``error`` or ``judge_error``. An absent
(or ``None``) outcome is ``missing``. An unrecognised outcome is not a verdict,
so it counts as ``error``, the same rule :mod:`nimbus.evals.optimize_history`
applies.

Definitions
-----------
* **Verdict**: ``passed`` or ``failed``. Pass rates use verdicts only, so an
  error or a missing result never counts as a pass or a fail.
* **Paired**: a case has a verdict on both arms in the same comparison.
* **Regression**: in one comparison the reference passed and the candidate
  failed. ``regressions.caught`` counts a case's regressions. ``unique`` counts
  the ones no other retained case also caught. ``totals.regressions`` counts
  each comparison once, however many cases caught in it.
* **Overlap**: for two cases, only comparisons where both are paired count
  (the shared denominator). ``both_caught``, ``only_left`` and ``only_right``
  split those comparisons by which case regressed. ``jaccard`` is
  ``both_caught / (both_caught + only_left + only_right)``, or ``None`` when
  neither case regressed.
* **Repeat disagreement**: within one arm of one comparison, two or more
  verdicts that are not all the same. The observations are the arm sets with
  at least two verdicts.
* **Cost and duration**: a comparison with no usage, or with a usage value that
  is not a finite non-negative number, is *missing*. It is never counted as 0 or
  free. ``denominator + missing`` equals the retained comparisons.
* **Evidence**: ``comparisons`` counts retained comparisons in which the case
  has an observation on at least one arm. ``errors`` and ``missing`` count arm
  observations (at most two per comparison). A case with ``paired < 3`` is
  ``low_evidence``.

Restricted history: when ``viewer_user`` is set and a comparison records a
different ``user``, it is excluded as ``restricted``, with no id and no outcome
leaked. A comparison without a recorded owner is not restricted, the same rule
as the optimize-history selection.

Failure reasons are redacted before they are grouped: values of keys such as
``api_key``, ``Authorization``, ``password`` and ``token``, bare ``Bearer``
tokens and common key shapes never appear in the output.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from typing import Any

from nimbus.errors import AppError

VERDICTS = ("passed", "failed")
ERROR_OUTCOMES = ("error", "judge_error")

#: Sort keys for the case table, in the order the UI offers them.
SORT_KEYS = ("id", "candidate_pass_rate", "regressions_caught", "cost_mean", "evidence")

#: Paired observations below which a case's evidence is called low.
LOW_EVIDENCE_PAIRED = 3

#: Exclusion reasons.
REASONS = ("restricted", "malformed")

_REDACTED = "[REDACTED]"


class OptimizeReliabilityError(AppError):
    """A reliability request that cannot be answered as asked, and why."""

    status_code = 400
    code = "optimize_reliability_failed"


# --------------------------------------------------------------------------- #
# Redaction
# --------------------------------------------------------------------------- #

_SECRET_KEY = (
    r"(?:api[_-]?key|x-api-key|access[_-]?key|secret[_-]?key|secret|password|passwd|pwd"
    r"|authorization|(?:[a-z]+[_-])?token)"
)

# ``key: value`` / ``key=value`` / ``"key": "value"``. The value is a quoted
# string, or an unquoted run that may begin with a Bearer/Basic scheme.
_KEYED_SECRET = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])"
    r"(?P<key>[\"']?" + _SECRET_KEY + r"[\"']?\s*[:=]\s*)"
    r"(?P<value>\"[^\"]*\"|'[^']*'|(?:(?:Bearer|Basic)\s+)?[^\s,;&\"')}\]]+)"
)
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_KEY_SHAPES = re.compile(r"\bsk-[A-Za-z0-9_-]{12,}|\bAKIA[0-9A-Z]{16}\b")


def redact(text: str) -> str:
    """Return ``text`` with secret values replaced by ``[REDACTED]``."""
    text = _KEYED_SECRET.sub(lambda m: m.group("key") + _REDACTED, text)
    text = _BEARER.sub("Bearer " + _REDACTED, text)
    return _KEY_SHAPES.sub(_REDACTED, text)


def _pattern(reason: Any) -> str:
    """A failure reason as a grouping key: whitespace collapsed, secrets redacted."""
    return redact(" ".join(str(reason).split()))


# --------------------------------------------------------------------------- #
# Input normalisation
# --------------------------------------------------------------------------- #


def _outcome(value: Any) -> str:
    """``missing``, ``passed``, ``failed`` or ``error`` for one arm's outcome."""
    if value is None:
        return "missing"
    if value in VERDICTS:
        return value
    return "error"


def _by_case(mapping: Any) -> dict[str, Any]:
    if not isinstance(mapping, Mapping):
        return {}
    return {str(key): value for key, value in mapping.items()}


def _number(value: Any) -> float | None:
    """A usage value as a float, or ``None`` when it is not a real measurement."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) and number >= 0 else None


def _case_definitions(cases: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    definitions: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in cases:
        if not isinstance(raw, Mapping) or raw.get("id") in (None, ""):
            raise OptimizeReliabilityError(
                "Every case needs an id", code="reliability_case_without_id"
            )
        case_id = str(raw["id"])
        if case_id in seen:
            raise OptimizeReliabilityError(
                f"Case id {case_id!r} appears more than once",
                detail={"case_id": case_id},
                code="reliability_duplicate_case",
            )
        seen.add(case_id)
        tags = raw.get("tags")
        definitions.append(
            {
                "id": case_id,
                "category": raw.get("category"),
                "tags": [str(tag) for tag in tags] if isinstance(tags, list | tuple) else [],
                "critical": bool(raw.get("critical", False)),
            }
        )
    return definitions


def _retain(
    comparisons: Iterable[Any], viewer_user: str | None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split comparisons into retained (normalised) and excluded (with a reason)."""
    retained: list[dict[str, Any]] = []
    exclusions: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in comparisons:
        if isinstance(raw, Mapping):
            owner = raw.get("user")
            if viewer_user is not None and owner is not None and owner != viewer_user:
                # No id and no outcome: the fact that another user's record exists is all.
                exclusions.append(
                    {
                        "evaluation_id": None,
                        "reason": "restricted",
                        "message": "Recorded by another user; its history is not shown.",
                    }
                )
                continue
        comparison_id = raw.get("id") if isinstance(raw, Mapping) else None
        has_id = comparison_id not in (None, "")
        if not has_id or str(comparison_id) in seen:
            exclusions.append(
                {
                    "evaluation_id": str(comparison_id) if has_id else None,
                    "reason": "malformed",
                    "message": "Comparison has no usable id, or repeats one already read.",
                }
            )
            continue
        seen.add(str(comparison_id))
        retained.append(
            {
                "id": str(comparison_id),
                "ts": str(raw.get("ts") or ""),
                "reference": _by_case(raw.get("reference")),
                "candidate": _by_case(raw.get("candidate")),
                "usage": _by_case(raw.get("usage")),
                "repeats": _by_case(raw.get("repeats")),
                "failure_reasons": _by_case(raw.get("failure_reasons")),
            }
        )
    retained.sort(key=lambda item: (item["ts"], item["id"]))
    return retained, exclusions


# --------------------------------------------------------------------------- #
# Per-case measures
# --------------------------------------------------------------------------- #


def _rate(passed: int, denominator: int) -> float | None:
    return passed / denominator if denominator else None


def _arm_rate(verdicts: list[str]) -> dict[str, Any]:
    passed = sum(1 for verdict in verdicts if verdict == "passed")
    return {"passed": passed, "denominator": len(verdicts), "rate": _rate(passed, len(verdicts))}


def _repeat_sets(value: Any) -> list[list[str]]:
    """Per-arm verdict lists from one case's repeats, for the arms that have them."""
    if not isinstance(value, Mapping):
        return []
    sets = []
    for arm in ("reference", "candidate"):
        outcomes = value.get(arm)
        if isinstance(outcomes, list | tuple):
            verdicts = [v for v in (_outcome(o) for o in outcomes) if v in VERDICTS]
            sets.append(verdicts)
    return sets


def _usage(comparisons: list[dict[str, Any]], case_id: str, field: str) -> dict[str, Any]:
    """Total and mean of one usage field over the comparisons where it is known."""
    known: list[float] = []
    for comparison in comparisons:
        record = comparison["usage"].get(case_id)
        value = _number(record.get(field)) if isinstance(record, Mapping) else None
        if value is not None:
            known.append(value)
    total = sum(known) if known else None
    return {
        "total": total,
        "mean": total / len(known) if known else None,
        "denominator": len(known),
        "missing": len(comparisons) - len(known),
    }


def _case_row(
    definition: dict[str, Any],
    comparisons: list[dict[str, Any]],
    caught_by: list[set[str]],
    paired_by: list[set[str]],
) -> dict[str, Any]:
    case_id = definition["id"]
    reference_verdicts: list[str] = []
    candidate_verdicts: list[str] = []
    observed = errors = missing = paired = caught_comparisons = unique_comparisons = 0
    caught_ids: list[str] = []
    unique_ids: list[str] = []
    disagreements = observations = 0
    patterns: dict[str, list[str]] = {}

    for index, comparison in enumerate(comparisons):
        reference = _outcome(comparison["reference"].get(case_id))
        candidate = _outcome(comparison["candidate"].get(case_id))
        arms = (reference, candidate)
        errors += sum(1 for arm in arms if arm == "error")
        missing += sum(1 for arm in arms if arm == "missing")
        if any(arm != "missing" for arm in arms):
            observed += 1
        if reference in VERDICTS:
            reference_verdicts.append(reference)
        if candidate in VERDICTS:
            candidate_verdicts.append(candidate)
        if case_id in paired_by[index]:
            paired += 1
        if case_id in caught_by[index]:
            caught_comparisons += 1
            caught_ids.append(comparison["id"])
            if len(caught_by[index]) == 1:
                unique_comparisons += 1
                unique_ids.append(comparison["id"])

        for verdicts in _repeat_sets(comparison["repeats"].get(case_id)):
            if len(verdicts) >= 2:
                observations += 1
                if len(set(verdicts)) > 1:
                    disagreements += 1

        reason = comparison["failure_reasons"].get(case_id)
        if reason is not None and _pattern(reason):
            patterns.setdefault(_pattern(reason), []).append(comparison["id"])

    reference_rate = _arm_rate(reference_verdicts)
    candidate_rate = _arm_rate(candidate_verdicts)
    arm_difference = (
        candidate_rate["rate"] - reference_rate["rate"]
        if candidate_rate["rate"] is not None and reference_rate["rate"] is not None
        else None
    )

    failure_patterns = [
        {"pattern": pattern, "count": len(ids), "comparison_ids": ids}
        for pattern, ids in patterns.items()
    ]
    failure_patterns.sort(key=lambda item: (-item["count"], item["pattern"]))

    return {
        "id": case_id,
        "category": definition["category"],
        "tags": list(definition["tags"]),
        "critical": definition["critical"],
        "evidence": {
            "comparisons": observed,
            "paired": paired,
            "reference": len(reference_verdicts),
            "candidate": len(candidate_verdicts),
            "errors": errors,
            "missing": missing,
            "low_evidence": paired < LOW_EVIDENCE_PAIRED,
        },
        "pass_rate": {"reference": reference_rate, "candidate": candidate_rate},
        "arm_difference": arm_difference,
        "repeat_disagreement": {
            "disagreements": disagreements,
            "observations": observations,
            "rate": _rate(disagreements, observations),
        },
        "cost": _usage(comparisons, case_id, "cost_usd"),
        "duration": _usage(comparisons, case_id, "duration_s"),
        "regressions": {
            "caught": caught_comparisons,
            "unique": unique_comparisons,
            "comparison_ids": caught_ids,
            "unique_comparison_ids": unique_ids,
        },
        "failure_patterns": failure_patterns,
    }


def _overlap(
    case_ids: list[str], paired_by: list[set[str]], caught_by: list[set[str]]
) -> list[dict[str, Any]]:
    pairs: list[dict[str, Any]] = []
    for position, left in enumerate(case_ids):
        for right in case_ids[position + 1 :]:
            shared = both = only_left = only_right = 0
            for paired, caught in zip(paired_by, caught_by, strict=True):
                if left in paired and right in paired:
                    shared += 1
                    in_left, in_right = left in caught, right in caught
                    if in_left and in_right:
                        both += 1
                    elif in_left:
                        only_left += 1
                    elif in_right:
                        only_right += 1
            union = both + only_left + only_right
            pairs.append(
                {
                    "left": left,
                    "right": right,
                    "shared_denominator": shared,
                    "both_caught": both,
                    "only_left": only_left,
                    "only_right": only_right,
                    "jaccard": both / union if union else None,
                }
            )
    return pairs


def _sort_value(row: dict[str, Any], sort_by: str) -> Any:
    if sort_by == "candidate_pass_rate":
        return row["pass_rate"]["candidate"]["rate"]
    if sort_by == "regressions_caught":
        return row["regressions"]["caught"]
    if sort_by == "cost_mean":
        return row["cost"]["mean"]
    if sort_by == "evidence":
        return row["evidence"]["paired"]
    return row["id"]


def _sorted_rows(
    rows: list[dict[str, Any]], sort_by: str, descending: bool
) -> list[dict[str, Any]]:
    # Ids break ties in ascending order; the stable sort keeps that under
    # ``reverse``. Rows without a value (``None``) go last in either direction.
    ordered = sorted(rows, key=lambda row: row["id"])
    present = [row for row in ordered if _sort_value(row, sort_by) is not None]
    absent = [row for row in ordered if _sort_value(row, sort_by) is None]
    present.sort(key=lambda row: _sort_value(row, sort_by), reverse=descending)
    return present + absent


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def summarize_case_reliability(
    comparisons: list[Mapping[str, Any]],
    *,
    cases: list[Mapping[str, Any]],
    sort_by: str = "id",
    descending: bool = False,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """Per-case reliability, pairwise overlap and totals over ``comparisons``.

    Returns ``cases`` (rows sorted by ``sort_by``), ``overlap`` (one entry per
    pair of cases, in id order), ``exclusions`` (with a reason each), ``sort``
    and ``totals``. Raises :class:`OptimizeReliabilityError` for an unknown
    ``sort_by``, a case without an id, or a duplicated case id.
    """
    if sort_by not in SORT_KEYS:
        raise OptimizeReliabilityError(
            f"Unknown sort {sort_by!r}; choose one of {', '.join(SORT_KEYS)}",
            detail={"sort_by": sort_by, "allowed": list(SORT_KEYS)},
            code="reliability_unknown_sort",
        )
    definitions = _case_definitions(cases)
    retained, exclusions = _retain(comparisons, viewer_user)

    # Per retained comparison: the cases paired on both arms, and the cases
    # that regressed. Both are computed once and shared by rows and overlap.
    case_ids = sorted(definition["id"] for definition in definitions)
    paired_by: list[set[str]] = []
    caught_by: list[set[str]] = []
    for comparison in retained:
        paired: set[str] = set()
        caught: set[str] = set()
        for case_id in case_ids:
            reference = _outcome(comparison["reference"].get(case_id))
            candidate = _outcome(comparison["candidate"].get(case_id))
            if reference in VERDICTS and candidate in VERDICTS:
                paired.add(case_id)
            if reference == "passed" and candidate == "failed":
                caught.add(case_id)
        paired_by.append(paired)
        caught_by.append(caught)

    rows = [_case_row(definition, retained, caught_by, paired_by) for definition in definitions]
    comparisons_with_regression = sum(1 for caught in caught_by if caught)
    return {
        "cases": _sorted_rows(rows, sort_by, descending),
        "overlap": _overlap(case_ids, paired_by, caught_by),
        "exclusions": exclusions,
        "sort": {"by": sort_by, "descending": descending},
        "totals": {
            "cases": len(definitions),
            "comparisons": len(retained) + len(exclusions),
            "retained": len(retained),
            "excluded": len(exclusions),
            # One per comparison, however many retained cases caught in it.
            "regressions": comparisons_with_regression,
            "low_evidence_cases": sum(1 for row in rows if row["evidence"]["low_evidence"]),
        },
    }
