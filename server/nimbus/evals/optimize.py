"""Select compatible evaluation history for suite optimization.

Pure function over stored-evaluation dicts: decides which evaluations of a suite
can be compared (same case definitions, rubric and threshold as the latest
completed one), says why the others were excluded, and optionally pairs a
reference arm with a candidate arm per case. Repeats stay within their own
evaluation.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from nimbus.errors import BadRequestError

_ERROR_STATUSES = {"error", "judge_error"}


class OptimizeError(BadRequestError):
    """Invalid optimize selection; `.code` says which."""


def _err(code: str, message: str) -> OptimizeError:
    return OptimizeError(message, code=code)


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _fp(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


class _Malformed(Exception):
    pass


def _suite_view(ev: dict) -> tuple[dict, dict[str, dict], Any]:
    """Return (suite, {case_id: definition}, threshold) or raise _Malformed."""
    config = ev.get("config")
    suite = config.get("suite") if isinstance(config, dict) else None
    if not isinstance(suite, dict):
        raise _Malformed("config.suite is missing")
    cases = suite.get("cases")
    if not isinstance(cases, list) or not cases:
        raise _Malformed("suite has no readable cases")
    defs: dict[str, dict] = {}
    for case in cases:
        cid = case.get("id") if isinstance(case, dict) else None
        if not isinstance(cid, str) or not cid:
            raise _Malformed("a case has no readable id")
        if cid in defs:
            raise _Malformed("duplicate case id")
        defs[cid] = {k: v for k, v in case.items() if k != "category"}
    threshold = suite.get("pass_threshold")
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
        raise _Malformed("pass_threshold is not numeric")
    return suite, defs, threshold


def _rubric_fp(ev: dict) -> str:
    config = ev["config"]
    grader = config.get("grader") if isinstance(config.get("grader"), dict) else {}
    ident: dict[str, Any] = {
        "rubric": config.get("rubric"),
        "provider": grader.get("provider"),
        "model_id": grader.get("model_id"),
        "system_prompt": grader.get("system_prompt"),
    }
    if config.get("panel") is not None:
        ident["panel"] = config["panel"]
    return _fp(ident)


def _case_entry(cid: str, result_case: dict | None) -> dict:
    if result_case is None:
        return {
            "id": cid, "outcome": "missing", "status": None, "score": None,
            "scores": None, "repeats": [], "run_ids": [],
        }
    status = result_case.get("status")
    if status == "passed":
        outcome = "passed"
    elif status == "failed":
        outcome = "failed"
    else:
        outcome = "error"
    entry = {
        "id": cid,
        "outcome": outcome,
        "status": status,
        "score": result_case.get("score"),
        "scores": result_case.get("scores"),
        "repeats": list(result_case.get("repeats") or []),
        "run_ids": list(result_case.get("run_ids") or []),
    }
    if result_case.get("error") is not None:
        entry["error"] = result_case["error"]
    elif outcome == "error":
        entry["error"] = None
    return entry


def _entry(ev: dict, ts: datetime, case_ids: list[str]) -> dict:
    config = ev["config"]
    by_id: dict[str, dict] = {}
    result = ev.get("result")
    for rc in (result or {}).get("cases") or []:
        if isinstance(rc, dict) and isinstance(rc.get("id"), str):
            by_id.setdefault(rc["id"], rc)
    cases = [_case_entry(cid, by_id.get(cid)) for cid in case_ids]
    counts = {"passed": 0, "failed": 0, "error": 0, "missing": 0}
    for c in cases:
        counts[c["outcome"]] += 1
    arm = config.get("arm") if isinstance(config.get("arm"), dict) else {}
    return {
        "evaluation_id": ev.get("id"),
        "ts": ev.get("ts") if isinstance(ev.get("ts"), str) else ts.isoformat(),
        "arm": arm.get("name"),
        "status": ev.get("status"),
        "repeats": config["suite"].get("repeats"),
        "cases": cases,
        "counts": counts,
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
    start, end = _parse_dt(since), _parse_dt(until)
    if start and end and start > end:
        raise _err("optimize_window_inverted", "since must not be after until")
    if (reference_arm is None) != (candidate_arm is None):
        raise _err(
            "optimize_arm_selection_incomplete",
            "Select both a reference arm and a candidate arm",
        )
    if reference_arm is not None and reference_arm == candidate_arm:
        raise _err("optimize_same_arm", "Reference and candidate arms must differ")

    exclusions: list[dict] = []

    def exclude(ev_id, reason, message, detail=None):
        item = {"evaluation_id": ev_id, "reason": reason, "message": message}
        if detail is not None:
            item["detail"] = detail
        exclusions.append(item)

    # (ts, evaluation, case definitions, threshold)
    survivors: list[tuple[datetime, dict, dict[str, dict], Any]] = []
    for ev in evaluations or []:
        if not isinstance(ev, dict):
            exclude(None, "malformed", "Evaluation record is unreadable")
            continue
        ev_id = ev.get("id")
        config = ev.get("config") if isinstance(ev.get("config"), dict) else {}
        owner = config.get("user")
        if viewer_user is not None and owner is not None and owner != viewer_user:
            exclude(None, "restricted", "An evaluation you cannot access was excluded")
            continue
        if ev.get("kind") != "suite":
            exclude(ev_id, "not_suite", "Evaluation is not a suite evaluation")
            continue
        suite_cfg = config.get("suite")
        name = suite_cfg.get("name") if isinstance(suite_cfg, dict) else None
        if name != suite_name:
            exclude(ev_id, "different_suite", "Evaluation belongs to a different suite",
                    {"suite_name": name})
            continue
        ts = _parse_dt(ev.get("ts"))
        if ts is None:
            exclude(ev_id, "malformed", "Evaluation timestamp is unreadable")
            continue
        if (start and ts < start) or (end and ts > end):
            exclude(ev_id, "outside_window", "Evaluation is outside the date window")
            continue
        if ev.get("status") != "completed" or not isinstance(ev.get("result"), dict):
            exclude(ev_id, "incomplete", "Evaluation has not completed with a result",
                    {"status": ev.get("status")})
            continue
        try:
            _, defs, threshold = _suite_view(ev)
        except _Malformed as exc:
            exclude(ev_id, "malformed", f"Evaluation is malformed: {exc}")
            continue
        survivors.append((ts, ev, defs, threshold))

    window = {"since": _iso(start), "until": _iso(end)}
    if not survivors:
        return _finish(None, window, [], exclusions, reference_arm, candidate_arm)

    survivors.sort(key=lambda s: (s[0], str(s[1].get("id"))))
    c_ts, c_ev, c_defs, c_threshold = survivors[-1]
    c_def_fps = {cid: _fp(d) for cid, d in c_defs.items()}
    c_rubric = _rubric_fp(c_ev)
    case_ids = sorted(c_defs)
    source = {
        "suite_name": suite_name,
        "definition_fingerprint": _fp(c_def_fps),
        "case_ids": case_ids,
        "pass_threshold": c_threshold,
        "rubric_fingerprint": c_rubric,
        "canonical_evaluation_id": c_ev.get("id"),
    }

    compatible: list[dict] = []
    for ts, ev, defs, threshold in survivors:
        ev_id = ev.get("id")
        missing = sorted(set(c_defs) - set(defs))
        extra = sorted(set(defs) - set(c_defs))
        changed = sorted(c for c in set(defs) & set(c_defs) if _fp(defs[c]) != c_def_fps[c])
        if missing or extra or changed:
            exclude(ev_id, "incompatible_case_definition",
                    "Case definitions differ from the latest completed evaluation",
                    {"missing_case_ids": missing, "extra_case_ids": extra,
                     "changed_case_ids": changed})
        elif _rubric_fp(ev) != c_rubric:
            exclude(ev_id, "incompatible_rubric",
                    "Rubric or grader differs from the latest completed evaluation")
        elif threshold != c_threshold:
            exclude(ev_id, "incompatible_threshold",
                    "Pass threshold differs from the latest completed evaluation",
                    {"pass_threshold": threshold, "expected": c_threshold})
        else:
            compatible.append(_entry(ev, ts, case_ids))
    return _finish(source, window, compatible, exclusions, reference_arm, candidate_arm)


def _finish(source, window, compatible, exclusions, reference_arm, candidate_arm) -> dict:
    arms: dict[Any, list[str]] = {}
    for e in compatible:
        arms.setdefault(e["arm"], []).append(e["evaluation_id"])
    out: dict[str, Any] = {
        "source": source,
        "window": window,
        "compatible": compatible,
        "exclusions": exclusions,
        "arms": [
            {"arm": a, "evaluations": ids, "count": len(ids)}
            for a, ids in sorted(arms.items(), key=lambda kv: str(kv[0]))
        ],
    }
    if reference_arm is None:
        return out
    for arm in (reference_arm, candidate_arm):
        if arm not in arms:
            raise _err("optimize_unknown_arm", f"No compatible evaluation for arm {arm!r}")
    ref = [e for e in compatible if e["arm"] == reference_arm]
    cand = [e for e in compatible if e["arm"] == candidate_arm]
    cases = []
    for cid in (source["case_ids"] if source else []):
        r, c = _pick(ref, cid), _pick(cand, cid)
        paired = (
            len(r) == 1 and len(c) == 1
            and r[0]["outcome"] in ("passed", "failed")
            and c[0]["outcome"] in ("passed", "failed")
        )
        cases.append({"id": cid, "reference": r, "candidate": c, "paired": paired})
    out["paired"] = {
        "reference_arm": reference_arm,
        "candidate_arm": candidate_arm,
        "reference_evaluations": [e["evaluation_id"] for e in ref],
        "candidate_evaluations": [e["evaluation_id"] for e in cand],
        "cases": cases,
        "paired_cases": sum(1 for c in cases if c["paired"]),
    }
    return out


def _pick(evs: list[dict], cid: str) -> list[dict]:
    return [
        {"evaluation_id": e["evaluation_id"], **next(x for x in e["cases"] if x["id"] == cid)}
        for e in evs
    ]
