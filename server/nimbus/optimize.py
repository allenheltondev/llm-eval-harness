"""Selecting the evaluation history a suite optimization can build on.

Optimizing a suite means running the same questions again and comparing the
answers, so the evaluations being compared must have asked the same thing.
:func:`select_compatible_history` reads stored evaluations and decides which
of them are comparable: the named suite, inside the requested window, finished,
and — measured against the latest of them — the same case definitions, rubric
and pass threshold.

The latest usable evaluation is *canonical*: it fixes the case definitions
(every case field except `category`, matched by case `id` with order
irrelevant), the rubric identity (`config.rubric`, the grader's provider,
model and system prompt, and the panel when there is one) and
`config.suite.pass_threshold`. Every other usable evaluation is compatible
when it matches all three; each mismatch is an exclusion with a reason, so a
preview can say why an evaluation was left out. What never affects
compatibility: the run config's model and system prompt (those are what an
optimization changes), `repeats`, case `category`, tags, and
`schema_version` / `format_version`.

Case outcomes keep their own evaluation's evidence: `passed` / `failed` from
the result, `error` for a status of `error` / `judge_error` (the status
preserved), and `missing` for a case absent from `result.cases`, which does
not exclude the evaluation. Repeats and run ids stay under the evaluation
that produced them, never pooled. Evaluations owned by another user are
excluded as `restricted` with no id, outcome or reasoning leaked.

With both a reference and a candidate arm named, the result also carries a
`paired` section: per case, each side's outcomes, and whether the case is
paired — exactly one evaluation per selected arm and a `passed` / `failed`
outcome on both sides.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from nimbus.errors import AppError, BadRequestError

#: Outcomes that are a verdict either way, as opposed to an error or a case
#: the evaluation never reported.
_DECIDED = ("passed", "failed")

#: Sort key for an evaluation whose `ts` cannot be read: older than any real one.
_EPOCH = datetime.min.replace(tzinfo=UTC)


class OptimizeError(AppError):
    """A history selection that cannot be made, and why."""

    status_code = 400
    code = "optimize_failed"


@dataclass
class _Candidate:
    """One evaluation that passed every exclusion before compatibility."""

    index: int
    id: Any
    ts_raw: Any
    ts: datetime | None
    status: Any
    config: dict[str, Any]
    suite: dict[str, Any]
    result: dict[str, Any]
    arm: str | None


def select_compatible_history(
    evaluations: list[dict[str, Any]],
    *,
    suite_name: str,
    since: datetime | str | None = None,
    until: datetime | str | None = None,
    reference_arm: str | None = None,
    candidate_arm: str | None = None,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """The stored evaluations of `suite_name` an optimization can build on.

    `evaluations` are stored-evaluation dicts (`id`, `ts`, `kind`, `status`,
    `config`, `result`). `since` / `until` are datetimes or ISO strings; the
    window on `ts` is inclusive at both ends. Returns a JSON-able dict with
    `source` (the canonical definition, or `None` when nothing is usable),
    `window`, `compatible` (ascending by `ts`), `exclusions` (each with a
    `reason`), `arms`, and — when both arms are named — `paired`.

    Raises :class:`OptimizeError` with a machine-readable `code` for an
    inverted window, an incomplete or repeated arm selection, or a selected
    arm with no compatible evaluation.
    """
    since_dt = _bound(since, "since")
    until_dt = _bound(until, "until")
    if since_dt is not None and until_dt is not None and since_dt > until_dt:
        raise OptimizeError(
            f"the window starts ({_emit(since)}) after it ends ({_emit(until)})",
            code="optimize_window_inverted",
        )
    if (reference_arm is None) != (candidate_arm is None):
        raise OptimizeError(
            "name both a reference arm and a candidate arm, or neither",
            code="optimize_arm_selection_incomplete",
        )
    if reference_arm is not None and reference_arm == candidate_arm:
        raise OptimizeError(
            f"the reference and candidate arms are both {reference_arm!r}; pick two different arms",
            code="optimize_same_arm",
        )

    exclusions: list[tuple[int, dict[str, Any]]] = []
    survivors: list[_Candidate] = []
    for index, raw in enumerate(evaluations or []):
        candidate, exclusion = _screen(index, raw, suite_name, since_dt, until_dt, viewer_user)
        if exclusion is not None:
            exclusions.append((index, exclusion))
        elif candidate is not None:
            survivors.append(candidate)

    ordered = sorted(survivors, key=lambda c: (c.ts if c.ts is not None else _EPOCH, c.index))
    compatible: list[dict[str, Any]] = []
    source: dict[str, Any] | None = None

    if ordered:
        # The latest usable evaluation fixes what "the same suite" means.
        canonical = ordered[-1]
        case_ids = [case["id"] for case in canonical.suite["cases"]]
        definitions = {case["id"]: _definition(case) for case in canonical.suite["cases"]}
        threshold = canonical.suite["pass_threshold"]
        rubric = _rubric_identity(canonical.config)
        source = {
            "suite_name": suite_name,
            "definition_fingerprint": _fingerprint(definitions),
            "case_ids": case_ids,
            "pass_threshold": threshold,
            "rubric_fingerprint": _fingerprint(rubric),
            "canonical_evaluation_id": canonical.id,
        }
        for candidate in ordered:
            failure = (
                None
                if candidate is canonical
                else _incompatibility(candidate, definitions, rubric, threshold, canonical.id)
            )
            if failure is None:
                compatible.append(_entry(candidate, case_ids))
            else:
                reason, message, detail = failure
                exclusions.append(
                    (candidate.index, _exclusion(candidate.id, reason, message, detail))
                )

    arms: list[dict[str, Any]] = []
    by_arm: dict[str, list[Any]] = {}
    for entry in compatible:
        arm = entry["arm"]
        if arm is not None:
            by_arm.setdefault(arm, []).append(entry["evaluation_id"])
    for arm, ids in by_arm.items():
        arms.append({"arm": arm, "evaluations": ids, "count": len(ids)})

    outcome: dict[str, Any] = {
        "source": source,
        "window": {"since": _emit(since), "until": _emit(until)},
        "compatible": compatible,
        "exclusions": [entry for _, entry in sorted(exclusions, key=lambda pair: pair[0])],
        "arms": arms,
    }
    if reference_arm is not None:
        outcome["paired"] = _paired(reference_arm, candidate_arm, compatible, source, arms)
    return outcome


# --------------------------------------------------------------------------- #
# Screening: the exclusions before compatibility
# --------------------------------------------------------------------------- #


def _screen(
    index: int,
    raw: Any,
    suite_name: str,
    since: datetime | None,
    until: datetime | None,
    viewer_user: str | None,
) -> tuple[_Candidate | None, dict[str, Any] | None]:
    """One evaluation against every exclusion before compatibility.

    Returns the candidate, or the exclusion entry that keeps it out. The
    checks run in the order the reasons are listed — restricted, not_suite,
    different_suite, outside_window, incomplete, malformed — and the first
    match wins.
    """
    if not isinstance(raw, dict):
        return None, _exclusion(
            None, "not_suite", "An entry in the history is not a readable evaluation."
        )
    config = raw.get("config")
    config = config if isinstance(config, dict) else {}
    evaluation_id = raw.get("id")

    # Restricted history is checked first and names nothing: not the id, not
    # the outcome, not the reasoning.
    if viewer_user is not None:
        owner = config.get("user")
        if owner is not None and owner != viewer_user:
            return None, _exclusion(
                None,
                "restricted",
                "An evaluation in this history belongs to a different user and is not shown.",
            )

    kind = raw.get("kind")
    if kind != "suite":
        return None, _exclusion(
            evaluation_id,
            "not_suite",
            f"{_who(evaluation_id)} is not a suite evaluation (kind: {kind!r}).",
        )

    suite = config.get("suite")
    suite = suite if isinstance(suite, dict) else {}
    if suite.get("name") != suite_name:
        return None, _exclusion(
            evaluation_id,
            "different_suite",
            f"{_who(evaluation_id)} ran suite {suite.get('name')!r}, not {suite_name!r}.",
        )

    ts_raw = raw.get("ts")
    ts = _parse_ts(ts_raw)
    if not _in_window(ts, since, until):
        return None, _exclusion(
            evaluation_id,
            "outside_window",
            f"{_who(evaluation_id)} falls outside the requested window.",
        )

    status = raw.get("status")
    result = raw.get("result")
    if status != "completed" or not isinstance(result, dict):
        problems = []
        if status != "completed":
            problems.append(f"status {status!r}")
        if not isinstance(result, dict):
            problems.append("no result")
        return None, _exclusion(
            evaluation_id,
            "incomplete",
            f"{_who(evaluation_id)} is incomplete: {', '.join(problems)}.",
        )

    problem = _definition_problem(suite)
    if problem is not None:
        return None, _exclusion(
            evaluation_id,
            "malformed",
            f"{_who(evaluation_id)} has an unreadable suite definition: {problem}.",
            detail={"problem": problem},
        )

    return (
        _Candidate(
            index=index,
            id=evaluation_id,
            ts_raw=ts_raw,
            ts=ts,
            status=status,
            config=config,
            suite=suite,
            result=result,
            arm=_arm_name(config),
        ),
        None,
    )


def _definition_problem(suite: dict[str, Any]) -> str | None:
    """Why a suite definition cannot be read, or `None` when it can."""
    cases = suite.get("cases")
    if not isinstance(cases, list) or not cases:
        return "the suite has no cases"
    seen: set[str] = set()
    for case in cases:
        if not isinstance(case, dict):
            return "a case is not a mapping"
        case_id = case.get("id")
        if not isinstance(case_id, str) or not case_id:
            return "a case has no readable id"
        if case_id in seen:
            return f"duplicate case id {case_id!r}"
        seen.add(case_id)
    threshold = suite.get("pass_threshold")
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
        return "pass_threshold is not a number"
    return None


# --------------------------------------------------------------------------- #
# Compatibility against the canonical evaluation
# --------------------------------------------------------------------------- #


def _definition(case: dict[str, Any]) -> dict[str, Any]:
    """A case's definition: every field except `category`, unknown fields included."""
    return {key: value for key, value in case.items() if key != "category"}


def _rubric_identity(config: dict[str, Any]) -> dict[str, Any]:
    """What makes two evaluations' grading the same: rubric, grader, panel."""
    grader = config.get("grader")
    grader = grader if isinstance(grader, dict) else {}
    identity: dict[str, Any] = {
        "rubric": config.get("rubric"),
        "grader": {
            "provider": grader.get("provider"),
            "model_id": grader.get("model_id"),
            "system_prompt": grader.get("system_prompt"),
        },
    }
    panel = config.get("panel")
    if panel:
        identity["panel"] = panel
    return identity


def _incompatibility(
    candidate: _Candidate,
    definitions: dict[str, dict[str, Any]],
    rubric: dict[str, Any],
    threshold: float,
    canonical_id: Any,
) -> tuple[str, str, dict[str, Any]] | None:
    """How this candidate differs from the canonical evaluation, or `None`."""
    own = {case["id"]: _definition(case) for case in candidate.suite["cases"]}
    if set(own) != set(definitions) or any(own[key] != definitions[key] for key in own):
        differing = sorted(
            key
            for key in set(own) | set(definitions)
            if key not in own or key not in definitions or own[key] != definitions[key]
        )
        return (
            "incompatible_case_definition",
            f"{_who(candidate.id)} ran different case definitions than the canonical "
            f"evaluation {canonical_id}.",
            {"cases": differing},
        )
    own_rubric = _rubric_identity(candidate.config)
    if own_rubric != rubric:
        fields = sorted(
            key for key in set(own_rubric) | set(rubric) if own_rubric.get(key) != rubric.get(key)
        )
        return (
            "incompatible_rubric",
            f"{_who(candidate.id)} used a different rubric or grader than the canonical "
            f"evaluation {canonical_id}.",
            {"fields": fields},
        )
    own_threshold = candidate.suite["pass_threshold"]
    if own_threshold != threshold:
        return (
            "incompatible_threshold",
            f"{_who(candidate.id)} used pass_threshold {own_threshold!r}, not the "
            f"canonical {threshold!r}.",
            {"expected": threshold, "actual": own_threshold},
        )
    return None


# --------------------------------------------------------------------------- #
# The compatible entries
# --------------------------------------------------------------------------- #


def _outcome(status: Any) -> str:
    """The outcome bucket of a result case: a verdict, or an error."""
    if status == "passed":
        return "passed"
    if status == "failed":
        return "failed"
    return "error"


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _entry(candidate: _Candidate, case_ids: list[str]) -> dict[str, Any]:
    """One compatible evaluation: its own cases, outcomes and counts.

    Every canonical case id appears once, in the canonical order; a case
    absent from the evaluation's `result.cases` is `missing`, which keeps the
    evaluation compatible. Repeats and run ids are this evaluation's own.
    """
    by_id: dict[str, dict[str, Any]] = {}
    raw_cases = candidate.result.get("cases")
    if isinstance(raw_cases, list):
        for item in raw_cases:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                by_id.setdefault(item["id"], item)

    cases: list[dict[str, Any]] = []
    counts = {"passed": 0, "failed": 0, "error": 0, "missing": 0}
    for case_id in case_ids:
        item = by_id.get(case_id)
        if item is None:
            cases.append(
                {
                    "id": case_id,
                    "outcome": "missing",
                    "status": None,
                    "score": None,
                    "scores": [],
                    "repeats": [],
                    "run_ids": [],
                }
            )
            counts["missing"] += 1
            continue
        outcome = _outcome(item.get("status"))
        entry: dict[str, Any] = {
            "id": case_id,
            "outcome": outcome,
            "status": item.get("status"),
            "score": item.get("score"),
            "scores": _list(item.get("scores")),
            "repeats": _list(item.get("repeats")),
            "run_ids": _list(item.get("run_ids")),
        }
        if item.get("error") is not None:
            entry["error"] = item["error"]
        cases.append(entry)
        counts[outcome] += 1

    return {
        "evaluation_id": candidate.id,
        "ts": _emit(candidate.ts_raw),
        "arm": candidate.arm,
        "status": candidate.status,
        "repeats": candidate.suite.get("repeats"),
        "cases": cases,
        "counts": counts,
    }


# --------------------------------------------------------------------------- #
# Paired arms
# --------------------------------------------------------------------------- #


def _side(entries: list[dict[str, Any]], case_id: str) -> list[dict[str, Any]]:
    """One side of a paired case: each evaluation's own case entry, labelled."""
    side = []
    for entry in entries:
        case = next(case for case in entry["cases"] if case["id"] == case_id)
        side.append({"evaluation_id": entry["evaluation_id"], **case})
    return side


def _paired(
    reference_arm: str,
    candidate_arm: str | None,
    compatible: list[dict[str, Any]],
    source: dict[str, Any] | None,
    arms: list[dict[str, Any]],
) -> dict[str, Any]:
    """The per-case outcomes of the two selected arms, and which cases pair."""
    reference = [entry for entry in compatible if entry["arm"] == reference_arm]
    candidate = [entry for entry in compatible if entry["arm"] == candidate_arm]
    missing = [
        arm
        for arm, entries in ((reference_arm, reference), (candidate_arm, candidate))
        if not entries
    ]
    if missing:
        raise OptimizeError(
            f"no compatible evaluation for arm(s): {', '.join(missing)}",
            detail={"arms": missing, "available": [entry["arm"] for entry in arms]},
            code="optimize_unknown_arm",
        )

    # A case pairs only when each selected arm has exactly one evaluation and
    # both sides reached a verdict; several evaluations per arm would pool
    # evidence the pairing cannot separate.
    one_each = len(reference) == 1 and len(candidate) == 1
    # Both selected arms have compatible evaluations, so a canonical source exists.
    assert source is not None
    case_ids = source["case_ids"]
    cases: list[dict[str, Any]] = []
    paired_count = 0
    for case_id in case_ids:
        ref_side = _side(reference, case_id)
        cand_side = _side(candidate, case_id)
        paired = (
            one_each and ref_side[0]["outcome"] in _DECIDED and cand_side[0]["outcome"] in _DECIDED
        )
        cases.append(
            {"id": case_id, "reference": ref_side, "candidate": cand_side, "paired": paired}
        )
        if paired:
            paired_count += 1

    return {
        "reference_arm": reference_arm,
        "candidate_arm": candidate_arm,
        "reference_evaluations": [entry["evaluation_id"] for entry in reference],
        "candidate_evaluations": [entry["evaluation_id"] for entry in candidate],
        "cases": cases,
        "paired_cases": paired_count,
    }


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def _arm_name(config: dict[str, Any]) -> str | None:
    """The arm's identity: `config.arm.name`, or `None` when untagged."""
    tag = config.get("arm")
    if not isinstance(tag, dict):
        return None
    name = tag.get("name")
    return name if isinstance(name, str) else None


def _who(evaluation_id: Any) -> str:
    return f"Evaluation {evaluation_id}" if evaluation_id is not None else "An evaluation"


def _exclusion(evaluation_id: Any, reason: str, message: str, detail: Any = None) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "evaluation_id": evaluation_id,
        "reason": reason,
        "message": message,
    }
    if detail is not None:
        entry["detail"] = detail
    return entry


def _fingerprint(payload: Any) -> str:
    """A short stable id for a definition or rubric identity."""
    raw = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return _aware(value)
    if isinstance(value, str):
        try:
            return _aware(datetime.fromisoformat(value))
        except ValueError:
            return None
    return None


def _aware(moment: datetime) -> datetime:
    """An aware datetime; a naive one is read as UTC, as the history store writes."""
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


def _bound(value: datetime | str | None, name: str) -> datetime | None:
    if value is None:
        return None
    parsed = _parse_ts(value)
    if parsed is None:
        raise BadRequestError(f"{name} is not a datetime or ISO string: {value!r}")
    return parsed


def _emit(value: Any) -> Any:
    """A JSON-able timestamp: ISO text for a datetime, otherwise as given."""
    return value.isoformat() if isinstance(value, datetime) else value


def _in_window(ts: datetime | None, since: datetime | None, until: datetime | None) -> bool:
    """Whether `ts` falls inside the window, inclusive at both ends."""
    if since is None and until is None:
        return True
    if ts is None:
        return False
    return (since is None or ts >= since) and (until is None or ts <= until)
