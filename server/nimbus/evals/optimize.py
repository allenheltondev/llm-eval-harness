"""Select compatible evaluation history for suite optimization.

Pure functions over stored-evaluation dicts: decide which evaluations of a suite
measured the same thing (same case definitions, rubric and threshold), and pair
the reference and candidate arms case by case.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

_STATUS_OUTCOME = {
    "passed": "passed",
    "failed": "failed",
    "error": "error",
    "judge_error": "error",
}


class OptimizeError(Exception):
    """Raised for an invalid window or arm selection; ``code`` is machine-readable."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


class _Malformed(Exception):
    pass


def _parse_ts(value: Any) -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise _Malformed(f"unreadable timestamp {value!r}") from exc
    else:
        raise _Malformed("unreadable timestamp")
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _bound(value: Any) -> datetime | None:
    if value is None:
        return None
    try:
        return _parse_ts(value)
    except _Malformed as exc:
        raise OptimizeError("optimize_window_invalid", str(exc)) from exc


def _fingerprint(obj: Any) -> str:
    blob = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _cases_of(ev: dict) -> dict[str, dict]:
    """Case id -> definition (without ``category``); raises on malformed cases."""
    cases = _dict(_dict(ev.get("config")).get("suite")).get("cases")
    if not isinstance(cases, list) or not cases:
        raise _Malformed("suite has no readable cases")
    out: dict[str, dict] = {}
    for case in cases:
        cid = case.get("id") if isinstance(case, dict) else None
        if not isinstance(cid, str) or not cid:
            raise _Malformed("a case has no readable id")
        if cid in out:
            raise _Malformed(f"duplicate case id {cid!r}")
        out[cid] = {k: v for k, v in case.items() if k != "category"}
    return out


def _threshold_of(ev: dict) -> float:
    value = _dict(_dict(ev.get("config")).get("suite")).get("pass_threshold")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        raise _Malformed("pass_threshold is not numeric")
    return value


def _rubric_identity(ev: dict) -> dict:
    config = _dict(ev.get("config"))
    grader = _dict(config.get("grader"))
    identity = {
        "rubric": config.get("rubric"),
        "provider": grader.get("provider"),
        "model_id": grader.get("model_id"),
        "system_prompt": grader.get("system_prompt"),
    }
    if "panel" in config and config["panel"] is not None:
        identity["panel"] = config["panel"]
    return identity


def _arm_name(ev: dict) -> str | None:
    name = _dict(_dict(ev.get("config")).get("arm")).get("name")
    return name if isinstance(name, str) else None


def _case_entry(cid: str, result_case: dict | None) -> dict:
    if result_case is None:
        return {
            "id": cid,
            "outcome": "missing",
            "status": None,
            "score": None,
            "scores": None,
            "repeats": [],
            "run_ids": [],
        }
    status = result_case.get("status")
    entry = {
        "id": cid,
        "outcome": _STATUS_OUTCOME.get(status, "error"),
        "status": status,
        "score": result_case.get("score"),
        "scores": result_case.get("scores"),
        "repeats": list(result_case.get("repeats") or []),
        "run_ids": list(result_case.get("run_ids") or []),
    }
    if result_case.get("error") is not None:
        entry["error"] = result_case["error"]
    return entry


def _compatible_entry(ev: dict, ts: datetime, case_ids: list[str]) -> dict:
    by_id = {}
    for rc in _dict(ev.get("result")).get("cases") or []:
        if isinstance(rc, dict) and isinstance(rc.get("id"), str):
            by_id.setdefault(rc["id"], rc)
    cases = [_case_entry(cid, by_id.get(cid)) for cid in case_ids]
    counts = {"passed": 0, "failed": 0, "error": 0, "missing": 0}
    for c in cases:
        counts[c["outcome"]] += 1
    suite = _dict(_dict(ev.get("config")).get("suite"))
    return {
        "evaluation_id": ev.get("id"),
        "ts": ev.get("ts") if isinstance(ev.get("ts"), str) else ts.isoformat(),
        "arm": _arm_name(ev),
        "status": ev.get("status"),
        "repeats": suite.get("repeats"),
        "cases": cases,
        "counts": counts,
    }


def _exclusion(ev_id: Any, reason: str, message: str, detail: Any = None) -> dict:
    out = {"evaluation_id": ev_id, "reason": reason, "message": message}
    if detail is not None:
        out["detail"] = detail
    return out


def _paired(entries: list[dict], ref: str, cand: str) -> dict:
    known = {e["arm"] for e in entries}
    for arm in (ref, cand):
        if arm not in known:
            raise OptimizeError("optimize_unknown_arm", f"arm {arm!r} has no compatible evaluation")
    ref_evals = [e for e in entries if e["arm"] == ref]
    cand_evals = [e for e in entries if e["arm"] == cand]
    case_ids = [c["id"] for c in ref_evals[0]["cases"]]

    def side(evals: list[dict], cid: str) -> list[dict]:
        out = []
        for e in evals:
            case = next(c for c in e["cases"] if c["id"] == cid)
            out.append({"evaluation_id": e["evaluation_id"], **case})
        return out

    cases = []
    for cid in case_ids:
        r, c = side(ref_evals, cid), side(cand_evals, cid)
        ok = (
            len(r) == 1
            and len(c) == 1
            and r[0]["outcome"] in ("passed", "failed")
            and c[0]["outcome"] in ("passed", "failed")
        )
        cases.append({"id": cid, "reference": r, "candidate": c, "paired": ok})
    return {
        "reference_arm": ref,
        "candidate_arm": cand,
        "reference_evaluations": [e["evaluation_id"] for e in ref_evals],
        "candidate_evaluations": [e["evaluation_id"] for e in cand_evals],
        "cases": cases,
        "paired_cases": sum(1 for c in cases if c["paired"]),
    }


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
    since_dt, until_dt = _bound(since), _bound(until)
    if since_dt and until_dt and since_dt > until_dt:
        raise OptimizeError("optimize_window_inverted", "since is after until")
    if (reference_arm is None) != (candidate_arm is None):
        raise OptimizeError(
            "optimize_arm_selection_incomplete",
            "select both a reference arm and a candidate arm",
        )
    if reference_arm is not None and reference_arm == candidate_arm:
        raise OptimizeError("optimize_same_arm", "reference and candidate arm must differ")

    exclusions: list[dict] = []
    candidates: list[tuple[datetime, dict, dict[str, dict], float]] = []
    for ev in evaluations or []:
        if not isinstance(ev, dict):
            exclusions.append(_exclusion(None, "malformed", "evaluation is not readable"))
            continue
        ev_id = ev.get("id")
        config = _dict(ev.get("config"))
        owner = config.get("user")
        if viewer_user is not None and owner is not None and owner != viewer_user:
            exclusions.append(_exclusion(None, "restricted", "evaluation belongs to another user"))
            continue
        if ev.get("kind") != "suite":
            exclusions.append(_exclusion(ev_id, "not_suite", "not a suite evaluation"))
            continue
        name = _dict(config.get("suite")).get("name")
        if name != suite_name:
            exclusions.append(_exclusion(ev_id, "different_suite", f"belongs to suite {name!r}"))
            continue
        ts: datetime | None = None
        try:
            if since_dt or until_dt:
                ts = _parse_ts(ev.get("ts"))
                if (since_dt and ts < since_dt) or (until_dt and ts > until_dt):
                    exclusions.append(
                        _exclusion(ev_id, "outside_window", "outside the selected window")
                    )
                    continue
        except _Malformed as exc:
            exclusions.append(_exclusion(ev_id, "malformed", str(exc)))
            continue
        if ev.get("status") != "completed" or not isinstance(ev.get("result"), dict):
            exclusions.append(
                _exclusion(ev_id, "incomplete", "evaluation did not complete with a result")
            )
            continue
        try:
            ts = ts or _parse_ts(ev.get("ts"))
            defs = _cases_of(ev)
            threshold = _threshold_of(ev)
        except _Malformed as exc:
            exclusions.append(_exclusion(ev_id, "malformed", str(exc)))
            continue
        candidates.append((ts, ev, defs, threshold))

    candidates.sort(key=lambda c: c[0])
    window = {
        "since": since_dt.isoformat() if since_dt else None,
        "until": until_dt.isoformat() if until_dt else None,
    }
    if not candidates:
        return _finish(None, window, [], exclusions, reference_arm, candidate_arm)

    _, canon, canon_defs, canon_threshold = candidates[-1]
    canon_rubric = _fingerprint(_rubric_identity(canon))
    def_fp = _fingerprint(sorted(canon_defs.items()))
    case_ids = list(canon_defs)
    source = {
        "suite_name": suite_name,
        "definition_fingerprint": def_fp,
        "case_ids": case_ids,
        "pass_threshold": canon_threshold,
        "rubric_fingerprint": canon_rubric,
        "canonical_evaluation_id": canon.get("id"),
    }

    compatible: list[dict] = []
    for ts, ev, defs, threshold in candidates:
        ev_id = ev.get("id")
        if set(defs) != set(canon_defs):
            missing = sorted(set(canon_defs) - set(defs))
            extra = sorted(set(defs) - set(canon_defs))
            exclusions.append(
                _exclusion(
                    ev_id,
                    "incompatible_case_definition",
                    "case ids differ from the canonical evaluation",
                    {"missing_case_ids": missing, "extra_case_ids": extra},
                )
            )
        elif defs != canon_defs:
            changed = sorted(c for c in defs if defs[c] != canon_defs[c])
            exclusions.append(
                _exclusion(
                    ev_id,
                    "incompatible_case_definition",
                    "case definitions differ from the canonical evaluation",
                    {"changed_case_ids": changed},
                )
            )
        elif _fingerprint(_rubric_identity(ev)) != canon_rubric:
            exclusions.append(
                _exclusion(
                    ev_id,
                    "incompatible_rubric",
                    "rubric or grader differs from the canonical evaluation",
                )
            )
        elif threshold != canon_threshold:
            exclusions.append(
                _exclusion(
                    ev_id,
                    "incompatible_threshold",
                    "pass threshold differs from the canonical evaluation",
                    {"pass_threshold": threshold, "canonical": canon_threshold},
                )
            )
        else:
            compatible.append(_compatible_entry(ev, ts, case_ids))
    return _finish(source, window, compatible, exclusions, reference_arm, candidate_arm)


def _finish(source, window, compatible, exclusions, reference_arm, candidate_arm) -> dict:
    groups: dict[str | None, list[str]] = {}
    for e in compatible:
        groups.setdefault(e["arm"], []).append(e["evaluation_id"])
    arms = [{"arm": a, "evaluations": ids, "count": len(ids)} for a, ids in groups.items()]
    out = {
        "source": source,
        "window": window,
        "compatible": compatible,
        "exclusions": exclusions,
        "arms": arms,
    }
    if reference_arm is not None:
        out["paired"] = _paired(compatible, reference_arm, candidate_arm)
    return out
