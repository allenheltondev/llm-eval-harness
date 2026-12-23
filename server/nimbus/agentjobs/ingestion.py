"""Why a dispatched job of a bench is still pending, readable from the bench itself.

A job is finished here once it is stored: from its ``Job Finished`` event
(:mod:`nimbus.agentjobs.lambda_app`), or by asking Updraft (:mod:`nimbus.agentjobs.sync`).
Updraft sends the events only for an installation a platform admin has opted in, and says
nothing when it does not send one. So a job nobody asked about, and whose event never came,
looks here like one still running.

:func:`ingestion` tells what this stack does know: which dispatched jobs it is waiting for,
what asking Updraft about each last found, whether an event of one arrived and could not be
read, and when it last stored any job of the caller's installations. It reads only this stack.
It also names the two calls to Updraft that turn the events on and send the ones missed, for
when asking does not work. Nothing is dispatched again.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from nimbus.agentjobs.dispatches import RUNNING, Dispatches
from nimbus.agentjobs.store import AgentJobStore
from nimbus.agentjobs.sync import STORED

#: Why a job is waited for: Updraft said it is running when last asked, no event of it came, or
#: one did and could not be read. ``just_stored``: it was fetched, and the listing has yet to
#: show it.
STILL_RUNNING = "running"
JUST_STORED = "just_stored"
NO_EVENT = "no_event"
EVENT_REJECTED = "event_rejected"
#: The most waiting jobs named in one answer; the rest are counted.
MAX_WAITING_SHOWN = 100
#: Which are named first.
_URGENCY = (EVENT_REJECTED, NO_EVENT, STILL_RUNNING, JUST_STORED)
#: A dispatch is recorded once Updraft has answered, so a job may finish just before.
REPLAY_SLACK = timedelta(hours=1)
#: The longest window Updraft replays, and how long it keeps a finished job's summary.
REPLAY_MAX = timedelta(days=30)
ADMIN_ROUTE = "/api/v1/admin/tenants/{installation}/job-finished-events"


def ingestion(
    known: Dispatches,
    jobs: Iterable[Mapping[str, Any]],
    store: AgentJobStore,
    *,
    installations: Iterable[str] = (),
    task_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Where the bench's dispatched jobs (or ``task_id``'s) stand here.

    ``known`` is what is on record of its dispatches, ``jobs`` all of its stored jobs (another
    Updraft stack's with the same ids do not count), and ``installations`` the caller's, to
    name in what to do."""
    now = now or datetime.now(UTC)
    jobs = list(jobs)
    stored = {job.get("job_id") for job in known.own(jobs)}
    sent = [
        (task, team, trial, result)
        for task, team, trial, result in known.sent
        if task_id in (None, task)
    ]
    # One read for the whole grid, and none when nothing is waited for.
    late = any(result.get("job_id") not in stored for *_, result in sent)
    rejections = store.rejections() if late else {}
    waiting: list[dict[str, Any]] = []
    for task, team, trial, result in sent:
        job_id = result.get("job_id")
        if job_id in stored:
            continue
        entry = {
            "task_id": task,
            "team": team,
            "trial": trial,
            "job_id": job_id,
            "dispatched_at": result.get("at"),
            "reason": NO_EVENT,
            # What asking Updraft last found: ``at``, ``state`` and ``error``; null when never.
            "last_sync": dict(asked) if (asked := known.syncs.get(str(job_id))) else None,
        }
        state = (asked or {}).get("state")
        rejected = [
            each
            for each in rejections.get(str(job_id), ())
            if known.source is None or each["stack"] in (None, known.source)
        ]
        if state == STORED:
            entry["reason"] = JUST_STORED
        elif rejected:
            last = max(rejected, key=lambda each: each["rejected_at"])
            entry.update(
                reason=EVENT_REJECTED, error=last["error"], rejected_at=last["rejected_at"]
            )
        elif state == RUNNING:
            entry["reason"] = STILL_RUNNING
        waiting.append(entry)
    answer: dict[str, Any] = {
        "dispatched": len(sent),
        "received": len(sent) - len(waiting),
        "waiting": sorted(waiting, key=lambda each: _URGENCY.index(each["reason"]))[
            :MAX_WAITING_SHOWN
        ],
    }
    unverified = len(sent) - len(waiting) if known.source is None else 0
    if known.source is None and (stacks := known.stacks(jobs)):
        answer["unverified"] = unverified
        answer["unverified_stacks"] = stacks
        answer["unverified_note"] = (
            "Jobs on record here have the ids of dispatched ones, and it is not yet confirmed "
            "that they are this bench's and not another Updraft stack's, so they are not graded. "
            "sync_bench and grade_bench ask Updraft. When it cannot say (it keeps a job 30 "
            "days), ask the user which stack this bench was dispatched to, and call "
            f"confirm_bench_source with it. Those that sent such jobs: {', '.join(stacks)}."
        )
    if not waiting:
        return answer
    answer["waiting_total"] = len(waiting)
    # Of any repository, bench or none: whether events reach this stack at all.
    newest, _ = store.page(limit=100)
    last = newest[0] if newest else None
    answer["last_job_received"] = (
        {key: last.get(key) for key in ("id", "finished_at", "received_at")} if last else None
    )
    answer["message"] = _message(waiting, last is not None)
    # Whether what is waited for looks lost, rather than still on its way.
    lost = [each for each in waiting if each["reason"] in (NO_EVENT, EVENT_REJECTED)]
    answer["needs_attention"] = bool(lost) and (
        last is None or any(e["reason"] == EVENT_REJECTED or e["last_sync"] for e in lost)
    )
    if any(entry["reason"] == NO_EVENT for entry in waiting):
        answer["if_finished_in_updraft"] = _remedy(waiting, sorted(installations), now)
    return answer


def _message(waiting: list[dict[str, Any]], any_received: bool) -> str:
    rejected = [entry for entry in waiting if entry["reason"] == EVENT_REJECTED]
    running = [entry for entry in waiting if entry["reason"] == STILL_RUNNING]
    fetched = [entry for entry in waiting if entry["reason"] == JUST_STORED]
    silent = len(waiting) - len(rejected) - len(running) - len(fetched)
    parts = []
    if fetched:
        parts.append(f"{len(fetched)} job(s) were just fetched and show in a moment.")
    if running:
        parts.append(f"{len(running)} dispatched job(s) were still running when last asked about.")
    if silent:
        parts.append(
            f"No Job Finished event of {silent} dispatched job(s) has arrived: they are still "
            "running, or Updraft did not send it. sync_bench asks Updraft and stores the "
            "finished ones."
        )
        errors = sorted(
            {e["last_sync"]["error"] for e in waiting if (e["last_sync"] or {}).get("error")}
        )
        if errors:
            parts.append("Asking last failed with: " + "; ".join(errors[:3]) + ".")
        if not any_received:
            parts.append(
                "No finished job of your Updraft installation is on record here at all, which is "
                "what it looks like when its Job Finished events are off (the default)."
            )
    if rejected:
        parts.append(
            f"The event of {len(rejected)} job(s) arrived and could not be read (see each one's "
            "error): it is in this stack's ingest dead-letter queue. sync_bench asks Updraft for "
            "the same job."
        )
    return " ".join(parts)


def _remedy(
    waiting: list[dict[str, Any]], installations: list[str], now: datetime
) -> dict[str, Any]:
    """What an Updraft platform admin does when Updraft shows the jobs finished."""
    sent = [
        datetime.fromisoformat(entry["dispatched_at"])
        for entry in waiting
        if entry["reason"] == NO_EVENT and entry["dispatched_at"]
    ]
    since = max(min(sent, default=now) - REPLAY_SLACK, now - REPLAY_MAX)
    routes = [
        ADMIN_ROUTE.format(installation=each) for each in installations or ["<installation-id>"]
    ]
    return {
        "who": "an Updraft platform admin",
        "turn_events_on": [{"put": route, "body": {"enabled": True}} for route in routes],
        "send_missed_events": [
            {
                "post": f"{route}/replay",
                "body": {"since": _z(since), "until": _z(now)},
            }
            for route in routes
        ],
        "note": "The replay answers 409 not_opted_in while events are off. It starts no job, "
        "and an event sent twice is stored once.",
    }


def _z(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
