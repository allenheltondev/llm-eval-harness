"""Benches built in the app: the rules, storage, team runs, and the routes (#91)."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.agentjobs import benches as bench_mod
from nimbus.agentjobs.benches import (
    RUN_CLAIM_SECONDS,
    BenchStore,
    UpdraftClient,
    add_task,
    add_team,
    cell_key,
    cells,
    dispatch_body,
    new_bench,
    progress,
    run_bench,
    run_state_key,
    tag_summary,
)
from nimbus.agentjobs.preflight import cell_blocks, preflight
from nimbus.agentjobs.schemas import JobFinished
from nimbus.agentjobs.store import AgentJobStore
from nimbus.errors import (
    AppError,
    BadRequestError,
    ConflictError,
    NotFoundError,
    register_exception_handlers,
)
from nimbus.routers import agent_jobs, benches
from tests.fake_table import FakeTable
from tests.test_agentjobs_benchmark import bench_detail

BASE = "https://api.example/prod"
KEY = "upd_live_0123456789abcdef"
SHA = "a" * 40
OTHER = "c" * 40


def catalog(**overrides: Any) -> dict[str, Any]:
    body = {
        "status": 200,
        "repository": "acme/sandbox",
        "private": True,
        "configVersion": 7,
        "workflows": [
            {
                "id": "build",
                "builders": [{"name": "flash", "adapter": "vibe", "model": "mistral-5-0-flash"}],
                "actors": ["allen"],
            }
        ],
        "issues": [{"number": 17, "title": "Retry backoff"}],
        "issuesTruncated": False,
    }
    body.update(overrides)
    return body


def bench(**spec: Any) -> dict[str, Any]:
    return new_bench({"benchmark_id": "pilot", "workflow": "build", **spec}, catalog())


def full(**spec: Any) -> dict[str, Any]:
    b = add_team(add_team(bench(**spec), "flash-team"), "sonnet-team")
    return add_task(b, {"id": "retry", "issue": 17, "tags": ["ui"]})


# --------------------------------------------------------------------------- #
# Creating
# --------------------------------------------------------------------------- #


def test_a_new_bench_takes_the_catalogs_repository_and_its_only_actor():
    b = bench(trials=2)
    assert b == {
        "benchmark_id": "pilot",
        "repository": "acme/sandbox",
        "workflow": "build",
        "actor": "allen",
        "trials": 2,
        "teams": [],
        "tasks": [],
        "created_at": b["created_at"],
        "updated_at": b["created_at"],
        "version": 0,
        "transport": "team-runs",
    }


def test_a_new_bench_without_an_id_gets_one():
    b = new_bench({"workflow": "build"}, catalog())
    assert b["benchmark_id"].startswith("bench-") and bench_mod.ID.fullmatch(b["benchmark_id"])


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ({"workflow": "other"}, "not one of the repository's"),
        ({"workflow": "build", "benchmark_id": "no spaces"}, "benchmark_id must be"),
        ({"workflow": "build", "actor": "mallory"}, "allowed to dispatch"),
        ({"workflow": "build", "trials": 0}, "trials must be"),
        ({"workflow": "build", "trials": 21}, "trials must be"),
        ({"workflow": "build", "trials": True}, "trials must be"),
    ],
)
def test_a_bench_the_catalog_does_not_allow_is_refused(spec, message):
    with pytest.raises(BadRequestError, match=message):
        new_bench(spec, catalog())


def test_a_catalog_of_several_repositories_needs_one_named():
    several = catalog()
    del several["repository"]
    several["repositories"] = [{"repository": "acme/sandbox"}, {"repository": "acme/app"}]
    with pytest.raises(BadRequestError, match="several repositories") as raised:
        new_bench({"workflow": "build"}, several)
    assert raised.value.detail == {"repositories": ["acme/sandbox", "acme/app"]}


def test_with_several_allowed_actors_one_must_be_picked():
    two = catalog()
    two["workflows"][0]["actors"] = ["allen", "mallory"]
    with pytest.raises(BadRequestError, match="allowed to dispatch"):
        new_bench({"workflow": "build"}, two)
    assert new_bench({"workflow": "build", "actor": "mallory"}, two)["actor"] == "mallory"


# --------------------------------------------------------------------------- #
# Teams and tasks
# --------------------------------------------------------------------------- #


def test_a_team_is_added_once():
    b = add_team(bench(), "flash-team")
    assert b["teams"] == ["flash-team"]
    assert add_team(b, "flash-team") is b
    with pytest.raises(BadRequestError, match="team must be"):
        add_team(b, "no spaces")


def test_a_task_already_there_takes_new_tags_but_not_a_new_issue():
    b = add_task(bench(), {"id": "retry", "issue": 17, "tags": ["ui", "ui", "auth"]})
    assert b["tasks"] == [{"id": "retry", "issue": 17, "tags": ["ui", "auth"]}]
    retagged = add_task(b, {"id": "retry", "issue": 17, "tags": ["api"]})
    assert retagged["tasks"] == [{"id": "retry", "issue": 17, "tags": ["api"]}]
    with pytest.raises(ConflictError, match="another issue"):
        add_task(b, {"id": "retry", "issue": 18})
    # The same issue may be two tasks: it can run many times at once.
    twice = add_task(b, {"id": "retry-2", "issue": 17})
    assert [t["issue"] for t in twice["tasks"]] == [17, 17]


@pytest.mark.parametrize(
    ("task", "message"),
    [
        ({"id": "x", "issue": 0}, "issue must be"),
        ({"id": "x", "issue": "17"}, "issue must be"),
        ({"id": "a/b", "issue": 1}, "task id must be"),
        ({"id": "x", "issue": 1, "tags": ["no spaces"]}, "tags must be"),
        ({"id": "x", "issue": 1, "tags": [f"t{i}" for i in range(17)]}, "tags must be"),
    ],
)
def test_a_task_that_is_not_one_is_refused(task, message):
    with pytest.raises(BadRequestError, match=message):
        add_task(bench(), task)


def test_the_grid_stays_within_what_one_report_covers(monkeypatch):
    monkeypatch.setattr(bench_mod, "MAX_CELLS", 4)
    b = add_team(bench(trials=2), "a")
    b = add_task(b, {"id": "t1", "issue": 1})
    b = add_task(b, {"id": "t2", "issue": 2})
    with pytest.raises(BadRequestError, match="at most 4"):
        add_task(b, {"id": "t3", "issue": 3})
    with pytest.raises(BadRequestError, match="at most 4"):
        add_team(b, "b")


def test_each_task_and_trial_is_one_team_run_of_every_team():
    b = full()
    assert [(t["id"], team, n) for t, team, n in cells(b)] == [
        ("retry", "flash-team", 1),
        ("retry", "sonnet-team", 1),
    ]
    assert dispatch_body(b, b["tasks"][0], ["flash-team", "sonnet-team"], 1) == {
        "repository": "acme/sandbox",
        "issue": 17,
        "workflow": "build",
        "actor": "allen",
        "teams": ["flash-team", "sonnet-team"],
        "runKey": "pilot:retry:1",
        "tags": {"benchmarkId": "pilot", "taskId": "retry", "trial": 1},
    }
    pinned = dispatch_body(b, b["tasks"][0], ["flash-team"], 2, SHA)
    assert pinned["baseSha"] == SHA and pinned["tags"]["trial"] == 2


# --------------------------------------------------------------------------- #
# Updraft, keyed
# --------------------------------------------------------------------------- #


class FakeUpdraft:
    """Updraft's catalog and team runs, recording what each request carried. Each team
    starts once per run key, as Updraft's own idempotency does, and
    the first request of a run key pins its base: a later one naming
    another is refused with ``409 team_run_conflict``. That request pins the config too:
    a team is checked against the pools of the catalog as it was then, and one that cannot
    run refuses the whole request (``400 invalid_team``)."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.answers: list[httpx.Response] = []
        self.catalog = catalog()
        #: Teams to throttle (429) the next time they are asked for.
        self.throttle: set[str] = set()
        self.started: set[tuple[str, str]] = set()
        self.pins: dict[str, str] = {}
        self.base = SHA
        #: How many more jobs there is room for (``None``: no limit), and the teams whose
        #: own agents are full.
        self.room: int | None = None
        self.busy: set[str] = set()
        #: The catalog each pinned run keeps, and teams a workflow cannot run (and why).
        self.configs: dict[str, dict[str, Any]] = {}
        self.incompatible: dict[str, str] = {}
        #: How many answers to lose after the request was taken, and where the branch is
        #: once one is lost.
        #: The stack it names in its answers; one from before that names none.
        self.stack: str | None = None
        self.lose = 0
        self.advance: str | None = None

    @property
    def catalog(self) -> dict[str, Any] | None:
        return self._catalog

    @catalog.setter
    def catalog(self, value: dict[str, Any] | None) -> None:
        """Publish a config: each is a version of its own, and stays readable."""
        self.versions: dict[int, dict[str, Any]] = getattr(self, "versions", {})
        if value is not None and self.versions:
            value = {**value, "configVersion": max(self.versions) + 1}
        if value is not None:
            self.versions[value["configVersion"]] = value
        self._catalog = value

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json=self.catalog)
        if self.answers and not self.lose:
            return self.answers.pop(0)
        body = json.loads(request.content)
        tags = body["tags"]
        # Some tests of the client alone send a body with no run key.
        cell = (tags["benchmarkId"], tags["taskId"], tags.get("trial", 1))
        pin = body.get("runKey", ":".join(map(str, cell)))
        # Updraft's own check of a run key (software-factory-cli, team-runs/config.ts).
        assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}", pin)
        # Updraft makes a job's id from its run key and team; here a retry's says which it is.
        retry = re.search(r":(retry\d+)$", pin)
        suffix = f"-{retry.group(1)}" if retry else ""
        asked = body.get("configVersion")
        active = self.versions[asked] if asked is not None else self.catalog
        config = self.configs.get(pin, active) or {}
        if asked is not None and asked != config["configVersion"]:
            return httpx.Response(409, json={"disposition": "team_run_conflict"})
        pools = config.get("pools", config.get("teams"))
        for team in body["teams"]:
            found = next((p for p in pools or [] if p["name"] == team), {"agents": []})
            on = pools is None or any(a.get("enabled") is not False for a in found["agents"])
            message = self.incompatible.get(team) or (
                None
                if on
                else "A team must be a pool of the published config with an enabled agent"
            )
            if message:
                return httpx.Response(
                    400, json={"disposition": "invalid_team", "team": team, "message": message}
                )
        if pin in self.pins and body.get("baseSha") not in (None, self.pins[pin]):
            return httpx.Response(409, json={"disposition": "team_run_conflict"})
        base = self.pins.setdefault(pin, body.get("baseSha", self.base))
        self.configs.setdefault(pin, config)
        runs = []
        for team in body["teams"]:
            key, job_id = (pin, team), f"j-{team}{suffix}"
            if team in self.throttle:
                self.throttle.discard(team)
                runs.append({"team": team, "status": 429, "disposition": "throttled"})
            elif key in self.started:
                runs.append(
                    {"team": team, "status": 200, "disposition": "duplicate", "jobId": job_id}
                )
            elif team in self.busy or self.room == 0:
                reason = "agent_concurrency" if team in self.busy else "concurrent_jobs"
                runs.append(
                    {"team": team, "status": 429, "disposition": "throttled", "reason": reason}
                )
            else:
                self.room = None if self.room is None else self.room - 1
                self.started.add(key)
                runs.append(
                    {"team": team, "status": 202, "disposition": "launched", "jobId": job_id}
                )
        if self.lose:
            self.lose -= 1
            self.base = self.advance or self.base
            raise httpx.ReadTimeout("the answer was lost", request=request)
        return httpx.Response(
            200,
            json={
                "disposition": "dispatched",
                "baseSha": base,
                "runs": runs,
                **({"stack": self.stack} if self.stack else {}),
            },
        )

    def posts(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests if r.method == "POST"]

    def client(self, clock: Any = None, sleep: Any = None) -> UpdraftClient:
        return UpdraftClient(
            BASE,
            api_key=KEY,
            http=httpx.Client(transport=httpx.MockTransport(self.handler)),
            sleep=sleep or (lambda _: None),
            **({"clock": clock} if clock else {}),
        )


def _run(teams: list[str], task: str = "c", trial: int = 1) -> dict[str, Any]:
    return {"teams": teams, "tags": {"benchmarkId": "b", "taskId": task, "trial": trial}}


def test_the_catalog_and_each_team_run_carry_the_api_key():
    updraft = FakeUpdraft()
    client = updraft.client()
    assert client.catalog()["repository"] == "acme/sandbox"
    result = client.dispatch(_run(["t1"]))
    assert result["status"] == 200 and result["base_sha"] == SHA
    assert result["runs"] == [
        {"team": "t1", "status": 202, "disposition": "launched", "job_id": "j-t1"}
    ]
    get, post = updraft.requests
    assert str(get.url) == f"{BASE}/api/team-runs/catalog"
    client.catalog("acme/sandbox")
    assert (
        str(updraft.requests[-1].url) == f"{BASE}/api/team-runs/catalog?repository=acme%2Fsandbox"
    )
    assert str(post.url) == f"{BASE}/api/team-runs"
    for request in (get, post):
        assert request.headers["x-api-key"] == KEY
        assert "authorization" not in request.headers


def test_throttled_teams_are_sent_again_alone_from_the_same_base():
    updraft = FakeUpdraft()
    updraft.throttle = {"t2"}
    result = updraft.client().dispatch(_run(["t1", "t2"]))
    assert [(r["team"], r["status"]) for r in result["runs"]] == [("t1", 202), ("t2", 202)]
    first, again = updraft.posts()
    assert first["teams"] == ["t1", "t2"] and "baseSha" not in first
    assert again["teams"] == ["t2"] and again["baseSha"] == SHA


def test_a_throttle_or_a_5xx_is_retried_and_a_refusal_is_not():
    updraft = FakeUpdraft()
    updraft.answers = [httpx.Response(429), httpx.Response(503)]
    assert updraft.client().dispatch(_run(["t1"]))["status"] == 200
    assert len(updraft.requests) == 3

    refused = FakeUpdraft()
    refused.answers = [httpx.Response(400, json={"disposition": "invalid_team", "team": "nope"})]
    answer = refused.client().dispatch(_run(["nope"]))
    assert (answer["status"], answer["disposition"], answer["team"]) == (
        400,
        "invalid_team",
        "nope",
    )
    assert answer["runs"] == [] and len(refused.requests) == 1


def test_a_catalog_updraft_will_not_give_is_an_upstream_error():
    client = UpdraftClient(
        BASE,
        api_key=KEY,
        http=httpx.Client(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(404, json={"disposition": "team_runs_unavailable"})
            )
        ),
    )
    with pytest.raises(bench_mod.UpdraftError) as raised:
        client.catalog()
    assert raised.value.detail == {"status": 404, "disposition": "team_runs_unavailable"}


def test_an_unreachable_updraft_is_an_upstream_error():
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    client = UpdraftClient(
        BASE, api_key=KEY, http=httpx.Client(transport=httpx.MockTransport(boom))
    )
    with pytest.raises(bench_mod.UpdraftError, match="could not be reached"):
        client.catalog()
    assert client.dispatch(_run(["t1"]))["disposition"] == "unreachable"


# --------------------------------------------------------------------------- #
# Storage and running
# --------------------------------------------------------------------------- #


def test_a_bench_is_stored_once_and_saved_only_from_the_version_read():
    store = BenchStore(FakeTable())
    b = store.create(bench())
    assert store.get("pilot") == b
    with pytest.raises(ConflictError, match="already exists"):
        store.create(bench())
    saved = store.save(add_team(b, "a"), expected_version=0)
    assert saved["version"] == 1 and store.get("pilot")["teams"] == ["a"]
    with pytest.raises(ConflictError, match="changed while"):
        store.save(add_team(b, "b"), expected_version=0)
    assert [x["benchmark_id"] for x in store.list()] == ["pilot"]
    with pytest.raises(NotFoundError):
        store.require("nope")


def test_running_sends_one_request_per_task_and_trial_and_only_what_is_left():
    store = BenchStore(FakeTable())
    b = add_task(full(trials=2), {"id": "more", "issue": 18})
    store.create(b)
    updraft = FakeUpdraft()

    first = run_bench(b, store, updraft.client(), batch=3)
    # Three of the four task x trial requests, each of both teams.
    assert len(updraft.posts()) == 3 and len(first["sent"]) == 6
    assert first["remaining"] == 2 and first["total"] == 8
    assert progress(b, store) == {"dispatched": 6, "refused": 0, "unsent": 2}
    # Every request of one task starts from the commit the first one was answered with,
    # even once the branch has moved on.
    updraft.base = OTHER
    run_bench(b, store, updraft.client())
    bases = [(p["tags"]["taskId"], p.get("baseSha") or "") for p in updraft.posts()]
    assert sorted(bases) == [("more", ""), ("more", SHA), ("retry", ""), ("retry", SHA)]
    assert progress(b, store)["dispatched"] == 8
    assert run_bench(b, store, updraft.client())["sent"] == []

    # Appending a team sends it every task and trial, and only that, from each task's base.
    b = add_team(b, "nano-team")
    before = len(updraft.posts())
    appended = run_bench(b, store, updraft.client())
    new = updraft.posts()[before:]
    assert all(p["teams"] == ["nano-team"] for p in new) and len(new) == 4
    assert {p["baseSha"] for p in new} == {SHA}
    assert len(appended["sent"]) == 4


def test_a_bench_dispatched_through_the_retired_routes_is_not_sent_again():
    """Updraft named a benchmark job, and pinned its commit, under other keys before team
    runs: it would not answer `duplicate`, and every job would start a second time."""
    table = FakeTable()
    store = BenchStore(table)
    b = full(trials=2)
    store.create(b)
    updraft = FakeUpdraft()
    run_bench(b, store, updraft.client(), batch=1)
    sent = len(updraft.posts())
    assert all(cell["transport"] == "team-runs" for cell in store.cells(b["benchmark_id"]).values())

    # The same bench as an earlier Nimbus left it: its cells name no transport.
    for key, cell in store.cells(b["benchmark_id"]).items():
        legacy = {k: v for k, v in cell.items() if k != "transport"}
        table.put_item(
            Item={
                "pk": bench_mod.bench_key(b["benchmark_id"]),
                "sk": key,
                "result": json.dumps(legacy),
            }
        )
    with pytest.raises(ConflictError) as refused:
        run_bench(b, store, updraft.client())
    assert "under a new benchmark id" in str(refused.value)
    assert refused.value.detail["reason"] == "legacy_transport"
    # Refused before anything was sent.
    assert len(updraft.posts()) == sent


def test_a_bench_from_before_team_runs_with_nothing_on_record_is_not_sent():
    """An earlier Nimbus recorded a cell only once Updraft had answered. A run of it cut
    short left no cells though Updraft took requests, so a bench that does not carry the
    mark it is now created with is refused, whatever its cells say."""
    b = full(trials=2)
    assert b["transport"] == "team-runs"
    legacy = {k: v for k, v in b.items() if k != "transport"}
    store = BenchStore(FakeTable())
    store.create(legacy)
    updraft = FakeUpdraft()
    with pytest.raises(ConflictError) as refused:
        run_bench(store.require(legacy["benchmark_id"]), store, updraft.client())
    assert refused.value.detail["reason"] == "legacy_transport"
    assert updraft.posts() == []
    # One whose only cell is a plain refusal from back then is no different.
    store._table.put_item(
        Item={
            "pk": bench_mod.bench_key(b["benchmark_id"]),
            "sk": bench_mod.cell_key(b["tasks"][0]["id"], b["teams"][0], 1),
            "result": json.dumps({"status": 400, "disposition": "invalid_team"}),
        }
    )
    with pytest.raises(ConflictError):
        run_bench(b, store, updraft.client())
    assert updraft.posts() == []


def test_a_refusal_of_the_whole_request_is_recorded_for_each_team_and_tried_again():
    store = BenchStore(FakeTable())
    b = full()
    store.create(b)
    updraft = FakeUpdraft()
    updraft.answers = [httpx.Response(409, json={"disposition": "issue_needs_team_run_label"})]
    refused = run_bench(b, store, updraft.client())
    assert [(r["team"], r["disposition"]) for r in refused["refused"]] == [
        ("flash-team", "issue_needs_team_run_label"),
        ("sonnet-team", "issue_needs_team_run_label"),
    ]
    assert progress(b, store) == {"dispatched": 0, "refused": 2, "unsent": 0}
    again = run_bench(b, store, updraft.client())
    assert len(again["sent"]) == 2 and progress(b, store)["refused"] == 0


def test_a_trial_taken_unheard_holds_its_task_until_a_replay_names_the_base():
    store = BenchStore(FakeTable())
    b = full(trials=3)
    store.create(b)
    updraft = FakeUpdraft()
    # Updraft takes trial 1 (pinned to SHA), every answer is lost, and the branch moves on.
    updraft.lose, updraft.advance = 99, OTHER
    first = run_bench(b, store, updraft.client(), pass_id="p1")
    assert {p["tags"]["trial"] for p in updraft.posts()} == {1}
    assert [r["disposition"] for r in first["refused"]] == ["unreachable", "unreachable"]
    assert first["held"] == 4 and first["remaining"] == 0
    # The same pass, and any batch, keeps the other trials held.
    again = run_bench(b, store, updraft.client(), pass_id="p1", batch=1)
    assert (again["sent"], again["refused"], again["held"]) == ([], [], 4)

    # A replay that is throttled on every attempt says nothing of the first request: the
    # task stays held.
    updraft.lose = 0
    updraft.answers = [httpx.Response(429, json={"disposition": "throttled"})] * 3
    throttled = run_bench(b, store, updraft.client(), pass_id="p2")
    assert [r["status"] for r in throttled["refused"]] == [429, 429]
    assert throttled["held"] == 4 and throttled["sent"] == []
    # Nor does one whose first attempt goes unanswered and whose retries are throttled.
    updraft.lose = 1
    updraft.answers = [httpx.Response(429, json={"disposition": "throttled"})] * 2
    retried = run_bench(b, store, updraft.client(), pass_id="p3")
    assert [r["status"] for r in retried["refused"]] == [429, 429]
    assert retried["held"] == 4
    assert {p["tags"]["trial"] for p in updraft.posts()} == {1}

    before = len(updraft.posts())
    resumed = run_bench(b, store, updraft.client(), pass_id="p4")
    replay, *rest = updraft.posts()[before:]
    # The replay carries the same tags and no base, so Updraft answers with its pin.
    assert replay["tags"]["trial"] == 1 and "baseSha" not in replay
    assert [(p["tags"]["trial"], p["baseSha"]) for p in rest] == [(2, SHA), (3, SHA)]
    assert len(resumed["sent"]) == 6 and resumed["refused"] == [] and resumed["held"] == 0
    assert set(updraft.pins.values()) == {SHA}
    assert progress(b, store) == {"dispatched": 6, "refused": 0, "unsent": 0}


def test_a_lost_answer_does_not_hold_a_task_whose_base_is_known():
    store = BenchStore(FakeTable())
    b = full(trials=2)
    store.create(b)
    updraft = FakeUpdraft()
    run_bench(b, store, updraft.client(), batch=1)
    updraft.lose = 99
    lost = run_bench(b, store, updraft.client())
    assert lost["held"] == 0 and all(p.get("baseSha") == SHA for p in updraft.posts()[1:])
    updraft.lose = 0
    assert len(run_bench(b, store, updraft.client())["sent"]) == 2


def _tasks(b: dict[str, Any], n: int) -> dict[str, Any]:
    for i in range(n):
        b = add_task(b, {"id": f"c{i}", "issue": 100 + i})
    return b


def test_a_pass_tries_each_cell_once_so_refusals_never_block_the_cells_after_them():
    store = BenchStore(FakeTable())
    b = _tasks(add_team(bench(), "a"), 5)
    store.create(b)
    updraft = FakeUpdraft()
    # The first two requests are refused; a later call in the pass reaches the rest.
    updraft.answers = [httpx.Response(409, json={"disposition": "nope"}) for _ in range(2)]
    client = updraft.client()
    first = run_bench(b, store, client, batch=2, pass_id="p1")
    assert len(first["refused"]) == 2 and first["remaining"] == 3
    second = run_bench(b, store, client, batch=2, pass_id="p1")
    assert [r["task_id"] for r in second["sent"]] == ["c2", "c3"]
    third = run_bench(b, store, client, batch=2, pass_id="p1")
    assert [r["task_id"] for r in third["sent"]] == ["c4"] and third["remaining"] == 0
    assert len(updraft.requests) == 5

    # A new pass tries the refused cells again, after any never sent.
    b = add_task(b, {"id": "late", "issue": 99})
    again = run_bench(b, store, client, batch=1, pass_id="p2")
    assert [r["task_id"] for r in again["sent"]] == ["late"] and again["remaining"] == 2
    rest = run_bench(b, store, client, pass_id="p2")
    assert sorted(r["task_id"] for r in rest["sent"]) == ["c0", "c1"]
    assert progress(b, store) == {"dispatched": 6, "refused": 0, "unsent": 0}


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def test_no_request_starts_after_the_budget_and_the_rest_wait_for_the_next_call(
    monkeypatch: pytest.MonkeyPatch,
):
    store = BenchStore(FakeTable())
    b = _tasks(add_team(bench(), "a"), 4)
    store.create(b)
    clock = Clock()
    updraft = FakeUpdraft()

    def slow(request: httpx.Request) -> httpx.Response:
        clock.now += 8.0  # each answer takes 8 seconds
        return FakeUpdraft.handler(updraft, request)

    client = UpdraftClient(
        BASE,
        api_key=KEY,
        http=httpx.Client(transport=httpx.MockTransport(slow)),
        clock=clock,
    )
    monkeypatch.setattr(bench_mod, "DISPATCH_CONCURRENCY", 1)
    first = run_bench(b, store, client, budget=20.0, pass_id="p")
    # Requests start at 0, 8 and 16 seconds; the fourth would start at 24 and waits.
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
        api_key=KEY,
        http=httpx.Client(transport=httpx.MockTransport(down)),
        sleep=clock.sleep,
        clock=clock,
    )
    # 2s, wait 1s, 2s (at 5s), then a 3s wait would pass the 6s deadline.
    assert client.dispatch(_run(["t"]), deadline=6.0)["status"] == 503
    assert timeouts == [6.0, 3.0]
    # With no deadline every retry is made, each attempt capped.
    timeouts.clear()
    client.dispatch(_run(["t"]))
    assert timeouts == [bench_mod.DISPATCH_ATTEMPT_SECONDS] * 3


def _wide(tasks: int, trials: int = 1) -> tuple[dict[str, Any], BenchStore]:
    b = {**full(), "trials": trials}
    b["tasks"] = [{**b["tasks"][0], "id": f"t{n}", "issue": n + 1} for n in range(tasks)]
    store = BenchStore(FakeTable())
    store.create(b)
    return b, store


def test_until_full_stops_when_updraft_is_and_one_pass_starts_every_cell():
    b, store = _wide(30, trials=2)
    updraft = FakeUpdraft()
    started = 0
    for _ in range(40):
        updraft.room, before = 5, len(updraft.requests)
        answer = run_bench(b, store, updraft.client(), pass_id="p", until_full=True)
        assert answer["refused"] == []
        started += len(answer["sent"])
        assert answer["remaining"] == 120 - started
        if not answer["remaining"]:
            break
        assert answer["capacity"] == {"reason": "concurrent_jobs", "jobs": 120 - started}
        # Requests already on their way when it filled up, never the whole bench.
        assert len(updraft.requests) - before <= 5 + bench_mod.DISPATCH_CONCURRENCY
    assert started == 120 == len(updraft.started) and "capacity" not in answer


def test_until_full_leaves_out_a_team_whose_agents_are_full_and_sends_the_rest():
    b, store = _wide(60)
    updraft = FakeUpdraft()
    updraft.busy = {"flash-team"}
    answer = run_bench(b, store, updraft.client(), pass_id="p", until_full=True)
    assert {r["team"] for r in answer["sent"]} == {"sonnet-team"} and len(answer["sent"]) == 60
    assert answer["capacity"] == {"reason": "agent_concurrency", "jobs": 60}
    assert sum("flash-team" in p["teams"] for p in updraft.posts()) <= (
        bench_mod.DISPATCH_CONCURRENCY
    )
    updraft.busy = set()
    assert len(run_bench(b, store, updraft.client(), pass_id="p", until_full=True)["sent"]) == 60


def test_until_full_waits_for_a_job_another_request_is_starting():
    b, store = _wide(1)
    updraft = FakeUpdraft()
    run = {"status": 409, "disposition": "team_run_in_progress"}
    runs = [{"team": team, **run} for team in b["teams"]]
    updraft.answers = [
        httpx.Response(200, json={"disposition": "dispatched", "baseSha": SHA, "runs": runs})
    ]
    first = run_bench(b, store, updraft.client(), pass_id="p", until_full=True)
    assert first["refused"] == [] and first["capacity"] == {"reason": None, "jobs": 2}
    again = run_bench(b, store, updraft.client(), pass_id="p", until_full=True)
    assert len(again["sent"]) == 2 and again["remaining"] == 0


def test_a_dispatch_records_the_stack_updraft_names():
    b, store = _wide(2)
    updraft = FakeUpdraft()
    updraft.room = 1
    updraft.stack = "updraft-cloud"
    run_bench(b, store, updraft.client(), pass_id="p", until_full=True)
    assert store.source(b["benchmark_id"]) == "updraft-cloud"
    # What goes to another Updraft afterwards says that it will not count.
    updraft.room, updraft.stack = None, "updraft-staging"
    later = run_bench(b, store, updraft.client(), pass_id="p", until_full=True)
    assert store.source(b["benchmark_id"]) == "updraft-cloud"
    assert later["sent"] and all("will not count" in each["message"] for each in later["sent"])


@pytest.mark.parametrize("stack", [None, 7, "", "not a stack"])
def test_a_dispatch_that_names_no_stack_records_none(stack):
    b, store = _wide(1)
    updraft = FakeUpdraft()
    updraft.stack = stack
    assert run_bench(b, store, updraft.client(), pass_id="p", until_full=True)["sent"]
    assert store.source(b["benchmark_id"]) is None


def test_until_full_keeps_a_waiting_run_on_the_config_it_was_pinned_to():
    b, store = _wide(1)
    updraft = FakeUpdraft()
    updraft.room = 1
    before = updraft.catalog
    run_bench(b, store, updraft.client(), pass_id="p", until_full=True, catalog=before)
    # Published while a job waits: Updraft refuses the run under any other version.
    updraft.room, updraft.catalog = None, dict(before)
    assert updraft.catalog["configVersion"] != before["configVersion"]
    answer = run_bench(
        b, store, updraft.client(), pass_id="p", until_full=True, catalog=updraft.catalog
    )
    assert len(answer["sent"]) == 1 and answer["remaining"] == 0
    assert {p["configVersion"] for p in updraft.posts()} == {before["configVersion"]}


@pytest.mark.parametrize("lost", ["503", "unreachable"])
def test_until_full_waits_out_an_outage_before_and_after_the_base_is_known(lost):
    b, store = _wide(2, trials=2)
    updraft = FakeUpdraft()
    handler, down = updraft.handler, True

    def flaky(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and down:
            updraft.requests.append(request)
            if lost == "503":
                return httpx.Response(503)
            raise httpx.ConnectError("no route", request=request)
        return handler(request)

    updraft.handler = flaky
    unknown = run_bench(b, store, updraft.client(), pass_id="p", until_full=True)
    assert unknown["refused"] == [] and unknown["sent"] == []
    assert unknown["capacity"]["reason"] == "updraft_unavailable"
    down, updraft.room = False, 1
    assert len(run_bench(b, store, updraft.client(), pass_id="p", until_full=True)["sent"]) == 1
    down = True
    known = run_bench(b, store, updraft.client(), pass_id="p", until_full=True)
    # A task whose base the second pass never heard is held behind its replay; whether it did
    # is up to which task's request came first.
    assert known["refused"] == [] and known["remaining"] + known["held"] == 7
    down, updraft.room = False, None
    last = run_bench(b, store, updraft.client(), pass_id="p", until_full=True)
    assert len(last["sent"]) == 7 and (last["remaining"], last["held"]) == (0, 0)
    assert "capacity" not in last and len(updraft.started) == 8


def test_until_full_still_tries_a_refused_cell_once_a_pass():
    b, store = _wide(1)
    updraft = FakeUpdraft()
    updraft.answers = [httpx.Response(409, json={"disposition": "issue_needs_team_run_label"})]
    first = run_bench(b, store, updraft.client(), pass_id="p", until_full=True)
    assert len(first["refused"]) == 2 and first["remaining"] == 0
    run_bench(b, store, updraft.client(), pass_id="p", until_full=True)
    assert len(updraft.requests) == 1


def test_a_bench_without_teams_or_tasks_does_not_run():
    with pytest.raises(BadRequestError, match="at least one team"):
        run_bench(bench(), BenchStore(FakeTable()), FakeUpdraft().client())


def test_the_cell_key_names_the_team_and_trial():
    assert cell_key("c", "a", 3) == "CELL#c#a#3"


# --------------------------------------------------------------------------- #
# Tags
# --------------------------------------------------------------------------- #


def test_tags_count_success_and_merge_readiness_the_report_counted():
    report = {
        "arms": ["a"],
        "tasks": [
            {"task_id": "c1", "results": {"a": {"outcome": "success", "merge_ready": True}}},
            {"task_id": "c2", "results": {"a": {"outcome": "failure", "merge_ready": False}}},
            {"task_id": "c3", "results": {"a": {"outcome": "success", "merge_ready": None}}},
            {
                "task_id": "c4",
                "results": {
                    "a": {
                        "outcome": "pending",
                        "trials": [
                            {"outcome": "success", "merge_ready": False},
                            {"outcome": "pending"},
                        ],
                    }
                },
            },
        ],
    }
    tags = tag_summary(report, {"c1": ["ui"], "c2": ["ui"], "c3": ["ui"], "c4": ["auth"]})
    ui = tags["ui"]["arms"]["a"]
    assert tags["ui"]["tasks"] == 3
    assert (ui["success_rate"]["successes"], ui["success_rate"]["trials"]) == (2, 3)
    assert (ui["merge_ready_rate"]["successes"], ui["merge_ready_rate"]["trials"]) == (1, 2)
    auth = tags["auth"]["arms"]["a"]
    assert auth["merge_ready_rate"]["trials"] == 1 and auth["success_rate"]["trials"] == 1
    empty = tag_summary({"arms": ["a"], "tasks": [{"task_id": "x", "results": {}}]}, {"x": ["t"]})
    assert empty["t"]["arms"]["a"] == {
        "success_rate": None,
        "merge_ready_rate": None,
        "hidden_test_pass_rate": None,
    }
    graded = {
        "arms": ["a"],
        "tasks": [
            {
                "task_id": "g1",
                "results": {"a": {"outcome": "success", "hidden_tests_passed": True}},
            },
            {
                "task_id": "g2",
                "results": {"a": {"outcome": "success", "hidden_tests_passed": False}},
            },
            {
                "task_id": "g3",
                "results": {"a": {"outcome": "failure", "hidden_tests_passed": None}},
            },
        ],
    }
    hidden = tag_summary(graded, {"g1": ["t"], "g2": ["t"], "g3": ["t"]})["t"]["arms"]["a"]
    assert (
        hidden["hidden_test_pass_rate"]["successes"],
        hidden["hidden_test_pass_rate"]["trials"],
    ) == (1, 2)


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


async def dispatch(client: httpx.AsyncClient, benchmark_id: str, pass_id: str) -> httpx.Response:
    return await client.post(f"/api/v1/benches/{benchmark_id}/dispatch", json={"pass": pass_id})


async def test_a_bench_is_built_appended_to_and_run_through_the_api(client, table):
    assert (await client.get("/api/v1/benchmark-catalog")).json()["repository"] == "acme/sandbox"

    created = await client.post(
        "/api/v1/benches", json={"benchmark_id": "pilot", "workflow": "build"}
    )
    assert created.status_code == 201
    assert created.json()["progress"] == {"dispatched": 0, "refused": 0, "unsent": 0}
    assert (
        await client.post("/api/v1/benches", json={"benchmark_id": "pilot", "workflow": "build"})
    ).status_code == 409

    await client.post("/api/v1/benches/pilot/teams", json={"name": "flash-team"})
    same = await client.post("/api/v1/benches/pilot/teams", json={"name": "flash-team"})
    assert same.json()["version"] == 1 and same.json()["teams"] == ["flash-team"]
    task = await client.post(
        "/api/v1/benches/pilot/tasks", json={"id": "retry", "issue": 17, "tags": ["ui"]}
    )
    assert task.json()["progress"]["unsent"] == 1
    assert (
        await client.post("/api/v1/benches/pilot/teams", json={"name": "no spaces"})
    ).status_code == 400
    checked = (await client.post("/api/v1/benches/pilot/preflight")).json()
    assert checked["ready"] is True and checked["cells"]["to_send"] == 1

    bad = await client.post("/api/v1/benches/pilot/dispatch", json={"pass": "no spaces"})
    assert bad.status_code == 400
    ran = (await dispatch(client, "pilot", "p-1")).json()
    assert (len(ran["sent"]), ran["remaining"]) == (1, 0)
    assert (await client.get("/api/v1/benches/pilot")).json()["progress"]["dispatched"] == 1
    assert [b["benchmark_id"] for b in (await client.get("/api/v1/benches")).json()["items"]] == [
        "pilot"
    ]
    assert (await client.get("/api/v1/benches/nope")).status_code == 404

    # The run list has the bench before any job finished, and the report knows its cells.
    runs = (await client.get("/api/v1/agent-jobs/benchmarks")).json()["items"]
    assert runs == [
        {
            "benchmark_id": "pilot",
            "arms": ["flash-team"],
            "task_count": 1,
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
    assert report["tags"]["ui"]["tasks"] == 1


async def test_a_waiting_cell_survives_an_updraft_outage_in_the_same_pass(client, table, updraft):
    """429, then 503 through every short retry, then room: through the dispatch route."""
    await client.post("/api/v1/benches", json={"benchmark_id": "pilot", "workflow": "build"})
    await client.post("/api/v1/benches/pilot/teams", json={"name": "flash-team"})
    await client.post("/api/v1/benches/pilot/tasks", json={"id": "retry", "issue": 17})
    body = {"pass": "p-1", "until_full": True}

    async def send() -> dict[str, Any]:
        return (await client.post("/api/v1/benches/pilot/dispatch", json=body)).json()

    updraft.room = 0
    throttled = await send()
    assert throttled["capacity"] == {"reason": "concurrent_jobs", "jobs": 1}

    updraft.room, updraft.base = None, "b" * 40
    updraft.answers = [httpx.Response(503)] * 3
    out = await send()
    assert updraft.answers == [] and out["refused"] == []
    assert out["remaining"] == 1
    assert out["capacity"] == {"reason": "updraft_unavailable", "jobs": 1}
    cell = BenchStore(table).cells("pilot")[cell_key("retry", "flash-team", 1)]
    assert cell["base_sha"] == SHA

    started = await send()
    assert len(started["sent"]) == 1 and started["remaining"] == 0
    first, *later = updraft.posts()
    assert {p["baseSha"] for p in later} == {SHA}
    assert {(p["runKey"], p["configVersion"]) for p in later} == {
        (first["runKey"], first["configVersion"])
    }


async def test_the_report_of_a_stored_bench_counts_its_finished_jobs_and_tags(client, table):
    await client.post("/api/v1/benches", json={"benchmark_id": "run-1", "workflow": "build"})
    await client.post("/api/v1/benches/run-1/teams", json={"name": "flash"})
    await client.post("/api/v1/benches/run-1/tasks", json={"id": "c1", "issue": 17, "tags": ["ui"]})
    await client.post("/api/v1/benches/run-1/tasks", json={"id": "c2", "issue": 17})
    # Finished now: the report reads from the bench's creation, not the last 30 days.
    now = datetime.now(UTC)
    event = JobFinished.model_validate(bench_detail("c1", "flash", finishedAt=now.isoformat()))
    AgentJobStore(table).put(event, received_at=now)

    report = (await client.get("/api/v1/agent-jobs/benchmarks/run-1")).json()
    assert [t["task_id"] for t in report["tasks"]] == ["c1", "c2"]
    assert report["pending"] == 1
    assert report["tags"]["ui"]["arms"]["flash"]["success_rate"]["trials"] == 1
    runs = (await client.get("/api/v1/agent-jobs/benchmarks")).json()["items"]
    assert runs[0]["stored"] is True and runs[0]["jobs"] == 1


def pool(name: str, *enabled: bool | None) -> dict[str, Any]:
    """A catalog pool with an agent per flag; ``None`` leaves ``enabled`` out."""
    return {
        "name": name,
        "agents": [
            {"name": f"{name}-{i}", **({} if flag is None else {"enabled": flag})}
            for i, flag in enumerate(enabled)
        ],
    }


async def test_only_a_team_updraft_would_run_can_be_added(client, updraft):
    updraft.catalog = catalog(
        teams=[
            pool("all", True, True),
            pool("some", False, True),
            pool("off", False, False),
            pool("empty"),
            pool("old", None),
        ]
    )
    await client.post("/api/v1/benches", json={"benchmark_id": "pilot", "workflow": "build"})
    for name in ("all", "some", "old"):
        added = await client.post("/api/v1/benches/pilot/teams", json={"name": name})
        assert added.status_code == 200, added.text
    for name, code, message in (
        (
            "off",
            "team_no_enabled_agent",
            "off: no enabled agent in Updraft (disabled: off-0, off-1)",
        ),
        ("empty", "team_no_enabled_agent", "empty: no enabled agent in Updraft (the pool has no"),
        ("nope", "team_unknown", "nope: not a pool in Updraft's catalog"),
    ):
        refused = await client.post("/api/v1/benches/pilot/teams", json={"name": name})
        error = refused.json()["error"]
        assert refused.status_code == 400 and message in error["message"]
        assert error["detail"] == {"teams": [{"team": name, "code": code}]}
    stored = (await client.get("/api/v1/benches/pilot")).json()
    assert stored["teams"] == ["all", "some", "old"]


async def test_a_team_disabled_or_removed_since_is_never_sent_and_the_others_are(client, updraft):
    on = [pool("all", True), pool("some", False, True), pool("old", None)]
    updraft.catalog = catalog(teams=[*on, pool("off", True), pool("gone", True)])
    await client.post("/api/v1/benches", json={"benchmark_id": "pilot", "workflow": "build"})
    for name in ("all", "off", "some", "gone", "old"):
        await client.post("/api/v1/benches/pilot/teams", json={"name": name})
    await client.post("/api/v1/benches/pilot/tasks", json={"id": "retry", "issue": 17})

    updraft.catalog = catalog(teams=[*on, pool("off", False)])
    checked = (await client.post("/api/v1/benches/pilot/preflight")).json()
    assert [(b["code"], b["subjects"]) for b in checked["blockers"]] == [
        ("team_unknown", ["gone"]),
        ("team_no_enabled_agent", ["off"]),
    ]
    assert checked["blocked_cells"] == 2
    ran = (await dispatch(client, "pilot", "p-1")).json()
    # Naming either would have had Updraft refuse the whole request.
    assert [body["teams"] for body in updraft.posts()] == [["all", "some", "old"]]
    assert [(c["team"], c["reasons"][0]["code"]) for c in ran["blocked"]] == [
        ("off", "team_no_enabled_agent"),
        ("gone", "team_unknown"),
    ]
    assert ran["refused"] == [] and ran["remaining"] == 0

    assert all("needs a new benchmark" in c["reasons"][0]["message"] for c in ran["blocked"])

    # Enabled again, it still cannot join: Updraft keeps the config the run started with.
    updraft.catalog = catalog(teams=[*on, pool("off", True), pool("gone", True)])
    again = (await dispatch(client, "pilot", "p-2")).json()
    assert again["sent"] == [] and "blocked" not in again
    assert [(c["team"], c["disposition"]) for c in again["refused"]] == [
        ("off", "invalid_team"),
        ("gone", "invalid_team"),
    ]
    assert all("run the team in a new benchmark" in c["message"] for c in again["refused"])
    checked = (await client.post("/api/v1/benches/pilot/preflight")).json()
    (needed,) = [w for w in checked["warnings"] if w["code"] == "new_benchmark_needed"]
    assert needed["subjects"] == ["gone", "off"] and "retry x off #1" in needed["message"]
    # A new benchmark is a new run, on the config as it is now.
    await client.post("/api/v1/benches", json={"benchmark_id": "next", "workflow": "build"})
    await client.post("/api/v1/benches/next/teams", json={"name": "off"})
    await client.post("/api/v1/benches/next/tasks", json={"id": "retry", "issue": 17})
    assert len((await dispatch(client, "next", "p-1")).json()["sent"]) == 1


async def _two_teams(client: httpx.AsyncClient, updraft: FakeUpdraft, **spec: Any) -> None:
    updraft.catalog = catalog(pools=[pool("a", True), pool("b", True)])
    body = {"benchmark_id": "pilot", "workflow": "build", **spec}
    await client.post("/api/v1/benches", json=body)
    for name in ("a", "b"):
        await client.post("/api/v1/benches/pilot/teams", json={"name": name})
    await client.post("/api/v1/benches/pilot/tasks", json={"id": "retry", "issue": 17})


@pytest.mark.parametrize("single", [False, True])
@pytest.mark.parametrize("now", [[], [False]])
async def test_a_team_disabled_or_removed_after_its_run_started_is_still_retried(
    client, updraft, monkeypatch, now, single
):
    await _two_teams(client, updraft, single_agent_teams=single)
    updraft.throttle = {"b"}
    with monkeypatch.context() as patched:
        patched.setattr(bench_mod, "DISPATCH_RETRY_SECONDS", ())  # b stays throttled
        first = (await dispatch(client, "pilot", "p-1")).json()
    assert [(c["team"], c["status"]) for c in first["refused"]] == [("b", 429)]

    updraft.catalog = catalog(pools=[pool("a", True), *([pool("b", *now)] if now else [])])
    checked = (await client.post("/api/v1/benches/pilot/preflight")).json()
    assert checked["blockers"] == [] and checked["blocked_cells"] == 0
    assert "team_config_pinned" in [w["code"] for w in checked["warnings"]]
    again = (await dispatch(client, "pilot", "p-2")).json()
    assert [c["team"] for c in again["sent"]] == ["b"] and "blocked" not in again


async def _started_without_b(client: httpx.AsyncClient, updraft: FakeUpdraft) -> None:
    """A single-agent bench whose trial started with ``a`` alone, ``b`` having two agents."""
    await _two_teams(client, updraft, single_agent_teams=True)
    updraft.catalog = catalog(pools=[pool("a", True), pool("b", True, True)])
    first = (await dispatch(client, "pilot", "p-1")).json()
    assert [c["team"] for c in first["sent"]] == ["a"]
    assert [c["reasons"][0]["code"] for c in first["blocked"]] == ["team_not_single_agent"]


async def test_a_team_made_single_agent_after_its_run_started_is_not_sent(client, updraft):
    await _started_without_b(client, updraft)
    # The active config says b is one agent now; the run would still get the two it had.
    updraft.catalog = catalog(pools=[pool("a", True), pool("b", True, False)])
    posts = len(updraft.posts())
    checked = (await client.post("/api/v1/benches/pilot/preflight")).json()
    (blocker,) = checked["blockers"]
    assert (blocker["code"], blocker["subjects"]) == ("team_unverified", ["b"])
    assert "run the team in a new benchmark" in blocker["message"]
    again = (await dispatch(client, "pilot", "p-2")).json()
    assert [c["reasons"][0]["code"] for c in again["blocked"]] == ["team_unverified"]
    assert again["sent"] == [] and len(updraft.posts()) == posts


async def test_a_team_that_was_single_agent_when_its_run_started_can_still_join(client, updraft):
    updraft.catalog = catalog(pools=[pool("a", True), pool("b", True)])
    version = updraft.catalog["configVersion"]
    body = {"benchmark_id": "pilot", "workflow": "build", "single_agent_teams": True}
    await client.post("/api/v1/benches", json=body)
    await client.post("/api/v1/benches/pilot/teams", json={"name": "a"})
    await client.post("/api/v1/benches/pilot/tasks", json={"id": "retry", "issue": 17})
    await dispatch(client, "pilot", "p-1")
    # b has two agents now, but the run keeps the config in which it had one.
    updraft.catalog = catalog(pools=[pool("a", True), pool("b", True, True)])
    await client.post("/api/v1/benches/pilot/teams", json={"name": "b"})
    again = (await dispatch(client, "pilot", "p-2")).json()
    assert [c["team"] for c in again["sent"]] == ["b"] and "blocked" not in again
    assert [p["configVersion"] for p in updraft.posts()] == [version, version]


def test_a_pinned_run_with_no_record_of_its_config_admits_only_teams_already_accepted():
    b = add_team(add_team(bench(single_agent_teams=True), "a"), "b")
    b = add_task(add_team(b, "c"), {"id": "retry", "issue": 17})
    done = {
        cell_key("retry", "a", 1): {"status": 429, "base_sha": SHA},
        # Refused before the run was accepted: says nothing of the config it started on.
        cell_key("retry", "b", 1): {"status": 409, "disposition": "issue_needs_team_run_label"},
    }
    now = catalog(pools=[pool(name, True) for name in ("a", "b", "c")])
    blocked = cell_blocks(b, done, catalog=now, validations={})
    assert set(blocked) == {cell_key("retry", "b", 1), cell_key("retry", "c", 1)}


async def test_a_config_published_after_the_check_is_not_the_one_dispatched(client, updraft):
    await _two_teams(client, updraft, single_agent_teams=True)
    checked = updraft.catalog["configVersion"]
    handler = updraft.handler

    def publish_first(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and len(updraft.versions) < 3:
            updraft.catalog = catalog(pools=[pool("a", True, True), pool("b", True)])
        return handler(request)

    updraft.handler = publish_first  # type: ignore[method-assign]
    ran = (await dispatch(client, "pilot", "p-1")).json()
    assert len(ran["sent"]) == 2 and updraft.catalog["configVersion"] != checked
    assert [c["configVersion"] for c in updraft.configs.values()] == [checked]


class DyingStore(BenchStore):
    """A store whose process dies before writing anything whose name is in ``dead``."""

    dead: tuple[str, ...] = ()

    def put_cell(self, *args: Any) -> dict[str, Any]:
        if "cell" in self.dead:
            raise RuntimeError("died")
        return super().put_cell(*args)

    def start_run(self, *args: Any) -> None:
        if "run" in self.dead:
            raise RuntimeError("died")
        super().start_run(*args)

    def claim_run(self, *args: Any) -> dict[str, Any] | None:
        if "claim" in self.dead:
            raise RuntimeError("died")
        return super().claim_run(*args)

    def release_run(self, *args: Any) -> None:
        if not self.dead:
            super().release_run(*args)


def _checked(b: dict[str, Any], store: BenchStore, updraft: FakeUpdraft, **kwargs: Any) -> Any:
    done = store.records("pilot")
    blocked = cell_blocks(b, done, catalog=updraft.catalog, validations={})
    return run_bench(
        b, store, updraft.client(), blocked=blocked, catalog=updraft.catalog, done=done, **kwargs
    )


@pytest.mark.parametrize("dead", [("cell",), ("run",)])
def test_a_run_accepted_before_a_crash_is_reconciled_whatever_the_config_is_now(dead):
    now = [1000.0]
    store, updraft = DyingStore(FakeTable(), clock=lambda: now[0]), FakeUpdraft()
    updraft.catalog = catalog(pools=[pool("off", True)])
    version = updraft.catalog["configVersion"]
    b = add_task(add_team(bench(trials=2), "off"), {"id": "retry", "issue": 17})
    store.create(b)
    store.dead = dead
    with pytest.raises(RuntimeError, match="died"):
        _checked(b, store, updraft)
    assert len(updraft.posts()) == 1 and store.cells("pilot") == {}

    store.dead = ()
    now[0] += RUN_CLAIM_SECONDS + 1  # the dead call's claim has run out
    updraft.catalog = catalog(pools=[pool("off", False)])
    updraft.base = OTHER  # the branch moved too
    result = preflight(
        b, store.records("pilot"), catalog=updraft.catalog, history={}, validations={}
    )
    assert "team_config_pinned" in [w["code"] for w in result["warnings"]]
    ran = _checked(b, store, updraft)
    assert [(c["trial"], c["disposition"]) for c in ran["sent"]] == [(1, "duplicate")]
    assert ran["sent"][0]["base_sha"] == SHA
    assert updraft.posts()[-1]["configVersion"] == version
    # The trial that never started is judged by the config it would start on.
    assert [c["trial"] for c in ran["blocked"]] == [2]


def test_nothing_is_sent_when_the_run_cannot_be_recorded_first():
    store, updraft = DyingStore(FakeTable()), FakeUpdraft()
    b = full()
    store.create(b)
    store.dead = ("claim",)
    with pytest.raises(RuntimeError, match="died"):
        _checked(b, store, updraft)
    assert updraft.posts() == []


def test_a_run_another_dispatch_just_started_is_left_to_a_later_pass():
    store, updraft = BenchStore(FakeTable()), FakeUpdraft()
    b = full()
    store.create(b)
    done = store.records("pilot")
    assert store.claim_run("pilot", run_state_key("retry", 1), {"state": "attempted"}, None)
    ran = run_bench(b, store, updraft.client(), catalog=updraft.catalog, done=done)
    assert updraft.posts() == [] and (ran["remaining"], ran["held"]) == (0, 2)


@pytest.mark.parametrize("status", [401, 403, 409])
def test_a_plain_refusal_of_the_first_request_pins_nothing(status):
    store, updraft = BenchStore(FakeTable()), FakeUpdraft()
    b = full()
    store.create(b)
    said = {
        401: {"disposition": "unauthorized"},
        403: {"disposition": "scope_missing", "scope": "team-runs:start"},
        409: {"disposition": "issue_needs_team_run_label"},
    }[status]
    updraft.answers = [httpx.Response(status, json=said)]
    if status == 409:
        _checked(b, store, updraft)
    else:
        with pytest.raises(AppError):
            _checked(b, store, updraft)
    assert run_state_key("retry", 1) not in store.records("pilot")
    # So the next try is on the config as it is then.
    updraft.catalog = catalog()
    assert len(_checked(b, store, updraft)["sent"]) == 2
    assert updraft.posts()[-1]["configVersion"] == updraft.catalog["configVersion"]


def test_a_key_refused_after_the_run_was_accepted_keeps_its_config():
    store, updraft = BenchStore(FakeTable()), FakeUpdraft()
    updraft.catalog = catalog(pools=[pool("a", True), pool("b", True)])
    version = updraft.catalog["configVersion"]
    b = add_task(add_team(add_team(bench(), "a"), "b"), {"id": "retry", "issue": 17})
    store.create(b)
    updraft.throttle = {"b"}
    handler = updraft.handler

    def then_refuse_the_key(request: httpx.Request) -> httpx.Response:
        answer = handler(request)
        updraft.answers = [httpx.Response(401, json={})]
        return answer

    updraft.handler = then_refuse_the_key  # type: ignore[method-assign]
    with pytest.raises(AppError):
        _checked(b, store, updraft)
    updraft.handler, updraft.answers = handler, []  # type: ignore[method-assign]
    done = store.records("pilot")
    assert done[run_state_key("retry", 1)]["state"] == "started"
    assert done[cell_key("retry", "a", 1)]["job_id"] == "j-a"
    assert done[cell_key("retry", "b", 1)]["status"] == 429

    # The key works again; meanwhile b was turned off and the branch moved.
    updraft.catalog = catalog(pools=[pool("a", True), pool("b", False)])
    updraft.base = OTHER
    ran = _checked(b, store, updraft)
    assert [(c["team"], c["base_sha"]) for c in ran["sent"]] == [("b", SHA)]
    assert updraft.posts()[-1]["configVersion"] == version


def test_a_key_refused_after_a_team_was_taken_out_reports_what_went_before():
    updraft = FakeUpdraft()
    updraft.incompatible = {"bad": "no reviewer"}
    updraft.throttle = {"b"}
    handler = updraft.handler

    def refuse_the_third(request: httpx.Request) -> httpx.Response:
        if len(updraft.requests) == 2:
            return httpx.Response(401, json={})
        return handler(request)

    updraft.handler = refuse_the_third  # type: ignore[method-assign]
    with pytest.raises(AppError) as caught:
        updraft.client().dispatch(_run(["bad", "a", "b"]))
    accepted = caught.value.accepted  # type: ignore[attr-defined]
    assert accepted["base_sha"] == SHA and list(accepted["rejected"]) == ["bad"]
    assert [(r["team"], r["status"]) for r in accepted["runs"]] == [("a", 202), ("b", 429)]


def test_a_key_refused_after_an_unanswered_request_with_a_rejected_team_says_so():
    updraft = FakeUpdraft()
    refusal = {"disposition": "invalid_team", "team": "bad", "message": "no"}
    updraft.answers = [
        httpx.Response(503),
        httpx.Response(400, json=refusal),
        httpx.Response(401, json={}),
    ]
    with pytest.raises(AppError) as caught:
        updraft.client().dispatch(_run(["bad", "a"]))
    assert caught.value.unheard is True  # type: ignore[attr-defined]


@pytest.mark.parametrize("outlived", [False, True])
@pytest.mark.parametrize("accepted", ["first", "second"])
def test_overlapping_dispatches_of_one_run_keep_what_was_accepted(accepted, outlived):
    """The second call runs whole while the first waits for its answer; ``outlived``, after
    the first's claim ran out."""
    now = [1000.0]
    store, updraft = BenchStore(FakeTable(), clock=lambda: now[0]), FakeUpdraft()
    b = full()
    store.create(b)
    version = updraft.catalog["configVersion"]
    handler, seconds = updraft.handler, []
    refusal = httpx.Response(409, json={"disposition": "issue_needs_team_run_label"})

    def overlap(request: httpx.Request) -> httpx.Response:
        updraft.handler = handler  # type: ignore[method-assign]
        now[0] += RUN_CLAIM_SECONDS + 1 if outlived else 0
        if accepted == "first":
            updraft.answers = [refusal]
        seconds.append(_checked(b, store, updraft))
        updraft.answers = [] if accepted == "first" else [refusal]
        return handler(request)

    updraft.handler = overlap  # type: ignore[method-assign]
    first = _checked(b, store, updraft)
    (second,) = seconds
    done = store.records("pilot")
    run = done.get(run_state_key("retry", 1))
    if not outlived:
        # Only the first sent anything, so its word is the whole story.
        assert len(updraft.posts()) == 1 and second["held"] == 2 and second["sent"] == []
    if accepted == "second" and not outlived:
        assert run is None and first["sent"] == []
        return
    assert (run["state"], run["config_version"], run["base_sha"]) == ("started", version, SHA)
    cells = [done[cell_key("retry", team, 1)] for team in b["teams"]]
    assert [c["status"] for c in cells] == [202, 202]
    # Whichever was refused, the first call reports the jobs that are running.
    assert len(first["sent"]) == 2 and first["refused"] == []


def test_a_refused_first_request_leaves_a_run_another_dispatch_took_over_on_record():
    now = [1000.0]
    store, updraft = BenchStore(FakeTable(), clock=lambda: now[0]), FakeUpdraft()
    b = full()
    store.create(b)
    key = run_state_key("retry", 1)
    handler = updraft.handler
    updraft.answers = [httpx.Response(409, json={"disposition": "issue_needs_team_run_label"})]

    def taken_over(request: httpx.Request) -> httpx.Response:
        now[0] += RUN_CLAIM_SECONDS + 1
        seen = store.records("pilot")[key]
        assert store.claim_run("pilot", key, seen, seen)
        return handler(request)

    updraft.handler = taken_over  # type: ignore[method-assign]
    _checked(b, store, updraft)
    # The other's request is still out: its run may have started.
    assert store.records("pilot")[key]["state"] == "attempted"
    assert store.records("pilot")[key]["claimed_until"] > now[0]


def test_a_refused_key_after_an_unanswered_attempt_leaves_the_run_possibly_started():
    store, updraft = BenchStore(FakeTable()), FakeUpdraft()
    b = full()
    store.create(b)
    updraft.answers = [httpx.Response(503), httpx.Response(401, json={})]
    with pytest.raises(AppError):
        _checked(b, store, updraft)
    assert run_state_key("retry", 1) in store.records("pilot")


async def test_an_unanswered_first_request_is_replayed_whatever_the_config_is_now(client, updraft):
    await _two_teams(client, updraft, trials=2)
    updraft.lose = 3  # every attempt of the first request is taken and its answer lost
    lost = (await dispatch(client, "pilot", "p-1")).json()
    assert lost["sent"] == [] and lost["held"] == 2

    # b is off now. The first trial may be pinned to the config that had it, so it is sent.
    updraft.catalog = catalog(pools=[pool("a", True), pool("b", False)])
    before = len(updraft.posts())
    again = (await dispatch(client, "pilot", "p-2")).json()
    assert [(c["team"], c["trial"]) for c in again["sent"]] == [("a", 1), ("b", 1), ("a", 2)]
    # The second trial never started, so the config it would start with is today's.
    assert [(c["team"], c["trial"]) for c in again["blocked"]] == [("b", 2)]
    assert [(p["teams"], p["tags"]["trial"]) for p in updraft.posts()[before:]] == [
        (["a", "b"], 1),
        (["a"], 2),
    ]


async def test_a_team_its_workflow_cannot_run_is_refused_alone_with_updrafts_reason(
    client, updraft
):
    await _two_teams(client, updraft)
    why = "review: the only reviewer would be the builder"
    updraft.incompatible = {"b": why}
    ran = (await dispatch(client, "pilot", "p-1")).json()
    assert [c["team"] for c in ran["sent"]] == ["a"] and ran["remaining"] == 0
    (refused,) = ran["refused"]
    assert (refused["team"], refused["status"], refused["disposition"]) == (
        "b",
        400,
        "invalid_team",
    )
    # a started, so the run keeps this config for b too.
    assert refused["message"].startswith(why) and "new benchmark" in refused["message"]
    assert [p["teams"] for p in updraft.posts()] == [["a", "b"], ["a"]]
    assert len({p["runKey"] for p in updraft.posts()}) == 1


async def test_with_every_team_refused_nothing_started_and_a_fix_is_enough(client, updraft):
    await _two_teams(client, updraft)
    updraft.incompatible = {"a": "no", "b": "nor this"}
    ran = (await dispatch(client, "pilot", "p-1")).json()
    assert [(c["team"], c["message"]) for c in ran["refused"]] == [("a", "no"), ("b", "nor this")]
    updraft.incompatible = {}
    assert len((await dispatch(client, "pilot", "p-2")).json()["sent"]) == 2


def test_teams_there_was_no_time_to_send_again_remain():
    now = {"t": 0.0}
    updraft = FakeUpdraft()
    updraft.incompatible = {"flash-team": "no"}
    handler = updraft.handler

    def slow(request: httpx.Request) -> httpx.Response:
        now["t"] += 30.0
        return handler(request)

    updraft.handler = slow  # type: ignore[method-assign]
    store, b = BenchStore(FakeTable()), full()
    store.create(b)
    client = updraft.client(clock=lambda: now["t"])
    ran = run_bench(b, store, client, pass_id="p")
    assert [c["team"] for c in ran["refused"]] == ["flash-team"] and ran["remaining"] == 1
    then = run_bench(b, store, client, pass_id="p")
    assert [c["team"] for c in then["sent"]] == ["sonnet-team"] and then["remaining"] == 0


async def test_with_no_runnable_team_nothing_is_dispatched(client, updraft):
    updraft.catalog = catalog(teams=[pool("off", True)])
    await client.post("/api/v1/benches", json={"benchmark_id": "pilot", "workflow": "build"})
    await client.post("/api/v1/benches/pilot/teams", json={"name": "off"})
    await client.post("/api/v1/benches/pilot/tasks", json={"id": "retry", "issue": 17})
    updraft.catalog = catalog(teams=[pool("off", False)])
    ran = (await dispatch(client, "pilot", "p-1")).json()
    assert updraft.posts() == [] and ran["sent"] == [] and len(ran["blocked"]) == 1
    assert ran["remaining"] == 0 and ran["held"] == 0


def test_blocked_cells_of_a_held_task_are_not_counted_as_held():
    store, updraft = BenchStore(FakeTable()), FakeUpdraft()
    b = add_task(add_team(bench(trials=3), "off"), {"id": "retry", "issue": 17})
    store.create(b)
    # The first trial's request got no answer, and then its team was disabled.
    store.put_cell("pilot", cell_key("retry", "off", 1), {"status": None, "unheard": True})
    reasons = [{"code": "team_no_enabled_agent", "message": "off"}]
    blocked = {cell_key("retry", "off", trial): reasons for trial in (1, 2, 3)}
    ran = run_bench(b, store, updraft.client(), blocked=blocked)
    assert ran["held"] == 0 and len(ran["blocked"]) == 3 and updraft.posts() == []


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
