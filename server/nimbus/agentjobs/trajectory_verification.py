"""Verify the trajectory-comparison workflow end to end (#127).

``synthetic_scenario`` builds a known-answer pair: a native run with a
detailed tool transcript and an Updraft job with only a step summary, plus
one user-supplied trace per side. A sentinel secret is planted **only** in
raw fields the downstream engines must omit or redact (tool input/output,
trace arguments/outputs/raw payloads, secret-looking summary substrings), so
every check that reads validated, normalized or exported content proves
redaction engaged rather than passing vacuously.

``verify_trajectory_workflow`` runs the #122-#126 engines over that scenario
with no live services and reports one coded check per workflow step. Counts
are computed by the engines and compared against the scenario's declared
``expected`` values; a tampered expectation fails ``known_counts`` (and
``ok``), and check details echo computed values only, never the declared
ones, so a tampered expectation cannot leak itself into the report. The
sentinel never appears in the output: a final sweep over the serialized
result flips ``ok`` to ``False`` if one slipped through.

Run it directly for a human-readable report::

    uv run python -m nimbus.agentjobs.trajectory_verification
"""

from __future__ import annotations

import copy
import json
import sys
from typing import Any

from nimbus.agentjobs.schemas import SYNTHETIC_STACK_PREFIX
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

#: Planted in raw fields only; matches the ``sk-...`` pattern both redactors
#: catch, so any residual occurrence in engine output is a real leak.
SENTINEL_SECRET = "sk-sentinel-127-9f4e2a"

_CASE_ID = "synthetic-case-127"
_LEFT_ID = "run-synthetic-127-left"
_RIGHT_ID = "dev#job-127"
_REVISION = "a" * 40

_REQUIRED_SCENARIO_KEYS = (
    "sentinel_secret",
    "native_attempt",
    "updraft_attempt",
    "left_trace",
    "right_trace",
    "expected",
)
_COUNT_KEYS = (
    "left_events",
    "right_events",
    "right_steps",
    "first_divergence_index",
    "recovered_errors",
)
_FAILED_STATUSES = ("failed", "error", "failure")


def _native_attempt() -> dict[str, Any]:
    """A native run: detailed evidence, one transcript entry per tool call."""
    return {
        "id": _LEFT_ID,
        "model_id": "synthetic-model-a",
        "system_prompt": "You are a synthetic agent.",
        "user_prompt": "Fix the synthetic bug in src/app.py.",
        "config": {"provider": "fake", "user": "synthetic-user", "case_id": _CASE_ID},
        "status": "completed",
        "error": None,
        "tool_transcript": [
            {
                "tool_use_id": "call-1",
                "name": "read_file",
                "input": {"path": "src/app.py"},
                "output": "contents",
                "duration_ms": 12,
                "error": None,
            },
            {
                "tool_use_id": "call-2",
                "name": "str_replace_editor",
                # Raw input carries the sentinel; #122 redacts the api_key key.
                "input": {"path": "src/app.py", "api_key": SENTINEL_SECRET},
                "output": "edited",
                "duration_ms": 30,
                "error": None,
            },
            {
                "tool_use_id": "call-3",
                "name": "run_tests",
                "input": {"command": "pytest"},
                # Raw output carries the sentinel; #122 redacts password=...
                "output": f"password={SENTINEL_SECRET} in log",
                "duration_ms": 400,
                "error": None,
            },
        ],
        "metrics": {"input_tokens": 120, "output_tokens": 30, "cost_usd": 0.01},
        # Declared marker for readers of the scenario; the normalizer derives
        # the same level from the record and ignores this key.
        "evidence_level": "detailed",
    }


def _updraft_attempt() -> dict[str, Any]:
    """An Updraft job: step-summary evidence, no tool transcript."""
    return {
        "id": _RIGHT_ID,
        "stack": "dev",
        "job_id": "job-127",
        "tenant_id": "synthetic-tenant",
        "kind": "implement",
        "repository": "synthetic-owner/synthetic-repo",
        "issue": 127,
        "status": "finished",
        "outcome": "succeeded",
        "updraft_outcome": "succeeded",
        "verification_passed": True,
        "steps": [
            {
                "kind": "review",
                "run_id": "step-review-127",
                "agent": "reviewer",
                "model": "review-model",
                "outcome": "succeeded",
            },
            {
                "kind": "implement",
                "run_id": "step-impl-127",
                "agent": "coder",
                "model": "synthetic-model-b",
                "effort": "high",
                "outcome": "succeeded",
                "usage": {"input_tokens": 800, "output_tokens": 150},
            },
        ],
        "telemetry": {"input_tokens": 1000, "output_tokens": 200, "cost_usd": 0.42},
        "tags": {
            "benchmark_id": "synthetic-bench",
            "task_id": _CASE_ID,
            "team": "synthetic-arm",
            "trial": 1,
        },
        "ran": {"base_sha": _REVISION, "issue_fingerprint": "0123456789abcdef"},
        # Declared marker; the normalizer derives "step_summary" from steps.
        "evidence_level": "step_summary",
    }


def _left_trace() -> dict[str, Any]:
    """User-supplied trace for the native side: 5 events, one recovery pair."""
    return {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": {"job_id": _LEFT_ID, "case_id": _CASE_ID},
        "events": [
            {
                "id": "le-1",
                "type": "read",
                "path": "src/app.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:00Z",
                "duration_ms": 12,
                "summary": "Read src/app.py",
            },
            {
                "id": "le-2",
                "type": "edit",
                "path": "src/app.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:05Z",
                "duration_ms": 30,
                "summary": "Edited src/app.py",
                # Raw arguments carry the sentinel; the allowlist omits them.
                "arguments": {"api_key": SENTINEL_SECRET},
            },
            {
                "id": "le-3",
                "type": "command",
                "target": "pytest tests/test_app.py",
                "status": "failed",
                "timestamp": "2026-01-01T00:00:09Z",
                "duration_ms": 400,
                # Secret-looking summary substring; validation redacts it.
                "summary": f"Tests failed; token={SENTINEL_SECRET}",
            },
            {
                "id": "le-4",
                "type": "command",
                "target": "pytest tests/test_app.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:14Z",
                "duration_ms": 350,
                "summary": "Tests passed on retry",
                # Raw output carries the sentinel; the allowlist omits it.
                "output": f"token={SENTINEL_SECRET}",
            },
            {
                "id": "le-5",
                "type": "test",
                "target": "tests/test_app.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:20Z",
                "duration_ms": 300,
                "summary": "Ran the test file",
            },
        ],
    }


def _right_trace() -> dict[str, Any]:
    """User-supplied trace for the Updraft side: 5 events, one divergence."""
    return {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": {
            "job_id": _RIGHT_ID,
            "case_id": _CASE_ID,
            "trial": 1,
            "revision": _REVISION,
        },
        "events": [
            {
                "id": "re-1",
                "type": "read",
                "path": "src/app.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:00Z",
                "duration_ms": 10,
                "summary": "Read src/app.py",
            },
            {
                "id": "re-2",
                "type": "edit",
                "path": "src/app.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:05Z",
                "duration_ms": 25,
                # Secret-looking summary substring; validation redacts it.
                "summary": f"Edited; authorization: Bearer {SENTINEL_SECRET}",
            },
            {
                "id": "re-3",
                "type": "read",
                "path": "src/other.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:07Z",
                "duration_ms": 8,
                "summary": "Read src/other.py",
            },
            {
                "id": "re-4",
                "type": "command",
                "target": "pytest tests/test_app.py",
                "status": "failed",
                "timestamp": "2026-01-01T00:00:09Z",
                "duration_ms": 390,
                "summary": "Tests failed",
                # Raw payload carries the sentinel; the allowlist omits it.
                "raw": SENTINEL_SECRET,
            },
            {
                "id": "re-5",
                "type": "command",
                "target": "pytest tests/test_app.py",
                "status": "success",
                "timestamp": "2026-01-01T00:00:15Z",
                "duration_ms": 340,
                "summary": "Tests passed on retry",
            },
        ],
    }


def synthetic_scenario() -> dict[str, Any]:
    """The known-answer scenario: counts, divergence and recovery included.

    ``expected`` holds the counts the engines must reproduce; both sides
    recover exactly one failed command, so ``recovered_errors`` holds on
    either side. The sentinel appears only in raw fields (transcript
    input/output, trace arguments/output/raw, secret-looking summaries).
    """
    return {
        "sentinel_secret": SENTINEL_SECRET,
        "native_attempt": _native_attempt(),
        "updraft_attempt": _updraft_attempt(),
        "left_trace": _left_trace(),
        "right_trace": _right_trace(),
        "expected": {
            "left_events": 5,
            "right_events": 5,
            "right_steps": 2,
            "first_divergence_index": 2,
            "recovered_errors": 1,
        },
    }


def _sentinels(scenario: dict[str, Any]) -> set[str]:
    """Every sentinel value that must never appear in the report."""
    values = {scenario.get("sentinel_secret"), SENTINEL_SECRET}
    return {v for v in values if isinstance(v, str) and v}


def _finish(checks: list[dict[str, Any]], counts: dict[str, Any],
            sentinels: set[str]) -> dict[str, Any]:
    """Assemble the result; flip ``ok`` if a sentinel leaked into it."""
    result = {
        "ok": all(check["ok"] for check in checks),
        "checks": checks,
        "counts": counts,
    }
    payload = json.dumps(result, default=str)
    if any(sentinel in payload for sentinel in sentinels):
        result["ok"] = False
    return result


def _is_failed(event: dict[str, Any]) -> bool:
    return bool(event.get("error")) or str(event.get("status") or "").lower() in _FAILED_STATUSES


def verify_trajectory_workflow(scenario: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run the #122-#126 engines over a scenario and check each workflow step.

    Returns ``{ok, checks: [{id, ok, detail}], counts}``. ``ok`` is True only
    when every check passes; tampering with the scenario's ``expected``
    counts fails ``known_counts``. No live services are involved. Details
    echo engine-computed values only, and the sentinel never appears in the
    output.
    """
    scenario = copy.deepcopy(scenario) if scenario is not None else synthetic_scenario()
    checks: list[dict[str, Any]] = []

    def check(check_id: str, ok: Any, detail: str) -> None:
        checks.append({"id": check_id, "ok": bool(ok), "detail": detail})

    sentinels = _sentinels(scenario)
    missing = [key for key in _REQUIRED_SCENARIO_KEYS if key not in scenario]
    if missing:
        check(
            "scenario_incomplete",
            False,
            f"scenario is missing required keys: {', '.join(missing)}",
        )
        return _finish(checks, {}, sentinels)

    expected = scenario.get("expected") or {}
    try:
        native_raw = scenario["native_attempt"]
        updraft_raw = scenario["updraft_attempt"]

        # #122: normalize each attempt by its own rules, then compare.
        native = normalize_native_run(native_raw)
        updraft = normalize_updraft_job(updraft_raw)
        compared = compare_attempts(
            native_raw,
            updraft_raw,
            left_source="native_run",
            right_source="updraft_job",
        )

        # #123: attach both user-supplied traces against the normalized attempts.
        left_attach = attach_trace(None, "left", scenario["left_trace"], attempt=native)
        right_attach = attach_trace(
            left_attach["state"], "right", scenario["right_trace"], attempt=updraft
        )
        left_attachment = left_attach.get("attachment")
        right_attachment = right_attach.get("attachment")
        left_trace = (left_attachment or {}).get("trace")
        right_trace = (right_attachment or {}).get("trace")
        left_events = (left_trace or {}).get("events") or []
        right_events = (right_trace or {}).get("events") or []
        removed = remove_trace(right_attach.get("state"), "left")

        # #123 refusals: bad format, tampered identity, malformed event.
        bad_format = copy.deepcopy(scenario["left_trace"])
        bad_format["format"] = "nimbus.other"
        probe_format = attach_trace(None, "left", bad_format, attempt=native)
        bad_identity = copy.deepcopy(scenario["right_trace"])
        declared = bad_identity.get("attempt")
        if isinstance(declared, dict) and declared.get("case_id") is not None:
            declared["case_id"] = f"{declared['case_id']}-tampered"
        else:
            bad_identity["attempt"] = {
                **(declared if isinstance(declared, dict) else {}),
                "case_id": "synthetic-case-tampered",
            }
        probe_identity = attach_trace(None, "right", bad_identity, attempt=updraft)
        bad_event = copy.deepcopy(scenario["left_trace"])
        events_list = bad_event.get("events")
        if isinstance(events_list, list) and events_list and isinstance(events_list[0], dict):
            events_list[0]["duration_ms"] = -1
        probe_event = attach_trace(None, "left", bad_event, attempt=native)

        # #125: align the validated event lanes.
        alignment = align_timelines(left_events, right_events)

        # #124: metrics with the attached traces, and bare (no traces) so the
        # unknown-vs-zero distinction is visible on the summary-only side.
        metrics = compare_metrics(
            native, updraft, left_trace=left_trace, right_trace=right_trace
        )
        bare = compare_metrics(native, updraft)
        rows = {row["metric"]: row for row in metrics["rows"]}
        bare_rows = {row["metric"]: row for row in bare["rows"]}

        # #126: filter, swap, share and export over a comparison dict.
        comparison = {
            "attempts": [
                {
                    "identity": {"attempt_id": native["identity"]["attempt_id"]},
                    "source": native["source"],
                    "evidence_level": native["evidence_level"],
                    "events": left_events,
                },
                {
                    "identity": {"attempt_id": updraft["identity"]["attempt_id"]},
                    "source": updraft["source"],
                    "evidence_level": updraft["evidence_level"],
                    "events": right_events,
                },
            ],
            "metrics": metrics["rows"],
            "flags": [],
        }
        filtered = filter_comparison(comparison, action_types=["read"])
        errors_filtered = filter_comparison(comparison, errors_only=True)
        swapped = swap_comparison(filtered)

        # Export the *raw* comparison (unvalidated payloads included) so the
        # redaction check is non-vacuous.
        raw_comparison = {
            "attempts": [
                {
                    "identity": {"attempt_id": native["identity"]["attempt_id"]},
                    "source": "native_run",
                    "steps": native_raw.get("tool_transcript") or [],
                    "events": scenario["left_trace"].get("events") or [],
                },
                {
                    "identity": {"attempt_id": updraft["identity"]["attempt_id"]},
                    "source": "updraft_job",
                    "events": scenario["right_trace"].get("events") or [],
                },
            ],
            "metrics": metrics["rows"],
            "flags": [],
        }
        json_export = export_json(raw_comparison)
        html_export = export_html(raw_comparison)

        # #122 access probes: each must be refused with TrajectoryAccessError.
        denials: dict[str, bool] = {}
        try:
            compare_attempts(
                native_raw,
                updraft_raw,
                left_source="native_run",
                right_source="updraft_job",
                viewer_user="someone-else",
            )
            denials["owner"] = False
        except TrajectoryAccessError:
            denials["owner"] = True
        try:
            compare_attempts(
                native_raw,
                updraft_raw,
                left_source="native_run",
                right_source="updraft_job",
                viewer_tenants=frozenset({"other-tenant"}),
            )
            denials["tenant"] = False
        except TrajectoryAccessError:
            denials["tenant"] = True
        smoke_job = copy.deepcopy(updraft_raw)
        smoke_job["stack"] = f"{SYNTHETIC_STACK_PREFIX}127"
        try:
            compare_attempts(
                native_raw,
                smoke_job,
                left_source="native_run",
                right_source="updraft_job",
            )
            denials["stack"] = False
        except TrajectoryAccessError:
            denials["stack"] = True
        restricted_link = share_link(
            "https://example.test/compare",
            {"attempts": [{"accessible": False,
                           "identity": {"attempt_id": "restricted-attempt-id"}}]},
        )
    except Exception as exc:  # noqa: BLE001 - report the type, never the message
        check(
            "engines_run",
            False,
            f"an engine raised {type(exc).__name__} while running the scenario",
        )
        return _finish(checks, {}, sentinels)

    # ------------------------------------------------------------------ #
    # Checks, in workflow order. Details echo computed values only.
    # ------------------------------------------------------------------ #
    computed = {
        "left_events": len(left_events),
        "right_events": len(right_events),
        "right_steps": len(updraft.get("steps") or []),
        "first_divergence_index": alignment.get("first_divergence_index"),
        "recovered_errors": (rows.get("recovered_errors") or {}).get("left"),
    }
    mismatched = [key for key in _COUNT_KEYS if computed[key] != expected.get(key)]
    if mismatched:
        check(
            "known_counts",
            False,
            "engine-computed counts diverge from the declared expectations on: "
            + ", ".join(f"{key} (computed {computed[key]!r})" for key in mismatched),
        )
    else:
        check(
            "known_counts",
            True,
            "engine-computed counts match the declared expectations: "
            + ", ".join(f"{key}={computed[key]!r}" for key in _COUNT_KEYS),
        )

    compared_attempts = compared.get("attempts") or []
    compare_ok = (
        len(compared_attempts) == 2
        and compared_attempts[0].get("evidence_level") == native.get("evidence_level")
        and compared_attempts[1].get("evidence_level") == updraft.get("evidence_level")
        and (compared_attempts[0].get("identity") or {}).get("attempt_id")
        == (native.get("identity") or {}).get("attempt_id")
        and isinstance(compared.get("paired_conclusion"), dict)
    )
    check(
        "compare_engine",
        compare_ok,
        "#122 compare_attempts normalizes both attempts "
        f"({native.get('evidence_level')} vs {updraft.get('evidence_level')}) "
        "and states a paired conclusion" if compare_ok else
        "#122 compare_attempts output disagrees with direct normalization",
    )

    raw_text = json.dumps(
        [scenario["left_trace"], scenario["right_trace"], native_raw, updraft_raw],
        default=str,
    )
    clean_text = json.dumps(
        [native, updraft, left_attachment, right_attachment], default=str
    )
    sentinel_present = any(s in raw_text for s in sentinels)
    sentinel_free = not any(s in clean_text for s in sentinels)
    attach_ok = (
        bool(left_attach.get("ok"))
        and bool(right_attach.get("ok"))
        and (left_attachment or {}).get("evidence_label") == "user-supplied"
        and (right_attachment or {}).get("evidence_label") == "user-supplied"
        and (left_attachment or {}).get("event_count") == len(left_events)
        and (right_attachment or {}).get("event_count") == len(right_events)
        and removed.get("left") is None
        and removed.get("right") is not None
        and sentinel_present
        and sentinel_free
    )
    check(
        "attach_trace",
        attach_ok,
        f"both traces attached as user-supplied evidence ({len(left_events)} and "
        f"{len(right_events)} events); removing one side preserves the other; "
        "the sentinel is present in the raw payloads and absent from the "
        "validated traces and normalized attempts"
        if attach_ok else
        "trace attachment, labelling, state purity or sentinel handling failed",
    )

    probes = (probe_format, probe_identity, probe_event)
    codes = {
        error.get("code")
        for probe in probes
        for error in (probe.get("errors") or [])
    }
    refused = all(not probe.get("ok") for probe in probes)
    states_clean = (
        (probe_format.get("state") or {}).get("left") is None
        and (probe_identity.get("state") or {}).get("right") is None
        and (probe_event.get("state") or {}).get("left") is None
    )
    invalid_ok = (
        refused
        and states_clean
        and {"unsupported_format", "identity_mismatch", "malformed_event"} <= codes
    )
    check(
        "invalid_attachment",
        invalid_ok,
        f"invalid attachments refused with codes {sorted(codes)}; "
        "the comparison state is left unchanged"
        if invalid_ok else
        "an invalid attachment was accepted, mutated state, or refused without "
        "the expected code",
    )

    first = alignment.get("first_divergence_index")
    align_rows = alignment.get("rows") or []
    lanes = alignment.get("lanes") or {}
    divergence_ok = (
        isinstance(first, int)
        and not isinstance(first, bool)
        and 0 <= first < len(align_rows)
        and align_rows[first].get("match") != "matched"
        and (lanes.get("left") or {}).get("total") == len(left_events)
        and (lanes.get("right") or {}).get("total") == len(right_events)
        and not alignment.get("summary_only")
    )
    check(
        "divergence",
        divergence_ok,
        f"first divergence at row {first} of {len(align_rows)} "
        f"({align_rows[first].get('match') if divergence_ok else 'n/a'}); lanes hold "
        f"{len(left_events)} left and {len(right_events)} right events, "
        f"{(lanes.get('left') or {}).get('matched')} matched"
        if divergence_ok else
        "the alignment did not surface a well-formed first divergence",
    )

    recovered = rows.get("recovered_errors") or {}
    expected_recovered = expected.get("recovered_errors")
    recovery_ok = (
        recovered.get("left") == expected_recovered
        and recovered.get("right") == expected_recovered
    )
    check(
        "recovery",
        recovery_ok,
        f"recovered_errors left={recovered.get('left')} "
        f"right={recovered.get('right')}: a failed command later succeeded on "
        "the same target on each side"
        if recovery_ok else
        f"recovered_errors left={recovered.get('left')} "
        f"right={recovered.get('right')} do not both match the declared count",
    )

    tool_errors = bare_rows.get("tool_errors") or {}
    coverage = tool_errors.get("coverage") or {}
    unknown_ok = (
        tool_errors.get("left") == 0
        and coverage.get("left") == "full"
        and tool_errors.get("right") is None
        and coverage.get("right") == "unavailable"
        and tool_errors.get("delta") is None
    )
    check(
        "unknown_vs_zero",
        unknown_ok,
        "left tool_errors is a recorded zero (0 failed calls across the "
        "detailed steps, coverage full); right tool_errors is unknown -- the "
        "step summary records no per-action outcomes, so it is shown as "
        "unavailable (coverage unavailable), never zero, and no delta is claimed"
        if unknown_ok else
        "the metrics engine did not distinguish a recorded zero from an "
        "unavailable (unknown) value",
    )

    expected_reads_left = sum(
        1 for event in left_events if str(event.get("type") or "") == "read"
    )
    expected_reads_right = sum(
        1 for event in right_events if str(event.get("type") or "") == "read"
    )
    expected_errors_left = sum(1 for event in left_events if _is_failed(event))
    expected_errors_right = sum(1 for event in right_events if _is_failed(event))
    filter_counts = filtered.get("counts") or {}
    error_counts = errors_filtered.get("counts") or {}
    filtered_attempts = filtered.get("attempts") or []
    filter_ok = (
        filter_counts.get("left")
        == {"filtered": expected_reads_left, "total": len(left_events)}
        and filter_counts.get("right")
        == {"filtered": expected_reads_right, "total": len(right_events)}
        and (error_counts.get("left") or {}).get("filtered") == expected_errors_left
        and (error_counts.get("right") or {}).get("filtered") == expected_errors_right
        and len((filtered_attempts[0].get("events") or []) if filtered_attempts else [])
        == expected_reads_left
    )
    check(
        "filter",
        filter_ok,
        f"action filter 'read' keeps {expected_reads_left}/{len(left_events)} left "
        f"and {expected_reads_right}/{len(right_events)} right; errors-only keeps "
        f"{expected_errors_left} left and {expected_errors_right} right; totals "
        "stay distinct from filtered counts"
        if filter_ok else
        "the filter engine's counts disagree with a direct count of the events",
    )

    swapped_attempts = swapped.get("attempts") or []
    swapped_counts = swapped.get("counts") or {}
    swap_ok = (
        len(swapped_attempts) == 2
        and len(filtered_attempts) == 2
        and (swapped_attempts[0].get("identity") or {}).get("attempt_id")
        == (filtered_attempts[1].get("identity") or {}).get("attempt_id")
        and (swapped_attempts[1].get("identity") or {}).get("attempt_id")
        == (filtered_attempts[0].get("identity") or {}).get("attempt_id")
        and swapped_counts.get("left") == filter_counts.get("right")
        and swapped_counts.get("right") == filter_counts.get("left")
    )
    numeric_rows = 0
    for before, after in zip(
        filtered.get("metrics") or [],
        swapped.get("metrics") or [],
        strict=False,
    ):
        left_value, right_value = before.get("left"), before.get("right")
        if (
            isinstance(left_value, (int, float))
            and not isinstance(left_value, bool)
            and isinstance(right_value, (int, float))
            and not isinstance(right_value, bool)
        ):
            numeric_rows += 1
            if after.get("left") != right_value or after.get("right") != left_value:
                swap_ok = False
            before_delta = before.get("delta")
            if before_delta is not None and after.get("delta") != -before_delta:
                swap_ok = False
    swap_ok = swap_ok and numeric_rows > 0
    check(
        "swap",
        swap_ok,
        f"sides swapped: attempts reversed, counts left={swapped_counts.get('left')} "
        f"right={swapped_counts.get('right')}, and {numeric_rows} numeric metric "
        "rows flip their delta"
        if swap_ok else
        "swapping did not reverse attempts, counts and metric deltas consistently",
    )

    raw_comparison_text = json.dumps(raw_comparison, default=str)
    had_sentinel = any(s in raw_comparison_text for s in sentinels)
    export_leak = any(
        s in json_export or s in html_export for s in sentinels
    )
    try:
        json.loads(json_export)
        export_parses = True
    except ValueError:
        export_parses = False
    marker = "[redacted]" in json_export
    export_ok = (
        not export_leak
        and export_parses
        and "http://" not in html_export
        and "https://" not in html_export
        and (not had_sentinel or marker)
    )
    check(
        "export_redacted",
        export_ok,
        "the raw comparison (sentinel-bearing fields included) exports redacted: "
        "no sentinel in the JSON or HTML, redaction markers present, valid JSON, "
        "standalone HTML with no remote references"
        if export_ok else
        "an export leaked a sentinel, was invalid, or referenced remote resources",
    )

    access_ok = (
        all(denials.get(side) for side in ("owner", "tenant", "stack"))
        and restricted_link.get("ok") is False
        and restricted_link.get("url") is None
        and "restricted-attempt-id" not in json.dumps(restricted_link)
    )
    check(
        "access_denied",
        access_ok,
        "wrong owner, wrong tenant and synthetic-stack records are refused "
        "(trajectory_restricted); a share link for a restricted side refuses "
        "without leaking its identity"
        if access_ok else
        "an access probe was not refused, or a restricted share link leaked identity",
    )

    counts: dict[str, Any] = dict(computed)
    preview = json.dumps({"checks": checks, "counts": counts}, default=str)
    leaked = any(s in preview for s in sentinels)
    check(
        "sentinel_omitted",
        not leaked,
        "no sentinel value appears anywhere in this result"
        if not leaked else
        "a sentinel value appeared in this result",
    )
    counts["checks_total"] = len(checks)
    counts["checks_passed"] = sum(1 for entry in checks if entry["ok"])
    return _finish(checks, counts, sentinels)


def main(argv: list[str] | None = None) -> int:
    """CLI: print the verification report as JSON; exit 0 when every check passes."""
    result = verify_trajectory_workflow()
    json.dump(result, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
