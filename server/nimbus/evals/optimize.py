"""Suite optimization: select stored evaluations that are comparable.

``select_compatible_history`` is pure. It takes stored-evaluation dicts and
returns a JSON-able preview: the compatible evaluations, why the others were
excluded, and (when a reference and a candidate arm are chosen) paired outcomes.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from nimbus.errors import BadRequestError

_ERROR_STATUSES = {"error", "judge_error"}


class OptimizeError(BadRequestError):
    """Invalid optimize selection; ``code`` names the reason."""


def _fail(code: str, message: str) -> OptimizeError:
    return OptimizeError(message, code=code)


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            dt = datetime.fromtimestamp(value, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _fingerprint(value: Any) -> str:
    blob = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _definitions(cfg: dict) -> dict[str, dict] | None:
    """Case id -> definition (every field but ``category``); ``None`` if malformed."""
    cases = _dict(cfg.get("suite")).get("cases")
    if not isinstance(cases, list) or not cases:
        return None
    out: dict[str, dict] = {}
    for case in cases:
        if not isinstance(case, dict):
            return None
        cid = case.get("id")
        if not isinstance(cid, str) or not cid or cid in out:
            return None
        out[cid] = {k: v for k, v in case.items() if k != "category"}
    return out


def _threshold(cfg: dict) -> float | None:
    value = _dict(cfg.get("suite")).get("pass_threshold")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _rubric_identity(cfg: dict) -> dict:
    ident = {"rubric": cfg.get("rubric"), "grader": {}}
    grader = _dict(cfg.get("grader"))
    for key in ("provider", "model_id", "system_prompt"):
        ident["grader"][key] = grader.get(key)
    if "panel" in cfg and cfg["panel"] is not None:
        ident["panel"] = cfg["panel"]
    return ident


def _case_view(cid: str, row: dict | None) -> dict:
    if row is None:
        return {
            "id": cid,
            "outcome": "missing",
            "status": None,
            "score": None,
            "scores": None,
            "repeats": [],
            "run_ids": [],
        }
    status = row.get("status")
    if status == "passed":
        outcome = "passed"
    elif status == "failed":
        outcome = "failed"
    else:
        outcome = "error"
    view = {
        "id": cid,
        "outcome": outcome,
        "status": status,
        "score": row.get("score"),
        "scores": row.get("scores"),
        "repeats": list(row.get("repeats") or []),
        "run_ids": list(row.get("run_ids") or []),
    }
    if row.get("error") is not None:
        view["error"] = row["error"]
    elif status in _ERROR_STATUSES:
        view["error"] = status
    return view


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
    since_dt = _parse_ts(since) if since is not None else None
    until_dt = _parse_ts(until) if until is not None else None
    if (since is not None and since_dt is None) or (until is not None and until_dt is None):
        raise _fail("optimize_window_invalid", "since/until must be datetimes or ISO strings")
    if since_dt and until_dt and since_dt > until_dt:
        raise _fail("optimize_window_inverted", "since must not be after until")
    if bool(reference_arm) != bool(candidate_arm):
        raise _fail(
            "optimize_arm_selection_incomplete", "select both a reference and a candidate arm"
        )
    if reference_arm and reference_arm == candidate_arm:
        raise _fail("optimize_same_arm", "reference and candidate arms must differ")

    exclusions: list[dict] = []

    def exclude(ev_id, reason, message, detail=None):
        entry = {"evaluation_id": ev_id, "reason": reason, "message": message}
        if detail is not None:
            entry["detail"] = detail
        exclusions.append(entry)

    candidates: list[dict] = []
    for ev in evaluations or []:
        if not isinstance(ev, dict):
            exclude(None, "malformed", "Evaluation record is unreadable")
            continue
        ev_id = ev.get("id")
        cfg = _dict(ev.get("config"))
        owner = cfg.get("user")
        if viewer_user is not None and owner is not None and owner != viewer_user:
            exclude(None, "restricted", "Evaluation belongs to another user")
            continue
        if ev.get("kind") != "suite":
            exclude(ev_id, "not_suite", "Not a suite evaluation")
            continue
        if _dict(cfg.get("suite")).get("name") != suite_name:
            exclude(
                ev_id,
                "different_suite",
                "Belongs to a different suite",
                {"suite_name": _dict(cfg.get("suite")).get("name")},
            )
            continue
        ts = _parse_ts(ev.get("ts"))
        if ts is None:
            exclude(ev_id, "malformed", "Timestamp is unreadable")
            continue
        if (since_dt and ts < since_dt) or (until_dt and ts > until_dt):
            exclude(ev_id, "outside_window", "Outside the selected date window")
            continue
        result = ev.get("result")
        if ev.get("status") != "completed" or not isinstance(result, dict):
            exclude(
                ev_id,
                "incomplete",
                "Evaluation did not complete with a result",
                {"status": ev.get("status")},
            )
            continue
        defs = _definitions(cfg)
        if defs is None:
            exclude(ev_id, "malformed", "Case definitions are unreadable, empty or duplicated")
            continue
        threshold = _threshold(cfg)
        if threshold is None:
            exclude(ev_id, "malformed", "Pass threshold is not numeric")
            continue
        if not isinstance(result.get("cases"), list):
            exclude(ev_id, "malformed", "Result cases are unreadable")
            continue
        candidates.append({"ev": ev, "ts": ts, "cfg": cfg, "defs": defs, "threshold": threshold})

    window = {"since": _iso(since_dt), "until": _iso(until_dt)}
    if not candidates:
        out = {
            "source": None,
            "window": window,
            "compatible": [],
            "exclusions": exclusions,
            "arms": [],
        }
        if reference_arm and candidate_arm:
            raise _fail(
                "optimize_unknown_arm", f"No compatible evaluation for arm {reference_arm!r}"
            )
        return out

    canon = max(candidates, key=lambda c: c["ts"])
    canon_rubric = _rubric_identity(canon["cfg"])
    canon_fp = _fingerprint(canon["defs"])
    rubric_fp = _fingerprint(canon_rubric)
    compatible_src: list[dict] = []
    for c in candidates:
        ev_id = c["ev"].get("id")
        if c["defs"] != canon["defs"]:
            ids_a, ids_b = set(c["defs"]), set(canon["defs"])
            changed = sorted(i for i in ids_a & ids_b if c["defs"][i] != canon["defs"][i])
            exclude(
                ev_id,
                "incompatible_case_definition",
                "Case definitions differ from the latest evaluation",
                {
                    "missing": sorted(ids_b - ids_a),
                    "extra": sorted(ids_a - ids_b),
                    "changed": changed,
                },
            )
        elif _fingerprint(_rubric_identity(c["cfg"])) != rubric_fp:
            exclude(
                ev_id, "incompatible_rubric", "Rubric or grader differs from the latest evaluation"
            )
        elif c["threshold"] != canon["threshold"]:
            exclude(
                ev_id,
                "incompatible_threshold",
                "Pass threshold differs from the latest evaluation",
                {"threshold": c["threshold"], "expected": canon["threshold"]},
            )
        else:
            compatible_src.append(c)

    compatible_src.sort(key=lambda c: c["ts"])
    case_ids = sorted(canon["defs"])
    compatible: list[dict] = []
    for c in compatible_src:
        ev = c["ev"]
        rows: dict[str, dict] = {}
        for row in ev["result"]["cases"]:
            if isinstance(row, dict) and isinstance(row.get("id"), str):
                rows.setdefault(row["id"], row)
        cases = [_case_view(cid, rows.get(cid)) for cid in case_ids]
        counts = {"passed": 0, "failed": 0, "error": 0, "missing": 0}
        for v in cases:
            counts[v["outcome"]] += 1
        arm = _dict(c["cfg"].get("arm")).get("name")
        compatible.append(
            {
                "evaluation_id": ev.get("id"),
                "ts": _iso(c["ts"]),
                "arm": arm if isinstance(arm, str) else None,
                "status": ev.get("status"),
                "repeats": _dict(c["cfg"].get("suite")).get("repeats"),
                "cases": cases,
                "counts": counts,
            }
        )

    arm_map: dict[Any, list[str]] = {}
    for e in compatible:
        arm_map.setdefault(e["arm"], []).append(e["evaluation_id"])
    arms = [
        {"arm": a, "evaluations": ids, "count": len(ids)}
        for a, ids in sorted(arm_map.items(), key=lambda kv: (kv[0] is None, str(kv[0])))
    ]

    out: dict[str, Any] = {
        "source": {
            "suite_name": suite_name,
            "definition_fingerprint": canon_fp,
            "case_ids": case_ids,
            "pass_threshold": canon["threshold"],
            "rubric_fingerprint": rubric_fp,
            "canonical_evaluation_id": canon["ev"].get("id"),
        },
        "window": window,
        "compatible": compatible,
        "exclusions": exclusions,
        "arms": arms,
    }

    if reference_arm and candidate_arm:
        for name in (reference_arm, candidate_arm):
            if name not in arm_map:
                raise _fail("optimize_unknown_arm", f"No compatible evaluation for arm {name!r}")
        ref_evs = [e for e in compatible if e["arm"] == reference_arm]
        cand_evs = [e for e in compatible if e["arm"] == candidate_arm]
        paired_cases = []
        for i, cid in enumerate(case_ids):

            def side(evs, i=i):
                return [{"evaluation_id": e["evaluation_id"], **e["cases"][i]} for e in evs]

            ref, cand = side(ref_evs), side(cand_evs)
            ok = (
                len(ref) == 1
                and len(cand) == 1
                and ref[0]["outcome"] in ("passed", "failed")
                and cand[0]["outcome"] in ("passed", "failed")
            )
            paired_cases.append({"id": cid, "reference": ref, "candidate": cand, "paired": ok})
        out["paired"] = {
            "reference_arm": reference_arm,
            "candidate_arm": candidate_arm,
            "reference_evaluations": [e["evaluation_id"] for e in ref_evs],
            "candidate_evaluations": [e["evaluation_id"] for e in cand_evs],
            "cases": paired_cases,
            "paired_cases": sum(1 for c in paired_cases if c["paired"]),
        }
    return out
