"""Per-case reliability summary for suite optimization (#116).

Pure functions over comparison records: no reads, no model calls. The router
hands stored comparisons here, so the UI, the API and any CLI caller mean the
same thing by "reliable".

What a comparison is
--------------------
One head-to-head run of the same cases under two arms: a ``reference`` and a
``candidate``. Each arm maps case id to an outcome -- ``passed``, ``failed``,
``error``, ``judge_error``, or absent (``missing``). A comparison may also
carry per-case ``usage`` (estimated ``cost_usd`` and ``duration_s``), per-case
``repeats`` (the outcome of each repeat for each arm), and per-case
``failure_reasons`` (the judge's reason text when the candidate failed).

A *regression* is a paired observation where the reference passed and the
candidate failed in the same comparison. One detection per comparison: when
several cases regress in one comparison, the comparison still counts once in
``totals.regressions``.

Outcomes keep the distinctions that a pass rate would blur:

* ``missing`` -- the case has no result for that arm in that comparison;
* ``error`` / ``judge_error`` -- the case did not produce a scored answer;
* ``failed`` -- the case was scored and did not pass;
* ``passed`` -- the case was scored and passed.

Unknown usage is reported as ``missing``, never as zero or free: a model
without a price reports ``null`` cost, and a mean is taken over known values
only.

Restricted comparisons: when the viewer is a signed-in user (``viewer_user``)
and a comparison records a different owner (``user``), it is excluded as
``restricted`` with no id or outcome leaked.

Failure patterns are redacted: api key, Authorization, password and token
values never appear in the output, only the pattern shape.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from nimbus.errors import AppError

#: Outcomes that mean the arm answered and was scored, one way or the other.
_DECIDED = ("passed", "failed")

#: Outcomes that mean the case did not produce a scored answer.
_ERRORS = ("error", "judge_error")

#: A case with fewer paired observations than this is flagged as thin evidence.
LOW_EVIDENCE_PAIRS = 3

#: Sort keys accepted by :func:`summarize_case_reliability`.
SORT_KEYS = (
    "id",
    "candidate_pass_rate",
    "regressions_caught",
    "cost_mean",
    "evidence",
)

#: Sentinel for "no value": sorts after every real value in ascending order.
_INF = float("inf")

# Secret-shaped values that must never appear in failure patterns. The patterns
# below match common secret formats; a match is replaced by a placeholder.
_SECRET_PATTERNS = (
    # API keys: sk-..., pk-..., key-..., etc. (long alphanumeric tokens)
    re.compile(r"\b(sk|pk|key|api|token)[-_][A-Za-z0-9]{16,}\b"),
    # Authorization header values: "Authorization: Bearer <token>"
    re.compile(r"(?i)authorization[:=]\s*bearer\s+\S+"),
    re.compile(r"(?i)authorization[:=]\s*\S+"),
    # Passwords: "password=<value>" or "password: <value>"
    re.compile(r"(?i)password[:=]\s*\S+"),
    # Generic tokens: "token=<value>" or "token: <value>"
    re.compile(r"(?i)token[:=]\s*\S+"),
    # AWS-style access keys
    re.compile(r"\b(AKIA|ASIA)[A-Z0-9]{16}\b"),
)

_SECRET_PLACEHOLDER = "[REDACTED]"


class OptimizeReliabilityError(AppError):
    """A reliability request that cannot be answered as asked, and why."""

    status_code = 400
    code = "optimize_reliability_failed"


def _redact_secrets(text: str) -> str:
    """Replace secret-shaped values in ``text`` with a placeholder."""
    if not isinstance(text, str):
        return text
    redacted = text
    for pattern in _SECRET_PATTERNS:
        redacted = pattern.sub(_SECRET_PLACEHOLDER, redacted)
    return redacted


def _outcome_of(arm: Mapping[str, Any] | None, case_id: str) -> str:
    """One arm's outcome for ``case_id``: passed/failed/error/judge_error/missing."""
    if arm is None:
        return "missing"
    outcome = arm.get(case_id)
    if outcome is None:
        return "missing"
    if outcome in _DECIDED or outcome in _ERRORS:
        return outcome
    # An outcome this version does not know is treated as an error, not a verdict.
    return "error"


def _is_paired(reference: str, candidate: str) -> bool:
    """A pair is decidable when both arms produced a verdict (passed or failed)."""
    return reference in _DECIDED and candidate in _DECIDED


def _is_regression(reference: str, candidate: str) -> bool:
    """A regression: the reference passed and the candidate failed."""
    return reference == "passed" and candidate == "failed"


def _rate(passed: int, denominator: int) -> float | None:
    """A pass rate, or ``None`` when there is no denominator."""
    if denominator <= 0:
        return None
    return round(passed / denominator, 4)


def _mean(values: list[float]) -> float | None:
    """The mean of known values, or ``None`` when there are none."""
    if not values:
        return None
    return round(sum(values) / len(values), 6)


def _sort_key(case: Mapping[str, Any], sort_by: str) -> tuple[Any, ...]:
    """The sort key for one case row under ``sort_by``.

    ``None`` values sort last (largest) so that cases with no data are not
    silently promoted above cases that have it.
    """
    if sort_by == "id":
        return (case["id"],)
    if sort_by == "candidate_pass_rate":
        rate = case["pass_rate"]["candidate"]["rate"]
        return (_INF if rate is None else -rate, case["id"])
    if sort_by == "regressions_caught":
        return (-case["regressions"]["caught"], case["id"])
    if sort_by == "cost_mean":
        mean = case["cost"]["mean"]
        return (_INF if mean is None else mean, case["id"])
    if sort_by == "evidence":
        return (-case["evidence"]["paired"], case["id"])
    raise OptimizeReliabilityError(
        f"Unknown sort_by {sort_by!r}; expected one of {', '.join(SORT_KEYS)}",
        detail={"sort_by": sort_by, "allowed": list(SORT_KEYS)},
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
    """Summarize per-case reliability across head-to-head comparisons.

    ``comparisons`` is a list of comparison records (see the module docstring
    for the shape); ``cases`` is the suite's case definitions. Returns a dict
    with ``cases`` (one row per case, sorted), ``overlap`` (per case pair, on
    shared paired observations), ``exclusions`` (with a reason each), ``sort``
    (the key and direction used) and ``totals``.

    When ``viewer_user`` is set, comparisons recorded by a different user are
    excluded as ``restricted`` without leaking their id or outcomes.
    """
    if sort_by not in SORT_KEYS:
        raise OptimizeReliabilityError(
            f"Unknown sort_by {sort_by!r}; expected one of {', '.join(SORT_KEYS)}",
            detail={"sort_by": sort_by, "allowed": list(SORT_KEYS)},
            code="optimize_bad_sort",
        )

    # Index case definitions by id.
    case_defs: dict[str, dict[str, Any]] = {}
    for case in cases:
        if not isinstance(case, Mapping) or not case.get("id"):
            raise OptimizeReliabilityError(
                "Every case must be a mapping with an id",
                code="optimize_bad_case",
            )
        case_id = str(case["id"])
        if case_id in case_defs:
            raise OptimizeReliabilityError(
                f"Duplicate case id {case_id!r}",
                detail={"case_id": case_id},
                code="optimize_duplicate_case",
            )
        case_defs[case_id] = dict(case)

    exclusions: list[dict[str, Any]] = []

    # Filter comparisons: restricted ones are excluded without leaking identity.
    usable: list[dict[str, Any]] = []
    for comparison in comparisons:
        if not isinstance(comparison, Mapping):
            exclusions.append(
                {
                    "evaluation_id": None,
                    "reason": "malformed",
                    "message": "Comparison is not a mapping.",
                }
            )
            continue
        owner = comparison.get("user")
        if viewer_user is not None and owner is not None and owner != viewer_user:
            # No id, no outcomes: existence is all that is reported.
            exclusions.append(
                {
                    "evaluation_id": None,
                    "reason": "restricted",
                    "message": "Recorded by another user; its history is not shown.",
                }
            )
            continue
        usable.append(dict(comparison))

    # Per-case accumulation. For each case id we track, per comparison, both
    # arms' outcomes so that overlap can be computed on shared paired
    # observations only.
    per_case: dict[str, dict[str, Any]] = {
        case_id: {
            "comparisons": 0,  # comparisons where the case appears in either arm
            "paired": 0,  # comparisons where both arms have a decided verdict
            "reference": {"passed": 0, "failed": 0, "errors": 0, "missing": 0},
            "candidate": {"passed": 0, "failed": 0, "errors": 0, "missing": 0},
            "reference_present": 0,  # comparisons where the reference arm has any outcome
            "candidate_present": 0,  # comparisons where the candidate arm has any outcome
            "cost_values": [],  # known cost_usd values
            "duration_values": [],  # known duration_s values
            "usage_missing": 0,  # comparisons where usage was absent for this case
            "regression_comparisons": set(),  # comparison ids where this case regressed
            "repeat_disagreements": 0,
            "repeat_observations": 0,
            "failure_patterns": {},  # pattern -> set of comparison ids
            # Per-comparison paired status and regression flag, for overlap.
            "paired_in": set(),  # comparison ids where this case was paired
            "regressed_in": set(),  # comparison ids where this case regressed
        }
        for case_id in case_defs
    }

    # Track which comparisons caught at least one regression (for totals).
    regression_comparisons: set[str] = set()

    for comparison in usable:
        comp_id = comparison.get("id")
        if comp_id is None:
            exclusions.append(
                {
                    "evaluation_id": None,
                    "reason": "malformed",
                    "message": "Comparison has no id.",
                }
            )
            continue
        comp_id = str(comp_id)
        reference_arm = comparison.get("reference") or {}
        candidate_arm = comparison.get("candidate") or {}
        usage = comparison.get("usage") or {}
        repeats = comparison.get("repeats") or {}
        failure_reasons = comparison.get("failure_reasons") or {}

        case_has_regression = False
        for case_id in case_defs:
            ref_outcome = _outcome_of(reference_arm, case_id)
            cand_outcome = _outcome_of(candidate_arm, case_id)
            entry = per_case[case_id]

            # Count the comparison if the case appears in either arm.
            if case_id in reference_arm or case_id in candidate_arm:
                entry["comparisons"] += 1

            # Track reference outcomes.
            if ref_outcome in _DECIDED:
                entry["reference"][ref_outcome] += 1
                entry["reference_present"] += 1
            elif ref_outcome in _ERRORS:
                entry["reference"]["errors"] += 1
                entry["reference_present"] += 1
            else:
                entry["reference"]["missing"] += 1

            # Track candidate outcomes.
            if cand_outcome in _DECIDED:
                entry["candidate"][cand_outcome] += 1
                entry["candidate_present"] += 1
            elif cand_outcome in _ERRORS:
                entry["candidate"]["errors"] += 1
                entry["candidate_present"] += 1
            else:
                entry["candidate"]["missing"] += 1

            # Paired: both arms decided.
            paired = _is_paired(ref_outcome, cand_outcome)
            if paired:
                entry["paired"] += 1
                entry["paired_in"].add(comp_id)

            # Regression: reference passed, candidate failed.
            if _is_regression(ref_outcome, cand_outcome):
                entry["regression_comparisons"].add(comp_id)
                entry["regressed_in"].add(comp_id)
                case_has_regression = True

            # Usage: unknown is missing, never zero.
            case_usage = usage.get(case_id) if isinstance(usage, Mapping) else None
            if isinstance(case_usage, Mapping):
                cost = case_usage.get("cost_usd")
                duration = case_usage.get("duration_s")
                if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                    entry["cost_values"].append(float(cost))
                if isinstance(duration, (int, float)) and not isinstance(duration, bool):
                    entry["duration_values"].append(float(duration))
            else:
                entry["usage_missing"] += 1

            # Repeat disagreement: within a comparison, do the arms' repeat
            # outcomes disagree? A disagreement is counted once per comparison
            # per case when the two arms' repeat outcome multisets differ.
            case_repeats = repeats.get(case_id) if isinstance(repeats, Mapping) else None
            if isinstance(case_repeats, Mapping):
                ref_repeats = case_repeats.get("reference") or []
                cand_repeats = case_repeats.get("candidate") or []
                entry["repeat_observations"] += len(ref_repeats) + len(cand_repeats)
                if sorted(ref_repeats) != sorted(cand_repeats):
                    entry["repeat_disagreements"] += 1

            # Failure patterns: redact secrets, count per pattern.
            reason = failure_reasons.get(case_id)
            if isinstance(reason, str) and reason:
                redacted = _redact_secrets(reason)
                # Use the first line as the pattern key; fall back to the whole
                # redacted string when there is no newline.
                pattern = redacted.split("\n")[0].strip() or redacted
                entry["failure_patterns"].setdefault(pattern, set()).add(comp_id)

        if case_has_regression:
            regression_comparisons.add(comp_id)

    # Build per-case rows.
    rows: list[dict[str, Any]] = []
    for case_id, case_def in case_defs.items():
        entry = per_case[case_id]
        ref = entry["reference"]
        cand = entry["candidate"]

        ref_denominator = ref["passed"] + ref["failed"]
        cand_denominator = cand["passed"] + cand["failed"]
        ref_rate = _rate(ref["passed"], ref_denominator)
        cand_rate = _rate(cand["passed"], cand_denominator)

        arm_difference = None
        if ref_rate is not None and cand_rate is not None:
            arm_difference = round(cand_rate - ref_rate, 4)

        cost_total = sum(entry["cost_values"]) if entry["cost_values"] else None
        cost_mean = _mean(entry["cost_values"])
        duration_total = sum(entry["duration_values"]) if entry["duration_values"] else None
        duration_mean = _mean(entry["duration_values"])

        repeat_rate = None
        if entry["repeat_observations"] > 0:
            repeat_rate = round(
                entry["repeat_disagreements"] / entry["repeat_observations"], 4
            )

        failure_patterns = [
            {
                "pattern": pattern,
                "count": len(comp_ids),
                "comparison_ids": sorted(comp_ids),
            }
            for pattern, comp_ids in sorted(
                entry["failure_patterns"].items(), key=lambda kv: (-len(kv[1]), kv[0])
            )
        ]

        regressions_caught = len(entry["regression_comparisons"])
        unique_regressions = len(entry["regression_comparisons"])

        row = {
            "id": case_id,
            "tags": case_def.get("tags") or [],
            "category": case_def.get("category"),
            "critical": bool(case_def.get("critical")),
            "evidence": {
                "comparisons": entry["comparisons"],
                "paired": entry["paired"],
                "reference": entry["reference_present"],
                "candidate": entry["candidate_present"],
                "errors": ref["errors"] + cand["errors"],
                "missing": ref["missing"] + cand["missing"],
                "low_evidence": entry["paired"] < LOW_EVIDENCE_PAIRS,
            },
            "pass_rate": {
                "reference": {
                    "passed": ref["passed"],
                    "denominator": ref_denominator,
                    "rate": ref_rate,
                },
                "candidate": {
                    "passed": cand["passed"],
                    "denominator": cand_denominator,
                    "rate": cand_rate,
                },
            },
            "arm_difference": arm_difference,
            "repeat_disagreement": {
                "disagreements": entry["repeat_disagreements"],
                "observations": entry["repeat_observations"],
                "rate": repeat_rate,
            },
            "cost": {
                "total": round(cost_total, 6) if cost_total is not None else None,
                "mean": cost_mean,
                "denominator": len(entry["cost_values"]),
                "missing": entry["usage_missing"],
            },
            "duration": {
                "total": round(duration_total, 6) if duration_total is not None else None,
                "mean": duration_mean,
                "denominator": len(entry["duration_values"]),
                "missing": entry["usage_missing"],
            },
            "regressions": {
                "caught": regressions_caught,
                "unique": unique_regressions,
                "comparison_ids": sorted(entry["regression_comparisons"]),
                "unique_comparison_ids": sorted(entry["regression_comparisons"]),
            },
            "failure_patterns": failure_patterns,
        }
        rows.append(row)

    # Sort rows.
    rows.sort(key=lambda row: _sort_key(row, sort_by), reverse=descending)

    # Overlap: per case pair, on shared paired observations only.
    # shared_denominator = comparisons where BOTH cases were paired.
    # both_caught = of those, comparisons where BOTH cases regressed.
    # only_left / only_right = of those, comparisons where only one regressed.
    # jaccard = both_caught / (both_caught + only_left + only_right), or None
    # when the shared denominator is zero.
    overlap: list[dict[str, Any]] = []
    case_ids = sorted(case_defs)
    for i, left_id in enumerate(case_ids):
        for right_id in case_ids[i + 1 :]:
            left = per_case[left_id]
            right = per_case[right_id]
            shared_paired = left["paired_in"] & right["paired_in"]
            shared_denominator = len(shared_paired)
            left_reg = left["regressed_in"] & shared_paired
            right_reg = right["regressed_in"] & shared_paired
            both_caught = len(left_reg & right_reg)
            only_left = len(left_reg - right_reg)
            only_right = len(right_reg - left_reg)
            union = both_caught + only_left + only_right
            jaccard = round(both_caught / union, 4) if union else None
            overlap.append(
                {
                    "left": left_id,
                    "right": right_id,
                    "shared_denominator": shared_denominator,
                    "both_caught": both_caught,
                    "only_left": only_left,
                    "only_right": only_right,
                    "jaccard": jaccard,
                }
            )

    totals = {
        "cases": len(case_defs),
        "comparisons": len(usable),
        "regressions": len(regression_comparisons),
        "exclusions": len(exclusions),
    }

    return {
        "cases": rows,
        "overlap": overlap,
        "exclusions": exclusions,
        "sort": {"sort_by": sort_by, "descending": descending},
        "totals": totals,
    }
