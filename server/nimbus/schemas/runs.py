"""Pydantic response models for the run/evaluation history read API.

Also hosts the evaluation response models (``EvaluationDetail``) since the
read-only ``/evaluations`` endpoints live in ``nimbus/routers/runs.py``
alongside the run endpoints, and this is the one schemas module this work
item is allowed to create.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field

from nimbus.evals import tags as tagging


class Page[T](BaseModel):
    """A cursor-paginated page: {"items": [...], "next_cursor": str | None}."""

    items: list[T]
    next_cursor: str | None = None


class OptimizeExportRequest(BaseModel):
    """``POST /evaluations/optimize-export``: the cases to keep of one evaluation's suite (#120)."""

    model_config = ConfigDict(extra="forbid")

    #: The evaluation whose stored suite is the source (the latest one of the suite).
    evaluation_id: str = Field(min_length=1, max_length=200)
    #: The case ids to keep; the smoke suite keeps the suite's own order.
    selected_ids: list[str] = Field(default_factory=list, max_length=100)
    #: Tags the smoke suite must keep covering; recorded in the report.
    required_tags: list[str] = Field(default_factory=list, max_length=50)


class OptimizeRecheckRequest(BaseModel):
    """``POST /evaluations/optimize-recheck``: a saved report, checked against the suite (#120)."""

    model_config = ConfigDict(extra="forbid")

    #: The source suite as it is now: the latest evaluation of it.
    evaluation_id: str = Field(min_length=1, max_length=200)
    #: The report as it was downloaded; checked for shape by the recheck itself.
    report: Any
    #: Tags to check in place of the report's own.
    required_tags: list[str] | None = Field(default=None, max_length=50)
    #: With both arms: comparisons from the history since ``since`` (default: the report's
    #: ``created_at``) are checked for regressions no selected case catches.
    reference_arm: str | None = Field(default=None, max_length=200)
    candidate_arm: str | None = Field(default=None, max_length=200)
    since: str | None = None
    until: str | None = None


class RunSummary(BaseModel):
    """Lightweight run listing row -- no large text blobs."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    ts: datetime
    model_id: str
    status: str
    metrics: dict[str, Any] | None = None


class RunDetail(BaseModel):
    """The full run record, including prompts, output, and evaluation artifacts."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    ts: datetime
    model_id: str
    system_prompt: str
    user_prompt: str
    config: dict[str, Any]
    output: str | None = None
    tool_transcript: Any | None = None
    metrics: dict[str, Any] | None = None
    guardrail_trace: Any | None = None
    status: str
    error: Any | None = None


class EvaluationDetail(BaseModel):
    """The full evaluation record (used for both list rows and detail fetches)."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    ts: datetime
    kind: str
    status: str
    config: dict[str, Any]
    run_ids: list[str]
    result: Any | None = None
    progress: Any | None = None
    error: Any | None = None
    #: Which lane ran this evaluation. SQLite is the local lane's store and
    #: carries no such column, so a local row takes the default; cloud rows
    #: set it explicitly. See ``docs/cloud-evals.md``.
    execution: Literal["local", "cloud"] = "local"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def source(self) -> str | None:
        """Where the evaluation was started (``cli``/``ui``/``api``), from its config.

        Read from the stored config rather than kept as a column, so both lanes
        and both history backends carry it with no schema change. ``None`` for
        evaluations recorded before the field existed.
        """
        value = self.config.get("source")
        return value if isinstance(value, str) else None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def tags(self) -> list[str]:
        """The evaluation's tags (the request's, then its suite's), from its config.

        Kept in the stored config, like ``source``; ``[]`` for evaluations
        recorded before tags existed. See :mod:`nimbus.evals.tags`.
        """
        return tagging.stored(self.config)
