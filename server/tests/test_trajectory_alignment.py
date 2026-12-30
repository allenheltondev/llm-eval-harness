"""Aligned timelines: what pairs, what stays alone, and what may be claimed (#125)."""

from __future__ import annotations

import random
from collections.abc import AsyncIterator
from copy import deepcopy
from datetime import date
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.agentjobs.schemas import JobFinished
from nimbus.agentjobs.store import AgentJobStore
from nimbus.agentjobs.trajectory import normalize_native_run, normalize_updraft_job
from nimbus.agentjobs.trajectory_alignment import MAX_EVENTS, align_timelines
from nimbus.agentjobs.trajectory_trace import example_trace, validate_trace
from nimbus.config import Settings
from nimbus.errors import register_exception_handlers
from nimbus.routers import agent_jobs
from nimbus.store import db
from nimbus.store.repo import get_history_repo
from tests.fake_table import FakeTable

NOW = "2026-12-01T00:00:00Z"


def event(event_id: str, kind: str, target: str | None = None, **extra: Any) -> dict[str, Any]:
    recorded = {"id": event_id, "type": kind, "status": "success", **extra}
    return recorded if target is None else {**recorded, "target": target}


def call(name: str, arguments: Any = None, **extra: Any) -> dict[str, Any]:
    """A native run's recorded tool call, as #122 normalizes it."""
    return {"kind": "tool_call", "name": name, "input": arguments, "error": None, **extra}


def steps(*kinds: str, level: str = "step_summary", **extra: Any) -> dict[str, Any]:
    """An attempt that left only a summary."""
    return {"evidence_level": level, "steps": [{"kind": kind} for kind in kinds], **extra}


def shape(result: dict[str, Any]) -> list[tuple[str | None, str | None]]:
    """Each row as the ids on its two sides."""
    return [
        tuple(row[side] and row[side]["id"] for side in ("left", "right"))  # type: ignore[misc]
        for row in result["rows"]
    ]


def matches(left: Any, right: Any) -> bool:
    return align_timelines([left], [right])["rows"][0]["match"] == "matched"


# --------------------------------------------------------------------------- #
# What pairs
# --------------------------------------------------------------------------- #


def test_an_inserted_step_stays_and_is_the_first_divergence() -> None:
    left = [event("l1", "read", "a.py"), event("l2", "edit", "a.py"), event("l3", "test", "t.py")]
    right = [
        event("r1", "read", "a.py"),
        event("r2", "read", "b.py"),
        event("r3", "edit", "a.py"),
        event("r4", "test", "t.py"),
    ]
    result = align_timelines(left, right)
    assert shape(result) == [("l1", "r1"), (None, "r2"), ("l2", "r3"), ("l3", "r4")]
    assert [row["match"] for row in result["rows"]] == [
        "matched",
        "right_only",
        "matched",
        "matched",
    ]
    assert result["rows"][1]["key"] == ["read", "b.py"]
    assert result["rows"][1]["explanation"] == "Only on the right: the left has no such action."
    assert result["first_divergence_index"] == result["jumps"]["first_divergence"] == 1
    assert result["lanes"] == {
        "left": {"total": 3, "matched": 3},
        "right": {"total": 4, "matched": 3},
    }
    assert "first divergence is at row 2 of 4" in result["explanation"]
    assert result["summary_only"] is False


def test_the_same_timeline_twice_has_no_divergence() -> None:
    trace = validate_trace(example_trace())["trace"]["events"]
    result = align_timelines(trace, trace)
    assert [row["left"] for row in result["rows"]] == trace == [r["right"] for r in result["rows"]]
    assert not any(row["ambiguous"] for row in result["rows"])
    assert "ambig" not in " ".join(row["explanation"] for row in result["rows"]).lower()
    assert result["first_divergence_index"] is None
    assert result["jumps"] == {"first_divergence": None, "failures": [], "retries": []}
    assert result["explanation"] == (
        "Events are paired by action type and target, and each side keeps its recorded order. "
        "Every event shown is matched."
    )
    assert {row["explanation"] for row in result["rows"]} == {
        "The same action on the same target, once on each side."
    }
    (untargeted,) = align_timelines([event("l1", "plan")], [event("r1", "plan")])["rows"]
    assert untargeted["explanation"].endswith("Neither recorded a target.")


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ({"type": "read", "path": "./src/a.py"}, {"action": "Read", "target": "src//a.py"}),
        ({"type": "read_file", "path": "src\\a.py"}, {"kind": "ReadFile", "path": "src/x/../a.py"}),
        (
            {"type": "edit", "path": "docs/My File.md"},
            {"type": "write", "target": "./docs/My File.md"},
        ),
        (
            {"type": "bash", "target": "npm  run lint"},
            {"type": "command", "target": "npm run lint"},
        ),
        ({"type": "Deploy", "target": "prod"}, {"type": " deploy ", "target": "prod"}),
        ({"type": "plan"}, {"type": "plan"}),
    ],
)
def test_types_and_paths_are_normalized(left: dict[str, Any], right: dict[str, Any]) -> None:
    assert matches(left, right)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        # The same target under another type: never the same action.
        ({"type": "read", "path": "a.py"}, {"type": "edit", "path": "a.py"}),
        (
            {"type": "read", "target": "vitest.config.ts"},
            {"type": "edit", "target": "vitest.config.ts"},
        ),
        # Case is kept, and a missing target is not any target.
        ({"type": "read", "path": "A.py"}, {"type": "read", "path": "a.py"}),
        ({"type": "read"}, {"type": "read", "path": "a.py"}),
        # A command line is not a path: as paths, both of these would be ".".
        (
            {"type": "command", "target": "ls src/.."},
            {"type": "command", "target": "rm -rf src/.."},
        ),
        (
            {"type": "fetch", "target": "https://a.dev/b"},
            {"type": "fetch", "target": "https:/a.dev/b"},
        ),
        # Words inside a tool's name ("cat") do not make it a read.
        (call("get_location", {"id": 1}), call("authenticate", {"id": 1})),
        # Nothing says what either was.
        ({"target": "a.py"}, {"target": "a.py"}),
    ],
)
def test_different_actions_do_not_match(left: dict[str, Any], right: dict[str, Any]) -> None:
    result = align_timelines([left], [right])
    assert [row["match"] for row in result["rows"]] == ["left_only", "right_only"]
    assert result["first_divergence_index"] == 0


def test_an_event_of_no_recorded_type_is_kept_and_says_so() -> None:
    (row,) = align_timelines([{"id": "x", "target": "a.py"}], [])["rows"]
    assert row["left"] == {"id": "x", "target": "a.py"} and row["key"] == [None, "a.py"]
    assert "Nothing recorded says what this was" in row["explanation"]


@pytest.mark.parametrize(
    ("recorded", "key"),
    [
        (call("read_file", {"path": "./a.py", "limit": 5}), ["read", "a.py"]),
        (call("Edit", {"file_path": "a.py", "old_string": "x"}), ["edit", "a.py"]),
        (call("bash", {"command": "npm  test", "timeout": 5}), ["command", "npm test"]),
        (call("shell", {"command": ["bash", "-lc", "ls"]}), ["command", "bash -lc ls"]),
        (call("pytest", {"command": "pytest  -q", "cwd": "/a"}), ["test", "pytest -q"]),
        ({"type": "view", "target": "./docs/My File.md"}, ["read", "docs/My File.md"]),
        # Any other tool is told apart by its arguments, `command` included.
        (
            call("docker_exec", {"container": "db", "command": "ls"}),
            ["docker_exec", '{"command": "ls", "container": "db"}'],
        ),
        (call("bash", {"command": {"odd": 1}}), ["command", '{"command": {"odd": 1}}']),
        (
            call("book", {"name": "Zoë", "day": date(2026, 1, 2)}),
            ["book", '{"day": "2026-01-02", "name": "Zoë"}'],
        ),
        (call("run_tests", {}), ["run_tests", None]),
        (call("run_tests", "not a mapping"), ["run_tests", None]),
        ({"kind": "tool_call", "name": None}, ["tool_call", None]),
        ({"type": "open", "target": {"tab": 2}}, ["open", '{"tab": 2}']),
        ({"type": "read", "target": "  ", "file": "a.py"}, ["read", "a.py"]),
    ],
)
def test_a_call_is_compared_on_what_it_acted_on(recorded: dict[str, Any], key: list[Any]) -> None:
    assert align_timelines([recorded], [])["rows"][0]["key"] == key


# --------------------------------------------------------------------------- #
# Repeats, order and results
# --------------------------------------------------------------------------- #


def test_repeats_pair_in_the_order_they_happened_and_are_ambiguous() -> None:
    left = [event("l1", "read", "a.py"), event("l2", "read", "a.py"), event("l3", "edit", "a.py")]
    right = [
        event("r1", "read", "a.py"),
        event("r2", "read", "a.py"),
        event("r3", "read", "a.py"),
        event("r4", "edit", "a.py"),
    ]
    result = align_timelines(left, right)
    assert shape(result) == [("l1", "r1"), ("l2", "r2"), (None, "r3"), ("l3", "r4")]
    assert [row["ambiguous"] for row in result["rows"]] == [True, True, False, False]
    assert (
        "ambiguous: the same action happens twice on the left and 3 times on the right"
        in (result["rows"][0]["explanation"])
    )
    assert result["rows"][2]["explanation"] == (
        "An extra repeat: this happens 3 times on the right and twice on the left."
    )
    assert "ambig" not in result["rows"][3]["explanation"].lower()
    assert "2 matches are ambiguous" in result["explanation"]


def test_a_repeat_is_not_paired_past_its_first_occurrence() -> None:
    """The first try pairs with the first try, whatever was inserted before it."""
    left = [
        event("l1", "edit", "a.py"),
        event("l2", "test", "t.py", status="failed"),
        event("l3", "edit", "a.py"),
        event("l4", "test", "t.py"),
    ]
    right = [event("r1", "read", "b.py"), event("r2", "edit", "a.py"), event("r3", "test", "t.py")]
    assert shape(align_timelines(left, right)) == [
        (None, "r1"),
        ("l1", "r2"),
        ("l2", "r3"),
        ("l3", None),
        ("l4", None),
    ]
    assert shape(align_timelines(right, left)) == [
        ("r1", None),
        ("r2", "l1"),
        ("r3", "l2"),
        (None, "l3"),
        (None, "l4"),
    ]


def test_one_side_repeating_is_enough_to_be_ambiguous() -> None:
    once, again = event("l1", "read", "a.py"), event("l2", "read", "a.py")
    result = align_timelines([once, again], [event("r1", "read", "a.py")])
    assert shape(result) == [("l1", "r1"), ("l2", None)]
    assert result["rows"][0]["ambiguous"] is True
    assert "happens twice on the left and once on the right" in result["rows"][0]["explanation"]
    assert "1 match is ambiguous, because the same action repeats." in result["explanation"]


def test_parallel_events_keep_their_recorded_order() -> None:
    first, second = (
        event("l1", "read", "b.py", timestamp=NOW),
        event("l2", "read", "a.py", timestamp=NOW),
    )
    same = align_timelines([first, second], [{**first, "id": "r1"}, {**second, "id": "r2"}])
    assert shape(same) == [("l1", "r1"), ("l2", "r2")]

    # Recorded the other way round, matching both would mean moving one.
    swapped = align_timelines([first, second], [{**second, "id": "r1"}, {**first, "id": "r2"}])
    assert shape(swapped) == [("l1", None), ("l2", "r1"), (None, "r2")]
    assert "in a different order" in swapped["rows"][0]["explanation"]
    assert "in a different order" in swapped["rows"][2]["explanation"]


def test_failures_and_retries_are_jumps() -> None:
    left = [
        event("l1", "test", "t.py", status="failed"),
        event("l2", "edit", "a.py", status=None, error={"code": "conflict"}),
        event("l3", "test", "t.py", status="passed"),
        event("l4", "test", "t.py", status="passed"),
        event("l5", "command", "make", status="retry"),
    ]
    right = [event("r1", "test", "t.py"), event("r2", "command", "make", status="timed-out")]
    result = align_timelines(left, right)
    assert shape(result) == [
        ("l1", "r1"),
        ("l2", None),
        ("l3", None),
        ("l4", None),
        ("l5", "r2"),
    ]
    # l3 recovers l1. l4 repeats something that already works, so it retries nothing.
    assert result["jumps"] == {"first_divergence": 1, "failures": [0, 1, 4], "retries": [2, 4]}
    assert [row["failed"] for row in result["rows"]] == [["left"], ["left"], [], [], ["right"]]
    assert [row["retried"] for row in result["rows"]] == [[], [], ["left"], [], ["left"]]
    # A pair is one action, not one result.
    assert result["rows"][0]["explanation"].endswith("It failed on the left only.")
    assert result["rows"][4]["explanation"].endswith("It failed on the right only.")


def test_a_retry_is_a_success_on_the_lane_that_failed() -> None:
    failed = event("l1", "test", "t.py", status="error")
    called_off = event("l2", "test", "t.py", status="cancelled")
    other_target = event("l3", "test", "u.py")
    result = align_timelines([failed, called_off, other_target], [event("r1", "test", "t.py")])
    assert result["jumps"]["failures"] == [0]
    assert result["jumps"]["retries"] == []


# --------------------------------------------------------------------------- #
# Missing, partial and long records
# --------------------------------------------------------------------------- #


def test_an_empty_lane_leaves_the_other_whole() -> None:
    lane = [event("e1", "read", "a.py"), event("e2", "edit", "a.py")]
    left_empty = align_timelines([], lane)
    assert shape(left_empty) == [(None, "e1"), (None, "e2")]
    assert left_empty["first_divergence_index"] == 0
    assert left_empty["lanes"]["left"] == {"total": 0, "matched": 0}
    assert "The left side has no events" in left_empty["explanation"]
    right_empty = align_timelines(lane, None)
    assert [row["match"] for row in right_empty["rows"]] == ["left_only", "left_only"]
    assert "The right side has no events" in right_empty["explanation"]


def test_two_empty_lanes_have_nothing_to_diverge() -> None:
    result = align_timelines([], [])
    assert result["rows"] == [] and result["first_divergence_index"] is None
    assert result["jumps"] == {"first_divergence": None, "failures": [], "retries": []}
    assert "Neither side has any events" in result["explanation"]


def test_step_summaries_align_by_kind() -> None:
    result = align_timelines(
        steps("implement", "review"), steps("implement", "revision", "Review", level="aggregate")
    )
    assert [(row["match"], row["key"]) for row in result["rows"]] == [
        ("matched", ["implement", None]),
        ("right_only", ["revision", None]),
        ("matched", ["review", None]),
    ]
    assert result["summary_only"] is True and result["comparable"] is True
    assert result["first_divergence_index"] == 1
    assert result["rows"][0]["explanation"] == "The same kind of step, once on each side."
    assert "no sequence is inferred from counts" in result["explanation"]


def test_an_attempt_is_read_from_its_events_or_its_steps() -> None:
    read, plan = event("e1", "read", "a.py"), {"kind": "plan"}
    detailed = {"evidence_level": "detailed", "steps": [plan], "events": [read]}
    assert align_timelines(detailed, [])["rows"][0]["left"] == read
    assert align_timelines({**detailed, "events": []}, [])["rows"][0]["left"] == plan
    # What a summary is aligned by is its steps, whatever else it holds.
    summary = {**detailed, "evidence_level": "step_summary"}
    assert align_timelines(summary, [])["rows"][0]["left"] == plan
    assert align_timelines({**summary, "steps": []}, [])["rows"][0]["left"] == read


@pytest.mark.parametrize(
    ("left", "right", "opening"),
    [
        (
            steps("implement"),
            steps("implement"),
            "Step-level view. Both sides recorded only a step summary, so steps are paired by kind "
            "and no sequence is inferred from counts. Every event shown is matched.",
        ),
        (
            steps("implement"),
            steps(level="aggregate"),
            "The left side recorded only a step summary and the right side recorded only aggregate "
            "totals, and no sequence is inferred from counts. The right side has no events",
        ),
        (
            steps(level="identity_only"),
            steps(level="identity_only"),
            "Both sides recorded only an identity, and no sequence is inferred from counts. "
            "Neither side has any events to align.",
        ),
        (
            [event("l1", "read", "a.py")],
            steps("implement"),
            "The right side recorded only a step summary, and no sequence is inferred from counts. "
            "The two records cannot be compared one by one",
        ),
        (
            [event("l1", "read", "a.py")],
            [event("r1", "read", "a.py")],
            "Events are paired by action type and target, and each side keeps its recorded order. "
            "Every event shown is matched.",
        ),
    ],
)
def test_the_explanation_opens_with_what_was_recorded(left: Any, right: Any, opening: str) -> None:
    assert align_timelines(left, right)["explanation"].startswith(opening)


def test_a_failed_step_and_the_one_that_recovers_it_are_jumps() -> None:
    attempt = normalize_updraft_job(
        {
            "kind": "implement",
            "steps": [
                {"kind": "implement", "outcome": "timed_out"},
                {"kind": "review", "outcome": "changes-requested"},
                {"kind": "implement", "outcome": "succeeded"},
            ],
        }
    )
    result = align_timelines(attempt, steps("implement"))
    assert result["jumps"] == {"first_divergence": 1, "failures": [0], "retries": [2]}
    assert "the same step happens twice on the left" in result["rows"][0]["explanation"]
    assert "1 match is ambiguous, because the same step repeats." in result["explanation"]


@pytest.mark.parametrize("level", ["aggregate", "identity_only"])
def test_counts_never_become_events(level: str) -> None:
    counted = steps(level=level, usage={"tool_calls": 9, "tool_errors": 2})
    result = align_timelines(counted, counted)
    assert result["rows"] == [] and result["summary_only"] is True
    assert result["lanes"]["left"] == {"total": 0, "matched": 0}
    assert "no sequence is inferred from counts" in result["explanation"]

    # Beside an attempt that has steps, totals are not the absence of a step.
    beside = align_timelines(steps("implement"), counted)
    assert beside["comparable"] is False
    assert "Nothing to compare this with" in beside["rows"][0]["explanation"]


def test_actions_and_steps_are_shown_but_not_compared() -> None:
    calls = {"evidence_level": "detailed", "steps": [call("read_file", {"path": "a.py"})]}
    result = align_timelines(calls, steps("implement"))
    assert [row["match"] for row in result["rows"]] == ["left_only", "right_only"]
    assert result["summary_only"] is True and result["comparable"] is False
    assert "recorded only a step summary" in result["rows"][0]["explanation"]
    assert "recorded actions, not steps" in result["rows"][1]["explanation"]
    assert "not evidence that the attempts diverged" in result["explanation"]


def test_long_lanes_are_bounded_and_say_so() -> None:
    long = [event(f"l{at}", "read", f"{at}.py") for at in range(MAX_EVENTS + 100)]
    result = align_timelines(long, long[:3])
    assert result["bounded"] == {
        "truncated": True,
        "limit": MAX_EVENTS,
        "left_total": MAX_EVENTS + 100,
        "right_total": 3,
    }
    assert [row["left"] for row in result["rows"]] == long[:MAX_EVENTS]
    assert result["lanes"]["left"] == {"total": MAX_EVENTS + 100, "matched": 3}
    assert (
        f"{MAX_EVENTS} of {MAX_EVENTS + 100} on the left, 3 of 3 on the right"
        in (result["explanation"])
    )

    # What was cut off is not claimed to be missing.
    cut = align_timelines(long[1:3], long, max_events=1)
    assert shape(cut) == [("l1", None), (None, "l0")]
    assert "the right has no such action in its first 1 events" in cut["rows"][0]["explanation"]
    assert align_timelines(long[:3], long[:3])["bounded"]["truncated"] is False
    nothing = align_timelines(long[:3], [], max_events=0)
    assert nothing["rows"] == [] and nothing["bounded"]["left_total"] == 3
    with pytest.raises(ValueError, match="max_events"):
        align_timelines([], [], max_events=-1)


def most_matches(left: tuple[Any, ...], right: tuple[Any, ...]) -> int:
    """The longest common subsequence, by trying everything."""
    if not left or not right:
        return 0
    skipping = max(most_matches(left[1:], right), most_matches(left, right[1:]))
    return max(skipping, 1 + most_matches(left[1:], right[1:])) if left[0] == right[0] else skipping


def test_every_event_is_kept_once_in_order_and_the_inputs_are_not_changed() -> None:
    rng = random.Random(125)
    for _ in range(200):
        left, right = (
            [
                event(f"{side}{at}", rng.choice(["read", "edit"]), rng.choice("ab"), meta={"n": at})
                for at in range(rng.randrange(8))
            ]
            for side in "lr"
        )
        before = deepcopy((left, right))
        result = align_timelines(left, right)
        assert [row["left"] for row in result["rows"] if row["left"]] == left
        assert [row["right"] for row in result["rows"] if row["right"]] == right
        assert result["lanes"]["left"]["matched"] == most_matches(
            tuple((e["type"], e["target"]) for e in left),
            tuple((e["type"], e["target"]) for e in right),
        )
        alone: list[list[str]] = []
        for row in result["rows"]:
            if row["match"] == "matched":
                assert row["left"]["target"] == row["right"]["target"]
                assert row["left"]["type"] == row["right"]["type"]
                # Nothing between two matches could have been the pair instead.
                assert row["key"] not in alone
                alone = []
            else:
                alone.append(row["key"])
            for side in ("left", "right"):
                if row[side]:
                    row[side]["meta"]["n"] = "changed"
        assert (left, right) == before


# --------------------------------------------------------------------------- #
# The route
# --------------------------------------------------------------------------- #


@pytest.fixture
def table() -> FakeTable:
    return FakeTable()


@pytest.fixture
async def client(table: FakeTable, tmp_path) -> AsyncIterator[httpx.AsyncClient]:
    db.init_db(str(tmp_path / "alignment.db"))
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(agent_jobs.router, prefix="/api/v1")
    application.dependency_overrides[agent_jobs.get_agent_job_store] = lambda: AgentJobStore(table)
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


async def test_two_native_runs_are_served_aligned(client: httpx.AsyncClient) -> None:
    repo = get_history_repo(Settings(_env_file=None))
    read = {"tool_use_id": "t1", "name": "read_file", "input": {"path": "a.py"}}
    login = {"tool_use_id": "t2", "name": "log_in", "input": {"api_key": "s3cret"}}
    ids = []
    for transcript in ([read], [read, login]):
        record = repo.create_run(
            model_id="model-a", system_prompt="", user_prompt="Fix it.", config={}, status="running"
        )
        repo.update_run(record.id, tool_transcript=transcript, status="completed")
        ids.append(record.id)
    response = await client.get(
        "/api/v1/agent-jobs/trajectory-compare",
        params={"left_source": "run", "left_id": ids[0], "right_source": "run", "right_id": ids[1]},
    )
    assert response.status_code == 200
    body = response.json()
    alignment = body["alignment"]
    assert [row["match"] for row in alignment["rows"]] == ["matched", "right_only"]
    assert alignment["rows"][1]["right"] == body["attempts"][1]["steps"][1]
    assert alignment["first_divergence_index"] == 1 and alignment["summary_only"] is False
    # Aligned after redaction: the key an action is compared on is no way around it.
    assert "s3cret" not in response.text


async def test_two_jobs_are_served_step_by_step(
    client: httpx.AsyncClient, table: FakeTable
) -> None:
    for job, kinds in (("a", ["implement", "review"]), ("b", ["implement", "revision", "review"])):
        AgentJobStore(table).put(
            JobFinished.model_validate(
                {
                    "schemaVersion": 1,
                    "stack": "prod",
                    "tenantId": "t-1",
                    "jobId": job,
                    "steps": [{"kind": kind} for kind in kinds],
                    "telemetry": {"toolCalls": 9},
                }
            )
        )
    response = await client.get(
        "/api/v1/agent-jobs/trajectory-compare",
        params={
            "left_source": "job",
            "left_id": "prod#a",
            "right_source": "job",
            "right_id": "prod#b",
        },
    )
    assert response.status_code == 200
    alignment = response.json()["alignment"]
    assert alignment["summary_only"] is True
    assert [row["match"] for row in alignment["rows"]] == ["matched", "right_only", "matched"]


def test_a_native_run_without_calls_is_not_read_as_doing_nothing() -> None:
    calls = normalize_native_run({"tool_transcript": [{"name": "read_file"}]})
    result = align_timelines(calls, normalize_native_run({"metrics": {"cycle_count": 4}}))
    assert result["comparable"] is False
    assert "recorded only aggregate totals" in result["rows"][0]["explanation"]
