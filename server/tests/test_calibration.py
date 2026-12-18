"""Calibrating the benchmark judge against human review (#95)."""

from __future__ import annotations

import copy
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


def fixture() -> dict[str, Any]:
    return yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))


def patch(i: int, human: bool, judge: bool, split: str = "heldout", **extra: Any) -> dict:
    return {
        "id": f"p{i}",
        "split": split,
        "automated": {"ready": judge, "rubric": RUBRIC if judge else {**RUBRIC, "tests": 1}},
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
        "763a6ad7a7526ec72cfc9ce60c88623c6b972edecabed58ac9a57aba4d74a2aa"
    )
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

    assert report["verdict"] == "advisory"
    assert report["reasons"] == [
        "16 held-out patches; at least 30 needed",
        "Cohen's kappa's lower bound is 0.38; at least 0.6 needed",
        "the false-approval rate's upper bound is 0.47; at most 0.2 allowed",
    ]


def test_the_fixture_renders():
    report = cal.calibration_report(cal.parse_dataset(fixture()), {})
    lines = render.calibration_report_lines(report)
    assert lines[0] == "calibration cal-fixture-v1 (763a6ad7a752): judge gpt-5-codex, rubric v1"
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
    report = cal.calibration_report(cal.parse_dataset({"version": "v", "patches": patches}), {})
    assert report["verdict"] == "credible" and report["reasons"] == []
    assert report["splits"]["calibration"]["patches"] == 0
    assert report["tuned"] is None
    assert render.calibration_report_lines(report)[-1] == "verdict: credible"
    assert "calibration: no patches" in render.calibration_report_lines(report)


def test_too_many_false_approvals_keep_it_advisory():
    patches = [patch(i, i % 2 == 0, i % 2 == 0) for i in range(40)]
    patches += [patch(100 + i, False, True) for i in range(8)]
    report = cal.calibration_report(cal.parse_dataset({"version": "v", "patches": patches}), {})
    assert report["verdict"] == "advisory"
    assert any("false-approval" in reason for reason in report["reasons"])


def test_tuning_never_sees_the_held_out_split():
    base = [patch(i, i % 2 == 0, i % 2 == 0, split="calibration") for i in range(10)]
    held = [patch(100 + i, True, True) for i in range(5)]
    flipped = [{**p, "human": [{**p["human"][0], "ready": False}]} for p in held]
    one = cal.calibration_report(cal.parse_dataset({"version": "v", "patches": base + held}), {})
    two = cal.calibration_report(cal.parse_dataset({"version": "v", "patches": base + flipped}), {})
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
        ]
    }
    with pytest.raises(cal.CalibrationError) as raised:
        cal.parse_dataset(spec)
    message = str(raised.value)
    for expected in (
        "version:",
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


def test_automated_calls_are_read_from_the_stored_job():
    graded = job(
        "case",
        "a",
        quality={
            **QUALITY,
            "caseFingerprint": "a" * 64,
            "hiddenTests": {**QUALITY["hiddenTests"], "expectedTotal": 10},
            "acceptance": {"met": 5, "total": 5},
            "rubric": RUBRIC,
        },
        loop={"verdict": "ready-to-merge", "reviews": 1},
    )
    assert cal.automated_from_job(graded) == {
        "ready": True,
        "rubric": {k: float(v) for k, v in RUBRIC.items()},
    }
    assert cal.automated_from_job(job("case", "a", ok=True)) is None
    spec = {
        "version": "v",
        "patches": [
            {
                "id": "p1",
                "split": "heldout",
                "job": "s#1",
                "human": [{"reviewer": "r", "ready": True}],
            },
            {
                "id": "p2",
                "split": "heldout",
                "job": "s#2",
                "human": [{"reviewer": "r", "ready": True}],
            },
        ],
    }
    report = cal.calibration_report(cal.parse_dataset(spec), {"p1": cal.automated_from_job(graded)})
    assert report["compared"] == 1 and report["without_automated_call"] == 1
    assert report["reviewers"] is None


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
    assert first == {
        "id": "p01",
        "repository": "acme/sandbox",
        "issue": 17,
        "pull_request": "https://github.com/acme/sandbox/pull/3",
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
    spec = {
        "version": "v",
        "patches": [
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
        ],
    }
    path = tmp_path / "cal.yaml"
    path.write_text(yaml.safe_dump(spec), encoding="utf-8")
    asked = []

    async def jobs(api, dataset, err):
        asked.append([p["job"] for p in dataset["patches"]])
        return {"p1": {"quality": {}}, "p2": {"quality": {}}}

    monkeypatch.setattr(bench, "_patch_jobs", jobs)
    monkeypatch.setattr(cal, "automated_from_job", lambda job: {"ready": True, "rubric": None})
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
