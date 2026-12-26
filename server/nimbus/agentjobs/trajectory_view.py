"""One comparison, ready to show: the #123-#126 engines behind the browser.

``analyze`` takes the two attempts a comparison returned
(:func:`nimbus.agentjobs.trajectory.compare_attempts`) and any traces the user
attached, and answers with the validated attachments, aligned lanes, metric
rows, filtered counts and, when asked, a share link or an export. It reads and
stores nothing: everything it returns is derived from what the caller sent, so
it can reveal nothing the caller did not already hold. Traces live only for the
request that carries them.
"""

from __future__ import annotations

import copy
import json
from typing import Any

from nimbus.agentjobs.trajectory_alignment import align_timelines
from nimbus.agentjobs.trajectory_export import (
    export_html,
    export_json,
    filter_comparison,
    redact,
    share_link,
)
from nimbus.agentjobs.trajectory_metrics import compare_metrics
from nimbus.agentjobs.trajectory_trace import EVIDENCE_LABEL, validate_trace

SIDES = ("left", "right")


def _text(value: Any) -> Any:
    """Scalars as they are; anything nested as text, so it can be matched and redacted."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return json.dumps(value, default=str)


def _call_event(index: int, step: dict[str, Any]) -> dict[str, Any]:
    """One recorded native call in the event shape the engines align and filter."""
    args = step.get("input") if isinstance(step.get("input"), dict) else {}
    error = step.get("error")
    return {
        "id": step.get("source_id") or f"call-{index + 1}",
        "type": step.get("name") or step.get("kind"),
        "path": args.get("path") or args.get("file") or args.get("file_path"),
        "target": args.get("command"),
        "status": "failed" if error else "success",
        "summary": error.get("message") if isinstance(error, dict) else error,
        "duration_ms": step.get("duration_ms"),
    }


def _step_event(index: int, step: dict[str, Any]) -> dict[str, Any]:
    """One Updraft step, as a step: no action is inferred from it."""
    outcome = str(step.get("outcome") or "").lower()
    return {
        "id": step.get("source_id") or f"step-{index + 1}",
        "type": step.get("kind") or "step",
        "target": step.get("agent"),
        "status": "failed" if outcome in ("failed", "error") else step.get("outcome"),
        "summary": step.get("model"),
    }


def lane_events(attempt: dict[str, Any], trace: dict[str, Any] | None = None) -> list[dict]:
    """A lane's events: the attached trace's if there is one, else what was recorded."""
    if trace is not None:
        events = trace["events"]
    else:
        build = _call_event if attempt.get("source") == "native_run" else _step_event
        events = [build(i, s) for i, s in enumerate(attempt.get("steps") or [])]
    return [
        {key: _text(value) for key, value in event.items() if value is not None}
        for event in events
    ]


def _validate(payload: str, attempt: dict[str, Any]) -> dict[str, Any]:
    try:
        return validate_trace(payload, attempt=attempt)
    except RecursionError:
        return {
            "ok": False,
            "errors": [{"code": "malformed_json", "message": "trace is nested too deeply"}],
            "warnings": [],
            "trace": None,
            "event_count": 0,
        }


def analyze(
    attempts: list[dict[str, Any]],
    *,
    flags: list[dict[str, Any]] | None = None,
    paired_conclusion: dict[str, Any] | None = None,
    traces: dict[str, str | None] | None = None,
    action_types: list[str] | None = None,
    file: str | None = None,
    errors_only: bool = False,
    share_base_url: str | None = None,
    export_format: str | None = None,
) -> dict[str, Any]:
    """Everything the comparison view shows for two attempts and their attachments.

    A refused trace is reported under ``traces`` and left out of the analysis.
    Lanes are aligned over all their events; ``visible_rows`` names the rows the
    filter keeps, so filtering never changes what matched what.
    """
    checked: dict[str, dict[str, Any] | None] = {}
    accepted: dict[str, dict[str, Any] | None] = {}
    lanes: dict[str, list[dict[str, Any]]] = {}
    for side, attempt in zip(SIDES, attempts, strict=True):
        payload = (traces or {}).get(side)
        result = None if payload is None else _validate(payload, attempt)
        accepted[side] = result["trace"] if result and result["ok"] else None
        checked[side] = (
            None
            if result is None
            else {
                "ok": result["ok"],
                "errors": result["errors"],
                "warnings": result["warnings"],
                "event_count": result["event_count"],
                "evidence_label": EVIDENCE_LABEL,
            }
        )
        lanes[side] = lane_events(attempt, accepted[side])

    alignment = align_timelines(
        *(
            {"events": lanes[side]}
            if accepted[side] is not None
            else {"evidence_level": attempt.get("evidence_level"), "steps": lanes[side]}
            for side, attempt in zip(SIDES, attempts, strict=True)
        )
    )
    metrics = compare_metrics(
        attempts[0],
        attempts[1],
        left_trace=accepted["left"],
        right_trace=accepted["right"],
    )["rows"]

    comparison_flags = list(flags or [])
    for side in SIDES:
        if accepted[side] is not None:
            comparison_flags.append(
                {
                    "code": "user_supplied_evidence",
                    "severity": "info",
                    "message": f"The {side} events are a user-supplied trace.",
                }
            )
    filtered = filter_comparison(
        {
            "attempts": [
                {**copy.deepcopy(attempt), "steps": lanes[side], "attachment": bool(accepted[side])}
                for side, attempt in zip(SIDES, attempts, strict=True)
            ],
            "metrics": copy.deepcopy(metrics),
            "flags": comparison_flags,
            "paired_conclusion": paired_conclusion,
        },
        action_types=action_types,
        file=file,
        errors_only=errors_only,
    )
    kept = [{str(e["id"]) for e in attempt["steps"]} for attempt in filtered["attempts"]]
    visible = [
        index
        for index, row in enumerate(alignment["rows"])
        if any(row[side] and str(row[side]["id"]) in kept[i] for i, side in enumerate(SIDES))
    ]

    export = None
    if export_format is not None:
        render = export_html if export_format == "html" else export_json
        export = {"format": export_format, "content": render(filtered)}
    return {
        "traces": checked,
        "alignment": redact(alignment),
        "visible_rows": visible,
        "counts": filtered["counts"],
        "metrics": redact(metrics),
        "share": (
            None if share_base_url is None else share_link(share_base_url, filtered)
        ),
        "export": export,
    }
