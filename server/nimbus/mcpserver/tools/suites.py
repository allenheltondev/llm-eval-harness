"""Suite tools (area ``suites``): immutable benchmark suite versions (``/suites``).

Read-only. A suite version is the cases a run was launched with, pinned and hashed;
runs launched from the same hash and grading identity compare. Suites live in the
deployed table, so these tools are only offered on a stack that has one.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any

from pydantic import Field

from nimbus.mcpserver.shared import READ, ToolContext, deployed_table
from nimbus.mcpserver.tools._reads import API, RecordId, segment

if TYPE_CHECKING:
    from nimbus.mcpserver.server import ScopedRegistrar

Revision = Annotated[
    int | str | None,
    Field(
        default=None,
        description=(
            "Optional. A revision number from 1, or 'latest'. Without it you get every "
            "revision's summary (no cases)."
        ),
    ),
]


def register(registrar: ScopedRegistrar, ctx: ToolContext) -> None:
    backend = ctx.backend

    async def list_bench_suites() -> Any:
        return await backend.request("GET", f"{API}/suites")

    async def get_bench_suite(suite_id: RecordId, revision: Revision = None) -> Any:
        if revision is None:
            return await backend.request("GET", f"{API}/suites/{segment(suite_id)}")
        return await backend.request(
            "GET", f"{API}/suites/{segment(suite_id)}/revisions/{segment(str(revision))}"
        )

    async def compare_bench_suites(
        run_ids: Annotated[
            list[RecordId],
            Field(min_length=2, max_length=50, description="Two or more stored run ids."),
        ],
    ) -> Any:
        return await backend.request("GET", f"{API}/suites/compare", query={"run": run_ids})

    registrar.register(
        "list_bench_suites",
        list_bench_suites,
        title="List benchmark suites",
        description=(
            "Every benchmark suite's latest version (id, revision, hash, case count; no "
            "cases), most recently revised first. Use get_bench_suite for one suite."
        ),
        annotations=READ,
        requires=deployed_table,
    )
    registrar.register(
        "get_bench_suite",
        get_bench_suite,
        title="Get a benchmark suite",
        description=(
            "Without revision: every revision of a suite, oldest first, without cases. With "
            "a revision (or 'latest'): that version whole, cases included, which is also "
            "its export document."
        ),
        annotations=READ,
        requires=deployed_table,
    )
    registrar.register(
        "compare_bench_suites",
        compare_bench_suites,
        title="Check runs compare",
        description=(
            "Whether stored benchmark runs can be compared: the same suite hash and grading "
            "identity. Use before comparing results across runs or model releases."
        ),
        annotations=READ,
        requires=deployed_table,
    )
