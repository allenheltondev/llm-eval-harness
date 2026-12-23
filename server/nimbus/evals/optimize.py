"""Selecting compatible evaluation history for suite optimization.

Given stored evaluations, :func:`select_compatible_history` finds the ones of one
suite whose cases, rubric and pass threshold match the latest completed
evaluation in a date window, and lines up two arms for paired outcomes. It is
pure: it reads the dicts it is given and returns JSON-able data. Everything it
leaves out is reported with a reason. Repeats and run ids stay under the
evaluation that produced them.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import UTC, datetime
from typing import Any

from nimbus.errors import AppError

_ERROR_STATUSES = frozenset({"error", "judge_error"})
_IGNORED_CASE_FIELDS = frozenset({"category"})


class OptimizeError(AppError):
    status_code = 400
    code = "optimize_error"


def _fail(code: str, message: str) -> OptimizeError:
    return OptimizeError(message, code=code)


class _Malformed(Exception):
    pass


def _parse_ts(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"unreadable timestamp {value!r}") from exc
    else:
        raise ValueError(f"unreadable timestamp {value!r}")
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _bound(value: Any, name: str) -> datetime | None:
    if value is None:
        return None
    try:
        return _parse_ts(value)
    except ValueError as exc:
        raise _fail("optimize_window_invalid", f"{name} is not a valid date: {value!r}") from exc


def _fingerprint(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _read(evaluation: dict[str, Any]) -> dict[str, Any]:
    """Validate one completed evaluation and pull out what compatibility needs."""
    config = evaluation.get("config")
    suite = config.get("suite") if isinstance(config, dict) else None
    if not isinstance(suite, dict):
        raise _Malformed("the suite configuration is unreadable")
    cases = suite.get("cases")
    if not isinstance(cases, list) or not cases:
        raise _Malformed("the suite has no readable cases")
    definitions: dict[str, Any] = {}
    for entry in cases:
        if not isinstance(entry, dict):
            raise _Malformed("a case is unreadable")
        case_id = entry.get("id")
        if not isinstance(case_id, str) or not case_id:
            raise _Malformed("a case has no usable id")
        if case_id in definitions:
            raise _Malformed(f"case id {case_id!r} is duplicated")
        definitions[case_id] = {k: v for k, v in entry.items() if k not in _IGNORED_CASE_FIELDS}
    threshold = suite.get("pass_threshold")
    if not _is_number(threshold):
        raise _Malformed("the pass threshold is not a number")
    arm = config.get("arm")
    name = arm.get("name") if isinstance(arm, dict) else None
    if not isinstance(name, str) or not name:
        raise _Malformed("the arm has no name")
    result = evaluation.get("result")
    results = result.get("cases") if isinstance(result, dict) else None
    if not isinstance(results, list) or not all(isinstance(r, dict) for r in results):
        raise _Malformed("the result cases are unreadable")
    grader = config.get("grader")
    grader = grader if isinstance(grader, dict) else {}
    rubric: dict[str, Any] = {
        "rubric": config.get("rubric"),
        "grader": {key: grader.get(key) for key in ("provider", "model_id", "system_prompt")},
    }
    if "panel" in config:
        rubric["panel"] = config["panel"]
    return {
        "definitions": definitions,
        "threshold": threshold,
        "rubric": _fingerprint(rubric),
        "arm": name,
        "results": results,
    }


def _case_entry(case_id: str, found: dict[str, Any] | None) -> dict[str, Any]:
    if found is None:
        return {
            "id": case_id,
            "outcome": "missing",
            "status": None,
            "score": None,
            "scores": [],
            "repeats": [],
            "run_ids": [],
        }
    status = found.get("status")
    if status in _ERROR_STATUSES:
        outcome = "error"
    elif status == "passed":
        outcome = "passed"
    elif status == "failed":
        outcome = "failed"
    else:
        outcome = "error"
    entry: dict[str, Any] = {
        "id": case_id,
        "outcome": outcome,
        "status": status,
        "score": found.get("score"),
        "scores": list(found.get("scores") or []),
        "repeats": [dict(r) if isinstance(r, dict) else r for r in found.get("repeats") or []],
        "run_ids": list(found.get("run_ids") or []),
    }
    if found.get("error") is not None:
        entry["error"] = found["error"]
    return entry


def select_compatible_history(
    evaluations,
    *,
    suite_name: str,
    since=None,
    until=None,
    reference_arm: str | None = None,
    candidate_arm: str | None = None,
    viewer_user: str | None = None,
) -> dict:
    """Return the evaluations of ``suite_name`` comparable with its latest one."""
    start, end = _bound(since, "since"), _bound(until, "until")
    if start is not None and end is not None and start > end:
        raise _fail("optimize_window_inverted", "since is after until")
    window = {
        "since": start.isoformat() if start else None,
        "until": end.isoformat() if end else None,
    }
    exclusions: list[dict[str, Any]] = []

    def exclude(evaluation_id: Any, reason: str, message: str, detail: Any = None) -> None:
        entry: dict[str, Any] = {"evaluation_id": evaluation_id, "reason": reason}
        entry["message"] = message
        if detail is not None:
            entry["detail"] = detail
        exclusions.append(entry)

    candidates: list[tuple[datetime, int, dict[str, Any], dict[str, Any]]] = []
    for index, evaluation in enumerate(evaluations or []):
        if not isinstance(evaluation, dict):
            exclude(None, "malformed", "The evaluation record is unreadable.")
            continue
        eid = evaluation.get("id")
        config = evaluation.get("config")
        owner = config.get("user") if isinstance(config, dict) else None
        if viewer_user is not None and owner is not None and owner != viewer_user:
            exclude(None, "restricted", "This evaluation belongs to another user.")
            continue
        if evaluation.get("kind") != "suite":
            exclude(eid, "not_suite", "This evaluation is not a suite evaluation.")
            continue
        suite = config.get("suite") if isinstance(config, dict) else None
        name = suite.get("name") if isinstance(suite, dict) else None
        if name != suite_name:
            exclude(
                eid, "different_suite", f"This evaluation ran suite {name!r}, not {suite_name!r}."
            )
            continue
        try:
            ts = _parse_ts(evaluation.get("ts"))
        except ValueError as exc:
            exclude(eid, "malformed", str(exc))
            continue
        if (start is not None and ts < start) or (end is not None and ts > end):
            exclude(eid, "outside_window", "This evaluation is outside the date window.")
            continue
        if evaluation.get("status") != "completed" or evaluation.get("result") is None:
            exclude(eid, "incomplete", "This evaluation did not complete with a result.")
            continue
        try:
            read = _read(evaluation)
        except _Malformed as exc:
            exclude(eid, "malformed", f"The evaluation is malformed: {exc}.")
            continue
        candidates.append((ts, index, evaluation, read))

    source = None
    compatible: list[tuple[datetime, int, dict[str, Any]]] = []
    if candidates:
        candidates.sort(key=lambda item: (item[0], item[1]))
        _, _, canon_eval, canon = candidates[-1]
        canon_ids = sorted(canon["definitions"])
        source = {
            "suite_name": suite_name,
            "definition_fingerprint": _fingerprint(
                [canon["definitions"][case_id] for case_id in canon_ids]
            ),
            "case_ids": canon_ids,
            "pass_threshold": canon["threshold"],
            "rubric_fingerprint": canon["rubric"],
            "canonical_evaluation_id": canon_eval.get("id"),
        }
        for ts, index, evaluation, read in candidates:
            eid = evaluation.get("id")
            defs = read["definitions"]
            if set(defs) != set(canon["definitions"]):
                missing = sorted(set(canon["definitions"]) - set(defs))
                extra = sorted(set(defs) - set(canon["definitions"]))
                exclude(
                    eid,
                    "incompatible_case_definition",
                    "The suite's case ids differ from the latest evaluation.",
                    {"missing_case_ids": missing, "extra_case_ids": extra},
                )
                continue
            changed = sorted(c for c in defs if defs[c] != canon["definitions"][c])
            if changed:
                exclude(
                    eid,
                    "incompatible_case_definition",
                    "Some cases changed from the latest evaluation.",
                    {"changed_case_ids": changed},
                )
                continue
            if read["rubric"] != canon["rubric"]:
                exclude(
                    eid,
                    "incompatible_rubric",
                    "The rubric, grader or panel differs from the latest evaluation.",
                )
                continue
            if read["threshold"] != canon["threshold"]:
                exclude(
                    eid,
                    "incompatible_threshold",
                    "The pass threshold differs from the latest evaluation.",
                    {"pass_threshold": read["threshold"], "expected": canon["threshold"]},
                )
                continue
            by_id: dict[str, dict[str, Any]] = {}
            for found in read["results"]:
                by_id.setdefault(found.get("id"), found)
            cases = [_case_entry(case_id, by_id.get(case_id)) for case_id in canon_ids]
            counts = {"passed": 0, "failed": 0, "error": 0, "missing": 0}
            for entry in cases:
                counts[entry["outcome"]] += 1
            suite = evaluation["config"]["suite"]
            compatible.append(
                (
                    ts,
                    index,
                    {
                        "evaluation_id": eid,
                        "ts": ts.isoformat(),
                        "arm": read["arm"],
                        "status": evaluation.get("status"),
                        "repeats": suite.get("repeats"),
                        "cases": cases,
                        "counts": counts,
                    },
                )
            )
    compatible.sort(key=lambda item: (item[0], item[1]))
    entries = [item[2] for item in compatible]

    arms: dict[str, list[str]] = {}
    for entry in entries:
        arms.setdefault(entry["arm"], []).append(entry["evaluation_id"])
    arm_list = [{"arm": a, "evaluations": ids, "count": len(ids)} for a, ids in arms.items()]

    out: dict[str, Any] = {
        "source": source,
        "window": window,
        "compatible": entries,
        "exclusions": exclusions,
        "arms": arm_list,
    }
    if reference_arm is None and candidate_arm is None:
        return out
    if reference_arm is None or candidate_arm is None:
        raise _fail(
            "optimize_arm_selection_incomplete", "Select both a reference and a candidate arm."
        )
    if reference_arm == candidate_arm:
        raise _fail("optimize_same_arm", "The reference and candidate arms must differ.")
    for selected in (reference_arm, candidate_arm):
        if selected not in arms:
            raise _fail("optimize_unknown_arm", f"No compatible evaluation for arm {selected!r}.")

    def side(arm: str) -> list[dict[str, Any]]:
        return [e for e in entries if e["arm"] == arm]

    ref_evals, cand_evals = side(reference_arm), side(candidate_arm)
    paired_cases: list[dict[str, Any]] = []
    for case_id in source["case_ids"] if source else []:

        def pick(evals: list[dict[str, Any]], case_id: str = case_id) -> list[dict[str, Any]]:
            return [
                {"evaluation_id": e["evaluation_id"], **c}
                for e in evals
                for c in e["cases"]
                if c["id"] == case_id
            ]

        ref, cand = pick(ref_evals), pick(cand_evals)
        paired = (
            len(ref) == 1
            and len(cand) == 1
            and ref[0]["outcome"] in ("passed", "failed")
            and cand[0]["outcome"] in ("passed", "failed")
        )
        paired_cases.append({"id": case_id, "reference": ref, "candidate": cand, "paired": paired})
    out["paired"] = {
        "reference_arm": reference_arm,
        "candidate_arm": candidate_arm,
        "reference_evaluations": [e["evaluation_id"] for e in ref_evals],
        "candidate_evaluations": [e["evaluation_id"] for e in cand_evals],
        "cases": paired_cases,
        "paired_cases": sum(1 for c in paired_cases if c["paired"]),
    }
    return out
