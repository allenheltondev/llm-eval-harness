"""End-to-end verification of the trajectory-comparison workflow (#127).

The comparison engines (#122-#126) are pure functions, so the whole user
workflow -- normalize two attempts, attach user-supplied traces, align the
timelines, read the metrics, filter, swap, export -- can be verified here
with no live services: no server, no database, no model provider.

:func:`synthetic_scenario` builds the fixed input every run uses: a native
run with a detailed tool transcript, an Updraft job with only a step
summary, one raw trace payload per side, and the *known counts* the engines
must reproduce. A sentinel secret is planted in the raw trace payloads, only
in fields the downstream engines must omit or redact (non-allowlisted event
fields, and secret-shaped strings inside allowlisted ones), so any leak of
it into an engine output is a redaction bug.

:func:`verify_trajectory_workflow` runs the engines over that scenario and
reports one check per workflow step. ``ok`` is the all-checks conjunction,
so a scenario whose ``expected`` counts were tampered with fails. The
sentinel never appears in the result: every detail string is built from
counts, ids and fixed text, and a final check scans the whole result for it.

Run it directly, with no live services::

    uv run python -m nimbus.agentjobs.trajectory_verification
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
    TRACE_FORMAT,
    TRACE_VERSION,
    attach_trace,
    validate_trace,
)

#: The sentinel secret planted in the raw trace payloads. It deliberately
#: matches no secret pattern itself, so its absence from an engine output
#: proves the *field* was omitted or redacted, not that the value looked
#: secret. It must never appear in any engine output or in this module's
#: verification result.
SENTINEL_SECRET = "s3nt1nel-4f8b2c7d9e1a"

#: The known counts :func:`synthetic_scenario` declares and the engines must
#: reproduce. They are literals, not derived at runtime, so a changed engine
#: or a tampered scenario fails verification instead of agreeing with itself.
EXPECTED = {
    "left_events": 5,
    "right_events": 4,
    "right_steps": 3,
    "first_divergence_index": 3,
    "recovered_errors": 1,
}

_BASE_SHA = "a" * 40


def _native_run() -> dict[str, Any]:
    """The raw native run: four recorded tool calls, no errors, owned by
    ``verify-owner`` (the access check needs an owner to refuse)."""
    return {
        "id": "run-verify-1",
        "model_id": "fake.model-verify",
        "system_prompt": "You are helpful.",
        "user_prompt": "Fix the bug in src/a.py.",
        "config": {"provider": "bedrock", "user": "verify-owner", "case_id": "case-127"},
        "output": "Done.",
        "tool_transcript": [
            {
                "tool_use_id": "tu-1",
                "name": "read_file",
                "input": {"path": "src/a.py"},
                "output": "contents",
                "duration_ms": 12,
                "error": None,
            },
            {
                "tool_use_id": "tu-2",
                "name": "edit_file",
                "input": {"path": "src/a.py"},
                "output": None,
                "duration_ms": 30,
                "error": None,
            },
            {
                "tool_use_id": "tu-3",
                "name": "run_tests",
                "input": {},
                "output": "1 passed",
                "duration_ms": 400,
                "error": None,
            },
            {
                "tool_use_id": "tu-4",
                "name": "lint",
                "input": {},
                "output": None,
                "duration_ms": 100,
                "error": None,
            },
        ],
        "metrics": {"input_tokens": 100, "output_tokens": 20, "cost_usd": 0.01},
        "status": "completed",
        "error": None,
    }


def _updraft_job() -> dict[str, Any]:
    """The raw Updraft job: a step summary only (no tool transcript), three
    steps, the first credited, in ``tenant-verify``."""
    return {
        "id": "verify-stack#job-verify-1",
        "stack": "verify-stack",
        "tenant_id": "tenant-verify",
        "job_id": "job-verify-1",
        "kind": "implement",
        "repository": "owner/repo",
        "issue": 127,
        "status": "finished",
        "outcome": "succeeded",
        "updraft_outcome": "succeeded",
        "verification_passed": True,
        "steps": [
            {
                "kind": "implement",
                "agent": "coder",
                "adapter": "kiro",
                "model": "ergo",
                "effort": "high",
                "model_source": "response",
                "run_id": "step-impl",
                "outcome": "succeeded",
                "verification_passed": True,
                "usage": {"input_tokens": 1000, "cost_usd": 0.5},
            },
            {
                "kind": "review",
                "agent": "reviewer",
                "adapter": "claude",
                "model": "review-model",
                "run_id": "step-review",
                "outcome": "ready-to-merge",
                "usage": {"cost_usd": 0.02},
            },
            {
                "kind": "verify",
                "agent": "verifier",
                "adapter": "kiro",
                "model": "ergo",
                "run_id": "step-verify",
                "outcome": "succeeded",
                "usage": {"cost_usd": 0.01},
            },
        ],
        "telemetry": {"input_tokens": 1200, "output_tokens": 300, "cost_usd": 0.52},
        "tags": {
            "benchmark_id": "bench-verify",
            "task_id": "case-127",
            "team": "kiro-ergo",
            "trial": 1,
        },
        "ran": {"base_sha": _BASE_SHA, "issue_fingerprint": "0123456789abcdef"},
    }


def _left_trace() -> dict[str, Any]:
    """The raw trace payload for the native (left) side: five events, one
    failed test retried to success. The sentinel sits only in fields the
    engines must omit or redact: ``output``/``arguments`` (not allowlisted,
    dropped) and a ``token=...`` string inside ``summary`` (redacted)."""
    return {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": {"job_id": "run-verify-1", "case_id": "case-127"},
        "events": [
            {
                "id": "l1",
                "type": "read",
                "path": "src/a.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:00Z",
                "duration_ms": 12,
                "summary": "Read the module",
                "output": f"file contents echoing {SENTINEL_SECRET}",
            },
            {
                "id": "l2",
                "type": "edit",
                "path": "src/a.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:05Z",
                "duration_ms": 30,
                "summary": "Edited the module",
                "arguments": {"token": SENTINEL_SECRET},
            },
            {
                "id": "l3",
                "type": "test",
                "target": "tests/test_a.py",
                "status": "failed",
                "timestamp": "2026-01-01T00:00:09Z",
                "duration_ms": 400,
                "summary": f"Tests failed with token={SENTINEL_SECRET}",
            },
            {
                "id": "l4",
                "type": "test",
                "target": "tests/test_a.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:20Z",
                "duration_ms": 350,
                "summary": "Retried; tests passed",
            },
            {
                "id": "l5",
                "type": "command",
                "target": "make lint",
                "status": "success",
                "timestamp": "2026-01-01T00:00:30Z",
                "duration_ms": 100,
                "summary": "Linted",
            },
        ],
    }


def _right_trace() -> dict[str, Any]:
    """The raw trace payload for the Updraft (right) side: four events, no
    failures. The sentinel again sits only in a dropped field."""
    return {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": {
            "job_id": "verify-stack#job-verify-1",
            "case_id": "case-127",
            "trial": 1,
            "revision": _BASE_SHA,
        },
        "events": [
            {
                "id": "r1",
                "type": "read",
                "path": "src/a.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:01Z",
                "duration_ms": 10,
                "summary": "Read the module",
            },
            {
                "id": "r2",
                "type": "edit",
                "path": "src/a.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:06Z",
                "duration_ms": 25,
                "summary": "Edited the module",
            },
            {
                "id": "r3",
                "type": "test",
                "target": "tests/test_a.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:11Z",
                "duration_ms": 380,
                "summary": "Tests passed",
            },
            {
                "id": "r4",
                "type": "command",
                "target": "make lint",
                "status": "success",
                "timestamp": "2026-01-01T00:00:31Z",
                "duration_ms": 90,
                "summary": "Linted",
                "output": f"lint output echoing {SENTINEL_SECRET}",
            },
        ],
    }


def synthetic_scenario() -> dict[str, Any]:
    """The fixed verification input: two attempts, two raw traces, and the
    known counts the engines must reproduce.

    ``native_attempt`` normalizes to ``evidence_level`` ``detailed`` (a
    recorded tool transcript); ``updraft_attempt`` to ``step_summary`` (steps
    only, no transcript). The sentinel appears only inside the raw
    ``left_trace``/``right_trace`` payloads, in fields the downstream engines
    must omit or redact -- nowhere else in the scenario.
    """
    native_run = _native_run()
    updraft_job = _updraft_job()
    return {
        "sentinel_secret": SENTINEL_SECRET,
        "native_attempt": normalize_native_run(native_run),
        "updraft_attempt": normalize_updraft_job(updraft_job),
        "left_trace": _left_trace(),
        "right_trace": _right_trace(),
        "expected": dict(EXPECTED),
        # The raw records the attempts normalize from, kept so the access
        # check can be exercised against real ownership/tenant fields.
        "native_run": native_run,
        "updraft_job": updraft_job,
    }


def _metric_row(metrics: dict[str, Any], name: str) -> dict[str, Any]:
    """One metric row, by name, from a :func:`compare_metrics` result
    (``rows``) or a comparison dict carrying them (``metrics``)."""
    rows = metrics.get("rows") or metrics.get("metrics") or []
    for row in rows:
        if row["metric"] == name:
            return row
    raise KeyError(f"no metric row named {name!r}")


def verify_trajectory_workflow(scenario: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run the #123-#126 engines over ``scenario`` (the synthetic one by
    default) and report one check per workflow step.

    Returns ``{ok, checks, counts}``: ``checks`` is a list of
    ``{id, ok, detail}``, ``ok`` is the all-checks conjunction (so tampered
    ``expected`` counts fail), and ``counts`` holds the counts the engines
    actually produced. No live services are used, and the sentinel never
    appears in the result.
    """
    scenario = copy.deepcopy(scenario) if scenario is not None else synthetic_scenario()
    sentinel = scenario["sentinel_secret"]
    expected = scenario["expected"]
    native = scenario["native_attempt"]
    updraft = scenario["updraft_attempt"]

    checks: list[dict[str, Any]] = []

    def check(check_id: str, ok: bool, detail: str) -> bool:
        checks.append({"id": check_id, "ok": bool(ok), "detail": detail})
        return bool(ok)

    # -- #123: validate and attach the user-supplied traces --------------- #
    left_validation = validate_trace(scenario["left_trace"], attempt=native)
    right_validation = validate_trace(scenario["right_trace"], attempt=updraft)
    left_events = (left_validation["trace"] or {}).get("events") or []
    right_events = (right_validation["trace"] or {}).get("events") or []

    left_attach = attach_trace(None, "left", scenario["left_trace"], attempt=native)
    right_attach = attach_trace(
        left_attach["state"], "right", scenario["right_trace"], attempt=updraft
    )
    attached = left_attach["ok"] and right_attach["ok"]
    state = right_attach["state"]
    labels_ok = all(
        (state[side] or {}).get("evidence_label") == "user-supplied"
        for side in ("left", "right")
    )
    counts_ok = (
        left_attach.get("attachment", {}).get("event_count") == expected["left_events"]
        and right_attach.get("attachment", {}).get("event_count") == expected["right_events"]
    )
    check(
        "attach_trace",
        attached and labels_ok and counts_ok,
        f"left {len(left_events)} events, right {len(right_events)} events, both "
        "labelled user-supplied; event counts match the known counts",
    )

    # A refused attachment leaves the state unchanged and says why.
    mismatched = copy.deepcopy(scenario["left_trace"])
    mismatched["attempt"]["job_id"] = "run-someone-else"
    bad_format = {"format": "not-a-trace", "version": TRACE_VERSION, "events": [{}]}
    refused_mismatch = attach_trace(state, "left", mismatched, attempt=native)
    refused_format = attach_trace(state, "left", bad_format, attempt=native)
    codes = {e["code"] for e in refused_mismatch["errors"]} | {
        e["code"] for e in refused_format["errors"]
    }
    unchanged = (
        refused_mismatch["state"]["left"] == state["left"]
        and refused_format["state"]["left"] == state["left"]
    )
    check(
        "invalid_attachment",
        (
            not refused_mismatch["ok"]
            and not refused_format["ok"]
            and "identity_mismatch" in codes
            and "unsupported_format" in codes
            and unchanged
        ),
        f"refused with codes {sorted(codes)}; the previous attachment was left unchanged",
    )

    # -- #125: align the two attached timelines --------------------------- #
    alignment = align_timelines(left_events, right_events)
    divergence_at = alignment["first_divergence_index"]
    divergence_row = (
        alignment["rows"][divergence_at] if divergence_at is not None else None
    )
    check(
        "divergence",
        (
            divergence_at == expected["first_divergence_index"]
            and alignment["jumps"]["first_divergence"] == expected["first_divergence_index"]
            and divergence_row is not None
            and divergence_row["match"] != "matched"
            and not alignment["summary_only"]
        ),
        f"first divergence at row {divergence_at} "
        f"({divergence_row['match'] if divergence_row else 'none'}); failures at "
        f"{alignment['jumps']['failures']}, retries at {alignment['jumps']['retries']}",
    )

    # -- #124: metrics over the attempts and their attached traces -------- #
    metrics = compare_metrics(
        native, updraft, left_trace=left_validation["trace"], right_trace=right_validation["trace"]
    )
    recovered = _metric_row(metrics, "recovered_errors")
    check(
        "recovery",
        (
            recovered["left"] == expected["recovered_errors"]
            and recovered["right"] == 0
            and recovered["coverage"] == {"left": "full", "right": "full"}
        ),
        f"recovered errors: left {recovered['left']} (a failed test retried to "
        f"success), right {recovered['right']}",
    )

    # Without traces the summary-only side must read as unknown, never zero.
    bare = compare_metrics(native, updraft)
    bare_calls = _metric_row(bare, "tool_calls")
    bare_errors = _metric_row(bare, "tool_errors")
    unknown_side = bare_calls["right"] is None and bare_calls["coverage"]["right"] == "unavailable"
    real_zero = bare_errors["left"] == 0 and bare_errors["coverage"]["left"] == "full"
    check(
        "unknown_vs_zero",
        unknown_side and real_zero,
        "right tool_calls is unknown (null, coverage 'unavailable': summary-only "
        "evidence records no actions), not zero; left tool_errors is a real zero "
        f"({bare_errors['left']}, coverage 'full')",
    )

    # -- #126: filter, swap, export ---------------------------------------- #
    comparison = {
        "attempts": [
            {"identity": native["identity"], "source": "native_run", "events": left_events},
            {"identity": updraft["identity"], "source": "updraft_job", "events": right_events},
        ],
        "metrics": metrics["rows"],
    }
    filtered = filter_comparison(comparison, action_types=["test"])
    errors_only = filter_comparison(comparison, errors_only=True)
    reset = filter_comparison(comparison)
    left_tests = sum(1 for e in left_events if e.get("type") == "test")
    right_tests = sum(1 for e in right_events if e.get("type") == "test")
    left_failures = sum(1 for e in left_events if e.get("status") == "failed")
    check(
        "filter",
        (
            filtered["counts"]["left"] == {"filtered": left_tests, "total": len(left_events)}
            and filtered["counts"]["right"] == {"filtered": right_tests, "total": len(right_events)}
            and errors_only["counts"]["left"]["filtered"] == left_failures
            and errors_only["counts"]["right"]["filtered"] == 0
            and reset["counts"]["left"]["filtered"] == len(left_events)
        ),
        f"action type 'test' keeps {left_tests}/{len(left_events)} left and "
        f"{right_tests}/{len(right_events)} right; errors only keeps "
        f"{left_failures}/{len(left_events)} left and 0/{len(right_events)} right; "
        "no filter resets to the totals",
    )

    swapped = swap_comparison(filtered)
    calls = _metric_row(metrics, "tool_calls")
    swapped_calls = _metric_row(swapped, "tool_calls")
    restored = swap_comparison(swapped)
    check(
        "swap",
        (
            swapped["attempts"][0]["identity"] == updraft["identity"]
            and swapped["attempts"][1]["identity"] == native["identity"]
            and swapped["counts"]["left"] == filtered["counts"]["right"]
            and swapped_calls["left"] == calls["right"]
            and swapped_calls["right"] == calls["left"]
            and swapped_calls["delta"] == -calls["delta"]
            and restored["attempts"][0]["identity"] == native["identity"]
        ),
        f"sides swapped; tool_calls {calls['left']}/{calls['right']} (delta "
        f"{calls['delta']}) becomes {swapped_calls['left']}/{swapped_calls['right']} "
        f"(delta {swapped_calls['delta']}); swapping twice restores the original",
    )

    # Exports of a comparison that still carries the *raw* trace events must
    # omit the sentinel; the share link carries attempt ids only.
    raw_comparison = {
        "attempts": [
            {
                "identity": native["identity"],
                "source": "native_run",
                "events": scenario["left_trace"]["events"],
                "attachment": {"evidence_label": "user-supplied"},
            },
            {
                "identity": updraft["identity"],
                "source": "updraft_job",
                "events": scenario["right_trace"]["events"],
            },
        ],
        "metrics": metrics["rows"],
    }
    json_export = export_json(raw_comparison)
    html_export = export_html(raw_comparison)
    link = share_link("https://example.test/compare", raw_comparison)
    check(
        "export_redacted",
        (
            sentinel not in json_export
            and sentinel not in html_export
            and link["ok"]
            and link["requires_reattachment"]
            and sentinel not in link["url"]
        ),
        "JSON and HTML exports of the raw traces omit the sentinel; the share "
        "link carries only the attempt ids and flags that reattachment is needed",
    )

    # -- access denial ----------------------------------------------------- #
    denials: list[str] = []
    restricted = share_link(
        "https://example.test/compare",
        {"attempts": [{"identity": {"attempt_id": "run-verify-1"}, "accessible": False}]},
    )
    if not restricted["ok"] and restricted["url"] is None:
        denials.append("restricted share link refused")
    raw_native = scenario.get("native_run")
    raw_job = scenario.get("updraft_job")
    raw_available = isinstance(raw_native, dict) and isinstance(raw_job, dict)
    if raw_available:
        for kwargs, name in (
            ({"viewer_user": "someone-else"}, "native owner mismatch"),
            ({"viewer_tenants": frozenset({"other-tenant"})}, "job tenant mismatch"),
        ):
            try:
                compare_attempts(
                    raw_native,
                    raw_job,
                    left_source="native_run",
                    right_source="updraft_job",
                    **kwargs,
                )
            except TrajectoryAccessError:
                denials.append(f"{name} refused")
    check(
        "access_denied",
        bool(denials) and (not raw_available or len(denials) == 3),
        "; ".join(denials) + "; no refusal leaks the attempt's detail",
    )

    # -- known counts, checked against everything above -------------------- #
    observed = {
        "left_events": len(left_events),
        "right_events": len(right_events),
        "right_steps": len(updraft.get("steps") or []),
        "first_divergence_index": divergence_at,
        "recovered_errors": recovered["left"],
    }
    evidence_ok = (
        native.get("evidence_level") == "detailed"
        and updraft.get("evidence_level") == "step_summary"
    )
    mismatches = {
        key: {"expected": expected.get(key), "observed": value}
        for key, value in observed.items()
        if expected.get(key) != value
    }
    check(
        "known_counts",
        not mismatches and evidence_ok,
        f"observed {observed} against the declared known counts"
        + (f"; mismatches: {mismatches}" if mismatches else "")
        + ("; evidence levels detailed vs step_summary" if evidence_ok else ""),
    )

    counts = dict(observed)

    # The sentinel must appear nowhere in the result: scan everything
    # collected so far, then record the scan as the final check.
    leaked = sentinel in json.dumps({"checks": checks, "counts": counts}, default=str)
    check(
        "sentinel_absent",
        not leaked,
        "the sentinel appears only in the raw trace payloads; no engine output "
        "or check detail contains it",
    )
    counts["checks_passed"] = sum(1 for c in checks if c["ok"])
    counts["checks_total"] = len(checks)

    return {
        "ok": all(c["ok"] for c in checks),
        "checks": checks,
        "counts": counts,
    }


def main(argv: list[str] | None = None) -> int:
    """Print the verification result as JSON; exit 0 when every check passes."""
    result = verify_trajectory_workflow()
    json.dump(result, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
