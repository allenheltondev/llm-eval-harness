"""Grading fixtures on benches and suites, and the evidence recorded of them.

Fixtures are checked when stored; validation and grade evidence is held to the fixture and
to itself before it is stored; dispatch refuses the cells of a graded task with no ``ok``
validation and pins every request of a task that names its base; the report ranks only
once every decided job of a graded task is graded under its one current validation. A
bench with none of this dispatches and reports exactly as before.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nimbus.agentjobs import fixtures
from nimbus.agentjobs.benches import BenchStore, add_task, add_team, new_bench, run_bench
from nimbus.agentjobs.evidence import GradesBody, record_grades
from nimbus.agentjobs.grades import GradeStore, GradingRequest, JobGrade
from nimbus.agentjobs.schemas import JobFinished
from nimbus.agentjobs.store import AgentJobStore
from nimbus.agentjobs.suites import SuiteStore, from_bench, suite_content, version_hash
from nimbus.agentjobs.validations import ValidationStore
from nimbus.cli import bench as cli_bench
from nimbus.cli import bench_grading
from nimbus.errors import BadRequestError, ConflictError, register_exception_handlers
from nimbus.routers import agent_jobs, benches, suites
from tests.fake_table import FakeTable
from tests.test_agentjobs_benchmark import bench_detail
from tests.test_benches import FakeUpdraft, catalog

REPOSITORY = "acme/sandbox"
BASE = "b" * 40
HIDDEN_SHA = "d" * 40
REFERENCE_SHA = "e" * 40
FAULT_SHA = "f" * 40
DIGEST = "9" * 64
IMAGE = "node:22@sha256:" + "0" * 64
REMOTE = "git@github.com:acme/grading.git"
GRADING = {"remote": REMOTE, "image": IMAGE}
HIDDEN = {
    "ref": "refs/nimbus/hidden/retry-v1",
    "sha": HIDDEN_SHA,
    "paths": ["tests/hidden/"],
    "command": "npx vitest run tests/hidden --reporter=junit --outputFile=hidden-report.xml",
    "report": "hidden-report.xml",
    "expected_total": 4,
}
REFERENCE = "refs/nimbus/reference/retry-v1"
FAULT = "refs/nimbus/fault/retry-race"
HEADS = {"flash": "1" * 40, "sonnet": "2" * 40}


def graded_task(**overrides: Any) -> dict[str, Any]:
    task = {
        "id": "retry",
        "issue": 17,
        "base": BASE,
        "hidden_tests": copy.deepcopy(HIDDEN),
        "reference": REFERENCE,
        "faults": [FAULT],
    }
    task.update(overrides)
    return {key: value for key, value in task.items() if value is not None}


def identity(task: dict[str, Any] | None = None) -> dict[str, Any]:
    found = fixtures.identity(REPOSITORY, task or graded_task(), GRADING)
    assert found is not None
    return found


def key(task: dict[str, Any] | None = None) -> str:
    return fixtures.key_of(identity(task))


def run(status: str, **overrides: Any) -> dict[str, Any]:
    found = {
        "failed": {"status": "failed", "passed": 2, "failed": 2, "failed_known": 2},
        "passed": {"status": "passed", "passed": 4, "failed": 0},
    }[status]
    return {
        "errored": 0,
        "total": 4,
        "tests_digest": DIGEST,
        "exit_code": 0 if status == "passed" else 1,
        "timed_out": False,
        "duration_ms": 120,
        **found,
        **overrides,
    }


def evidence(task: dict[str, Any] | None = None, **overrides: Any) -> dict[str, Any]:
    """An ``ok`` validation of ``task``, as ``bench validate --json`` reports it, with when
    it ran and who ran it."""
    task = task or graded_task()
    found = identity(task)
    body: dict[str, Any] = {
        "task_id": task["id"],
        "status": "ok",
        "ok": True,
        "key": fixtures.key_of(found),
        "identity": found,
        "ref": task["hidden_tests"]["ref"],
        "sha": task["hidden_tests"]["sha"],
        "base_sha": task["base"],
        "reference": task.get("reference"),
        "reference_sha": REFERENCE_SHA,
        "expected_total": task["hidden_tests"]["expected_total"],
        "tests_digest": DIGEST,
        "image": IMAGE,
        "isolation": {
            "separate_remote": True,
            "checked": [HIDDEN["ref"], HIDDEN_SHA, REFERENCE, REFERENCE_SHA, FAULT, FAULT_SHA],
            "exposed": [],
        },
        "base_runs": [run("failed") for _ in range(3)],
        "reference_runs": [run("passed") for _ in range(3)],
        "faults": [{"fault": f, "sha": FAULT_SHA, **run("failed")} for f in task.get("faults", [])],
        "error": None,
        "validated_at": "2026-12-20T10:00:00+00:00",
        "validated_by": "grader@laptop",
    }
    body.update(overrides)
    return body


def problems(body: dict[str, Any], task: dict[str, Any] | None = None) -> list[str]:
    return fixtures.validation_problems(
        fixtures.ValidationEvidence.model_validate(body), identity(task)
    )


def graded_bench(**spec: Any) -> dict[str, Any]:
    b = new_bench(
        {"benchmark_id": "gb", "workflow": "build", "grading": GRADING, **spec}, catalog()
    )
    b = add_team(add_team(b, "flash"), "sonnet")
    return add_task(b, graded_task())


# --------------------------------------------------------------------------- #
# The fixture
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("drop", "missing"),
    [
        ("base", "base"),
        ("reference", "reference"),
        ("hidden_tests", "hidden_tests"),
    ],
)
def test_a_partial_fixture_is_refused_naming_what_is_missing(drop, missing):
    b = new_bench({"benchmark_id": "gb", "workflow": "build", "grading": GRADING}, catalog())
    with pytest.raises(BadRequestError, match=f"missing: {missing}") as raised:
        add_task(b, graded_task(**{drop: None}))
    assert raised.value.detail["task"] == "retry"


def test_a_graded_task_needs_a_grading_remote_and_image_from_somewhere():
    plain = new_bench({"benchmark_id": "gb", "workflow": "build"}, catalog())
    with pytest.raises(BadRequestError, match="missing: grading"):
        add_task(plain, graded_task())
    # Its own grading will do, over (or without) the bench's.
    own = add_task(plain, graded_task(grading=dict(GRADING)))
    assert own["tasks"][0]["grading"] == GRADING


def test_a_fixture_field_alone_still_makes_the_task_graded():
    b = new_bench({"benchmark_id": "gb", "workflow": "build", "grading": GRADING}, catalog())
    with pytest.raises(BadRequestError, match="missing: base, hidden_tests, reference"):
        add_task(b, {"id": "x", "issue": 17, "faults": [FAULT]})


@pytest.mark.parametrize(
    ("grading", "message"),
    [
        ({"remote": REMOTE, "image": "node:22"}, "pinned by digest"),
        (
            {"remote": "https://bot:ghp_secret@github.com/acme/grading", "image": IMAGE},
            "credential",
        ),
        ({"remote": "https://ghp_secret@github.com/acme/grading", "image": IMAGE}, "credential"),
        ({"remote": REMOTE, "image": IMAGE, "runtime": "lxc"}, "runtime"),
        ({"remote": REMOTE, "image": IMAGE, "password": "x"}, "unknown key"),
    ],
)
def test_grading_is_a_remote_without_credentials_and_a_pinned_image(grading, message):
    with pytest.raises(BadRequestError, match=message):
        new_bench({"benchmark_id": "gb", "workflow": "build", "grading": grading}, catalog())


def test_a_hidden_test_spec_follows_the_clis_rules():
    b = new_bench({"benchmark_id": "gb", "workflow": "build", "grading": GRADING}, catalog())
    for bad, message in (
        ({**HIDDEN, "command": "npm test"}, "package.json"),
        ({k: v for k, v in HIDDEN.items() if k != "report"}, "report"),
        ({k: v for k, v in HIDDEN.items() if k != "expected_total"}, "expected_total"),
        ({**HIDDEN, "ref": "refs/heads/main"}, "ref"),
    ):
        with pytest.raises(BadRequestError, match=message):
            add_task(b, graded_task(hidden_tests=bad))


def test_a_base_alone_pins_an_ungraded_task():
    b = add_task(
        new_bench({"benchmark_id": "gb", "workflow": "build"}, catalog()),
        {"id": "p", "issue": 17, "base": BASE},
    )
    assert b["tasks"][0] == {"id": "p", "issue": 17, "tags": [], "base": BASE}
    with pytest.raises(BadRequestError, match="40-character"):
        add_task(b, {"id": "q", "issue": 17, "base": "abc123"})


def test_a_fixture_never_changes_but_tags_still_do():
    b = graded_bench()
    retagged = add_task(b, {"id": "retry", "issue": 17, "tags": ["ui"]})
    assert retagged["tasks"][0]["tags"] == ["ui"] and retagged["tasks"][0]["base"] == BASE
    assert add_task(b, graded_task(tags=["ui"]))["tasks"][0]["tags"] == ["ui"]
    with pytest.raises(ConflictError, match="never changes"):
        add_task(b, graded_task(base="c" * 40))


def test_a_task_without_a_fixture_is_stored_exactly_as_before():
    b = add_task(
        new_bench({"benchmark_id": "gb", "workflow": "build"}, catalog()), {"id": "t", "issue": 17}
    )
    assert b["tasks"] == [{"id": "t", "issue": 17, "tags": []}]
    assert "grading" not in b and "single_agent_teams" not in b


def test_the_clis_validation_key_is_the_stacks():
    """A validation the CLI keys is the one a stored task's fixture keys: one record."""
    suite = cli_bench.Suite(
        url="https://updraft.example.com",
        repository=REPOSITORY,
        workflow="build",
        actor="allen",
        teams=["flash"],
        tasks=[graded_task()],
        grading=dict(GRADING),
    )
    task = suite.tasks[0]
    assert bench_grading.validation_key(suite, task) == key()
    assert bench_grading.validation_identity(suite, task) == identity()


# --------------------------------------------------------------------------- #
# Suite versions
# --------------------------------------------------------------------------- #


def test_a_suite_hash_covers_every_fixture_field():
    first = suite_content(REPOSITORY, [graded_task()], GRADING)
    digest = version_hash(first)
    for changed in (
        suite_content(REPOSITORY, [graded_task(base="c" * 40)], GRADING),
        suite_content(REPOSITORY, [graded_task(faults=[FAULT, "refs/nimbus/fault/x"])], GRADING),
        suite_content(
            REPOSITORY, [graded_task(hidden_tests={**HIDDEN, "expected_total": 5})], GRADING
        ),
        suite_content(
            REPOSITORY, [graded_task()], {**GRADING, "image": "node:23@sha256:" + "1" * 64}
        ),
        suite_content(REPOSITORY, [graded_task(grading={**GRADING, "network": "bridge"})], GRADING),
    ):
        assert version_hash(changed) != digest
    assert version_hash(suite_content(REPOSITORY, [graded_task()], GRADING)) == digest


def test_a_suite_without_fixtures_hashes_as_it_always_did():
    plain = suite_content(REPOSITORY, [{"id": "t", "issue": 17}])
    assert "grading" not in plain and set(plain["tasks"][0]) == {
        "id",
        "issue",
        "issue_title",
        "tags",
        "difficulty",
    }
    assert version_hash(plain) == fixtures_free_hash(plain)


def fixtures_free_hash(content: dict[str, Any]) -> str:
    from nimbus.agentjobs.suites import content_hash

    return content_hash({k: content[k] for k in ("format", "repository", "tasks")})


def test_a_suite_refuses_a_partial_fixture():
    with pytest.raises(BadRequestError, match="missing: reference"):
        suite_content(REPOSITORY, [graded_task(reference=None)], GRADING)


def test_a_snapshot_and_a_launch_keep_the_fixture():
    b = graded_bench()
    content = from_bench(b)
    assert content["grading"] == GRADING
    assert content["tasks"][0]["hidden_tests"] == HIDDEN
    version = {**content, "suite_id": "s", "revision": 1, "hash": version_hash(content)}
    from nimbus.agentjobs.suites import launch_bench

    launched = launch_bench(version, {"workflow": "build", "teams": ["flash"]}, catalog())
    assert launched["grading"] == GRADING
    assert fixtures.validation_key(REPOSITORY, launched["tasks"][0], launched["grading"]) == key()


# --------------------------------------------------------------------------- #
# Validation evidence
# --------------------------------------------------------------------------- #


def test_ok_evidence_of_exactly_the_fixture_holds_together():
    assert problems(evidence()) == []


@pytest.mark.parametrize(
    ("change", "field"),
    [
        (lambda e: e["identity"].update(base="c" * 40), "identity.base"),
        (
            lambda e: e["identity"]["hidden_tests"].update(command="pytest"),
            "identity.hidden_tests.command",
        ),
        (lambda e: e["identity"].update(faults=[]), "identity.faults"),
        (
            lambda e: e["identity"]["sandbox"].update(image="node:23@sha256:" + "1" * 64),
            "identity.sandbox",
        ),
        (lambda e: e.update(key="0" * 64), "key"),
        (lambda e: e.update(expected_total=5), "expected_total"),
        (lambda e: e.update(ok=False), "ok"),
        (lambda e: e["isolation"].update(exposed=[REFERENCE]), "isolation.exposed"),
        (lambda e: e["isolation"].update(separate_remote=False), "isolation.separate_remote"),
        (lambda e: e.update(reference_sha=None), "reference_sha"),
        (lambda e: e.update(error="git fetch failed"), "error"),
        (lambda e: e.update(tests_digest="8" * 64), "tests_digest"),
        (lambda e: e.update(reference_runs=e["reference_runs"][:2]), "reference_runs"),
        (lambda e: e.update(faults=[]), "faults"),
    ],
)
def test_each_inconsistency_is_refused_naming_its_field(change, field):
    body = evidence()
    change(body)
    if field.startswith("identity") and field != "identity":
        body["key"] = fixtures.key_of(body["identity"])  # a consistent record of another fixture
    found = problems(body)
    assert any(p.startswith(field) for p in found), found


def test_ok_needs_a_failure_by_assertion_on_base_not_an_error():
    for broken in (
        run("failed", failed=0, errored=4, failed_known=0, reason="tests_errored"),
        run("failed", failed=0, failed_known=0, reason="no_report"),
        {"status": "error", "exit_code": None, "timed_out": True},
    ):
        body = evidence(base_runs=[run("failed"), broken, run("failed")])
        assert any(p.startswith("base_runs[1]") for p in problems(body))


def test_ok_needs_the_reference_to_pass_exactly_expected_total_with_none_skipped():
    for short in (
        run("passed", passed=3, total=4),  # a skipped case
        run("passed", passed=5, total=5),
        run("failed"),
    ):
        body = evidence(reference_runs=[run("passed"), run("passed"), short])
        assert any(p.startswith("reference_runs[2]") for p in problems(body))


def test_ok_needs_every_fault_caught():
    body = evidence(faults=[{"fault": FAULT, "sha": FAULT_SHA, **run("passed")}])
    assert any(p.startswith("faults[0]") for p in problems(body))


def test_a_status_must_match_its_evidence():
    assert any("passes_on_base" in p for p in problems(evidence(status="passes_on_base", ok=False)))
    assert (
        problems(
            evidence(
                status="passes_on_base", ok=False, base_runs=[run("passed")], reference_runs=[]
            )
        )
        == []
    )
    assert any("error" in p for p in problems(evidence(status="error", ok=False)))
    assert problems(evidence(status="error", ok=False, error="git fetch failed")) == []


def test_the_clis_own_json_entry_is_accepted_as_evidence():
    """What ``bench validate --json`` prints for a task is the record, as it is."""
    suite = cli_bench.Suite(
        url="https://updraft.example.com",
        repository=REPOSITORY,
        workflow="build",
        actor="allen",
        teams=["flash"],
        tasks=[graded_task()],
        grading=dict(GRADING),
    )
    raw = evidence()
    result = {
        **{k: raw[k] for k in raw if k not in ("validated_at", "validated_by")},
        "key": bench_grading.validation_key(suite, suite.tasks[0]),
        "identity": bench_grading.validation_identity(suite, suite.tasks[0]),
        "base_runs": [{**r, "output_tail": "..."} for r in raw["base_runs"]],
        "reference_runs": [{**r, "output_tail": "..."} for r in raw["reference_runs"]],
        "faults": [{**f, "output_tail": "..."} for f in raw["faults"]],
    }
    entry = {
        **bench_grading._public(result),
        "validated_at": raw["validated_at"],
        "validated_by": "allen",
    }
    assert problems(entry) == []


# --------------------------------------------------------------------------- #
# Freeze commits (``fixture_source``)
# --------------------------------------------------------------------------- #

COMMIT = "7" * 40
SOURCE = {"repo": REMOTE, "commit": COMMIT, "case_path": "cases/retry"}


def sourced_task(**overrides: Any) -> dict[str, Any]:
    sub = {key: HIDDEN[key] for key in ("command", "report", "expected_total")}
    return graded_task(
        **{
            "hidden_tests": sub,
            "reference": None,
            "faults": None,
            "fixture_source": dict(SOURCE),
            **overrides,
        }
    )


def sourced_evidence(**overrides: Any) -> dict[str, Any]:
    task = sourced_task()
    found = identity(task)
    found["files"] = {
        "hidden/tests/hidden/retry.test.ts": "1" * 64,
        "reference.patch": "2" * 64,
        "faults/race.patch": "3" * 64,
    }
    fault = {"fault": "faults/race.patch", "sha": FAULT_SHA, "fault_semantics": "base+fault"}
    return evidence(
        **{
            "key": key(task),
            "identity": found,
            "ref": f"{COMMIT}:cases/retry/hidden",
            "sha": COMMIT,
            "reference": "reference.patch",
            "faults": [{**fault, **run("failed")}],
            "isolation": {"separate_remote": True, "checked": [COMMIT], "exposed": []},
            **overrides,
        }
    )


def test_a_ref_fixtures_key_is_what_it_always_was():
    """Validations on record before ``fixture_source`` existed must still be found."""
    assert set(identity()) == {
        "repository",
        "remote",
        "hidden_tests",
        "base",
        "reference",
        "faults",
        "sandbox",
    }
    canonical = json.dumps(identity(), sort_keys=True).encode()
    assert key() == hashlib.sha256(canonical).hexdigest()


def test_freeze_commit_evidence_is_held_to_the_fixture_and_keyed_without_its_files():
    body = sourced_evidence()
    assert problems(body, sourced_task()) == []
    assert fixtures.key_of(body["identity"]) == key(sourced_task())


@pytest.mark.parametrize("field", ["commit", "case_path", "repo"])
def test_evidence_of_another_freeze_commit_or_case_is_refused(field):
    other = {"commit": "8" * 40, "case_path": "cases/other", "repo": REMOTE + "x"}[field]
    task = sourced_task(fixture_source={**SOURCE, field: other})
    assert key(task) != key(sourced_task())
    found = problems(sourced_evidence(), task)
    assert any(p.startswith(f"identity.fixture_source.{field}:") for p in found), found


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (lambda e: e["identity"].update(files={}), "ok needs the hash of reference.patch"),
        (lambda e: e["identity"]["files"].update({"case.yaml": "1" * 64}), "case.yaml"),
        (lambda e: e["identity"]["files"].update({"reference.patch": "x"}), "expected a SHA-256"),
        (lambda e: e["identity"]["files"].update({"faults/b.patch": "1" * 64}), "faults: ran"),
        (lambda e: e.update(sha=HIDDEN_SHA), "sha:"),
        (lambda e: e["faults"][0].pop("fault_semantics"), "faults[0].fault_semantics"),
        (lambda e: e.update(status="patch_failed", ok=False), "patch_failed names the patch"),
    ],
)
def test_each_freeze_commit_inconsistency_is_refused(change, problem):
    body = sourced_evidence()
    change(body)
    found = problems(body, sourced_task())
    assert any(problem in p for p in found), found


def test_ref_evidence_is_no_evidence_of_a_freeze_commit_fixture():
    assert any(p.startswith("identity:") for p in problems(evidence(), sourced_task()))
    assert any(p.startswith("identity:") for p in problems(sourced_evidence()))


def test_a_bench_and_a_suite_take_a_freeze_commit_fixture():
    empty = new_bench({"benchmark_id": "gb", "workflow": "build", "grading": GRADING}, catalog())
    b = add_task(empty, sourced_task(fixture_source={**SOURCE, "case_path": "cases/retry/"}))
    assert b["tasks"][0]["fixture_source"] == SOURCE
    assert from_bench(b)["tasks"][0]["fixture_source"] == SOURCE
    assert add_task(b, sourced_task(tags=["ui"]))["tasks"][0]["tags"] == ["ui"]
    with pytest.raises(ConflictError, match="never changes"):
        add_task(b, sourced_task(fixture_source={**SOURCE, "commit": "8" * 40}))
    for bad, message in (
        ({"reference": REFERENCE}, "reference: not with fixture_source"),
        ({"hidden_tests": None}, "missing: hidden_tests"),
        ({"hidden_tests": HIDDEN}, "hidden_tests.sha: not with fixture_source"),
        ({"fixture_source": {**SOURCE, "repo": "https://x@github.com/a/b"}}, "credentials"),
    ):
        with pytest.raises(BadRequestError, match=message):
            add_task(empty, sourced_task(**bad))


# --------------------------------------------------------------------------- #
# The validation store
# --------------------------------------------------------------------------- #


def record(store: ValidationStore, body: dict[str, Any]) -> dict[str, Any]:
    return store.record(
        fixtures.ValidationEvidence.model_validate(body),
        recorded_by="tester",
        recorded_for={"benchmark_id": "gb"},
    )


def test_the_same_evidence_twice_is_one_record():
    store = ValidationStore(FakeTable())
    first = record(store, evidence())
    again = record(store, evidence())
    assert (first["outcome"], again["outcome"]) == ("recorded", "unchanged")
    assert again["record"]["digest"] == first["record"]["digest"]
    assert len(store.history(key())) == 1


def test_a_newer_validation_supersedes_and_history_is_kept():
    store = ValidationStore(FakeTable())
    record(store, evidence())
    flaky = evidence(status="flaky", ok=False, validated_at="2026-12-21T10:00:00+00:00")
    later = record(store, flaky)
    assert later["outcome"] == "recorded"
    assert store.current(key())["status"] == "flaky"
    assert later["record"]["supersedes"] is not None
    assert [r["status"] for r in store.history(key())] == ["ok", "flaky"]
    # An older one is history only; an error never replaces the current record.
    older = record(store, evidence(validated_at="2026-12-01T10:00:00+00:00"))
    assert older["outcome"] == "historical"
    error = record(
        store,
        evidence(status="error", ok=False, error="timed out", validated_at="2026-12-22T00:00:00Z"),
    )
    assert error["outcome"] == "attempt" and store.current(key())["status"] == "flaky"
    assert len(store.history(key())) == 4


class FailsCurrentWrites(FakeTable):
    """A table whose writes of CURRENT fail while ``failing`` is set: the history item
    lands and the call dies between the two writes."""

    failing = True

    def put_item(self, **kwargs: Any) -> Any:
        if self.failing and kwargs["Item"]["sk"] == "CURRENT":
            raise RuntimeError("throttled")
        return super().put_item(**kwargs)


def test_a_retry_finishes_making_its_evidence_current():
    table = FailsCurrentWrites()
    store = ValidationStore(table)
    with pytest.raises(RuntimeError):
        record(store, evidence())
    assert store.current(key()) is None and len(store.history(key())) == 1
    table.failing = False
    again = record(store, evidence())
    assert again["outcome"] == "recorded"
    assert store.current(key())["digest"] == again["record"]["digest"]
    assert record(store, evidence())["outcome"] == "unchanged"
    assert len(store.history(key())) == 1


def test_a_retried_flaky_result_unvalidates_the_ok_one_it_follows():
    table = FailsCurrentWrites()
    table.failing = False
    store = ValidationStore(table)
    record(store, evidence())
    flaky = evidence(status="flaky", ok=False, validated_at="2026-12-21T10:00:00+00:00")
    table.failing = True
    with pytest.raises(RuntimeError):
        record(store, flaky)
    assert store.current(key())["status"] == "ok"  # left behind by the failed write
    table.failing = False
    assert record(store, flaky)["outcome"] == "recorded"
    assert store.current(key())["status"] == "flaky"
    # Resending the older ok evidence never brings it back over the newer record.
    assert record(store, evidence())["outcome"] == "unchanged"
    assert store.current(key())["status"] == "flaky"


@pytest.mark.parametrize("first_ok", [True, False])
def test_records_at_the_same_instant_have_a_stable_order_replays_cannot_flip(first_ok):
    store = ValidationStore(FakeTable())
    ok = evidence()
    flaky = evidence(status="flaky", ok=False)  # the very same validated_at
    first, second = (ok, flaky) if first_ok else (flaky, ok)
    record(store, first)
    record(store, second)
    winner = store.current(key())["digest"]
    # Whichever order they came in, the same one is current, and replaying either
    # (as a retry would) leaves it there.
    assert winner == max(
        fixtures.evidence_digest(fixtures.ValidationEvidence.model_validate(b)) for b in (ok, flaky)
    )
    for replay in (ok, flaky, ok, flaky):
        assert record(store, replay)["outcome"] == "unchanged"
        assert store.current(key())["digest"] == winner


# --------------------------------------------------------------------------- #
# Grades
# --------------------------------------------------------------------------- #


def put_job(
    table: FakeTable,
    team: str,
    *,
    trial: int = 1,
    head: str | None = "default",
    benchmark: str = "gb",
    task: str = "retry",
) -> str:
    now = datetime.now(UTC)
    pr: dict[str, Any] | None = {"url": "https://github.com/acme/sandbox/pull/34", "number": 34}
    if head == "default":
        pr["headSha"] = HEADS[team]  # type: ignore[index]
    elif head is None:
        pr = None
    else:
        pr["headSha"] = head  # type: ignore[index]
    detail = bench_detail(
        task,
        team,
        run=benchmark,
        jobId=f"{benchmark}-{task}-{team}-{trial}",
        tags={"benchmarkId": benchmark, "taskId": task, "team": team, "trial": trial},
        finishedAt=now.isoformat(),
        ran={"baseSha": BASE},
        pr=pr,
    )
    if pr is None:
        detail.pop("pr")
    AgentJobStore(table).put(JobFinished.model_validate(detail), received_at=now)
    return f"updraft-prod#{benchmark}-{task}-{team}-{trial}"


def grade_of(job: str, team: str, status: str = "passed", **overrides: Any) -> dict[str, Any]:
    counts = {
        "passed": {"passed": 4, "failed": 0, "errored": 0, "total": 4},
        "failed": {"passed": 3, "failed": 1, "errored": 0, "total": 4},
        "not-run": {},
        "error": {},
    }[status]
    hidden = {
        "status": status,
        **counts,
        "sha": HIDDEN_SHA,
        **({"head_sha": HEADS[team]} if status in ("passed", "failed") else {}),
        "validation": key(),
        "tests_digest": DIGEST if counts else None,
        "graded_at": "2026-12-21T12:00:00+00:00",
        "graded_by": "grader@laptop",
        **overrides,
    }
    return {"job": job, "hidden_tests": {k: v for k, v in hidden.items() if v is not None}}


@pytest.fixture
def stores() -> dict[str, Any]:
    table = FakeTable()
    BenchStore(table).create(graded_bench())
    found = {
        "table": table,
        "bench": BenchStore(table).require("gb"),
        "jobs": AgentJobStore(table),
        "grades": GradeStore(table),
        "validations": ValidationStore(table),
    }
    return found


def submit(stores: dict[str, Any], grades: list[dict[str, Any]], **body: Any) -> dict[str, Any]:
    return record_grades(
        benchmark_id=stores["bench"]["benchmark_id"],
        bench=stores["bench"],
        body=GradesBody.model_validate({"grades": grades, **body}),
        jobs=stores["jobs"],
        grades=stores["grades"],
        validations=stores["validations"],
        recorded_by="tester",
    )


def test_a_grade_needs_an_ok_validation_of_the_current_fixture(stores):
    job = put_job(stores["table"], "flash")
    with pytest.raises(BadRequestError, match="no ok validation"):
        submit(stores, [grade_of(job, "flash")])
    record(stores["validations"], evidence())
    assert submit(stores, [grade_of(job, "flash")])["counts"] == {"recorded": 1}


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"validation": "a" * 64}, "hidden_tests.validation"),
        ({"sha": "c" * 40}, "hidden_tests.sha"),
        ({"head_sha": "3" * 40}, "hidden_tests.head_sha"),
        ({"passed": 3, "total": 3}, "hidden_tests.passed/total"),
        ({"failed": 1}, "hidden_tests.failed/errored"),
        ({"graded_by": None}, "hidden_tests.graded_by"),
        ({"graded_at": "yesterday"}, "hidden_tests.graded_at"),
    ],
)
def test_a_grade_that_does_not_fit_is_refused_naming_job_and_field(stores, overrides, field):
    record(stores["validations"], evidence())
    good = put_job(stores["table"], "sonnet")
    job = put_job(stores["table"], "flash")
    bad = grade_of(job, "flash")
    bad["hidden_tests"] = {
        k: v for k, v in {**bad["hidden_tests"], **overrides}.items() if v is not None
    }
    with pytest.raises(BadRequestError) as raised:
        submit(stores, [grade_of(good, "sonnet"), bad])
    assert any(p.startswith(f"grades[{job}].{field}") for p in raised.value.detail["problems"])
    # The batch is refused whole: not even the good grade is recorded.
    assert stores["grades"].of("gb") == {}


def test_a_grade_is_of_a_job_of_this_benchmark_and_its_cell(stores):
    record(stores["validations"], evidence())
    other = put_job(stores["table"], "flash", benchmark="elsewhere")
    with pytest.raises(BadRequestError, match="belongs to benchmark 'elsewhere'"):
        submit(stores, [grade_of(other, "flash")])
    with pytest.raises(BadRequestError, match="no such job"):
        submit(stores, [grade_of("updraft-prod#nope", "flash")])
    job = put_job(stores["table"], "flash")
    with pytest.raises(BadRequestError, match=r"cell\.team"):
        submit(
            stores,
            [
                {
                    **grade_of(job, "flash"),
                    "cell": {"task_id": "retry", "team": "sonnet", "trial": 1},
                }
            ],
        )


def test_a_failed_grade_names_a_failing_case_or_a_reason_and_not_run_has_no_pull_request(stores):
    record(stores["validations"], evidence())
    job = put_job(stores["table"], "flash")
    no_failure = grade_of(job, "flash", "failed", failed=0, passed=4)
    with pytest.raises(BadRequestError, match="failing test case or a reason"):
        submit(stores, [no_failure])
    with pytest.raises(BadRequestError, match="not-run is for a job that left no pull request"):
        submit(stores, [grade_of(job, "flash", "not-run")])
    nothing = put_job(stores["table"], "sonnet", head=None)
    assert submit(stores, [grade_of(nothing, "sonnet", "not-run")])["counts"] == {"recorded": 1}


def test_grades_are_idempotent_and_a_regrade_needs_a_justification(stores):
    record(stores["validations"], evidence())
    job = put_job(stores["table"], "flash")
    assert submit(stores, [grade_of(job, "flash")])["counts"] == {"recorded": 1}
    # The same grade again (another graded_at) is the one on record.
    again = submit(stores, [grade_of(job, "flash", graded_at="2026-12-21T13:00:00+00:00")])
    assert again["counts"] == {"unchanged": 1}
    assert again["results"][0]["hidden_tests"]["graded_at"] == "2026-12-21T12:00:00+00:00"
    # A different grade of the same head and validation is refused...
    failed = grade_of(job, "flash", "failed")
    assert submit(stores, [failed])["results"][0]["outcome"] == "refused"
    assert stores["grades"].of("gb")[job]["hidden_tests"]["status"] == "passed"
    # ...a regrade needs a justification...
    with pytest.raises(BadRequestError, match="justification"):
        submit(stores, [failed], regrade=True)
    # ...which is stored with the superseding grade; history is kept.
    done = submit(stores, [failed], regrade=True, justification="flaky runner; reran clean")
    assert done["counts"] == {"regraded": 1}
    assert stores["grades"].of("gb")[job]["hidden_tests"]["status"] == "failed"
    history = stores["grades"].history("gb", job)
    assert [h["hidden_tests"]["status"] for h in history] == ["passed", "failed"]
    assert history[1]["regrade"]["justification"] == "flaky runner; reran clean"
    assert history[1]["regrade"]["supersedes"]["status"] == "passed"


def test_a_pass_must_run_exactly_the_validated_test_cases(stores):
    record(stores["validations"], evidence())
    job = put_job(stores["table"], "flash")
    # The same count of other test cases is not a pass of these hidden tests.
    other = grade_of(job, "flash", tests_digest="8" * 64)
    with pytest.raises(BadRequestError) as refused:
        submit(stores, [other])
    assert any("tests_digest" in p for p in refused.value.detail["problems"])
    missing = grade_of(job, "flash")
    del missing["hidden_tests"]["tests_digest"]
    with pytest.raises(BadRequestError, match="Nothing was recorded"):
        submit(stores, [missing])
    assert submit(stores, [grade_of(job, "flash")])["counts"] == {"recorded": 1}


def test_a_pass_under_a_cli_definition_is_held_to_its_recorded_digest():
    table = FakeTable()
    grades, jobs = GradeStore(table), AgentJobStore(table)
    job = put_job(table, "flash", benchmark="cb")
    grades.expect(
        "cb",
        GradingRequest.model_validate(
            {
                "tasks": [
                    {
                        "task_id": "retry",
                        "validation": key(),
                        "sha": HIDDEN_SHA,
                        "expected_total": 4,
                        "tests_digest": DIGEST,
                    }
                ]
            }
        ).tasks,
    )

    def send(grade: dict[str, Any]) -> dict[str, Any]:
        return record_grades(
            benchmark_id="cb",
            bench=None,
            body=GradesBody.model_validate({"grades": [grade]}),
            jobs=jobs,
            grades=grades,
            validations=ValidationStore(table),
            recorded_by="tester",
        )

    with pytest.raises(BadRequestError):
        send(grade_of(job, "flash", tests_digest="8" * 64))
    assert send(grade_of(job, "flash"))["counts"] == {"recorded": 1}


def test_a_grader_error_is_an_attempt_and_the_job_stays_ungraded(stores):
    record(stores["validations"], evidence())
    job = put_job(stores["table"], "flash")
    out = submit(stores, [grade_of(job, "flash", "error", reason="timed_out")])
    assert out["counts"] == {"attempt": 1}
    assert stores["grades"].of("gb") == {}
    assert [h["kind"] for h in stores["grades"].history("gb", job)] == ["attempt"]
    # Still gradable.
    assert submit(stores, [grade_of(job, "flash")])["counts"] == {"recorded": 1}


# --------------------------------------------------------------------------- #
# Dispatch
# --------------------------------------------------------------------------- #


def test_a_pinned_task_names_its_base_on_every_request_the_first_included():
    from nimbus.agentjobs.benches import dispatch_body

    b = graded_bench(trials=2)
    store = BenchStore(FakeTable())
    store.create(b)
    updraft = FakeUpdraft()
    updraft.base = "9" * 40  # where the branch is now: never used for a pinned task
    out = run_bench(b, store, updraft.client())
    assert len(out["sent"]) == 4
    assert all(body["baseSha"] == BASE for body in updraft.posts())
    assert dispatch_body(b, b["tasks"][0], ["flash"], 1, None).get("baseSha") is None


@pytest.fixture
def app_and_table() -> tuple[FastAPI, FakeTable, FakeUpdraft]:
    table = FakeTable()
    updraft = FakeUpdraft()
    application = FastAPI()
    register_exception_handlers(application)
    for router in (benches.router, suites.router, agent_jobs.router):
        application.include_router(router, prefix="/api/v1")
    application.dependency_overrides[benches.get_bench_store] = lambda: BenchStore(table)
    application.dependency_overrides[suites.get_suite_store] = lambda: SuiteStore(table)
    application.dependency_overrides[benches.get_updraft] = updraft.client
    application.dependency_overrides[suites.get_optional_updraft] = updraft.client
    application.dependency_overrides[agent_jobs.get_agent_job_store] = lambda: AgentJobStore(table)
    application.dependency_overrides[agent_jobs.get_optional_bench_store] = lambda: BenchStore(
        table
    )
    return application, table, updraft


@pytest.fixture
async def client(app_and_table) -> AsyncIterator[httpx.AsyncClient]:
    application, _, _ = app_and_table
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://testserver"
    ) as c:
        yield c


async def build(client: httpx.AsyncClient, **spec: Any) -> None:
    made = await client.post(
        "/api/v1/benches",
        json={"benchmark_id": "gb", "workflow": "build", "grading": GRADING, **spec},
    )
    assert made.status_code == 201, made.text
    for team in ("flash", "sonnet"):
        await client.post("/api/v1/benches/gb/teams", json={"name": team})
    added = await client.post("/api/v1/benches/gb/tasks", json=graded_task())
    assert added.status_code == 200, added.text
    plain = await client.post("/api/v1/benches/gb/tasks", json={"id": "docs", "issue": 17})
    assert plain.status_code == 200


async def test_an_unvalidated_task_is_refused_at_dispatch_and_the_rest_still_go(
    client, app_and_table
):
    _, _, updraft = app_and_table
    await build(client)
    bench = (await client.get("/api/v1/benches/gb")).json()
    statuses = {t["id"]: t.get("validation") for t in bench["tasks"]}
    assert statuses["retry"]["validated"] is False and statuses["docs"] is None

    checked = (await client.post("/api/v1/benches/gb/preflight")).json()
    assert checked["ready"] is False and checked["blocked_cells"] == 2
    assert [b["code"] for b in checked["blockers"]] == ["hidden_tests_not_validated"]
    assert checked["grading"]["tasks"]["retry"]["validated"] is False

    sent = (await client.post("/api/v1/benches/gb/dispatch", json={})).json()
    assert {(c["task_id"], c["team"]) for c in sent["blocked"]} == {
        ("retry", "flash"),
        ("retry", "sonnet"),
    }
    assert sent["blocked"][0]["reasons"][0]["code"] == "hidden_tests_not_validated"
    assert {c["task_id"] for c in sent["sent"]} == {"docs"} and sent["remaining"] == 0
    assert all(b["tags"]["taskId"] == "docs" for b in updraft.posts())

    # Recorded, the task is validated and its cells go, from the pinned base.
    recorded = await client.post(
        "/api/v1/benches/gb/validations", json={"task_id": "retry", "evidence": evidence()}
    )
    assert recorded.status_code == 200, recorded.text
    assert recorded.json()["validation"]["validated"] is True
    bench = (await client.get("/api/v1/benches/gb")).json()
    assert bench["tasks"][0]["validation"]["validated"] is True
    sent = (await client.post("/api/v1/benches/gb/dispatch", json={})).json()
    assert "blocked" not in sent and len(sent["sent"]) == 2
    assert [b["baseSha"] for b in updraft.posts() if b["tags"]["taskId"] == "retry"] == [BASE]


async def test_evidence_that_does_not_match_the_fixture_is_refused_over_the_route(client):
    await build(client)
    body = evidence()
    body["identity"]["base"] = "c" * 40
    body["key"] = fixtures.key_of(body["identity"])
    refused = await client.post(
        "/api/v1/benches/gb/validations", json={"task_id": "retry", "evidence": body}
    )
    assert refused.status_code == 400
    assert any(p.startswith("identity.base") for p in refused.json()["error"]["detail"]["problems"])
    ungraded = await client.post(
        "/api/v1/benches/gb/validations", json={"task_id": "docs", "evidence": evidence()}
    )
    assert ungraded.status_code == 400 and "no grading fixture" in ungraded.text


async def test_a_suite_records_a_validation_any_bench_of_that_fixture_shares(client):
    await build(client)
    saved = await client.post("/api/v1/suites", json={"suite_id": "core", "bench": "gb"})
    assert saved.status_code == 201, saved.text
    assert saved.json()["grading"] == GRADING
    recorded = await client.post(
        "/api/v1/suites/core/revisions/latest/validations",
        json={"task_id": "retry", "evidence": evidence()},
    )
    assert recorded.status_code == 200, recorded.text
    bench = (await client.get("/api/v1/benches/gb")).json()
    assert bench["tasks"][0]["validation"]["validated"] is True


async def test_single_agent_teams_are_enforced_when_the_bench_requires_them(client, app_and_table):
    _, _, updraft = app_and_table
    updraft.catalog = catalog(
        teams=[
            {"name": "flash", "agents": [{"name": "a", "adapter": "vibe"}]},
            {
                "name": "sonnet",
                "agents": [{"name": "b", "adapter": "x"}, {"name": "c", "adapter": "y"}],
            },
        ]
    )
    await client.post(
        "/api/v1/benches",
        json={"benchmark_id": "sa", "workflow": "build", "single_agent_teams": True},
    )
    for team in ("flash", "sonnet"):
        await client.post("/api/v1/benches/sa/teams", json={"name": team})
    await client.post("/api/v1/benches/sa/tasks", json={"id": "t", "issue": 17})
    checked = (await client.post("/api/v1/benches/sa/preflight")).json()
    assert [b["code"] for b in checked["blockers"]] == ["team_not_single_agent"]
    sent = (await client.post("/api/v1/benches/sa/dispatch", json={})).json()
    assert [(c["team"], c["reasons"][0]["code"]) for c in sent["blocked"]] == [
        ("sonnet", "team_not_single_agent")
    ]
    assert [c["team"] for c in sent["sent"]] == ["flash"]


async def test_a_single_agent_team_is_counted_by_its_enabled_agents(client, app_and_table):
    _, _, updraft = app_and_table
    on, off = {"name": "a", "enabled": True}, {"name": "b", "enabled": False}
    updraft.catalog = catalog(
        teams=[
            {"name": "one", "agents": [on, off]},
            {"name": "two", "agents": [on, {"name": "c"}, off]},
            {"name": "none", "agents": [on]},
        ]
    )
    await client.post(
        "/api/v1/benches",
        json={"benchmark_id": "sa", "workflow": "build", "single_agent_teams": True},
    )
    for team in ("one", "two", "none"):
        await client.post("/api/v1/benches/sa/teams", json={"name": team})
    updraft.catalog["teams"][2]["agents"] = [off]
    await client.post("/api/v1/benches/sa/tasks", json={"id": "t", "issue": 17})
    checked = (await client.post("/api/v1/benches/sa/preflight")).json()
    blockers = {b["code"]: b for b in checked["blockers"]}
    assert set(blockers) == {"team_no_enabled_agent", "team_not_single_agent"}
    assert blockers["team_no_enabled_agent"]["subjects"] == ["none"]
    assert blockers["team_not_single_agent"]["subjects"] == ["two"]
    assert (
        "2 enabled agent(s) (not counting disabled: b)"
        in (blockers["team_not_single_agent"]["message"])
    )
    sent = (await client.post("/api/v1/benches/sa/dispatch", json={})).json()
    assert [c["team"] for c in sent["sent"]] == ["one"]


async def test_an_ungraded_bench_is_held_only_to_runnable_teams(client, app_and_table):
    _, _, updraft = app_and_table
    await client.post("/api/v1/benches", json={"benchmark_id": "pl", "workflow": "build"})
    await client.post("/api/v1/benches/pl/teams", json={"name": "flash"})
    # An issue Updraft's catalog does not list: still sent, as it always was.
    await client.post("/api/v1/benches/pl/tasks", json={"id": "t", "issue": 99})
    bench = (await client.get("/api/v1/benches/pl")).json()
    assert bench["tasks"] == [{"id": "t", "issue": 99, "tags": []}]
    sent = (await client.post("/api/v1/benches/pl/dispatch", json={})).json()
    assert set(sent) == {"benchmark_id", "sent", "refused", "remaining", "held", "total"}
    assert len(sent["sent"]) == 1
    # Create, add team and dispatch each read the catalog; the first request named no base.
    assert [r.method for r in updraft.requests] == ["GET", "GET", "GET", "POST"]
    assert "baseSha" not in updraft.posts()[0]


async def test_preflight_says_loudly_when_a_bench_is_ungated(client):
    """Gating is opt-in (backward compatible): a bench made without a pinned base, a
    grading fixture or single_agent_teams dispatches as before. Preflight says so in so
    many words, so a forgotten fixture never passes for a gated bench."""
    await client.post("/api/v1/benches", json={"benchmark_id": "pl", "workflow": "build"})
    await client.post("/api/v1/benches/pl/teams", json={"name": "flash"})
    await client.post("/api/v1/benches/pl/tasks", json={"id": "t", "issue": 17})
    checked = (await client.post("/api/v1/benches/pl/preflight")).json()
    assert checked["grading"]["gated"] is False
    (ungated,) = [w for w in checked["warnings"] if w["code"] == "ungated"]
    assert "UNGATED" in ungated["message"]
    # A warning, not a blocker: an ungraded bench still dispatches exactly as before.
    assert checked["ready"] is True


async def test_a_gated_bench_names_its_tasks_without_hidden_tests(client):
    await build(client)
    await client.post(
        "/api/v1/benches/gb/validations", json={"task_id": "retry", "evidence": evidence()}
    )
    checked = (await client.post("/api/v1/benches/gb/preflight")).json()
    assert checked["grading"]["gated"] is True
    codes = [w["code"] for w in checked["warnings"]]
    assert "ungated" not in codes
    (ungraded,) = [w for w in checked["warnings"] if w["code"] == "tasks_without_hidden_tests"]
    assert ungraded["subjects"] == ["docs"]


# --------------------------------------------------------------------------- #
# The report
# --------------------------------------------------------------------------- #


async def test_the_ranking_waits_until_every_decided_job_is_graded(client, app_and_table):
    _, table, _ = app_and_table
    await build(client)
    await client.post(
        "/api/v1/benches/gb/validations", json={"task_id": "retry", "evidence": evidence()}
    )
    flash = put_job(table, "flash")
    sonnet = put_job(table, "sonnet")
    report = (await client.get("/api/v1/agent-jobs/benchmarks/gb")).json()
    assert report["primary_metric"] == "hidden_test_pass_rate"
    assert {j["job"] for j in report["grading"]["ungraded_jobs"]} == {flash, sonnet}
    assert report["grading"]["required_tasks"] == ["retry"]
    assert any("no hidden-test grade" in i for i in report["grading_issues"])

    graded = await client.post(
        "/api/v1/benches/gb/grades", json={"grades": [grade_of(flash, "flash")]}
    )
    assert graded.status_code == 200, graded.text
    report = (await client.get("/api/v1/agent-jobs/benchmarks/gb")).json()
    assert [j["job"] for j in report["grading"]["ungraded_jobs"]] == [sonnet]
    assert report["ranking_eligible"] is False

    await client.post(
        "/api/v1/benches/gb/grades", json={"grades": [grade_of(sonnet, "sonnet", "failed")]}
    )
    report = (await client.get("/api/v1/agent-jobs/benchmarks/gb")).json()
    assert report["grading"]["ungraded_jobs"] == [] and report["grading"]["stale_jobs"] == []
    assert not any("hidden-test grade" in i for i in report["grading_issues"])
    retry = next(t for t in report["tasks"] if t["task_id"] == "retry")
    assert retry["results"]["flash"]["hidden_tests_passed"] is True
    assert retry["results"]["sonnet"]["hidden_tests_passed"] is False


async def test_grades_stop_counting_once_their_fixture_loses_its_ok_validation(
    client, app_and_table
):
    _, table, _ = app_and_table
    await build(client)
    await client.post(
        "/api/v1/benches/gb/validations", json={"task_id": "retry", "evidence": evidence()}
    )
    flash, sonnet = put_job(table, "flash"), put_job(table, "sonnet")
    graded = await client.post(
        "/api/v1/benches/gb/grades",
        json={"grades": [grade_of(flash, "flash"), grade_of(sonnet, "sonnet", "failed")]},
    )
    assert graded.status_code == 200, graded.text
    report = (await client.get("/api/v1/agent-jobs/benchmarks/gb")).json()
    assert "invalidated_tasks" not in report["grading"]
    retry = next(t for t in report["tasks"] if t["task_id"] == "retry")
    assert retry["results"]["flash"]["hidden_tests_passed"] is True

    # A newer validation of the same fixture (the same key) went flaky.
    record(
        ValidationStore(table),
        evidence(status="flaky", ok=False, validated_at="2026-12-21T10:00:00+00:00"),
    )
    report = (await client.get("/api/v1/agent-jobs/benchmarks/gb")).json()
    assert report["grading"]["invalidated_tasks"] == ["retry"]
    assert any("no current ok validation" in i for i in report["grading_issues"])
    assert report["ranking_eligible"] is False
    assert not any(p["ranking_eligible"] for p in report.get("pairs", []))
    retry = next(t for t in report["tasks"] if t["task_id"] == "retry")
    assert retry["results"]["flash"]["hidden_tests_passed"] is None
    assert retry["results"]["sonnet"]["hidden_tests_passed"] is None
    # The grades themselves are kept, for when the fixture is validated again.
    assert retry["results"]["flash"]["hidden_tests"]["status"] == "passed"

    record(ValidationStore(table), evidence(validated_at="2026-12-22T10:00:00+00:00"))
    report = (await client.get("/api/v1/agent-jobs/benchmarks/gb")).json()
    assert "invalidated_tasks" not in report["grading"]
    retry = next(t for t in report["tasks"] if t["task_id"] == "retry")
    assert retry["results"]["flash"]["hidden_tests_passed"] is True


async def test_a_pass_of_other_test_cases_than_the_current_validation_is_stale(
    client, app_and_table
):
    _, table, _ = app_and_table
    await build(client)
    await client.post(
        "/api/v1/benches/gb/validations", json={"task_id": "retry", "evidence": evidence()}
    )
    flash, sonnet = put_job(table, "flash"), put_job(table, "sonnet")
    await client.post(
        "/api/v1/benches/gb/grades",
        json={"grades": [grade_of(flash, "flash"), grade_of(sonnet, "sonnet", "failed")]},
    )
    # A newer ok validation of the same fixture (same key, same count) saw other cases.
    other = "8" * 64
    record(
        ValidationStore(table),
        evidence(tests_digest=other, validated_at="2026-12-21T10:00:00+00:00"),
    )
    report = (await client.get("/api/v1/agent-jobs/benchmarks/gb")).json()
    assert "invalidated_tasks" not in report["grading"]
    retry = next(t for t in report["tasks"] if t["task_id"] == "retry")
    assert retry["results"]["flash"]["hidden_tests_passed"] is None
    # A failure stands: the write path checks the digest of passes only.
    assert retry["results"]["sonnet"]["hidden_tests_passed"] is False
    assert [(j["job"], j.get("stale_because")) for j in report["grading"]["stale_jobs"]] == [
        (flash, "tests_digest")
    ]
    assert any("another grading definition" in i for i in report["grading_issues"])
    assert report["ranking_eligible"] is False

    # Graded again against the cases on record now, the pass counts again.
    regraded = await client.post(
        "/api/v1/benches/gb/grades",
        json={
            "grades": [grade_of(flash, "flash", tests_digest=other)],
            "regrade": True,
            "justification": "the hidden tests' cases changed under the same fixture",
        },
    )
    assert regraded.status_code == 200, regraded.text
    report = (await client.get("/api/v1/agent-jobs/benchmarks/gb")).json()
    retry = next(t for t in report["tasks"] if t["task_id"] == "retry")
    assert retry["results"]["flash"]["hidden_tests_passed"] is True
    assert report["grading"]["stale_jobs"] == []


async def test_a_grade_under_another_validation_is_stale_never_merged(client, app_and_table):
    _, table, _ = app_and_table
    await build(client)
    flash = put_job(table, "flash")
    # A grade stored under some other definition (recorded before the fixture it is now
    # held to), on the same item the report reads.
    GradeStore(table).record(
        "gb",
        JobGrade.model_validate(grade_of(flash, "flash", validation="a" * 64)),
        recorded_by="earlier",
    )
    report = (await client.get("/api/v1/agent-jobs/benchmarks/gb")).json()
    assert [j["job"] for j in report["grading"]["stale_jobs"]] == [flash]
    assert any("another grading definition" in i for i in report["grading_issues"])


async def test_a_job_that_ran_another_commit_than_the_pinned_base_is_flagged(client, app_and_table):
    _, table, _ = app_and_table
    await build(client)
    put_job(table, "flash")
    now = datetime.now(UTC)
    detail = bench_detail(
        "retry",
        "sonnet",
        run="gb",
        jobId="gb-retry-sonnet-1",
        tags={"benchmarkId": "gb", "taskId": "retry", "team": "sonnet", "trial": 1},
        finishedAt=now.isoformat(),
        ran={"baseSha": "7" * 40},
    )
    AgentJobStore(table).put(JobFinished.model_validate(detail), received_at=now)
    report = (await client.get("/api/v1/agent-jobs/benchmarks/gb")).json()
    ran = next(t for t in report["tasks"] if t["task_id"] == "retry")["ran"]
    assert ran["status"] == "differs" and ran["pinned_base"] == BASE
    assert ran["off_base_jobs"] == ["updraft-prod#gb-retry-sonnet-1"]
    # Every job on the pinned base is comparable; an unpinned task carries no pin.
    docs = next(t for t in report["tasks"] if t["task_id"] == "docs")["ran"]
    assert "pinned_base" not in docs
