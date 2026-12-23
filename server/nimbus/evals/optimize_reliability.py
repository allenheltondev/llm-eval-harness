"""Case reliability, overlap and cost for suite optimization (#116).

Pure functions over paired reference/candidate comparisons: no reads, no model
calls. The router loads the comparisons and hands them here, so the UI, the
API and any CLI caller mean the same thing by "reliable", "regression" and
"overlap".

What a comparison is
--------------------
One paired run of the same cases as two arms: a ``reference`` and a
``candidate``. Each arm maps case id to an outcome -- ``passed``, ``failed``,
``error``, ``judge_error``, or absent entirely (``missing``). A case is
*decided* in an arm when its outcome is ``passed`` or ``failed``; ``error``,
``judge_error`` and ``missing`` are never counted as a verdict either way.

A comparison may also carry per-case ``usage`` (``cost_usd``, ``duration_s``),
per-case ``repeats`` (each arm's list of per-repeat outcomes) and
``failure_reasons`` (the judge's reason strings for failed cases). Usage that
is absent is *missing*, never zero: an unknown cost is not free.

Regressions
-----------
A **regression** is a paired reference ``passed`` and candidate ``failed`` on
the same case in the same comparison. A case *catches* a regression when it is
the case the regression happened on; the suite-level ``totals.regressions``
counts one detection per comparison when any retained case catches it, so a
comparison with three regressed cases still counts once.

Overlap
-------
Two cases *overlap* when they are caught together: in the comparisons where
both are decided in both arms (the shared paired observations), how often is
one caught exactly when the other is? The overlap report gives the shared
denominator and the Jaccard index of the two cases' regression sets, or
``None`` when there is nothing shared to compare.

Restricted comparisons
----------------------
When the viewer is a signed-in user (``viewer_user``) and a comparison
records a different owner (``user``), it is excluded as ``restricted`` with no
id or outcome leaked -- existence is all that is reported.

Failure-pattern redaction
-------------------------
Failure-reason strings can quote secrets (API keys, ``Authorization``
headers, passwords, tokens). Every pattern is redacted before it is returned:
the value half of any ``key: value`` / ``key=value`` pair whose key names a
secret is replaced with ``***``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from nimbus.errors import AppError

#: Outcomes that mean the arm answered and was scored, one way or the other.
_DECIDED = ("passed", "failed")

#: Outcomes that mean the arm did not produce a verdict.
_UNDECIDED = ("error", "judge_error", "missing")

#: Keys whose value half is a secret and is redacted from failure reasons.
_SECRET_KEY = re.compile(
    r"(api[_-]?key|authorization|password|passwd|token|secret|api[_-]?secret|access[_-]?key|"
    r"private[_-]?key|credential)",
    re.IGNORECASE,
)

#: A ``key: value`` or ``key=value`` pair. The value is either a ``Bearer``
#: token (two words) or a single token running to a comma / semicolon /
#: whitespace boundary.
_SECRET_PAIR = re.compile(
    r"((?:api[_-]?key|authorization|password|passwd|token|secret|api[_-]?secret|"
    r"access[_-]?key|private[_-]?key|credential)\s*[:=]\s*)"
    r"(Bearer\s+[^\s,;]+|[^\s,;]+)",
    re.IGNORECASE,
)

#: Minimum paired observations before a case's pass rate is called evidence.
LOW_EVIDENCE_PAIRED = 3

#: ``sort_by`` values, in the order the UI offers them.
SORT_BY = ("id", "candidate_pass_rate", "regressions_caught", "cost_mean", "evidence")


class OptimizeReliabilityError(AppError):
    """A reliability request that cannot be answered as asked, and why."""

    status_code = 400
    code = "optimize_reliability_failed"


def _outcome(mapping: Mapping[str, Any] | None, case_id: str) -> str:
    """One case's outcome in one arm: the stored value, else ``missing``."""
    if not isinstance(mapping, Mapping):
        return "missing"
    value = mapping.get(case_id)
    if value in _DECIDED or value in _UNDECIDED:
        return str(value)
    # A value this version does not know is not a verdict either way.
    return "error" if value is not None else "missing"


def _redact(text: str) -> str:
    """Replace the value half of any secret-looking ``key: value`` pair."""
    return _SECRET_PAIR.sub(lambda match: match.group(1) + "***", text)


def _rate(passed: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return round(passed / denominator, 4)


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 4)


def _sum_or_none(values: list[float]) -> float | None:
    if not values:
        return None
    return round(sum(values), 4)


def _sort_key(case: Mapping[str, Any], sort_by: str) -> Any:
    """The key ``sort_by`` orders cases by; ``None`` sorts last either way."""
    if sort_by == "id":
        return case["id"]
    if sort_by == "candidate_pass_rate":
        rate = case["pass_rate"]["candidate"]["rate"]
        return (rate is None, -(rate or 0.0))
    if sort_by == "regressions_caught":
        return -case["regressions"]["caught"]
    if sort_by == "cost_mean":
        mean = case["cost"]["mean"]
        return (mean is None, mean if mean is not None else 0.0)
    if sort_by == "evidence":
        return -case["evidence"]["paired"]
    raise OptimizeReliabilityError(
        f"Unknown sort_by {sort_by!r}; expected one of {', '.join(SORT_BY)}",
        detail={"sort_by": sort_by, "expected": list(SORT_BY)},
        code="optimize_bad_sort",
    )


def summarize_case_reliability(
    comparisons: list[dict[str, Any]],
    *,
    cases: list[dict[str, Any]],
    sort_by: str = "id",
    descending: bool = False,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """Summarize per-case reliability, overlap and cost over paired comparisons.

    ``comparisons`` is a list of ``{id, ts, reference, candidate, usage?,
    repeats?, failure_reasons?, user?}`` dicts; ``reference`` and ``candidate``
    map case id to outcome (``passed``/``failed``/``error``/``judge_error``,
    absent = missing). ``cases`` is the suite's case list
    ``[{id, tags?, category?, critical?}]``.

    Returns ``{cases, overlap, exclusions, sort, totals}``:

    - ``cases``: one row per suite case, sorted by ``sort_by`` (``descending``
      reverses), each with its evidence counts, per-arm pass rates, arm
      difference, repeat disagreement, cost/duration, regressions caught and
      redacted failure patterns.
    - ``overlap``: one entry per case pair, computed only on the comparisons
      where both cases are decided in both arms.
    - ``exclusions``: comparisons left out, each with a reason; a comparison
      recorded by another user is ``restricted`` with no id leaked.
    - ``sort``: what the rows are sorted by and in which direction.
    - ``totals``: suite-level counts; ``regressions`` counts one detection per
      comparison when any retained case catches it.
    """
    if sort_by not in SORT_BY:
        raise OptimizeReliabilityError(
            f"Unknown sort_by {sort_by!r}; expected one of {', '.join(SORT_BY)}",
            detail={"sort_by": sort_by, "expected": list(SORT_BY)},
            code="optimize_bad_sort",
        )

    case_ids = [str(case["id"]) for case in cases]
    if len(set(case_ids)) != len(case_ids):
        raise OptimizeReliabilityError(
            "Case ids must be unique",
            detail={"case_ids": case_ids},
            code="optimize_duplicate_case",
        )
    known = set(case_ids)
    case_meta = {str(case["id"]): case for case in cases}

    exclusions: list[dict[str, Any]] = []
    retained: list[dict[str, Any]] = []
    for comparison in comparisons:
        owner = comparison.get("user")
        if viewer_user is not None and owner is not None and owner != viewer_user:
            # No id, no outcomes: existence is all that is reported.
            exclusions.append(
                {
                    "comparison_id": None,
                    "reason": "restricted",
                    "message": "Recorded by another user; its outcomes are not shown.",
                }
            )
            continue
        retained.append(comparison)

    # Per-case accumulators, keyed by case id.
    evidence = {
        case_id: {
            "comparisons": 0,
            "paired": 0,
            "reference": 0,
            "candidate": 0,
            "errors": 0,
            "missing": 0,
        }
        for case_id in case_ids
    }
    passed = {
        case_id: {"reference": 0, "candidate": 0} for case_id in case_ids
    }
    decided = {
        case_id: {"reference": 0, "candidate": 0} for case_id in case_ids
    }
    costs: dict[str, list[float]] = {case_id: [] for case_id in case_ids}
    durations: dict[str, list[float]] = {case_id: [] for case_id in case_ids}
    usage_missing = {case_id: 0 for case_id in case_ids}
    disagreements = {case_id: 0 for case_id in case_ids}
    repeat_observations = {case_id: 0 for case_id in case_ids}
    # case_id -> list of (comparison_id, regression?)
    regression_hits: dict[str, list[tuple[str, bool]]] = {case_id: [] for case_id in case_ids}
    # case_id -> pattern -> list of comparison ids
    patterns: dict[str, dict[str, list[str]]] = {case_id: {} for case_id in case_ids}
    # comparison_id -> set of case ids that caught a regression in it
    comparisons_with_regression: dict[str, set[str]] = {}

    for comparison in retained:
        comp_id = str(comparison.get("id") or "")
        reference = comparison.get("reference")
        candidate = comparison.get("candidate")
        usage = comparison.get("usage")
        repeats = comparison.get("repeats")
        failure_reasons = comparison.get("failure_reasons")

        for case_id in case_ids:
            ref_out = _outcome(reference, case_id)
            cand_out = _outcome(candidate, case_id)

            evidence[case_id]["comparisons"] += 1
            if ref_out in _UNDECIDED or cand_out in _UNDECIDED:
                evidence[case_id]["paired"] += 0  # not paired
            else:
                evidence[case_id]["paired"] += 1
            if ref_out in _DECIDED:
                evidence[case_id]["reference"] += 1
                decided[case_id]["reference"] += 1
                if ref_out == "passed":
                    passed[case_id]["reference"] += 1
            if cand_out in _DECIDED:
                evidence[case_id]["candidate"] += 1
                decided[case_id]["candidate"] += 1
                if cand_out == "passed":
                    passed[case_id]["candidate"] += 1
            if ref_out in ("error", "judge_error") or cand_out in ("error", "judge_error"):
                evidence[case_id]["errors"] += 1
            if ref_out == "missing" or cand_out == "missing":
                evidence[case_id]["missing"] += 1

            # Usage: absent is missing, never zero.
            entry = usage.get(case_id) if isinstance(usage, Mapping) else None
            if isinstance(entry, Mapping):
                cost = entry.get("cost_usd")
                duration = entry.get("duration_s")
                if isinstance(cost, int | float) and not isinstance(cost, bool):
                    costs[case_id].append(float(cost))
                else:
                    usage_missing[case_id] += 1
                if isinstance(duration, int | float) and not isinstance(duration, bool):
                    durations[case_id].append(float(duration))
                elif not isinstance(cost, int | float) or isinstance(cost, bool):
                    usage_missing[case_id] += 1
            else:
                usage_missing[case_id] += 1

            # Repeat disagreement: within one arm, do repeats agree?
            rep = repeats.get(case_id) if isinstance(repeats, Mapping) else None
            if isinstance(rep, Mapping):
                for arm in ("reference", "candidate"):
                    outcomes = rep.get(arm)
                    if isinstance(outcomes, list) and len(outcomes) > 1:
                        repeat_observations[case_id] += len(outcomes)
                        first = outcomes[0]
                        if any(o != first for o in outcomes[1:]):
                            disagreements[case_id] += 1

            # Regression: reference passed AND candidate failed, same comparison.
            is_regression = ref_out == "passed" and cand_out == "failed"
            regression_hits[case_id].append((comp_id, is_regression))
            if is_regression:
                comparisons_with_regression.setdefault(comp_id, set()).add(case_id)

            # Failure patterns from the judge's reason strings.
            if isinstance(failure_reasons, Mapping):
                reason = failure_reasons.get(case_id)
                if isinstance(reason, str) and reason:
                    pattern = _redact(reason)
                    patterns[case_id].setdefault(pattern, []).append(comp_id)

    # Build one row per case.
    rows: list[dict[str, Any]] = []
    for case_id in case_ids:
        meta = case_meta[case_id]
        ref_rate = _rate(passed[case_id]["reference"], decided[case_id]["reference"])
        cand_rate = _rate(passed[case_id]["candidate"], decided[case_id]["candidate"])
        arm_diff = (
            round(cand_rate - ref_rate, 4)
            if ref_rate is not None and cand_rate is not None
            else None
        )

        caught_ids = [cid for cid, is_reg in regression_hits[case_id] if is_reg]
        unique_ids = sorted(set(caught_ids))

        case_patterns = [
            {"pattern": pattern, "count": len(ids), "comparison_ids": sorted(set(ids))}
            for pattern, ids in sorted(
                patterns[case_id].items(), key=lambda item: (-len(item[1]), item[0])
            )
        ]

        ev = evidence[case_id]
        row: dict[str, Any] = {
            "id": case_id,
            "tags": list(meta.get("tags") or []),
            "category": meta.get("category"),
            "critical": bool(meta.get("critical")),
            "evidence": {
                "comparisons": ev["comparisons"],
                "paired": ev["paired"],
                "reference": ev["reference"],
                "candidate": ev["candidate"],
                "errors": ev["errors"],
                "missing": ev["missing"],
                "low_evidence": ev["paired"] < LOW_EVIDENCE_PAIRED,
            },
            "pass_rate": {
                "reference": {
                    "passed": passed[case_id]["reference"],
                    "denominator": decided[case_id]["reference"],
                    "rate": ref_rate,
                },
                "candidate": {
                    "passed": passed[case_id]["candidate"],
                    "denominator": decided[case_id]["candidate"],
                    "rate": cand_rate,
                },
            },
            "arm_difference": arm_diff,
            "repeat_disagreement": {
                "disagreements": disagreements[case_id],
                "observations": repeat_observations[case_id],
                "rate": _rate(disagreements[case_id], repeat_observations[case_id]),
            },
            "cost": {
                "total": _sum_or_none(costs[case_id]),
                "mean": _mean(costs[case_id]),
                "denominator": len(costs[case_id]),
                "missing": usage_missing[case_id],
            },
            "duration": {
                "total": _sum_or_none(durations[case_id]),
                "mean": _mean(durations[case_id]),
                "denominator": len(durations[case_id]),
                "missing": usage_missing[case_id],
            },
            "regressions": {
                "caught": len(caught_ids),
                "unique": len(unique_ids),
                "comparison_ids": caught_ids,
                "unique_comparison_ids": unique_ids,
            },
            "failure_patterns": case_patterns,
        }
        rows.append(row)

    # Overlap: per case pair, only on shared paired observations.
    # A comparison is "shared paired" for a case pair when both cases are
    # decided in both arms in that comparison.
    overlap: list[dict[str, Any]] = []
    for i, left_id in enumerate(case_ids):
        for right_id in case_ids[i + 1 :]:
            shared = 0
            both_caught = 0
            only_left = 0
            only_right = 0
            for comparison in retained:
                comp_id = str(comparison.get("id") or "")
                ref = comparison.get("reference")
                cand = comparison.get("candidate")
                left_ref = _outcome(ref, left_id)
                left_cand = _outcome(cand, left_id)
                right_ref = _outcome(ref, right_id)
                right_cand = _outcome(cand, right_id)
                # Both cases must be decided in both arms.
                if not (
                    left_ref in _DECIDED
                    and left_cand in _DECIDED
                    and right_ref in _DECIDED
                    and right_cand in _DECIDED
                ):
                    continue
                shared += 1
                left_reg = left_ref == "passed" and left_cand == "failed"
                right_reg = right_ref == "passed" and right_cand == "failed"
                if left_reg and right_reg:
                    both_caught += 1
                elif left_reg:
                    only_left += 1
                elif right_reg:
                    only_right += 1
            union = both_caught + only_left + only_right
            overlap.append(
                {
                    "left": left_id,
                    "right": right_id,
                    "shared_denominator": shared,
                    "both_caught": both_caught,
                    "only_left": only_left,
                    "only_right": only_right,
                    "jaccard": _rate(both_caught, union) if union > 0 else None,
                }
            )

    # Sort the rows.
    rows.sort(key=lambda row: _sort_key(row, sort_by), reverse=descending)

    totals = {
        "comparisons": len(retained),
        "cases": len(case_ids),
        "regressions": len(comparisons_with_regression),
        "excluded": len(exclusions),
    }

    return {
        "cases": rows,
        "overlap": overlap,
        "exclusions": exclusions,
        "sort": {"sort_by": sort_by, "descending": descending},
        "totals": totals,
    }
