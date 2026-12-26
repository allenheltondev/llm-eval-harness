"""One compared pair run through the trace, metric, alignment and filter engines.

The app's lanes, metric table and downloads all come from :func:`analyze`, so
they cannot disagree. It joins the engines and holds no rules of its own but
two: a timeline made from recorded steps carries only display fields (never
tool arguments or outputs), and no divergence is claimed when a side has only a
step summary.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from nimbus.agentjobs.trajectory_alignment import align_timelines
from nimbus.agentjobs.trajectory_export import export_html, export_json, filter_comparison, redact
from nimbus.agentjobs.trajectory_metrics import compare_metrics
from nimbus.agentjobs.trajectory_trace import validate_trace

SIDES = ("left", "right")
_PATH_KEYS = ("path", "file", "file_path")


def _recorded_events(attempt: Mapping[str, Any]) -> list[dict[str, Any]]:
    """An attempt's own steps as timeline events, when no trace is attached."""
    native = attempt.get("source") == "native_run"
    events = []
    for number, step in enumerate(attempt.get("steps") or [], start=1):
        event: dict[str, Any] = {"id": step.get("source_id") or f"step-{number}"}
        if native:
            inp = step.get("input") if isinstance(step.get("input"), Mapping) else {}
            path = next((inp[k] for k in _PATH_KEYS if isinstance(inp.get(k), str)), None)
            error = step.get("error")
            if isinstance(error, Mapping):
                error = error.get("message") or error.get("code")
            event.update(
                type=step.get("name") or "tool_call",
                path=path,
                status="failed" if error else "success",
                error=str(error) if error else None,
                duration_ms=step.get("duration_ms"),
            )
        else:
            event.update(type=step.get("kind") or "step", status=step.get("outcome"))
        events.append({key: value for key, value in event.items() if value is not None})
    return events


def analyze(
    comparison: Mapping[str, Any],
    *,
    left_trace: str | dict[str, Any] | None = None,
    right_trace: str | dict[str, Any] | None = None,
    action_types: list[str] | None = None,
    file: str | None = None,
    errors_only: bool = False,
) -> dict[str, Any]:
    """Timeline, metrics and filtered counts for a :func:`compare_attempts` result.

    A refused trace is reported under ``attachments`` and that side keeps its
    recorded steps. The result is redacted and safe to export.
    """
    attempts = comparison["attempts"]
    traces: list[dict[str, Any] | None] = [None, None]
    attachments: dict[str, Any] = {"left": None, "right": None}
    for index, (side, payload) in enumerate(zip(SIDES, (left_trace, right_trace), strict=True)):
        if payload is None:
            continue
        checked = validate_trace(payload, attempt=attempts[index])
        traces[index] = checked["trace"]
        attachments[side] = {
            key: checked[key]
            for key in ("ok", "errors", "warnings", "event_count", "evidence_label")
        }

    events, evidence, lanes = [], {}, []
    flags = list(comparison.get("flags") or [])
    for index, side in enumerate(SIDES):
        attempt, trace = attempts[index], traces[index]
        if trace is None:
            own = _recorded_events(attempt)
            level = attempt.get("evidence_level")
            evidence[side] = str(level).replace("_", " ")
            lanes.append({"steps": own, "evidence_level": level})
        else:
            own = trace["events"]
            evidence[side] = "user-supplied trace"
            lanes.append({"events": own})
            flags.append(
                {
                    "code": f"user_supplied_evidence_{side}",
                    "severity": "info",
                    "message": f"The {side} timeline is a user-supplied trace.",
                }
            )
        events.append(own)

    aligned = align_timelines(lanes[0], lanes[1])
    if aligned["summary_only"]:
        aligned["first_divergence_index"] = None
        aligned["jumps"]["first_divergence"] = None

    # The position is the filter's key: recorded source ids may repeat or be absent.
    numbered = [
        {"events": [{**event, "_n": n} for n, event in enumerate(own)]} for own in events
    ]
    filtered = filter_comparison(
        {"attempts": numbered}, action_types=action_types, file=file, errors_only=errors_only
    )
    kept = [{event["_n"] for event in lane["events"]} for lane in filtered["attempts"]]

    positions = [0, 0]
    rows = []
    for row in aligned["rows"]:
        out = dict(row)
        for index, side in enumerate(SIDES):
            hidden = False
            if row[side] is not None:
                # Alignment keeps each lane's order, so the nth event seen is event n.
                hidden = positions[index] not in kept[index]
                positions[index] += 1
            out[f"{side}_filtered_out"] = hidden
        rows.append(out)
    aligned["rows"] = rows

    metrics = compare_metrics(
        attempts[0], attempts[1], left_trace=traces[0], right_trace=traces[1]
    )
    return redact(
        {
            "attempts": [
                {
                    **attempts[index],
                    "steps": [e for n, e in enumerate(events[index]) if n in kept[index]],
                }
                for index in range(2)
            ],
            "flags": flags,
            "paired_conclusion": comparison.get("paired_conclusion"),
            "attachments": attachments,
            "evidence": evidence,
            "timeline": aligned,
            "metrics": metrics["rows"],
            "counts": filtered["counts"],
            "filters": filtered["filters"],
        }
    )


def export_analysis(analysis: Mapping[str, Any], kind: str) -> dict[str, str]:
    """A download of what is shown: the filtered events and every metric row.

    Timeline rows are left out: they hold both lanes unfiltered.
    """
    payload = {k: v for k, v in analysis.items() if k not in ("timeline", "attachments")}
    if kind == "html":
        return {
            "filename": "trajectory-comparison.html",
            "media_type": "text/html",
            "content": export_html(payload),
        }
    return {
        "filename": "trajectory-comparison.json",
        "media_type": "application/json",
        "content": export_json(payload),
    }
