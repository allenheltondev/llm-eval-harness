"""One comparison, run through every trajectory engine (#127).

The web app's lanes, metrics, filters and exports all come from
:func:`analyze`, which composes the engines of #122-#126 and adds none of its
own rules. Attached traces are validated against the attempt they are
attached to and live only for this request: nothing is stored.

Raw tool arguments, outputs and error text never leave: the lanes and exports
carry each call's name, path, status and duration only.
"""

from __future__ import annotations

from typing import Any

from nimbus.agentjobs.trajectory import compare_attempts
from nimbus.agentjobs.trajectory_alignment import align_timelines
from nimbus.agentjobs.trajectory_export import export_html, export_json, filter_comparison, redact
from nimbus.agentjobs.trajectory_metrics import compare_metrics
from nimbus.agentjobs.trajectory_trace import EVIDENCE_LABEL, attach_trace

SIDES = ("left", "right")


def _recorded_events(attempt: dict[str, Any]) -> list[dict[str, Any]]:
    """An attempt's own calls or steps as timeline events."""
    events = []
    for step in attempt["steps"]:
        event: dict[str, Any] = {"id": step.get("source_id") or f"step-{step['index'] + 1}"}
        if step.get("kind") == "tool_call":
            arguments = step.get("input") if isinstance(step.get("input"), dict) else {}
            event["type"] = step.get("name") or "tool_call"
            event["path"] = next(
                (arguments[k] for k in ("path", "file", "file_path") if arguments.get(k)), None
            )
            event["status"] = "failed" if step.get("error") else "success"
            event["duration_ms"] = step.get("duration_ms")
        else:
            event["type"] = step.get("kind") or "step"
            event["status"] = step.get("outcome")
            event["summary"] = step.get("model")
        events.append({key: value for key, value in event.items() if value is not None})
    return events


def _public(attempt: dict[str, Any]) -> dict[str, Any]:
    """A normalized attempt without raw payloads or error text."""
    return {
        **attempt,
        "outcome": {**attempt["outcome"], "error": None},
        "steps": [
            {k: v for k, v in step.items() if k not in ("input", "output", "error")}
            for step in attempt["steps"]
        ],
    }


def analyze(
    left: dict[str, Any],
    right: dict[str, Any],
    *,
    left_source: str,
    right_source: str,
    traces: dict[str, Any] | None = None,
    action_types: list[str] | None = None,
    file: str | None = None,
    errors_only: bool = False,
    viewer_user: str | None = None,
    viewer_tenants: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Attach, align, measure, filter and export one pair of stored records.

    A refused trace is reported under ``attachments`` and left out; access is
    checked (and refused) before anything else is read.
    """
    compared = compare_attempts(
        left,
        right,
        left_source=left_source,
        right_source=right_source,
        viewer_user=viewer_user,
        viewer_tenants=viewer_tenants,
    )
    attempts = compared["attempts"]
    state: dict[str, Any] | None = None
    attachments: dict[str, Any] = {side: None for side in SIDES}
    events: list[list[dict[str, Any]]] = []
    for side, record, attempt in zip(SIDES, (left, right), attempts, strict=True):
        payload = (traces or {}).get(side)
        trace = None
        if payload is not None:
            # The job id a trace names is the attempt id the comparison shows.
            attached = attach_trace(
                state, side, payload, attempt={**attempt, "stack": record.get("stack")}
            )
            state = attached["state"]
            trace = attached["attachment"]["trace"] if attached["ok"] else None
            attachments[side] = {
                "ok": attached["ok"],
                "errors": attached["errors"],
                "warnings": attached["warnings"],
                "evidence_label": EVIDENCE_LABEL,
                "events": trace["events"] if trace else [],
            }
        events.append(trace["events"] if trace else _recorded_events(attempt))

    traced = [bool(attachments[side] and attachments[side]["ok"]) for side in SIDES]
    metrics = compare_metrics(
        *attempts,
        left_trace=events[0] if traced[0] else None,
        right_trace=events[1] if traced[1] else None,
    )
    filtered = filter_comparison(
        {"attempts": [{"steps": lane} for lane in events]},
        action_types=action_types,
        file=file,
        errors_only=errors_only,
    )
    lanes = [lane["steps"] for lane in filtered["attempts"]]
    aligned = align_timelines(
        *(
            {"events": lane}
            if has_trace
            else {"steps": lane, "evidence_level": attempt["evidence_level"]}
            for lane, has_trace, attempt in zip(lanes, traced, attempts, strict=True)
        )
    )

    result = redact(
        {
            "attempts": [_public(attempt) for attempt in attempts],
            "flags": compared["flags"],
            "paired_conclusion": compared["paired_conclusion"],
            "attachments": attachments,
            "lanes": aligned,
            "counts": filtered["counts"],
            "filters": filtered["filters"],
            "action_types": sorted({str(e["type"]) for lane in events for e in lane}),
            "metrics": metrics["rows"],
        }
    )
    exported = {
        "attempts": [
            {
                **attempt,
                "steps": lane,
                "timeline_evidence": EVIDENCE_LABEL if has_trace else "recorded",
            }
            for attempt, lane, has_trace in zip(result["attempts"], lanes, traced, strict=True)
        ],
        "flags": result["flags"]
        + [
            {
                "code": "user_supplied_trace",
                "severity": "info",
                "message": f"The {side} timeline is a user-supplied trace.",
            }
            for side, has_trace in zip(SIDES, traced, strict=True)
            if has_trace
        ],
        **{
            key: result[key]
            for key in ("paired_conclusion", "metrics", "counts", "filters", "lanes")
        },
    }
    result["exports"] = {"json": export_json(exported), "html": export_html(exported)}
    return result
