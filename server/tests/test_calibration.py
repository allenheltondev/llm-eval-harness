"""Calibrating the benchmark judge against human review (#95)."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from nimbus.agentjobs import calibration as cal
from nimbus.cli import bench, render
from tests.test_agentjobs_benchmark import QUALITY, job
from tests.test_cli_bench import cli, world  # noqa: F401  (the fixture)

FIXTURE = Path(__file__).parent / "fixtures" / "calibration" / "fixture-v1.yaml"
RUBRIC = {"implementation": 4, "tests": 4, "security": 4, "conventions": 4}
JUDGE = {"agent": "judge", "model": "gpt-5-codex"}


def rev(name: Any) -> dict[str, str]:
    """A distinct immutable revision for a patch."""
    return {"repository": "acme/sandbox", "head_sha": hashlib.sha1(str(name).encode()).hexdigest()}


def dataset(patches: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    """A dataset of ``patches``, each given a distinct revision unless it names one."""
    named = [{"revision": rev(p.get("id")), **p} if isinstance(p, dict) else p for p in patches]
    return {"version": "v", "judge": JUDGE, "rubric_version": 1, "patches": named, **extra}


def fixture() -> dict[str, Any]:
    return yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))


def patch(i: int, human: bool, judge: bool, split: str = "heldout", **extra: Any) -> dict:
    return {
        "id": f"p{i}",
        "split": split,
        "automated": {
            "ready": judge,
            "rubric": RUBRIC if judge else {**RUBRIC, "tests": 1},
            "judge": JUDGE,
        },
        "human": [{"reviewer": "r1", "ready": human, "rubric": RUBRIC}],
        **extra,
    }


# --------------------------------------------------------------------------- #
# The regression fixture: every number pinned
# --------------------------------------------------------------------------- #


def test_the_fixture_report_is_reproducible():
    report = cal.calibration_report(cal.parse_dataset(fixture()), {})
    assert report["version"] == "cal-fixture-v1"
    assert report["dataset_hash"] == (
        "29324caa72348740814e1171f59a8e13595174bee9586405dc78ac09d2e30519"
    )
    assert report["evidence_hash"] == (
        "58c5fcdb277e8703f210f59ba9a1c472ad8dfbe8d77a580ae951817c546fed40"
    )
    assert report["other_judge"] == [] and report["unshown_judge"] == []
    assert (report["patches"], report["compared"], report["human_ties"]) == (40, 36, 4)
    assert report["reviewers"]["reviewers"] == ["r1", "r2"]
    assert report["reviewers"]["patches"] == 14
    assert report["reviewers"]["cohens_kappa"] == pytest.approx(0.31707, abs=1e-4)

    calib, held = report["splits"]["calibration"], report["splits"]["heldout"]
    assert (calib["patches"], calib["agreement"]) == (20, 0.9)
    assert calib["cohens_kappa"] == pytest.approx(0.76190, abs=1e-4)
    assert calib["kappa_interval"] == pytest.approx((0.34783, 1.0), abs=1e-4)
    assert (calib["false_approvals"], calib["false_rejections"]) == (1, 1)
    assert calib["disagreements"] == ["p10", "p13"]
    assert (held["patches"], held["agreement"], held["cohens_kappa"]) == (16, 0.875, 0.75)
    assert held["kappa_interval"] == pytest.approx((0.375, 1.0))
    assert held["false_approval_rate"] == 0.125
    assert held["disagreements"] == ["p28", "p35"]
    # The judge over-scores implementation and under-scores security.
    assert calib["dimensions"]["implementation"]["bias"] == 0.5
    assert calib["dimensions"]["implementation"]["bias_interval"] == pytest.approx((0.3, 0.7))
    assert calib["dimensions"]["security"]["bias"] == -0.4
    assert held["dimensions"]["tests"] == {
        "patches": 16,
        "bias": 0.0,
        "bias_interval": (0.0, 0.0),
        "mean_absolute_error": 0.0,
    }

    tuned = report["tuned"]
    assert tuned["threshold"] == 0.75 and tuned["calibration_kappa"] == 1.0
    assert tuned["weights"] == pytest.approx(
        {"implementation": 1 / 3, "tests": 1 / 3, "security": 1 / 6, "conventions": 1 / 6}
    )
    assert tuned["heldout"]["cohens_kappa"] == 1.0
    assert tuned["calibration_coverage"] == {"scored": 20, "excluded": 0}
    assert tuned["heldout_coverage"] == {"scored": 16, "excluded": 0}

    assert report["verdict"] == "advisory"
    assert report["reasons"] == [
        "16 held-out patches; at least 30 needed",
        "Cohen's kappa's lower bound is 0.38; at least 0.6 needed",
        "the false-approval rate's upper bound is 0.47; at most 0.2 allowed",
    ]


def test_the_fixture_renders():
    report = cal.calibration_report(cal.parse_dataset(fixture()), {})
    lines = render.calibration_report_lines(report)
    assert lines[0] == (
        "calibration cal-fixture-v1 (evidence 58c5fcdb277e): judge gpt-5-codex, rubric v1"
    )
    assert lines[1] == "36 of 40 patches compared; 4 tied among reviewers"
    assert lines[2].startswith("reviewers r1 and r2 on 14 patches: kappa 0.32 [")
    assert any(line.startswith("calibration: 20 patches, agreement 0.90") for line in lines)
    assert "  implementation: bias +0.50 [0.30, 0.70], mean absolute error 0.50" in lines
    assert any(line.startswith("tuned on calibration: implementation 0.3") for line in lines)
    assert lines[-4] == "verdict: advisory"


# --------------------------------------------------------------------------- #
# The verdict and the statistics
# --------------------------------------------------------------------------- #


def test_enough_held_out_agreement_is_credible():
    patches = [patch(i, i % 2 == 0, i % 2 == 0) for i in range(40)]
    report = cal.calibration_report(cal.parse_dataset(dataset(patches)), {})
    assert report["verdict"] == "credible" and report["reasons"] == []
    assert report["splits"]["calibration"]["patches"] == 0
    assert report["tuned"] is None
    assert render.calibration_report_lines(report)[-1] == "verdict: credible"
    assert "calibration: no patches" in render.calibration_report_lines(report)


def test_too_many_false_approvals_keep_it_advisory():
    patches = [patch(i, i % 2 == 0, i % 2 == 0) for i in range(40)]
    patches += [patch(100 + i, False, True) for i in range(8)]
    report = cal.calibration_report(cal.parse_dataset(dataset(patches)), {})
    assert report["verdict"] == "advisory"
    assert any("false-approval" in reason for reason in report["reasons"])


def test_tuning_never_sees_the_held_out_split():
    base = [patch(i, i % 2 == 0, i % 2 == 0, split="calibration") for i in range(10)]
    held = [patch(100 + i, True, True) for i in range(5)]
    flipped = [{**p, "human": [{**p["human"][0], "ready": False}]} for p in held]
    one = cal.calibration_report(cal.parse_dataset(dataset(base + held)), {})
    two = cal.calibration_report(cal.parse_dataset(dataset(base + flipped)), {})
    assert one["tuned"]["weights"] == two["tuned"]["weights"]
    assert one["tuned"]["threshold"] == two["tuned"]["threshold"]
    assert one["tuned"]["heldout"]["agreement"] == 1.0
    assert two["tuned"]["heldout"]["agreement"] == 0.0


def test_kappa_and_the_bootstrap_say_when_they_are_undefined():
    assert cal.kappa([]) is None
    assert cal.kappa([(True, True), (True, True)]) is None
    assert cal.kappa([(True, False), (False, True)]) == -1
    assert cal._bootstrap([1.0], lambda xs: 0.0) is None
    assert cal._bootstrap([(True, True), (True, True)], cal.kappa) is None
    assert cal.tune([]) is None


def test_consensus_is_the_majority_and_the_mean_rubric():
    reviews = [
        {"reviewer": "a", "ready": True, "rubric": {"tests": 4}},
        {"reviewer": "b", "ready": True, "rubric": {"tests": 2}},
        {"reviewer": "c", "ready": False, "rubric": None},
    ]
    assert cal.consensus(reviews) == {"ready": True, "rubric": {"tests": 3.0}}
    assert cal.consensus(reviews[1:])["ready"] is None


def test_the_two_rater_form_still_works():
    labels = {"one": True, "two": False}
    result = cal.agreement(labels, {"one": False, "two": True})
    assert result["cohens_kappa"] == -1 and result["false_approvals"] == 1
    assert result["disagreements"] == ["one", "two"]
    with pytest.raises(ValueError):
        cal.agreement(labels, {"two": True})
    with pytest.raises(ValueError):
        cal.agreement({"one": 1}, {"one": True})


# --------------------------------------------------------------------------- #
# The dataset
# --------------------------------------------------------------------------- #


def test_every_problem_in_a_dataset_is_reported_at_once():
    spec = {
        "judge": {"agent": "judge"},
        "rubric_version": 2,
        "patches": [
            {"id": "a", "split": "train", "human": []},
            {"id": "a", "split": "heldout", "automated": {"ready": "yes"}, "human": [{}]},
            {
                "id": "c",
                "split": "heldout",
                "job": "s#j",
                "human": [
                    {"reviewer": "r", "ready": True, "rubric": {"tests": 9, "speed": 1}},
                    {"reviewer": "r", "ready": True, "rubric": {"tests": True}},
                    {"ready": True},
                ],
            },
            "nope",
        ],
    }
    with pytest.raises(cal.CalibrationError) as raised:
        cal.parse_dataset(spec)
    message = str(raised.value)
    for expected in (
        "version:",
        "judge: {agent, model}",
        "rubric_version: the rubric those calls used",
        "patches[0].split",
        "patches[0]: give `job`",
        "patches[0].human: a nonempty list",
        "patches[1].id: duplicate id 'a'",
        "patches[1].automated",
        "patches[1].human[0]",
        "patches[2].human[0].rubric: a mapping",
        "patches[2].human[1].rubric.tests: a score from 0 to 4",
        "patches[2].human[2].reviewer",
        "patches[2].human: one review per reviewer",
        "patches[3]: a mapping",
    ):
        assert expected in message
    for bad in ("x", {"version": "v", "patches": []}):
        with pytest.raises(cal.CalibrationError):
            cal.parse_dataset(bad)


def test_the_hash_names_exactly_what_was_measured():
    spec = fixture()
    one = cal.parse_dataset(spec)["dataset_hash"]
    changed = copy.deepcopy(spec)
    changed["patches"][0]["human"][0]["ready"] = not changed["patches"][0]["human"][0]["ready"]
    assert cal.parse_dataset(changed)["dataset_hash"] != one


def _judged(verdict: str = "ready-to-merge", **extra: Any) -> dict[str, Any]:
    return job(
        "case",
        "a",
        quality={
            **QUALITY,
            "caseFingerprint": "a" * 64,
            "hiddenTests": {**QUALITY["hiddenTests"], "expectedTotal": 10},
            "acceptance": {"met": 5, "total": 5},
            "rubric": RUBRIC,
        },
        loop={"verdict": verdict, "reviews": 1},
        **extra,
    )


def _builder_steps(stored: dict[str, Any]) -> list[dict[str, Any]]:
    return [step for step in stored.get("steps") or [] if step.get("kind") != "review"]


def _with_judge_step(stored: dict[str, Any], outcome: str = "succeeded") -> dict[str, Any]:
    step = {"kind": "review", "agent": "judge", "model": "gpt-5-codex", "outcome": outcome}
    return {**stored, "steps": [*_builder_steps(stored), step]}


def test_only_a_completed_judge_review_is_an_automated_call():
    judged = _with_judge_step(_judged())
    assert cal.automated_from_job(judged) == {
        "ready": True,
        "rubric": {k: float(v) for k, v in RUBRIC.items()},
        "judge": JUDGE,
        "revision": {"repository": judged["repository"], "head_sha": None},
    }
    head = "f" * 40
    # Without a review step's own record, the pushed head is no reviewed head.
    reported = {**judged, "pr": {**(judged.get("pr") or {}), "head_sha": head}}
    assert cal.automated_from_job(reported)["revision"]["head_sha"] is None
    assert cal.automated_from_job(_with_judge_step(_judged("changes-requested")))["ready"] is False
    # No judge: the job's own readiness (decided by its outcome here) is no judge's call.
    assert cal.automated_from_job({**_judged(), "steps": _builder_steps(_judged())}) is None
    assert cal.automated_from_job(job("case", "a", ok=False)) is None
    # A judge whose run failed made no call.
    assert cal.automated_from_job(_with_judge_step(_judged(), outcome="failed")) is None


IMPLEMENT = {"kind": "implement", "agent": "main", "model": "m"}
REVISION = {"kind": "revision", "agent": "main", "model": "m"}


def _review(verdict: str | None = None, head: str | None = None, pr: int = 3, **step: Any):
    """A review step; with ``verdict``, its own recorded review of ``head`` on ``pr``."""
    out = {"kind": "review", "agent": "judge", "model": "gpt-5-codex", "outcome": "succeeded"}
    if verdict:
        out["review"] = {"pull_request": pr, "head_sha": head, "verdict": verdict}
    return {**out, **step}


def _call(steps: list[dict[str, Any]], loop: str = "ready-to-merge", **pr: Any):
    stored = {**_judged(loop), "steps": steps, "pr": {"number": 3, **pr}}
    return cal.automated_from_job(stored)


def test_the_call_is_one_review_steps_own_record():
    pushed, reviewed, earlier = "a" * 40, "b" * 40, "c" * 40
    ready = "ready-to-merge"
    # implement -> review: the review's own head.
    call = _call([IMPLEMENT, _review(ready, reviewed)], head_sha=reviewed)
    assert call["ready"] is True and call["revision"]["head_sha"] == reviewed
    # implement -> review -> revision: the reviewed head, never the pushed one.
    call = _call([IMPLEMENT, _review(ready, reviewed), REVISION], head_sha=pushed)
    assert call["revision"]["head_sha"] == reviewed
    # The step's verdict and judge, not loop.verdict's.
    other = _review("changes-requested", reviewed, model="claude-x")
    call = _call([IMPLEMENT, other], loop=ready)
    assert call["ready"] is False and call["judge"]["model"] == "claude-x"
    # A review on another pull request is ignored, wherever it ran.
    call = _call([IMPLEMENT, _review(ready, reviewed), _review("changes-requested", pushed, pr=9)])
    assert call["ready"] is True and call["revision"]["head_sha"] == reviewed
    assert _call([IMPLEMENT, _review(ready, reviewed, pr=9)]) is None
    # A later review with no recorded verdict: the latest call is unknown, so no head.
    call = _call([IMPLEMENT, _review(ready, earlier), REVISION, _review()], head_sha=pushed)
    assert call["ready"] is True and call["revision"]["head_sha"] is None
    # A failed review with its own record made no call.
    assert _call([IMPLEMENT, _review(ready, reviewed, outcome="failed")]) is None
    # An unknown verdict is no call.
    assert _call([IMPLEMENT, _review("approve", reviewed)]) is None


def test_the_rubric_is_the_selected_review_steps_own():
    head, scored = "b" * 40, {"implementation": 1, "tests": 2, "security": 3, "conventions": 0}
    step = _review("ready-to-merge", head)
    step["review"]["rubric"] = scored
    # The job's quality.rubric (RUBRIC) is another review's: never the call's.
    assert _call([IMPLEMENT, step])["rubric"] == {k: float(v) for k, v in scored.items()}
    # A selected step without a rubric makes a call without one.
    assert _call([IMPLEMENT, _review("ready-to-merge", head)])["rubric"] is None


def test_without_a_review_record_the_call_keeps_the_loop_verdict_but_no_head():
    pushed = "a" * 40
    call = _call([IMPLEMENT, _review()], loop="changes-requested")
    assert call["ready"] is False and call["revision"]["head_sha"] is None
    assert call["rubric"] == {k: float(v) for k, v in RUBRIC.items()}
    # As #246 sends it: pr.headSha from an earlier push, the final review succeeded but
    # recorded no verdict (no step.review), and loop.verdict from another pull request.
    call = _call(
        [IMPLEMENT, _review(), REVISION, _review(outcome="succeeded")],
        loop="ready-to-merge",
        head_sha=pushed,
    )
    assert call["ready"] is True and call["revision"]["head_sha"] is None
    assert _call([IMPLEMENT, _review()], head_sha=pushed)["revision"]["head_sha"] is None
    # Neither head reported.
    assert _call([IMPLEMENT, _review()])["revision"]["head_sha"] is None


def test_calls_from_another_judge_or_none_shown_keep_it_advisory():
    patches = [patch(i, i % 2 == 0, i % 2 == 0) for i in range(40)]
    other = {**JUDGE, "model": "claude-x"}
    patches[0] = {**patches[0], "automated": {**patches[0]["automated"], "judge": other}}
    patches[1] = {**patches[1], "automated": {**patches[1]["automated"], "judge": None}}
    report = cal.calibration_report(cal.parse_dataset(dataset(patches)), {})
    assert report["other_judge"] == ["p0"] and report["unshown_judge"] == ["p1"]
    assert report["compared"] == 39  # the other judge's call is left out
    assert report["verdict"] == "advisory"
    assert any("came from another judge than gpt-5-codex" in r for r in report["reasons"])
    assert any("do not show which judge made them" in r for r in report["reasons"])
    lines = render.calibration_report_lines(report)
    assert "1 automated call(s) from another judge, left out: p0" in lines
    assert "1 automated call(s) with no judge shown: p1" in lines
    # Read from stored jobs, the same, by patch id.
    review = [{"reviewer": "r", "ready": True}]
    spec = dataset(
        [
            {"id": "a", "split": "heldout", "job": "s#1", "human": review},
            {"id": "b", "split": "heldout", "job": "s#2", "human": review},
        ]
    )
    stored = {
        "a": {"ready": True, "rubric": None, "judge": JUDGE},
        "b": {"ready": True, "rubric": None, "judge": other},
    }
    found = cal.calibration_report(cal.parse_dataset(spec), stored)
    assert (found["compared"], found["other_judge"]) == (1, ["b"])
    missing = cal.calibration_report(cal.parse_dataset(spec), {"a": stored["a"]})
    assert missing["without_automated_call"] == 1 and missing["reviewers"] is None


def test_one_job_is_one_patch():
    review = [{"reviewer": "r", "ready": True}]
    spec = dataset(
        [
            {"id": "a", "split": "calibration", "job": "s#1", "human": review},
            {"id": "b", "split": "heldout", "job": "s#1", "human": review},
        ]
    )
    with pytest.raises(cal.CalibrationError, match="job 's#1' is already another patch"):
        cal.parse_dataset(spec)


def test_a_stored_job_that_changes_changes_the_evidence_hash():
    review = [{"reviewer": "r", "ready": True}]
    parsed = cal.parse_dataset(
        dataset([{"id": "a", "split": "heldout", "job": "s#1", "human": review}])
    )
    one = cal.calibration_report(parsed, {"a": {"ready": True, "rubric": None, "judge": JUDGE}})
    two = cal.calibration_report(parsed, {"a": {"ready": False, "rubric": None, "judge": JUDGE}})
    assert one["dataset_hash"] == two["dataset_hash"]
    assert one["evidence_hash"] != two["evidence_hash"]


def test_every_tuning_candidate_is_scored_on_the_same_patches():
    # The judge's rubric misses `security` on exactly the patches it gets wrong: no
    # weighting may win by dropping them, so none of them is scored by any candidate.
    calibration = []
    for i in range(12):
        right = i % 3 != 0
        human = i % 2 == 0
        rubric = dict(RUBRIC) if human else {**RUBRIC, "tests": 0}
        if not right:
            rubric.pop("security")
        auto = {"ready": human if right else not human, "rubric": rubric, "judge": JUDGE}
        calibration.append(
            {
                "id": f"c{i}",
                "split": "calibration",
                "automated": auto,
                "human": [{"reviewer": "r", "ready": human}],
            }
        )
    partial = {"ready": True, "rubric": {"tests": 4}, "judge": JUDGE}
    held = [{**patch(100 + i, True, True), "automated": partial} for i in range(3)]
    report = cal.calibration_report(cal.parse_dataset(dataset(calibration + held)), {})
    tuned = report["tuned"]
    assert tuned["calibration_coverage"] == {"scored": 8, "excluded": 4}
    assert tuned["heldout_coverage"] == {"scored": 0, "excluded": 3}
    assert tuned["heldout"]["patches"] == 0
    lines = render.calibration_report_lines(report)
    assert "  4 calibration patch(es) without a complete rubric not scored" in lines
    assert "  3 heldout patch(es) without a complete rubric not scored" in lines
    complete = [r for r in calibration if "security" in r["automated"]["rubric"]]
    rows = [
        {"human": {"ready": r["human"][0]["ready"]}, "automated": r["automated"]} for r in complete
    ]
    assert tuned["calibration_kappa"] == cal.kappa(
        cal._rule_pairs(rows, tuned["weights"], tuned["threshold"])
    )


def test_a_packet_needs_no_reviews_yet():
    spec = dataset(
        [
            {"id": "a", "split": "heldout", "job": "s#1"},
            {"id": "b", "split": "heldout", "job": "s#2", "human": []},
        ]
    )
    with pytest.raises(cal.CalibrationError, match="a nonempty list of reviews"):
        cal.parse_dataset(spec)
    waiting = cal.parse_dataset(spec, reviewed=False)
    assert [p["human"] for p in waiting["patches"]] == [[], []]
    assert len(cal.blind_packet(waiting, {})) == 2


def test_the_review_packet_names_no_model_and_is_shuffled_reproducibly():
    dataset = cal.parse_dataset(fixture())
    jobs = {
        "p01": {
            "repository": "acme/sandbox",
            "issue": 17,
            "pr": {"url": "https://github.com/acme/sandbox/pull/3"},
            "benchmark": {"arm": "flash"},
            "steps": [{"model": "mistral-5-0-flash"}],
            "quality": {"rubric": RUBRIC},
        }
    }
    packet = cal.blind_packet(dataset, jobs)
    assert [p["id"] for p in packet] == [p["id"] for p in cal.blind_packet(dataset, jobs)]
    assert [p["id"] for p in packet] != [p["id"] for p in dataset["patches"]]
    first = next(p for p in packet if p["id"] == "p01")
    sha = dataset["patches"][0]["revision"]["head_sha"]
    assert first == {
        "id": "p01",
        # The immutable revision people review; the pull request is only context.
        "revision": {"repository": "acme/sandbox", "head_sha": sha},
        "commit_url": f"https://github.com/acme/sandbox/commit/{sha}",
        "issue": 17,
        "pull_request_context": "https://github.com/acme/sandbox/pull/3",
        "review": {
            "reviewer": None,
            "ready": None,
            "rubric": dict.fromkeys(cal.DIMENSIONS),
            "evidence": None,
        },
    }
    text = json.dumps(packet)
    for leak in ("flash", "mistral", 'rubric": {"implementation": 4'):
        assert leak not in text


# --------------------------------------------------------------------------- #
# The commands
# --------------------------------------------------------------------------- #


def test_calibrate_prints_the_report(world, tmp_path):  # noqa: F811
    result = cli("bench", "calibrate", str(FIXTURE), "--json")
    assert result.code == 0
    report = json.loads(result.out)
    assert report["type"] == "calibration_report" and report["verdict"] == "advisory"
    human = cli("bench", "calibrate", str(FIXTURE))
    assert "verdict: advisory" in human.err


def test_calibrate_reads_automated_calls_from_stored_jobs(world, tmp_path, monkeypatch):  # noqa: F811
    spec = dataset(
        [
            {
                "id": "p1",
                "split": "heldout",
                "job": "s#1",
                "human": [{"reviewer": "r", "ready": False}],
            },
            {
                "id": "p2",
                "split": "heldout",
                "job": "s#2",
                "human": [{"reviewer": "r", "ready": True}],
            },
        ]
    )
    path = tmp_path / "cal.yaml"
    path.write_text(yaml.safe_dump(spec), encoding="utf-8")
    asked = []

    async def jobs(api, dataset, err):
        asked.append([p["job"] for p in dataset["patches"]])
        return {"p1": {"quality": {}}, "p2": {"quality": {}}}

    monkeypatch.setattr(bench, "_patch_jobs", jobs)
    monkeypatch.setattr(
        cal, "automated_from_job", lambda job: {"ready": True, "rubric": None, "judge": JUDGE}
    )
    report = json.loads(cli("bench", "calibrate", str(path), "--json").out)
    assert asked == [["s#1", "s#2"]]
    assert report["splits"]["heldout"]["false_approvals"] == 1


def test_a_bad_dataset_is_a_usage_problem(world, tmp_path):  # noqa: F811
    path = tmp_path / "cal.yaml"
    path.write_text("version: v\npatches: []\n", encoding="utf-8")
    result = cli("bench", "calibrate", str(path))
    assert result.code != 0 and "patches: a nonempty list" in result.err
    missing = cli("bench", "calibrate", str(tmp_path / "none.yaml"))
    assert missing.code != 0


def test_blind_works_before_any_review(world, tmp_path, monkeypatch):  # noqa: F811
    async def jobs(api, dataset_, err):
        return {"a": {"repository": "acme/sandbox", "issue": 3}}

    monkeypatch.setattr(bench, "_patch_jobs", jobs)
    path = tmp_path / "waiting.yaml"
    waiting = dataset([{"id": "a", "split": "heldout", "job": "s#1"}])
    path.write_text(yaml.safe_dump(waiting), encoding="utf-8")
    printed = json.loads(cli("bench", "blind", str(path)).out)
    assert printed["patches"][0]["revision"]["repository"] == "acme/sandbox"
    assert printed["patches"][0]["issue"] == 3
    assert cli("bench", "calibrate", str(path)).code != 0


def test_blind_writes_the_packet(world, tmp_path, monkeypatch):  # noqa: F811
    async def jobs(api, dataset, err):
        return {}

    monkeypatch.setattr(bench, "_patch_jobs", jobs)
    out = tmp_path / "packet.json"
    result = cli("bench", "blind", str(FIXTURE), "--out", str(out))
    assert result.code == 0 and "wrote 40 patch(es)" in result.err
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["version"] == "cal-fixture-v1" and len(written["patches"]) == 40
    printed = json.loads(cli("bench", "blind", str(FIXTURE), "--seed", "1").out)
    assert [p["id"] for p in printed["patches"]] != [p["id"] for p in written["patches"]]


async def test_patch_jobs_reads_each_named_job_and_warns_of_missing_ones():
    from nimbus.cli import remote

    class Api:
        async def get(self, path):
            if path.endswith("gone"):
                raise remote.RemoteNotFoundError("no")
            return {"path": path}

    import io

    err = io.StringIO()
    dataset = {
        "patches": [{"id": "a", "job": "s#1"}, {"id": "b", "job": "gone"}, {"id": "c", "job": None}]
    }
    found = await bench._patch_jobs(Api(), dataset, err)
    assert found == {"a": {"path": "/agent-jobs/s%231"}}
    assert "b: no stored job 'gone'" in err.getvalue()


def test_routing_recommendations_stay_advisory():
    from nimbus.agentjobs import benchmark

    found = benchmark._recommend(["a", "b"], [], {"a": {}, "b": {}}, "success_rate", [])
    assert found["advisory"] is True
    lines = render._bench_tier_lines(
        {
            "tiers": {
                "routine": {
                    "cases": 1,
                    "arms": {},
                    "recommendation": {**found, "arm": "a", "basis": "best_unpriced"},
                }
            }
        },
        lambda result: [],
        [],
    )
    assert lines[-1].endswith("(advisory)")


# --------------------------------------------------------------------------- #
# One immutable revision is one patch (#95 review)
# --------------------------------------------------------------------------- #


def test_every_patch_names_the_revision_reviewed():
    bare = {
        "version": "v",
        "judge": JUDGE,
        "rubric_version": 1,
        "patches": [
            {
                "id": "a",
                "split": "heldout",
                "automated": {"ready": True, "judge": JUDGE},
                "human": [{"reviewer": "r", "ready": True}],
            }
        ],
    }
    with pytest.raises(cal.CalibrationError, match=r"patches\[0\]\.revision"):
        cal.parse_dataset(bare)
    bare["patches"][0]["revision"] = {"repository": "acme/sandbox", "head_sha": "main"}
    with pytest.raises(cal.CalibrationError, match="the immutable revision reviewed"):
        cal.parse_dataset(bare)


def test_two_jobs_that_left_one_head_are_one_patch():
    review = [{"reviewer": "r", "ready": True}]
    same = rev("shared")
    spec = dataset(
        [
            {"id": "a", "split": "calibration", "job": "s#1", "revision": same, "human": review},
            {"id": "b", "split": "heldout", "job": "s#2", "revision": same, "human": review},
            {
                "id": "c",
                "split": "heldout",
                "revision": {**same, "repository": "ACME/Sandbox"},
                "automated": {"ready": True, "judge": JUDGE},
                "human": review,
            },
        ]
    )
    with pytest.raises(cal.CalibrationError) as raised:
        cal.parse_dataset(spec)
    assert "patches[1].revision: the same revision as patch 'a'" in str(raised.value)
    assert "patches[2].revision: the same revision as patch 'a'" in str(raised.value)


def test_a_stored_job_must_have_reviewed_the_patchs_revision():
    review = [{"reviewer": "r", "ready": True}]
    spec = cal.parse_dataset(
        dataset(
            [
                {"id": "a", "split": "heldout", "job": "s#1", "human": review},
                {"id": "b", "split": "heldout", "job": "s#2", "human": review},
                {"id": "c", "split": "heldout", "job": "s#3", "human": review},
                {"id": "d", "split": "heldout", "job": "s#4", "human": review},
            ]
        )
    )
    heads = {p["id"]: p["revision"]["head_sha"] for p in spec["patches"]}

    def call(repository: str, head: str | None) -> dict[str, Any]:
        return {
            "ready": True,
            "rubric": None,
            "judge": JUDGE,
            "revision": {"repository": repository, "head_sha": head},
        }

    report = cal.calibration_report(
        spec,
        {
            "a": call("acme/sandbox", heads["a"]),  # verified
            "b": call("acme/sandbox", "0" * 40),  # another head
            "c": call("acme/other", heads["c"]),  # another repository
            "d": call("Acme/Sandbox", None),  # head not reported
        },
    )
    assert report["other_revision"] == ["b", "c"]
    assert report["unverified_revision"] == ["d"]
    assert report["compared"] == 2
    assert any("reviewed another revision" in r for r in report["reasons"])
    assert any("do not report the head they reviewed" in r for r in report["reasons"])
    lines = render.calibration_report_lines(report)
    assert "2 automated call(s) of another revision, left out: b, c" in lines
    assert "1 automated call(s) with the reviewed head unverified: d" in lines
