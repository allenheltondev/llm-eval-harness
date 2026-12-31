"""Suite tools (area ``suites``): immutable benchmark suite versions (``/suites``).

A suite version is a hashed set of benchmark tasks (issues). The read tools list and show
versions, the benchmarks launched from one, and whether benchmarks compare (decided after
they ran, from what each job reports it ran); ``save_bench_suite`` (the one write) saves a
new version, never changing one. Launching a benchmark of a version is a bench tool
(``launch_bench_suite``), since it builds a bench. Suites live in the deployed table, so
these tools are only offered on a stack that has one.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import Field

from nimbus.mcpserver.shared import READ, WRITE, ToolContext, ToolError, deployed_table
from nimbus.mcpserver.tools._reads import API, RecordId, segment

if TYPE_CHECKING:
    from nimbus.mcpserver.server import ScopedRegistrar

Revision = Annotated[
    int | str | None,
    Field(
        default=None,
        description=(
            "Optional. A revision number from 1, or 'latest'. Without it you get every "
            "revision's summary (no tasks)."
        ),
    ),
]

#: A suite id, as the suite routes take it (``nimbus.agentjobs.suites.suite_id_ok``).
SuiteId = Annotated[
    str,
    Field(
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$",
        description="The suite's id: letters, digits, '_', '.' or '-'.",
    ),
]
#: A version's revision, as a listing gave it.
RequiredRevision = Annotated[
    int | Literal["latest"],
    Field(description="A revision number from 1, or 'latest'."),
]


def save_body(
    suite_id: str,
    *,
    bench: str | None,
    from_suite_id: str | None,
    from_revision: int | str | None,
    document: dict[str, Any] | None,
    description: str | None,
    difficulty: dict[str, str] | None,
    tags: dict[str, list[str]] | None,
    drop: list[str] | None,
) -> dict[str, Any]:
    """The ``POST /suites`` body for one save: exactly one source, and the changes."""
    if from_revision is not None and from_suite_id is None:
        raise ToolError("from_revision needs from_suite_id.")
    sources = {
        "bench": bench,
        "from": (
            {
                "suite_id": from_suite_id,
                "revision": "latest" if from_revision is None else from_revision,
            }
            if from_suite_id is not None
            else None
        ),
        "document": document,
    }
    given = [name for name, value in sources.items() if value is not None]
    if len(given) != 1:
        raise ToolError(
            "Give exactly one source: bench (a stored benchmark's tasks), from_suite_id (a new "
            "revision or a clone of a version), or document (an exported version)."
        )
    body: dict[str, Any] = {"suite_id": suite_id, given[0]: sources[given[0]]}
    changes = {"description": description, "difficulty": difficulty, "tags": tags, "drop": drop}
    body.update({key: value for key, value in changes.items() if value})
    return body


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

    async def compare_benchmarks(
        benchmark_ids: Annotated[
            list[RecordId],
            Field(min_length=2, max_length=50, description="Two or more benchmark ids."),
        ],
    ) -> Any:
        return await backend.request(
            "GET", f"{API}/agent-jobs/benchmark-comparison", query={"benchmark": benchmark_ids}
        )

    async def list_suite_runs(suite_id: SuiteId, revision: RequiredRevision) -> Any:
        return await backend.request(
            "GET",
            f"{API}/suites/{segment(suite_id)}/revisions/{segment(str(revision))}/runs",
        )

    async def save_bench_suite(
        suite_id: SuiteId,
        bench: Annotated[
            RecordId | None,
            Field(default=None, description="Source: a stored bench's benchmark id; its tasks."),
        ] = None,
        from_suite_id: Annotated[
            str | None,
            Field(
                default=None,
                description="Source: a suite version to start from. The same suite id "
                "makes its next revision; another makes a clone.",
            ),
        ] = None,
        from_revision: Annotated[
            int | Literal["latest"] | None,
            Field(default=None, description="With from_suite_id: its revision ('latest')."),
        ] = None,
        document: Annotated[
            dict[str, Any] | None,
            Field(
                default=None,
                description="Source: an exported version (get_bench_suite with a revision "
                "gives one). A document whose hash no longer matches is refused.",
            ),
        ] = None,
        description: Annotated[
            str | None, Field(default=None, max_length=500, description="Optional. Why.")
        ] = None,
        difficulty: Annotated[
            dict[str, Literal["easy", "medium", "hard"]] | None,
            Field(default=None, description="Optional. Task id to its difficulty."),
        ] = None,
        tags: Annotated[
            dict[str, list[str]] | None,
            Field(default=None, description="Optional. Task id to its tags (replaced)."),
        ] = None,
        drop: Annotated[
            list[str] | None, Field(default=None, description="Optional. Task ids to leave out.")
        ] = None,
    ) -> Any:
        body = save_body(
            suite_id,
            bench=bench,
            from_suite_id=from_suite_id,
            from_revision=from_revision,
            document=document,
            description=description,
            difficulty=difficulty,
            tags=tags,
            drop=drop,
        )
        return await backend.request("POST", f"{API}/suites", json=body)

    registrar.register(
        "list_bench_suites",
        list_bench_suites,
        title="List benchmark suites",
        description=(
            "Every benchmark suite's latest version (id, revision, hash, task count; no "
            "tasks), most recently revised first. Use get_bench_suite for one suite. Finished "
            "benchmarks grouped to be read together are canonical sets: list_bench_groupings."
        ),
        annotations=READ,
        requires=deployed_table,
    )
    registrar.register(
        "get_bench_suite",
        get_bench_suite,
        title="Get a benchmark suite",
        description=(
            "Without revision: every revision of a suite, oldest first, without tasks. With "
            "a revision (or 'latest'): that version whole, tasks included, which is also "
            "its export document."
        ),
        annotations=READ,
        requires=deployed_table,
    )
    registrar.register(
        "compare_benchmarks",
        compare_benchmarks,
        title="Check benchmarks compare",
        description=(
            "Whether benchmarks can be compared, decided from what their jobs ran: the same "
            "tasks, each on the same base commit and issue text in every benchmark, and one "
            "reviewer for all of them. Gives the reasons when not. Use before comparing "
            "results across benchmarks or model releases. Includes merges.issues and "
            "merges.wins_by_arm, counting each task once."
        ),
        annotations=READ,
        requires=deployed_table,
    )
    registrar.register(
        "list_suite_runs",
        list_suite_runs,
        title="List a suite version's benchmarks",
        description=(
            "The benchmarks launched from a suite version's tasks (under any suite id). Gives "
            "the benchmark ids compare_benchmarks and get_bench_report take."
        ),
        annotations=READ,
        requires=deployed_table,
    )
    registrar.register(
        "save_bench_suite",
        save_bench_suite,
        title="Save a suite version",
        description=(
            "Save a new version of a benchmark suite from exactly one source: a stored "
            "bench's tasks, an earlier version (its next revision, or a clone under another "
            "id), or an exported document; difficulty, tags and drop change tasks on the "
            "way. Versions are never changed: content identical to the latest revision "
            "returns it with created false. Dispatches nothing and spends nothing; "
            "launch_bench_suite runs a version."
        ),
        annotations=WRITE,
        requires=deployed_table,
    )
