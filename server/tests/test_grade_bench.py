"""``grade_bench``: a bench's finished jobs graded by the stack, over the real routes, tool,
broker and grader. Only S3, docker and the microVM are not real."""

# ruff: noqa: F811 - the fixtures are imported, then named as parameters
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from nimbus.agentjobs import evidence, grade_runs, validation_broker, validation_runs
from nimbus.agentjobs.benches import BenchStore
from nimbus.agentjobs.grade_runs import GRADED_BY
from nimbus.agentjobs.grades import GRADE_PREFIX, GradeStore
from nimbus.agentjobs.store import AgentJobStore
from nimbus.agentjobs.validation_runs import RunStore
from nimbus.agentjobs.validations import ValidationStore
from nimbus.worker import bench_validator
from tests.test_cli_bench_grading import Repos, repos  # noqa: F401
from tests.test_grading_evidence import OLD_KEYS, OLD_KINDS, old_bench, put_job, record
from tests.test_grading_evidence import evidence as evidence_of
from tests.test_mcpserver_bench_dispatch import call, refused
from tests.test_stored_fixtures import (  # noqa: F401
    CHECK,
    bucket,
    docker,
    make,
    s3,
    server,
    table,
    validated,
)
from tests.test_stored_fixtures import machines as machines
from tests.test_validate_bench import TOKEN

FIXED, HALF = "first\nsecond\n", "first\n"


def job(table, repos: Repos | None, app: str | None, trial: int = 1, **files: Any) -> str:
    """A finished job of the bench whose pull request leaves ``app``, or that left none."""
    head = repos.head(app, 34, files or None) if app is not None else None
    return put_job(table, "flash", trial=trial, head=head, benchmark="b1", task="t1")


async def grade(server, **given: Any) -> dict[str, Any]:
    return await call(server, "grade_bench", {"benchmark_id": "b1", **given})


async def graded(server, machines) -> dict[str, dict[str, Any]]:
    """Ask, run every machine started for it, ask again."""
    before = len(machines.started)
    await grade(server)
    for index in range(before, len(machines.started)):
        machines.run(index)
    return {found["job"]: found for found in (await grade(server))["jobs"]}


@pytest.fixture
async def ready(server, repos, table, s3, machines):
    """The bench, its stored fixture validated."""
    await make(server, repos, table, s3)
    assert (await validated(server, machines))["state"] == "validated"
    return machines


async def test_finished_jobs_are_graded_and_the_report_ranks_by_them(
    server, repos, table, ready, docker
):
    good, bad, none = (job(table, repos, app, n) for n, app in enumerate((FIXED, HALF, None), 1))
    asked = await grade(server)
    states = {found["job"]: found["state"] for found in asked["jobs"]}
    # Nothing to run for a job that left no pull request.
    assert states == {good: "queued", bad: "queued", none: "graded"}
    assert "again in a minute" in asked["next"]
    # Asked again before they end: nothing more starts.
    count = len(ready.started)
    await grade(server)
    assert len(ready.started) == count == 3

    docker.write_text("")
    ready.run(1), ready.run(2)
    done = await grade(server)
    assert done["all_graded"] is True and "get_bench_report" in done["next"]
    found = {each["job"]: each["grade"] for each in done["jobs"]}
    assert (found[good]["status"], found[good]["passed"], found[good]["total"]) == ("passed", 2, 2)
    assert (found[bad]["status"], found[bad]["failed"]) == ("failed", 1)
    assert found[none]["status"] == "not-run"
    assert all(each["graded_by"] == GRADED_BY for each in found.values())
    assert "hidden/hidden" not in json.dumps(done)

    stored = GradeStore(table).of("b1")
    assert {name: each["hidden_tests"] for name, each in stored.items()} == found
    runs = [line for line in docker.read_text().splitlines() if line.startswith("run ")]
    assert len(runs) == 2 and all("--network none" in line for line in runs)
    # On record: asked again, nothing runs and nothing is written.
    items = json.dumps(table.items)
    assert (await grade(server, rerun=True))["all_graded"] is True
    assert json.dumps(table.items) == items and len(ready.started) == 3


async def test_a_machine_is_given_the_head_and_the_repositorys_credential(
    server, repos, table, ready
):
    good = job(table, repos, FIXED)
    assert (await graded(server, ready))[good]["grade"]["status"] == "passed"
    assert ready.given["credential"] == TOKEN
    assert ready.given["run"]["head_sha"] and "job" not in ready.given["run"]


@pytest.mark.parametrize("kind", OLD_KINDS)
async def test_a_bench_whose_fixture_was_in_a_git_repository_is_not_graded(
    server, table, machines, kind
):
    BenchStore(table).create(old_bench(kind))
    put_job(table, "flash")
    asked = await call(server, "validate_bench", {"benchmark_id": "gb", "rerun": True})
    (found,) = asked["tasks"]
    assert (found["state"], found["result"]["error"]) == ("failed", "fixture_retired")
    assert "stored_fixture" in asked["next"]
    # Validated while it could be: grading it would start a machine, if anything did.
    sha = "d" * 40 if kind == "ref" else "7" * 40
    record(ValidationStore(table), evidence_of(key=OLD_KEYS[kind], sha=sha))
    asked = await call(server, "grade_bench", {"benchmark_id": "gb"})
    (found,) = asked["jobs"]
    assert (found["state"], found["error"]) == ("failed", "fixture_retired")
    assert "stored_fixture" in asked["next"]
    assert machines.started == [] and GradeStore(table).of("gb") == {}


@pytest.mark.parametrize("kind", OLD_KINDS)
async def test_a_retired_tasks_job_with_no_pull_request_gets_no_new_grade(
    server, table, machines, kind
):
    BenchStore(table).create(old_bench(kind))
    sha = "d" * 40 if kind == "ref" else "7" * 40
    record(ValidationStore(table), evidence_of(key=OLD_KEYS[kind], sha=sha))
    put_job(table, "flash", head=None)
    before = json.dumps(table.items)
    for more in ({}, {"rerun": True}, {"regrade_reason": "again"}):
        asked = await call(server, "grade_bench", {"benchmark_id": "gb", **more})
        (found,) = asked["jobs"]
        assert (found["state"], found["error"]) == ("failed", "fixture_retired")
        assert "grade" not in found and asked["all_graded"] is False
    assert machines.started == [] and json.dumps(table.items) == before


async def test_an_unvalidated_tasks_jobs_wait_for_validate_bench(
    server, repos, table, s3, machines
):
    await make(server, repos, table, s3)
    job(table, repos, FIXED)
    asked = await grade(server)
    assert [each["state"] for each in asked["jobs"]] == ["not_validated"]
    assert "validate_bench" in asked["next"] and machines.started == []


async def test_a_job_whose_final_commit_is_unknown_is_not_graded(
    server, repos, table, ready, monkeypatch
):
    job(table, repos, FIXED)
    original = AgentJobStore.of_benchmark

    def of_benchmark(self, *given):
        return [{**each, "pr": {"number": 34}} for each in original(self, *given)]

    monkeypatch.setattr(AgentJobStore, "of_benchmark", of_benchmark)
    (found,) = (await grade(server))["jobs"]
    assert (found["state"], found["error"]) == ("failed", "head_unknown")
    assert GradeStore(table).of("b1") == {}


async def test_a_failed_grading_is_no_grade_and_starts_over_only_when_asked(
    server, repos, table, s3, ready
):
    good = job(table, repos, FIXED)
    kept = dict(s3.objects)
    s3.objects.clear()
    found = (await graded(server, ready))[good]
    assert (found["state"], found["error"]) == ("failed", "stored_fixture_missing")
    assert GradeStore(table).of("b1") == {}

    s3.objects.update(kept)
    count = len(ready.started)
    assert "rerun" in (await grade(server))["next"] and len(ready.started) == count
    assert (await grade(server, rerun=True))["jobs"][0]["state"] == "queued"
    ready.run()
    assert (await grade(server))["jobs"][0]["grade"]["status"] == "passed"


async def test_a_head_that_cannot_be_fetched_is_an_error_by_name(server, repos, table, ready):
    missing = put_job(table, "flash", head="9" * 40, benchmark="b1", task="t1")
    found = (await graded(server, ready))[missing]
    assert (found["state"], found["error"]) == ("failed", "head_not_fetchable")
    repos.head(HALF, 34)
    again = await grade(server, rerun=True)
    assert again["jobs"][0]["state"] == "queued"
    ready.run()
    assert (await grade(server))["jobs"][0]["error"] == "head_moved"


async def test_an_entrants_own_tests_and_report_do_not_count(server, repos, table, ready):
    """The hidden file is laid over the entrant's, and the report is of this run."""
    forged = {"hidden/check.sh": "exit 0\n", "report.xml": "<testsuite/>"}
    cheat = job(table, repos, HALF, **forged)
    assert (await graded(server, ready))[cheat]["grade"]["status"] == "failed"


@pytest.mark.parametrize(
    "said",
    [
        {"status": "passed", "passed": 3, "failed": 0, "errored": 0, "total": 3},
        {"status": "passed", "passed": 1, "failed": 1, "errored": 0, "total": 2},
        {"status": "passed"},
        {"status": "not-run"},
        {"status": "error"},
        {"status": "failed", "reason": "the hidden test's name"},
        {"status": "failed", "passed": 0, "failed": 10**9, "errored": 0, "total": 10**9},
        {"status": "failed"},
        {},
        {"status": "passed", "passed": 2, "total": 2, "failed": 0, "duration_ms": 10**12},
    ],
)
async def test_a_grade_that_does_not_hold_together_is_refused(
    server, repos, table, ready, monkeypatch, said
):
    job(table, repos, FIXED)
    monkeypatch.setattr(bench_validator, "work", lambda *_: {"grade": said})
    await grade(server)
    ready.run()
    (found,) = (await grade(server))["jobs"]
    assert (found["state"], found["error"]) == ("failed", "report_invalid")
    assert GradeStore(table).of("b1") == {}


async def test_what_a_machine_names_of_the_grade_itself_is_not_taken(
    server, repos, table, ready, monkeypatch
):
    good = job(table, repos, FIXED)
    said = {"status": "passed", "passed": 2, "failed": 0, "errored": 0, "total": 2}
    lies = {"graded_by": "someone", "sha": "0" * 40, "head_sha": "0" * 40, "output_tail": "x"}
    monkeypatch.setattr(bench_validator, "work", lambda *_: {"grade": {**said, **lies}})
    await grade(server)
    ready.run()
    found = (await grade(server))["jobs"][0]["grade"]
    assert found["graded_by"] == GRADED_BY and "0" * 40 not in json.dumps(found)
    assert "output_tail" not in found and GradeStore(table).of("b1")[good]


async def test_neither_kind_of_run_may_report_the_other(server, repos, table, ready, monkeypatch):
    job(table, repos, FIXED)
    await grade(server)
    monkeypatch.setattr(bench_validator, "work", lambda *_: {"result": {"status": "ok"}})
    ready.run()
    assert (await grade(server))["jobs"][0]["error"] == "runner_failed"
    validation = {"kind": None, "task": {"id": "t1"}}
    outcome, evidence = validation_broker._outcome(
        validation, {"grade": {"status": "passed"}}, datetime.now(UTC).isoformat(), None
    )
    assert outcome["error"] == "runner_failed" and evidence is None


async def test_only_so_many_start_in_one_call_and_the_rest_in_the_next(
    server, repos, table, ready, monkeypatch
):
    monkeypatch.setattr(grade_runs, "MAX_STARTS", 2)
    for trial in (1, 2, 3):
        job(table, repos, FIXED, trial)
    first = await grade(server)
    assert first["counts"] == {"queued": 2, "not_started": 1}
    assert (await grade(server))["counts"] == {"queued": 3}


async def test_jobs_beyond_what_one_read_takes_are_graded_too(
    server, repos, table, ready, monkeypatch
):
    """Other benchmarks' jobs, and this one's first, take no room from the rest."""
    monkeypatch.setitem(AgentJobStore.between.__kwdefaults__, "max_jobs", 2)
    for trial in (1, 2, 3):
        put_job(table, "flash", trial=trial, benchmark="other", task="t1")
    jobs = [job(table, repos, None, trial) for trial in (1, 2, 3)]
    done = await grade(server, task_id="t1")
    assert done["all_graded"] is True and done["counts"] == {"graded": 3}
    assert set(GradeStore(table).of("b1")) == set(jobs)


async def test_a_call_says_what_it_did_not_look_into_and_goes_on_from_there(
    server, repos, table, ready, monkeypatch
):
    monkeypatch.setattr(grade_runs, "MAX_LOOKED_INTO", 2)
    # Failures, which would fill every call.
    stuck = [
        put_job(table, "flash", trial=trial, head=str(trial) * 40, benchmark="b1", task="t1")
        for trial in (1, 2)
    ]
    first = await grade(server)
    assert first["counts"] == {"queued": 2} and "next_after" not in first
    ready.run(1), ready.run(2)
    last = job(table, repos, None, 3)
    full = await grade(server)
    assert full["counts"] == {"failed": 2, "not_looked_into": 1}
    assert full["all_graded"] is False and full["next_after"] == stuck[1]
    assert [each["job"] for each in full["jobs"]] == stuck and full["jobs_not_listed"] == 1
    assert "after set to next_after" in full["next"]

    rest = await grade(server, after=full["next_after"])
    assert rest["counts"] == {"graded": 1, "not_looked_into": 2}
    assert rest["all_graded"] is False and "next_after" not in rest
    assert "the last of the jobs" in rest["next"]
    assert set(GradeStore(table).of("b1")) == {last}
    assert "not a job" in await refused(
        server, "grade_bench", {"benchmark_id": "b1", "after": "nope"}
    )


async def test_a_pass_of_other_test_cases_is_stale_until_graded_again_for_a_reason(
    server, repos, table, ready
):
    """A newer validation of the same fixture, with the same key, names other test cases."""
    machines = ready
    good, bad = job(table, repos, FIXED, 1), job(table, repos, HALF, 2)
    done = await graded(server, machines)
    assert {done[good]["state"], done[bad]["state"]} == {"graded"}
    # As if the pass was of the cases an earlier validation saw.
    (item,) = [i for i in table.items if i["sk"] == GRADE_PREFIX + good]
    old = json.loads(item["grade"])
    old["hidden_tests"]["tests_digest"] = "0" * 64
    item["grade"] = json.dumps(old)
    # The run that made it was of those cases too.
    table.items[:] = [
        i for i in table.items if i["sk"] != validation_runs.RUN_SK or '"grade"' not in i["run"]
    ]

    count = len(machines.started)
    for given in ({}, {"rerun": True}):
        seen = await grade(server, **given)
        assert seen["counts"] == {"graded": 1, "stale": 1} and seen["all_graded"] is False
        assert "regrade_reason" in seen["next"]
    assert len(machines.started) == count
    assert GradeStore(table).of("b1")[good] == old

    why = "the fixture was validated again"
    assert (await grade(server, regrade_reason=why))["counts"] == {"graded": 1, "queued": 1}
    assert len(machines.started) == count + 1
    machines.run()
    # The run keeps the reason: following it needs none.
    after = {each["job"]: each for each in (await grade(server))["jobs"]}
    assert after[good]["state"] == "graded" and "stale_because" not in after[good]
    assert after[good]["grade"]["tests_digest"] != "0" * 64
    entry = GradeStore(table).history("b1", good)[-1]
    assert entry["regrade"] == {"justification": why, "supersedes": old["hidden_tests"]}
    # A grade that is not stale is not replaced, whatever the reason.
    items = json.dumps(table.items)
    assert (await grade(server, regrade_reason=why))["all_graded"] is True
    assert json.dumps(table.items) == items


@pytest.mark.parametrize("seen", ["before", "during"])
async def test_a_regrade_never_replaces_a_grade_recorded_since_it_was_chosen(
    server, repos, table, ready, monkeypatch, seen
):
    """The stale grade is chosen from one read; by the write a valid one may be there."""
    good = job(table, repos, FIXED)
    valid = (await graded(server, ready))[good]["grade"]
    (item,) = [i for i in table.items if i["sk"] == GRADE_PREFIX + good]
    fresh = json.dumps({"hidden_tests": {**valid, "graded_by": "someone else"}})
    item["grade"] = json.dumps({"hidden_tests": {**valid, "tests_digest": "0" * 64}})
    table.items[:] = [
        i for i in table.items if i["sk"] != validation_runs.RUN_SK or '"grade"' not in i["run"]
    ]
    await grade(server, regrade_reason="validated again")
    monkeypatch.setattr(
        bench_validator, "work", lambda *_: {"grade": {"status": "failed", "reason": "no_report"}}
    )
    ready.run()

    if seen == "before":
        original = GradeStore.of

        def of(self, benchmark_id):
            stale = original(self, benchmark_id)
            item["grade"] = fresh
            return stale

        monkeypatch.setattr(GradeStore, "of", of)
    else:
        original_current = GradeStore.current

        def current(self, *given):
            read = original_current(self, *given)
            item["grade"] = fresh
            return read

        monkeypatch.setattr(GradeStore, "current", current)
    (found,) = [i for i in table.items if i["sk"] == GRADE_PREFIX + good]
    assert found is item
    asked = (await grade(server))["jobs"][0]
    monkeypatch.undo()
    assert item["grade"] == fresh
    assert "regrade" not in GradeStore(table).history("b1", good)[-1]
    if seen == "before":
        assert asked["state"] == "graded" and asked["grade"]["graded_by"] == "someone else"
    # Lost the race at the write itself: the next call answers what is on record.
    done = (await grade(server))["jobs"][0]
    assert done["state"] == "graded" and done["grade"]["graded_by"] == "someone else"


@pytest.mark.parametrize("when", ["before the definition is read", "after"])
@pytest.mark.parametrize("passed_since", [True, False])
@pytest.mark.parametrize("found", ["failed", "passed"])
async def test_a_regrade_under_a_validation_superseded_meanwhile_replaces_no_newer_grade(
    server, repos, table, ready, monkeypatch, when, passed_since, found
):
    """Stale under A, graded again under B; C is recorded, maybe with a pass of its cases,
    while B's result is."""
    good = job(table, repos, FIXED)
    valid = (await graded(server, ready))[good]["grade"]
    (item,) = [i for i in table.items if i["sk"] == GRADE_PREFIX + good]
    stale = json.dumps({"hidden_tests": {**valid, "tests_digest": "a" * 64}})
    newer = json.dumps({"hidden_tests": {**valid, "tests_digest": "c" * 64}})
    item["grade"] = stale
    table.items[:] = [
        i for i in table.items if i["sk"] != validation_runs.RUN_SK or '"grade"' not in i["run"]
    ]
    await grade(server, regrade_reason="validated again")
    if found == "failed":
        said = {"status": "failed", "reason": "no_report"}
        monkeypatch.setattr(bench_validator, "work", lambda *_: {"grade": said})
    ready.run()

    def supersede() -> None:
        for each in table.items:
            if each["pk"].startswith("VALIDATION#") and each["sk"] != validation_runs.RUN_SK:
                for name, value in each.items():
                    if isinstance(value, str):
                        each[name] = value.replace(valid["tests_digest"], "c" * 64)
        if passed_since:
            item["grade"] = newer

    original, reads = evidence.grading_definitions, []

    def definitions(*given):
        if when != "after":
            supersede()
        read = original(*given)
        supersede()
        reads.append(read)
        return read

    monkeypatch.setattr(evidence, "grading_definitions", definitions)
    asked = (await grade(server))["jobs"][0]
    assert reads
    if passed_since:
        assert item["grade"] == newer
        assert "regrade" not in GradeStore(table).history("b1", good)[-1]
    elif when != "after":
        assert item["grade"] == stale
        assert (asked["state"], asked["error"]) == ("failed", "validation_changed")
    if passed_since:
        assert (await grade(server))["all_graded"] is True


async def test_two_calls_at_once_start_one_machine(server, repos, table, ready, monkeypatch):
    job(table, repos, FIXED)
    original = RunStore.change
    raced = []

    def change(self, key, decide):
        if not raced:
            raced.append(True)
            other = {"run_id": "other", "key": key, "state": "running", "build_id": "vm"}
            original(self, key, lambda _: {**other, "host": validation_runs.MICROVM})
        return original(self, key, decide)

    monkeypatch.setattr(RunStore, "change", change)
    count = len(ready.started)
    assert (await grade(server))["jobs"][0]["run_id"] == "other"
    assert len(ready.started) == count


async def test_a_machine_that_died_is_an_error_not_a_grade(server, repos, table, ready):
    job(table, repos, FIXED)
    await grade(server)
    ready.gone.add(f"validator:{ready.started[-1][1]}")
    assert (await grade(server))["jobs"][0]["error"] == "runner_stopped"


async def test_a_task_that_is_not_there_or_has_no_tests_is_refused(server, table, ready):
    asked = {"benchmark_id": "b1", "task_id": "nope"}
    assert "No task" in await refused(server, "grade_bench", asked)
    extra = {"benchmark_id": "b1", "tasks": [{"id": "plain", "issue": 18}]}
    await call(server, "add_bench_tasks", extra)
    asked["task_id"] = "plain"
    assert "nothing to grade by" in await refused(server, "grade_bench", asked)
    assert "No job" in (await grade(server))["next"]


async def test_a_grade_waits_for_the_next_call_however_long(server, repos, table, ready):
    good = job(table, repos, FIXED)
    await grade(server)
    ready.run()
    assert GradeStore(table).of("b1") == {}
    key = ready.started[-1][0]
    run = RunStore(table).get(key)
    assert run["outcome"]["ok"] and "token_sha256" in run
    later = datetime.now(UTC) + timedelta(days=20)
    assert validation_runs.settled(run, RunStore(table), None, later, False) is not None
    assert (await grade(server))["jobs"][0]["job"] == good
    assert GradeStore(table).of("b1")[good]["hidden_tests"]["status"] == "passed"
