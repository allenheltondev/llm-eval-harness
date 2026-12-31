"""Benchmarks read together: the groupings, and every arm compared over them."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest
from botocore.exceptions import ClientError

from nimbus.agentjobs.arm_compare import (
    cell_state,
    compare_arms,
    dedupe,
    eligibility,
    merge_wins,
    summarize,
)
from nimbus.agentjobs.attributions import Reclassification, refusal
from nimbus.agentjobs.benchmark import task_result
from nimbus.agentjobs.groupings import (
    ArmGroup,
    ArmMap,
    BenchSet,
    GroupingStore,
    TagBatch,
    infer_arm,
    task_metadata,
)
from nimbus.agentjobs.store import AgentJobStore
from nimbus.errors import BadRequestError, ConflictError
from tests import arm_fixture
from tests.fake_table import FakeTable
from tests.test_mcpserver_reads import (  # noqa: F401 - fixtures
    api,
    call,
    finish,
    key_grant,
    refused,
    server_on,
    settings,
    stack,
    updraft,
)

URL = "/api/v1/bench-arm-comparison"


@pytest.fixture(scope="module")
def loaded() -> tuple[FakeTable, dict[str, Any]]:
    table = FakeTable()
    return table, arm_fixture.load(table)


@pytest.fixture
def table(loaded) -> FakeTable:
    """The whole benchmark, afresh for each test."""
    return FakeTable(loaded[0].items)


@pytest.fixture
async def server(stack, settings, loaded):  # noqa: F811
    made = server_on(stack, settings)
    body = copy.deepcopy(loaded[1])
    saved = await call(made, "save_bench_set", body["set"])
    assert saved["not_stored"] == []
    tagged = await call(made, "tag_bench_tasks", {"source": "backfill", "tasks": body["tags"]})
    assert len(tagged["tasks"]) == 56
    return made


@pytest.fixture
async def result(server) -> dict[str, Any]:
    return await call(
        server, "compare_bench_arms", {"suite": arm_fixture.SET_ID, "include_cells": True}
    )


# --------------------------------------------------------------------------- #
# The completed benchmark's totals
# --------------------------------------------------------------------------- #


def test_the_totals_are_the_completed_benchmarks(result):
    totals = result["totals"]
    assert len(result["benchmark_ids"]) == 15 and totals["tasks"] == 56
    assert (totals["all_cells"], totals["cells"]) == (576, 504)
    assert totals["outcomes"] == {
        "full_pass": 234,
        "partial": 229,
        "no_submission": 41,
        "ungraded": 0,
        "pending": 0,
    }
    assert result["merges"]["by_family"] == {"kiro": 30, "claude": 6, "mistral": 5}
    assert (result["merges"]["merged"], result["merges"]["all_failed"]) == (41, 15)
    assert result["merges"]["undecided"] == [] and result["merges"]["unattributed"] == []


def test_the_reruns_supersede_72_cells_and_the_pilot_is_out(result):
    duplicates = result["duplicates"]
    assert duplicates["superseded_cells"] == 72 and duplicates["unused"] == []
    assert {g["basis"] for g in duplicates["superseded"]} == {"declared"}
    assert sum(len(g["task_ids"]) for g in duplicates["superseded"]) == 8
    assert len({(c["task_id"], c["arm"], c["trial"]) for c in result["cells"]}) == 504
    assert arm_fixture.PILOT not in {c["benchmark_id"] for c in result["cells"]}
    assert result["set"]["excluded"][0]["benchmark_id"] == arm_fixture.PILOT


def test_every_cell_that_did_not_submit_is_counted_with_why(result):
    totals = result["totals"]
    assert totals["states"] == {
        "submitted": 463,
        "failed": 20,
        "not_run": 12,
        "not_attributable": 6,
        "unresolved": 3,
        "pending": 0,
    }
    assert totals["reasons"] == {
        "failed": {"timed_out": 20},
        "not_run": {"dispatch_refused": 4, "not_dispatched": 3, "throttled": 5},
        "not_attributable": {"microvm_gone": 6},
        "unresolved": {"unresolved_outcome": 3},
    }
    graded = [
        arm_fixture.tests_of(key, made)
        for key, made in arm_fixture.cells(arm_fixture.issues()).items()
        if made in ("full", "partial")
    ]
    score = sum(passed / total for passed, total in graded)
    assert totals["submitted_mean"] == {"value": pytest.approx(score / 463), "n": 463}
    assert totals["reliability_adjusted"] == {
        "value": pytest.approx(score / 504),
        "n": 504,
        "zero_filled": 41,
        "left_out": 0,
    }
    assert totals["attributable_adjusted"]["value"] == pytest.approx(score / 483)
    assert totals["full_pass"]["value"] == pytest.approx(234 / 504)


def test_a_graded_submission_counts_though_its_review_never_ran(result):
    """The seven cells whose jobs ended deferred or not-started after the agent published."""
    found = {
        (c["task_id"], c["team"], c["trial"]): c
        for c in result["cells"]
        if c["attribution"] == "grade"
    }
    assert found.keys() == arm_fixture.DEFERRED.keys()
    for key, cell in found.items():
        passed, total = arm_fixture.REAL[key[0]][key[2] - 1]
        assert (cell["state"], cell["reason"], cell["graded"]) == ("submitted", None, True)
        assert (cell["tests_passed"], cell["tests_total"]) == (passed, total)
        assert cell["full_pass"] is (passed == total)
        assert cell["job_outcomes"] == list(arm_fixture.DEFERRED[key])
    assert len(result["attribution"]["by_grade"]) == 7
    assert result["attribution"]["manual"] == result["attribution"]["not_applied"] == []
    assert any(w.startswith("7 cell(s) count as submitted") for w in result["warnings"])

    claude = next(f for f in result["families"] if f["id"] == "claude")
    assert claude["states"]["submitted"] == 136
    assert claude["outcomes"] == {
        "full_pass": 74,
        "partial": 62,
        "no_submission": 32,
        "ungraded": 0,
        "pending": 0,
    }
    # The same seven in every slice, and in the issue-level pairs.
    for slices in result["slices"].values():
        inside = [s["families"]["claude"] for s in slices if "claude" in s["families"]]
        assert sum(s["states"]["submitted"] for s in inside) == 136
        assert sum(s["outcomes"]["full_pass"] for s in inside) == 74


async def test_the_benchmarks_own_report_still_says_what_the_job_reported(server):
    bench = "mistral5-audio-enhancer-easy-v5"
    report = await call(server, "get_bench_report", {"benchmark_id": bench})
    task = next(t for t in report["tasks"] if t["task_id"] == "audio-enhancer-26")
    for trial_ in task["results"]["claude-haiku"]["trials"]:
        assert (trial_["outcome"], trial_["excluded_reason"]) == ("excluded", "not_attributable")
        assert trial_["hidden_tests_passed"] is None and trial_["grade_passed"] is True


@pytest.mark.parametrize("updraft_outcome", ["deferred", "not-started", "error"])
@pytest.mark.parametrize(
    ("grade", "head"),
    [
        (None, "a" * 40),
        ({"status": "not-run", "head_sha": None}, None),
        ({"status": "error", "head_sha": "a" * 40}, "a" * 40),
        ({"status": "passed", "head_sha": "c" * 40}, "a" * 40),
        ({"status": "passed", "head_sha": "a" * 40, "validation": "old"}, "a" * 40),
    ],
)
def test_an_excluded_job_with_no_grade_that_counts_stays_excluded(updraft_outcome, grade, head):
    job = {
        "outcome": "failed",
        "updraft_outcome": updraft_outcome,
        "pr": {"number": 1, "head_sha": head} if head else None,
        "grade": {"hidden_tests": grade},
    }
    found = task_result(job, "v1")
    assert found["grade_passed"] is None and found["outcome"] == "excluded"
    assert cell_state(found, job, None)[0] in ("not_run", "not_attributable")


def _ref(key: tuple[str, str, int], bench: str) -> dict[str, Any]:
    return {"benchmark_id": bench, "task_id": key[0], "team": key[1], "trial": key[2]}


async def _compared(server) -> tuple[dict[str, Any], dict[tuple[str, str, int], dict[str, Any]]]:
    found = await call(
        server, "compare_bench_arms", {"suite": arm_fixture.SET_ID, "include_cells": True}
    )
    return found, {(c["task_id"], c["team"], c["trial"]): c for c in found["cells"]}


async def test_a_reclassified_cell_is_counted_so_with_its_reason_and_history(server):
    key = ("audio-enhancer-26", "claude-haiku", 1)
    cell = _ref(key, "mistral5-audio-enhancer-easy-v5")
    asked = {"cells": [cell], "state": "not_attributable", "reason": "Wrong branch."}
    [record] = (await call(server, "reclassify_bench_cell", asked))["cells"]
    assert (record["state"], record["reason"]) == ("not_attributable", "Wrong branch.")
    assert record["by"] and record["at"] and record["job"]

    found, cells = await _compared(server)
    assert found["totals"]["outcomes"]["full_pass"] == 233
    assert found["totals"]["outcomes"]["no_submission"] == 42
    assert found["totals"]["cells"] == 504
    assert cells[key]["reported_state"] == "submitted" and cells[key]["score"] is None
    [manual] = found["attribution"]["manual"]
    assert (manual["from"], manual["to"]) == ("submitted", "not_attributable")
    assert manual["reason"] == "Wrong branch." and manual["by"] == record["by"]
    assert len(found["attribution"]["by_grade"]) == 6
    assert any("reclassified by hand" in w for w in found["warnings"])

    # Withdrawn, it is what its job and grade say again, and the record keeps both changes.
    undo = {**asked, "state": "reported", "reason": "Checked: right branch."}
    await call(server, "reclassify_bench_cell", undo)
    found, cells = await _compared(server)
    assert found["totals"]["outcomes"]["full_pass"] == 234
    assert cells[key]["attribution"] == "grade" and found["attribution"]["manual"] == []
    [listed] = (await call(server, "list_bench_groupings"))["cells"]
    assert [(h["from"], h["to"], h["reason"]) for h in listed["history"]] == [
        ("submitted", "not_attributable", "Wrong branch."),
        ("not_attributable", "reported", "Checked: right branch."),
    ]


async def test_reclassifying_is_all_or_nothing_and_needs_a_grade_to_submit(server):
    _, cells = await _compared(server)
    good = _ref(("audio-enhancer-26", "claude-haiku", 1), "mistral5-audio-enhancer-easy-v5")
    bare = next(c for c in cells.values() if c["reason"] == "microvm_gone")
    bad = {k: bare[k] for k in ("benchmark_id", "task_id", "team", "trial")}
    asked = {"cells": [good, bad], "state": "submitted", "reason": "x"}
    said = await refused(server, "reclassify_bench_cell", asked)
    assert "Nothing was reclassified" in said and "no hidden-test grade" in said
    asked["cells"] = [{**good, "trial": 9}]
    assert "No such cell" in await refused(server, "reclassify_bench_cell", asked)
    assert (await call(server, "list_bench_groupings"))["cells"] == []

    # Without a submission it can still be said why there was none.
    asked = {"cells": [bad], "state": "failed", "reason": "Its agent crashed the machine."}
    await call(server, "reclassify_bench_cell", asked)
    found, _ = await _compared(server)
    assert found["totals"]["reasons"]["failed"] == {"timed_out": 20, "reclassified": 1}


async def test_a_reclassification_is_of_one_job_and_says_when_it_no_longer_applies(server, table):
    key = ("audio-enhancer-26", "claude-haiku", 1)
    cell = _ref(key, "mistral5-audio-enhancer-easy-v5")
    asked = {"cells": [cell], "state": "failed", "reason": "x"}
    await call(server, "reclassify_bench_cell", asked)
    item = next(i for i in table.items if i["sk"].startswith("CELL#") and "group" in i)
    item["group"] = json.dumps({**json.loads(item["group"]), "job": "s#retried"})
    found, cells = await _compared(server)
    assert cells[key]["state"] == "submitted" and found["attribution"]["manual"] == []
    [left] = found["attribution"]["not_applied"]
    assert left["why"] == "the cell has another job now"
    assert any("no longer apply" in w for w in found["warnings"])


class _Racing(FakeTable):
    """Another writer gets in just before each transaction ``between`` is set for."""

    between: Any = None

    def _transact(self, TransactItems: list[dict[str, Any]]) -> dict[str, Any]:  # noqa: N803
        between, self.between = self.between, None
        if between:
            between()
        return super()._transact(TransactItems)


def _reported(trial: int) -> dict[str, Any]:
    ref = {"benchmark_id": "b", "task_id": "t", "team": "a", "trial": trial, "job": f"j{trial}"}
    return {**ref, "state": "failed", "reported_state": "failed", "verdict": None}


def _give(store: GroupingStore, state: str, *trials: int, reason: str = "x") -> None:
    store.reclassify([_reported(t) for t in trials], state=state, reason=reason, by="p")


def _history(store: GroupingStore, trial: int) -> list[tuple[str, str]]:
    return [(c["from"], c["to"]) for c in store.changes().get(("b", "t", "a", trial), [])]


def test_a_conflict_on_the_second_cell_changes_neither():
    table = _Racing()
    store = GroupingStore(table)
    _give(store, "unresolved", 1, 2)
    states = ["failed", "not_attributable"] * 10

    def again() -> None:
        _give(store, states.pop(), 2)
        table.between = again

    table.between = again
    with pytest.raises(ConflictError):
        _give(store, "not_run", 1, 2)
    table.between = None
    assert store.given()[("b", "t", "a", 1)]["state"] == "unresolved"
    assert _history(store, 1) == [("failed", "unresolved")]
    assert "not_run" not in {to for _, to in _history(store, 2)}

    # Asked again, each cell gets the one entry.
    _give(store, "not_run", 1, 2)
    assert _history(store, 1) == [("failed", "unresolved"), ("unresolved", "not_run")]
    assert [to for _, to in _history(store, 2)].count("not_run") == 1


def test_a_change_starts_from_what_a_racing_one_left():
    table = _Racing()
    store = GroupingStore(table)
    table.between = lambda: _give(store, "not_run", 1)
    _give(store, "unresolved", 1)
    assert _history(store, 1) == [("failed", "not_run"), ("not_run", "unresolved")]


@pytest.mark.parametrize("earlier", [[], ["not_run"]])
def test_a_change_made_while_listing_is_in_the_state_and_history_or_in_neither(
    monkeypatch, earlier
):
    store = GroupingStore(FakeTable())
    for state in earlier:
        _give(store, state, 1)
    query, reads = store._table.query, []

    def between(**asked: Any) -> dict[str, Any]:
        page = query(**asked)
        reads.append(page)
        if len(reads) == 1:
            _give(store, "unresolved", 1, 2)
        return page

    monkeypatch.setattr(store._table, "query", between)
    listed = store.given_with_history()
    assert len(reads) == 2
    assert [(c["state"], [h["to"] for h in c["history"]]) for c in listed] == [
        (state, [state]) for state in earlier
    ]
    assert [(c["trial"], c["state"], len(c["history"])) for c in store.given_with_history()] == [
        (1, "unresolved", len(earlier) + 1),
        (2, "unresolved", 1),
    ]


def test_no_change_is_ever_dropped_from_the_record():
    store = GroupingStore(FakeTable())
    for n in range(60):
        _give(store, "not_run" if n % 2 else "unresolved", 1, reason=f"change {n}")
    [changes] = store.changes().values()
    assert [c["reason"] for c in changes] == [f"change {n}" for n in range(60)]


def test_a_batch_fits_one_transaction_or_writes_nothing():
    table = FakeTable()
    store = GroupingStore(table)
    with pytest.raises(BadRequestError):
        _give(store, "not_run", *range(1, 52))
    assert table.transactions == [] and table.items == []
    _give(store, "not_run", *range(1, 51))
    [sent] = table.transactions
    assert len(sent) == 100 and len(store.given()) == 50


@pytest.mark.parametrize(
    ("codes", "retried"),
    [
        (["TransactionConflict", "None"], True),
        (["ConditionalCheckFailed", "ValidationError"], False),
        ([], False),
    ],
)
def test_only_a_lost_race_is_tried_again(codes, retried):
    table = FakeTable()
    table.cancel_next = [codes]
    store = GroupingStore(table)
    if retried:
        _give(store, "not_run", 1)
    else:
        with pytest.raises(ClientError):
            _give(store, "not_run", 1)
    assert len(table.transactions) == 1 + retried and len(store.given()) == retried


def test_a_reclassification_names_each_cell_once_and_never_one_still_running():
    cell = {"benchmark_id": "b", "task_id": "t", "team": "a", "trial": 1}
    with pytest.raises(ValueError):
        Reclassification(cells=[cell, cell], state="failed", reason="x")
    with pytest.raises(ValueError):
        Reclassification(cells=[cell], state="failed", reason="  ")
    assert refusal({"reported_state": "pending", "verdict": None}, "failed")
    assert refusal({"reported_state": "pending", "verdict": None}, "reported") is None


def test_arms_families_and_every_slice_add_up_to_the_whole(result):
    assert [a["id"] for a in result["arms"]] == [
        "mistral-nano",
        "mistral-flash",
        "mistral-flash-max",
        "claude-haiku",
        "claude-sonnet",
        "claude-opus",
        "kiro-ergo",
    ]
    assert [f["cells"] for f in result["families"]] == [168, 168, 168]
    assert sum(a["cells"] for a in result["arms"]) == 504
    assert [s["key"] for s in result["slices"]["tier"]] == ["easy", "medium", "hard"]
    assert [s["key"] for s in result["slices"]["issue_type"]] == list(arm_fixture.TYPES)
    assert len(result["slices"]["repo"]) == 4
    for found in result["slices"].values():
        assert sum(s["cells"] for s in found) == 504
        families = [f for s in found for f in s["families"].values()]
        assert sum(f["outcomes"]["no_submission"] for f in families) == 41
        assert sum(f["merge_wins"] for f in families) == 41


def test_an_arm_with_no_model_or_effort_is_not_ranked_and_keeps_its_wins(result):
    arms = {a["id"]: a for a in result["arms"]}
    kiro = arms["kiro-ergo"]
    assert kiro["ranking_eligible"] is False and kiro["merge_wins"] == 30
    assert [r["code"] for r in kiro["ineligible_reasons"]] == [
        "model_unreported",
        "effort_unreported",
    ]
    assert kiro["cost"]["mean_usd"] is None and kiro["cost"]["coverage"] == 0
    nano = arms["mistral-nano"]
    assert nano["ranking_eligible"] is True and nano["models"] == ["model-mistral-nano"]
    assert nano["cost"]["mean_usd"] == 0.5 and nano["duration"]["median_ms"] == 600_000
    eligible = {(p["a"], p["b"]): p["ranking_eligible"] for p in result["pairs"]["arms"]}
    assert eligible[("mistral-nano", "claude-haiku")] is True
    assert eligible[("mistral-nano", "kiro-ergo")] is False
    assert "Not eligible for ranking: Kiro+Ergo." in result["warnings"]


def test_pairs_are_issue_level_and_only_where_both_arms_ran(result):
    arms = {(p["a"], p["b"]): p for p in result["pairs"]["arms"]}
    assert ("mistral-nano", "claude-opus") not in arms
    families = {(p["a"], p["b"]): p for p in result["pairs"]["families"]}
    assert families[("mistral", "claude")]["shared_tasks"] == 56
    found = families[("mistral", "claude")]["metrics"]["reliability_adjusted"]
    by_task: dict[str, dict[str, list[float]]] = {}
    for cell in result["cells"]:
        by_task.setdefault(cell["task_id"], {}).setdefault(cell["family"], []).append(
            cell["score"] or 0.0
        )
    differences = [
        sum(t["mistral"]) / 3 - sum(t["claude"]) / 3 for t in by_task.values()
    ]  # fmt: skip
    assert found["mean_difference"] == pytest.approx(sum(differences) / 56)
    assert found["interval"][0] <= found["mean_difference"] <= found["interval"][1]
    assert found["tasks"] == found["a_better"] + found["b_better"] + found["tied"] == 56


async def test_named_benchmarks_dedupe_to_the_latest_and_say_so(server):
    ids = ["mistral5-audio-enhancer-easy-v6", "mistral5-audio-enhancer-easy-v5"]
    found = await call(server, "compare_bench_arms", {"benchmark_ids": ids})
    assert found["duplicates"]["superseded_cells"] == 27
    assert found["duplicates"]["superseded"][0]["benchmark_id"] == ids[1]
    assert found["duplicates"]["superseded"][0]["basis"] == "latest_bench"
    assert "because no set declares which counts" in found["warnings"][0]
    assert found["set"] is None and "cells" not in found


async def test_reading_many_benchmarks_reads_the_jobs_once(server, monkeypatch):
    reads = []
    between = AgentJobStore.between
    monkeypatch.setattr(
        AgentJobStore, "between", lambda *a, **k: reads.append(1) or between(*a, **k)
    )
    whole = await call(server, "compare_bench_arms", {"suite": arm_fixture.SET_ID})
    assert len(reads) == 1

    # More jobs than one read takes: each report reads its own, and the answer says so.
    monkeypatch.setattr(AgentJobStore, "between", lambda *a, **k: (between(*a, **k)[0], True))
    alone = await call(server, "compare_bench_arms", {"suite": arm_fixture.SET_ID})
    assert alone["warnings"][0].startswith("These benchmarks' windows held more jobs")
    assert alone["totals"] == whole["totals"]


# --------------------------------------------------------------------------- #
# Tags and the other groupings, through the tools
# --------------------------------------------------------------------------- #


async def test_a_correction_moves_the_slice_and_survives_a_backfill(server, loaded):
    task = "audio-enhancer-1"
    await call(server, "tag_bench_tasks", {"tasks": [{"task_id": task, "tier": "hard"}]})
    again = await call(
        server, "tag_bench_tasks", {"source": "backfill", "tasks": loaded[1]["tags"]}
    )
    assert again["kept_manual"] == [{"task_id": task, "field": "tier"}]
    listed = await call(server, "list_bench_groupings")
    record = next(t for t in listed["tasks"] if t["task_id"] == task)
    assert record["fields"]["tier"]["value"] == "hard"
    assert record["fields"]["issue_type"]["source"] == "backfill"
    assert [(h["from"], h["to"]) for h in record["history"] if h["field"] == "tier"] == [
        (None, "easy"),
        ("easy", "hard"),
    ]
    found = await call(server, "compare_bench_arms", {"suite": arm_fixture.SET_ID})
    row = next(t for t in found["tasks"] if t["task_id"] == task)
    assert row["tier"] == {"value": "hard", "source": "manual"}
    assert row["repo"] == {"value": "acme/audio-enhancer", "source": "inferred"}

    await call(server, "tag_bench_tasks", {"tasks": [{"task_id": task, "clear": ["issue_type"]}]})
    found = await call(server, "compare_bench_arms", {"suite": arm_fixture.SET_ID})
    assert found["slices"]["issue_type"][-1]["key"] == "untagged"
    assert found["slices"]["issue_type"][-1]["cells"] == 9
    assert "1 task(s) have no issue type and are shown as untagged." in found["warnings"]


async def test_the_groupings_are_checked(server):
    listed = await call(server, "list_bench_groupings")
    assert [s["set_id"] for s in listed["sets"]] == [arm_fixture.SET_ID]
    assert len(listed["arms"]) == 7
    arm = {"id": "codex", "label": "Codex", "family": "codex", "family_label": "Codex"}
    saved = await call(server, "save_bench_arms", {"arms": [{**arm, "teams": ["house"]}]})
    assert [a["id"] for a in saved["arms"]][-1] == "codex"
    clash = {**arm, "id": "other", "teams": ["House"]}
    assert "is in two arms" in await refused(server, "save_bench_arms", {"arms": [clash]})
    lone = await call(server, "save_bench_set", {"set_id": "x", "benchmark_ids": ["typo"]})
    assert lone["not_stored"] == ["typo"]
    for arguments in ({}, {"suite": "x", "benchmark_ids": ["y"]}):
        assert "not both" in await refused(server, "compare_bench_arms", arguments)
    assert "No canonical set" in await refused(server, "compare_bench_arms", {"suite": "none"})


def test_reading_is_bench_read_and_grouping_is_bench_write(stack, settings):  # noqa: F811
    reads = {t.name for t in server_on(stack, settings, key_grant("bench:read")).list_tools()}
    assert {"compare_bench_arms", "list_bench_groupings"} <= reads
    assert not reads & {"save_bench_set", "save_bench_arms", "tag_bench_tasks"}


async def test_the_route_needs_one_source_and_a_table(app, stack, api):  # noqa: F811
    from nimbus.routers import agent_jobs

    assert (await api.get(URL)).status_code == 400
    both = await api.get(URL, params={"set": "x", "benchmark": "y"})
    assert both.status_code == 400
    many = await api.get(URL, params={"benchmark": [f"b{n}" for n in range(51)]})
    assert many.status_code == 400
    app.dependency_overrides[agent_jobs.get_agent_job_store] = lambda: None
    assert (await api.get("/api/v1/bench-groupings")).status_code == 400


async def test_a_benchmark_the_cli_ran_and_teams_nobody_mapped(stack, settings, api, table):  # noqa: F811
    finish(table, "c1", "house", run="cli-run")
    finish(table, "c1", "sonnet", run="cli-run", ok=False)
    found = await call(
        server_on(stack, settings), "compare_bench_arms", {"benchmark_ids": ["cli-run"]}
    )
    assert [(a["id"], a["family"]) for a in found["arms"]] == [
        ("claude-sonnet", "claude"),
        ("house", "unmapped"),
    ]
    # Pull requests with no hidden-test grade: counted, and in no mean.
    assert found["totals"]["outcomes"]["ungraded"] == 2
    assert found["totals"]["reliability_adjusted"]["value"] is None
    assert found["families"][1]["ranking_eligible"] is False
    assert "These teams are in no arm group: house." in found["warnings"]
    assert found["merges"]["undecided"] == ["c1"]
    assert found["pairs"]["arms"][0]["metrics"]["full_pass"]["interval"] is None


async def test_a_running_cell_is_pending_and_a_silent_one_unresolved(server, table):
    from nimbus.agentjobs.benches import BenchStore, cell_key

    benches = BenchStore(table)
    name = "mistral5-olivias-garden-foundation-easy-v5"
    bench = benches.require(name)
    task = {"id": "olivias-new", "issue": 99, "tags": []}
    benches.save({**bench, "tasks": [*bench["tasks"], task]}, expected_version=bench["version"])
    for trial in (1, 2):
        key = cell_key(task["id"], "kiro-ergo", trial)
        benches.put_cell(name, key, {"status": 202, "job_id": f"j{trial}"})
    benches.put_sync(name, "j1", {"state": "running"})
    found = await call(
        server, "compare_bench_arms", {"benchmark_ids": [name], "include_cells": True}
    )
    states = {
        (c["team"], c["trial"]): (c["state"], c["reason"])
        for c in found["cells"]
        if c["task_id"] == task["id"]
    }
    assert states[("kiro-ergo", 1)] == ("pending", "running")
    assert states[("kiro-ergo", 2)] == ("unresolved", "no_event")
    assert states[("kiro-ergo", 3)] == ("not_run", "not_dispatched")


# --------------------------------------------------------------------------- #
# The parts
# --------------------------------------------------------------------------- #


def trial(**over: Any) -> dict[str, Any]:
    return {"outcome": "failure", "excluded_reason": None, "head_sha": None,
            "pull_request": None, **over}  # fmt: skip


@pytest.mark.parametrize(
    ("result", "job", "undelivered", "expected"),
    [
        (trial(outcome="pending"), None, "running", ("pending", "running")),
        (trial(outcome="pending"), None, "event_rejected", ("unresolved", "event_rejected")),
        (trial(outcome="pending"), None, None, ("not_run", "no_job_on_record")),
        (trial(pull_request=3), {"outcome": "timed_out"}, None, ("submitted", None)),
        (trial(), {"outcome": "succeeded"}, None, ("failed", "no_submission")),
        (
            trial(outcome="excluded", excluded_reason="not_attributable"),
            {"outcome": "succeeded", "updraft_outcome": "publish-failed"},
            None,
            ("not_attributable", "publish-failed"),
        ),
        (
            trial(outcome="excluded", excluded_reason="not_attributable"),
            {"outcome": "launch_failed"},
            None,
            ("not_run", "launch_failed"),
        ),
    ],
)
def test_a_cells_state(result, job, undelivered, expected):
    assert cell_state(result, job, undelivered) == expected


def cell(bench: str, task: str = "t", arm: str = "a", **over: Any) -> dict[str, Any]:
    return {"benchmark_id": bench, "task_id": task, "arm": arm, "state": "submitted",
            "graded": True, "full_pass": True, "score": 1.0, "reason": None, "job": "j",
            "cost_usd": None, "duration_ms": None, "model": "m", "effort": "high",
            **over}  # fmt: skip


def test_a_replacement_that_would_lose_a_task_is_not_made():
    cells = [cell("old", "t1"), cell("old", "t2"), cell("new", "t1")]
    declared = [{"benchmark_id": "old", "by": "new", "task_ids": ["t1", "t2"], "reason": "r"}]
    kept, found = dedupe(cells, ["old", "new"], declared)
    assert [(c["benchmark_id"], c["task_id"]) for c in kept] == [("old", "t2"), ("new", "t1")]
    assert found["unused"] == [{"benchmark_id": "old", "by": "new", "task_id": "t2"}]
    apart = dedupe([cell("old", "t1"), cell("new", "t2")], ["old", "new"],
                   [{"benchmark_id": "old", "by": "new"}])  # fmt: skip
    assert len(apart[0]) == 2 and apart[1]["unused"][0]["task_id"] is None


def test_two_benches_with_different_arms_on_a_task_are_not_duplicates():
    kept, found = dedupe([cell("old"), cell("new", arm="b")], ["old", "new"], [])
    assert len(kept) == 2 and found["superseded_cells"] == 0


def test_missing_cost_is_never_zero_and_mixed_models_are_not_ranked():
    cells = [cell("b", cost_usd=2.0), cell("b"), cell("b", model="other", state="failed",
             graded=False, score=None, full_pass=None, reason="timed_out")]  # fmt: skip
    cost = summarize(cells)["cost"]
    assert (cost["mean_usd"], cost["reported"], cost["jobs"]) == (2.0, 1, 3)
    assert [r["code"] for r in eligibility(cells)["ineligible_reasons"]] == ["model_mixed"]
    never = [cell("b", state="not_run", graded=False, score=None, reason="throttled")]
    assert [r["code"] for r in eligibility(never)["ineligible_reasons"]] == ["nothing_ran"]
    waiting = [cell("b", graded=False), cell("b", state="pending", graded=False)]
    assert [r["code"] for r in eligibility(waiting)["ineligible_reasons"]] == [
        "ungraded",
        "pending",
    ]


def test_a_partial_run_scores_against_the_tasks_full_test_count():
    def result(passed: int, total: int, ok: bool) -> dict[str, Any]:
        return {
            **trial(pull_request=1),
            "id": f"{passed}",
            "trial": 1,
            "hidden_tests_passed": ok,
            "grade_passed": ok,
            "hidden_tests": {"passed": passed, "total": total},
        }

    ran = {"status": "comparable", "base_sha": "b", "issue_fingerprint": "i"}
    results = {
        "sonnet": {"trials": [result(10, 10, True)]},
        "flash": {"trials": [result(3, 4, False)]},
    }
    report = {"benchmark_id": "b", "tasks": [{"task_id": "t", "ran": ran, "results": results}]}
    other = copy.deepcopy(report)
    other["benchmark_id"] = "c"
    other["tasks"][0]["ran"]["base_sha"] = "elsewhere"
    other["tasks"][0]["results"] = {"opus": other["tasks"][0]["results"].pop("sonnet")}
    source = {"jobs": {}, "undelivered": {}, "bench": None}
    found = compare_arms(
        [{**source, "report": report}, {**source, "report": other}],
        arms=ArmMap(),
        tags={},
        decisions=[],
        include_cells=True,
    )
    assert [c["score"] for c in found["cells"]] == [1.0, 0.3, 1.0]
    # The two benches ran the task on different commits: no pair is made of it.
    assert found["tasks"][0]["comparable"] is False
    assert found["pairs"]["arms"][0]["not_comparable_tasks"] == 1
    assert found["pairs"]["arms"][0]["metrics"]["full_pass"]["mean_difference"] is None


def test_a_win_by_an_arm_nobody_knows_is_kept_apart():
    rows = [
        {"task_id": "t1", "outcome": "merged", "arm": "Claude Haiku"},
        {"task_id": "t2", "outcome": "merged", "arm": None},
        {"task_id": "elsewhere", "outcome": "merged", "arm": "opus"},
    ]
    found = merge_wins(rows, ["t1", "t2", "t3"], ArmMap())
    assert found["by_arm"] == {"claude-haiku": 1} and found["merged"] == 2
    assert found["unattributed"] == [{"task_id": "t2", "arm": None}]
    assert found["undecided"] == ["t3"]


@pytest.mark.parametrize(
    ("team", "arm"),
    [
        ("mistral5-nano-high", "mistral-nano"),
        ("flash-max", "mistral-flash-max"),
        ("vibe-flash", "mistral-flash"),
        ("Claude Opus", "claude-opus"),
        ("Kiro + Ergo", "kiro-ergo"),
        ("gemini-flash", None),
        ("mistral-large", None),
        ("codex", None),
    ],
)
def test_an_arm_is_told_from_its_teams_name(team, arm):
    assert infer_arm(team) == arm


def test_a_mapped_team_beats_its_name():
    arms = ArmMap([ArmGroup(id="x", label="X", family="x", family_label="X", teams=["opus-2"])])
    assert arms.resolve("Opus-2")[0].id == "x"
    assert arms.resolve("opus-3")[1] == "inferred"
    with pytest.raises(BadRequestError):
        ArmMap([*arms.arms.values(), ArmGroup(id="y", label="Y", family="y", family_label="Y",
                                              teams=["opus-2"])])  # fmt: skip


@pytest.mark.parametrize(
    "body",
    [
        {"excluded": [{"benchmark_id": "a", "reason": "pilot"}]},
        {"supersedes": [{"benchmark_id": "a", "by": "a"}]},
        {"supersedes": [{"benchmark_id": "a", "by": "elsewhere"}]},
        {
            "supersedes": [
                {"benchmark_id": "a", "by": "b"},
                {"benchmark_id": "b", "by": "c"},
                {"benchmark_id": "c", "by": "a"},
            ]
        },
    ],
)
def test_a_set_that_contradicts_itself_is_refused(body):
    with pytest.raises(ValueError):
        BenchSet(set_id="s", benchmark_ids=["a", "b", "c"], **body)
    chain = [{"benchmark_id": "a", "by": "b"}, {"benchmark_id": "b", "by": "c"},
             {"benchmark_id": "a", "by": "c"}]  # fmt: skip
    assert BenchSet(set_id="s", benchmark_ids=["a", "b", "c"], supersedes=chain)


@pytest.mark.parametrize(
    "tasks",
    [
        [{"task_id": "t"}],
        [{"task_id": "t", "tier": "easy", "clear": ["tier"]}],
        [{"task_id": "t", "tier": "easy"}, {"task_id": "t", "tier": "hard"}],
        [{"task_id": "t", "issue_type": "vibes"}],
    ],
)
def test_tags_that_say_nothing_or_too_much_are_refused(tasks):
    with pytest.raises(ValueError):
        TagBatch(tasks=tasks)


def test_untagged_fields_come_from_the_bench_or_stay_untagged():
    def of(task: dict[str, Any] | None, tiers: list[str]) -> list[Any]:
        found = task_metadata(None, repository=None, task=task, arm_tiers=tiers)
        return [found[f]["value"] for f in ("repo", "tier", "issue_type")]

    assert of(None, []) == [None, None, None]
    assert of({"difficulty": "hard", "tags": ["api"]}, ["easy"]) == [None, "hard", "backend"]
    assert of({"tags": ["ui", "e2e"]}, ["easy", "hard"]) == [None, None, None]


def test_a_cleared_field_stays_untagged_whatever_the_bench_says():
    store = GroupingStore(FakeTable())
    bench = {"repository": "a/b", "task": {"tags": ["api"]}, "arm_tiers": ["easy"]}
    assert task_metadata(None, **bench)["issue_type"]["value"] == "backend"

    store.save_tags(TagBatch(tasks=[{"task_id": "t", "clear": ["issue_type", "tier"]}]))
    found = task_metadata(store.tags()["t"], **bench)
    assert found["issue_type"] == {"value": None, "source": "manual"}
    assert found["tier"] == {"value": None, "source": "manual"}

    backfill = TagBatch(source="backfill", tasks=[{"task_id": "t", "issue_type": "ui"}])
    assert store.save_tags(backfill)["kept_manual"] == [{"task_id": "t", "field": "issue_type"}]
    store.save_tags(TagBatch(tasks=[{"task_id": "t", "issue_type": "ui"}]))
    assert task_metadata(store.tags()["t"], **bench)["issue_type"]["value"] == "ui"


class _Interleaved(FakeTable):
    """Runs ``between`` once, after the next read and before the write that follows it."""

    between: Any = None

    def _then(self, answer: dict[str, Any]) -> dict[str, Any]:
        run, self.between = self.between, None
        if run:
            run()
        return answer

    def get_item(self, **query: Any) -> dict[str, Any]:
        return self._then(super().get_item(**query))

    def query(self, **query: Any) -> dict[str, Any]:
        return self._then(super().query(**query))


@pytest.mark.parametrize("tagged", [False, True])
def test_a_backfill_keeps_a_correction_made_while_it_ran(tagged):
    table = _Interleaved()
    store = GroupingStore(table)
    if tagged:
        store.save_tags(TagBatch(source="backfill", tasks=[{"task_id": "t", "tier": "easy"}]))
    correction = TagBatch(tasks=[{"task_id": "t", "tier": "hard"}])
    table.between = lambda: store.save_tags(correction)
    fields = {"task_id": "t", "tier": "medium", "issue_type": "ui"}
    answer = store.save_tags(TagBatch(source="backfill", tasks=[fields]))

    record = store.tags()["t"]
    assert answer == {"tasks": [record], "kept_manual": [{"task_id": "t", "field": "tier"}]}
    assert {f: (v["value"], v["source"]) for f, v in record["fields"].items()} == {
        "tier": ("hard", "manual"),
        "issue_type": ("ui", "backfill"),
    }
    assert [(h["field"], h["to"]) for h in record["history"]][-2:] == [
        ("tier", "hard"),
        ("issue_type", "ui"),
    ]


def test_arms_saved_at_once_are_both_kept():
    table = _Interleaved()
    store = GroupingStore(table)
    one, two = (
        ArmGroup(id=id_, label=id_, family="f", family_label="F", teams=[id_]) for id_ in "ab"
    )
    table.between = lambda: store.save_arms([one])
    store.save_arms([two])
    assert {"a", "b"} <= set(store.arms().arms)


def test_a_record_others_never_stop_writing_is_a_conflict():
    table = _Interleaved()
    store = GroupingStore(table)
    tiers = ["easy", "hard"] * 20

    def again() -> None:
        store.save_tags(TagBatch(tasks=[{"task_id": "t", "tier": tiers.pop()}]))
        table.between = again

    table.between = again
    with pytest.raises(ConflictError):
        store.save_tags(TagBatch(tasks=[{"task_id": "t", "issue_type": "ui"}]))


def test_groupings_are_one_tenants_and_an_unchanged_tag_is_not_written():
    table = FakeTable()
    alice = GroupingStore(table, tenant="alice")
    batch = TagBatch(tasks=[{"task_id": "t", "tier": "easy"}])
    alice.save_tags(batch)
    writes = len(table.puts)
    alice.save_tags(batch)
    assert len(table.puts) == writes
    assert alice.tags()["t"]["fields"]["tier"]["value"] == "easy"
    assert GroupingStore(table, tenant="bob").tags() == {}
