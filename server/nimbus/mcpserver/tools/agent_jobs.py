"""Agent job tools (area ``bench``): the finished Updraft jobs this stack stored.

Read-only: ``/agent-jobs`` (newest first), ``/agent-jobs/compare`` (models compared over a
window of production work) and ``/agent-jobs/{stack}#{jobId}`` (one job). This is where
an assistant that also has Updraft's own MCP server joins the two: a job Updraft ran is
found here by the same ``stack`` and ``jobId``, with what Nimbus recorded about it, and a
routing change made through Updraft is measured here by comparing the windows before and
after it. Jobs live in the deployed table, so these tools are only offered where it is.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import Field

from nimbus.mcpserver.shared import READ, ToolContext, deployed_table
from nimbus.mcpserver.tools._reads import API, RecordId, Since, Stack, Until, segment

if TYPE_CHECKING:
    from nimbus.mcpserver.server import ScopedRegistrar

#: The route's page size limits (``GET /agent-jobs``).
MAX_PAGE = 100
DEFAULT_PAGE = 25


def job_path(stack: str, job_id: str) -> str:
    """The route of one job: its ``{stack}#{jobId}`` id as one segment (``#`` as ``%23``)."""
    return f"{API}/agent-jobs/{segment(f'{stack}#{job_id}')}"


def register(registrar: ScopedRegistrar, ctx: ToolContext) -> None:
    backend = ctx.backend

    async def get_agent_job(
        stack: Annotated[
            RecordId, Field(description="The Updraft stack the job ran on, as Updraft names it.")
        ],
        job_id: Annotated[RecordId, Field(description="Updraft's jobId for the job.")],
    ) -> Any:
        return await backend.request("GET", job_path(stack, job_id))

    async def list_agent_jobs(
        limit: Annotated[
            int,
            Field(ge=1, le=MAX_PAGE, description=f"Jobs per page ({DEFAULT_PAGE})."),
        ] = DEFAULT_PAGE,
        cursor: Annotated[
            str | None,
            Field(default=None, description="Optional. A previous page's next_cursor."),
        ] = None,
    ) -> Any:
        return await backend.request(
            "GET", f"{API}/agent-jobs", query={"limit": limit, "cursor": cursor}
        )

    async def compare_agent_jobs(
        since: Since = None,
        until: Until = None,
        group_by: Annotated[
            Literal["model", "model_effort", "agent", "adapter"],
            Field(description="What the jobs are grouped and compared by (model)."),
        ] = "model",
        kind: Annotated[
            Literal["implement", "revision", "review", "all"],
            Field(description="Job kind to compare (implement), or 'all' to mix kinds."),
        ] = "implement",
        repository: Annotated[
            str | None, Field(default=None, description="Optional. Only jobs on this repo.")
        ] = None,
        stack: Stack = None,
        include_routed: Annotated[
            bool,
            Field(
                description="Include jobs whose model a difficulty tier chose. Off by "
                "default: the tier picked the model because of the issue, which biases "
                "the comparison."
            ),
        ] = False,
        include_benchmarks: Annotated[
            bool, Field(description="Include jobs a benchmark dispatched (off: production only).")
        ] = False,
    ) -> Any:
        return await backend.request(
            "GET",
            f"{API}/agent-jobs/compare",
            query={
                "since": since,
                "until": until,
                "group_by": group_by,
                "kind": kind,
                "repository": repository,
                "stack": stack,
                "include_routed": include_routed,
                "include_benchmarks": include_benchmarks,
            },
        )

    registrar.register(
        "get_agent_job",
        get_agent_job,
        title="Get an agent job",
        description=(
            "One finished Updraft job as Nimbus stored it: model and effort, difficulty tier "
            "and how its route was chosen, cost, duration, outcome, review, CI, merge, tags. Give "
            "Updraft's stack and jobId; a listed job's id is '{stack}#{jobId}'."
        ),
        annotations=READ,
        requires=deployed_table,
    )
    registrar.register(
        "list_agent_jobs",
        list_agent_jobs,
        title="List agent jobs",
        description=(
            "Finished Updraft jobs, newest first, production and benchmark alike; pages "
            "with next_cursor. Use get_agent_job for one, compare_agent_jobs for a window."
        ),
        annotations=READ,
        requires=deployed_table,
    )
    registrar.register(
        "compare_agent_jobs",
        compare_agent_jobs,
        title="Compare agent jobs",
        description=(
            "Production jobs finished in a window (default the last 30 days) compared by "
            "model (or effort, agent, adapter): success with intervals, cost, latency, "
            "merges. To measure a routing change made in Updraft, compare the window before "
            "it with the window after it."
        ),
        annotations=READ,
        requires=deployed_table,
    )
