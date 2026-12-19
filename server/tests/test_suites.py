"""Immutable suite versions, frozen experiment manifests, comparable runs (#96)."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import types
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.agentjobs import suites as suite_mod
from nimbus.agentjobs.benches import BenchStore, new_bench
from nimbus.agentjobs.store import AgentJobStore
from nimbus.agentjobs.suites import (
    SuiteStore,
    check_issues,
    check_manifest,
    comparability,
    content_hash,
    ensure_open,
    from_bench,
    grading_identity,
    issue_fingerprint,
    launch_bench,
    parse_document,
    revise,
    suite_case,
    suite_content,
    version_hash,
)
from nimbus.cli import bench as bench_cli
from nimbus.cli import bench_suite
from nimbus.cli.main import main
from nimbus.errors import BadRequestError, ConflictError, NotFoundError, register_exception_handlers
from nimbus.routers import agent_jobs, benches, suites
from tests.fake_table import FakeTable
from tests.test_benches import HIDDEN, SHA, VAL, FakeUpdraft, catalog

BASE = "c" * 40
OTHER = "d" * 40
REPO = "acme/sandbox"


def pinned_hidden(sha: str = SHA) -> dict[str, Any]:
    return {**HIDDEN, "sha": sha}


def evidence(**overrides: Any) -> dict[str, Any]:
    return {
        "id": VAL,
        "state": "finished",
        "base": BASE,
        "reference": "e" * 40,
        "hidden_sha": SHA,
        "result": {"status": "valid", "base": {"status": "failed"}},
        "checked_at": "2026-12-01T00:00:00+00:00",
        **overrides,
    }


def stored_bench(run_id: str = "pilot", **overrides: Any) -> dict[str, Any]:
    """A bench with two pinned cases: one with hidden tests validated at its base."""
    b = new_bench({"run_id": run_id, "workflow": "build", "judge": "judge"}, catalog())
    b["arms"] = {"flash-low": "flash"}
    b["cases"] = [
        {
            "id": "retry",
            "issue": 17,
            "hidden_tests": pinned_hidden(),
            "base_sha": BASE,
            "tags": ["ui"],
            "validation": evidence(),
        },
        {"id": "docs", "issue": 18, "hidden_tests": None, "base_sha": OTHER, "tags": []},
    ]
    return {**b, **overrides}


#: Issues as a catalog that shows their bodies lists them: every case's task verifiable.
ISSUES = [
    {"number": 17, "title": "Retry backoff", "body": "Back off exponentially."},
    {"number": 18, "title": "Docs", "body": "Document the API."},
]


def verified(**overrides: Any) -> dict[str, Any]:
    return catalog(**{"issues": copy.deepcopy(ISSUES), **overrides})


def content() -> dict[str, Any]:
    return from_bench(stored_bench(), verified())


# --------------------------------------------------------------------------- #
# A version's content
# --------------------------------------------------------------------------- #


def test_a_snapshot_pins_each_case_and_keeps_only_evidence_for_its_base_and_tests():
    snap = content()
    assert snap["format"] == "nimbus.suite/v1" and snap["repository"] == REPO
    assert [c["id"] for c in snap["cases"]] == ["docs", "retry"]  # id order
    retry = snap["cases"][1]
    assert retry["base_sha"] == BASE and retry["hidden_tests"]["sha"] == SHA
    assert retry["hidden_tests"]["expectedTotal"] == 8
    assert retry["issue_title"] == "Retry backoff"
    digest = hashlib.sha256(b"Back off exponentially.").hexdigest()
    assert retry["issue_body_sha256"] == digest
    assert retry["issue_fingerprint"] == issue_fingerprint(REPO, 17, "Retry backoff", digest)
    assert retry["validation"]["result"]["status"] == "valid"
    assert "state" not in retry["validation"]
    assert snap["cases"][0]["validation"] is None
    # An issue the catalog does not list is captured by number alone.
    alone = from_bench(stored_bench(), catalog(issues=[]))["cases"][0]
    assert alone["issue_title"] is None and alone["issue_body_sha256"] is None

    for stale in (
        evidence(base=OTHER),  # another base
        evidence(hidden_sha="f" * 40),  # other hidden tests
        evidence(state="pending"),
        evidence(result={"no": "status"}),
    ):
        b = stored_bench()
        b["cases"][0]["validation"] = stale
        assert from_bench(b)["cases"][1]["validation"] is None


def test_an_unpinned_case_cannot_be_in_a_suite():
    b = stored_bench()
    b["cases"][1]["base_sha"] = None
    with pytest.raises(BadRequestError, match="pin or validate the case first"):
        from_bench(b)


def test_the_hash_covers_the_cases_not_their_order_or_where_they_came_from():
    snap = content()
    reordered = suite_content(REPO, list(reversed(snap["cases"])))
    assert version_hash(reordered) == version_hash(snap)
    retagged = revise(snap, tags={"retry": ["ui", "api"]})
    assert version_hash(retagged) != version_hash(snap)
    assert version_hash(revise(snap, difficulty={"docs": "easy"})) != version_hash(snap)
    assert content_hash({"b": 1, "a": 2}) == content_hash({"a": 2, "b": 1})


def test_a_revision_changes_difficulty_tags_or_drops_cases_and_names_only_real_ones():
    snap = revise(content(), difficulty={"retry": "hard"}, tags={"docs": ["b", "a"]}, drop=[])
    assert snap["cases"][1]["difficulty"] == "hard"
    assert snap["cases"][0]["tags"] == ["a", "b"]
    assert [c["id"] for c in revise(snap, drop=["docs"])["cases"]] == ["retry"]
    with pytest.raises(BadRequestError, match="No case nope"):
        revise(snap, drop=["nope"])
    with pytest.raises(BadRequestError, match="difficulty must be one of"):
        revise(snap, difficulty={"retry": "brutal"})
    with pytest.raises(BadRequestError, match="at least one case"):
        revise(snap, drop=["docs", "retry"])


def _case(**overrides: Any) -> dict[str, Any]:
    return {"id": "retry", "issue": 17, "base_sha": BASE, **overrides}


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("nope", "Each case must be an object"),
        (_case(id="no spaces"), "id must be an id"),
        (_case(extra=1), "unknown keys extra"),
        (_case(issue=0), "issue must be"),
        (_case(issue_title="x" * 301), "issue_title must be"),
        (_case(base_sha="main"), "base_sha must be"),
        (_case(hidden_tests="x"), "hidden_tests must have"),
        (_case(hidden_tests={**pinned_hidden(), "ref": "refs/heads/x"}), "hidden_tests.ref"),
        (_case(hidden_tests={**pinned_hidden(), "sha": None}), "hidden_tests.sha"),
        (_case(hidden_tests={**pinned_hidden(), "paths": ["../x"]}), "hidden_tests.paths"),
        (_case(hidden_tests={**pinned_hidden(), "command": "a\nb"}), "hidden_tests.command"),
        (_case(hidden_tests={**pinned_hidden(), "expectedTotal": 0}), "expectedTotal"),
        (_case(tags=["no spaces"]), "tags must be"),
        (_case(difficulty="trivial"), "difficulty must be"),
        (_case(issue_fingerprint="sha256:0"), "issue_fingerprint does not match"),
        (_case(issue_body_sha256="abc"), "issue_body_sha256 must be"),
        (_case(validation="x"), "validation must be"),
        (_case(validation={"id": "v"}), "validation.id"),
        (_case(validation={"id": VAL, "base": OTHER}), "validation.base"),
        (
            _case(hidden_tests=pinned_hidden(), validation={"id": VAL, "base": BASE}),
            "validation.hidden_sha",
        ),
        (_case(validation={"id": VAL, "base": BASE, "result": {}}), "validation.result"),
    ],
)
def test_a_case_that_could_not_be_run_or_graded_the_same_way_is_refused(raw, message):
    with pytest.raises(BadRequestError, match=message):
        suite_case(REPO, raw)


def test_a_suite_is_one_repository_and_distinct_cases_within_limits(monkeypatch):
    with pytest.raises(BadRequestError, match="owner/name"):
        suite_content("nope", [_case()])
    with pytest.raises(BadRequestError, match="once"):
        suite_content(REPO, [_case(), _case()])
    monkeypatch.setattr(suite_mod, "MAX_CASES", 1)
    with pytest.raises(BadRequestError, match="at most 1 cases"):
        suite_content(REPO, [_case(), _case(id="other")])


def test_an_export_imports_as_the_same_hash_and_an_edited_one_is_refused():
    snap = content()
    exported = {**snap, "suite_id": "core", "revision": 3, "hash": version_hash(snap)}
    assert version_hash(parse_document(exported)) == exported["hash"]
    edited = copy.deepcopy(exported)
    edited["cases"][0]["tags"] = ["sneaky"]
    with pytest.raises(BadRequestError, match="changed after export"):
        parse_document(edited)
    del edited["hash"]
    assert version_hash(parse_document(edited)) != exported["hash"]
    for bad, message in (
        ("x", "must be an object"),
        ({"format": "other"}, "Only nimbus.suite/v1"),
        ({"repository": REPO}, "list of cases"),
    ):
        with pytest.raises(BadRequestError, match=message):
            parse_document(bad)


# --------------------------------------------------------------------------- #
# Storage: written once, never changed
# --------------------------------------------------------------------------- #


def test_each_change_is_a_new_revision_and_the_same_content_is_not():
    store = SuiteStore(FakeTable())
    first, created = store.save("core", content(), source="bench", source_ref="pilot")
    assert created and first["revision"] == 1 and first["parent"] is None
    again, created = store.save("core", content(), source="bench")
    assert not created and again == first
    second, created = store.save("core", revise(content(), drop=["docs"]), source="clone")
    assert created and second["revision"] == 2
    assert second["parent"] == {"suite_id": "core", "revision": 1, "hash": first["hash"]}
    # The first revision is exactly as it was.
    assert store.require("core", 1) == first
    assert store.require("core") == second
    assert [r["revision"] for r in store.revisions("core")] == [1, 2]
    with pytest.raises(ConflictError, match="never changed"):
        store.put({**first, "cases": []})
    with pytest.raises(NotFoundError):
        store.require("core", 9)
    with pytest.raises(NotFoundError):
        store.require("missing")


def test_a_suite_stays_on_one_repository_and_a_description_is_short():
    store = SuiteStore(FakeTable())
    store.save("core", content(), source="bench")
    elsewhere = suite_content("acme/other", [_case()])
    with pytest.raises(ConflictError, match="another repository"):
        store.save("core", elsewhere, source="import")
    with pytest.raises(BadRequestError, match="description"):
        store.save("core", content(), source="bench", description="x" * 501)


def test_a_revision_that_keeps_losing_the_race_gives_up(monkeypatch):
    store = SuiteStore(FakeTable())

    def taken(version: dict[str, Any]) -> dict[str, Any]:
        raise ConflictError("taken")

    monkeypatch.setattr(store, "put", taken)
    with pytest.raises(ConflictError, match="kept getting new revisions"):
        store.save("core", content(), source="bench")


def test_a_put_failing_otherwise_is_raised():
    from botocore.exceptions import ClientError

    class Broken(FakeTable):
        def put_item(self, **_: Any) -> dict[str, Any]:
            raise ClientError({"Error": {"Code": "Throttled"}}, "PutItem")

    with pytest.raises(ClientError):
        SuiteStore(Broken()).save("core", content(), source="bench")


def test_the_listing_has_each_suites_latest_revision_without_cases():
    table = FakeTable()
    store = SuiteStore(table)
    store.save("core", content(), source="bench")
    store.save("core", revise(content(), drop=["docs"]), source="clone")
    store.save("other", content(), source="clone")
    table.add({"pk": "SUITE#junk", "sk": "REV#000001", "GSI1PK": "SUITE", "GSI1SK": "0"})
    listed = {item["suite_id"]: item for item in store.list()}
    assert set(listed) == {"core", "other"}
    assert listed["core"]["revision"] == 2 and listed["core"]["revisions"] == 2
    assert listed["core"]["case_count"] == 1 and "cases" not in listed["core"]


# --------------------------------------------------------------------------- #
# Launching: a frozen experiment manifest
# --------------------------------------------------------------------------- #


def version(store: SuiteStore | None = None) -> dict[str, Any]:
    return (store or SuiteStore(FakeTable())).save("core", content(), source="bench")[0]


def launch(spec: dict[str, Any] | None = None, cat: dict[str, Any] | None = None, **kw: Any):
    body = {"run_id": "run-a", "workflow": "build", "judge": "judge", "arms": {"a": "flash"}}
    return launch_bench(kw.get("v") or version(), {**body, **(spec or {})}, cat or verified())


def test_a_launched_run_has_the_versions_cases_frozen_and_its_plan_in_a_manifest():
    v = version()
    bench, warnings = launch({"trials": 2, "arms": {"a": "flash", "b": "sonnet"}}, v=v)
    assert warnings == []
    assert bench["suite"] == {"suite_id": "core", "revision": 1, "hash": v["hash"]}
    assert bench["frozen_cases"] == ["docs", "retry"]
    retry = bench["cases"][1]
    assert retry["base_sha"] == BASE and retry["hidden_tests"]["sha"] == SHA
    assert retry["validation"]["state"] == "finished"
    assert "validation" not in bench["cases"][0]
    manifest = bench["manifest"]
    assert manifest["arms"]["a"] == {
        "name": "flash",
        "adapter": "vibe",
        "model": "mistral-5-0-flash",
    }
    assert manifest["judge"] == {"name": "judge", "adapter": "codex", "model": "gpt"}
    assert manifest["plan"] == {
        "cases": ["docs", "retry"],
        "arms": ["a", "b"],
        "trials": 2,
        "cells": 8,
        "case_inputs": {c["id"]: content_hash(suite_mod.case_inputs(c)) for c in bench["cases"]},
    }
    # Tags group a case in the report and never grade it: changing them is no new plan.
    bench["cases"][0]["tags"] = ["renamed"]
    check_manifest(bench)
    bench["cases"][0]["tags"] = []
    assert manifest["config_version"] == 7 and manifest["rubric_version"] == 1
    body = {k: val for k, val in manifest.items() if k != "hash"}
    assert manifest["hash"] == content_hash(body)
    check_manifest(bench)  # unchanged: fine
    with pytest.raises(ConflictError, match="frozen"):
        ensure_open(bench)
    ensure_open(stored_bench())  # a bench built by hand stays open


def test_a_launch_is_refused_when_it_could_not_run_the_version_as_captured(monkeypatch):
    with pytest.raises(ConflictError, match="another repository"):
        launch(cat=catalog(repository="acme/other"))
    with pytest.raises(BadRequestError, match="at least one arm"):
        launch({"arms": {}})
    with pytest.raises(BadRequestError, match="cannot build"):
        launch({"arms": {"a": "judge"}})
    with pytest.raises(BadRequestError, match="private"):
        launch(cat=catalog(private=False))
    monkeypatch.setattr(suite_mod, "MAX_CELLS", 3)
    with pytest.raises(BadRequestError, match="more than 3 jobs"):
        launch({"arms": {"a": "flash", "b": "sonnet"}})


def _retitled(title: str = "Retry backoff, but different") -> dict[str, Any]:
    return verified(issues=[{**ISSUES[0], "title": title}, ISSUES[1]])


def test_a_changed_issue_refuses_a_launch_unless_accepted_and_then_never_compares():
    v = version()
    with pytest.raises(ConflictError, match="not the task captured") as refused:
        launch({"run_id": "b"}, _retitled(), v=v)
    assert refused.value.detail["issue_drift"][0]["case"] == "retry"

    a, warnings = launch({"run_id": "a"}, v=v)
    assert warnings == [] and "issue_drift" not in a and a["task_unverified"] == {}
    b, warnings = launch({"run_id": "b", "accept_issue_drift": True}, _retitled(), v=v)
    assert "is now 'Retry backoff, but different'" in warnings[0]
    assert b["issue_drift"][0]["title"] == "Retry backoff, but different"
    # Same suite hash and grading identity, but other task text: not comparable.
    assert grading_identity(a)["hash"] == grading_identity(b)["hash"]
    result = comparability([a, b])
    assert not result["comparable"]
    assert "ran issues that changed since their cases were captured (retry)" in result["reasons"][0]
    assert result["runs"][1]["issue_drift"][0]["case"] == "retry"


def test_a_body_edited_under_the_same_title_is_drift():
    edited = verified(issues=[{**ISSUES[0], "body": "Retry forever."}, ISSUES[1]])
    with pytest.raises(ConflictError, match="its body was edited"):
        launch(cat=edited)
    # The catalog's own digest counts as the body.
    digest = hashlib.sha256(ISSUES[0]["body"].encode()).hexdigest()
    same = verified(
        issues=[{"number": 17, "title": "Retry backoff", "bodySha256": digest}, ISSUES[1]]
    )
    bench, warnings = launch(cat=same)
    assert warnings == [] and bench["task_unverified"] == {}


def test_a_title_only_catalog_leaves_the_task_unverified_and_the_run_descriptive():
    v = version()
    title_only = verified(issues=[{"number": i["number"], "title": i["title"]} for i in ISSUES])
    a, _ = launch({"run_id": "a"}, v=v)
    b, warnings = launch({"run_id": "b"}, title_only, v=v)
    assert "task text unverified for 2 case(s) (docs, retry)" in warnings[0]
    assert b["task_unverified"]["retry"] == "the catalog does not show the issue's body"
    # Same suite and grading identity, and the titles match -- but the bodies were never
    # compared, so the run is descriptive only.
    assert grading_identity(a)["hash"] == grading_identity(b)["hash"]
    result = comparability([a, b])
    assert not result["comparable"]
    assert "b: task text unverified for 2 case(s)" in result["reasons"][0]
    # A suite captured from a title-only catalog has no digest to verify against either.
    plain = from_bench(stored_bench(), title_only)
    v2 = SuiteStore(FakeTable()).save("plain", plain, source="bench")[0]
    c, _ = launch({"run_id": "c"}, v=v2)
    assert c["task_unverified"]["retry"] == "the case captured no body to compare"
    # Not listed at all (a truncated list): unverified too, with why.
    d, _ = launch({"run_id": "d"}, verified(issues=[ISSUES[0]], issuesTruncated=True), v=v)
    assert d["task_unverified"] == {
        "docs": "the catalog does not list issue #18 (its issue list is truncated)"
    }
    e, _ = launch({"run_id": "e"}, verified(issues=[ISSUES[0]]), v=v)
    assert e["task_unverified"] == {"docs": "the catalog does not list issue #18"}


def test_a_captured_digest_unavailable_at_dispatch_is_never_taken_as_matching():
    a, _ = launch({"run_id": "a"})
    b, _ = launch({"run_id": "b"})
    assert comparability([a, b])["comparable"]  # every task verified: comparable
    assert check_issues(a, verified()) is a  # still verified: nothing to record

    title_only = verified(issues=[{"number": i["number"], "title": i["title"]} for i in ISSUES])
    resumed = check_issues(a, title_only)
    assert resumed["task_unverified"] == {
        "docs": "the catalog does not show the issue's body",
        "retry": "the catalog does not show the issue's body",
    }
    check_manifest(resumed)  # recorded beside the manifest, not in it
    # Once sent unverified, always descriptive: a later verified dispatch keeps it.
    assert check_issues(resumed, verified()) is resumed
    result = comparability([resumed, b])
    assert not result["comparable"] and "a: task text unverified" in result["reasons"][0]


def test_a_legacy_suite_run_without_fingerprints_is_unverified():
    bench, _ = launch()
    for case in bench["cases"]:
        case.pop("issue_fingerprint")
    assert suite_mod.task_check(bench, verified())["unchecked"]["retry"] == (
        "no issue fingerprint was captured"
    )


def test_a_resumed_run_is_checked_against_its_issues_again():
    bench, _ = launch()
    assert check_issues(bench, verified()) is bench
    retitled = _retitled("Renamed")
    legacy = stored_bench()  # not launched from a suite version: nothing captured to check
    assert check_issues(legacy, retitled) is legacy
    with pytest.raises(ConflictError, match="not be dispatched"):
        check_issues(bench, retitled)
    recorded = check_issues(bench, retitled, accept=True)
    assert recorded["issue_drift"][0]["title"] == "Renamed"
    check_manifest(recorded)  # drift is recorded beside the manifest, not in it
    # Drift already accepted is not asked about again; new drift is.
    assert check_issues(recorded, retitled) is recorded
    with pytest.raises(ConflictError):
        check_issues(recorded, _retitled("Renamed again"))


def test_an_agent_the_catalog_no_longer_describes_is_kept_by_name():
    v = version()
    bench, _ = launch(v=v)
    gone = catalog()
    gone["workflows"][0]["judges"] = []
    assert suite_mod._agent(gone, "build", "judge", "judges") == {"name": "judge"}
    assert suite_mod._agent(gone, "other", "judge", "judges") == {"name": "judge"}
    assert bench["manifest"]["judge"]["model"] == "gpt"


@pytest.mark.parametrize(
    "tamper",
    [
        lambda b: b["arms"].update({"z": "sonnet"}),
        lambda b: b["arms"].update({"a": "sonnet"}),
        lambda b: b.update({"judge": None}),
        lambda b: b.update({"trials": 3}),
        lambda b: b["cases"].pop(),
        lambda b: b["manifest"].update({"actor": "mallory"}),
        lambda b: b["manifest"]["arms"]["a"].update({"model": "other"}),
        # The same case ids, dispatched with other inputs.
        lambda b: b["cases"][1].update({"base_sha": "f" * 40}),
        lambda b: b["cases"][1]["hidden_tests"].update({"sha": "f" * 40}),
        lambda b: b["cases"][1]["hidden_tests"].update({"command": "true"}),
        lambda b: b["cases"][1]["hidden_tests"].update({"expectedTotal": 1}),
        lambda b: b["cases"][0].update({"issue": 99}),
        lambda b: b["cases"][0].update({"hidden_tests": pinned_hidden()}),
    ],
)
def test_a_run_that_no_longer_matches_its_manifest_is_not_dispatched(tamper):
    bench, _ = launch()
    tamper(bench)
    with pytest.raises(ConflictError, match="no longer matches"):
        check_manifest(bench)


# --------------------------------------------------------------------------- #
# Comparable runs
# --------------------------------------------------------------------------- #


def test_runs_compare_across_model_releases_only_on_the_same_suite_and_grading():
    v = version()
    a, _ = launch({"run_id": "a"}, v=v)
    newer = verified(configVersion=8)
    newer["workflows"][0]["builders"][0]["model"] = "mistral-6-flash"
    b, _ = launch({"run_id": "b", "arms": {"x": "flash"}}, newer, v=v)
    result = comparability([a, b])
    assert result["comparable"] and result["reasons"] == []
    assert grading_identity(a)["hash"] == grading_identity(b)["hash"]
    assert result["runs"][1]["arms"]["x"]["model"] == "mistral-6-flash"
    assert not comparability([a])["comparable"]  # one run compares with nothing

    rejudged = verified()
    rejudged["workflows"][0]["judges"][0]["model"] = "gpt-6"
    c, _ = launch({"run_id": "c"}, rejudged, v=v)
    assert "graded with another judge" in comparability([a, c])["reasons"][0]
    d, _ = launch({"run_id": "d", "judge": None}, v=v)
    assert "another judge" in comparability([a, d])["reasons"][0]
    e = copy.deepcopy(a)
    e["run_id"], e["manifest"]["workflow"] = "e", "other"
    assert "another workflow" in comparability([a, e])["reasons"][0]

    store = SuiteStore(FakeTable())
    store.save("core", content(), source="bench")
    v2 = store.save("core", revise(content(), drop=["docs"]), source="clone")[0]
    f, _ = launch({"run_id": "f"}, v=v2)
    assert "ran other cases" in comparability([a, f])["reasons"][0]

    legacy = stored_bench("legacy")
    result = comparability([a, legacy])
    assert not result["comparable"] and "not launched from a suite version" in result["reasons"][0]
    assert result["runs"][1]["grading"] is None
    assert result["runs"][1]["arms"] == {"flash-low": {"name": "flash"}}


# --------------------------------------------------------------------------- #
# The routes
# --------------------------------------------------------------------------- #


def make_app(table: FakeTable, updraft: FakeUpdraft | None) -> FastAPI:
    application = FastAPI()
    register_exception_handlers(application)
    application.include_router(benches.router, prefix="/api/v1")
    application.include_router(suites.router, prefix="/api/v1")
    application.dependency_overrides[benches.get_bench_store] = lambda: BenchStore(table)
    application.dependency_overrides[suites.get_suite_store] = lambda: SuiteStore(table)
    if updraft is not None:
        application.dependency_overrides[benches.get_updraft] = updraft.client
    application.dependency_overrides[agent_jobs.get_agent_job_store] = lambda: AgentJobStore(table)
    application.dependency_overrides[suites.get_optional_updraft] = (
        updraft.client if updraft is not None else (lambda: None)
    )
    return application


@pytest.fixture
def table() -> FakeTable:
    table = FakeTable()
    BenchStore(table).create(stored_bench())
    return table


@pytest.fixture
def updraft() -> FakeUpdraft:
    fake = FakeUpdraft()
    fake.catalog = verified()
    return fake


@pytest.fixture
async def client(table, updraft) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=make_app(table, updraft))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


async def test_a_suite_is_snapshotted_revised_cloned_exported_and_imported(client):
    made = await client.post("/api/v1/suites", json={"suite_id": "core", "bench": "pilot"})
    assert made.status_code == 201
    first = made.json()
    assert first["created"] and first["revision"] == 1 and first["source"] == "bench"
    assert first["cases"][1]["issue_title"] == "Retry backoff"
    same = (await client.post("/api/v1/suites", json={"suite_id": "core", "bench": "pilot"})).json()
    assert not same["created"] and same["revision"] == 1

    revised = await client.post(
        "/api/v1/suites",
        json={
            "suite_id": "core",
            "from": {"suite_id": "core", "revision": 1},
            "difficulty": {"retry": "hard"},
            "tags": {"docs": ["docs"]},
            "drop": [],
            "description": "harder",
        },
    )
    second = revised.json()
    assert second["revision"] == 2 and second["parent"]["hash"] == first["hash"]
    assert second["source"] == "clone" and second["source_ref"] == "core@1"

    clone = (
        await client.post("/api/v1/suites", json={"suite_id": "copy", "from": {"suite_id": "core"}})
    ).json()
    assert clone["revision"] == 1 and clone["hash"] == second["hash"]

    exported = (await client.get("/api/v1/suites/core/revisions/1")).json()
    assert exported["hash"] == first["hash"]
    assert (await client.get("/api/v1/suites/core/revisions/latest")).json()["revision"] == 2
    imported = (
        await client.post("/api/v1/suites", json={"suite_id": "imported", "document": exported})
    ).json()
    assert imported["hash"] == first["hash"] and imported["source"] == "import"
    exported["cases"][0]["tags"] = ["edited"]
    edited = await client.post("/api/v1/suites", json={"suite_id": "x", "document": exported})
    assert edited.status_code == 400

    listed = (await client.get("/api/v1/suites")).json()["items"]
    assert {item["suite_id"] for item in listed} == {"core", "copy", "imported"}
    history = (await client.get("/api/v1/suites/core")).json()
    assert [r["revision"] for r in history["revisions"]] == [1, 2]
    assert "cases" not in history["revisions"][0]
    assert (await client.get("/api/v1/suites/missing")).status_code == 404
    assert (await client.get("/api/v1/suites/core/revisions/0")).status_code == 400
    assert (await client.get("/api/v1/suites/core/revisions/abc")).status_code == 400
    assert (await client.get("/api/v1/suites/core/revisions/9")).status_code == 404


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"suite_id": "no spaces", "bench": "pilot"}, 400),
        ({"suite_id": "core"}, 400),
        ({"suite_id": "core", "bench": "pilot", "document": {}}, 400),
        ({"suite_id": "core", "bench": "missing"}, 404),
        ({"suite_id": "core", "from": "core"}, 400),
        ({"suite_id": "core", "bench": "pilot", "tags": ["x"]}, 400),
        ({"suite_id": "core", "bench": "pilot", "drop": "docs"}, 400),
        ({"suite_id": "core", "bench": "pilot", "drop": ["nope"]}, 400),
    ],
)
async def test_a_suite_request_that_cannot_be_saved_is_refused(client, body, status):
    assert (await client.post("/api/v1/suites", json=body)).status_code == status


async def test_without_updraft_a_snapshot_fingerprints_the_issue_number_alone(table):
    transport = httpx.ASGITransport(app=make_app(table, None))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        made = (await ac.post("/api/v1/suites", json={"suite_id": "core", "bench": "pilot"})).json()
    assert made["cases"][1]["issue_title"] is None


def test_without_a_table_or_updraft_the_routes_say_so():
    from nimbus.config import Settings

    with pytest.raises(benches.BenchesUnavailableError):
        suites.get_suite_store(Settings(eval_table=None))
    assert suites.get_optional_updraft(Settings(updraft_url=None)) is None
    connected = suites.get_optional_updraft(
        Settings(updraft_url="https://u.example", updraft_api_key="upd_live_0123456789abcdef")
    )
    assert connected is not None
    store = suites.get_suite_store(Settings(eval_table="t", aws_region="us-east-1"))
    assert isinstance(store, SuiteStore)


async def dispatch(
    client: httpx.AsyncClient, run_id: str, pass_id: str, **extra: Any
) -> httpx.Response:
    """One dispatch call cleared by the run's preflight, as the app and CLI make it (#97)."""
    checked = (await client.post(f"/api/v1/benches/{run_id}/preflight")).json()
    body = {"pass": pass_id, "plan": checked["plan"], "acknowledge": checked["acknowledge"]}
    return await client.post(f"/api/v1/benches/{run_id}/dispatch", json={**body, **extra})


async def test_a_launched_run_goes_through_the_preflight_and_its_own_checks(client, table, updraft):
    """launch -> preflight -> dispatch: #97's clearance and #96's manifest, issue and task
    checks all run on the same dispatch, and recording an unverified task never changes the
    plan the preflight cleared."""
    await client.post("/api/v1/suites", json={"suite_id": "core", "bench": "pilot"})
    spec = {"run_id": "run-a", "workflow": "build", "judge": "judge", "arms": {"a": "flash"}}
    assert (
        await client.post("/api/v1/suites/core/revisions/1/launch", json=spec)
    ).status_code == 201
    url = "/api/v1/benches/run-a/dispatch"

    checked = (await client.post("/api/v1/benches/run-a/preflight")).json()
    assert checked["blockers"] == [] and checked["warnings"] and checked["acknowledge"]
    assert checked["cells"]["to_send"] == 2

    # No plan, or another one: refused before anything is sent.
    for body in ({"pass": "p1"}, {"pass": "p1", "plan": "0" * 16}):
        refused = await client.post(url, json=body)
        assert refused.status_code == 409
        assert refused.json()["error"]["code"] == "preflight_plan_changed"
    # The plan, but warnings not confirmed.
    unconfirmed = await client.post(url, json={"pass": "p1", "plan": checked["plan"]})
    assert unconfirmed.status_code == 409
    assert unconfirmed.json()["error"]["code"] == "preflight_unacknowledged"
    assert not [r for r in updraft.requests if r.method == "POST"]

    # The issue bodies are not shown now: the dispatch records the unverified task text on
    # the run, and the plan it was cleared for still holds.
    updraft.catalog = verified(
        issues=[{"number": i["number"], "title": i["title"]} for i in ISSUES]
    )
    again = (await client.post("/api/v1/benches/run-a/preflight")).json()
    assert again["plan"] == checked["plan"]
    sent = await client.post(
        url, json={"pass": "p1", "plan": again["plan"], "acknowledge": again["acknowledge"]}
    )
    assert sent.status_code == 200 and len(sent.json()["sent"]) == 2
    assert sent.json()["task_unverified"]["retry"] == "the catalog does not show the issue's body"
    stored = BenchStore(table).require("run-a")
    assert set(stored["task_unverified"]) == {"docs", "retry"}
    check_manifest(stored)

    # The manifest check comes first: a tampered run is refused whatever plan it names.
    stored = BenchStore(table).require("run-a")
    BenchStore(table).save({**stored, "trials": 2}, expected_version=stored["version"])
    tampered = await client.post(url, json={"pass": "p2", "plan": checked["plan"]})
    assert tampered.status_code == 409 and "frozen experiment manifest" in tampered.text


async def test_a_launched_run_dispatches_resumes_and_compares(client, table, updraft):
    await client.post("/api/v1/suites", json={"suite_id": "core", "bench": "pilot"})
    spec = {"run_id": "run-a", "workflow": "build", "judge": "judge", "arms": {"a": "flash"}}
    launched = await client.post("/api/v1/suites/core/revisions/1/launch", json=spec)
    assert launched.status_code == 201
    run = launched.json()
    assert run["progress"] == {"dispatched": 0, "refused": 0, "unsent": 2}
    assert run["warnings"] == [] and run["manifest"]["plan"]["cells"] == 2

    # The plan is frozen: nothing is added to it.
    arm = await client.post("/api/v1/benches/run-a/arms", json={"name": "b", "agent": "sonnet"})
    assert arm.status_code == 409
    case = await client.post("/api/v1/benches/run-a/cases", json={"id": "new", "issue": 17})
    assert case.status_code == 409

    # One cell refused: the resumed dispatch sends only it, with the same base.
    updraft.answers.append(httpx.Response(409, json={"disposition": "throttled"}))
    first = (await dispatch(client, "run-a", "p1")).json()
    assert (len(first["sent"]), len(first["refused"])) == (1, 1)
    sent_before = len([r for r in updraft.requests if r.method == "POST"])
    resumed = (await dispatch(client, "run-a", "p2")).json()
    assert (len(resumed["sent"]), resumed["remaining"]) == (1, 0)
    posts = [json.loads(r.content) for r in updraft.requests if r.method == "POST"]
    assert len(posts) == sent_before + 1
    assert {p["baseSha"] for p in posts} <= {BASE, OTHER}
    done = (await dispatch(client, "run-a", "p3")).json()
    assert done["sent"] == [] and done["remaining"] == 0

    # A second run of the same version with another arm compares; a hand-built one does not.
    await client.post(
        "/api/v1/suites/core/revisions/latest/launch",
        json={**spec, "run_id": "run-b", "arms": {"b": "sonnet"}},
    )
    same = (await client.get("/api/v1/suites/compare?run=run-a&run=run-b")).json()
    assert same["comparable"] is True
    mixed = (await client.get("/api/v1/suites/compare?run=run-a&run=pilot")).json()
    assert mixed["comparable"] is False
    assert (await client.get("/api/v1/suites/compare?run=run-a")).status_code == 400
    assert (await client.get("/api/v1/suites/compare?run=run-a&run=nope")).status_code == 404
    runs = (await client.get("/api/v1/suites/core/revisions/1/runs")).json()
    assert {r["run_id"] for r in runs["items"]} == {"run-a", "run-b"}
    assert len({r["grading"]["hash"] for r in runs["items"]}) == 1

    # An issue changed since capture: the resume is refused, or accepted and recorded.
    updraft.catalog = _retitled("Renamed")
    stale = await dispatch(client, "run-a", "p5")
    assert stale.status_code == 409 and stale.json()["error"]["detail"]["issue_drift"]
    accepted = await dispatch(client, "run-a", "p6", accept_issue_drift=True)
    assert accepted.status_code == 200
    assert BenchStore(table).require("run-a")["issue_drift"][0]["case"] == "retry"
    after = (await client.get("/api/v1/suites/compare?run=run-a&run=run-b")).json()
    assert after["comparable"] is False
    updraft.catalog = catalog()

    # A stored run changed behind the manifest's back is not dispatched.
    stored = BenchStore(table)
    bench = stored.require("run-b")
    stored.save({**bench, "trials": 2}, expected_version=bench["version"])
    tampered = await dispatch(client, "run-b", "p4")
    assert tampered.status_code == 409


# --------------------------------------------------------------------------- #
# The CLI
# --------------------------------------------------------------------------- #


@pytest.fixture
def local(tmp_path, monkeypatch, table, updraft) -> FakeTable:
    """``--local`` answered by the real routes over the fake table and Updraft."""
    monkeypatch.setenv("NIMBUS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.delenv("EVALHARNESS_CONFIG_DIR", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(bench_cli, "_local_app", lambda: make_app(table, updraft))
    return table


def cli(*argv: str) -> types.SimpleNamespace:
    out, err = io.StringIO(), io.StringIO()
    code = main(["bench", "suite", *argv, "--local"], stdout=out, stderr=err)
    return types.SimpleNamespace(code=code, out=out.getvalue(), err=err.getvalue())


def test_the_cli_snapshots_lists_shows_clones_exports_and_imports(local, tmp_path):
    assert "no suites stored yet" in cli("list").err
    made = cli("snapshot", "pilot", "--suite-id", "core", "--difficulty", "retry=hard")
    assert made.code == 0 and made.out == "core@1\n" and "saved core@1" in made.err
    assert (
        "unchanged"
        in cli("snapshot", "pilot", "--suite-id", "core", "--difficulty", "retry=hard").err
    )
    assert json.loads(cli("snapshot", "pilot", "--suite-id", "core", "--json").out)["revision"] == 2

    listed = cli("list")
    assert "core@2" in listed.out and "acme/sandbox" in listed.out
    assert json.loads(cli("list", "--json").out)["items"][0]["revisions"] == 2

    shown = cli("show", "core@1")
    assert "hard" in shown.out and "valid" in shown.out and BASE[:12] in shown.out
    assert json.loads(cli("show", "core", "--json").out)["revision"] == 2

    revised = cli("clone", "core@1", "--to", "core", "--tags", "docs=a,b", "--drop", "retry")
    assert revised.out == "core@3\n"
    assert cli("clone", "core@3", "--to", "copy").out == "copy@1\n"

    path = tmp_path / "core.json"
    assert cli("export", "core@1", "--out", str(path)).code == 0
    assert json.loads(cli("export", "core@1").out)["hash"] == json.loads(path.read_text())["hash"]
    assert cli("import", str(path), "--suite-id", "again").out == "again@1\n"
    assert cli("import", str(tmp_path / "missing.json"), "--suite-id", "x").code == 1

    assert cli("show", "no spaces").code == 1
    assert cli("snapshot", "pilot", "--suite-id", "x", "--difficulty", "nope").code == 1


def test_the_cli_launches_resumes_and_compares_runs(local, updraft):
    cli("snapshot", "pilot", "--suite-id", "core")
    launched = cli(
        "launch", "core@1", "--workflow", "build", "--judge", "judge",
        "--arm", "a=flash", "--run-id", "run-a", "--yes",
    )  # fmt: skip
    assert launched.code == 0 and launched.out == "run-a\n"
    assert "| preflight: 2 of 2 job(s) to send" in launched.err
    assert "launched run-a from core@1" in launched.err and "2 cell(s) sent" in launched.err

    waiting = cli(
        "launch", "core", "--workflow", "build", "--judge", "judge", "--arm", "b=sonnet",
        "--run-id", "run-b", "--no-dispatch", "--json",
    )  # fmt: skip
    assert json.loads(waiting.out)["dispatch"] is None
    updraft.answers.append(httpx.Response(409, json={"disposition": "throttled"}))
    partial = cli("dispatch", "run-b", "--yes")
    assert partial.code == 1 and "1 refused" in partial.err and "refused docs x b" in partial.err
    resumed = cli("dispatch", "run-b", "--json", "--yes")
    assert resumed.code == 0 and json.loads(resumed.out)["sent"] == 1

    compared = cli("compare", "run-a", "run-b")
    assert compared.code == 0 and "comparable" in compared.out
    against = cli("compare", "run-a", "pilot")
    assert (
        against.code == 1 and "NOT comparable" in against.out and "no suite version" in against.out
    )
    assert json.loads(cli("compare", "run-a", "run-b", "--json").out)["comparable"] is True

    refused = cli("launch", "core", "--workflow", "build", "--arm", "nope")
    assert refused.code == 1


def test_the_cli_refuses_a_changed_issue_unless_accepted(local, monkeypatch, updraft):
    cli("snapshot", "pilot", "--suite-id", "core")
    cli("launch", "core", "--workflow", "build", "--arm", "a=flash", "--run-id", "early",
        "--no-dispatch")  # fmt: skip
    updraft.catalog = _retitled("Renamed")
    argv = ("launch", "core", "--workflow", "build", "--arm", "a=flash", "--no-dispatch")
    refused = cli(*argv)
    assert refused.code == 1 and "not the task captured" in refused.err
    accepted = cli(*argv, "--accept-issue-drift")
    assert accepted.code == 0 and "warning: retry: issue #17 is not the task" in accepted.err
    # A run launched before the issue changed is refused on resume, unless accepted.
    assert cli("dispatch", "early", "--yes").code == 1
    assert cli("dispatch", "early", "--yes", "--accept-issue-drift").code == 0
    assert "issues that changed" in cli("compare", "early", accepted.out.strip()).out


def test_a_launch_with_no_arms_is_refused_before_any_request():
    with pytest.raises(Exception, match="at least one --arm"):
        import asyncio

        asyncio.run(
            bench_suite._launch(
                types.SimpleNamespace(ref="core", arm=[]), io.StringIO(), io.StringIO()
            )
        )


def test_a_suite_reference_names_a_revision_or_the_latest():
    assert bench_suite.parse_ref("core") == ("core", "latest")
    assert bench_suite.parse_ref("core@4") == ("core", "4")
    for bad in ("core@x", "@1", "no spaces"):
        with pytest.raises(Exception, match="expected SUITE_ID"):
            bench_suite.parse_ref(bad)


def test_the_cli_says_when_task_text_could_not_be_verified(local, updraft):
    cli("snapshot", "pilot", "--suite-id", "core")
    cli("launch", "core", "--workflow", "build", "--arm", "a=flash", "--run-id", "r",
        "--no-dispatch")  # fmt: skip
    updraft.catalog = verified(issues=[{"number": 17, "title": "Retry backoff"}])
    result = cli("dispatch", "r", "--json", "--yes")
    assert result.code == 0
    assert "warning: task text unverified for 2 case(s) (docs, retry)" in result.err
    assert "|   docs: the catalog does not list issue #18" in result.err
    assert json.loads(result.out)["task_unverified"]["retry"] == (
        "the catalog does not show the issue's body"
    )
    assert "task text unverified" in cli("compare", "r", "pilot").out


def test_the_cli_dispatches_only_what_the_preflight_cleared(local, updraft, monkeypatch):
    """``launch`` and ``dispatch`` show the preflight; warnings need a yes, blockers stop."""
    from nimbus.cli import bench_preflight

    cli("snapshot", "pilot", "--suite-id", "core")
    asked: list[str] = []
    monkeypatch.setattr(bench_preflight, "confirm", lambda q, err: asked.append(q) or False)
    argv = ("launch", "core", "--workflow", "build", "--arm", "a=flash", "--run-id", "r")
    declined = cli(*argv)
    assert declined.code == 2 and declined.out == "r\n"
    assert "| warning:" in declined.err and "confirm the preflight's warnings" in declined.err
    assert "launched, not dispatched: nimbus bench suite dispatch r" in declined.err
    assert asked and "despite" in asked[0]
    assert not [r for r in updraft.requests if r.method == "POST"]
    assert cli("dispatch", "r").code == 2  # declined again: nothing sent

    monkeypatch.setattr(bench_preflight, "confirm", lambda q, err: True)
    confirmed = cli("dispatch", "r", "--json")
    assert confirmed.code == 0 and json.loads(confirmed.out)["sent"] == 2
    posts = [r for r in updraft.requests if r.method == "POST"]
    assert len(posts) == 2

    # A blocker stops it whatever --yes says: Updraft no longer has the arm's agent.
    gone = verified()
    gone["workflows"][0]["builders"] = gone["workflows"][0]["builders"][1:]
    cli(*argv[:-2], "--run-id", "s", "--no-dispatch")
    updraft.catalog = gone
    blocked = cli("dispatch", "s", "--yes")
    assert blocked.code == 2 and "| blocker:" in blocked.err
    assert "the preflight found blockers" in blocked.err
    # Declined with --json: the run is there, nothing was dispatched.
    updraft.catalog = verified()
    monkeypatch.setattr(bench_preflight, "confirm", lambda q, err: False)
    declined_json = cli(*argv[:-2], "--run-id", "u", "--json")
    assert declined_json.code == 2
    assert json.loads(declined_json.out) == {
        "bench": json.loads(declined_json.out)["bench"],
        "dispatch": None,
    }
    assert json.loads(declined_json.out)["bench"]["run_id"] == "u"
