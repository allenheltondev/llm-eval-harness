"""Per-case reliability summary for suite optimization (#116).

Pure functions over comparison dicts: no reads, no model calls. The router
builds the comparisons from stored evaluations and hands them here, so the
UI, the API and any CLI caller mean the same thing by "reliable".

What a comparison is
--------------------
One paired observation of the same cases under two arms: a ``reference`` and
a ``candidate``. Each arm maps case id to an outcome -- ``passed``, ``failed``,
``error``, ``judge_error`` -- or omits the case entirely, which means
``missing``. A case with no decided outcome on either side is not evidence of
anything: it is counted as missing, never as a failure.

What reliable means
-------------------
For each case the summary keeps the outcomes apart that a single pass rate
would blur:

* ``evidence`` -- how many comparisons saw the case at all, how many were
  *paired* (both arms produced a decided outcome), and how many errored or
  were missing. Fewer than three paired observations is flagged
  ``low_evidence``: two comparisons cannot distinguish a reliable case from a
  lucky one.
* ``pass_rate`` -- each arm's passed count over its own decided denominator,
  with ``rate`` set to ``None`` when the denominator is zero. A rate over
  decided outcomes only; errors and missing are not failures.
* ``arm_difference`` -- candidate rate minus reference rate, or ``None`` when
  either side has no denominator. Positive means the candidate passes more
  often.
* ``repeat_disagreement`` -- within a comparison's repeats, how often the two
  arms' per-repeat outcomes differed. High disagreement means the case is
  measuring noise, not a stable difference.
* ``cost`` / ``duration`` -- total, mean and how many comparisons reported
  usage. Unknown usage is *missing*, never zero: a case that ran on an
  unpriced model did not cost nothing, it cost nothing *recorded*.
* ``regressions`` -- the comparisons where the reference passed and the
  candidate failed on this case. ``caught`` counts every such comparison,
  ``unique`` counts each comparison once even if several cases regressed in
  it, and the id lists say exactly which comparisons caught it.
* ``failure_patterns`` -- the failure reasons seen for this case, grouped and
  counted, with secrets redacted.

Regressions and overlap
-----------------------
A *regression* is a paired reference ``passed`` and candidate ``failed`` on
the same case in the same comparison. The suite-level ``totals.regressions``
counts one detection per comparison when *any* retained case catches it -- a
comparison where three cases regressed is one regression, not three.

*Overlap* answers a different question: do two cases catch regressions in the
same comparisons, or does each catch its own? It is computed per case pair,
only over the comparisons where **both** cases have a paired observation, so
the denominator is shared and the Jaccard index compares like with like. Two
cases that never appear in the same comparison have no overlap to report.

Restricted history
------------------
When the viewer is a signed-in user (``viewer_user``) and a comparison
records a different owner (``user``), it is excluded as ``restricted`` with no
id or outcome leaked -- the exclusion says only that a record exists and is
not shown.

Secrets
-------
Failure reasons are free text and can carry credentials. Before a reason is
grouped or returned, values of ``api_key``, ``Authorization``, ``password``
and ``token`` fields are redacted, so a reason like
``"auth failed: api_key=sk-123"`` is reported with the value removed.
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

#: Fewer paired observations than this and the case's rates are not trusted.
LOW_EVIDENCE_PAIRED = 3

#: sort_by values, in the order the UI offers them.
SORT_KEYS = ("id", "candidate_pass_rate", "regressions_caught", "cost_mean", "evidence")

#: Field names whose values are secrets and must never appear in output.
#: A ``Bearer <token>`` header value keeps the scheme and redacts the token.
_SECRETFields = re.compile(
    r"(?i)(api[_-]?key|authorization|password|token)(\s*[:=]\s*)(Bearer\s+)?([^\s,;]+)"
)

#: Replacement for a redacted secret value.
_REDACTED = "[REDACTED]"


class OptimizeReliabilityError(AppError):
    """A reliability request that cannot be answered as asked, and why."""

    status_code = 400
    code = "optimize_reliability_failed"


def _redact(text: str) -> str:
    """Remove secret values from a free-text failure reason.

    Matches ``api_key=...``, ``Authorization: ...``, ``password: ...`` and
    ``token=...`` (any separator among ``:``/= and optional whitespace) and
    replaces the value with a placeholder. A ``Bearer <token>`` header value
    keeps the scheme: ``Authorization: Bearer tok`` becomes
    ``Authorization: Bearer [REDACTED]``. The field name is kept so the
    reason still says *what* failed.
    """

    def replace(match: re.Match[str]) -> str:
        field, separator, bearer, _value = match.groups()
        return field + separator + (bearer or "") + _REDACTED

    return _SECRETFields.sub(replace, text)


def _outcome(arm: Mapping[str, Any] | None, case_id: str) -> str:
    """One arm's outcome for a case: decided, error, or missing."""
    if not isinstance(arm, Mapping):
        return "missing"
    value = arm.get(case_id)
    if value in _DECIDED:
        return value
    if value in _ERRORS:
        return "error"
    return "missing"


def _is_paired(ref: str, cand: str) -> bool:
    """Both arms produced a decided outcome for the case in this comparison."""
    return ref in _DECIDED and cand in _DECIDED


def _rate(passed: int, denominator: int) -> float | None:
    """A pass rate, or ``None`` when there is no denominator to divide by."""
    return passed / denominator if denominator else None


def _usage_stats(values: list[float]) -> dict[str, Any]:
    """Total, mean, denominator and missing count for one usage metric.

    ``values`` holds only the comparisons that reported the metric; ``missing``
    is passed separately by the caller as the count of comparisons that did
    not. Unknown usage is missing, never zero.
    """
    total = sum(values) if values else None
    denominator = len(values)
    return {
        "total": total,
        "mean": (total / denominator) if total is not None and denominator else None,
        "denominator": denominator,
    }


def _sort_key(case: Mapping[str, Any], sort_by: str) -> Any:
    """The value to sort a case row by, for one ``sort_by`` key."""
    if sort_by == "id":
        return case["id"]
    if sort_by == "candidate_pass_rate":
        rate = case["pass_rate"]["candidate"]["rate"]
        # Cases with no rate sort last, always.
        return (rate is None, rate if rate is not None else 0.0)
    if sort_by == "regressions_caught":
        return case["regressions"]["caught"]
    if sort_by == "cost_mean":
        mean = case["cost"]["mean"]
        return (mean is None, mean if mean is not None else 0.0)
    if sort_by == "evidence":
        return case["evidence"]["paired"]
    raise OptimizeReliabilityError(
        f"Unknown sort_by {sort_by!r}",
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
    """Summarize per-case reliability across paired reference/candidate comparisons.

    Pure and JSON-able: the same result for the UI, the API and a CLI caller.
    See the module docstring for what each field means.
    """
    if sort_by not in SORT_KEYS:
        raise OptimizeReliabilityError(
            f"Unknown sort_by {sort_by!r}",
            detail={"sort_by": sort_by, "allowed": list(SORT_KEYS)},
            code="optimize_bad_sort",
        )

    # Case definitions by id. A case without an id cannot be tracked.
    case_defs: dict[str, dict[str, Any]] = {}
    for case in cases:
        if not isinstance(case, Mapping) or not case.get("id"):
            continue
        case_id = str(case["id"])
        case_defs[case_id] = {
            "id": case_id,
            "tags": list(case.get("tags") or []),
            "category": case.get("category"),
            "critical": bool(case.get("critical")),
        }

    exclusions: list[dict[str, Any]] = []

    # Per-case accumulators, keyed by case id.
    # Each entry holds the comparisons this case appeared in, with both arms'
    # outcomes, plus usage, repeats and failure reasons.
    observations: dict[str, list[dict[str, Any]]] = {case_id: [] for case_id in case_defs}

    # Suite-level regression detections: one per comparison, when any retained
    # case caught a regression in it.
    regression_comparisons: set[str] = set()

    for comparison in comparisons:
        if not isinstance(comparison, Mapping):
            continue
        comp_id = comparison.get("id")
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

        reference = comparison.get("reference") or {}
        candidate = comparison.get("candidate") or {}
        usage = comparison.get("usage") or {}
        repeats = comparison.get("repeats") or {}
        failure_reasons = comparison.get("failure_reasons") or {}

        # Which cases does this comparison actually speak to? The union of
        # cases named in either arm, restricted to known case definitions.
        touched = {
            case_id
            for case_id in set(reference) | set(candidate)
            if case_id in case_defs
        }

        case_regressed = False
        for case_id in touched:
            ref_out = _outcome(reference, case_id)
            cand_out = _outcome(candidate, case_id)
            paired = _is_paired(ref_out, cand_out)
            regressed = ref_out == "passed" and cand_out == "failed"
            if regressed:
                case_regressed = True
            observations[case_id].append(
                {
                    "comparison_id": comp_id,
                    "reference": ref_out,
                    "candidate": cand_out,
                    "paired": paired,
                    "regressed": regressed,
                    "usage": usage.get(case_id) if isinstance(usage, Mapping) else None,
                    "repeats": repeats.get(case_id) if isinstance(repeats, Mapping) else None,
                    "failure_reason": failure_reasons.get(case_id)
                    if isinstance(failure_reasons, Mapping)
                    else None,
                }
            )
        if case_regressed and comp_id is not None:
            regression_comparisons.add(str(comp_id))

    # Build one summary row per case.
    rows: list[dict[str, Any]] = []
    for case_id, definition in case_defs.items():
        obs = observations[case_id]

        comparisons_seen = len(obs)
        paired_count = sum(1 for o in obs if o["paired"])
        reference_decided = sum(1 for o in obs if o["reference"] in _DECIDED)
        candidate_decided = sum(1 for o in obs if o["candidate"] in _DECIDED)
        errors = sum(1 for o in obs if o["reference"] == "error" or o["candidate"] == "error")
        missing = sum(
            1 for o in obs if o["reference"] == "missing" or o["candidate"] == "missing"
        )

        ref_passed = sum(1 for o in obs if o["reference"] == "passed")
        cand_passed = sum(1 for o in obs if o["candidate"] == "passed")
        ref_rate = _rate(ref_passed, reference_decided)
        cand_rate = _rate(cand_passed, candidate_decided)
        arm_difference = (
            cand_rate - ref_rate
            if cand_rate is not None and ref_rate is not None
            else None
        )

        # Repeat disagreement: within each comparison's repeats for this case,
        # how often did the two arms' per-repeat outcomes differ?
        disagreements = 0
        repeat_observations = 0
        for o in obs:
            rep = o["repeats"]
            if not isinstance(rep, Mapping):
                continue
            ref_repeats = rep.get("reference") or []
            cand_repeats = rep.get("candidate") or []
            for r_ref, r_cand in zip(ref_repeats, cand_repeats, strict=False):
                if r_ref in _DECIDED and r_cand in _DECIDED:
                    repeat_observations += 1
                    if r_ref != r_cand:
                        disagreements += 1
        repeat_rate = (
            disagreements / repeat_observations if repeat_observations else None
        )

        # Usage: cost and duration. Unknown usage is missing, never zero.
        costs = [
            float(u["cost_usd"])
            for o in obs
            if isinstance((u := o["usage"]), Mapping)
            and isinstance(u.get("cost_usd"), int | float)
            and not isinstance(u.get("cost_usd"), bool)
        ]
        durations = [
            float(u["duration_s"])
            for o in obs
            if isinstance((u := o["usage"]), Mapping)
            and isinstance(u.get("duration_s"), int | float)
            and not isinstance(u.get("duration_s"), bool)
        ]
        cost_stats = _usage_stats(costs)
        cost_stats["missing"] = comparisons_seen - len(costs)
        duration_stats = _usage_stats(durations)
        duration_stats["missing"] = comparisons_seen - len(durations)

        # Regressions: comparisons where reference passed and candidate failed.
        regression_ids = [o["comparison_id"] for o in obs if o["regressed"]]
        unique_regression_ids = sorted({str(cid) for cid in regression_ids if cid is not None})

        # Failure patterns: group redacted failure reasons.
        pattern_counts: dict[str, list[Any]] = {}
        for o in obs:
            reason = o["failure_reason"]
            if not isinstance(reason, str) or not reason:
                continue
            pattern = _redact(reason)
            pattern_counts.setdefault(pattern, []).append(o["comparison_id"])
        failure_patterns = [
            {
                "pattern": pattern,
                "count": len(ids),
                "comparison_ids": ids,
            }
            for pattern, ids in sorted(
                pattern_counts.items(), key=lambda item: (-len(item[1]), item[0])
            )
        ]

        rows.append(
            {
                "id": case_id,
                "tags": definition["tags"],
                "category": definition["category"],
                "critical": definition["critical"],
                "evidence": {
                    "comparisons": comparisons_seen,
                    "paired": paired_count,
                    "reference": reference_decided,
                    "candidate": candidate_decided,
                    "errors": errors,
                    "missing": missing,
                    "low_evidence": paired_count < LOW_EVIDENCE_PAIRED,
                },
                "pass_rate": {
                    "reference": {
                        "passed": ref_passed,
                        "denominator": reference_decided,
                        "rate": ref_rate,
                    },
                    "candidate": {
                        "passed": cand_passed,
                        "denominator": candidate_decided,
                        "rate": cand_rate,
                    },
                },
                "arm_difference": arm_difference,
                "repeat_disagreement": {
                    "disagreements": disagreements,
                    "observations": repeat_observations,
                    "rate": repeat_rate,
                },
                "cost": cost_stats,
                "duration": duration_stats,
                "regressions": {
                    "caught": len(regression_ids),
                    "unique": len(unique_regression_ids),
                    "comparison_ids": regression_ids,
                    "unique_comparison_ids": unique_regression_ids,
                },
                "failure_patterns": failure_patterns,
            }
        )

    # Overlap: per case pair, only on comparisons where BOTH cases are paired.
    overlap: list[dict[str, Any]] = []
    case_ids = sorted(case_defs)
    for i, left_id in enumerate(case_ids):
        for right_id in case_ids[i + 1 :]:
            left_obs = {o["comparison_id"]: o for o in observations[left_id] if o["paired"]}
            right_obs = {o["comparison_id"]: o for o in observations[right_id] if o["paired"]}
            shared = set(left_obs) & set(right_obs)
            both_caught = sum(
                1
                for cid in shared
                if left_obs[cid]["regressed"] and right_obs[cid]["regressed"]
            )
            only_left = sum(
                1
                for cid in shared
                if left_obs[cid]["regressed"] and not right_obs[cid]["regressed"]
            )
            only_right = sum(
                1
                for cid in shared
                if right_obs[cid]["regressed"] and not left_obs[cid]["regressed"]
            )
            union = both_caught + only_left + only_right
            overlap.append(
                {
                    "left": left_id,
                    "right": right_id,
                    "shared_denominator": len(shared),
                    "both_caught": both_caught,
                    "only_left": only_left,
                    "only_right": only_right,
                    "jaccard": (both_caught / union) if union else None,
                }
            )

    # Sort the rows. Id ascending first, then a stable sort by the key, so
    # ties always break by id regardless of direction.
    rows.sort(key=lambda row: row["id"])
    rows.sort(key=lambda row: _sort_key(row, sort_by), reverse=descending)

    return {
        "cases": rows,
        "overlap": overlap,
        "exclusions": exclusions,
        "sort": {"sort_by": sort_by, "descending": descending},
        "totals": {
            "cases": len(rows),
            "comparisons": len(
                {o["comparison_id"] for obs in observations.values() for o in obs}
            ),
            "regressions": len(regression_comparisons),
            "low_evidence_cases": sum(1 for row in rows if row["evidence"]["low_evidence"]),
        },
    }
