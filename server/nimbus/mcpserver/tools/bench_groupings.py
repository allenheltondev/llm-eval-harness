"""Tools that read several benchmarks as one (area ``bench``): the groupings and the
comparison of every arm over them (``/bench-groupings``, ``/bench-arm-comparison``)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import Field

from nimbus.agentjobs.attributions import MAX_RECLASSIFIED, CellRef, GivenState
from nimbus.agentjobs.groupings import ArmGroup, Excluded, Supersedes, TaskTags
from nimbus.mcpserver.shared import READ, WRITE, ToolContext, ToolError, deployed_table
from nimbus.mcpserver.tools._reads import API, RecordId, Stack

if TYPE_CHECKING:
    from nimbus.mcpserver.server import ScopedRegistrar


def register(registrar: ScopedRegistrar, ctx: ToolContext) -> None:
    backend = ctx.backend

    async def compare_bench_arms(
        suite: Annotated[
            RecordId | None,
            Field(default=None, description="A canonical set's id (list_bench_groupings)."),
        ] = None,
        benchmark_ids: Annotated[
            list[RecordId] | None,
            Field(
                default=None,
                min_length=1,
                max_length=50,
                description="In place of suite: the benchmarks to read together.",
            ),
        ] = None,
        stack: Stack = None,
        include_cells: Annotated[
            bool, Field(default=False, description="Also list every counted cell. Long.")
        ] = False,
    ) -> Any:
        if (suite is None) == (benchmark_ids is None):
            raise ToolError("Give suite or benchmark_ids, and not both.")
        return await backend.request(
            "GET",
            f"{API}/bench-arm-comparison",
            query={
                "set": suite,
                "benchmark": benchmark_ids,
                "stack": stack,
                "include_cells": include_cells,
            },
        )

    registrar.register(
        "compare_bench_arms",
        compare_bench_arms,
        title="Compare arms across benchmarks",
        description=(
            "Every arm and model family over several benchmarks as one result: the mean "
            "hidden-test score of what was submitted (submitted_mean), the same with every cell "
            "that submitted nothing as 0 (reliability_adjusted), full passes, every cell's state "
            "with why it did not run, cost coverage, duration and merge wins; slices by tier, "
            "repo and issue type; and issue-by-issue differences with bootstrap 95% intervals. "
            "A cell whose submission has a grade that counts is submitted whatever its job's "
            "outcome (attribution.by_grade lists those; attribution.manual those a person "
            "reclassified). A task in several benchmarks counts once (duplicates says which gave "
            "way). An arm "
            "with ranking_eligible false (its jobs did not all report a model and effort, or "
            "some are ungraded) must not be called better or worse. Report n, cost coverage "
            "and the cells that did not run beside any mean, and read warnings."
        ),
        annotations=READ,
        requires=deployed_table,
    )

    async def list_bench_groupings() -> Any:
        return await backend.request("GET", f"{API}/bench-groupings")

    registrar.register(
        "list_bench_groupings",
        list_bench_groupings,
        title="List benchmark groupings",
        description=(
            "What compare_bench_arms groups by: the canonical sets of benchmarks, the arms "
            "(their teams, model family and paired tier) and each tagged task's repo, tier and "
            "issue type, with where each value came from and its history. Also the cells somebody "
            "reclassified, with who, when and why."
        ),
        annotations=READ,
        requires=deployed_table,
    )

    async def save_bench_set(
        set_id: RecordId,
        benchmark_ids: Annotated[
            list[RecordId], Field(min_length=1, max_length=50, description="Those that count.")
        ],
        label: str | None = None,
        description: str | None = None,
        supersedes: Annotated[
            list[Supersedes] | None,
            Field(
                default=None,
                description="Which benchmark replaces another for the tasks both have (or for "
                "task_ids). Both must be in benchmark_ids.",
            ),
        ] = None,
        excluded: Annotated[
            list[Excluded] | None,
            Field(default=None, description="Benchmarks left out, each with why: a pilot."),
        ] = None,
    ) -> Any:
        return await backend.request(
            "PUT",
            f"{API}/bench-groupings/set",
            json={
                "set_id": set_id,
                "label": label,
                "description": description,
                "benchmark_ids": benchmark_ids,
                "supersedes": [entry.model_dump() for entry in supersedes or []],
                "excluded": [entry.model_dump() for entry in excluded or []],
            },
        )

    registrar.register(
        "save_bench_set",
        save_bench_set,
        title="Save a canonical set",
        description=(
            "Name the benchmarks that are one result, replacing the whole set with that id. "
            "Changes no benchmark. not_stored in the answer names ids that are no bench built "
            "in the app: check their spelling."
        ),
        annotations=WRITE,
        requires=deployed_table,
    )

    async def save_bench_arms(
        arms: Annotated[list[ArmGroup], Field(min_length=1, max_length=50)],
    ) -> Any:
        return await backend.request(
            "PUT",
            f"{API}/bench-groupings/arms",
            json={"arms": [arm.model_dump() for arm in arms]},
        )

    registrar.register(
        "save_bench_arms",
        save_bench_arms,
        title="Save arm groups",
        description=(
            "Say which Updraft teams are one arm, its model family and the tier it was paired "
            "in (none for an arm that ran in every tier). Each replaces the arm with its id; "
            "the rest stay. The Mistral, Claude and Kiro+Ergo arms exist already, and a team "
            "named after its model is found without this."
        ),
        annotations=WRITE,
        requires=deployed_table,
    )

    async def tag_bench_tasks(
        tasks: Annotated[list[TaskTags], Field(min_length=1, max_length=500)],
        source: Annotated[
            Literal["manual", "backfill"],
            Field(
                default="manual",
                description="backfill for a bulk classification: it never replaces a manual "
                "correction, and the answer's kept_manual lists those it left.",
            ),
        ] = "manual",
    ) -> Any:
        return await backend.request(
            "POST",
            f"{API}/bench-groupings/tasks",
            json={"source": source, "tasks": [task.model_dump() for task in tasks]},
        )

    registrar.register(
        "tag_bench_tasks",
        tag_bench_tasks,
        title="Tag benchmark tasks",
        description=(
            "Set or correct tasks' repo, tier (easy, medium, hard) and issue_type (ui; "
            "algorithm: algorithm or data logic; backend: backend, API or persistence; "
            "integration: integration, E2E or full-stack). Only the fields given change; clear "
            "leaves one untagged, whatever the benchmark would have it inferred as. Use a "
            "classification the user gave you, never one "
            "guessed from titles. Changes no benchmark, grade or merge decision."
        ),
        annotations=WRITE,
        requires=deployed_table,
    )

    async def reclassify_bench_cell(
        cells: Annotated[
            list[CellRef],
            Field(
                min_length=1,
                max_length=MAX_RECLASSIFIED,
                description="Each by benchmark_id, task_id, team (the Updraft team, not the "
                "arm) and trial, as compare_bench_arms with include_cells gives them.",
            ),
        ],
        state: Annotated[
            GivenState,
            Field(description="What the cell was. reported withdraws an earlier change."),
        ],
        reason: Annotated[
            str, Field(min_length=1, max_length=2000, description="Why. Kept on record.")
        ],
    ) -> Any:
        return await backend.request(
            "POST",
            f"{API}/bench-groupings/cells",
            json={
                "cells": [cell.model_dump() for cell in cells],
                "state": state,
                "reason": reason,
            },
        )

    registrar.register(
        "reclassify_bench_cell",
        reclassify_bench_cell,
        title="Reclassify benchmark cells",
        description=(
            "Correct what compare_bench_arms counts a cell as when its job's outcome is wrong "
            "about its agent. Rarely needed: a graded submission already counts. Only when the "
            "user asked for it, with their reason. submitted is refused for a cell with no "
            "grade that counts. Keeps who, when, why and every earlier change, applies only "
            "while the cell has the same job, and all the cells change or none. Changes no "
            "job, grade, dispatch or merge decision, and not the benchmark's own report."
        ),
        annotations=WRITE,
        requires=deployed_table,
    )
