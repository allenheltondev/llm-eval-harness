"""Suite tools (area ``suites``): immutable benchmark suite versions (``/suites``).

A suite version is the cases a run was launched with, pinned and hashed; runs launched
from the same hash and grading identity compare. The read tools list and show versions,
the runs launched from one, and whether runs compare; ``save_bench_suite`` (the one
write) saves a new version, never changing one. Launching a run of a version is a bench
tool (``launch_bench_suite``), since it builds a bench. Suites live in the deployed
table, so these tools are only offered on a stack that has one.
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
            "revision's summary (no cases)."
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
            "Give exactly one source: bench (a stored run's cases), from_suite_id (a new "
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

    async def compare_bench_suites(
        run_ids: Annotated[
            list[RecordId],
            Field(min_length=2, max_length=50, description="Two or more stored run ids."),
        ],
    ) -> Any:
        return await backend.request("GET", f"{API}/suites/compare", query={"run": run_ids})

    async def list_suite_runs(suite_id: SuiteId, revision: RequiredRevision) -> Any:
        return await backend.request(
            "GET",
            f"{API}/suites/{segment(suite_id)}/revisions/{segment(str(revision))}/runs",
        )

    async def save_bench_suite(
        suite_id: SuiteId,
        bench: Annotated[
            RecordId | None,
            Field(default=None, description="Source: a stored bench's run id; its cases."),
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
            Field(default=None, description="Optional. Case id to its difficulty."),
        ] = None,
        tags: Annotated[
            dict[str, list[str]] | None,
            Field(default=None, description="Optional. Case id to its tags (replaced)."),
        ] = None,
        drop: Annotated[
            list[str] | None, Field(default=None, description="Optional. Case ids to leave out.")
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
    registrar.register(
        "list_suite_runs",
        list_suite_runs,
        title="List a suite version's runs",
        description=(
            "The runs launched from a suite version's cases (under any suite id), each with "
            "its grading identity: runs with the same one compare. Gives the run ids "
            "compare_bench_suites and get_bench_report take."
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
            "bench's cases, an earlier version (its next revision, or a clone under another "
            "id), or an exported document; difficulty, tags and drop change cases on the "
            "way. Versions are never changed: content identical to the latest revision "
            "returns it with created false. Dispatches nothing and spends nothing; "
            "launch_bench_suite runs a version."
        ),
        annotations=WRITE,
        requires=deployed_table,
    )
