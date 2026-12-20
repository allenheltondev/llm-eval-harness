"""The evaluation progress event union -- the wire format of
``GET /api/v1/evaluations/{id}/events``.

Same shape and spirit as :mod:`nimbus.engine.events`: field names *are* the
public NDJSON contract, and every event serializes to exactly one line. Unlike
the run stream these events are also **retained** in the job's event log, so a
subscriber that connects late (or after the job has finished) replays the exact
same lines a live subscriber saw.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

EvalStatus = Literal["completed", "error", "cancelled"]


class _Event(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    def as_log_entry(self) -> dict[str, Any]:
        """The plain-dict form appended to a job's event log."""
        return self.model_dump(by_alias=True)


class EvalStartEvent(_Event):
    type: Literal["eval_start"] = "eval_start"
    evaluation_id: str
    kind: str
    n: int
    #: The evaluation's tags. Omitted from the wire form when there are none, so
    #: an untagged evaluation's stream is what it was before tags existed.
    tags: list[str] = Field(default_factory=list)

    def as_log_entry(self) -> dict[str, Any]:
        entry = super().as_log_entry()
        if not entry.get("tags"):
            entry.pop("tags", None)
        return entry


class _RunEvent(_Event):
    """A per-run event. ``case_id`` names the suite case the run belongs to.

    Omitted from the wire form entirely -- not sent as ``null`` -- when there is
    no case, so a determinism or grade evaluation's events are byte-for-byte
    what they were before suites existed.
    """

    case_id: str | None = None

    def as_log_entry(self) -> dict[str, Any]:
        entry = super().as_log_entry()
        if entry.get("case_id") is None:
            entry.pop("case_id", None)
        return entry


class RunStartedEvent(_RunEvent):
    type: Literal["run_started"] = "run_started"
    index: int


class RunSummary(BaseModel):
    output_chars: int = 0
    tool_calls: int = 0
    duration_ms: int = 0


class RunCompletedEvent(_RunEvent):
    type: Literal["run_completed"] = "run_completed"
    index: int
    run_id: str
    status: str
    summary: RunSummary = Field(default_factory=RunSummary)


class RunFailedEvent(_RunEvent):
    type: Literal["run_failed"] = "run_failed"
    index: int
    error: Any = None


class GradingStartedEvent(_Event):
    type: Literal["grading_started"] = "grading_started"


class GradingCompletedEvent(_Event):
    type: Literal["grading_completed"] = "grading_completed"
    result: dict[str, Any]


class EvalCompleteEvent(_Event):
    type: Literal["eval_complete"] = "eval_complete"
    status: EvalStatus
    result: dict[str, Any] | None = None


EvalEvent = (
    EvalStartEvent
    | RunStartedEvent
    | RunCompletedEvent
    | RunFailedEvent
    | GradingStartedEvent
    | GradingCompletedEvent
    | EvalCompleteEvent
)
