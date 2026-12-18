"""Benches built in the app: the rules, storage, dispatch, and the routes (#91)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from botocore.credentials import Credentials
from fastapi import FastAPI

from nimbus.agentjobs import benches as bench_mod
from nimbus.agentjobs.benches import (
    BenchStore,
    UpdraftClient,
    add_arm,
    add_case,
    cell_key,
    cells,
    dispatch_body,
    new_bench,
    progress,
    run_bench,
    tag_summary,
)
from nimbus.agentjobs.schemas import JobFinished
from nimbus.agentjobs.store import AgentJobStore
from nimbus.errors import BadRequestError, ConflictError, NotFoundError, register_exception_handlers
from nimbus.routers import agent_jobs, benches
from tests.fake_table import FakeTable
from tests.test_agentjobs_benchmark import bench_detail

SHA = "a" * 40
VAL = "val_AAAAAAAAAAAAAAAA"
BASE = "https://api.example/prod"


def catalog(**overrides: Any) -> dict[str, Any]:
    body = {
        "status": 200,
        "repository": "acme/sandbox",
        "private": True,
        "configVersion": 7,
        "workflows": [
            {
                "id": "build",
                "builders": [
                    {"name": "flash", "adapter": "vibe", "model": "mistral-5-0-flash"},
                    {"name": "sonnet", "adapter": "claude", "model": "sonnet"},
                ],
                "judges": [{"name": "judge", "adapter": "codex", "model": "gpt"}],
                "actors": ["allen"],
            }
        ],
        "issues": [{"number": 17, "title": "Retry backoff"}],
        "issuesTruncated": False,
        "hiddenRefs": [{"ref": "refs/updraft/hidden/retry", "sha": SHA}],
        "hiddenRefsTruncated": False,
    }
    body.update(overrides)
    return body


HIDDEN = {
    "ref": "refs/updraft/hidden/retry",
    "paths": ["tests/hidden/"],
    "command": "sh tests/hidden/run.sh",
    "expectedTotal": 8,
}


def bench(**spec: Any) -> dict[str, Any]:
    return new_bench({"run_id": "pilot", "workflow": "build", **spec}, catalog())


def full(**spec: Any) -> dict[str, Any]:
    b = bench(judge="judge", **spec)
    b = add_arm(b, "flash-low", "flash", catalog())
    b = add_arm(b, "baseline", "sonnet", catalog())
    return add_case(
        b, {"id": "retry", "issue": 17, "hidden_tests": HIDDEN, "tags": ["ui"]}, catalog()
    )


# --------------------------------------------------------------------------- #
# Creating
# --------------------------------------------------------------------------- #


def test_a_new_bench_pins_the_catalogs_repository_and_config_version():
    b = bench(trials=2, judge="judge")
    assert b == {
        "run_id": "pilot",
        "repository": "acme/sandbox",
        "workflow": "build",
        "actor": "allen",
        "config_version": 7,
        "trials": 2,
        "judge": "judge",
        "arms": {},
        "cases": [],
        "created_at": b["created_at"],
        "updated_at": b["created_at"],
        "version": 0,
    }


def test_a_new_bench_without_a_run_id_gets_one():
    b = new_bench({"workflow": "build"}, catalog())
    assert b["run_id"].startswith("bench-") and bench_mod.ID.fullmatch(b["run_id"])


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ({"workflow": "other"}, "not a benchmark workflow"),
        ({"workflow": "build", "run_id": "no spaces"}, "run_id must be"),
        ({"workflow": "build", "actor": "mallory"}, "allowed to dispatch"),
        ({"workflow": "build", "trials": 0}, "trials must be"),
        ({"workflow": "build", "trials": 11}, "trials must be"),
        ({"workflow": "build", "trials": True}, "trials must be"),
        ({"workflow": "build", "judge": "flash"}, "cannot judge"),
    ],
)
def test_a_bench_the_catalog_does_not_allow_is_refused(spec, message):
    with pytest.raises(BadRequestError, match=message):
        new_bench(spec, catalog())


def test_with_several_allowed_actors_one_must_be_picked():
    two = catalog()
    two["workflows"][0]["actors"] = ["allen", "mallory"]
    with pytest.raises(BadRequestError, match="allowed to dispatch"):
        new_bench({"workflow": "build"}, two)
    assert new_bench({"workflow": "build", "actor": "mallory"}, two)["actor"] == "mallory"


# --------------------------------------------------------------------------- #
# Appending
# --------------------------------------------------------------------------- #


def test_an_arm_is_added_once_and_keeps_its_agent():
    b = add_arm(bench(), "flash-low", "flash", catalog())
    assert b["arms"] == {"flash-low": "flash"}
    assert add_arm(b, "flash-low", "flash", catalog()) is b
    with pytest.raises(ConflictError, match="another agent"):
        add_arm(b, "flash-low", "sonnet", catalog())


@pytest.mark.parametrize(
    ("name", "agent", "message"),
    [
        ("bad name", "flash", "arm must be"),
        ("x", "judge", "cannot build"),
        ("x", "nobody", "cannot build"),
    ],
)
def test_an_arm_the_workflow_cannot_build_with_is_refused(name, agent, message):
    with pytest.raises(BadRequestError, match=message):
        add_arm(bench(), name, agent, catalog())


def test_a_new_arm_is_refused_once_updraft_is_on_another_config():
    b = bench()
    with pytest.raises(ConflictError, match="config has changed") as raised:
        add_arm(b, "a", "flash", catalog(configVersion=b["config_version"] + 1))
    assert raised.value.detail == {
        "config_version": b["config_version"],
        "active": b["config_version"] + 1,
    }
    # An arm already there is still fine: nothing changes.
    with_arm = add_arm(b, "a", "flash", catalog())
    assert add_arm(with_arm, "a", "flash", catalog(configVersion=99)) is with_arm
    # Cases don't depend on the config's agents.
    add_case(b, {"id": "x", "issue": 1}, catalog(configVersion=99))


def test_nothing_is_added_from_another_repository():
    b = bench()
    other = catalog(repository="acme/elsewhere")
    with pytest.raises(ConflictError, match="another repository"):
        add_arm(b, "a", "flash", other)
    with pytest.raises(ConflictError, match="another repository"):
        add_case(b, {"id": "x", "issue": 1}, other)


def test_the_judge_cannot_be_an_arm():
    both = catalog()
    both["workflows"][0]["judges"].append({"name": "flash", "adapter": "vibe", "model": "m"})
    b = new_bench({"run_id": "p", "workflow": "build", "judge": "flash"}, both)
    with pytest.raises(BadRequestError, match="judge cannot"):
        add_arm(b, "x", "flash", both)


def test_a_case_is_pinned_to_the_commit_its_hidden_ref_is_at():
    b = add_case(
        bench(),
        {"id": "retry", "issue": 17, "hidden_tests": HIDDEN, "tags": ["ui", "ui"]},
        catalog(),
    )
    assert b["cases"] == [
        {
            "id": "retry",
            "issue": 17,
            "hidden_tests": {**HIDDEN, "sha": SHA},
            "base_sha": None,
            "tags": ["ui"],
        }
    ]
    plain = add_case(bench(), {"id": "plain", "issue": 3}, catalog())
    assert plain["cases"][0]["hidden_tests"] is None


def test_a_case_already_there_takes_new_tags_but_not_a_new_grading():
    b = add_case(bench(), {"id": "retry", "issue": 17, "hidden_tests": HIDDEN}, catalog())
    retagged = add_case(
        b, {"id": "retry", "issue": 17, "hidden_tests": HIDDEN, "tags": ["auth"]}, catalog()
    )
    assert retagged["cases"][0]["tags"] == ["auth"]
    assert retagged["cases"][0]["hidden_tests"]["sha"] == SHA
    for change in (
        {"issue": 18, "hidden_tests": HIDDEN},
        {"issue": 17, "hidden_tests": {**HIDDEN, "command": "npm test"}},
        {"issue": 17, "hidden_tests": {**HIDDEN, "paths": ["other/"]}},
        {"issue": 17, "hidden_tests": {**HIDDEN, "expectedTotal": 9}},
        {"issue": 17, "hidden_tests": {**HIDDEN, "ref": "refs/updraft/hidden/x"}},
        {"issue": 17},
    ):
        with pytest.raises(ConflictError, match="graded another way"):
            add_case(b, {"id": "retry", **change}, catalog())
    unhidden = add_case(bench(), {"id": "p", "issue": 3}, catalog())
    with pytest.raises(ConflictError):
        add_case(unhidden, {"id": "p", "issue": 3, "hidden_tests": HIDDEN}, catalog())
    assert add_case(unhidden, {"id": "p", "issue": 3, "tags": ["x"]}, catalog())["cases"][0][
        "tags"
    ] == ["x"]


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ({"id": "bad id", "issue": 1}, "case id must be"),
        ({"id": "c", "issue": 0}, "issue must be"),
        ({"id": "c", "issue": "1"}, "issue must be"),
        ({"id": "c", "issue": 1, "tags": ["bad tag"]}, "tags must be"),
        ({"id": "c", "issue": 1, "tags": [f"t{i}" for i in range(17)]}, "tags must be"),
        ({"id": "c", "issue": 1, "hidden_tests": "x"}, "must have a ref"),
        ({"id": "c", "issue": 1, "hidden_tests": {**HIDDEN, "ref": "refs/heads/main"}}, "full ref"),
        (
            {"id": "c", "issue": 1, "hidden_tests": {**HIDDEN, "ref": "refs/updraft/hidden/gone"}},
            "does not see",
        ),
        ({"id": "c", "issue": 1, "hidden_tests": {**HIDDEN, "paths": []}}, "paths must be"),
        ({"id": "c", "issue": 1, "hidden_tests": {**HIDDEN, "paths": ["../x"]}}, "paths must be"),
        ({"id": "c", "issue": 1, "hidden_tests": {**HIDDEN, "command": ""}}, "command must be"),
        ({"id": "c", "issue": 1, "hidden_tests": {**HIDDEN, "command": "a\nb"}}, "command must be"),
        ({"id": "c", "issue": 1, "hidden_tests": {**HIDDEN, "expectedTotal": 0}}, "expectedTotal"),
    ],
)
def test_a_case_updraft_would_refuse_is_refused(case, message):
    with pytest.raises(BadRequestError, match=message):
        add_case(bench(), case, catalog())


def test_hidden_tests_need_a_private_repository():
    with pytest.raises(BadRequestError, match="private"):
        add_case(bench(), {"id": "c", "issue": 1, "hidden_tests": HIDDEN}, catalog(private=False))


def test_the_grid_stays_within_what_one_report_covers(monkeypatch):
    monkeypatch.setattr(bench_mod, "MAX_CELLS", 4)
    b = add_arm(add_arm(bench(trials=2), "a", "flash", catalog()), "b", "sonnet", catalog())
    b = add_case(b, {"id": "c1", "issue": 1}, catalog())
    with pytest.raises(BadRequestError, match="at most 4"):
        add_case(b, {"id": "c2", "issue": 2}, catalog())
    monkeypatch.setattr(bench_mod, "MAX_ARMS", 2)
    with pytest.raises(BadRequestError, match="at most 2 arms"):
        add_arm(b, "c", "flash", catalog())


# --------------------------------------------------------------------------- #
# What is sent
# --------------------------------------------------------------------------- #


def test_each_cell_is_sent_as_nimbus_bench_run_sends_it():
    b = full()
    assert [(c["id"], arm, t) for c, arm, t in cells(b)] == [
        ("retry", "flash-low", None),
        ("retry", "baseline", None),
    ]
    assert dispatch_body(b, b["cases"][0], "flash-low", None) == {
        "repository": "acme/sandbox",
        "issue": 17,
        "workflow": "build",
        "agent": "flash",
        "actor": "allen",
        "configVersion": 7,
        "benchmark": {"runId": "pilot", "caseId": "retry", "arm": "flash-low"},
        "hiddenTests": {**HIDDEN, "sha": SHA},
        "judge": {"agent": "judge"},
    }
    two = {**b, "trials": 2}
    assert [t for _, _, t in cells(two)] == [1, 2, 1, 2]
    assert dispatch_body(two, b["cases"][0], "baseline", 2)["benchmark"]["trial"] == 2
    plain = add_case(bench(), {"id": "p", "issue": 3}, catalog())
    plain = add_arm(plain, "a", "flash", catalog())
    body = dispatch_body(plain, plain["cases"][0], "a", None)
    assert "hiddenTests" not in body and "judge" not in body


# --------------------------------------------------------------------------- #
# Updraft, signed
# --------------------------------------------------------------------------- #


class FakeUpdraft:
    """Updraft's two benchmark routes, recording what each request carried."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.answers: list[httpx.Response] = []
        self.catalog = catalog()
        # GET /api/benchmark/validations/{id}: what Updraft says of the validation now.
        self.validation: dict[str, Any] = {"status": 200, "state": "pending"}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.startswith("/prod/api/benchmark/validations"):
            if self.answers:
                return self.answers.pop(0)
            if request.method == "POST":
                return httpx.Response(
                    202, json={"status": 202, "disposition": "launched", "validationId": VAL}
                )
            return httpx.Response(200, json={"validationId": VAL, **self.validation})
        if request.method == "GET":
            return httpx.Response(200, json=self.catalog)
        if self.answers:
            return self.answers.pop(0)
        body = json.loads(request.content)
        b = body["benchmark"]
        return httpx.Response(
            202, json={"disposition": "launched", "jobId": f"job-{b['caseId']}-{b['arm']}"}
        )

    def client(self, clock: Any = None, sleep: Any = None) -> UpdraftClient:
        return UpdraftClient(
            BASE,
            "us-east-1",
            credentials=lambda: Credentials("AKID", "SECRET", "TOKEN"),
            http=httpx.Client(transport=httpx.MockTransport(self.handler)),
            sleep=sleep or (lambda _: None),
            **({"clock": clock} if clock else {}),
        )


def test_the_catalog_and_each_dispatch_are_sigv4_signed_for_execute_api():
    updraft = FakeUpdraft()
    client = updraft.client()
    assert client.catalog()["repository"] == "acme/sandbox"
    result = client.dispatch({"benchmark": {"caseId": "c", "arm": "a"}})
    assert result == {"status": 202, "disposition": "launched", "job_id": "job-c-a"}
    get, post = updraft.requests
    assert str(get.url) == f"{BASE}/api/benchmark/catalog"
    assert str(post.url) == f"{BASE}/api/benchmark/jobs"
    for request in (get, post):
        auth = request.headers["authorization"]
        assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKID/")
        assert "/us-east-1/execute-api/aws4_request" in auth
        assert request.headers["x-amz-security-token"] == "TOKEN"


def test_a_throttle_or_a_5xx_is_retried_and_a_refusal_is_not():
    updraft = FakeUpdraft()
    updraft.answers = [
        httpx.Response(429),
        httpx.Response(503),
        httpx.Response(202, json={"disposition": "launched", "jobId": "j"}),
    ]
    assert updraft.client().dispatch({})["status"] == 202
    assert len(updraft.requests) == 3

    refused = FakeUpdraft()
    refused.answers = [httpx.Response(409, json={"disposition": "issue_needs_benchmark_label"})]
    assert refused.client().dispatch({}) == {
        "status": 409,
        "disposition": "issue_needs_benchmark_label",
        "job_id": None,
    }
    assert len(refused.requests) == 1


def test_a_catalog_updraft_will_not_give_is_an_upstream_error():
    updraft = FakeUpdraft()
    updraft.catalog = {"disposition": "benchmark_unavailable"}
    client = UpdraftClient(
        BASE,
        "us-east-1",
        credentials=lambda: Credentials("A", "S"),
        http=httpx.Client(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(404, json={"disposition": "benchmark_unavailable"})
            )
        ),
    )
    with pytest.raises(bench_mod.UpdraftError) as raised:
        client.catalog()
    assert raised.value.detail == {"status": 404, "disposition": "benchmark_unavailable"}


# --------------------------------------------------------------------------- #
# Storage and running
# --------------------------------------------------------------------------- #


def test_a_bench_is_stored_once_and_saved_only_from_the_version_read():
    store = BenchStore(FakeTable())
    b = store.create(bench())
    assert store.get("pilot") == b
    with pytest.raises(ConflictError, match="already exists"):
        store.create(bench())
    saved = store.save(add_arm(b, "a", "flash", catalog()), expected_version=0)
    assert saved["version"] == 1 and store.get("pilot")["arms"] == {"a": "flash"}
    with pytest.raises(ConflictError, match="changed while"):
        store.save(add_arm(b, "b", "sonnet", catalog()), expected_version=0)
    assert [x["run_id"] for x in store.list()] == ["pilot"]
    with pytest.raises(NotFoundError):
        store.require("nope")


def test_running_sends_only_what_was_not_dispatched_and_a_batch_at_a_time():
    store = BenchStore(FakeTable())
    b = full()
    b = add_case(b, {"id": "more", "issue": 17}, catalog())
    store.create(b)
    updraft = FakeUpdraft()

    first = run_bench(b, store, updraft.client(), batch=3)
    assert len(first["sent"]) == 3 and first["remaining"] == 1 and first["total"] == 4
    assert progress(b, store) == {"dispatched": 3, "refused": 0, "unsent": 1}

    updraft.answers = [httpx.Response(409, json={"disposition": "issue_needs_benchmark_label"})]
    second = run_bench(b, store, updraft.client(), batch=3)
    assert second["sent"] == [] and second["remaining"] == 0
    assert second["refused"][0]["disposition"] == "issue_needs_benchmark_label"
    assert progress(b, store) == {"dispatched": 3, "refused": 1, "unsent": 0}

    # A refused cell is tried again; one already dispatched never is.
    third = run_bench(b, store, updraft.client())
    assert [(r["case_id"], r["arm"]) for r in third["sent"]] == [("more", "baseline")]
    assert progress(b, store) == {"dispatched": 4, "refused": 0, "unsent": 0}
    assert run_bench(b, store, updraft.client())["sent"] == []

    # Appending an arm sends it every case, and only that.
    b = add_arm(b, "nano", "flash", catalog())
    appended = run_bench(b, store, updraft.client())
    assert sorted((r["case_id"], r["arm"]) for r in appended["sent"]) == [
        ("more", "nano"),
        ("retry", "nano"),
    ]


def _cases(b: dict[str, Any], n: int) -> dict[str, Any]:
    for i in range(n):
        b = add_case(b, {"id": f"c{i}", "issue": 100 + i}, catalog())
    return b


def test_a_pass_tries_each_cell_once_so_refusals_never_block_the_cells_after_them():
    store = BenchStore(FakeTable())
    b = _cases(add_arm(bench(), "a", "flash", catalog()), 5)
    store.create(b)
    updraft = FakeUpdraft()
    # The first two cells are refused; a later call in the pass reaches the rest.
    updraft.answers = [httpx.Response(409, json={"disposition": "nope"}) for _ in range(2)]
    client = updraft.client()
    first = run_bench(b, store, client, batch=2, pass_id="p1")
    assert len(first["refused"]) == 2 and first["remaining"] == 3
    second = run_bench(b, store, client, batch=2, pass_id="p1")
    assert [r["case_id"] for r in second["sent"]] == ["c2", "c3"]
    third = run_bench(b, store, client, batch=2, pass_id="p1")
    assert [r["case_id"] for r in third["sent"]] == ["c4"] and third["remaining"] == 0
    assert len(updraft.requests) == 5

    # A new pass tries the refused cells again, after any never sent.
    b = add_case(b, {"id": "late", "issue": 99}, catalog())
    again = run_bench(b, store, client, batch=1, pass_id="p2")
    assert [r["case_id"] for r in again["sent"]] == ["late"] and again["remaining"] == 2
    rest = run_bench(b, store, client, pass_id="p2")
    assert sorted(r["case_id"] for r in rest["sent"]) == ["c0", "c1"]
    assert progress(b, store) == {"dispatched": 6, "refused": 0, "unsent": 0}


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def test_no_cell_starts_after_the_budget_and_the_rest_wait_for_the_next_call(
    monkeypatch: pytest.MonkeyPatch,
):
    store = BenchStore(FakeTable())
    b = _cases(add_arm(bench(), "a", "flash", catalog()), 4)
    store.create(b)
    clock = Clock()
    updraft = FakeUpdraft()

    def slow(request: httpx.Request) -> httpx.Response:
        clock.now += 8.0  # each answer takes 8 seconds
        return FakeUpdraft.handler(updraft, request)

    client = UpdraftClient(
        BASE,
        "us-east-1",
        credentials=lambda: Credentials("A", "S"),
        http=httpx.Client(transport=httpx.MockTransport(slow)),
        clock=clock,
    )
    monkeypatch.setattr(bench_mod, "DISPATCH_CONCURRENCY", 1)
    first = run_bench(b, store, client, budget=20.0, pass_id="p")
    # Cells start at 0, 8 and 16 seconds; the fourth would start at 24 and waits.
    assert len(first["sent"]) == 3 and first["remaining"] == 1
    assert progress(b, store) == {"dispatched": 3, "refused": 0, "unsent": 1}


def test_a_dispatch_never_retries_past_its_deadline_and_cuts_each_attempt_short():
    clock = Clock()
    timeouts: list[Any] = []

    def down(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions["timeout"]["read"])
        clock.now += 2.0
        return httpx.Response(503)

    client = UpdraftClient(
        BASE,
        "us-east-1",
        credentials=lambda: Credentials("A", "S"),
        http=httpx.Client(transport=httpx.MockTransport(down)),
        sleep=clock.sleep,
        clock=clock,
    )
    # 2s, wait 1s, 2s (at 5s), then a 3s wait would pass the 6s deadline.
    assert client.dispatch({}, deadline=6.0)["status"] == 503
    assert len(timeouts) == 2
    assert timeouts == [6.0, 3.0]
    # With no deadline every retry is made, each attempt capped.
    timeouts.clear()
    client.dispatch({})
    assert timeouts == [bench_mod.DISPATCH_ATTEMPT_SECONDS] * 3


def test_a_bench_without_arms_or_cases_does_not_run():
    with pytest.raises(BadRequestError, match="at least one arm"):
        run_bench(bench(), BenchStore(FakeTable()), FakeUpdraft().client())


def test_the_cell_key_names_the_trial():
    assert cell_key("c", "a", None) == "CELL#c#a#1"
    assert cell_key("c", "a", 3) == "CELL#c#a#3"


# --------------------------------------------------------------------------- #
# Tags
# --------------------------------------------------------------------------- #


def test_tags_count_the_hidden_tests_the_report_counted():
    report = {
        "arms": ["a"],
        "cases": [
            {"case_id": "c1", "results": {"a": {"outcome": "success", "hidden_test_passed": True}}},
            {
                "case_id": "c2",
                "results": {
                    "a": {
                        "outcome": "failure",
                        "hidden_test_passed": None,
                        "hidden_tests": {"status": "passed"},
                    }
                },
            },
            {
                "case_id": "c3",
                "results": {"a": {"outcome": "success", "hidden_tests": {"status": "failed"}}},
            },
            {
                "case_id": "c4",
                "results": {
                    "a": {
                        "outcome": "pending",
                        "trials": [
                            {"outcome": "success", "hidden_test_passed": False},
                            {"outcome": "pending"},
                        ],
                    }
                },
            },
        ],
    }
    tags = tag_summary(report, {"c1": ["ui"], "c2": ["ui"], "c3": ["ui"], "c4": ["auth"]})
    ui = tags["ui"]["arms"]["a"]
    assert tags["ui"]["cases"] == 3
    assert (ui["success_rate"]["successes"], ui["success_rate"]["trials"]) == (2, 3)
    # c2's "passed" the report did not count is not a pass; c3 is from an older report.
    assert (ui["hidden_test_pass_rate"]["successes"], ui["hidden_test_pass_rate"]["trials"]) == (
        1,
        2,
    )
    auth = tags["auth"]["arms"]["a"]
    assert auth["hidden_test_pass_rate"]["trials"] == 1 and auth["success_rate"]["trials"] == 1
    assert tag_summary({"arms": ["a"], "cases": [{"case_id": "x", "results": {}}]}, {"x": ["t"]})[
        "t"
    ]["arms"]["a"] == {
        "success_rate": None,
        "hidden_test_pass_rate": None,
    }


# --------------------------------------------------------------------------- #
# The routes
# --------------------------------------------------------------------------- #


@pytest.fixture
def table() -> FakeTable:
    return FakeTable()


@pytest.fixture
def updraft() -> FakeUpdraft:
    return FakeUpdraft()


@pytest.fixture
async def client(table, updraft) -> AsyncIterator[httpx.AsyncClient]:
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(agent_jobs.router, prefix="/api/v1")
    application.include_router(benches.router, prefix="/api/v1")
    application.dependency_overrides[benches.get_bench_store] = lambda: BenchStore(table)
    application.dependency_overrides[benches.get_updraft] = updraft.client
    application.dependency_overrides[agent_jobs.get_agent_job_store] = lambda: AgentJobStore(table)
    application.dependency_overrides[agent_jobs.get_optional_bench_store] = lambda: BenchStore(
        table
    )
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


async def dispatch(client: httpx.AsyncClient, run_id: str, pass_id: str) -> httpx.Response:
    """A dispatch that acknowledges its preflight's warnings, as the app's confirm does."""
    checked = (await client.post(f"/api/v1/benches/{run_id}/preflight")).json()
    return await client.post(
        f"/api/v1/benches/{run_id}/dispatch",
        json={"pass": pass_id, "plan": checked["plan"], "acknowledge": checked["acknowledge"]},
    )


async def test_a_bench_is_built_appended_to_and_run_through_the_api(client, table):
    assert (await client.get("/api/v1/benchmark-catalog")).json()["repository"] == "acme/sandbox"

    created = await client.post(
        "/api/v1/benches", json={"run_id": "pilot", "workflow": "build", "judge": "judge"}
    )
    assert created.status_code == 201
    assert created.json()["progress"] == {"dispatched": 0, "refused": 0, "unsent": 0}
    assert (
        await client.post("/api/v1/benches", json={"run_id": "pilot", "workflow": "build"})
    ).status_code == 409

    await client.post("/api/v1/benches/pilot/arms", json={"name": "flash-low", "agent": "flash"})
    same = await client.post(
        "/api/v1/benches/pilot/arms", json={"name": "flash-low", "agent": "flash"}
    )
    assert same.json()["version"] == 1
    case = await client.post(
        "/api/v1/benches/pilot/cases",
        json={"id": "retry", "issue": 17, "hidden_tests": HIDDEN, "tags": ["ui"]},
    )
    assert case.json()["progress"]["unsent"] == 1
    assert (
        await client.post("/api/v1/benches/pilot/arms", json={"name": "x", "agent": "judge"})
    ).status_code == 400

    bad = await client.post("/api/v1/benches/pilot/dispatch", json={"pass": "no spaces"})
    assert bad.status_code == 400
    ran = (await dispatch(client, "pilot", "p-1")).json()
    assert (len(ran["sent"]), ran["remaining"]) == (1, 0)
    assert (await client.get("/api/v1/benches/pilot")).json()["progress"]["dispatched"] == 1
    assert [b["run_id"] for b in (await client.get("/api/v1/benches")).json()["items"]] == ["pilot"]
    assert (await client.get("/api/v1/benches/nope")).status_code == 404

    # The run list has the bench before any job finished, and the report knows its cells.
    runs = (await client.get("/api/v1/agent-jobs/benchmarks")).json()["items"]
    assert runs == [
        {
            "run_id": "pilot",
            "arms": ["flash-low"],
            "case_count": 1,
            "trials": 1,
            "jobs": 0,
            "first_finished_at": None,
            "last_finished_at": None,
            "created_at": runs[0]["created_at"],
            "stored": True,
        }
    ]
    report = (await client.get("/api/v1/agent-jobs/benchmarks/pilot")).json()
    assert report["stored"] is True and report["complete"] is False and report["pending"] == 1
    assert report["progress"]["dispatched"] == 1
    assert report["tags"]["ui"]["cases"] == 1


async def test_the_report_of_a_stored_bench_counts_its_finished_jobs_and_tags(client, table):
    await client.post("/api/v1/benches", json={"run_id": "run-1", "workflow": "build"})
    await client.post("/api/v1/benches/run-1/arms", json={"name": "flash", "agent": "flash"})
    await client.post("/api/v1/benches/run-1/cases", json={"id": "c1", "issue": 17, "tags": ["ui"]})
    await client.post("/api/v1/benches/run-1/cases", json={"id": "c2", "issue": 17})
    # Finished now: the report reads from the bench's creation, not the last 30 days.
    now = datetime.now(UTC)
    event = JobFinished.model_validate(bench_detail("c1", "flash", finishedAt=now.isoformat()))
    AgentJobStore(table).put(event, received_at=now)

    report = (await client.get("/api/v1/agent-jobs/benchmarks/run-1")).json()
    assert [c["case_id"] for c in report["cases"]] == ["c1", "c2"]
    assert report["pending"] == 1
    assert report["tags"]["ui"]["arms"]["flash"]["success_rate"]["trials"] == 1
    runs = (await client.get("/api/v1/agent-jobs/benchmarks")).json()["items"]
    assert runs[0]["stored"] is True and runs[0]["jobs"] == 1


async def test_without_updraft_the_build_routes_say_so(table):
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(benches.router, prefix="/api/v1")
    application.dependency_overrides[benches.get_bench_store] = lambda: BenchStore(table)
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.get("/api/v1/benchmark-catalog")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "updraft_unavailable"


# --------------------------------------------------------------------------- #
# Validating a case (software-factory-cli #236)
# --------------------------------------------------------------------------- #


async def _bench_with_case(client, hidden: dict[str, Any] | None = None) -> None:
    await client.post("/api/v1/benches", json={"run_id": "pilot", "workflow": "build"})
    await client.post(
        "/api/v1/benches/pilot/cases",
        json={"id": "retry", "issue": 17, "hidden_tests": hidden or {**HIDDEN, "expectedTotal": 8}},
    )


async def test_a_case_is_validated_through_updraft_and_its_result_kept(client, updraft):
    await _bench_with_case(client)
    asked = await client.post(
        "/api/v1/benches/pilot/cases/retry/validate",
        json={"base": " main ", "reference": "solution/retry"},
    )
    assert asked.status_code == 200
    validation = asked.json()["cases"][0]["validation"]
    assert validation == {
        "id": VAL,
        "state": "pending",
        "base": "main",
        "reference": "solution/retry",
        "checked_at": validation["checked_at"],
        "hidden_sha": SHA,
    }
    sent = json.loads(updraft.requests[-1].content)
    assert sent == {
        "repository": "acme/sandbox",
        "issue": 17,
        "workflow": "build",
        "actor": "allen",
        "hiddenTests": {**HIDDEN, "sha": SHA, "expectedTotal": 8},
        "base": "main",
        "reference": "solution/retry",
        "retry": True,
    }
    assert updraft.requests[-1].headers["authorization"].startswith("AWS4-HMAC-SHA256")

    # Still running: kept pending, the resolved commits now known.
    updraft.validation = {"state": "pending", "base": "b" * 40, "reference": "c" * 40}
    pending = (await client.post("/api/v1/benches/pilot/cases/retry/validation/refresh")).json()
    assert pending["cases"][0]["validation"]["base"] == "b" * 40
    assert str(updraft.requests[-1].url).endswith(f"/api/benchmark/validations/{VAL}")

    result = {"status": "valid", "base": {"status": "failed"}, "reference": {"status": "passed"}}
    updraft.validation = {
        "state": "finished",
        "base": "b" * 40,
        "reference": "c" * 40,
        "result": result,
    }
    done = (await client.post("/api/v1/benches/pilot/cases/retry/validation/refresh")).json()
    assert done["cases"][0]["validation"]["state"] == "finished"
    assert done["cases"][0]["validation"]["result"] == result

    # Finished is final: Updraft is not asked again.
    calls = len(updraft.requests)
    again = (await client.post("/api/v1/benches/pilot/cases/retry/validation/refresh")).json()
    assert again["cases"][0]["validation"]["result"] == result and len(updraft.requests) == calls

    # Adding the case again (its tags) keeps its validation.
    retagged = await client.post(
        "/api/v1/benches/pilot/cases",
        json={
            "id": "retry",
            "issue": 17,
            "hidden_tests": {**HIDDEN, "expectedTotal": 8},
            "tags": ["x"],
        },
    )
    assert retagged.json()["cases"][0]["validation"]["result"] == result


async def test_only_a_case_with_counted_hidden_tests_is_validated(client, updraft):
    uncounted = {k: v for k, v in HIDDEN.items() if k != "expectedTotal"}
    await _bench_with_case(client, uncounted)
    await client.post("/api/v1/benches/pilot/cases", json={"id": "plain", "issue": 17})
    for case in ("retry", "plain"):
        refused = await client.post(
            f"/api/v1/benches/pilot/cases/{case}/validate",
            json={"base": "main", "reference": "fix"},
        )
        assert refused.status_code == 400
        assert "expected test count" in refused.json()["error"]["message"]
    missing = await client.post(
        "/api/v1/benches/pilot/cases/nope/validate", json={"base": "main", "reference": "fix"}
    )
    assert missing.status_code == 404
    not_yet = await client.post("/api/v1/benches/pilot/cases/retry/validation/refresh")
    assert not_yet.status_code == 400
    assert not [r for r in updraft.requests if "validations" in r.url.path]


@pytest.mark.parametrize("body", [{"base": "", "reference": "fix"}, {"base": "main"}])
async def test_a_validation_needs_two_refs(client, body):
    await _bench_with_case(client)
    assert (
        await client.post("/api/v1/benches/pilot/cases/retry/validate", json=body)
    ).status_code == 400


async def test_updraft_refusing_a_validation_says_why_and_changes_nothing(client, updraft):
    await _bench_with_case(client)
    updraft.answers = [httpx.Response(404, json={"disposition": "commit_not_found"})]
    refused = await client.post(
        "/api/v1/benches/pilot/cases/retry/validate", json={"base": "main", "reference": "gone"}
    )
    assert refused.status_code == 409
    error = refused.json()["error"]
    assert error["code"] == "updraft_refused"
    assert "isn't a branch, tag or commit" in error["message"]
    assert error["detail"] == {"status": 404, "disposition": "commit_not_found"}

    updraft.answers = [httpx.Response(418, json={"disposition": "teapot"})]
    odd = await client.post(
        "/api/v1/benches/pilot/cases/retry/validate", json={"base": "main", "reference": "fix"}
    )
    assert "Updraft refused it (teapot)" in odd.json()["error"]["message"]

    updraft.answers = [httpx.Response(503, json={})]
    down = await client.post(
        "/api/v1/benches/pilot/cases/retry/validate", json={"base": "main", "reference": "fix"}
    )
    assert down.status_code == 502

    updraft.answers = [httpx.Response(202, json={"validationId": "not-one"})]
    unnamed = await client.post(
        "/api/v1/benches/pilot/cases/retry/validate", json={"base": "main", "reference": "fix"}
    )
    assert unnamed.status_code == 502
    bench = (await client.get("/api/v1/benches/pilot")).json()
    assert "validation" not in bench["cases"][0]


def test_an_unreachable_updraft_is_an_upstream_error():
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    client = UpdraftClient(
        BASE,
        "us-east-1",
        credentials=lambda: Credentials("A", "S"),
        http=httpx.Client(transport=httpx.MockTransport(boom)),
    )
    with pytest.raises(bench_mod.UpdraftError, match="could not be reached"):
        client.validation(VAL)


# --------------------------------------------------------------------------- #
# The starting commit (#94, software-factory-cli #239)
# --------------------------------------------------------------------------- #

PINNED = "d" * 40


def test_a_case_can_be_pinned_to_a_commit_and_every_cell_is_dispatched_from_it():
    b = add_arm(bench(), "a", "flash", catalog())
    b = add_case(b, {"id": "c", "issue": 17, "base_sha": PINNED}, catalog())
    assert b["cases"][0]["base_sha"] == PINNED
    assert dispatch_body(b, b["cases"][0], "a", None)["baseSha"] == PINNED
    plain = add_case(b, {"id": "legacy", "issue": 17}, catalog())
    assert "baseSha" not in dispatch_body(plain, plain["cases"][1], "a", None)
    for bad in ("main", "D" * 40, "d" * 39, 7):
        with pytest.raises(BadRequestError, match="full commit SHA"):
            add_case(b, {"id": "x", "issue": 17, "base_sha": bad}, catalog())


def test_a_case_keeps_its_starting_commit():
    b = add_case(bench(), {"id": "c", "issue": 17, "base_sha": PINNED}, catalog())
    # Retagging without naming it keeps it; naming another is another case.
    retagged = add_case(b, {"id": "c", "issue": 17, "tags": ["x"]}, catalog())
    assert retagged["cases"][0]["base_sha"] == PINNED
    with pytest.raises(ConflictError, match="starts from another commit"):
        add_case(b, {"id": "c", "issue": 17, "base_sha": "e" * 40}, catalog())
    unpinned = add_case(bench(), {"id": "c", "issue": 17}, catalog())
    with pytest.raises(ConflictError, match="starts from another commit"):
        add_case(unpinned, {"id": "c", "issue": 17, "base_sha": PINNED}, catalog())


def test_a_pinned_case_is_validated_at_its_own_base_only():
    b = add_case(
        bench(), {"id": "c", "issue": 17, "hidden_tests": HIDDEN, "base_sha": PINNED}, catalog()
    )
    assert bench_mod.validation_body(b, "c", None, "fix")["base"] == PINNED
    assert bench_mod.validation_body(b, "c", PINNED, "fix")["base"] == PINNED
    with pytest.raises(BadRequestError, match="validate it at that commit"):
        bench_mod.validation_body(b, "c", "main", "fix")


async def test_a_valid_validation_pins_an_unpinned_case_not_yet_dispatched(client, updraft):
    await _bench_with_case(client)
    await client.post(
        "/api/v1/benches/pilot/cases/retry/validate", json={"base": "main", "reference": "fix"}
    )
    result = {"status": "valid", "base": {"status": "failed"}, "reference": {"status": "passed"}}
    updraft.validation = {
        "state": "finished",
        "base": PINNED,
        "reference": "c" * 40,
        "result": result,
    }
    done = (await client.post("/api/v1/benches/pilot/cases/retry/validation/refresh")).json()
    assert done["cases"][0]["base_sha"] == PINNED
    # Validating again is at that commit, whatever base is asked for.
    again = await client.post(
        "/api/v1/benches/pilot/cases/retry/validate", json={"base": "main", "reference": "fix"}
    )
    assert again.status_code == 400
    # Dispatched from it.
    await client.post("/api/v1/benches/pilot/arms", json={"name": "a", "agent": "flash"})
    await dispatch(client, "pilot", "p")
    sent = json.loads(updraft.requests[-1].content)
    assert sent["baseSha"] == PINNED and sent["benchmark"]["caseId"] == "retry"


@pytest.mark.parametrize("status", ["passes_on_base", "fails_on_reference", "error"])
async def test_only_a_valid_validation_pins(client, updraft, status):
    await _bench_with_case(client)
    await client.post(
        "/api/v1/benches/pilot/cases/retry/validate", json={"base": "main", "reference": "fix"}
    )
    result = {"status": status, "base": {"status": "failed"}, "reference": {"status": "failed"}}
    updraft.validation = {
        "state": "finished",
        "base": PINNED,
        "reference": "c" * 40,
        "result": result,
    }
    done = (await client.post("/api/v1/benches/pilot/cases/retry/validation/refresh")).json()
    assert done["cases"][0]["base_sha"] is None


async def test_a_case_already_dispatched_unpinned_is_not_pinned_afterwards(client, updraft):
    await _bench_with_case(client)
    await client.post("/api/v1/benches/pilot/arms", json={"name": "a", "agent": "flash"})
    await dispatch(client, "pilot", "p")
    await client.post(
        "/api/v1/benches/pilot/cases/retry/validate", json={"base": "main", "reference": "fix"}
    )
    result = {"status": "valid", "base": {"status": "failed"}, "reference": {"status": "passed"}}
    updraft.validation = {
        "state": "finished",
        "base": PINNED,
        "reference": "c" * 40,
        "result": result,
    }
    done = (await client.post("/api/v1/benches/pilot/cases/retry/validation/refresh")).json()
    # Its arms may have started anywhere: pinning now would not make them comparable.
    assert done["cases"][0]["base_sha"] is None
    assert done["cases"][0]["validation"]["result"]["status"] == "valid"


async def test_the_report_of_a_stored_bench_checks_each_job_against_its_cases_base(client, table):
    await client.post("/api/v1/benches", json={"run_id": "run-1", "workflow": "build"})
    await client.post("/api/v1/benches/run-1/arms", json={"name": "flash", "agent": "flash"})
    await client.post(
        "/api/v1/benches/run-1/cases", json={"id": "c1", "issue": 17, "base_sha": PINNED}
    )
    now = datetime.now(UTC)
    # Updraft before #239 ignores baseSha: the job says nothing of where it started.
    event = JobFinished.model_validate(
        bench_detail("c1", "flash", finishedAt=now.isoformat(), pinned=False)
    )
    AgentJobStore(table).put(event, received_at=now)
    report = (await client.get("/api/v1/agent-jobs/benchmarks/run-1")).json()
    case = report["cases"][0]
    assert case["base"] == {"planned": PINNED, "observed": [], "status": "mismatch"}
    assert case["results"]["flash"]["excluded_reason"] == "base_unverified"
    assert report["ranking_eligible"] is False


async def test_a_finished_valid_answer_from_the_first_request_pins_at_once(client, updraft):
    await _bench_with_case(client)
    result = {"status": "valid", "base": {"status": "failed"}, "reference": {"status": "passed"}}
    # The same suite and commits were validated before: Updraft answers finished at once.
    updraft.answers = [
        httpx.Response(
            200,
            json={
                "status": 200,
                "validationId": VAL,
                "state": "finished",
                "base": PINNED,
                "reference": "c" * 40,
                "result": result,
            },
        )
    ]
    asked = await client.post(
        "/api/v1/benches/pilot/cases/retry/validate", json={"base": "main", "reference": "fix"}
    )
    case = asked.json()["cases"][0]
    assert case["validation"]["state"] == "finished"
    assert case["base_sha"] == PINNED


async def test_dispatching_freezes_every_case_before_the_first_attempt(client, table, updraft):
    await _bench_with_case(client)
    await client.post("/api/v1/benches/pilot/arms", json={"name": "a", "agent": "flash"})
    # Updraft takes it, but its answer is lost: the cell looks refused here.
    updraft.answers = [httpx.Response(502), httpx.Response(502), httpx.Response(502)]
    await dispatch(client, "pilot", "p")
    bench = BenchStore(table).require("pilot")
    assert bench["frozen_cases"] == ["retry"]
    assert not bench_mod.case_dispatched(bench, BenchStore(table), "retry")
    # A valid result afterwards cannot pin it: an arm may have started anywhere.
    await client.post(
        "/api/v1/benches/pilot/cases/retry/validate", json={"base": "main", "reference": "fix"}
    )
    result = {"status": "valid", "base": {"status": "failed"}, "reference": {"status": "passed"}}
    updraft.validation = {
        "state": "finished",
        "base": PINNED,
        "reference": "c" * 40,
        "result": result,
    }
    done = (await client.post("/api/v1/benches/pilot/cases/retry/validation/refresh")).json()
    assert done["cases"][0]["base_sha"] is None
    # A frozen bench is not saved again on the next dispatch.
    version = BenchStore(table).require("pilot")["version"]
    await dispatch(client, "pilot", "q")
    assert BenchStore(table).require("pilot")["version"] == version


def _valid_case() -> dict[str, Any]:
    b = add_arm(bench(), "a", "flash", catalog())
    b = add_case(b, {"id": "c", "issue": 17, "hidden_tests": HIDDEN}, catalog())
    return b


def test_a_pin_saved_first_is_what_the_dispatch_sends():
    store = BenchStore(FakeTable())
    stale = store.create(_valid_case())
    # Validation pins the case after the dispatch read the bench, before it froze it.
    store.save(bench_mod.pin_base(stale, "c", PINNED), expected_version=stale["version"])
    frozen = bench_mod.freeze_cases(stale, store)
    assert frozen["frozen_cases"] == ["c"]
    assert frozen["cases"][0]["base_sha"] == PINNED
    sent = bench_mod.dispatch_body(frozen, frozen["cases"][0], "a", None)
    assert sent["baseSha"] == PINNED


def test_a_freeze_saved_first_stops_the_pin():
    table = FakeTable()
    store = BenchStore(table)
    created = store.create(_valid_case())
    answer = {
        "validationId": VAL,
        "state": "finished",
        "base": PINNED,
        "reference": "c" * 40,
        "result": {
            "status": "valid",
            "base": {"status": "failed"},
            "reference": {"status": "passed"},
        },
    }

    class Racing(BenchStore):
        """A dispatch freezes the bench between the validation's read and its save."""

        raced = False

        def save(self, bench_, *, expected_version):
            if not self.raced:
                self.raced = True
                bench_mod.freeze_cases(BenchStore(table).require("pilot"), BenchStore(table))
            return super().save(bench_, expected_version=expected_version)

    saved = bench_mod.save_validation(Racing(table), "pilot", "c", answer)
    assert created["version"] + 2 == saved["version"]  # the freeze, then the validation
    assert saved["frozen_cases"] == ["c"]
    assert saved["cases"][0]["base_sha"] is None
    assert saved["cases"][0]["validation"]["result"]["status"] == "valid"


def test_a_save_that_keeps_losing_gives_up():
    store = BenchStore(FakeTable())
    store.create(_valid_case())

    class Busy(BenchStore):
        def save(self, bench_, *, expected_version):
            raise ConflictError("changed")

    busy = Busy(store._table)
    with pytest.raises(ConflictError, match="kept changing while it was being dispatched"):
        bench_mod.freeze_cases(busy.require("pilot"), busy)
    with pytest.raises(ConflictError, match="kept changing while the validation"):
        bench_mod.save_validation(busy, "pilot", "c", {"validationId": VAL, "state": "pending"})


VAL_B = "val_BBBBBBBBBBBBBBBB"
VALID = {"status": "valid", "base": {"status": "failed"}, "reference": {"status": "passed"}}


def _with_validation(store: BenchStore, validation: dict[str, Any]) -> None:
    b = store.require("pilot")
    cases = [{**c, "validation": validation} if c["id"] == "c" else c for c in b["cases"]]
    store.save({**b, "cases": cases}, expected_version=b["version"])


def test_a_late_refresh_of_an_older_validation_is_dropped():
    store = BenchStore(FakeTable())
    store.create(_valid_case())
    # Validation B was started after A; A's refresh answers late, valid at an old base.
    _with_validation(store, {"id": VAL_B, "state": "pending", "base": "main", "reference": "fix"})
    late = {"validationId": VAL, "state": "finished", "base": "e" * 40, "result": VALID}
    kept = bench_mod.save_validation(store, "pilot", "c", late, refreshing=VAL)
    case = kept["cases"][0]
    assert case["validation"]["id"] == VAL_B and case["validation"]["state"] == "pending"
    assert case["base_sha"] is None


def test_a_finished_validation_never_goes_back_to_pending():
    store = BenchStore(FakeTable())
    store.create(_valid_case())
    done = {"id": VAL, "state": "finished", "base": PINNED, "reference": "c" * 40, "result": VALID}
    _with_validation(store, done)
    version = store.require("pilot")["version"]
    stale = {"validationId": VAL, "state": "pending", "base": PINNED}
    for kwargs in ({"refreshing": VAL}, {"prior": VAL}):
        kept = bench_mod.save_validation(store, "pilot", "c", stale, **kwargs)
        assert kept["cases"][0]["validation"]["result"] == VALID
    assert store.require("pilot")["version"] == version


def test_a_late_answer_to_a_request_does_not_replace_a_newer_one():
    store = BenchStore(FakeTable())
    store.create(_valid_case())
    # Asked with no validation on the case; meanwhile another request saved B.
    _with_validation(store, {"id": VAL_B, "state": "pending", "base": "main", "reference": "x"})
    late = {"validationId": VAL, "state": "finished", "base": "e" * 40, "result": VALID}
    with pytest.raises(ConflictError, match="Another validation of this case"):
        bench_mod.save_validation(store, "pilot", "c", late, {"base": "main"}, prior=None)
    assert store.require("pilot")["cases"][0]["validation"]["id"] == VAL_B


def test_a_request_for_a_base_the_case_was_pinned_away_from_is_refused():
    store = BenchStore(FakeTable())
    created = store.create(_valid_case())
    # Asked at main; meanwhile the case was pinned to PINNED.
    store.save(bench_mod.pin_base(created, "c", PINNED), expected_version=created["version"])
    answer = {"validationId": VAL, "state": "finished", "base": "e" * 40, "result": VALID}
    with pytest.raises(ConflictError, match="pinned to another base meanwhile"):
        bench_mod.save_validation(store, "pilot", "c", answer, {"base": "main"})
    assert store.require("pilot")["cases"][0]["base_sha"] == PINNED
    # Asked at the pinned base itself, it is kept.
    asked = {"validationId": VAL, "state": "pending", "base": PINNED}
    saved = bench_mod.save_validation(store, "pilot", "c", asked, {"base": PINNED})
    assert saved["cases"][0]["validation"]["id"] == VAL
