"""Verify trajectory comparison end to end, on synthetic evidence only (#127).

:func:`synthetic_scenario` is a pair of attempts at one task with counts known
in advance: a native run with a detailed transcript that fails a test and
recovers, and an Updraft job that recorded only its steps, each with a trace
to attach. :func:`verify_trajectory_workflow` runs the #122-#126 engines over
it with no model, table or network.

The sentinel secret sits only in raw trace fields the engines must drop or
redact; the result never carries it.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from nimbus.agentjobs.schemas import SYNTHETIC_STACK_PREFIX, JobFinished
from nimbus.agentjobs.store import build_item, record_of
from nimbus.agentjobs.trajectory import (
    TrajectoryAccessError,
    compare_attempts,
    normalize_native_run,
    normalize_updraft_job,
)
from nimbus.agentjobs.trajectory_analysis import analyze
from nimbus.agentjobs.trajectory_export import (
    export_html,
    export_json,
    share_link,
    swap_comparison,
)
from nimbus.agentjobs.trajectory_trace import (
    MAX_TRACE_BYTES,
    TRACE_FORMAT,
    TRACE_VERSION,
    attach_trace,
    validate_trace,
)

SENTINEL = "sk-synthetic-sentinel-do-not-leak"

STACK = "updraft-synthetic"
BENCHMARK_ID = "trajectory-bench"
CASE_ID = "case-calc"
ARM = "synthetic-team"
BASE_SHA = "a" * 40
NATIVE_LEFT_ID = "trajectory-native-left"
NATIVE_RIGHT_ID = "trajectory-native-right"
JOB_ID = "trajectory-job"

_SOURCE = "src/calc.py"
_TEST = "tests/test_calc.py"
#: (type, path or test target, status), in order. The left fails a test and
#: recovers; the right never fails.
_LEFT_CALLS = (
    ("read", _SOURCE, "success"),
    ("test", _TEST, "failed"),
    ("edit", _SOURCE, "success"),
    ("test", _TEST, "success"),
)
_RIGHT_CALLS = (
    ("read", _SOURCE, "success"),
    ("edit", _SOURCE, "success"),
    ("test", _TEST, "success"),
)


def _trace(calls: tuple[tuple[str, str, str], ...], attempt: dict[str, Any]) -> dict[str, Any]:
    events = []
    for index, (kind, where, status) in enumerate(calls):
        events.append(
            {
                "id": f"e{index + 1}",
                "type": kind,
                "target" if kind == "test" else "path": where,
                "status": status,
                "timestamp": f"2026-01-01T00:00:{index * 5:02d}Z",
                "duration_ms": 100,
                "summary": f"Synthetic {kind} with token={SENTINEL}",
                # Raw payloads: the validator and the export must drop these.
                "arguments": {"api_key": SENTINEL},
                "output": f"raw output {SENTINEL}",
            }
        )
    return {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": attempt,
        "events": events,
    }


def native_record(run_id: str, *, recovers: bool = True) -> dict[str, Any]:
    """A stored native run whose transcript makes the left (or right) trace's calls."""
    calls = _LEFT_CALLS if recovers else _RIGHT_CALLS
    return {
        "id": run_id,
        "model_id": f"synthetic.{run_id}",
        "system_prompt": "Synthetic system prompt.",
        "user_prompt": "Fix the synthetic calculator bug.",
        "config": {},
        "output": "Done.",
        "tool_transcript": [
            {
                "tool_use_id": f"{run_id}-{index + 1}",
                "name": kind,
                "input": {"path": where},
                "output": "synthetic",
                "duration_ms": 100,
                "error": {"code": "test_failed"} if status == "failed" else None,
            }
            for index, (kind, where, status) in enumerate(calls)
        ],
        # A measured cost of zero, beside a job that reported no cost at all.
        "metrics": {"input_tokens": 1000, "output_tokens": 200, "cost_usd": 0.0},
        "status": "completed",
        "error": None,
    }


def job_event(
    job_id: str = JOB_ID,
    *,
    stack: str = STACK,
    arm: str = ARM,
    finished_at: str = "2026-01-01T00:10:00Z",
) -> JobFinished:
    """A summary-only ``Job Finished`` event: two steps, no calls, no cost."""
    return JobFinished.model_validate(
        {
            "schemaVersion": 1,
            "stack": stack,
            "tenantId": "tenant-synthetic",
            "jobId": job_id,
            "kind": "implement",
            "repository": "example/synthetic",
            "issue": 7,
            "finishedAt": finished_at,
            "status": "finished",
            "outcome": "succeeded",
            "updraftOutcome": "succeeded",
            "verificationPassed": True,
            "steps": [
                {
                    "kind": kind,
                    "agent": "synthetic-agent",
                    "model": f"synthetic-{kind}-model",
                    "runId": f"step-{kind}",
                    "outcome": "succeeded",
                }
                for kind in ("implement", "review")
            ],
            "telemetry": {"inputTokens": 1500, "outputTokens": 300},
            "tags": {"benchmarkId": BENCHMARK_ID, "taskId": CASE_ID, "team": arm, "trial": 1},
            "ran": {"baseSha": BASE_SHA},
        }
    )


def synthetic_scenario() -> dict[str, Any]:
    """The attempts, their traces and the counts they must produce.

    ``native_record``/``updraft_record`` are the same attempts as stored,
    before normalization.
    """
    native = native_record(NATIVE_LEFT_ID)
    job = record_of(build_item(job_event(), received_at=datetime(2026, 1, 1, tzinfo=UTC)))
    return {
        "sentinel_secret": SENTINEL,
        "native_attempt": normalize_native_run(native),
        "updraft_attempt": normalize_updraft_job(job),
        "native_record": native,
        "updraft_record": job,
        "left_trace": _trace(_LEFT_CALLS, {"job_id": NATIVE_LEFT_ID}),
        "right_trace": _trace(
            _RIGHT_CALLS,
            {
                "job_id": f"{STACK}#{JOB_ID}",
                "stack": STACK,
                "case_id": CASE_ID,
                "trial": 1,
                "revision": BASE_SHA,
            },
        ),
        "expected": {
            "left_events": len(_LEFT_CALLS),
            "right_events": len(_RIGHT_CALLS),
            "right_steps": 2,
            "first_divergence_index": 1,
            "recovered_errors": 1,
        },
    }


def _metric(result: dict[str, Any], name: str) -> dict[str, Any]:
    return next(row for row in result["metrics"] if row["metric"] == name)


def verify_trajectory_workflow(scenario: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run the comparison workflow over ``scenario`` and report each check.

    ``ok`` only when every check passes, so a wrong expected count fails it.
    """
    scenario = copy.deepcopy(scenario or synthetic_scenario())
    sentinel = scenario["sentinel_secret"]
    expected = scenario["expected"]
    checks: list[dict[str, Any]] = []
    counts: dict[str, Any] = {}

    def check(check_id: str, run: Callable[[], tuple[bool, str]]) -> None:
        try:
            ok, detail = run()
        except Exception as error:  # a broken engine is a failed check, not a crash
            # The type only: an error's message can quote the input.
            ok, detail = False, f"raised {type(error).__name__}"
        checks.append({"id": check_id, "ok": bool(ok), "detail": detail})

    def run(traces: dict[str, Any] | None = None, **filters: Any) -> dict[str, Any]:
        return analyze(
            scenario["native_record"],
            scenario["updraft_record"],
            left_source="native_run",
            right_source="updraft_job",
            traces=traces,
            **filters,
        )

    def both() -> dict[str, Any]:
        return {
            "left": json.dumps(scenario["left_trace"]),
            "right": json.dumps(scenario["right_trace"]),
        }

    def known_counts() -> tuple[bool, str]:
        result = run(both())
        counts["left_events"] = result["counts"]["left"]["total"]
        counts["right_events"] = result["counts"]["right"]["total"]
        counts["right_steps"] = len(scenario["updraft_attempt"]["steps"])
        wrong = [key for key, value in counts.items() if expected[key] != value]
        same = (
            normalize_native_run(scenario["native_record"]) == scenario["native_attempt"]
            and normalize_updraft_job(scenario["updraft_record"]) == scenario["updraft_attempt"]
        )
        levels = [attempt["evidence_level"] for attempt in result["attempts"]]
        ok = not wrong and same and levels == ["detailed", "step_summary"]
        return ok, f"events and steps {counts}; mismatched: {wrong or 'none'}"

    def attach() -> tuple[bool, str]:
        before = copy.deepcopy((scenario["native_record"], scenario["updraft_record"]))
        attachments = run(both())["attachments"]
        ok = all(
            a["ok"] and a["evidence_label"] == "user-supplied" for a in attachments.values()
        ) and before == (scenario["native_record"], scenario["updraft_record"])
        return ok, "both traces attached as user-supplied; stored attempts unchanged"

    def invalid_attachment() -> tuple[bool, str]:
        good = attach_trace(None, "left", scenario["left_trace"])["state"]
        cases = {
            "malformed_json": "{not json",
            "unsupported_format": {**scenario["left_trace"], "format": "other"},
            "identity_mismatch": {**scenario["left_trace"], "attempt": {"job_id": "another"}},
            "oversized": " " * (MAX_TRACE_BYTES + 1),
        }
        refused = []
        for code, payload in cases.items():
            answer = attach_trace(
                good, "left", payload, attempt={"job_id": scenario["native_record"]["id"]}
            )
            if (
                not answer["ok"]
                and answer["state"] == good
                and code in [e["code"] for e in answer["errors"]]
            ):
                refused.append(code)
        return len(refused) == len(cases), f"refused, earlier attachment kept: {refused}"

    def divergence() -> tuple[bool, str]:
        lanes = run(both())["lanes"]
        index = lanes["first_divergence_index"]
        counts["first_divergence_index"] = index
        return (
            index == expected["first_divergence_index"],
            f"first divergence at row {index}, expected {expected['first_divergence_index']}",
        )

    def recovery() -> tuple[bool, str]:
        result = run(both())
        row = _metric(result, "recovered_errors")
        total = (row["left"] or 0) + (row["right"] or 0)
        counts["recovered_errors"] = total
        jumps = result["lanes"]["jumps"]
        ok = total == expected["recovered_errors"] and bool(jumps["failures"] and jumps["retries"])
        return ok, f"recovered errors {total}, expected {expected['recovered_errors']}"

    def unknown_vs_zero() -> tuple[bool, str]:
        traced = _metric(run(both()), "recovered_errors")
        summary = _metric(run(), "recovered_errors")
        measured_zero = traced["right"] == 0 and traced["coverage"]["right"] == "full"
        unknown = (
            summary["right"] is None
            and summary["coverage"]["right"] == "unavailable"
            and summary["delta"] is None
        )
        return measured_zero and unknown, (
            "recovered_errors: the right trace measures a real zero (0, coverage full); "
            "the summary-only job without a trace is unknown (unavailable, no delta), not 0"
        )

    def filtering() -> tuple[bool, str]:
        errors = run(both(), errors_only=True)["counts"]
        reset = run(both())["counts"]
        ok = (
            errors["left"] == {"filtered": 1, "total": expected["left_events"]}
            and errors["right"] == {"filtered": 0, "total": expected["right_events"]}
            and reset["left"]["filtered"] == expected["left_events"]
        )
        return ok, f"errors only: {errors}; reset restores every event"

    def swap() -> tuple[bool, str]:
        result = run(both())
        swapped = swap_comparison(result)
        before, after = _metric(result, "tool_calls"), _metric(swapped, "tool_calls")
        ok = (
            swapped["attempts"] == result["attempts"][::-1]
            and (after["left"], after["right"]) == (before["right"], before["left"])
            and after["delta"] == -before["delta"]
            and swapped["counts"]["left"] == result["counts"]["right"]
            and swap_comparison(swapped)["attempts"] == result["attempts"]
        )
        return ok, "attempts, metric sides, deltas and counts swap, and swap back"

    def export_redacted() -> tuple[bool, str]:
        # Raw traces straight into the exporters, so they are what drops the secret.
        raw = {
            "attempts": [
                {"identity": {"attempt_id": side}, "steps": scenario[f"{side}_trace"]["events"]}
                for side in ("left", "right")
            ]
        }
        documents = [export_json(raw), export_html(raw), *run(both())["exports"].values()]
        had_secret = sentinel in json.dumps(scenario["left_trace"])
        clean = all(sentinel not in document for document in documents)
        offline = all("https://" not in d and "http://" not in d for d in documents)
        return had_secret and clean and offline, "JSON and HTML exports omit the secret"

    def access_denied() -> tuple[bool, str]:
        native, job = scenario["native_record"], scenario["updraft_record"]
        attempts = (
            ({**native, "config": {"user": "someone-else"}}, job, {"viewer_user": "viewer"}),
            (native, job, {"viewer_tenants": frozenset({"another-tenant"})}),
            (native, {**job, "stack": f"{SYNTHETIC_STACK_PREFIX}x"}, {}),
        )
        refused = 0
        for left, right, viewer in attempts:
            try:
                compare_attempts(
                    left, right, left_source="native_run", right_source="updraft_job", **viewer
                )
            except TrajectoryAccessError as error:
                refused += native["id"] not in str(error) and job["id"] not in str(error)
        link = share_link("https://nimbus.invalid/", {"attempts": [{"restricted": True}]})
        ok = refused == len(attempts) and not link["ok"] and link["url"] is None
        return ok, f"{refused} of {len(attempts)} restricted comparisons refused without detail"

    for check_id, run_check in (
        ("known_counts", known_counts),
        ("attach_trace", attach),
        ("invalid_attachment", invalid_attachment),
        ("divergence", divergence),
        ("recovery", recovery),
        ("unknown_vs_zero", unknown_vs_zero),
        ("filter", filtering),
        ("swap", swap),
        ("export_redacted", export_redacted),
        ("access_denied", access_denied),
    ):
        check(check_id, run_check)
    check(
        "trace_validation",
        lambda: (
            all(validate_trace(scenario[f"{s}_trace"])["ok"] for s in ("left", "right")),
            "both sample traces are valid",
        ),
    )
    report = {"ok": all(c["ok"] for c in checks), "checks": checks, "counts": counts}
    if sentinel in json.dumps(report):  # never echo it, even from a tampered scenario
        return {
            "ok": False,
            "checks": [{"id": "sentinel_absent", "ok": False, "detail": "secret in output"}],
            "counts": {},
        }
    return report
