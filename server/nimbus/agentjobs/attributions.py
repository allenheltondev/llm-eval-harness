"""A person's word on what one benchmark cell was, over what its job's outcome says.

A job's outcome is about everything the job did, its review included, so it can be wrong
about its agent. The comparison (:mod:`nimbus.agentjobs.arm_compare`) already counts a cell
whose submission has a grade that counts. For what it still gets wrong, a cell is
reclassified, with a reason.

One record per cell is kept with the groupings (``sk CELL#...``): the state given, why, by
whom and when. It is held to the job it was made about, so a retry of the cell leaves it
behind. ``reported`` withdraws it. Each change is also an entry of its own (``sk CHANGE#...``),
written in the same transaction and never changed or dropped after.

``submitted`` is only for a cell with a grade that counts. Nothing here makes or changes a
grade, a job, a dispatch or a merge decision, and the benchmark's own report keeps saying
what the job reported.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from nimbus.agentjobs.grades import TASK_ID
from nimbus.agentjobs.merges import BenchmarkId

#: The states a cell may be given; ``reported`` is none, going back to what its job says.
GivenState = Literal["submitted", "failed", "not_run", "not_attributable", "unresolved", "reported"]
REPORTED = "reported"
#: A change writes a record and an entry for each cell, in one transaction of at most 100.
MAX_RECLASSIFIED = 50

CellKey = tuple[str, str, str, int]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class CellRef(_Model):
    """One cell of one benchmark's grid."""

    benchmark_id: BenchmarkId
    task_id: Annotated[str, Field(pattern=TASK_ID)]
    team: Annotated[str, Field(min_length=1, max_length=128)]
    trial: Annotated[int, Field(ge=1)]

    @property
    def key(self) -> CellKey:
        return (self.benchmark_id, self.task_id, self.team, self.trial)


class Reclassification(_Model):
    cells: list[CellRef] = Field(min_length=1, max_length=MAX_RECLASSIFIED)
    state: GivenState
    reason: str = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    def check(self) -> Self:
        if len({cell.key for cell in self.cells}) != len(self.cells):
            raise ValueError("Each cell may appear once")
        return self


def cell_key(cell: Mapping[str, Any]) -> CellKey:
    return (cell["benchmark_id"], cell["task_id"], cell["team"], cell["trial"])


def refusal(cell: Mapping[str, Any], state: str) -> str | None:
    """Why ``cell`` cannot be given ``state``, or ``None`` when it can."""
    if state == REPORTED:
        return None
    if cell["reported_state"] == "pending":
        return "it is still pending"
    if state == "submitted" and cell["verdict"] is None:
        return "it has no hidden-test grade that counts, so it cannot count as submitted"
    return None


def reclassified(
    cell: Mapping[str, Any],
    before: Mapping[str, Any] | None,
    *,
    state: str,
    reason: str,
    by: str | None,
    at: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The cell's record with this change made, and the change's entry. ``cell`` is as its job
    reports it; what it changes from is that with ``before``, the record now stored, applied."""
    current = dict(cell)
    apply(current, before)
    of = {field: cell[field] for field in ("benchmark_id", "task_id", "team", "trial", "job")}
    said = {"reason": reason, "by": by, "at": at}
    return {**of, "state": state, **said}, {**of, "from": current["state"], "to": state, **said}


def apply(cell: dict[str, Any], record: Mapping[str, Any] | None) -> str | None:
    """Give ``cell`` the state on record for it. Answers why a record on it was not applied."""
    if record is None or record["state"] == REPORTED:
        return None
    if record["job"] != cell["job"]:
        return "the cell has another job now"
    if why := refusal(cell, record["state"]):
        return why
    cell.update(
        state=record["state"],
        reason=None if record["state"] == "submitted" else "reclassified",
        attribution="manual",
    )
    return None
