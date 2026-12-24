"""End-to-end verification of trajectory comparison with no live services (#127).

``synthetic_scenario`` builds two attempts and two traces with known counts and
one sentinel secret. ``verify_trajectory_workflow`` pushes them through the
#122-#126 engines (normalize, attach, align, metrics, filter, swap, export,
access) and checks each step against those counts. The sentinel is planted
only in raw fields (tool input/output, trace ``raw``/``input``/``output``)
that the engines must omit or redact, so seeing it in any output is a failure.

Run it as ``python -m nimbus.agentjobs.trajectory_verification``.
"""

from __future__ import annotations

import copy
import json
import sys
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
    EVIDENCE_LABEL,
    TRACE_FORMAT,
    TRACE_VERSION,
    attach_trace,
    remove_trace,
)

SENTINEL_SECRET = "SENTINEL-SECRET-9f2c41d7"
BASE_SHA = "b" * 40
TASK_ID = "synthetic-task"

# (type, target, status): five left events, one failed test later retried.
_LEFT = [
    ("read", "src/app.py", "success"),
    ("edit", "src/app.py", "success"),
    ("test", "tests/test_app.py", "failed"),
    ("edit", "src/app.py", "success"),
    ("test", "tests/test_app.py", "success"),
]
# Four right events: reads a second file, then edits and tests once.
_RIGHT = [
    ("read", "src/app.py", "success"),
    ("read", "src/util.py", "success"),
    ("edit", "src/app.py", "success"),
    ("test", "tests/test_app.py", "success"),
]
_NATIVE_TOOL = {"read": "read_file", "edit": "str_replace_editor", "test": "pytest"}


def _trace(job_id: str, rows: list[tuple[str, str, str]]) -> dict[str, Any]:
    events = []
    for i, (kind, target, status) in enumerate(rows):
        events.append({
            "id": f"{job_id}-e{i + 1}", "type": kind, "path": target, "status": status,
            "timestamp": f"2026-01-01T00:00:{i * 5:02d}Z", "duration_ms": 10 + i,
            "summary": f"{kind} {target}",
            # Raw fields the validator and exports must drop.
            "raw": f"payload {SENTINEL_SECRET}",
            "input": {"note": SENTINEL_SECRET},
            "output": f"out {SENTINEL_SECRET}",
        })
    return {"format": TRACE_FORMAT, "version": TRACE_VERSION,
            "attempt": {"job_id": job_id}, "events": events}


def _native_run() -> dict[str, Any]:
    transcript = []
    for i, (kind, target, status) in enumerate(_LEFT):
        transcript.append({
            "tool_use_id": f"t{i + 1}", "name": _NATIVE_TOOL[kind],
            "input": {"path": target, "note": SENTINEL_SECRET},
            "output": f"result {SENTINEL_SECRET}", "duration_ms": 10 + i,
            "error": "assertion failed" if status == "failed" else None,
        })
    return {"id": "native-1", "model_id": "model-a", "status": "completed",
            "system_prompt": "Fix it.", "user_prompt": "Fix the bug.",
            "config": {"case_id": TASK_ID, "user": "alice"},
            "tool_transcript": transcript, "metrics": {"input_tokens": 100, "output_tokens": 50}}


def _updraft_job() -> dict[str, Any]:
    kinds = ("implement", "review", "verify")
    return {"id": "stack#job-1", "stack": "team-stack", "job_id": "job-1",
            "kind": "implement", "status": "completed", "outcome": "merged",
            "repository": "example/repo", "issue": 1, "verification_passed": True,
            "tags": {"task_id": TASK_ID, "arm": "arm-b", "trial": 1},
            "ran": {"base_sha": BASE_SHA},
            "config": {"user": "alice"},
            "steps": [{"kind": k, "agent": "agent", "model": "model-b", "run_id": f"r{i}",
                       "outcome": "ok", "verification_passed": k == "verify"}
                      for i, k in enumerate(kinds)]}


def synthetic_scenario() -> dict[str, Any]:
    """Two attempts and two traces with known counts and a sentinel secret."""
    return {
        "sentinel_secret": SENTINEL_SECRET,
        "native_attempt": normalize_native_run(_native_run()),
        "updraft_attempt": normalize_updraft_job(_updraft_job()),
        "left_trace": _trace("native-1", _LEFT),
        "right_trace": _trace("stack#job-1", _RIGHT),
        "expected": {
            "left_events": len(_LEFT),
            "right_events": len(_RIGHT),
            "right_steps": 3,
            # Row 0 matches (read app.py); row 1 is the right-only util read.
            "first_divergence_index": 1,
            "recovered_errors": 1,
        },
    }


def _row(metrics: dict[str, Any], name: str) -> dict[str, Any]:
    return next(r for r in metrics["rows"] if r["metric"] == name)


def verify_trajectory_workflow(scenario: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run the workflow on synthetic data; ``ok`` only if every check passes."""
    scenario = copy.deepcopy(scenario) if scenario is not None else synthetic_scenario()
    expected = scenario["expected"]
    sentinel = scenario["sentinel_secret"]
    native, updraft = scenario["native_attempt"], scenario["updraft_attempt"]
    checks: list[dict[str, Any]] = []

    def check(check_id: str, ok: bool, detail: str) -> None:
        checks.append({"id": check_id, "ok": bool(ok), "detail": detail})

    left_raw, right_raw = scenario["left_trace"], scenario["right_trace"]
    counts = {
        "left_events": len(left_raw.get("events") or []),
        "right_events": len(right_raw.get("events") or []),
        "right_steps": len(updraft.get("steps") or []),
        "first_divergence_index": None,
        "recovered_errors": None,
    }

    check("known_counts",
          native["evidence_level"] == "detailed" and updraft["evidence_level"] == "step_summary"
          and all(counts[k] == expected[k] for k in ("left_events", "right_events", "right_steps")),
          f"left events {counts['left_events']} (expected {expected['left_events']}), "
          f"right events {counts['right_events']} (expected {expected['right_events']}), "
          f"right steps {counts['right_steps']} (expected {expected['right_steps']}); "
          f"evidence {native['evidence_level']} / {updraft['evidence_level']}")

    # Attach both traces, as the browser does.
    left_attach = attach_trace(None, "left", left_raw, attempt=native)
    right_attach = attach_trace(left_attach["state"], "right", right_raw, attempt=updraft)
    attached = left_attach["ok"] and right_attach["ok"]
    state = right_attach["state"]
    left = (state.get("left") or {}).get("trace") or {}
    right = (state.get("right") or {}).get("trace") or {}
    check("attach_trace",
          attached and state["left"]["evidence_label"] == EVIDENCE_LABEL
          and len(left.get("events") or []) == counts["left_events"]
          and len(right.get("events") or []) == counts["right_events"]
          and sentinel not in json.dumps(state),
          f"attached {len(left.get('events') or [])} left and {len(right.get('events') or [])} "
          f"right events labelled {EVIDENCE_LABEL}; raw fields dropped")

    bad_json = attach_trace(state, "left", "{not json")
    wrong_id = attach_trace(state, "right", {**right_raw, "attempt": {"job_id": "other-job"}},
                            attempt=updraft)
    codes = [e["code"] for e in bad_json["errors"] + wrong_id["errors"]]
    check("invalid_attachment",
          not bad_json["ok"] and not wrong_id["ok"] and bad_json["state"] == state
          and wrong_id["state"] == state
          and "malformed_json" in codes and "identity_mismatch" in codes
          and remove_trace(state, "left")["right"] == state["right"],
          f"refused with {codes}; existing attachments unchanged")

    alignment = align_timelines(left, right)
    counts["first_divergence_index"] = alignment["first_divergence_index"]
    check("divergence", alignment["first_divergence_index"] == expected["first_divergence_index"],
          f"first divergence at row {alignment['first_divergence_index']} "
          f"(expected {expected['first_divergence_index']})")

    metrics = compare_metrics(native, updraft, left_trace=left, right_trace=right)
    recovered = _row(metrics, "recovered_errors")
    counts["recovered_errors"] = recovered["left"]
    check("recovery", recovered["left"] == expected["recovered_errors"],
          f"left recovered {recovered['left']} error(s) (expected {expected['recovered_errors']}), "
          f"right {recovered['right']}")

    # A summary-only side with no attachment has no action data: unknown, not zero.
    bare = compare_metrics(native, updraft, left_trace=left)
    unknown = _row(bare, "recovered_errors")
    unknown_calls = _row(bare, "tool_calls")
    check("unknown_vs_zero",
          recovered["right"] == 0 and recovered["coverage"]["right"] == "full"
          and unknown["right"] is None and unknown["coverage"]["right"] == "unavailable"
          and unknown["delta"] is None and unknown_calls["right"] is None,
          f"with a trace the right side recovered {recovered['right']} (a real zero, coverage "
          f"{recovered['coverage']['right']}); summary-only it is {unknown['right']} "
          f"(unknown, coverage {unknown['coverage']['right']}) and no delta is claimed")

    comparison = {
        "attempts": [{**native, "events": left.get("events", [])},
                     {**updraft, "events": right.get("events", [])}],
        "metrics": copy.deepcopy(metrics["rows"]),
    }
    for attempt in comparison["attempts"]:
        attempt.pop("steps", None)
    errors_only = filter_comparison(comparison, errors_only=True)
    by_type = filter_comparison(comparison, action_types=["test"], file="tests/test_app.py")
    reset = filter_comparison(comparison)
    check("filter",
          errors_only["counts"] == {"left": {"filtered": 1, "total": counts["left_events"]},
                                    "right": {"filtered": 0, "total": counts["right_events"]}}
          and by_type["counts"]["left"] == {"filtered": 2, "total": counts["left_events"]}
          and reset["counts"]["left"]["filtered"] == counts["left_events"],
          f"errors-only keeps {errors_only['counts']['left']['filtered']} left / "
          f"{errors_only['counts']['right']['filtered']} right; totals stay distinct; "
          "reset restores all")

    swapped = swap_comparison(errors_only)
    tool_calls = _row({"rows": swapped["metrics"]}, "tool_calls")
    original = _row({"rows": errors_only["metrics"]}, "tool_calls")
    check("swap",
          swapped["counts"]["right"] == errors_only["counts"]["left"]
          and swapped["attempts"][0]["identity"] == errors_only["attempts"][1]["identity"]
          and (tool_calls["left"], tool_calls["right"]) == (original["right"], original["left"]),
          "sides, counts and metric values swapped together")

    raw_comparison = {"attempts": [native, updraft, {"events": left_raw["events"]}],
                      "metrics": metrics["rows"]}
    as_json, as_html = export_json(raw_comparison), export_html(raw_comparison)
    check("export_redacted",
          sentinel in json.dumps(raw_comparison) and sentinel not in as_json
          and sentinel not in as_html and "https://" not in as_html
          and "<script" not in as_html,
          "raw input, output and raw fields are absent from JSON and HTML exports; "
          "HTML has no remote resources")

    denied: str | None = None
    try:
        compare_attempts(_native_run(), _updraft_job(), left_source="native_run",
                         right_source="updraft_job", viewer_user="mallory")
    except TrajectoryAccessError as exc:
        denied = str(exc)
    link = share_link("https://example.test/compare",
                      {"attempts": [{"identity": {"attempt_id": "x"}, "restricted": True}]})
    allowed = compare_attempts(_native_run(), _updraft_job(), left_source="native_run",
                               right_source="updraft_job", viewer_user="alice")
    check("access_denied",
          denied is not None and "left" in denied and "native-1" not in denied
          and not link["ok"] and link["url"] is None
          and allowed["attempts"][0]["identity"]["attempt_id"] == "native-1",
          "another viewer is refused naming only the side; the owner is allowed; "
          "a restricted attempt yields no share link")

    result = {"ok": all(c["ok"] for c in checks), "checks": checks, "counts": counts}
    if sentinel in json.dumps(result):
        result["ok"] = False
        result["checks"] = [{"id": "no_sentinel", "ok": False,
                             "detail": "the sentinel secret reached the output"}]
        result["counts"] = {}
    return result


def main() -> int:
    result = verify_trajectory_workflow()
    json.dump(result, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
