"""End-to-end verification of the trajectory comparison engines (#127).

``synthetic_scenario()`` builds a fully synthetic pair of attempts (a native
transcript with detailed evidence and a summary-only Updraft job) with
known counts and a sentinel secret planted only in raw trace fields.
``verify_trajectory_workflow()`` drives the #123-#126 engines over it with
no live services and reports one pass/fail check per behaviour. The report
never contains the sentinel.
"""

from __future__ import annotations

import copy
import json
from typing import Any

from nimbus.agentjobs.trajectory import (
    TrajectoryAccessError,
    compare_attempts,
    normalize_native_run,
    normalize_updraft_job,
)
from nimbus.agentjobs.trajectory_alignment import align_timelines
from nimbus.agentjobs.trajectory_export import (
    export_html,
    export_json,
    filter_comparison,
    share_link,
    swap_comparison,
)
from nimbus.agentjobs.trajectory_metrics import compare_metrics
from nimbus.agentjobs.trajectory_trace import (
    TRACE_FORMAT,
    TRACE_VERSION,
    attach_trace,
    remove_trace,
)

SENTINEL_SECRET = "SENTINEL-SECRET-d41d8cd98f00b204"
NATIVE_ID = "synthetic-run-native"
UPDRAFT_ID = "synthetic-stack#synthetic-job"
CASE_ID = "synthetic-case"
OWNER = "synthetic-owner"


def _event(event_id: str, kind: str, path: str, status: str, second: int) -> dict[str, Any]:
    return {
        "id": event_id, "type": kind, "path": path, "status": status,
        "timestamp": f"2026-01-01T00:00:{second:02d}Z", "duration_ms": 100,
        "summary": f"{kind} {path}",
        # Raw fields the trace validator must drop.
        "arguments": {"token_value": SENTINEL_SECRET},
        "output": f"raw output {SENTINEL_SECRET}",
    }


def synthetic_scenario() -> dict[str, Any]:
    """A synthetic native-vs-Updraft pair with known counts."""
    left_events = [
        _event("l1", "read", "src/app.py", "success", 0),
        _event("l2", "edit", "src/app.py", "failed", 5),
        _event("l3", "edit", "src/app.py", "success", 9),
        _event("l4", "test", "tests/test_app.py", "success", 14),
    ]
    right_events = [
        _event("r1", "read", "src/app.py", "success", 0),
        _event("r2", "read", "src/util.py", "success", 3),
        _event("r3", "edit", "src/app.py", "success", 8),
        _event("r4", "test", "tests/test_app.py", "success", 12),
    ]
    run = {
        "id": NATIVE_ID,
        "model_id": "synthetic-model",
        "status": "completed",
        "config": {"case_id": CASE_ID, "user": OWNER},
        "system_prompt": "synthetic",
        "user_prompt": "synthetic",
        "tool_transcript": [
            {"tool_use_id": f"t{i}", "name": name,
             "input": {"path": path, "note": SENTINEL_SECRET},
             "output": f"raw output {SENTINEL_SECRET}",
             "duration_ms": 100, "error": error}
            for i, (name, path, error) in enumerate([
                ("read_file", "src/app.py", None),
                ("str_replace", "src/app.py", "conflict"),
                ("str_replace", "src/app.py", None),
                ("pytest", "tests/test_app.py", None),
            ], 1)
        ],
    }
    job = {
        "id": UPDRAFT_ID, "stack": "synthetic-stack", "job_id": "synthetic-job",
        "kind": "implement", "status": "completed", "outcome": "success",
        "tags": {"task_id": CASE_ID, "team": "synthetic-team", "trial": 1},
        "steps": [
            {"kind": kind, "run_id": f"step-{i}", "agent": "synthetic-agent",
             "model": "synthetic-model", "outcome": "success"}
            for i, kind in enumerate(["plan", "implement", "review"], 1)
        ],
    }
    return {
        "sentinel_secret": SENTINEL_SECRET,
        "native_attempt": normalize_native_run(run),
        "updraft_attempt": normalize_updraft_job(job),
        "left_trace": {
            "format": TRACE_FORMAT, "version": TRACE_VERSION,
            "attempt": {"job_id": NATIVE_ID}, "events": left_events},
        "right_trace": {
            "format": TRACE_FORMAT, "version": TRACE_VERSION,
            "attempt": {"job_id": UPDRAFT_ID}, "events": right_events},
        "expected": {
            "left_events": 4, "right_events": 4, "right_steps": 3,
            "first_divergence_index": 1, "recovered_errors": 1},
        "_raw": {"run": run, "job": job},
    }


def _metric(rows: list[dict[str, Any]], name: str) -> dict[str, Any]:
    return next(row for row in rows if row["metric"] == name)


def verify_trajectory_workflow(scenario: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run the engines over the scenario; ``ok`` only if every check passes."""
    scenario = scenario if scenario is not None else synthetic_scenario()
    sentinel = scenario["sentinel_secret"]
    expected = scenario["expected"]
    native, updraft = scenario["native_attempt"], scenario["updraft_attempt"]
    raw = scenario.get("_raw") or synthetic_scenario()["_raw"]
    checks: list[dict[str, Any]] = []
    counts: dict[str, Any] = {}

    def check(check_id: str, fn: Any) -> None:
        try:
            ok, detail = fn()
        except Exception as exc:  # a crashing engine is a failed check
            ok, detail = False, f"raised {type(exc).__name__}"
        checks.append({"id": check_id, "ok": bool(ok), "detail": detail})

    # Attach both traces (pure state transitions).
    attached_left = attach_trace(None, "left", scenario["left_trace"], attempt=native)
    state = attached_left["state"]
    attached_right = attach_trace(state, "right", scenario["right_trace"], attempt=updraft)
    state = attached_right["state"]
    left_events = ((state.get("left") or {}).get("trace") or {}).get("events") or []
    right_events = ((state.get("right") or {}).get("trace") or {}).get("events") or []
    counts.update(left_events=len(left_events), right_events=len(right_events),
                  right_steps=len(updraft.get("steps") or []))

    def known_counts() -> tuple[bool, str]:
        want = {k: expected[k] for k in ("left_events", "right_events", "right_steps")}
        got = {k: counts[k] for k in want}
        return got == want, f"expected {want}, got {got}"

    def attach() -> tuple[bool, str]:
        ok = attached_left["ok"] and attached_right["ok"]
        labelled = all(state[s]["evidence_label"] == "user-supplied" for s in ("left", "right")
                       ) if ok else False
        cleaned = sentinel not in json.dumps(state)
        removed = remove_trace(state, "left")
        kept = removed["left"] is None and removed["right"] is not None
        return ok and labelled and cleaned and kept, (
            "both traces attached, labelled user-supplied, raw fields omitted, "
            "removal keeps the other side")

    def invalid() -> tuple[bool, str]:
        bad = {
            "malformed_json": "{not json",
            "unsupported_format": {**scenario["left_trace"], "format": "other"},
            "identity_mismatch": {**scenario["left_trace"], "attempt": {"job_id": "someone-else"}},
            "malformed_event": {**scenario["left_trace"], "events": [{"id": "x"}]},
        }
        seen = {}
        for code, payload in bad.items():
            res = attach_trace(state, "left", payload, attempt=native)
            codes = {e["code"] for e in res["errors"]}
            seen[code] = (not res["ok"]) and code in codes and res["state"] == state
        return all(seen.values()), f"refused with state unchanged: {seen}"

    alignment = align_timelines(left_events, right_events)

    def divergence() -> tuple[bool, str]:
        got = alignment["first_divergence_index"]
        return got == expected["first_divergence_index"], (
            f"first divergence at row {got}, expected {expected['first_divergence_index']}")

    metrics_full = compare_metrics(native, updraft, left_trace=state["left"],
                                   right_trace=state["right"])
    metrics_summary = compare_metrics(native, updraft, left_trace=state["left"])
    counts["recovered_errors"] = _metric(metrics_full["rows"], "recovered_errors")["left"]

    def recovery() -> tuple[bool, str]:
        got = counts["recovered_errors"]
        return got == expected["recovered_errors"], (
            f"left recovered {got} error(s), expected {expected['recovered_errors']}")

    def unknown_vs_zero() -> tuple[bool, str]:
        known = _metric(metrics_full["rows"], "recovered_errors")
        unknown = _metric(metrics_summary["rows"], "recovered_errors")
        ok = (known["right"] == 0 and known["coverage"]["right"] == "full"
              and unknown["right"] is None and unknown["coverage"]["right"] == "unavailable"
              and unknown["delta"] is None)
        return ok, ("right side with an attached trace has a real zero (coverage full); "
                    "summary-only right side is unknown (None, unavailable) with no delta")

    comparison = {
        "attempts": [
            {"identity": {"attempt_id": NATIVE_ID}, "source": "native_run",
             "events": copy.deepcopy(left_events), "attachment": True},
            {"identity": {"attempt_id": UPDRAFT_ID}, "source": "updraft_job",
             "events": copy.deepcopy(right_events), "attachment": True}],
        "metrics": copy.deepcopy(metrics_full["rows"]),
        "flags": [],
    }

    def filt() -> tuple[bool, str]:
        errors = filter_comparison(comparison, errors_only=True)
        reads = filter_comparison(comparison, action_types=["read"])
        reset = filter_comparison(comparison)
        ok = (errors["counts"] == {"left": {"filtered": 1, "total": 4},
                                   "right": {"filtered": 0, "total": 4}}
              and reads["counts"]["left"]["filtered"] == 1
              and reads["counts"]["right"]["filtered"] == 2
              and reset["counts"]["left"]["filtered"] == 4)
        return ok, "errors-only 1/0 of 4, reads 1/2, reset restores 4/4"

    def swap() -> tuple[bool, str]:
        swapped = swap_comparison(comparison)
        again = swap_comparison(swapped)
        row = _metric(swapped["metrics"], "recovered_errors")
        ok = (swapped["attempts"][0]["identity"]["attempt_id"] == UPDRAFT_ID
              and row["left"] == 0 and row["right"] == expected["recovered_errors"]
              and again["attempts"] == comparison["attempts"])
        return ok, "sides and metric values swap; swapping twice restores the original"

    def export() -> tuple[bool, str]:
        unsafe = copy.deepcopy(comparison)
        unsafe["attempts"][0]["steps"] = copy.deepcopy(native["steps"])
        unsafe["raw_traces"] = [scenario["left_trace"], scenario["right_trace"]]
        planted = sentinel in json.dumps(unsafe)  # the test is not vacuous
        out_json, out_html = export_json(unsafe), export_html(unsafe)
        clean = sentinel not in out_json and sentinel not in out_html
        offline = "http://" not in out_html and "https://" not in out_html
        return planted and clean and offline, (
            "raw fields planted in the input; JSON and HTML exports omit them "
            "and the HTML has no remote resources")

    def denied() -> tuple[bool, str]:
        if not raw:
            return False, "scenario has no raw records to check access with"
        try:
            compare_attempts(raw["run"], raw["job"], left_source="native_run",
                             right_source="updraft_job", viewer_user="intruder")
        except TrajectoryAccessError as exc:
            leak = NATIVE_ID in str(exc) or sentinel in str(exc)
            link = share_link("https://example.invalid/compare", {
                "attempts": [{"identity": {"attempt_id": NATIVE_ID}, "accessible": False}]})
            ok = not leak and not link["ok"] and link["url"] is None and NATIVE_ID not in str(link)
            return ok, "a non-owner is refused without identity leakage; share link refuses"
        return False, "a non-owner was not refused"

    check("known_counts", known_counts)
    check("attach_trace", attach)
    check("invalid_attachment", invalid)
    check("divergence", divergence)
    check("recovery", recovery)
    check("unknown_vs_zero", unknown_vs_zero)
    check("filter", filt)
    check("swap", swap)
    check("export_redacted", export)
    check("access_denied", denied)
    return {"ok": all(c["ok"] for c in checks), "checks": checks, "counts": counts}
