"""End-to-end check of trajectory comparison with no live services (#127).

:func:`synthetic_scenario` builds one native attempt (detailed evidence), one
Updraft attempt (step summary only) and two hand-written traces with known
counts. A *sentinel secret* is planted only in raw trace fields (``input``,
``raw`` and a ``token=...`` summary) that the engines must omit or redact.

:func:`verify_trajectory_workflow` runs the #123-#126 engines (trace
attachment, metrics, alignment, filter/swap/export, access) over that scenario
and reports one check per behaviour. It touches no network, no database and no
model; ``ok`` is true only when every check passes, so a scenario whose
``expected`` counts were altered fails. The sentinel never appears in the
result: details name counts and codes, not payload text.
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
)

SENTINEL_SECRET = "sentinel-secret-5e1c0d7a"
_TASK = "synthetic-task-1"
_BASE_SHA = "b" * 40


def _event(
    event_id: str,
    kind: str,
    status: str,
    second: int,
    *,
    path: str | None = None,
    target: str | None = None,
    secret: bool = False,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "id": event_id,
        "type": kind,
        "status": status,
        "timestamp": f"2026-01-01T00:00:{second:02d}Z",
        "duration_ms": 10 * (second + 1),
        "summary": f"{kind} {path or target}",
    }
    if path:
        event["path"] = path
    if target:
        event["target"] = target
    if secret:
        # Raw payload fields: the validator drops them, the exporter omits them.
        event["input"] = {"api_key": SENTINEL_SECRET}
        event["raw"] = f"stdout leaked password={SENTINEL_SECRET}"
        event["summary"] += f" token={SENTINEL_SECRET}"
    return event


def _trace(job_id: str, events: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": {"job_id": job_id, "case_id": _TASK},
        "events": events,
    }


def synthetic_scenario() -> dict[str, Any]:
    """Fixed, synthetic inputs and the counts every engine must reproduce."""
    left_events = [
        _event("l1", "read", "success", 0, path="src/app.py"),
        _event("l2", "edit", "failed", 1, path="src/app.py", secret=True),
        _event("l3", "edit", "success", 2, path="src/app.py"),
        _event("l4", "test", "failed", 3, target="tests/test_app.py"),
        _event("l5", "test", "success", 4, target="tests/test_app.py"),
    ]
    right_events = [
        _event("r1", "read", "success", 0, path="src/app.py"),
        _event("r2", "read", "success", 1, path="src/util.py", secret=True),
        _event("r3", "edit", "success", 2, path="src/app.py"),
        _event("r4", "test", "success", 3, target="tests/test_app.py"),
    ]
    native_run = {
        "id": "native-run-1",
        "model_id": "synthetic-model",
        "system_prompt": "synthetic",
        "user_prompt": "fix the synthetic bug",
        "config": {"case_id": _TASK, "user": "owner-a"},
        "status": "completed",
        "metrics": {"input_tokens": 100, "output_tokens": 20},
        "tool_transcript": [
            {
                "tool_use_id": f"t{i}",
                "name": name,
                "input": {"path": "src/app.py"},
                "output": "ok",
                "duration_ms": 10,
                "error": {"code": "failed"} if failed else None,
            }
            for i, (name, failed) in enumerate(
                [
                    ("read_file", False),
                    ("edit", True),
                    ("edit", False),
                    ("pytest", True),
                    ("pytest", False),
                ]
            )
        ],
    }
    updraft_job = {
        "id": "synthetic-stack#job-7",
        "stack": "synthetic-stack",
        "job_id": "job-7",
        "kind": "implement",
        "status": "finished",
        "outcome": "succeeded",
        "updraft_outcome": "succeeded",
        "tags": {"task_id": _TASK, "benchmark_id": "synthetic-bench", "trial": 1},
        "ran": {"base_sha": _BASE_SHA},
        "telemetry": {"input_tokens": 300, "output_tokens": 50},
        "steps": [
            {
                "kind": kind,
                "run_id": f"step-{i}",
                "agent": "synthetic",
                "model": "synthetic-model",
                "outcome": "succeeded",
            }
            for i, kind in enumerate(["plan", "implement", "verify"])
        ],
    }
    return {
        "sentinel_secret": SENTINEL_SECRET,
        "native_attempt": normalize_native_run(native_run),
        "updraft_attempt": normalize_updraft_job(updraft_job),
        "left_trace": _trace("native-run-1", left_events),
        "right_trace": _trace("synthetic-stack#job-7", right_events),
        "expected": {
            "left_events": 5,
            "right_events": 4,
            "right_steps": 3,
            "first_divergence_index": 1,
            "recovered_errors": 2,
        },
        # Raw records, for the access check (which runs before normalization).
        "records": {"native_run": native_run, "updraft_job": updraft_job},
    }


def _metric(metrics: dict[str, Any], name: str) -> dict[str, Any]:
    return next(row for row in metrics["rows"] if row["metric"] == name)


def verify_trajectory_workflow(scenario: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run the comparison engines over ``scenario`` (default: the synthetic one)."""
    scenario = scenario if scenario is not None else synthetic_scenario()
    expected = scenario["expected"]
    sentinel = scenario["sentinel_secret"]
    checks: list[dict[str, Any]] = []

    def check(check_id: str, ok: bool, detail: str) -> None:
        checks.append({"id": check_id, "ok": bool(ok), "detail": detail})

    native, updraft = scenario["native_attempt"], scenario["updraft_attempt"]

    # Attach: a trace on each side, as the browser does.
    state: dict[str, Any] | None = None
    attached = {}
    for side, attempt, key in (("left", native, "left_trace"), ("right", updraft, "right_trace")):
        result = attach_trace(state, side, scenario[key], attempt=attempt)
        attached[side] = result
        state = result["state"]
    attach_ok = all(r["ok"] for r in attached.values())
    labels = {r["attachment"]["evidence_label"] for r in attached.values() if r["attachment"]}
    check(
        "attach_trace",
        attach_ok and labels == {"user-supplied"},
        f"left ok={attached['left']['ok']}, right ok={attached['right']['ok']}, "
        f"evidence labelled {sorted(labels)}",
    )
    left_events = (attached["left"]["attachment"] or {}).get("trace", {}).get("events", [])
    right_events = (attached["right"]["attachment"] or {}).get("trace", {}).get("events", [])

    # Invalid attachments are refused, leave the state alone and never echo payload text.
    bad_payloads = {
        "malformed_json": "{not json " + sentinel,
        "unsupported_format": {**scenario["left_trace"], "format": "other"},
        "malformed_event": {**scenario["left_trace"], "events": [{"id": "x", "note": sentinel}]},
        "identity_mismatch": _trace("someone-else", scenario["left_trace"]["events"]),
    }
    refusals: dict[str, str | None] = {}
    state_kept = True
    for want, payload in bad_payloads.items():
        result = attach_trace(state, "left", payload, attempt=native)
        codes = [e["code"] for e in result["errors"]]
        refusals[want] = want if want in codes else None
        state_kept = state_kept and not result["ok"] and result["state"] == state
        state_kept = state_kept and sentinel not in json.dumps(result)
    check(
        "invalid_attachment",
        state_kept and all(refusals.values()),
        f"refused codes {sorted(k for k, v in refusals.items() if v)} of {sorted(refusals)}; "
        f"state unchanged={state_kept}",
    )

    # Alignment.
    aligned = align_timelines({"events": left_events}, {"events": right_events})
    divergence = aligned["first_divergence_index"]
    summary_view = align_timelines(native, updraft)
    check(
        "divergence",
        divergence == expected["first_divergence_index"] and summary_view["summary_only"],
        f"first divergence at row {divergence}, expected {expected['first_divergence_index']}; "
        f"summary-only view flagged={summary_view['summary_only']}",
    )

    # Metrics, with and without the attached traces.
    metrics = compare_metrics(native, updraft, left_trace=left_events, right_trace=right_events)
    recovered = _metric(metrics, "recovered_errors")
    check(
        "recovery",
        recovered["left"] == expected["recovered_errors"] and recovered["right"] == 0,
        f"recovered errors left={recovered['left']}, right={recovered['right']}, "
        f"expected left {expected['recovered_errors']}",
    )

    bare = compare_metrics(native, updraft, left_trace=left_events)
    unknown = _metric(bare, "recovered_errors")
    zero_calls = _metric(metrics, "tool_errors")
    unknown_ok = (
        unknown["right"] is None
        and unknown["coverage"]["right"] == "unavailable"
        and unknown["delta"] is None
        and recovered["right"] == 0
        and recovered["coverage"]["right"] == "full"
        and zero_calls["right"] == 0
    )
    check(
        "unknown_vs_zero",
        unknown_ok,
        f"summary-only side without a trace is {unknown['coverage']['right']} "
        f"(value {unknown['right']}, no delta); the same side with a trace has a real zero "
        f"(value {recovered['right']}, coverage {recovered['coverage']['right']})",
    )

    # Known counts.
    actual = {
        "left_events": len(left_events),
        "right_events": len(right_events),
        "right_steps": len(updraft["steps"]),
        "first_divergence_index": divergence,
        "recovered_errors": recovered["left"],
    }
    mismatched = sorted(k for k in expected if actual.get(k) != expected[k])
    check(
        "known_counts",
        not mismatched,
        f"actual {actual}" + (f"; differs from expected: {mismatched}" if mismatched else ""),
    )

    # Filter, swap, export over a comparison built from the validated events.
    comparison = {
        "attempts": [
            {"identity": {"attempt_id": "left"}, "source": native["source"], "events": left_events},
            {
                "identity": {"attempt_id": "right"},
                "source": updraft["source"],
                "events": right_events,
            },
        ],
        "metrics": metrics["rows"],
        "flags": [],
    }
    edits = filter_comparison(comparison, action_types=["edit"])
    errors = filter_comparison(comparison, errors_only=True)
    reset = filter_comparison(comparison)
    filter_ok = (
        edits["counts"]
        == {"left": {"filtered": 2, "total": 5}, "right": {"filtered": 1, "total": 4}}
        and errors["counts"]["left"]["filtered"] == 2
        and errors["counts"]["right"]["filtered"] == 0
        and reset["counts"]["left"]["filtered"] == 5
    )
    check(
        "filter",
        filter_ok,
        f"edit filter {edits['counts']}; errors-only left={errors['counts']['left']['filtered']} "
        f"right={errors['counts']['right']['filtered']}; "
        f"reset left={reset['counts']['left']['filtered']}",
    )

    swapped = swap_comparison(comparison)
    swapped_recovered = _metric({"rows": swapped["metrics"]}, "recovered_errors")
    swap_ok = (
        swapped["attempts"][0]["identity"]["attempt_id"] == "right"
        and swapped_recovered["left"] == 0
        and swapped_recovered["right"] == recovered["left"]
        and swap_comparison(swapped)["attempts"] == comparison["attempts"]
    )
    check(
        "swap",
        swap_ok,
        f"after swap left shows {swapped_recovered['left']} "
        f"and right {swapped_recovered['right']}; "
        "swapping twice restores the original",
    )

    raw_comparison = {
        "attempts": [
            {"identity": {"attempt_id": "left"}, "events": scenario["left_trace"]["events"]},
            {"identity": {"attempt_id": "right"}, "events": scenario["right_trace"]["events"]},
        ],
        "metrics": metrics["rows"],
    }
    exported = export_json(raw_comparison)
    page = export_html(raw_comparison)
    link = share_link(
        "https://example.invalid/compare",
        {
            **raw_comparison,
            "attempts": [
                {**a, "attachment": {"label": "user-supplied"}} for a in raw_comparison["attempts"]
            ],
        },
    )
    export_ok = (
        sentinel not in exported
        and sentinel not in page
        and sentinel not in str(link)
        and "http://" not in page
        and "https://" not in page
        and link["requires_reattachment"]
        and "attachment" not in (link["url"] or "")
    )
    check(
        "export_redacted",
        export_ok,
        f"JSON export {len(exported)} bytes and HTML export {len(page)} bytes carry no raw "
        f"payloads, secrets or remote resources; share link requires reattachment="
        f"{link['requires_reattachment']}",
    )

    # Access: another viewer is refused without detail; a restricted share link has no URL.
    records = copy.deepcopy(scenario["records"])
    refusal = None
    try:
        compare_attempts(
            records["native_run"],
            records["updraft_job"],
            left_source="native_run",
            right_source="updraft_job",
            viewer_user="someone-else",
        )
    except TrajectoryAccessError as error:
        refusal = str(error)
    allowed = compare_attempts(
        records["native_run"],
        records["updraft_job"],
        left_source="native_run",
        right_source="updraft_job",
        viewer_user="owner-a",
    )
    blocked_link = share_link(
        "https://example.invalid/compare",
        {"attempts": [{"accessible": False, "identity": {"attempt_id": "secret-id"}}]},
    )
    access_ok = (
        refusal is not None
        and "native-run-1" not in refusal
        and bool(allowed["attempts"])
        and not blocked_link["ok"]
        and blocked_link["url"] is None
        and "secret-id" not in json.dumps(blocked_link)
    )
    check(
        "access_denied",
        access_ok,
        "a different viewer is refused without attempt detail; the owner is served; "
        "a restricted attempt yields no share link",
    )

    result = {"ok": all(c["ok"] for c in checks), "checks": checks, "counts": actual}
    if sentinel in json.dumps(result):  # pragma: no cover - guards against a leaking detail string
        return {
            "ok": False,
            "checks": [
                {
                    "id": "sentinel_leak",
                    "ok": False,
                    "detail": "output contained the sentinel and was withheld",
                }
            ],
            "counts": {},
        }
    return result
