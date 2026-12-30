"""Pydantic response models for the run/evaluation history read API.

Also hosts the evaluation response models (``EvaluationDetail``) since the
read-only ``/evaluations`` endpoints live in ``nimbus/routers/runs.py``
alongside the run endpoints, and this is the one schemas module this work
item is allowed to create.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import (
    AliasPath,
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    computed_field,
    model_serializer,
)

from nimbus.evals import tags as tagging


class Page[T](BaseModel):
    """A cursor-paginated page: {"items": [...], "next_cursor": str | None}."""

    items: list[T]
    next_cursor: str | None = None


class RunSummary(BaseModel):
    """Lightweight run listing row -- no large text blobs."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    ts: datetime
    model_id: str
    status: str
    metrics: dict[str, Any] | None = None
    #: The suite case the run is of, so that two attempts at one case can be found in the
    #: listing. Left out of a run outside a suite, whose row is what it was before cases
    #: were recorded.
    case_id: str | None = Field(default=None, validation_alias=AliasPath("config", "case_id"))

    # No return annotation: it would stand in for the row's own schema in the API's docs.
    @model_serializer(mode="wrap")
    def _omit_no_case(self, handler: SerializerFunctionWrapHandler):
        data = handler(self)
        if self.case_id is None:
            data.pop("case_id", None)
        return data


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
