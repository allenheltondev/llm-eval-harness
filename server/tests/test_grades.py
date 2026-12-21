"""Grades: Nimbus's own hidden-test result for a benchmark job, stored beside the bench and
read by the report as its primary metric."""

from __future__ import annotations

from typing import Any

from nimbus.agentjobs import benchmark as bench
from nimbus.agentjobs import hidden_tests
from nimbus.agentjobs.grades import GradeStore, GradingRequest, JobGrade, attach
from tests.fake_table import FakeTable
from tests.test_agentjobs_benchmark import (  # noqa: F401 - fixtures
    WINDOW,
    client,
    job,
    seed,
    table,
)

HIDDEN_SHA = "e" * 40
HEADS = {"flash": "1" * 40, "baseline": "2" * 40}


def pr(arm: str, number: int = 34) -> dict[str, Any]:
    return {
        "url": f"https://github.com/acme/app/pull/{number}",
        "number": number,
        "headSha": HEADS[arm],
    }


def grade(status: str, arm: str | None, **more: Any) -> dict[str, Any]:
    return {
        "status": status,
        "sha": HIDDEN_SHA,
        **({"head_sha": HEADS[arm]} if arm else {}),
        "graded_at": "2026-11-21T00:00:00+00:00",
        **more,
    }


V1, V2 = "a" * 64, "b" * 64


def graded(
    case: str, arm: str, status: str | None, validation: str | None = None, **kwargs: Any
) -> dict[str, Any]:
    """A stored job with its head, and its grade attached as the router does."""
    found = job(case, arm, pr=pr(arm), **kwargs)
    more = {"validation": validation} if validation else {}
    return {**found, "grade": {"hidden_tests": grade(status, arm, **more)}} if status else found


def expecting(*cases: str, validation: str = V1) -> dict[str, dict[str, Any]]:
    """What the stack recorded of the tasks hidden tests grade."""
    return {case: {"validation": validation, "sha": HIDDEN_SHA} for case in cases}


# --------------------------------------------------------------------------- #
# The store
# --------------------------------------------------------------------------- #


def record(store: GradeStore, benchmark: str, job_id: str, hidden: dict[str, Any], **kw: Any):
    return store.record(
        benchmark,
        JobGrade.model_validate({"job": job_id, "hidden_tests": hidden}),
        recorded_by="test",
        **kw,
    )


def test_grades_are_kept_per_benchmark_and_a_regrade_needs_a_justification():
    store = GradeStore(FakeTable())
    failed = grade("failed", "flash", failed=1)
    assert record(store, "run-1", "updraft-prod#j1", failed)["outcome"] == "recorded"
    assert record(store, "run-1", "updraft-prod#j2", grade("passed", "baseline"))["outcome"] == (
        "recorded"
    )
    # The same grade again is a no-op; a different one is refused unless a justified regrade.
    assert record(store, "run-1", "updraft-prod#j1", failed)["outcome"] == "unchanged"
    passed = grade("passed", "flash")
    assert record(store, "run-1", "updraft-prod#j1", passed)["outcome"] == "refused"
    assert store.of("run-1")["updraft-prod#j1"]["hidden_tests"]["status"] == "failed"
    regraded = record(
        store, "run-1", "updraft-prod#j1", passed, regrade=True, justification="flaky runner"
    )
    assert regraded["outcome"] == "regraded"
    found = store.of("run-1")
    assert sorted(found) == ["updraft-prod#j1", "updraft-prod#j2"]
    assert found["updraft-prod#j1"]["hidden_tests"]["status"] == "passed"
    assert "failed" not in found["updraft-prod#j1"]["hidden_tests"]
    assert store.of("run-2") == {}


def test_a_long_list_of_grades_is_read_page_by_page():
    class Paged(FakeTable):
        def query(self, **kwargs: Any) -> dict[str, Any]:
            return super().query(**kwargs, Limit=1)

    store = GradeStore(Paged())
    for n in range(3):
        record(store, "run-1", f"s#j{n}", grade("passed", "flash"))
    assert sorted(store.of("run-1")) == ["s#j0", "s#j1", "s#j2"]


def test_an_unreadable_grade_item_is_skipped():
    fake = FakeTable()
    fake.put_item(Item={"pk": "BENCHMARK#run-1", "sk": "GRADE#s#j1", "grade": "[1]"})
    assert GradeStore(fake).of("run-1") == {}


def test_attach_puts_each_grade_on_its_job_only():
    jobs = [{"id": "s#j1", "outcome": "succeeded"}, {"id": "s#j2"}, {}]
    attached = attach(jobs, {"s#j1": {"hidden_tests": {"status": "passed"}}})
    assert attached[0]["grade"] == {"hidden_tests": {"status": "passed"}}
    assert "grade" not in attached[1] and "grade" not in attached[2]


# --------------------------------------------------------------------------- #
# The report
# --------------------------------------------------------------------------- #


def test_hidden_tests_become_the_primary_metric_once_any_job_is_graded():
    plain = bench.benchmark_report([job("c1", "flash"), job("c1", "baseline")], "run-1")
    assert plain["primary_metric"] != "hidden_test_pass_rate"
    assert plain["summary"]["flash"]["hidden_test_pass_rate"] is None

    report = bench.benchmark_report(
        [
            graded("c1", "flash", "passed"),
            graded("c1", "baseline", "failed"),
            graded("c2", "flash", "passed"),
            graded("c2", "baseline", "passed"),
        ],
        "run-1",
    )
    assert report["primary_metric"] == "hidden_test_pass_rate"
    flash, baseline = report["summary"]["flash"], report["summary"]["baseline"]
    assert flash["headline"] == "hidden_test_pass_rate"
    assert (
        flash["hidden_test_pass_rate"]["successes"],
        flash["hidden_test_pass_rate"]["trials"],
    ) == (2, 2)
    assert baseline["hidden_test_pass_rate"]["rate"] == 0.5
    pair = next(p for p in report["pairs"] if p["metric"] == "hidden_tests")
    assert (pair["a_only"], pair["b_only"], pair["both"], pair["neither"]) == (0, 1, 1, 0)
    result = report["tasks"][0]["results"]["baseline"]
    assert result["hidden_tests_passed"] is False
    assert result["hidden_tests"]["sha"] == HIDDEN_SHA
    assert result["head_sha"] == HEADS["baseline"] and result["pull_request"] == 34
    assert not any("hidden-test grade" in issue for issue in report["grading_issues"])


def test_a_passing_review_does_not_stand_in_for_a_failing_hidden_test():
    ready = {"loop": {"verdict": "ready-to-merge"}}
    report = bench.benchmark_report(
        [graded("c1", "flash", "failed", **ready), graded("c1", "baseline", "passed", **ready)],
        "run-1",
    )
    result = report["tasks"][0]["results"]["flash"]
    assert result["merge_ready"] is True and result["hidden_tests_passed"] is False
    assert report["summary"]["flash"]["hidden_test_pass_rate"]["rate"] == 0.0


def test_an_ungraded_or_errored_job_withholds_the_ranking():
    for missing in (None, "error"):
        report = bench.benchmark_report(
            [graded("c1", "flash", "passed"), graded("c1", "baseline", missing)], "run-1"
        )
        assert report["primary_metric"] == "hidden_test_pass_rate"
        assert report["tasks"][0]["results"]["baseline"]["hidden_tests_passed"] is None
        assert any("no hidden-test grade" in issue for issue in report["grading_issues"])
        assert report["ranking_eligible"] is False
        assert report["summary"]["baseline"]["hidden_test_pass_rate"] is None


def test_a_job_with_no_head_did_not_pass_and_an_excluded_job_is_not_graded():
    no_head = {
        **job("c1", "flash", ok=False, pr=None),
        "grade": {"hidden_tests": grade("not-run", None)},
    }
    excluded = graded("c1", "baseline", "passed", outcome="throttled")
    report = bench.benchmark_report([no_head, excluded], "run-1")
    results = report["tasks"][0]["results"]
    assert results["flash"]["hidden_tests_passed"] is False
    assert results["baseline"]["outcome"] == "excluded"
    assert results["baseline"]["hidden_tests_passed"] is None


def test_a_graded_benchmark_can_rank_with_enough_tasks():
    jobs = []
    for n in range(bench.MIN_SAMPLE):
        jobs.append(graded(f"c{n}", "flash", "passed", jobId=f"f{n}"))
        jobs.append(graded(f"c{n}", "baseline", "failed", jobId=f"b{n}"))
    report = bench.benchmark_report(jobs, "run-1")
    pair = next(p for p in report["pairs"] if p["metric"] == "hidden_tests")
    assert report["grading_issues"] == []
    assert pair["ranking_eligible"] is True and pair["distinguishable"] is True
    assert report["ranking_eligible"] is True
    assert not next(p for p in report["pairs"] if p["metric"] == "success")["ranking_eligible"]


def test_a_benchmark_with_hidden_tests_never_ranks_on_the_review_before_it_is_graded():
    """Every job finished, review and CI green, nothing graded yet: the metric is already
    the hidden tests, and there is no ranking."""
    ready = {"loop": {"verdict": "ready-to-merge"}}
    jobs = []
    for n in range(bench.MIN_SAMPLE):
        jobs.append(job(f"c{n}", "flash", pr=pr("flash"), jobId=f"f{n}", **ready))
        jobs.append(job(f"c{n}", "baseline", pr=pr("baseline"), jobId=f"b{n}", ok=False, **ready))
    cases = [f"c{n}" for n in range(bench.MIN_SAMPLE)]

    unrecorded = bench.benchmark_report(jobs, "run-1")
    assert unrecorded["primary_metric"] == "merge_ready_rate"

    report = bench.benchmark_report(jobs, "run-1", grading=expecting(*cases))
    assert report["complete"] is True
    assert report["primary_metric"] == "hidden_test_pass_rate"
    assert sorted(report["grading"]["required_tasks"]) == sorted(cases)
    assert report["grading"]["mixed_tasks"] == []
    assert any("no hidden-test grade" in issue for issue in report["grading_issues"])
    assert report["ranking_eligible"] is False
    assert not any(pair["ranking_eligible"] for pair in report["pairs"])
    assert report["summary"]["flash"]["headline"] == "hidden_test_pass_rate"


def test_only_the_tasks_recorded_as_graded_need_a_grade():
    jobs = [
        graded("c1", "flash", "passed", V1),
        graded("c1", "baseline", "failed", V1),
        job("c2", "flash", pr=pr("flash")),
        job("c2", "baseline", pr=pr("baseline")),
    ]
    report = bench.benchmark_report(jobs, "run-1", grading=expecting("c1"))
    assert report["grading"]["required_tasks"] == ["c1"]
    assert not any("hidden-test grade" in issue for issue in report["grading_issues"])
    # With no record of which tasks are graded, every decided job needs one.
    assert any(
        "no hidden-test grade" in issue
        for issue in bench.benchmark_report(jobs, "run-1")["grading_issues"]
    )


def test_a_task_regraded_for_only_some_teams_is_not_ranked():
    """The same hidden commit, a changed command: the suite was validated again (V2) and
    only flash was graded again. Baseline's grade is of another definition."""
    jobs = [graded("c1", "flash", "passed", V2), graded("c1", "baseline", "passed", V1)]
    report = bench.benchmark_report(jobs, "run-1", grading=expecting("c1", validation=V2))
    results = report["tasks"][0]["results"]
    assert results["flash"]["hidden_tests_passed"] is True
    assert results["baseline"]["hidden_tests_passed"] is None
    assert results["baseline"]["hidden_tests"]["sha"] == HIDDEN_SHA
    assert any("another grading definition" in issue for issue in report["grading_issues"])
    assert not any("no hidden-test grade" in issue for issue in report["grading_issues"])
    assert report["ranking_eligible"] is False
    assert report["summary"]["baseline"]["hidden_test_pass_rate"] is None

    # Graded again under the task's definition, both count.
    jobs = [graded("c1", "flash", "passed", V2), graded("c1", "baseline", "failed", V2)]
    again = bench.benchmark_report(jobs, "run-1", grading=expecting("c1", validation=V2))
    assert again["grading_issues"] == []
    assert again["tasks"][0]["results"]["baseline"]["hidden_tests_passed"] is False


def test_grades_of_mixed_definitions_are_not_comparable_even_with_no_record():
    jobs = [graded("c1", "flash", "passed", V2), graded("c1", "baseline", "passed", V1)]
    report = bench.benchmark_report(jobs, "run-1")
    grading = report["grading"]
    assert (grading["required_tasks"], grading["mixed_tasks"]) == ([], ["c1"])
    # Each job the ranking waits on is named: both were graded under no one definition.
    assert grading["ungraded_jobs"] == []
    assert sorted(job["arm"] for job in grading["stale_jobs"]) == ["baseline", "flash"]
    results = report["tasks"][0]["results"]
    assert results["flash"]["hidden_tests_passed"] is None
    assert results["baseline"]["hidden_tests_passed"] is None
    assert any("another grading definition" in issue for issue in report["grading_issues"])
    assert report["ranking_eligible"] is False
    # Grades that all name one definition, or none (made before they named one), compare.
    for validation in (V1, None):
        same = bench.benchmark_report(
            [
                graded("c1", "flash", "passed", validation),
                graded("c1", "baseline", "failed", validation),
            ],
            "run-1",
        )
        assert same["grading"]["mixed_tasks"] == []
        assert same["tasks"][0]["results"]["baseline"]["hidden_tests_passed"] is False
    # A grade naming none is not one of the recorded definition.
    stale = bench.benchmark_report(
        [graded("c1", "flash", "passed")], "run-1", grading=expecting("c1")
    )
    assert stale["tasks"][0]["results"]["flash"]["hidden_tests_passed"] is None


def test_a_pull_request_with_no_recorded_head_is_unknown_not_a_failure():
    head = HEADS["flash"]
    # No pull request at all: the job produced nothing to test.
    assert hidden_tests.passed(grade("not-run", None), None) is False
    # A pull request whose head was never recorded: not-run says nothing of its code.
    assert hidden_tests.passed(grade("not-run", None), None, pull_request=34) is None
    assert hidden_tests.passed(grade("error", None), None, pull_request=34) is None
    assert hidden_tests.passed(grade("not-run", None), head, pull_request=34) is None
    assert hidden_tests.passed(grade("passed", "flash"), head, pull_request=34) is True
    assert hidden_tests.passed(grade("passed", "flash"), head, validation=V1) is None
    assert hidden_tests.passed(grade("passed", "flash", validation=V1), head, validation=V1)

    headless = {
        **job("c1", "flash", pr={"url": "https://github.com/acme/app/pull/34", "number": 34}),
        "grade": {"hidden_tests": grade("not-run", None)},
    }
    report = bench.benchmark_report([headless, graded("c1", "baseline", "passed")], "run-1")
    result = report["tasks"][0]["results"]["flash"]
    assert result["pull_request"] == 34 and result["head_sha"] is None
    assert result["hidden_tests_passed"] is None
    assert report["ranking_eligible"] is False
    assert any("no hidden-test grade" in issue for issue in report["grading_issues"])


def test_the_grading_of_each_task_is_kept_and_replaced_per_task():
    store = GradeStore(FakeTable())
    assert store.expected("run-1") == {}
    first = GradingRequest.model_validate(
        {
            "tasks": [
                {"task_id": "c1", "validation": V1, "sha": HIDDEN_SHA},
                {"task_id": "c2", "validation": V1, "sha": HIDDEN_SHA},
            ]
        }
    )
    store.expect("run-1", first.tasks)
    again = GradingRequest.model_validate(
        {"tasks": [{"task_id": "c2", "validation": V2, "sha": HIDDEN_SHA}]}
    )
    assert store.expect("run-1", again.tasks) == {
        "c1": {"validation": V1, "sha": HIDDEN_SHA},
        "c2": {"validation": V2, "sha": HIDDEN_SHA},
    }
    assert store.expected("run-1")["c2"]["validation"] == V2
    assert store.expected("run-2") == {} and store.of("run-1") == {}
    fake = FakeTable()
    fake.put_item(Item={"pk": "BENCHMARK#run-1", "sk": "GRADING#c1", "grading": "[1]"})
    assert GradeStore(fake).expected("run-1") == {}


def test_gradings_of_different_tasks_recorded_at_once_do_not_lose_each_other():
    """`bench grade --task c1` beside `--task c2`: each writes its own task's item and
    nothing else, so neither needs to have seen the other's write to keep it."""
    shared = FakeTable()
    one, two = GradeStore(shared), GradeStore(shared)

    def task(task_id, validation):
        return GradingRequest.model_validate(
            {"tasks": [{"task_id": task_id, "validation": validation, "sha": HIDDEN_SHA}]}
        ).tasks

    # Both writers see the table as it was before either wrote (a stale read).
    stale = FakeTable()
    one._table, two._table = WritesTo(shared, reads=stale), WritesTo(shared, reads=stale)
    one.expect("run-1", task("c1", V1))
    two.expect("run-1", task("c2", V2))
    assert GradeStore(shared).expected("run-1") == {
        "c1": {"validation": V1, "sha": HIDDEN_SHA},
        "c2": {"validation": V2, "sha": HIDDEN_SHA},
    }
    assert sorted(item["sk"] for item in shared.items) == ["GRADING#c1", "GRADING#c2"]
    # And the expectation is read strongly consistent, never from a lagging replica.
    before = shared.consistent_reads
    GradeStore(shared).expected("run-1")
    assert shared.consistent_reads == before + 1


class WritesTo:
    """A table whose writes land but whose reads are answered from an older copy."""

    def __init__(self, writes, *, reads):
        self._table, self._reads = writes, reads

    def put_item(self, **kwargs):
        return self._table.put_item(**kwargs)

    def query(self, **kwargs):
        return self._reads.query(**kwargs)

    def get_item(self, **kwargs):
        return self._reads.get_item(**kwargs)


# --------------------------------------------------------------------------- #
# The API
# --------------------------------------------------------------------------- #

GRADING = "/api/v1/agent-jobs/benchmarks/run-1/grading"


async def test_the_api_records_which_tasks_are_graded_before_any_grade(client, table):  # noqa: F811
    seed(table, "c1", "flash", pr=pr("flash"))
    seed(table, "c1", "baseline", pr=pr("baseline"))
    task = {"task_id": "c1", "validation": V1, "sha": HIDDEN_SHA}
    recorded = await client.put(GRADING, json={"tasks": [task]})
    assert recorded.status_code == 200
    assert recorded.json() == {
        "benchmark_id": "run-1",
        "tasks": {"c1": {"validation": V1, "sha": HIDDEN_SHA}},
    }
    report = (await client.get(REPORT, params=WINDOW)).json()
    assert report["primary_metric"] == "hidden_test_pass_rate"
    assert report["grading"]["required_tasks"] == ["c1"]
    assert report["ranking_eligible"] is False

    for body in (
        {"tasks": []},
        {"tasks": [{**task, "validation": "short"}]},
        {"tasks": [{**task, "task_id": "no spaces"}]},
        {"tasks": [{**task, "command": "sh hidden/check.sh"}]},
    ):
        assert (await client.put(GRADING, json=body)).status_code == 422
    bad_id = await client.put("/api/v1/agent-jobs/benchmarks/-nope/grading", json={"tasks": [task]})
    assert bad_id.status_code == 400


GRADES = "/api/v1/agent-jobs/benchmarks/run-1/grades"
REPORT = "/api/v1/agent-jobs/benchmarks/run-1"


async def test_the_api_records_grades_and_the_report_reads_them(client, table):  # noqa: F811
    seed(table, "c1", "flash", pr=pr("flash"))
    seed(table, "c1", "baseline", pr=pr("baseline"))
    before = (await client.get(REPORT, params=WINDOW)).json()
    assert before["primary_metric"] != "hidden_test_pass_rate"
    flash = before["tasks"][0]["results"]["flash"]["id"]
    baseline = before["tasks"][0]["results"]["baseline"]["id"]

    task = {"task_id": "c1", "validation": V1, "sha": HIDDEN_SHA, "expected_total": 4}
    assert (await client.put(GRADING, json={"tasks": [task]})).status_code == 200
    more = {"validation": V1, "graded_by": "nimbus-cli:test"}
    body = {
        "grades": [
            {
                "job": flash,
                "hidden_tests": grade("passed", "flash", passed=4, failed=0, total=4, **more),
            },
            {
                "job": baseline,
                "hidden_tests": grade("failed", "baseline", passed=3, failed=1, total=4, **more),
            },
        ]
    }
    recorded = await client.put(GRADES, json=body)
    assert recorded.status_code == 200
    assert recorded.json()["recorded"] == 2
    assert recorded.json()["counts"] == {"recorded": 2}

    after = (await client.get(REPORT, params=WINDOW)).json()
    assert after["primary_metric"] == "hidden_test_pass_rate"
    results = after["tasks"][0]["results"]
    assert results["flash"]["hidden_tests_passed"] is True
    assert results["baseline"]["hidden_tests"]["failed"] == 1
    # A redelivered event rewrites the job's item and leaves its grade alone.
    seed(table, "c1", "flash", pr=pr("flash"))
    again = (await client.get(REPORT, params=WINDOW)).json()
    assert again["tasks"][0]["results"]["flash"]["hidden_tests_passed"] is True
    # The comparison of benchmarks reads the same graded jobs.
    compared = await client.get(
        "/api/v1/agent-jobs/benchmark-comparison",
        params={**WINDOW, "benchmark": ["run-1", "run-2"]},
    )
    assert compared.status_code in (200, 404)


async def test_the_api_refuses_malformed_grades(client):  # noqa: F811
    good = {"job": "updraft-prod#j1", "hidden_tests": grade("passed", "flash")}
    for body in (
        {"grades": []},
        {"grades": [{**good, "job": "no-stack"}]},
        {"grades": [{**good, "hidden_tests": {**good["hidden_tests"], "status": "great"}}]},
        {"grades": [{**good, "hidden_tests": {**good["hidden_tests"], "output": "secret"}}]},
        {"grades": [good], "extra": 1},
    ):
        assert (await client.put(GRADES, json=body)).status_code == 422
    bad_id = await client.put("/api/v1/agent-jobs/benchmarks/-nope/grades", json={"grades": [good]})
    assert bad_id.status_code == 400


async def test_a_server_without_the_table_records_no_grades():
    import httpx
    from fastapi import FastAPI

    from nimbus.errors import register_exception_handlers
    from nimbus.routers import agent_jobs

    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(agent_jobs.router, prefix="/api/v1")
    application.dependency_overrides[agent_jobs.get_agent_job_store] = lambda: None
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        good = {"job": "updraft-prod#j1", "hidden_tests": grade("passed", "flash")}
        refused = await ac.put(GRADES, json={"grades": [good]})
        task = {"task_id": "c1", "validation": V1, "sha": HIDDEN_SHA}
        unrecorded = await ac.put(GRADING, json={"tasks": [task]})
    assert refused.status_code == 400
    assert refused.json()["error"]["code"] == "agent_jobs_unavailable"
    assert unrecorded.status_code == 400
    assert unrecorded.json()["error"]["code"] == "agent_jobs_unavailable"


async def test_the_cli_route_holds_grades_to_the_same_rules(client, table):  # noqa: F811
    """``PUT .../grades`` (``nimbus bench grade``) is no back door: it writes through the
    same checks as ``record_bench_grades``."""
    seed(table, "c1", "flash", pr=pr("flash"))
    flash = (await client.get(REPORT, params=WINDOW)).json()["tasks"][0]["results"]["flash"]["id"]
    more = {"validation": V1, "graded_by": "nimbus-cli:test"}
    failed = {"job": flash, "hidden_tests": grade("failed", "flash", failed=1, total=4, **more)}
    failed["hidden_tests"]["passed"] = 3

    # No grading definition on record: nothing to hold the grade to, so nothing is written.
    refused = await client.put(GRADES, json={"grades": [failed]})
    assert refused.status_code == 400
    assert "no grading definition" in str(refused.json())

    task = {"task_id": "c1", "validation": V1, "sha": HIDDEN_SHA, "expected_total": 4}
    await client.put(GRADING, json={"tasks": [task]})
    # Who graded is required; counts must agree with the outcome and expected_total.
    anonymous = {**failed, "hidden_tests": {**failed["hidden_tests"], "graded_by": None}}
    assert (await client.put(GRADES, json={"grades": [anonymous]})).status_code == 400
    lying = {**failed, "hidden_tests": {**failed["hidden_tests"], "status": "passed"}}
    assert (await client.put(GRADES, json={"grades": [lying]})).status_code == 400
    stale = {**failed, "hidden_tests": {**failed["hidden_tests"], "validation": V2}}
    assert (await client.put(GRADES, json={"grades": [stale]})).status_code == 400

    first = await client.put(GRADES, json={"grades": [failed]})
    assert first.json()["counts"] == {"recorded": 1}
    again = await client.put(GRADES, json={"grades": [failed]})
    assert again.json()["counts"] == {"unchanged": 1}

    passed = {
        "job": flash,
        "hidden_tests": grade("passed", "flash", passed=4, failed=0, total=4, **more),
    }
    replaced = await client.put(GRADES, json={"grades": [passed]})
    assert replaced.json()["counts"] == {"refused": 1}
    unjustified = await client.put(GRADES, json={"grades": [passed], "regrade": True})
    assert unjustified.status_code == 400
    justified = await client.put(
        GRADES, json={"grades": [passed], "regrade": True, "justification": "runner was down"}
    )
    assert justified.json()["counts"] == {"regraded": 1}
    history = GradeStore(table).history("run-1", flash)
    assert any((h.get("regrade") or {}).get("justification") == "runner was down" for h in history)
