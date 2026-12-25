"""Per-case reliability, overlap and cost for suite optimization (#116).

Pure functions over paired comparisons: no reads, no model calls, JSON-able
output. The API, the web UI and any CLI caller ask this module the same
questions, so "regression" and "overlap" mean one thing everywhere.

What a comparison is
--------------------
One comparison is one reference observation set and one candidate observation
set for the same cases: in the history path, one reference evaluation paired
with one candidate evaluation (see :func:`comparisons_from_history`). Each
case's outcome in each arm is ``passed``, ``failed``, ``error``, ``judge_error``
or absent (``missing``).

Only ``passed`` and ``failed`` are verdicts. Error and missing outcomes are
never counted as failures, and a rate's denominator is the verdicts only, so
the denominator printed next to every rate says what it was computed over.

Regressions and overlap
-----------------------
A regression is a comparison in which the reference passed a case and the
candidate failed it. A case *catches* a regression in the comparison where it
happens. ``totals.regressions`` counts each comparison once, however many
retained cases catch it; a case's ``unique`` regressions are the comparisons
where it is the only retained case that catches one.

Overlap is computed for each pair of cases, only on the comparisons where both
cases are paired (both arms decided for both). ``jaccard`` is the share of the
comparisons that either case catches which both catch, and it is ``None`` when
neither catches anything.

Cost and duration are per case and per comparison when recorded. An unknown
value is *missing*, never zero: a missing ``cost_usd`` is not a free run.

Restricted comparisons
----------------------
When the viewer is a signed-in user and a comparison records a different owner
(``user``), it is excluded with reason ``restricted``: no id, no outcome, no
count of its cases leaks. Comparisons without an owner are not restricted.

Redaction
---------
Failure reasons are free text from judges and runs. Anything that looks like
an ``api_key``, ``Authorization``, ``password`` or ``token`` value is replaced
with ``[redacted]`` before patterns are grouped, so the value never appears in
output, and neither does a bearer token or a well-known key shape.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from itertools import combinations
from typing import Any

from nimbus.errors import AppError

#: A verdict: the case was scored and either passed or did not.
DECIDED = ("passed", "failed")
#: Present but not a verdict: no answer, or an answer that went unjudged.
NOT_DECIDED = ("error", "judge_error")
#: Outcomes a caller may send. Anything else is treated as ``error``.
OUTCOMES = DECIDED + NOT_DECIDED

#: Sort keys accepted by :func:`summarize_case_reliability`.
SORT_KEYS = ("id", "candidate_pass_rate", "regressions_caught", "cost_mean", "evidence")

#: Fewer paired comparisons than this and a case's rates say little.
LOW_EVIDENCE_PAIRS = 3

#: Longest failure pattern kept, in characters, after redaction.
MAX_PATTERN_CHARS = 240

#: A cross product of reference and candidate evaluations larger than this is
#: refused rather than truncated: a silently cut pair set biases every rate.
MAX_COMPARISONS = 1000

REDACTED = "[redacted]"

_SECRET_NAMES = (
    r"(?:api[_-]?key|apikey|x-api-key|authorization|password|passwd|secret"
    r"|access[_-]?token|auth[_-]?token|token)"
)
# ``key: value``, ``key=value``, ``"key": "value"``: keep the key, drop the value.
# An unquoted value runs to the next delimiter, spaces included, so no word of a
# secret survives.
_ASSIGNED_SECRET = re.compile(
    r"(?i)(" + _SECRET_NAMES + r"\b[\"']?\s*[:=]\s*)"
    r"(?:\"[^\"]*\"|'[^']*'|(?:(?:bearer|basic)\s+)?[^\n,;&}\])]+)"
)
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_KEY_SHAPES = re.compile(
    r"\bsk-[A-Za-z0-9_-]{12,}|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{20,}\b"
)


class ReliabilityError(AppError):
    """A reliability request that cannot be answered as asked, and why."""

    status_code = 400
    code = "optimize_reliability_failed"


def redact(text: str) -> str:
    """``text`` with secret values replaced; the names of the secrets stay."""
    text = _ASSIGNED_SECRET.sub(lambda match: match.group(1) + REDACTED, text)
    text = _BEARER.sub("Bearer " + REDACTED, text)
    return _KEY_SHAPES.sub(REDACTED, text)


def failure_pattern(reason: str) -> str:
    """The grouping key of one failure reason: redacted, whitespace collapsed."""
    text = " ".join(redact(reason).split())
    if len(text) > MAX_PATTERN_CHARS:
        text = text[: MAX_PATTERN_CHARS - 1].rstrip() + "…"
    return text


def _outcome(value: Any) -> str:
    if value is None or value == "missing":
        return "missing"
    if isinstance(value, str) and value in OUTCOMES:
        return value
    # Not a verdict either way, the same rule as nimbus.evals.optimize_history.
    return "error"


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) else None


def _as_list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list | tuple) else []


def _arm(value: Any) -> dict[str, Any]:
    return (
        {str(key): outcome for key, outcome in value.items()} if isinstance(value, Mapping) else {}
    )


def _rate(passed: int, denominator: int) -> float | None:
    return passed / denominator if denominator else None


def _case_definitions(cases: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    definitions: list[dict[str, Any]] = []
    seen: set[str] = set()
    for case in cases:
        if not isinstance(case, Mapping) or not case.get("id"):
            raise ReliabilityError(
                "Every case needs an id", code="optimize_reliability_case_invalid"
            )
        case_id = str(case["id"])
        if case_id in seen:
            raise ReliabilityError(
                f"Case ids must be unique; repeated: {case_id}",
                detail={"case_id": case_id},
                code="optimize_reliability_case_invalid",
            )
        seen.add(case_id)
        category = case.get("category")
        category = category if isinstance(category, str) and category else None
        if isinstance(case.get("tags"), list | tuple):
            tags = [str(tag) for tag in case["tags"]]
        else:
            tags = [category] if category else []
        definitions.append(
            {
                "id": case_id,
                "tags": tags,
                "category": category,
                "critical": bool(case.get("critical")),
            }
        )
    return definitions


def _screen(
    comparisons: Sequence[Mapping[str, Any]], viewer_user: str | None
) -> tuple[list[Mapping[str, Any]], list[dict[str, Any]]]:
    """The comparisons the viewer may see, in time order, and why the rest are out."""
    kept: list[Mapping[str, Any]] = []
    exclusions: list[dict[str, Any]] = []
    seen: set[str] = set()

    def exclude(comparison_id: str | None, reason: str, message: str) -> None:
        exclusions.append({"evaluation_id": comparison_id, "reason": reason, "message": message})

    for raw in comparisons:
        if not isinstance(raw, Mapping):
            exclude(None, "malformed", "The comparison is not a record; it is not counted.")
            continue
        owner = raw.get("user")
        if viewer_user is not None and owner is not None and owner != viewer_user:
            # No id, no outcome, no count: existence is all that is reported.
            exclude(None, "restricted", "Recorded by another user; its results are not shown.")
            continue
        comparison_id = str(raw["id"]) if raw.get("id") else None
        if comparison_id is None or comparison_id in seen:
            exclude(
                comparison_id,
                "malformed",
                "The comparison has no id, or repeats one; it is not counted.",
            )
            continue
        if not isinstance(raw.get("reference"), Mapping) or not isinstance(
            raw.get("candidate"), Mapping
        ):
            exclude(
                comparison_id,
                "malformed",
                "The comparison lacks a reference or candidate record; it is not counted.",
            )
            continue
        seen.add(comparison_id)
        kept.append(raw)
    kept.sort(key=lambda raw: (_timestamp(raw.get("ts")), str(raw["id"])))
    return kept, exclusions


def _timestamp(value: Any) -> str:
    if hasattr(value, "isoformat"):
        return str(value.isoformat())
    return str(value or "")


def _observation(raw: Mapping[str, Any], case_ids: list[str]) -> dict[str, Any]:
    reference = _arm(raw["reference"])
    candidate = _arm(raw["candidate"])

    usage: dict[str, tuple[float | None, float | None]] = {}
    if isinstance(raw.get("usage"), Mapping):
        for case_id, entry in raw["usage"].items():
            if isinstance(entry, Mapping):
                usage[str(case_id)] = (
                    _number(entry.get("cost_usd")),
                    _number(entry.get("duration_s")),
                )

    repeats: dict[str, dict[str, list[str]]] = {}
    if isinstance(raw.get("repeats"), Mapping):
        for case_id, entry in raw["repeats"].items():
            if isinstance(entry, Mapping):
                repeats[str(case_id)] = {
                    arm: [_outcome(item) for item in _as_list(entry.get(arm))]
                    for arm in ("reference", "candidate")
                }

    reasons: dict[str, str] = {}
    if isinstance(raw.get("failure_reasons"), Mapping):
        for case_id, reason in raw["failure_reasons"].items():
            if isinstance(reason, str) and reason.strip():
                reasons[str(case_id)] = reason

    return {
        "id": str(raw["id"]),
        "reference": {case_id: _outcome(reference.get(case_id)) for case_id in case_ids},
        "candidate": {case_id: _outcome(candidate.get(case_id)) for case_id in case_ids},
        "usage": usage,
        "repeats": repeats,
        "reasons": reasons,
    }


def _measure(values: list[float | None]) -> dict[str, Any]:
    known = [value for value in values if value is not None]
    total = sum(known) if known else None
    return {
        "total": total,
        "mean": total / len(known) if known else None,
        "denominator": len(known),
        "missing": len(values) - len(known),
    }


def _case_row(
    definition: Mapping[str, Any],
    observations: list[dict[str, Any]],
    catchers: list[list[str]],
) -> dict[str, Any]:
    case_id = definition["id"]
    count = len(observations)
    ref = [obs["reference"][case_id] for obs in observations]
    cand = [obs["candidate"][case_id] for obs in observations]

    paired = [k for k in range(count) if ref[k] in DECIDED and cand[k] in DECIDED]
    ref_decided = sum(1 for value in ref if value in DECIDED)
    cand_decided = sum(1 for value in cand if value in DECIDED)
    evidence = {
        "comparisons": count,
        "paired": len(paired),
        "reference": ref_decided,
        "candidate": cand_decided,
        # Per arm observation: each comparison has one reference and one
        # candidate slot, so reference + candidate + errors + missing is twice
        # the comparisons.
        "errors": sum(1 for value in ref + cand if value in NOT_DECIDED),
        "missing": sum(1 for value in ref + cand if value == "missing"),
        "low_evidence": len(paired) < LOW_EVIDENCE_PAIRS,
    }

    ref_passed = sum(1 for value in ref if value == "passed")
    cand_passed = sum(1 for value in cand if value == "passed")
    ref_rate = _rate(ref_passed, ref_decided)
    cand_rate = _rate(cand_passed, cand_decided)
    pass_rate = {
        "reference": {"passed": ref_passed, "denominator": ref_decided, "rate": ref_rate},
        "candidate": {"passed": cand_passed, "denominator": cand_decided, "rate": cand_rate},
    }
    arm_difference = (
        cand_rate - ref_rate if ref_rate is not None and cand_rate is not None else None
    )

    disagreements = repeat_observations = 0
    for obs in observations:
        entry = obs["repeats"].get(case_id)
        if entry is None:
            continue
        for arm in ("reference", "candidate"):
            decided = [value for value in entry[arm] if value in DECIDED]
            if len(decided) >= 2:
                repeat_observations += 1
                if len(set(decided)) > 1:
                    disagreements += 1
    repeat_disagreement = {
        "disagreements": disagreements,
        "observations": repeat_observations,
        "rate": _rate(disagreements, repeat_observations),
    }

    caught = [k for k in range(count) if ref[k] == "passed" and cand[k] == "failed"]
    unique = [k for k in caught if catchers[k] == [case_id]]
    regressions = {
        "caught": len(caught),
        "unique": len(unique),
        "comparison_ids": [observations[k]["id"] for k in caught],
        "unique_comparison_ids": [observations[k]["id"] for k in unique],
    }

    groups: dict[str, list[str]] = {}
    for obs in observations:
        reason = obs["reasons"].get(case_id)
        if reason is None or obs["candidate"][case_id] not in ("failed", *NOT_DECIDED):
            continue
        groups.setdefault(failure_pattern(reason), []).append(obs["id"])
    failure_patterns = [
        {"pattern": pattern, "count": len(ids), "comparison_ids": ids}
        for pattern, ids in sorted(groups.items(), key=lambda item: (-len(item[1]), item[0]))
    ]

    costs = [obs["usage"].get(case_id, (None, None))[0] for obs in observations]
    durations = [obs["usage"].get(case_id, (None, None))[1] for obs in observations]

    return {
        "id": case_id,
        "tags": list(definition["tags"]),
        "category": definition["category"],
        "critical": definition["critical"],
        "evidence": evidence,
        "pass_rate": pass_rate,
        "arm_difference": arm_difference,
        "repeat_disagreement": repeat_disagreement,
        "cost": _measure(costs),
        "duration": _measure(durations),
        "regressions": regressions,
        "failure_patterns": failure_patterns,
    }


def _overlap(
    definitions: list[dict[str, Any]], observations: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Per case pair, on the comparisons where both cases are paired."""
    paired: dict[str, set[int]] = {}
    caught: dict[str, set[int]] = {}
    for definition in definitions:
        case_id = definition["id"]
        paired[case_id] = {
            k
            for k, obs in enumerate(observations)
            if obs["reference"][case_id] in DECIDED and obs["candidate"][case_id] in DECIDED
        }
        # A regression is only ever on a paired comparison.
        caught[case_id] = {
            k
            for k in paired[case_id]
            if observations[k]["reference"][case_id] == "passed"
            and observations[k]["candidate"][case_id] == "failed"
        }

    pairs = []
    for left, right in combinations([definition["id"] for definition in definitions], 2):
        both = len(caught[left] & caught[right])
        only_left = len((caught[left] & paired[right]) - caught[right])
        only_right = len((caught[right] & paired[left]) - caught[left])
        union = both + only_left + only_right
        pairs.append(
            {
                "left": left,
                "right": right,
                "shared_denominator": len(paired[left] & paired[right]),
                "both_caught": both,
                "only_left": only_left,
                "only_right": only_right,
                "jaccard": both / union if union else None,
            }
        )
    return pairs


def _sorted_rows(
    rows: list[dict[str, Any]], sort_by: str, descending: bool
) -> list[dict[str, Any]]:
    by_id = sorted(rows, key=lambda row: row["id"])
    if sort_by == "id":
        return by_id if not descending else list(reversed(by_id))

    def value(row: dict[str, Any]) -> Any:
        if sort_by == "candidate_pass_rate":
            return row["pass_rate"]["candidate"]["rate"]
        if sort_by == "regressions_caught":
            return row["regressions"]["caught"]
        if sort_by == "cost_mean":
            return row["cost"]["mean"]
        return (row["evidence"]["paired"], row["evidence"]["comparisons"])

    # Stable sorts: ties keep case-id order in both directions, and a missing
    # value sorts last whichever way the column runs.
    known = [row for row in by_id if value(row) is not None]
    unknown = [row for row in by_id if value(row) is None]
    known.sort(key=value, reverse=descending)
    return known + unknown


def summarize_case_reliability(
    comparisons: Sequence[Mapping[str, Any]],
    *,
    cases: Sequence[Mapping[str, Any]],
    sort_by: str = "id",
    descending: bool = False,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """Per-case reliability, overlap, exclusions and totals over ``comparisons``.

    ``cases`` is ``[{id, tags?, category?, critical?}]``; the retained cases.
    Each comparison is ``{id, ts, reference, candidate, usage?, repeats?,
    failure_reasons?, user?}`` where ``reference``/``candidate`` map case ids to
    outcomes. Outcome keys the cases do not name are ignored.
    """
    if sort_by not in SORT_KEYS:
        raise ReliabilityError(
            "Sort by one of: " + ", ".join(SORT_KEYS),
            detail={"sort_by": sort_by, "allowed": list(SORT_KEYS)},
            code="optimize_reliability_sort_invalid",
        )
    definitions = _case_definitions(cases)
    case_ids = [definition["id"] for definition in definitions]
    kept, exclusions = _screen(comparisons, viewer_user)
    observations = [_observation(raw, case_ids) for raw in kept]

    catchers = [
        [
            case_id
            for case_id in case_ids
            if obs["reference"][case_id] == "passed" and obs["candidate"][case_id] == "failed"
        ]
        for obs in observations
    ]
    rows = {
        definition["id"]: _case_row(definition, observations, catchers)
        for definition in definitions
    }
    overlap = _overlap(definitions, observations)

    ordered = _sorted_rows([rows[case_id] for case_id in case_ids], sort_by, descending)
    return {
        "cases": ordered,
        "overlap": overlap,
        "exclusions": exclusions,
        "sort": {"by": sort_by, "descending": descending},
        "totals": {
            "cases": len(definitions),
            "comparisons": len(observations),
            "excluded": len(exclusions),
            "regressions": sum(1 for found in catchers if found),
        },
    }


def case_metadata(suite_cases: Sequence[Any]) -> list[dict[str, Any]]:
    """``cases`` for :func:`summarize_case_reliability`, from a stored suite's cases."""
    out: list[dict[str, Any]] = []
    for case in suite_cases:
        if isinstance(case, Mapping) and case.get("id"):
            out.append(
                {
                    "id": str(case["id"]),
                    "category": case.get("category"),
                    "critical": bool(case.get("critical")),
                }
            )
    return out


def _repeat_outcomes(case: Mapping[str, Any], threshold: float) -> list[str]:
    """One verdict per repeat: a repeat passes when it was judged at or above the threshold
    and every assertion it ran passed. Repeats are reported in run order."""
    outcomes = []
    for repeat in _as_list(case.get("repeats")):
        if not isinstance(repeat, Mapping):
            outcomes.append("error")
        elif repeat.get("assertions_passed") is False:
            outcomes.append("failed")
        elif not repeat.get("ran"):
            outcomes.append("error")
        elif repeat.get("score") is None:
            outcomes.append("judge_error")
        else:
            outcomes.append("passed" if float(repeat["score"]) >= threshold else "failed")
    return outcomes


def _failure_reason(case: Mapping[str, Any]) -> str | None:
    if isinstance(case.get("reasoning"), str) and case["reasoning"].strip():
        return case["reasoning"]
    for repeat in _as_list(case.get("repeats")):
        if isinstance(repeat, Mapping):
            for check in _as_list(repeat.get("assertions")):
                if isinstance(check, Mapping) and check.get("passed") is False:
                    detail = check.get("detail") or ""
                    return f"{check.get('type', 'assertion')} failed: {detail}".rstrip(": ")
    return None


def comparisons_from_history(history: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Comparisons for the reference and candidate arms of a history preview.

    ``history`` is the output of
    :func:`nimbus.evals.optimize_history.select_compatible_history` with both
    arms named. Each reference evaluation is paired with each candidate
    evaluation, so the comparisons are their cross product, in window order.
    Raises :class:`ReliabilityError` past :data:`MAX_COMPARISONS`.
    """
    paired = history.get("paired")
    if not paired:
        return []
    threshold = float((history.get("source") or {}).get("pass_threshold", 0.7))
    by_id = {entry["evaluation_id"]: entry for entry in history.get("compatible") or []}
    refs = [by_id[evaluation_id] for evaluation_id in paired["reference_evaluations"]]
    cands = [by_id[evaluation_id] for evaluation_id in paired["candidate_evaluations"]]
    if len(refs) * len(cands) > MAX_COMPARISONS:
        raise ReliabilityError(
            f"{len(refs) * len(cands)} comparisons is more than the {MAX_COMPARISONS} "
            "this view reads; narrow the window or pick fewer evaluations",
            detail={"comparisons": len(refs) * len(cands), "limit": MAX_COMPARISONS},
            code="optimize_reliability_too_large",
        )

    comparisons = []
    for ref in refs:
        for cand in cands:
            ref_cases = {case["id"]: case for case in ref["cases"]}
            cand_cases = {case["id"]: case for case in cand["cases"]}
            comparison: dict[str, Any] = {
                "id": f"{ref['evaluation_id']} vs {cand['evaluation_id']}",
                "ts": max(str(ref.get("ts") or ""), str(cand.get("ts") or "")),
                "reference": {case_id: case["outcome"] for case_id, case in ref_cases.items()},
                "candidate": {case_id: case["outcome"] for case_id, case in cand_cases.items()},
                "repeats": {
                    case_id: {
                        "reference": _repeat_outcomes(ref_cases[case_id], threshold),
                        "candidate": _repeat_outcomes(cand_cases.get(case_id, {}), threshold),
                    }
                    for case_id in ref_cases
                },
                "failure_reasons": {},
            }
            for case_id, case in cand_cases.items():
                reason = _failure_reason(case)
                if reason is not None and case["outcome"] != "passed":
                    comparison["failure_reasons"][case_id] = reason
            comparisons.append(comparison)
    return comparisons
