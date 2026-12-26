"""Verify the trajectory comparison end to end on synthetic evidence (#127).

``synthetic_scenario`` is one task attempted twice: a native run with a
recorded transcript and an Updraft job with only its steps, each with a
detailed trace to attach. Its counts are known, and a sentinel secret sits in
the raw trace fields the engines must drop or redact.

``verify_trajectory_workflow`` runs the trace, metrics, alignment and export
engines over it with no live service and answers check by check. Run it with
``python -m nimbus.agentjobs.trajectory_verification`` (exit 1 on a failure).

Everything here is synthetic: no real run, job, repository or credential.
"""

from __future__ import annotations

import copy
import json
import sys
from collections.abc import Callable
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
    MAX_TRACE_BYTES,
    TRACE_FORMAT,
    TRACE_VERSION,
    attach_trace,
)

#: Shaped like a key, so the redaction rules recognise it; it unlocks nothing.
SENTINEL_SECRET = "sk-synthetic-sentinel-0000000000"
_RUN_ID = "synthetic-native-run"
_JOB_ID = "prod#synthetic-job"
_REVISION = "c" * 40


def _event(number: int, kind: str, path: str, status: str, summary: str) -> dict[str, Any]:
    """A trace event carrying the sentinel everywhere it must not survive."""
    return {
        "id": f"e{number}",
        "type": kind,
        "path": path,
        "status": status,
        "timestamp": f"2026-01-01T00:00:{number * 5:02d}Z",
        "duration_ms": number * 100,
        "summary": f"{summary} (token={SENTINEL_SECRET})",
        "input": {"api_key": SENTINEL_SECRET},
        "output": f"raw output {SENTINEL_SECRET}",
        "arguments": [SENTINEL_SECRET],
    }


def _trace(attempt: dict[str, Any], events: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "format": TRACE_FORMAT,
        "version": TRACE_VERSION,
        "attempt": attempt,
        "events": events,
    }


def synthetic_scenario() -> dict[str, Any]:
    """Two synthetic attempts, their traces and the counts they must yield."""
    source, test = "src/example.py", "tests/test_example.py"
    calls = [
        ("read_file", {"path": source}, None),
        ("bash", {"command": "pytest"}, {"code": "test_failed", "message": "1 failed"}),
        ("edit_file", {"path": source}, None),
        ("bash", {"command": "pytest"}, None),
    ]
    native = normalize_native_run(
        {
            "id": _RUN_ID,
            "model_id": "synthetic-native-model",
            "system_prompt": "Synthetic system prompt.",
            "user_prompt": "Synthetic task: fix the example.",
            "config": {},
            "status": "completed",
            "metrics": {"input_tokens": 400, "output_tokens": 80},
            "tool_transcript": [
                {
                    "tool_use_id": f"call-{number}",
                    "name": name,
                    "input": args,
                    "output": "synthetic",
                    "duration_ms": number * 100,
                    "error": error,
                }
                for number, (name, args, error) in enumerate(calls, 1)
            ],
        }
    )
    updraft = normalize_updraft_job(
        {
            "id": _JOB_ID,
            "stack": "prod",
            "kind": "implement",
            "repository": "example/synthetic",
            "issue": 1,
            "status": "finished",
            "outcome": "succeeded",
            "updraft_outcome": "succeeded",
            "verification_passed": True,
            "steps": [
                {
                    "kind": "implement",
                    "agent": "synthetic-coder",
                    "model": "synthetic-model",
                    "run_id": "step-implement",
                    "outcome": "succeeded",
                },
                {
                    "kind": "review",
                    "agent": "synthetic-reviewer",
                    "model": "synthetic-review-model",
                    "run_id": "step-review",
                    "outcome": "ready-to-merge",
                },
            ],
            "telemetry": {"input_tokens": 500, "cost_usd": 0.25},
            "tags": {"task_id": "synthetic-case", "trial": 1},
            "ran": {"base_sha": _REVISION, "issue_fingerprint": "0123456789abcdef"},
        }
    )
    left = _trace(
        {"job_id": _RUN_ID},
        [
            _event(1, "read", source, "success", "Read the module"),
            _event(2, "test", test, "failed", "Ran the tests"),
            _event(3, "edit", source, "success", "Fixed the module"),
            _event(4, "test", test, "success", "Ran the tests again"),
        ],
    )
    right = _trace(
        {"job_id": _JOB_ID, "case_id": "synthetic-case", "trial": 1, "revision": _REVISION},
        [
            _event(1, "read", source, "success", "Read the module"),
            _event(2, "edit", source, "success", "Fixed the module"),
            _event(3, "test", test, "success", "Ran the tests"),
        ],
    )
    return {
        "sentinel_secret": SENTINEL_SECRET,
        "native_attempt": native,
        "updraft_attempt": updraft,
        "left_trace": left,
        "right_trace": right,
        "expected": {
            "left_events": 4,
            "right_events": 3,
            "right_steps": 2,
            "first_divergence_index": 1,
            "recovered_errors": 1,
        },
    }


class _Workflow:
    """The scenario with both traces attached, and what the engines made of it."""

    def __init__(self, scenario: dict[str, Any]) -> None:
        self.scenario = scenario
        self.native = scenario["native_attempt"]
        self.updraft = scenario["updraft_attempt"]
        self.first = attach_trace(None, "left", scenario["left_trace"], attempt=self.native)
        self.second = attach_trace(
            self.first["state"], "right", scenario["right_trace"], attempt=self.updraft
        )
        self.state = self.second["state"]
        self.left = self._events("left")
        self.right = self._events("right")
        self.alignment = align_timelines(self.left, self.right)
        self.metrics = self._metrics(self.left, self.right)
        self.comparison = {
            "attempts": [
                {**self.native, "steps": self.left},
                {**self.updraft, "steps": self.right},
            ],
            "metrics": list(self.metrics.values()),
        }
        #: Everything an engine handed back, to be searched for the sentinel.
        self.outputs: list[Any] = [self.state, self.alignment, self.metrics]

    def _events(self, side: str) -> list[dict[str, Any]]:
        attachment = self.state.get(side)
        return attachment["trace"]["events"] if attachment else []

    def _metrics(self, left: Any, right: Any) -> dict[str, dict[str, Any]]:
        rows = compare_metrics(
            self.native, self.updraft, left_trace=left, right_trace=right
        )["rows"]
        return {row["metric"]: row for row in rows}

    def counts(self) -> dict[str, Any]:
        return {
            "left_events": len(self.left),
            "right_events": len(self.right),
            "right_steps": len(self.updraft["steps"]),
            "first_divergence_index": self.alignment["first_divergence_index"],
            "recovered_errors": self.metrics["recovered_errors"]["left"],
        }

    def known_counts(self) -> tuple[bool, str]:
        expected, observed = self.scenario["expected"], self.counts()
        wrong = [k for k in observed if k not in expected or expected[k] != observed[k]]
        return not wrong, (
            f"expected {expected}, observed {observed}"
            + (f"; wrong: {', '.join(wrong)}" if wrong else "")
        )

    def attach_trace(self) -> tuple[bool, str]:
        attached = [self.state.get(side) for side in ("left", "right")]
        ok = (
            self.first["ok"]
            and self.second["ok"]
            and all(a and a["evidence_label"] == "user-supplied" for a in attached)
        )
        return ok, "both traces validated against their attempt and labelled user-supplied"

    def invalid_attachment(self) -> tuple[bool, str]:
        mismatched = copy.deepcopy(self.scenario["left_trace"])
        mismatched["attempt"] = {"job_id": "some-other-attempt"}
        refused = {}
        for name, payload in (
            ("not JSON", "not json"),
            ("another attempt's trace", mismatched),
            ("oversized", " " * (MAX_TRACE_BYTES + 1)),
        ):
            result = attach_trace(self.state, "left", payload, attempt=self.native)
            self.outputs.append(result)
            if not result["ok"] and result["state"] == self.state:
                refused[name] = result["errors"][0]["code"]
        return len(refused) == 3, f"refused, keeping the earlier attachment: {refused}"

    def divergence(self) -> tuple[bool, str]:
        index = self.alignment["first_divergence_index"]
        row = None if index is None else self.alignment["rows"][index]
        ok = (
            index == self.scenario["expected"]["first_divergence_index"]
            and row is not None
            and row["match"] != "matched"
        )
        return ok, f"first divergence at row {index} ({row['match'] if row else 'none'})"

    def recovery(self) -> tuple[bool, str]:
        recovered = self.metrics["recovered_errors"]["left"]
        retries = self.alignment["jumps"]["retries"]
        ok = recovered == self.scenario["expected"]["recovered_errors"] and bool(retries)
        return ok, f"left recovered {recovered} error(s); retry rows {retries}"

    def unknown_vs_zero(self) -> tuple[bool, str]:
        traced = self.metrics["tool_errors"]
        summary = self._metrics(self.left, None)["tool_errors"]
        ok = (
            traced["right"] == 0
            and traced["coverage"]["right"] == "full"
            and summary["right"] is None
            and summary["coverage"]["right"] == "unavailable"
            and summary["delta"] is None
        )
        return ok, (
            f"with its trace the right tool_errors is a real zero ({traced['right']}); "
            f"from step summaries alone it is unknown ({summary['right']}, "
            f"{summary['coverage']['right']}), not zero, and no delta is claimed"
        )

    def filter(self) -> tuple[bool, str]:
        errors = filter_comparison(self.comparison, errors_only=True)
        edits = filter_comparison(self.comparison, action_types=["edit"])
        reset = filter_comparison(self.comparison)
        self.outputs.extend([errors, edits, reset])
        totals = {"left": len(self.left), "right": len(self.right)}
        ok = all(
            errors["counts"][side]["total"] == total
            and errors["counts"][side]["filtered"]
            == sum(1 for e in events if e.get("status") == "failed")
            and edits["counts"][side]["filtered"]
            == sum(1 for e in events if e["type"] == "edit")
            and reset["counts"][side]["filtered"] == total
            for (side, total), events in zip(totals.items(), (self.left, self.right), strict=True)
        )
        return ok, f"errors only {errors['counts']}; edits only {edits['counts']}"

    def swap(self) -> tuple[bool, str]:
        swapped = swap_comparison(self.comparison)
        self.outputs.append(swapped)
        rows = zip(self.comparison["metrics"], swapped["metrics"], strict=True)
        ok = (
            swapped["attempts"] == self.comparison["attempts"][::-1]
            and all(
                after["left"] == before["right"]
                and after["right"] == before["left"]
                and (before["delta"] is None or after["delta"] == -before["delta"])
                for before, after in rows
            )
            and swap_comparison(swapped)["attempts"] == self.comparison["attempts"]
        )
        return ok, "sides, values and deltas swap, and swapping twice restores them"

    def export_redacted(self) -> tuple[bool, str]:
        secret = self.scenario["sentinel_secret"]
        # The raw traces go in, so the export itself has to drop and redact.
        raw = {
            "attempts": [
                {**self.native, "steps": self.scenario["left_trace"]["events"]},
                {**self.updraft, "steps": self.scenario["right_trace"]["events"]},
            ],
            "metrics": self.comparison["metrics"],
        }
        exported = [export_json(raw), export_html(raw)]
        self.outputs.extend(exported)
        ok = secret in json.dumps(raw) and not any(secret in text for text in exported)
        return ok, "JSON and HTML exports of the raw traces omit the sentinel"

    def access_denied(self) -> tuple[bool, str]:
        theirs = {"id": "not-yours", "config": {"user": "someone-else"}}
        refused = []
        try:
            compare_attempts(
                theirs,
                theirs,
                left_source="native_run",
                right_source="native_run",
                viewer_user="viewer",
            )
        except TrajectoryAccessError as error:
            if "not-yours" not in f"{error} {error.detail}":
                refused.append("comparison")
        link = share_link(
            "https://example.invalid/", {"attempts": [{"id": "not-yours", "restricted": True}]}
        )
        self.outputs.append(link)
        if not link["ok"] and link["url"] is None:
            refused.append("share link")
        return len(refused) == 2, f"refused without naming the attempt: {', '.join(refused)}"


CHECKS = (
    "known_counts",
    "attach_trace",
    "invalid_attachment",
    "divergence",
    "recovery",
    "unknown_vs_zero",
    "filter",
    "swap",
    "export_redacted",
    "access_denied",
)


def _run(check: Callable[[], tuple[bool, str]]) -> tuple[bool, str]:
    try:
        return check()
    except Exception as error:  # a broken scenario is a failed check, not a crash
        # The type only: a message can quote the evidence.
        return False, f"raised {type(error).__name__}"


def verify_trajectory_workflow(scenario: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run every check over ``scenario`` (the synthetic one by default).

    ``ok`` is all of them. ``counts`` are the observed ones. The sentinel is
    never in the answer.
    """
    scenario = copy.deepcopy(scenario) if scenario is not None else synthetic_scenario()
    secret = str(scenario.get("sentinel_secret") or SENTINEL_SECRET)
    checks: list[dict[str, Any]] = []
    counts: dict[str, Any] = {}
    try:
        workflow = _Workflow(scenario)
    except Exception as error:
        detail = f"the scenario could not be run: {type(error).__name__}"
        checks = [{"id": name, "ok": False, "detail": detail} for name in CHECKS]
    else:
        for name in CHECKS:
            ok, detail = _run(getattr(workflow, name))
            checks.append({"id": name, "ok": bool(ok), "detail": detail})
        try:
            counts = workflow.counts()
        except Exception:
            counts = {}
        leaked = secret in json.dumps(workflow.outputs, default=str)
        checks.append(
            {
                "id": "sentinel_absent",
                "ok": not leaked,
                "detail": "no engine output carries the sentinel"
                if not leaked
                else "an engine output carries the sentinel",
            }
        )
    report = {"ok": all(c["ok"] for c in checks), "checks": checks, "counts": counts}
    # Details quote counts from the scenario; scrub in case one quotes the secret.
    return json.loads(json.dumps(report, default=str).replace(secret, "[redacted]"))


def main() -> int:
    report = verify_trajectory_workflow()
    json.dump(report, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
