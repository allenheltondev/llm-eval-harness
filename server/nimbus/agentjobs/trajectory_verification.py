"""Verify trajectory comparison end to end on synthetic evidence (#127).

No server, table, model or network: :func:`synthetic_scenario` builds two
attempts with known counts, and :func:`verify_trajectory_workflow` runs them
through the comparison (#122), trace (#123), metric (#124), alignment (#125)
and export (#126) engines. From ``server/``::

    uv run python -m nimbus.agentjobs.trajectory_verification             # run the checks
    uv run python -m nimbus.agentjobs.trajectory_verification --write DIR # sample traces

The raw traces carry :data:`SENTINEL_SECRET` in fields no engine may pass on.
It matches no redaction pattern on purpose: only omitting the field removes it.
"""

from __future__ import annotations

import argparse
import copy
import json
from collections.abc import Callable
from pathlib import Path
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
    swap_comparison,
)
from nimbus.agentjobs.trajectory_metrics import compare_metrics
from nimbus.agentjobs.trajectory_trace import (
    EVIDENCE_LABEL,
    MAX_TRACE_BYTES,
    TRACE_FORMAT,
    TRACE_VERSION,
    attach_trace,
    remove_trace,
    validate_trace,
)

SENTINEL_SECRET = "SENTINEL-7f3a9c41-must-never-leave"

CASE_ID = "synthetic-case"
BASE_SHA = "a" * 40
NATIVE_RUN_ID = "synthetic-native-run"
NATIVE_RETRY_RUN_ID = "synthetic-native-retry"
JOB_STACK = "example"
JOB_ID = f"{JOB_STACK}#synthetic-job"

_SOURCE = "src/calc.py"
_TESTS = "tests/test_calc.py"
#: (type, path, status). The second lane runs the tests before editing, fails,
#: then edits and passes: it diverges at the third row and recovers one error.
_LEFT = (
    ("read", _SOURCE, "success"),
    ("read", _TESTS, "success"),
    ("edit", _SOURCE, "success"),
    ("test", _TESTS, "success"),
)
_RIGHT = (
    ("read", _SOURCE, "success"),
    ("read", _TESTS, "success"),
    ("test", _TESTS, "failed"),
    ("edit", _SOURCE, "success"),
    ("test", _TESTS, "success"),
)


def native_run_record(run_id: str = NATIVE_RUN_ID) -> dict[str, Any]:
    """A stored native run; the retry run's transcript is the right-hand lane's."""
    calls = _RIGHT if run_id == NATIVE_RETRY_RUN_ID else _LEFT
    return {
        "id": run_id,
        "model_id": f"synthetic.{run_id}",
        "system_prompt": "Synthetic system prompt.",
        "user_prompt": "Synthetic task: fix the calculator.",
        "config": {"case_id": CASE_ID},
        "tool_transcript": [
            {
                "tool_use_id": f"{run_id}-call-{number}",
                "name": kind,
                "input": {"path": path},
                "output": "synthetic output",
                "duration_ms": 100,
                "error": {"code": "test_failed", "message": "1 test failed"}
                if status == "failed"
                else None,
            }
            for number, (kind, path, status) in enumerate(calls, start=1)
        ],
        "metrics": {"input_tokens": 100, "output_tokens": 20, "cost_usd": 0.01},
        "status": "completed",
        "error": None,
    }


def updraft_job_record() -> dict[str, Any]:
    """A stored Updraft job: a step summary, with no cost or tool transcript."""

    def step(kind: str, run_id: str, outcome: str) -> dict[str, Any]:
        return {
            "kind": kind,
            "agent": f"synthetic-{kind}",
            "model": "synthetic-model",
            "run_id": run_id,
            "outcome": outcome,
        }

    return {
        "id": JOB_ID,
        "stack": JOB_STACK,
        "tenant_id": "synthetic-tenant",
        "kind": "implement",
        "status": "finished",
        "outcome": "succeeded",
        "updraft_outcome": "succeeded",
        "verification_passed": True,
        "steps": [
            step("implement", "synthetic-step-1", "succeeded"),
            step("review", "synthetic-step-2", "approved"),
        ],
        "telemetry": {"input_tokens": 1200},
        "tags": {"task_id": CASE_ID, "team": "synthetic-team", "trial": 1},
        "ran": {"base_sha": BASE_SHA},
    }


def _trace(events: tuple[tuple[str, str, str], ...], attempt: dict[str, Any]) -> dict[str, Any]:
    return {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": attempt,
        "events": [
            {
                "id": f"e{number}",
                "type": kind,
                "path": path,
                "status": status,
                "timestamp": f"2026-01-01T00:00:{number:02d}Z",
                "duration_ms": 100,
                "summary": f"Synthetic {kind} of {path}",
                "input": {"api_key": SENTINEL_SECRET},
                "output": f"environment dump: {SENTINEL_SECRET}",
                "raw": SENTINEL_SECRET,
            }
            for number, (kind, path, status) in enumerate(events, start=1)
        ],
    }


def synthetic_scenario() -> dict[str, Any]:
    """A detailed native attempt, a summary-only Updraft attempt and two raw traces."""
    return {
        "sentinel_secret": SENTINEL_SECRET,
        "native_attempt": normalize_native_run(native_run_record()),
        "updraft_attempt": normalize_updraft_job(updraft_job_record()),
        "left_trace": _trace(_LEFT, {"job_id": NATIVE_RUN_ID, "case_id": CASE_ID}),
        "right_trace": _trace(
            _RIGHT, {"job_id": JOB_ID, "case_id": CASE_ID, "trial": 1, "revision": BASE_SHA}
        ),
        "expected": {
            "left_events": len(_LEFT),
            "right_events": len(_RIGHT),
            "right_steps": 2,
            "first_divergence_index": 2,
            "recovered_errors": 1,
        },
    }


def _traces(scenario: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Both traces, validated; a refusal fails whichever check needed them."""
    left = validate_trace(scenario["left_trace"], attempt=scenario["native_attempt"])
    right = validate_trace(scenario["right_trace"], attempt=scenario["updraft_attempt"])
    if not (left["ok"] and right["ok"]):
        raise ValueError("a synthetic trace was refused")
    return left["trace"], right["trace"]


def _metrics(scenario: dict[str, Any], *, right_trace: bool = True) -> dict[str, Any]:
    left, right = _traces(scenario)
    rows = compare_metrics(
        scenario["native_attempt"],
        scenario["updraft_attempt"],
        left_trace=left,
        right_trace=right if right_trace else None,
    )["rows"]
    return {row["metric"]: row for row in rows}


def _comparison(scenario: dict[str, Any]) -> dict[str, Any]:
    """The two attempts with their traces' events, as filter and swap take them."""
    left, right = _traces(scenario)
    return {
        "attempts": [
            {**scenario["native_attempt"], "steps": left["events"]},
            {**scenario["updraft_attempt"], "steps": right["events"]},
        ],
        "metrics": list(_metrics(scenario).values()),
    }


def _known_counts(scenario: dict[str, Any], counts: dict[str, Any]) -> tuple[bool, str]:
    left, right = _traces(scenario)
    counts["left_events"] = len(left["events"])
    counts["right_events"] = len(right["events"])
    counts["right_steps"] = len(scenario["updraft_attempt"]["steps"])
    keys = ("left_events", "right_events", "right_steps")
    return (
        all(counts[key] == scenario["expected"][key] for key in keys),
        ", ".join(f"{key} {counts[key]} (expected {scenario['expected'][key]})" for key in keys),
    )


def _attach(scenario: dict[str, Any], _: dict[str, Any]) -> tuple[bool, str]:
    attempt = scenario["native_attempt"]
    before = copy.deepcopy(attempt)
    first = attach_trace(None, "left", scenario["left_trace"], attempt=attempt)
    replaced = attach_trace(first["state"], "left", scenario["left_trace"], attempt=attempt)
    removed = remove_trace(replaced["state"], "left")
    ok = (
        first["ok"]
        and replaced["ok"]
        and first["attachment"]["evidence_label"] == EVIDENCE_LABEL
        and removed["left"] is None
        and attempt == before
    )
    return ok, "attached, replaced and removed; labelled user-supplied; attempt unchanged"


def _invalid(scenario: dict[str, Any], _: dict[str, Any]) -> tuple[bool, str]:
    attempt = scenario["native_attempt"]
    valid = scenario["left_trace"]
    cases = {
        "malformed_json": "{not json",
        "unsupported_format": {**valid, "format": "something-else"},
        "identity_mismatch": {**valid, "attempt": {"job_id": "another-attempt"}},
        "oversized": " " * (MAX_TRACE_BYTES + 1),
    }
    held = attach_trace(None, "left", valid, attempt=attempt)["state"]
    ok = held["left"] is not None
    for code, payload in cases.items():
        result = attach_trace(held, "left", payload, attempt=attempt)
        ok = ok and not result["ok"] and result["state"] == held
        ok = ok and code in {error["code"] for error in result["errors"]}
    return ok, f"refused without changing the attachment: {', '.join(cases)}"


def _divergence(scenario: dict[str, Any], counts: dict[str, Any]) -> tuple[bool, str]:
    left, right = _traces(scenario)
    found = align_timelines(left["events"], right["events"])["first_divergence_index"]
    counts["first_divergence_index"] = found
    expected = scenario["expected"]["first_divergence_index"]
    return found == expected, f"first divergence at row index {found} (expected {expected})"


def _recovery(scenario: dict[str, Any], counts: dict[str, Any]) -> tuple[bool, str]:
    row = _metrics(scenario)["recovered_errors"]
    counts["recovered_errors"] = row["left"] + row["right"]
    expected = scenario["expected"]["recovered_errors"]
    return (
        counts["recovered_errors"] == expected,
        f"recovered errors: left {row['left']}, right {row['right']} "
        f"(expected {expected} in total)",
    )


def _unknown_vs_zero(scenario: dict[str, Any], _: dict[str, Any]) -> tuple[bool, str]:
    row = _metrics(scenario, right_trace=False)["recovered_errors"]
    ok = (
        row["left"] == 0
        and row["coverage"]["left"] == "full"
        and row["right"] is None
        and row["coverage"]["right"] == "unavailable"
        and row["delta"] is None
    )
    return ok, (
        f"recovered_errors: left is a real zero ({row['left']}, coverage "
        f"{row['coverage']['left']}); right is unknown (coverage "
        f"{row['coverage']['right']}, not zero); no delta"
    )


def _filter(scenario: dict[str, Any], _: dict[str, Any]) -> tuple[bool, str]:
    comparison = _comparison(scenario)
    total = [len(a["steps"]) for a in comparison["attempts"]]

    def kept(**filters: Any) -> list[int]:
        counts = filter_comparison(comparison, **filters)["counts"]
        return [counts["left"]["filtered"], counts["right"]["filtered"]]

    results = {
        "errors only": (kept(errors_only=True), [0, 1]),
        "type edit": (kept(action_types=["edit"]), [1, 1]),
        f"file {_TESTS}": (kept(file=_TESTS), [2, 3]),
        "reset": (kept(), total),
    }
    return all(got == want for got, want in results.values()), "; ".join(
        f"{name}: {got[0]} left, {got[1]} right" for name, (got, _want) in results.items()
    )


def _swap(scenario: dict[str, Any], _: dict[str, Any]) -> tuple[bool, str]:
    comparison = _comparison(scenario)
    once = swap_comparison(comparison)
    before = {row["metric"]: row for row in comparison["metrics"]}["tool_calls"]
    after = {row["metric"]: row for row in once["metrics"]}["tool_calls"]
    ok = (
        once["attempts"] == comparison["attempts"][::-1]
        and (after["left"], after["right"]) == (before["right"], before["left"])
        and after["delta"] == -before["delta"]
        and swap_comparison(once)["attempts"] == comparison["attempts"]
    )
    return ok, f"sides exchanged; tool_calls delta {before['delta']} became {after['delta']}"


def _export(scenario: dict[str, Any], _: dict[str, Any]) -> tuple[bool, str]:
    secret = scenario["sentinel_secret"]
    # The raw traces on purpose: the exporter must drop their raw fields itself.
    payload = {
        "attempts": [
            {**scenario["native_attempt"], "steps": scenario["left_trace"]["events"]},
            {**scenario["updraft_attempt"], "steps": scenario["right_trace"]["events"]},
        ]
    }
    planted = bool(secret) and secret in json.dumps(payload)
    outputs = [export_json(payload), export_html(payload), json.dumps(_traces(scenario))]
    ok = (
        planted
        and not any(secret in text for text in outputs)
        and not any(scheme in outputs[1] for scheme in ("http://", "https://"))
    )
    return ok, "JSON, HTML and validated traces omit the planted secret; HTML is offline"


def _access(scenario: dict[str, Any], _: dict[str, Any]) -> tuple[bool, str]:
    mine = native_run_record(NATIVE_RETRY_RUN_ID)
    theirs = {**native_run_record(), "config": {"user": "someone-else"}}
    job = updraft_job_record()
    smoke = {**job, "stack": "nimbus-smoke-synthetic"}
    attempts = {
        "another user's run": (theirs, "native_run", {"viewer_user": "viewer"}),
        "another tenant's job": (job, "updraft_job", {"viewer_tenants": frozenset({"other"})}),
        "a smoke-test job": (smoke, "updraft_job", {}),
    }
    ok = True
    for record, source, viewer in attempts.values():
        try:
            compare_attempts(
                mine, record, left_source="native_run", right_source=source, **viewer
            )
            ok = False
        except TrajectoryAccessError as refusal:
            ok = ok and str(record["id"]) not in str(refusal)
    return ok, f"refused without naming the attempt: {', '.join(attempts)}"


_CHECKS: tuple[tuple[str, Callable[..., tuple[bool, str]]], ...] = (
    ("known_counts", _known_counts),
    ("attach_trace", _attach),
    ("invalid_attachment", _invalid),
    ("divergence", _divergence),
    ("recovery", _recovery),
    ("unknown_vs_zero", _unknown_vs_zero),
    ("filter", _filter),
    ("swap", _swap),
    ("export_redacted", _export),
    ("access_denied", _access),
)


def verify_trajectory_workflow(scenario: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run every check over ``scenario``; ``ok`` only when all of them pass."""
    scenario = synthetic_scenario() if scenario is None else scenario
    checks: list[dict[str, Any]] = []
    counts: dict[str, Any] = {}
    for check_id, check in _CHECKS:
        try:
            ok, detail = check(scenario, counts)
        except Exception as error:  # a broken scenario fails its checks, not the run
            ok, detail = False, f"could not run: {type(error).__name__}"
        checks.append({"id": check_id, "ok": bool(ok), "detail": detail})
    secret = scenario.get("sentinel_secret") or SENTINEL_SECRET
    for check in checks:
        if secret in check["detail"]:
            check.update(ok=False, detail="withheld: the detail held the sentinel")
    return {"ok": all(check["ok"] for check in checks), "checks": checks, "counts": counts}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify trajectory comparison offline.")
    parser.add_argument("--write", metavar="DIR", help="write the two sample traces and stop")
    args = parser.parse_args(argv)
    if args.write:
        directory = Path(args.write)
        directory.mkdir(parents=True, exist_ok=True)
        scenario = synthetic_scenario()
        for side in ("left", "right"):
            path = directory / f"{side}-trace.json"
            path.write_text(json.dumps(scenario[f"{side}_trace"], indent=2) + "\n")
            print(path)
        return 0
    result = verify_trajectory_workflow()
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
