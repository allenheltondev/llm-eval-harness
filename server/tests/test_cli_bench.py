"""``nimbus bench``: suite validation, signed dispatch to Updraft, waiting, the report.

Nothing here touches the network: Updraft and the harness are both answered by
one ``httpx.MockTransport`` swapped in through ``remote.transport``, AWS
credentials are fixed, and the wait loop runs on a fake clock.
"""

from __future__ import annotations

import copy
import io
import json
import subprocess
import types
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import yaml
from botocore.credentials import Credentials
from fastapi import FastAPI

from nimbus.cli import bench, bench_preflight, bench_validate, remote, render
from nimbus.cli.main import main
from nimbus.errors import AppError

SHA_A = "a" * 40
SHA_B = "b" * 40
#: Where the default branch is (every case without a base starts there).
HEAD_SHA = "e" * 40
UPDRAFT = "https://updraft.example.com/api/benchmark/jobs"
STACK = "https://harness.example.com"

SUITE = {
    "updraft": {"url": UPDRAFT, "region": "us-east-1"},
    "repository": "owner/benchmark-repo",
    "workflow": "implement",
    "actor": "allenheltondev",
    "config_version": 12,
    "arms": {"flash": {"agent": "vibe-m5-flash"}, "baseline": {"agent": "claude-opus"}},
    "cases": [
        {
            "id": "add-retry-backoff",
            "issue": 14,
            "hidden_tests": {
                "ref": "refs/updraft/hidden/add-retry-backoff",
                "paths": ["tests/hidden/"],
                "command": "npm test -- tests/hidden",
            },
        },
        {"id": "fix-pagination", "issue": 15},
    ],
    "timeout_minutes": 30,
}


def report(run_id: str, outcomes: dict[tuple[str, str], str]) -> dict[str, Any]:
    """A #76-shaped report; a (case, arm) missing from ``outcomes`` has no job yet."""
    arms = ["flash", "baseline"]
    cases = []
    for case_id in ("add-retry-backoff", "fix-pagination"):
        results = {}
        for arm in arms:
            outcome = outcomes.get((case_id, arm), "pending")
            results[arm] = {
                "job_id": None if outcome == "pending" else f"job_{case_id}_{arm}",
                "outcome": outcome,
                "excluded_reason": None,
                "hidden_tests": None,
                "acceptance": None,
                "rounds": 1,
                "merged": False,
                "cost_usd": 0.12,
                "duration_ms": 61000,
            }
        cases.append({"case_id": case_id, "results": results})
    summary = {
        arm: {
            "success_rate": {"rate": 0.5, "interval": [0.09, 0.91], "successes": 1, "trials": 2},
            "hidden_test_pass_rate": {
                "rate": 1.0,
                "interval": [0.34, 1.0],
                "successes": 2,
                "trials": 2,
            },
            "headline": "hidden_test_pass_rate",
            "acceptance_met_rate": None,
            "mean_rounds": 1.0,
            "cost_per_success": 0.24,
            "median_duration_ms": 61000,
            "completed": sum(1 for (_, a), o in outcomes.items() if a == arm and o != "pending"),
            "pending": 2 - sum(1 for (_, a), o in outcomes.items() if a == arm and o != "pending"),
        }
        for arm in arms
    }
    pending = sum(
        1 for case in cases for result in case["results"].values() if result["outcome"] == "pending"
    )
    return {
        "run_id": run_id,
        "basis": "paired",
        "complete": pending == 0,
        "pending": pending,
        "window": {"since": "2026-12-01T00:00:00+00:00", "until": "2026-12-17T00:00:00+00:00"},
        "truncated": False,
        "arms": arms,
        "cases": cases,
        "summary": summary,
        "pairs": [
            {
                "a": "flash",
                "b": "baseline",
                "metric": "hidden_test_pass_rate",
                "a_only": 0,
                "b_only": 1,
                "both": 1,
                "neither": 0,
                "mcnemar_p": 1.0,
                "distinguishable": False,
            }
        ],
        "warnings": ["2 paired cases: too few to tell the arms apart"],
    }


ALL_DONE = {
    ("add-retry-backoff", "flash"): "success",
    ("add-retry-backoff", "baseline"): "success",
    ("fix-pagination", "flash"): "failure",
    ("fix-pagination", "baseline"): "success",
}


class World:
    """Updraft's dispatch route and the harness's report routes, from memory."""

    def __init__(self) -> None:
        self.dispatched: list[tuple[dict[str, Any], httpx.Headers]] = []
        self.harness: list[httpx.Request] = []
        #: (caseId, arm) -> (status, body) overrides; default 200 launched.
        self.refuse: dict[tuple[str, str], list[tuple[int, dict[str, Any]]]] = {}
        self.seen: set[tuple[str, str, str, str]] = set()
        #: Successive answers to the report route: a dict, or 404.
        self.reports: list[dict[str, Any] | int] = []
        self.runs_page: dict[str, Any] = {"items": []}
        #: What `git ls-remote` finds: ref -> sha (missing: nothing).
        self.refs: dict[str, str] = {"refs/updraft/hidden/add-retry-backoff": SHA_A}
        self.ls_remote_calls: list[tuple[str, str]] = []
        #: What a case's base resolves to (bench.pin_bases): the default branch by default.
        self.bases: dict[str, str] = {"HEAD": HEAD_SHA}
        self.base_calls: list[str] = []
        #: Updraft's catalog (``None``: 404) and the stack's cost history (``None``: 404),
        #: read by the preflight (#97).
        self.catalog: dict[str, Any] | None = None
        self.history: dict[str, Any] | None = None
        self.preflight_reads: list[httpx.Request] = []

    def resolve_ref(self, repository: str, ref: str) -> str | None:
        self.base_calls.append(ref)
        return self.bases.get(ref)

    def ls_remote(self, repository: str, ref: str) -> str | None:
        self.ls_remote_calls.append((repository, ref))
        return self.refs.get(ref)

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(("/api/benchmark/catalog", "/benchmark-cost-history")):
            self.preflight_reads.append(request)
            answer = self.catalog if request.url.path.endswith("catalog") else self.history
            if answer is None:
                return httpx.Response(404, json={"error": {"message": "not found"}})
            return httpx.Response(200, json=answer)
        if request.url.host == "updraft.example.com":
            body = json.loads(request.content)
            self.dispatched.append((body, request.headers))
            ident = body["benchmark"]
            key = (ident["caseId"], ident["arm"])
            if self.refuse.get(key):
                status, answer = self.refuse[key].pop(0)
                return httpx.Response(status, json=answer)
            # The trial is part of the job's identity only when it is sent (#227).
            trial = f"_t{ident['trial']}" if "trial" in ident else ""
            full = (ident["runId"], *key, trial)
            disposition = "duplicate" if full in self.seen else "launched"
            self.seen.add(full)
            return httpx.Response(
                200, json={"disposition": disposition, "jobId": f"job_{key[0]}_{key[1]}{trial}"}
            )
        self.harness.append(request)
        path = request.url.path
        if path == "/api/v1/agent-jobs/benchmarks":
            return httpx.Response(200, json=self.runs_page)
        if path.startswith("/api/v1/agent-jobs/benchmarks/"):
            answer = self.reports.pop(0) if len(self.reports) > 1 else self.reports[0]
            if answer == 404:
                return httpx.Response(404, json={"error": {"message": "no such run"}})
            return httpx.Response(200, json=answer)
        return httpx.Response(404, json={"error": {"message": "not found"}})


@pytest.fixture
def world(tmp_path, monkeypatch) -> World:
    monkeypatch.setenv("NIMBUS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.delenv("EVALHARNESS_CONFIG_DIR", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    remote.save_login(remote.Login(url=STACK))
    world = World()
    monkeypatch.setattr(remote, "transport", httpx.MockTransport(world.handle))
    monkeypatch.setattr(bench, "aws_credentials", lambda: Credentials("AKIDEXAMPLE", "secret"))
    monkeypatch.setattr(bench, "ls_remote", world.ls_remote)
    monkeypatch.setattr(bench_validate, "resolve_ref", world.resolve_ref)
    monkeypatch.setattr(bench, "DISPATCH_RETRY_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(bench, "POLL_INITIAL_SECONDS", 0.0)
    # The person at the terminal confirms the preflight's warnings (#97).
    monkeypatch.setattr(bench_preflight, "confirm", lambda question, err: True)
    # A clock that moves a minute every time it is read, so waiting is instant
    # and the timeout is reached in a known number of polls.
    now = {"t": 0.0}

    def tick() -> float:
        now["t"] += 60.0
        return now["t"]

    monkeypatch.setattr(bench, "time", types.SimpleNamespace(monotonic=tick))
    return world


@pytest.fixture
def suite_file(tmp_path):
    def write(spec: dict[str, Any] | None = None) -> str:
        path = tmp_path / "bench.yaml"
        path.write_text(yaml.safe_dump(SUITE if spec is None else spec), encoding="utf-8")
        return str(path)

    return write


def cli(*argv: str) -> types.SimpleNamespace:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err)
    return types.SimpleNamespace(code=code, out=out.getvalue(), err=err.getvalue())


# --------------------------------------------------------------------------- #
# The suite file
# --------------------------------------------------------------------------- #


class TestSuite:
    def test_init_writes_a_starter_that_validates(self, tmp_path, world):
        path = tmp_path / "bench.yaml"
        result = cli("bench", "init", str(path))
        assert result.code == 0
        assert "nimbus bench run --suite" in result.err
        suite = bench.load_suite(path)
        assert set(suite.arms) == {"candidate", "baseline"}
        assert suite.cases[0]["hidden_tests"]["paths"] == ["tests/hidden/"]
        assert cli("bench", "init", str(path)).code == 1  # never over an existing file
        assert cli("bench", "init", str(path), "--force").code == 0

    def test_a_valid_file_parses(self):
        suite = bench.parse_suite(SUITE)
        assert suite.arms == {"flash": "vibe-m5-flash", "baseline": "claude-opus"}
        assert suite.config_version == 12
        assert suite.timeout_minutes == 30
        assert [case["id"] for case in suite.cases] == ["add-retry-backoff", "fix-pagination"]

    def test_defaults(self):
        spec = {key: value for key, value in SUITE.items() if key != "timeout_minutes"}
        del spec["config_version"]
        suite = bench.parse_suite(spec)
        assert suite.timeout_minutes == bench.DEFAULT_TIMEOUT_MINUTES
        assert suite.config_version is None

    @pytest.mark.parametrize(
        ("change", "message"),
        [
            ({"extra": 1}, "unknown key 'extra'"),
            ({"updraft": {"url": UPDRAFT, "region": "us-east-1", "stage": "x"}}, "'stage'"),
            ({"updraft": {"url": "http://plain", "region": "us-east-1"}}, "updraft.url"),
            ({"repository": "not-a-repo"}, "repository: expected owner/name"),
            ({"actor": "-bad"}, "actor"),
            ({"config_version": 0}, "config_version"),
            ({"timeout_minutes": -1}, "timeout_minutes"),
            ({"arms": {}}, "arms: expected"),
            ({"arms": {"bad arm": {"agent": "x"}}}, "arms.bad arm"),
            ({"arms": {"a": {"agent": "x", "model": "y"}}}, "unknown key 'model'"),
            ({"arms": {"a": {"agent": "has space"}}}, "arms.a.agent"),
            ({"cases": []}, "cases: expected"),
            ({"cases": [{"id": "-x", "issue": 1}]}, "cases[0].id"),
            ({"cases": [{"id": "a", "issue": 1}, {"id": "a", "issue": 2}]}, "duplicate case id"),
            ({"cases": [{"id": "a", "issue": 0}]}, "cases[0].issue"),
            ({"cases": [{"id": "a", "issue": 1, "prompt": "x"}]}, "unknown key 'prompt'"),
            (
                {"cases": [{"id": "a", "issue": 1, "hidden_tests": {"ref": "r", "paths": ["t"]}}]},
                "missing 'command'",
            ),
            (
                {
                    "cases": [
                        {
                            "id": "a",
                            "issue": 1,
                            "hidden_tests": {"ref": "r", "paths": ["../x"], "command": "t"},
                        }
                    ]
                },
                "must be relative",
            ),
        ],
    )
    def test_problems_are_named(self, change, message):
        with pytest.raises(bench.BenchSuiteError) as caught:
            bench.parse_suite({**SUITE, **change})
        assert message in str(caught.value)

    @pytest.mark.parametrize(
        ("hidden", "message"),
        [
            ({"ref": "refs/heads/main"}, "hidden_tests.ref"),
            ({"ref": "refs/tags/v1"}, "hidden_tests.ref"),
            ({"ref": "refs/pull/1/head"}, "hidden_tests.ref"),
            ({"ref": "updraft/hidden/x"}, "hidden_tests.ref"),
            ({"ref": "refs/updraft/../x"}, "hidden_tests.ref"),
            ({"ref": "refs/updraft//x"}, "hidden_tests.ref"),
            ({"ref": "refs/updraft/.x"}, "hidden_tests.ref"),
            ({"ref": "refs/updraft/x.lock"}, "hidden_tests.ref"),
            ({"ref": "refs/updraft/x y"}, "hidden_tests.ref"),
            ({"ref": "refs/" + "a" * 241}, "hidden_tests.ref"),
            ({"paths": []}, "1-50 paths"),
            ({"paths": [f"t{i}" for i in range(51)]}, "1-50 paths"),
            ({"paths": "tests/"}, "1-50 paths"),
            ({"paths": ["tests/*.js"]}, "must be relative"),
            ({"paths": ["/abs"]}, "must be relative"),
            ({"paths": ["./tests"]}, "must be relative"),
            ({"paths": ["tests/../x"]}, "must be relative"),
            ({"paths": [".git/hooks"]}, "must be relative"),
            ({"paths": ["a/.GIT"]}, "must be relative"),
            ({"paths": ["-rf"]}, "must be relative"),
            ({"paths": ["a//b"]}, "must be relative"),
            ({"paths": [""]}, "must be relative"),
            ({"paths": ["a" * 257]}, "must be relative"),
            ({"paths": [7]}, "must be relative"),
            ({"command": "npm test\nrm -rf /"}, "hidden_tests.command"),
            ({"command": "npm\ttest"}, "hidden_tests.command"),
            ({"command": "  "}, "hidden_tests.command"),
            ({"command": "x" * 1001}, "hidden_tests.command"),
            ({"timeout": 5}, "unknown key 'timeout'"),
            ({"sha": "A" * 40}, "hidden_tests.sha"),
            *(
                ({"expectedTotal": n}, "hidden_tests.expectedTotal")
                for n in (None, True, False, 1.5, "1", 0, -1, 10_000_001)
            ),
            ({"sha": "a" * 39}, "hidden_tests.sha"),
            ({"sha": "g" * 40}, "hidden_tests.sha"),
            ({"sha": "a" * 40 + "\n"}, "hidden_tests.sha"),
        ],
    )
    def test_hidden_tests_follow_updrafts_rules(self, hidden, message):
        spec = {
            "ref": "refs/updraft/hidden/a",
            "paths": ["tests/hidden/"],
            "command": "npm test",
            **hidden,
        }
        with pytest.raises(bench.BenchSuiteError) as caught:
            bench.parse_suite({**SUITE, "cases": [{"id": "a", "issue": 1, "hidden_tests": spec}]})
        assert message in str(caught.value)

    @pytest.mark.parametrize(
        "hidden",
        [
            {"ref": "refs/updraft/hidden/a_b.c-1", "paths": ["tests/hidden/"], "command": "t"},
            {
                "ref": "refs/x",
                "paths": ["t"],
                "command": "t",
                "sha": "0123456789abcdef" * 2 + "0" * 8,
            },
            {"ref": "refs/x", "paths": ["a@b+c=d,e.f", "dir/"], "command": "x" * 1000},
            {"ref": "refs/" + "a" * 240, "paths": ["a" * 256] * 50, "command": "make test"},
        ],
    )
    def test_hidden_tests_updraft_accepts(self, hidden):
        suite = bench.parse_suite(
            {**SUITE, "cases": [{"id": "a", "issue": 1, "hidden_tests": hidden}]}
        )
        assert suite.cases[0]["hidden_tests"] == hidden

    def test_one_invalid_case_dispatches_nothing(self, world, suite_file):
        invalid = {
            "id": "bad",
            "issue": 16,
            "hidden_tests": {"ref": "refs/heads/main", "paths": ["t/"], "command": "t"},
        }
        spec = {**SUITE, "cases": [SUITE["cases"][0], invalid]}
        result = cli("bench", "run", "--suite", suite_file(spec), "--run-id", "r1")
        assert result.code == 2
        assert "cases[1].hidden_tests.ref" in result.err
        assert world.dispatched == []
        assert not bench.manifest_path("r1").exists()

    def test_a_suite_past_what_one_report_covers_dispatches_nothing(self, world, suite_file):
        arms = {f"a{i}": {"agent": "vibe-m5-flash"} for i in range(bench.MAX_ARMS + 1)}
        result = cli("bench", "run", "--suite", suite_file({**SUITE, "arms": arms}))
        assert result.code == 2
        assert f"arms: at most {bench.MAX_ARMS}" in result.err
        cases = [{"id": f"c{i}", "issue": i + 1} for i in range(bench.MAX_CASES + 1)]
        result = cli("bench", "run", "--suite", suite_file({**SUITE, "cases": cases}))
        assert result.code == 2
        assert f"cases: at most {bench.MAX_CASES}" in result.err
        assert world.dispatched == []
        # Exactly at the limits is fine.
        at_cap = {f"a{i}": {"agent": "vibe-m5-flash"} for i in range(bench.MAX_ARMS)}
        assert len(bench.parse_suite({**SUITE, "arms": at_cap}).arms) == bench.MAX_ARMS

    def test_every_problem_is_reported_at_once(self):
        with pytest.raises(bench.BenchSuiteError) as caught:
            bench.parse_suite({"extra": 1, "cases": [{"id": "a", "issue": 1}] * 2})
        text = str(caught.value)
        assert "unknown key 'extra'" in text and "missing 'updraft'" in text
        assert "duplicate case id" in text

    def test_a_bad_file_is_a_usage_error_and_dispatches_nothing(self, world, suite_file):
        result = cli("bench", "run", "--suite", suite_file({**SUITE, "arms": {}}))
        assert result.code == 2
        assert "--suite" in result.err and "arms" in result.err
        assert world.dispatched == []

    def test_unreadable_files(self, world, tmp_path):
        assert "No such file" in cli("bench", "run", "--suite", str(tmp_path / "gone")).err
        broken = tmp_path / "broken.yaml"
        broken.write_text("a: [", encoding="utf-8")
        assert "not valid YAML" in cli("bench", "run", "--suite", str(broken)).err
        broken.write_text("- a list", encoding="utf-8")
        assert "mapping at the top level" in cli("bench", "run", "--suite", str(broken)).err

    def test_a_bad_run_id_or_timeout_is_a_usage_error(self, world, suite_file):
        path = suite_file()
        assert cli("bench", "run", "--suite", path, "--run-id", "has/slash").code == 2
        assert cli("bench", "run", "--suite", path, "--timeout-minutes", "0").code == 2
        assert world.dispatched == []


# --------------------------------------------------------------------------- #
# Dispatch
# --------------------------------------------------------------------------- #


class TestDispatch:
    @pytest.mark.parametrize("expected", [1, 10_000_000])
    def test_pinned_count_dispatch_resume_and_cache(self, world, suite_file, expected):
        from nimbus.cli.bench_validate import validation_key

        spec = json.loads(json.dumps(SUITE))
        case = spec["cases"][0]

        def suite_key():
            return validation_key(spec["repository"], case)

        original = suite_key()
        case["hidden_tests"]["expectedTotal"] = expected
        pinned = suite_key()
        assert original != pinned
        args = ("--run-id", "pinned", "--no-wait")
        assert cli("bench", "run", "--suite", suite_file(spec), *args).code == 0
        assert [
            body["hiddenTests"]["expectedTotal"]
            for body, _ in world.dispatched
            if "hiddenTests" in body
        ] == [expected] * len(spec["arms"])
        sent = len(world.dispatched)
        for changed in (2, None):
            if changed:
                case["hidden_tests"]["expectedTotal"] = changed
            else:
                del case["hidden_tests"]["expectedTotal"]
            assert suite_key() != pinned
            result = cli("bench", "run", "--suite", suite_file(spec), *args)
            assert result.code == 2 and "must grade it the same way" in result.err
            assert len(world.dispatched) == sent

    def test_an_explicit_sha_is_sent_and_nothing_is_resolved(self, world, suite_file):
        case = {
            **SUITE["cases"][0],
            "hidden_tests": {**SUITE["cases"][0]["hidden_tests"], "sha": SHA_B},
        }
        spec = {**SUITE, "cases": [case, SUITE["cases"][1]]}
        result = cli("bench", "run", "--suite", suite_file(spec), "--run-id", "r1", "--no-wait")
        assert result.code == 0
        shas = {b["hiddenTests"]["sha"] for b, _ in world.dispatched if "hiddenTests" in b}
        assert shas == {SHA_B}
        assert world.ls_remote_calls == []
        assert bench.load_manifest("r1")["hidden_tests"] == {
            "add-retry-backoff": {"ref": "refs/updraft/hidden/add-retry-backoff", "sha": SHA_B}
        }

    def test_an_unresolvable_ref_dispatches_nothing(self, world, suite_file):
        world.refs = {}
        result = cli("bench", "run", "--suite", suite_file(), "--run-id", "r1")
        assert result.code == 2
        assert "does not resolve to a commit in owner/benchmark-repo" in result.err
        assert world.dispatched == []
        assert not bench.manifest_path("r1").exists()

    def test_a_resume_reuses_the_recorded_sha_after_the_ref_moved(self, world, suite_file):
        path = suite_file()
        assert cli("bench", "run", "--suite", path, "--run-id", "r1", "--no-wait").code == 0
        world.refs["refs/updraft/hidden/add-retry-backoff"] = SHA_B  # the ref moved
        world.dispatched.clear()
        assert cli("bench", "run", "--suite", path, "--run-id", "r1", "--no-wait").code == 0
        shas = {b["hiddenTests"]["sha"] for b, _ in world.dispatched if "hiddenTests" in b}
        assert shas == {SHA_A}
        assert len(world.ls_remote_calls) == 1  # never re-resolved
        assert bench.load_manifest("r1")["hidden_tests"]["add-retry-backoff"]["sha"] == SHA_A

    def test_a_resume_cannot_change_the_sha_or_ref(self, world, suite_file):
        assert cli("bench", "run", "--suite", suite_file(), "--run-id", "r1", "--no-wait").code == 0
        world.dispatched.clear()
        hidden = SUITE["cases"][0]["hidden_tests"]
        for change, message in (
            ({"sha": SHA_B}, "hidden_tests.sha: run r1 dispatched " + SHA_A),
            # A changed ref changes how the case is graded: refused by the case's spec.
            ({"ref": "refs/updraft/hidden/other"}, "must grade it the same way"),
        ):
            case = {**SUITE["cases"][0], "hidden_tests": {**hidden, **change}}
            spec = {**SUITE, "cases": [case, SUITE["cases"][1]]}
            result = cli("bench", "run", "--suite", suite_file(spec), "--run-id", "r1")
            assert result.code == 2
            assert message in result.err
        # The same explicit sha as recorded is fine.
        case = {**SUITE["cases"][0], "hidden_tests": {**hidden, "sha": SHA_A}}
        spec = {**SUITE, "cases": [case, SUITE["cases"][1]]}
        assert (
            cli("bench", "run", "--suite", suite_file(spec), "--run-id", "r1", "--no-wait").code
            == 0
        )
        assert world.dispatched

    def test_ls_remote(self, monkeypatch):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs["env"]["GIT_TERMINAL_PROMPT"]))
            out = f"{SHA_B}\trefs/updraft/hidden/a-b\n{SHA_A}\trefs/updraft/hidden/a\n"
            return types.SimpleNamespace(returncode=0, stdout=out)

        monkeypatch.setattr(bench.subprocess, "run", fake_run)
        assert bench.ls_remote("o/r", "refs/updraft/hidden/a") == SHA_A
        assert calls[0] == (
            ["git", "ls-remote", "--", "https://github.com/o/r", "refs/updraft/hidden/a"],
            "0",
        )
        assert bench.ls_remote("o/r", "refs/updraft/hidden/none") is None
        monkeypatch.setattr(
            bench.subprocess,
            "run",
            lambda argv, **kw: types.SimpleNamespace(returncode=128, stdout=""),
        )
        assert bench.ls_remote("o/r", "refs/updraft/hidden/a") is None

        def timeout(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, 60)

        monkeypatch.setattr(bench.subprocess, "run", timeout)
        assert bench.ls_remote("o/r", "refs/x") is None

        def missing(argv, **kwargs):
            raise FileNotFoundError("git")

        monkeypatch.setattr(bench.subprocess, "run", missing)
        with pytest.raises(AppError, match="need `git`"):
            bench.ls_remote("o/r", "refs/x")

    def test_every_case_and_arm_is_posted_signed(self, world, suite_file):
        result = cli("bench", "run", "--suite", suite_file(), "--run-id", "r1", "--no-wait")
        assert result.code == 0
        assert result.out == "r1\n"
        bodies = sorted(
            (body for body, _ in world.dispatched),
            key=lambda b: (b["benchmark"]["caseId"], b["benchmark"]["arm"]),
        )
        assert len(bodies) == 4
        assert bodies[0] == {
            "repository": "owner/benchmark-repo",
            "issue": 14,
            "workflow": "implement",
            "agent": "claude-opus",
            "actor": "allenheltondev",
            "configVersion": 12,
            "benchmark": {"runId": "r1", "caseId": "add-retry-backoff", "arm": "baseline"},
            "hiddenTests": {
                "ref": "refs/updraft/hidden/add-retry-backoff",
                "paths": ["tests/hidden/"],
                "command": "npm test -- tests/hidden",
                "sha": SHA_A,  # resolved from the ref
            },
            "baseSha": HEAD_SHA,  # the default branch, resolved once (#239)
        }
        assert bodies[2]["baseSha"] == HEAD_SHA
        assert world.base_calls.count("HEAD") == 1
        assert world.ls_remote_calls == [
            ("owner/benchmark-repo", "refs/updraft/hidden/add-retry-backoff")
        ]  # once per run, not once per arm
        assert "hiddenTests" not in bodies[2]  # fix-pagination has none
        for _, headers in world.dispatched:
            authorization = headers["authorization"]
            assert authorization.startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
            assert "/us-east-1/execute-api/aws4_request" in authorization
            assert "x-amz-date" in headers
            assert headers["content-type"] == "application/json"
        assert world.harness == []  # --no-wait reads no report

    def test_the_signature_covers_the_body(self):
        creds = Credentials("AKIDEXAMPLE", "secret")
        one = bench.signed_headers(UPDRAFT, "us-east-1", b'{"a":1}', creds)
        two = bench.signed_headers(UPDRAFT, "us-east-1", b'{"a":2}', creds)
        signature = lambda h: h["Authorization"].rsplit("Signature=", 1)[1]  # noqa: E731
        assert signature(one) != signature(two)

    def test_no_config_version_leaves_it_out(self):
        spec = {key: value for key, value in SUITE.items() if key != "config_version"}
        suite = bench.parse_suite(spec)
        body = bench.dispatch_body(suite, "r", suite.cases[1], "flash")
        assert "configVersion" not in body and "hiddenTests" not in body

    def test_a_generated_run_id_is_printed_first_and_valid(self, world, suite_file):
        result = cli("bench", "run", "--suite", suite_file(), "--no-wait")
        run_id = result.out.strip()
        assert bench.ID.match(run_id)
        assert result.err.startswith(f"| benchmark run {run_id}")
        assert {body["benchmark"]["runId"] for body, _ in world.dispatched} == {run_id}

    def test_a_refused_cell_is_reported_and_the_rest_go_on(self, world, suite_file):
        world.refuse[("fix-pagination", "flash")] = [
            (409, {"status": 409, "disposition": "benchmark_identity_conflict"})
        ]
        world.refuse[("fix-pagination", "baseline")] = [(403, {"disposition": "actor_not_allowed"})]
        world.reports = [
            report("r1", {k: v for k, v in ALL_DONE.items() if k[0] != "fix-pagination"})
        ]
        result = cli("bench", "run", "--suite", suite_file(), "--run-id", "r1")
        assert len(world.dispatched) == 4
        assert "FAILED 409 benchmark_identity_conflict" in result.err
        assert "FAILED 403 actor_not_allowed" in result.err
        assert "dispatched 2 of 4; 2 failed" in result.err
        # The two refused cells are not waited for: the report printed, no timeout.
        assert "timed out" not in result.err
        assert "not dispatched: fix-pagination x flash" in result.err
        assert result.code == 1

    def test_every_cell_refused_does_not_wait(self, world, suite_file):
        for case in ("add-retry-backoff", "fix-pagination"):
            for arm in ("flash", "baseline"):
                world.refuse[(case, arm)] = [(404, {"disposition": "benchmark_unavailable"})]
        result = cli("bench", "run", "--suite", suite_file(), "--run-id", "r1")
        assert result.code == 1
        assert world.harness == []

    def test_throttling_and_outages_are_retried(self, world, suite_file):
        world.refuse[("fix-pagination", "flash")] = [
            (429, {"disposition": "throttled"}),
            (502, {"message": "Internal server error"}),
        ]
        result = cli("bench", "run", "--suite", suite_file(), "--run-id", "r1", "--no-wait")
        assert result.code == 0
        assert len(world.dispatched) == 6

    def test_an_unreachable_updraft_is_a_failed_cell(self, world, suite_file, monkeypatch):
        def handle(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        monkeypatch.setattr(remote, "transport", httpx.MockTransport(handle))
        result = cli("bench", "run", "--suite", suite_file(), "--no-wait", "--json")
        assert result.code == 1
        cells = json.loads(result.out)["dispatch"]
        assert {cell["disposition"] for cell in cells} == {"unreachable"}

    def test_resuming_a_run_is_idempotent(self, world, suite_file):
        path = suite_file()
        assert cli("bench", "run", "--suite", path, "--run-id", "r1", "--no-wait").code == 0
        again = cli("bench", "run", "--suite", path, "--run-id", "r1", "--no-wait", "--json")
        assert again.code == 0
        cells = json.loads(again.out)["dispatch"]
        assert {cell["disposition"] for cell in cells} == {"duplicate"}
        assert "(4 already dispatched)" in again.err

    def test_no_aws_credentials_is_a_clear_error(self, monkeypatch):
        import botocore.session

        monkeypatch.setattr(botocore.session.Session, "get_credentials", lambda self: None)
        with pytest.raises(AppError, match="no AWS credentials"):
            bench.aws_credentials()

    def test_credentials_come_from_the_standard_chain(self, monkeypatch):
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDENV")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
        monkeypatch.delenv("AWS_PROFILE", raising=False)
        assert bench.aws_credentials().access_key == "AKIDENV"


# --------------------------------------------------------------------------- #
# Updraft's API key (#105)
# --------------------------------------------------------------------------- #

KEY = "upd_live_0123456789abcdef"
OTHER = "upd_live_ffffffffffffffff"
KEYED = {**SUITE, "updraft": {"url": "https://updraft.example.com"}}


class TestApiKey:
    def test_the_url_may_be_updrafts_base_and_region_is_optional(self):
        suite = bench.parse_suite(KEYED)
        assert suite.region == "" and suite.api_key is None
        assert bench.updraft_url(suite, "/api/benchmark/jobs") == UPDRAFT
        # A file written before API keys keeps working: the jobs route names the base.
        assert bench.updraft_url(bench.parse_suite(SUITE), "/api/benchmark/catalog") == (
            "https://updraft.example.com/api/benchmark/catalog"
        )

    def test_a_key_in_the_file_is_never_shown(self):
        suite = bench.parse_suite({**SUITE, "updraft": {"url": UPDRAFT, "api_key": KEY}})
        assert suite.api_key == KEY and KEY not in repr(suite)
        with pytest.raises(bench.BenchSuiteError) as caught:
            bench.parse_suite({**SUITE, "updraft": {"url": UPDRAFT, "api_key": "has space"}})
        assert "updraft.api_key" in str(caught.value) and "has space" not in str(caught.value)
        with pytest.raises(bench.BenchSuiteError, match="updraft.api_key"):
            bench.parse_suite({**SUITE, "updraft": {"url": UPDRAFT, "api_key": "ké" * 10}})
        with pytest.raises(bench.BenchSuiteError, match="updraft.region"):
            bench.parse_suite({**SUITE, "updraft": {"url": UPDRAFT, "region": 5}})

    def test_the_environments_key_is_sent_and_no_aws_is_needed(
        self, world, suite_file, monkeypatch
    ):
        def no_aws():
            raise AssertionError("AWS credentials must not be read with a key")

        monkeypatch.setattr(bench, "aws_credentials", no_aws)
        monkeypatch.setenv("NIMBUS_UPDRAFT_API_KEY", KEY)
        # The environment's key goes only to the Updraft it is configured for.
        monkeypatch.setenv("NIMBUS_UPDRAFT_URL", "https://updraft.example.com/")
        # The file's own key loses to the environment's.
        spec = {**KEYED, "updraft": {"url": "https://updraft.example.com", "api_key": OTHER}}
        result = cli("bench", "run", "--suite", suite_file(spec), "--run-id", "r1", "--no-wait")
        assert result.code == 0, result.err
        assert len(world.dispatched) == 4
        for _, headers in world.dispatched:
            assert headers["x-api-key"] == KEY
            assert "authorization" not in headers
            assert headers["content-type"] == "application/json"
        assert world.preflight_reads[0].headers["x-api-key"] == KEY
        assert KEY not in result.err + result.out

    def test_the_files_key_is_used_without_the_environments(self, world, suite_file):
        spec = {**KEYED, "updraft": {"url": "https://updraft.example.com", "api_key": KEY}}
        assert cli("bench", "run", "--suite", suite_file(spec), "--no-wait").code == 0
        assert {headers["x-api-key"] for _, headers in world.dispatched} == {KEY}

    def test_no_key_and_no_region_is_a_clear_error(self, world, suite_file):
        result = cli("bench", "run", "--suite", suite_file(KEYED), "--no-wait")
        assert result.code == 1
        assert "no Updraft API key: set NIMBUS_UPDRAFT_API_KEY" in result.err
        assert world.dispatched == []

    def test_a_scope_refusal_is_said_as_such_and_another_403_is_a_refusal(
        self, world, suite_file, monkeypatch
    ):
        monkeypatch.setenv("NIMBUS_UPDRAFT_API_KEY", KEY)
        monkeypatch.setenv("NIMBUS_UPDRAFT_URL", "https://updraft.example.com")
        world.refuse[("fix-pagination", "flash")] = [(403, {"message": "Forbidden"})]
        world.refuse[("fix-pagination", "baseline")] = [(403, {"disposition": "actor_not_allowed"})]
        world.refuse[("add-retry-backoff", "flash")] = [(401, {"message": "Unauthorized"})]
        result = cli("bench", "run", "--suite", suite_file(KEYED), "--no-wait", "--json")
        assert result.code == 1
        assert "FAILED 403 updraft_scope_missing" in result.err
        assert "lacks the benchmark:dispatch scope" in result.err
        assert "FAILED 403 actor_not_allowed" in result.err
        assert "FAILED 401 updraft_key_rejected" in result.err
        assert KEY not in result.err + result.out

    @pytest.mark.parametrize(
        "trusted",
        [None, "https://updraft.example.com.evil.example", "https://evil.example"],
    )
    def test_the_environments_key_never_goes_to_another_suites_updraft(
        self, world, suite_file, monkeypatch, trusted
    ):
        seen: list[httpx.Request] = []

        def record(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return world.handle(request)

        monkeypatch.setattr(remote, "transport", httpx.MockTransport(record))
        monkeypatch.setenv("NIMBUS_UPDRAFT_API_KEY", KEY)
        if trusted:
            monkeypatch.setenv("NIMBUS_UPDRAFT_URL", trusted)
        # A shared suite file naming some other host: with a key of its own, that is what
        # goes there; without one, nothing keyed is sent (no region: no fallback either).
        elsewhere = {"url": "https://updraft.example.com"}
        result = cli(
            "bench", "run", "--suite", suite_file({**KEYED, "updraft": elsewhere}), "--preflight"
        )
        assert result.code == 1
        assert "NIMBUS_UPDRAFT_API_KEY is not sent" in result.err
        assert not [r for r in seen if "x-api-key" in r.headers]
        assert KEY not in result.err + result.out

        seen.clear()
        own = {"url": "https://updraft.example.com", "api_key": OTHER}
        result = cli("bench", "run", "--suite", suite_file({**KEYED, "updraft": own}), "--no-wait")
        assert result.code == 0, result.err
        keyed = [r.headers["x-api-key"] for r in seen if "x-api-key" in r.headers]
        assert keyed and set(keyed) == {OTHER}

    def test_an_invalid_environment_key_is_never_sent(self, world, suite_file, monkeypatch):
        monkeypatch.setenv("NIMBUS_UPDRAFT_API_KEY", "ké" * 10)
        monkeypatch.setenv("NIMBUS_UPDRAFT_URL", "https://updraft.example.com")
        result = cli("bench", "run", "--suite", suite_file(KEYED), "--no-wait")
        assert result.code == 1
        assert "NIMBUS_UPDRAFT_API_KEY is not a valid key" in result.err
        assert "ké" not in result.err and world.dispatched == []


# --------------------------------------------------------------------------- #
# Trials (#81)
# --------------------------------------------------------------------------- #


def trial_report(run_id: str, done: set[tuple[str, str, int]], trials: int) -> dict[str, Any]:
    """A report whose cells list their trials; one not in ``done`` is pending."""
    document = report(run_id, {})
    for case in document["cases"]:
        for arm, cell in case["results"].items():
            listed = [
                {
                    "trial": n,
                    "outcome": "success" if (case["case_id"], arm, n) in done else "pending",
                }
                for n in range(1, trials + 1)
            ]
            cell["trials"] = listed
            pending = any(t["outcome"] == "pending" for t in listed)
            cell["outcome"] = "pending" if pending else "success"
    cells = [cell for case in document["cases"] for cell in case["results"].values()]
    document["pending"] = sum(
        1 for cell in cells for t in cell["trials"] if t["outcome"] == "pending"
    )
    document["complete"] = document["pending"] == 0
    document["trials"] = trials
    return document


class TestTrials:
    @pytest.mark.parametrize("bad", [0, -1, 11, 1.5, "3", True, None])
    def test_trials_is_an_integer_from_1_to_10(self, bad):
        with pytest.raises(bench.BenchSuiteError, match="trials: expected an integer from 1 to 10"):
            bench.parse_suite({**SUITE, "trials": bad})
        assert bench.parse_suite(SUITE).trials == 1
        assert bench.parse_suite({**SUITE, "trials": 10}).trials == 10

    def test_total_cells_are_capped_before_anything_is_dispatched(self, world, suite_file):
        cases = [{"id": f"c{i}", "issue": i + 1} for i in range(bench.MAX_CASES)]
        arms = {f"a{i}": {"agent": f"agent-{i}"} for i in range(9)}
        spec = {**SUITE, "arms": arms, "cases": cases, "trials": 2}
        with pytest.raises(bench.BenchSuiteError, match="is 9000 jobs; one run holds at most 8000"):
            bench.parse_suite(spec)
        assert bench.parse_suite({**spec, "trials": 1}).trials == 1
        result = cli("bench", "run", "--suite", suite_file(spec), "--no-wait")
        assert result.code == 2 and world.dispatched == []

    def test_a_resume_that_adds_arms_cannot_pass_the_cell_cap(self, world, suite_file):
        suite = bench.parse_suite(
            {
                **SUITE,
                "arms": {f"b{i}": {"agent": f"agent-{i}"} for i in range(8)},
                "cases": [{"id": f"c{i}", "issue": i + 1} for i in range(bench.MAX_CASES)],
                "trials": 2,
            }
        )
        bench.check_run_grid(suite, "r1")  # 8 x 500 x 2 is exactly the cap
        path = bench.manifest_path("r1")
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"arms": ["earlier"], "cases": [], "trials": 2}))
        with pytest.raises(bench.BenchSuiteError, match="would have 9000 jobs"):
            bench.check_run_grid(suite, "r1")

    def test_every_trial_is_dispatched_with_its_number(self, world, suite_file):
        path = suite_file({**SUITE, "trials": 3})
        result = cli("bench", "run", "--suite", path, "--run-id", "r1", "--no-wait", "--json")
        assert result.code == 0
        assert "2 case(s) x 2 arm(s) x 3 trial(s)" in result.err
        assert "dispatched 12 of 12" in result.err
        idents = [body["benchmark"] for body, _ in world.dispatched]
        assert sorted(
            (i["caseId"], i["arm"], i["trial"]) for i in idents if i["caseId"] == "fix-pagination"
        ) == [("fix-pagination", arm, n) for arm in ("baseline", "flash") for n in (1, 2, 3)]
        cells = json.loads(result.out)["dispatch"]
        assert [c["trial"] for c in cells[:3]] == [1, 2, 3]
        assert cells[0]["job_id"] == "job_add-retry-backoff_baseline_t1"
        assert "| add-retry-backoff x baseline #2: launched" in result.err
        assert bench.load_manifest("r1")["trials"] == 3
        # Every trial of a case gets the one resolved hidden-test commit.
        assert len(world.ls_remote_calls) == 1

    def test_one_trial_sends_the_body_it_always_did(self, world, suite_file):
        path = suite_file({**SUITE, "trials": 1})
        result = cli("bench", "run", "--suite", path, "--run-id", "r1", "--no-wait", "--json")
        assert result.code == 0
        assert all("trial" not in body["benchmark"] for body, _ in world.dispatched)
        assert all("trial" not in cell for cell in json.loads(result.out)["dispatch"])
        assert "trial(s)" not in result.err
        assert bench.load_manifest("r1")["trials"] == 1

    def test_a_resume_cannot_change_the_trials(self, world, suite_file):
        path = suite_file({**SUITE, "trials": 2})
        assert cli("bench", "run", "--suite", path, "--run-id", "r1", "--no-wait").code == 0
        world.dispatched.clear()
        for trials in (1, 3):
            changed = suite_file({**SUITE, "trials": trials})
            result = cli("bench", "run", "--suite", changed, "--run-id", "r1", "--no-wait")
            assert result.code == 2
            assert "trials: run r1 dispatched 2 trial(s)" in result.err
        assert world.dispatched == []
        same = suite_file({**SUITE, "trials": 2})
        again = cli("bench", "run", "--suite", same, "--run-id", "r1", "--no-wait")
        assert "(8 already dispatched)" in again.err

    def test_a_run_recorded_before_trials_was_one_trial(self, world, suite_file):
        assert cli("bench", "run", "--suite", suite_file(), "--run-id", "r1", "--no-wait").code == 0
        manifest = bench.load_manifest("r1")
        del manifest["trials"]
        bench.manifest_path("r1").write_text(json.dumps(manifest))
        world.dispatched.clear()
        changed = suite_file({**SUITE, "trials": 2})
        result = cli("bench", "run", "--suite", changed, "--run-id", "r1", "--no-wait")
        assert result.code == 2 and "dispatched 1 trial(s)" in result.err
        assert cli("bench", "run", "--suite", suite_file(), "--run-id", "r1", "--no-wait").code == 0

    def test_the_wait_is_per_trial_and_the_report_is_asked_for_them(self, world, suite_file):
        every = {(c, a, n) for (c, a) in ALL_DONE for n in (1, 2)}
        late = ("fix-pagination", "baseline", 2)
        world.reports = [trial_report("r1", every - {late}, 2), trial_report("r1", every, 2)]
        path = suite_file({**SUITE, "trials": 2})
        result = cli("bench", "run", "--suite", path, "--run-id", "r1")
        assert result.code == 0
        assert "baseline 3/4 done" in result.err and "baseline 4/4 done" in result.err
        assert all(request.url.params["trials"] == "2" for request in world.harness)
        assert "2 trials of each case and arm" in result.err
        world.harness.clear()
        assert cli("bench", "report", "r1").code == 0
        assert world.harness[0].url.params["trials"] == "2"

    def test_a_timeout_names_the_trial_still_pending(self, world, suite_file):
        every = {(c, a, n) for (c, a) in ALL_DONE for n in (1, 2)}
        world.reports = [trial_report("r1", every - {("fix-pagination", "flash", 2)}, 2)]
        path = suite_file({**SUITE, "trials": 2, "timeout_minutes": 2})
        result = cli("bench", "run", "--suite", path, "--run-id", "r1")
        assert result.code == 1
        assert "timed out with 1 job(s) still pending" in result.err
        assert "|   fix-pagination x flash #2 job_fix-pagination_flash_t2" in result.err

    def test_one_trial_asks_for_the_report_as_before(self, world, suite_file):
        world.reports = [report("r1", ALL_DONE)]
        assert cli("bench", "run", "--suite", suite_file(), "--run-id", "r1").code == 0
        assert all("trials" not in request.url.params for request in world.harness)

    def test_pairs_render_their_ties_and_difference(self):
        document = report("r1", ALL_DONE)
        document["trials"] = 3
        document["pairs"][0].update(
            ties=2,
            pending_cases=3,
            pass_rate_difference={"mean": -0.125, "interval": [-0.4, 0.1], "cases": 8},
        )
        lines = render.benchmark_report_lines(document)
        assert lines[1] == "| 3 trials of each case and arm; DONE and the rates count trials"
        assert any(", tied 2, waiting 3;" in line for line in lines)
        assert any("mean pass-rate difference -12 pts (-40 to +10)" in line for line in lines)
        document["pairs"][0]["pass_rate_difference"]["interval"] = None
        assert any(
            line.endswith("mean pass-rate difference -12 pts")
            for line in render.benchmark_report_lines(document)
        )


# --------------------------------------------------------------------------- #
# Tags and the report's added tables (#81)
# --------------------------------------------------------------------------- #

TAGGED = {
    **SUITE,
    "cases": [
        {**SUITE["cases"][0], "tags": ["domain-payments", "long-context"]},
        {**SUITE["cases"][1], "tags": ["domain-payments"]},
    ],
}


class TestTags:
    @pytest.mark.parametrize(
        "bad", ["payments", ["has space"], ["a", "a"], [1], [f"t{i}" for i in range(17)], [{}]]
    )
    def test_tags_are_a_short_list_of_distinct_ids(self, bad):
        spec = {**SUITE, "cases": [{**SUITE["cases"][1], "tags": bad}]}
        with pytest.raises(bench.BenchSuiteError, match=r"cases\[0\].tags: expected a list"):
            bench.parse_suite(spec)
        assert bench.parse_suite(TAGGED).cases[0]["tags"] == ["domain-payments", "long-context"]
        assert "tags" not in bench.parse_suite(SUITE).cases[0]

    def test_tags_are_recorded_but_never_sent_and_do_not_lock_a_resume(self, world, suite_file):
        path = suite_file(TAGGED)
        assert cli("bench", "run", "--suite", path, "--run-id", "r1", "--no-wait").code == 0
        assert all("tags" not in json.dumps(body) for body, _ in world.dispatched)
        assert bench.load_manifest("r1")["case_tags"] == {
            "add-retry-backoff": ["domain-payments", "long-context"],
            "fix-pagination": ["domain-payments"],
        }
        # Tags do not grade a case: a resume may change them, and the latest file wins.
        assert cli("bench", "run", "--suite", suite_file(), "--run-id", "r1", "--no-wait").code == 0
        assert bench.load_manifest("r1")["case_tags"] == {
            "add-retry-backoff": [],
            "fix-pagination": [],
        }

    def test_the_report_gets_a_per_tag_table_from_its_case_results(self, world, suite_file):
        document = report("r1", ALL_DONE)
        document["cases"][0]["results"]["flash"]["hidden_tests"] = {"status": "passed"}
        document["cases"][0]["results"]["baseline"]["hidden_tests"] = {"status": "error"}
        world.reports = [document]
        result = cli("bench", "run", "--suite", suite_file(TAGGED), "--run-id", "r1")
        assert result.code == 0
        tags = json.loads(result.out)["tags"]
        assert list(tags) == ["domain-payments", "long-context"]
        payments = tags["domain-payments"]
        assert payments["cases"] == 2
        flash = payments["arms"]["flash"]
        assert (flash["success_rate"]["successes"], flash["success_rate"]["trials"]) == (1, 2)
        assert flash["success_rate"]["interval"][0] < 0.5 < flash["success_rate"]["interval"][1]
        assert flash["hidden_test_pass_rate"]["trials"] == 1
        # `error` is the harness's failure: not counted, as in the report.
        assert payments["arms"]["baseline"]["hidden_test_pass_rate"] is None
        assert tags["long-context"]["arms"]["baseline"]["success_rate"]["rate"] == 1.0
        lines = result.err.splitlines()
        header = next(i for i, line in enumerate(lines) if line.startswith("| TAG"))
        assert lines[header].split() == ["|", "TAG", "ARM", "CASES", "SUCCESS", "HIDDEN", "TESTS"]
        assert lines[header + 1].split()[:5] == ["|", "domain-payments", "flash", "2", "1/2"]
        # `bench report` reads the same tags from the manifest.
        later = cli("bench", "report", "r1", "--json")
        assert json.loads(later.out)["tags"]["domain-payments"]["cases"] == 2

    def test_tags_count_every_trial_and_no_tags_adds_nothing(self):
        document = trial_report("r1", {("add-retry-backoff", "flash", 1)}, 2)
        cell = document["cases"][0]["results"]["flash"]
        cell["trials"][1]["outcome"] = "failure"
        tags = bench.tag_summary(document, {"add-retry-backoff": ["x"], "unknown-case": ["y"]})
        assert list(tags) == ["x"]
        rate = tags["x"]["arms"]["flash"]["success_rate"]
        assert (rate["successes"], rate["trials"]) == (1, 2)
        assert tags["x"]["arms"]["baseline"]["success_rate"] is None
        assert bench.tag_summary(document, None) == {}
        assert bench.tag_summary(document, {"add-retry-backoff": []}) == {}

    def test_tags_count_hidden_tests_of_a_judge_failed_trial_with_no_arm_outcome(self):
        """As the server's arm and pair rates do: observed hidden tests count, success does not."""
        document = trial_report("r1", {("add-retry-backoff", "flash", 1)}, 2)
        trials = document["cases"][0]["results"]["flash"]["trials"]
        trials[0].update(
            outcome="excluded",
            excluded_reason="judge_failed",
            judge_failed=True,
            hidden_tests={"status": "passed"},
        )
        trials[1].update(
            outcome="excluded",
            excluded_reason="not_attributable",
            judge_failed=False,
            hidden_tests={"status": "failed"},
        )
        flash = bench.tag_summary(document, {"add-retry-backoff": ["x"]})["x"]["arms"]["flash"]
        # Neither trial has an arm outcome; only the judge-failed one's hidden tests were observed.
        assert flash["success_rate"] is None
        hidden = flash["hidden_test_pass_rate"]
        assert (hidden["successes"], hidden["trials"]) == (1, 1)

    def test_a_run_without_tags_reports_as_before(self, world, suite_file):
        world.reports = [report("r1", ALL_DONE)]
        result = cli("bench", "run", "--suite", suite_file(), "--run-id", "r1")
        assert "tags" not in json.loads(result.out) and "| TAG" not in result.err

    def test_what_ran_each_arm_families_and_input_size_are_rendered(self):
        document = report("r1", ALL_DONE)
        usage = {
            "tool_error_rate": {"rate": 0.025, "tool_errors": 3, "tool_calls": 120, "jobs": 2},
            "mean_input_tokens": 61234.5,
            "mean_output_tokens": 2100,
            "mean_cached_input_tokens": None,
            "mean_cost_usd": 0.31,
            "duration_ms_p50": 61000,
            "duration_ms_p90": 125000,
        }
        rate = document["summary"]["flash"]["success_rate"]
        document["summary"]["flash"] |= {
            "model": "mistral-medium-2508",
            "model_family": "mistral",
            "adapter": "vibe",
            "effort": None,
            **usage,
            "input_size": {
                "buckets": [
                    {"bucket": "<50k", "jobs": 0, "success_rate": None},
                    {
                        "bucket": "50-200k",
                        "jobs": 2,
                        "success_rate": rate,
                        "hidden_test_pass_rate": None,
                    },
                ],
                "unreported": 0,
            },
        }
        document["families"] = {
            "mistral": {"arms": ["flash"], "success_rate": rate, **usage},
        }
        lines = render.benchmark_report_lines(document)
        header = next(line for line in lines if line.startswith("| ARM") and "MODEL" in line)
        assert header.split()[1:8] == [
            "ARM",
            "MODEL",
            "FAMILY",
            "ADAPTER",
            "EFFORT",
            "TOOL",
            "ERRORS",
        ]
        row = next(line for line in lines if "mistral-medium-2508" in line)
        assert "vibe" in row and "3/120 2.5%" in row and "61,234/2,100/-" in row
        assert "~$0.3100" in row and row.rstrip().endswith("61.0s  125.0s")
        # The arm an older server did not describe gets no row here.
        assert sum("claude" in line for line in lines) == 0
        family = next(line for line in lines if line.startswith("| mistral "))
        assert "flash" in family and "1/2 50%" in family
        size = next(line for line in lines if "50-200k" in line)
        assert size.split()[:4] == ["|", "flash", "50-200k", "2"]
        assert not any("<50k" in line for line in lines)

    def test_difficulty_tiers_and_where_each_would_route_are_rendered(self):
        document = report("r1", ALL_DONE)
        rate = document["summary"]["flash"]["success_rate"]
        document["tiers"] = {
            "routine": {
                "cases": 22,
                "arms": {"flash": {"success_rate": rate, "cost_per_success": 0.12}},
                "recommendation": {
                    "arm": "flash",
                    "best": "baseline",
                    "candidates": ["baseline", "flash"],
                    "basis": "cheapest_noninferior",
                    "margin": 0.05,
                    "model": "mistral-5-0-flash",
                },
            },
            "complex": {
                "cases": 4,
                "arms": {"flash": {"success_rate": rate}},
                "recommendation": {
                    "arm": None,
                    "best": "baseline",
                    "candidates": [],
                    "basis": "descriptive_only",
                    "margin": 0.05,
                    "issues": ["Trials are still pending in this tier."],
                },
            },
        }
        lines = render.benchmark_report_lines(document)
        row = next(line for line in lines if line.startswith("| routine "))
        assert row.split()[1:4] == ["routine", "flash", "22"]
        assert "$0.12" in row
        assert (
            "| route routine to flash (mistral-5-0-flash): cheapest of baseline, flash, "
            "each within 5% of baseline"
        ) in lines
        assert (
            "| route complex to -: none; descriptive only (Trials are still pending in this tier.)"
        ) in lines

    def test_a_report_without_tiers_renders_no_tier_table(self):
        lines = render.benchmark_report_lines(report("r1", ALL_DONE))
        assert not any("TIER" in line or "route " in line for line in lines)


# --------------------------------------------------------------------------- #
# The judge (#81)
# --------------------------------------------------------------------------- #

JUDGED = {**SUITE, "judge": {"agent": "gpt-judge"}}


def judged_report(run_id: str, judged: int) -> dict[str, Any]:
    document = report(run_id, ALL_DONE)
    for entry in document["summary"].values():
        entry["model_family"] = "mistral"
        entry["judge"] = {"models": ["gpt-5"] if judged else [], "judged": judged, "decided": 2}
    return document


class TestJudge:
    @pytest.mark.parametrize(
        ("bad", "message"),
        [
            ("gpt-judge", "judge: expected { agent: ... }"),
            ({}, "judge.agent: expected an Updraft agent id"),
            ({"agent": "has space"}, "judge.agent: expected an Updraft agent id"),
            ({"agent": "gpt-judge", "model": "x"}, "judge: unknown key 'model'"),
            ({"agent": "claude-opus"}, "'claude-opus' is the agent of arm 'baseline'"),
        ],
    )
    def test_the_judge_is_one_agent_that_is_no_arms_own(self, bad, message):
        with pytest.raises(bench.BenchSuiteError) as refused:
            bench.parse_suite({**SUITE, "judge": bad})
        assert message in str(refused.value)
        assert bench.parse_suite(JUDGED).judge == "gpt-judge"
        assert bench.parse_suite(SUITE).judge is None
        assert bench.parse_suite({**SUITE, "judge": None}).judge is None

    def test_the_judge_is_sent_on_every_dispatch_and_recorded(self, world, suite_file):
        path = suite_file({**JUDGED, "trials": 2})
        assert cli("bench", "run", "--suite", path, "--run-id", "r1", "--no-wait").code == 0
        assert len(world.dispatched) == 8
        assert all(body["judge"] == {"agent": "gpt-judge"} for body, _ in world.dispatched)
        assert bench.load_manifest("r1")["judge"] == {"agent": "gpt-judge"}

    def test_no_judge_sends_the_body_it_always_did(self, world, suite_file):
        assert cli("bench", "run", "--suite", suite_file(), "--run-id", "r1", "--no-wait").code == 0
        assert all("judge" not in body for body, _ in world.dispatched)
        assert bench.load_manifest("r1")["judge"] is None

    def test_a_resume_cannot_change_add_or_drop_the_judge(self, world, suite_file):
        assert (
            cli("bench", "run", "--suite", suite_file(JUDGED), "--run-id", "r1", "--no-wait").code
            == 0
        )
        assert cli("bench", "run", "--suite", suite_file(), "--run-id", "r2", "--no-wait").code == 0
        # A run recorded before judges existed had none.
        manifest = bench.load_manifest("r2")
        del manifest["judge"]
        bench.manifest_path("r2").write_text(json.dumps(manifest))
        world.dispatched.clear()
        other = {**SUITE, "judge": {"agent": "other-judge"}}
        for run_id, spec, message in (
            ("r1", other, "judge: run r1 dispatched judge agent 'gpt-judge'"),
            ("r1", SUITE, "judge: run r1 dispatched judge agent 'gpt-judge'"),
            ("r2", JUDGED, "judge: run r2 dispatched no judge"),
        ):
            result = cli("bench", "run", "--suite", suite_file(spec), "--run-id", run_id)
            assert result.code == 2
            assert message in result.err and "a resumed run cannot change it" in result.err
        assert world.dispatched == []
        same = cli("bench", "run", "--suite", suite_file(JUDGED), "--run-id", "r1", "--no-wait")
        assert same.code == 0 and "(4 already dispatched)" in same.err

    def test_a_named_judge_that_reviewed_nothing_is_warned_about(self, world, suite_file):
        world.reports = [judged_report("r1", 0)]
        result = cli("bench", "run", "--suite", suite_file(JUDGED), "--run-id", "r1")
        assert result.code == 0
        warning = "this run named a judge (gpt-judge) but no decided job carries a judge review"
        assert warning in result.err
        assert any(warning in w for w in json.loads(result.out)["warnings"])
        later = cli("bench", "report", "r1", "--json")
        assert any(warning in w for w in json.loads(later.out)["warnings"])

    def test_no_such_warning_when_judged_without_a_judge_or_from_an_older_stack(self):
        judge = {"agent": "gpt-judge"}
        assert bench.unjudged_warning(judged_report("r1", 2), judge) is None
        assert bench.unjudged_warning(judged_report("r1", 0), None) is None
        assert bench.unjudged_warning(report("r1", ALL_DONE), judge) is None  # no `judge` at all
        nothing_decided = judged_report("r1", 0)
        for entry in nothing_decided["summary"].values():
            entry["judge"]["decided"] = 0
        assert bench.unjudged_warning(nothing_decided, judge) is None

    def test_the_judge_is_rendered_beside_what_ran_each_arm(self):
        lines = render.benchmark_report_lines(judged_report("r1", 2))
        header = next(line for line in lines if "JUDGED BY" in line)
        assert header.split()[:7] == ["|", "ARM", "MODEL", "FAMILY", "ADAPTER", "EFFORT", "JUDGED"]
        assert any("gpt-5 2/2" in line for line in lines)
        assert not any(
            "JUDGED BY" in line for line in render.benchmark_report_lines(judged_report("r1", 0))
        )


# --------------------------------------------------------------------------- #
# Waiting and the report
# --------------------------------------------------------------------------- #


class TestWait:
    def test_polls_until_nothing_is_pending_then_prints_the_report(self, world, suite_file):
        partial = dict(list(ALL_DONE.items())[:2])
        world.reports = [404, report("r1", partial), report("r1", ALL_DONE)]
        result = cli("bench", "run", "--suite", suite_file(), "--run-id", "r1", "--stack", "prod")
        assert result.code == 0, result.err
        paths = [r.url.path for r in world.harness]
        assert paths == ["/api/v1/agent-jobs/benchmarks/r1"] * 3
        params = world.harness[0].url.params
        assert params["stack"] == "prod"
        # Every dispatched arm and case is named, so unfinished cells show as pending.
        assert params.get_list("arm") == ["baseline", "flash"]
        assert params.get_list("case") == ["add-retry-backoff", "fix-pagination"]
        # A hand-picked run id: the window starts at its first dispatch, as recorded.
        assert params["since"] == bench.load_manifest("r1")["since"]
        # Arms in the file's order (safe_dump sorted them), done/pending per arm.
        assert "| waiting (1m): baseline 0/2 done, flash 0/2 done" in result.err
        assert "baseline 1/2 done, flash 1/2 done" in result.err
        assert "| benchmark r1" in result.err
        assert "HIDDEN TESTS" in result.err
        assert "flash vs baseline on hidden_test_pass_rate" in result.err
        assert "2/2 100% (34%-100%)" in result.err
        assert "warning: 2 paired cases" in result.err
        assert json.loads(result.out)["run_id"] == "r1"

    def test_a_generated_run_id_bounds_the_window(self, world, suite_file):
        world.reports = [report("r", ALL_DONE)]
        result = cli("bench", "run", "--suite", suite_file())
        assert result.code == 0
        since = datetime.fromisoformat(world.harness[0].url.params["since"])
        assert timedelta(0) < datetime.now(UTC) - since < timedelta(minutes=15)

    def test_run_since(self):
        now = datetime(2026, 12, 17, 12, tzinfo=UTC)
        assert bench.run_since("bench-20261217T110000Z-abc123", now) == (
            "2026-12-17T10:50:00+00:00"
        )
        assert bench.run_since("my-run", now) is None
        assert bench.run_since("bench-20240101T000000Z-abc123", now) is None  # past 366 days
        assert bench.run_since("bench-20271217T110000Z-abc123", now) is None  # the future

    def test_the_reports_complete_flag_ends_the_wait(self, world, suite_file):
        document = report("r1", dict(list(ALL_DONE.items())[:3]))
        document["complete"] = True
        world.reports = [document]
        result = cli("bench", "run", "--suite", suite_file(), "--run-id", "r1")
        assert result.code == 0
        assert len(world.harness) == 1

    def test_json_prints_the_report_document(self, world, suite_file):
        world.reports = [report("r1", ALL_DONE)]
        result = cli("bench", "run", "--suite", suite_file(), "--run-id", "r1", "--json")
        assert result.code == 0
        document = json.loads(result.out)
        assert document["type"] == "benchmark_report"
        assert document["pairs"][0]["a"] == "flash"

    def test_a_timeout_exits_non_zero_and_names_what_is_pending(self, world, suite_file):
        world.reports = [report("r1", dict(list(ALL_DONE.items())[:3]))]
        result = cli(
            "bench", "run", "--suite", suite_file(), "--run-id", "r1", "--timeout-minutes", "5"
        )
        assert result.code == 1
        assert "timed out with 1 job(s) still pending" in result.err
        assert "fix-pagination x baseline job_fix-pagination_baseline" in result.err
        assert "--run-id r1" in result.err  # how to resume
        assert "| benchmark r1" in result.err  # what finished is still shown

    def test_a_run_never_reported_times_out_without_a_report(self, world, suite_file):
        world.reports = [404]
        result = cli(
            "bench",
            "run",
            "--suite",
            suite_file(),
            "--run-id",
            "r1",
            "--timeout-minutes",
            "3",
            "--json",
        )
        assert result.code == 1
        assert "4 job(s) still pending" in result.err
        assert json.loads(result.out)["run_id"] == "r1"


class TestReportAndRuns:
    def test_report_on_the_stack(self, world):
        world.reports = [report("r9", ALL_DONE)]
        result = cli("bench", "report", "r9")
        assert result.code == 0
        assert f"| on {STACK}" in result.err
        # Not dispatched from here: what finished, never called complete.
        assert "no dispatch record for this run" in result.err
        assert json.loads(result.out)["observation_only"] is True
        assert json.loads(result.out)["complete"] is False
        assert "arm" not in world.harness[0].url.params
        assert "| benchmark r9" in result.err
        assert json.loads(result.out)["basis"] == "paired"
        assert cli("bench", "report", "r9", "--json").out.startswith('{"type": "benchmark_report"')
        cli("bench", "report", "bench-20261217T110000Z-abc123")
        assert world.harness[-1].url.params["since"] == "2026-12-17T10:50:00+00:00"
        cli("bench", "report", "r9", "--since", "2026-12-01T00:00:00Z", "--stack", "prod")
        assert world.harness[-1].url.params["since"] == "2026-12-01T00:00:00Z"
        assert world.harness[-1].url.params["stack"] == "prod"

    def test_no_wait_then_report_uses_the_recorded_grid(self, world, suite_file):
        dispatched = cli("bench", "run", "--suite", suite_file(), "--no-wait", "--stack", "prod")
        run_id = dispatched.out.strip()
        manifest = json.loads(bench.manifest_path(run_id).read_text(encoding="utf-8"))
        assert manifest["arms"] == ["baseline", "flash"]
        assert manifest["cases"] == ["add-retry-backoff", "fix-pagination"]
        # One cell has finished: the other arm is still shown, pending, and nothing is complete.
        world.reports = [report(run_id, {("add-retry-backoff", "flash"): "success"})]
        result = cli("bench", "report", run_id, "--json")
        assert result.code == 0
        params = world.harness[-1].url.params
        assert params.get_list("arm") == ["baseline", "flash"]
        assert params.get_list("case") == ["add-retry-backoff", "fix-pagination"]
        assert params["stack"] == "prod"
        assert params["since"] == manifest["since"]
        document = json.loads(result.out)
        assert document["observation_only"] is False
        assert document["complete"] is False and document["pending"] == 3
        assert document["summary"]["baseline"]["pending"] == 2
        assert "no dispatch record" not in result.err

    def test_a_resumed_run_widens_the_recorded_grid(self, world, suite_file, tmp_path):
        path = suite_file()
        assert cli("bench", "run", "--suite", path, "--run-id", "r1", "--no-wait").code == 0
        first = json.loads(bench.manifest_path("r1").read_text(encoding="utf-8"))
        more = {**SUITE, "arms": {**SUITE["arms"], "nano": {"agent": "vibe-m5-nano"}}}
        assert (
            cli("bench", "run", "--suite", suite_file(more), "--run-id", "r1", "--no-wait").code
            == 0
        )
        second = json.loads(bench.manifest_path("r1").read_text(encoding="utf-8"))
        assert second["arms"] == ["baseline", "flash", "nano"]
        assert second["since"] == first["since"]  # the earliest dispatch bounds the window
        world.reports = [report("r1", ALL_DONE)]
        cli("bench", "run", "--suite", path, "--run-id", "r1")
        assert world.harness[-1].url.params.get_list("arm") == ["baseline", "flash", "nano"]

    def test_a_resume_that_would_pass_the_report_limit_dispatches_nothing(self, world, suite_file):
        first = {f"a{i}": {"agent": "vibe-m5-flash"} for i in range(bench.MAX_ARMS)}
        path = suite_file({**SUITE, "arms": first})
        assert cli("bench", "run", "--suite", path, "--run-id", "r1", "--no-wait").code == 0
        sent = len(world.dispatched)
        more = {**SUITE, "arms": {"extra": {"agent": "vibe-m5-nano"}}}
        result = cli("bench", "run", "--suite", suite_file(more), "--run-id", "r1", "--no-wait")
        assert result.code == 2
        assert f"would have {bench.MAX_ARMS + 1} arms" in result.err
        assert len(world.dispatched) == sent
        recorded = json.loads(bench.manifest_path("r1").read_text(encoding="utf-8"))
        assert "extra" not in recorded["arms"]

    @pytest.mark.parametrize(
        "change",
        [
            pytest.param(lambda c: c[0]["hidden_tests"].update(command="npm test"), id="command"),
            pytest.param(lambda c: c[0]["hidden_tests"].update(paths=["other/"]), id="paths"),
            pytest.param(lambda c: c[0].pop("hidden_tests"), id="grader-dropped"),
            pytest.param(
                lambda c: c[1].update(
                    hidden_tests={"ref": "refs/updraft/hidden/x", "paths": ["t/"], "command": "t"}
                ),
                id="grader-added",
            ),
            pytest.param(lambda c: c[1].update(issue=99), id="issue"),
        ],
    )
    def test_a_resume_must_grade_every_case_the_same_way(self, world, suite_file, change):
        """A new arm on a resumed run is paired with the old ones: same tests, same issue."""
        assert cli("bench", "run", "--suite", suite_file(), "--run-id", "r1", "--no-wait").code == 0
        sent = len(world.dispatched)
        changed = json.loads(json.dumps(SUITE))
        changed["arms"]["nano"] = {"agent": "vibe-m5-nano"}
        change(changed["cases"])
        result = cli("bench", "run", "--suite", suite_file(changed), "--run-id", "r1", "--no-wait")
        assert result.code == 2
        assert "must grade it the same way" in result.err
        assert len(world.dispatched) == sent
        recorded = json.loads(bench.manifest_path("r1").read_text(encoding="utf-8"))
        assert "nano" not in recorded["arms"]

    def test_a_resume_cannot_change_the_repository_or_workflow(self, world, suite_file):
        assert cli("bench", "run", "--suite", suite_file(), "--run-id", "r1", "--no-wait").code == 0
        sent = len(world.dispatched)
        for key, value in (("repository", "owner/other"), ("workflow", "other")):
            result = cli(
                "bench",
                "run",
                "--suite",
                suite_file({**SUITE, key: value}),
                "--run-id",
                "r1",
                "--no-wait",
            )
            assert result.code == 2
            assert f"{key}: run r1 dispatched" in result.err
        assert len(world.dispatched) == sent

    def test_a_resume_cannot_change_an_arms_agent_even_on_new_cases(self, world, suite_file):
        """'baseline' was agent A on case 1; a new case 2 must not run 'baseline' as agent B."""
        first = {**SUITE, "cases": [SUITE["cases"][1]]}
        assert (
            cli("bench", "run", "--suite", suite_file(first), "--run-id", "r1", "--no-wait").code
            == 0
        )
        sent = len(world.dispatched)
        swapped = {
            **SUITE,
            "arms": {**SUITE["arms"], "baseline": {"agent": "codex-gpt"}},
            "cases": [SUITE["cases"][1], {"id": "new-case", "issue": 21}],
        }
        result = cli("bench", "run", "--suite", suite_file(swapped), "--run-id", "r1", "--no-wait")
        assert result.code == 2
        assert "arms.baseline.agent: run r1 dispatched this arm as 'claude-opus'" in result.err
        assert len(world.dispatched) == sent
        recorded = json.loads(bench.manifest_path("r1").read_text(encoding="utf-8"))
        assert recorded["arm_agents"]["baseline"] == "claude-opus"
        assert "new-case" not in recorded["cases"]

    @pytest.mark.parametrize("version", [13, None], ids=["changed", "dropped"])
    def test_a_resume_cannot_change_the_config_version(self, world, suite_file, version):
        assert cli("bench", "run", "--suite", suite_file(), "--run-id", "r1", "--no-wait").code == 0
        sent = len(world.dispatched)
        changed = {k: v for k, v in SUITE.items() if k != "config_version"}
        if version is not None:
            changed["config_version"] = version
        result = cli("bench", "run", "--suite", suite_file(changed), "--run-id", "r1", "--no-wait")
        assert result.code == 2
        assert "config_version: run r1 dispatched 12" in result.err
        assert len(world.dispatched) == sent

    def test_a_resume_with_the_same_grading_and_a_new_arm_is_allowed(self, world, suite_file):
        assert cli("bench", "run", "--suite", suite_file(), "--run-id", "r1", "--no-wait").code == 0
        more = {**SUITE, "arms": {**SUITE["arms"], "nano": {"agent": "vibe-m5-nano"}}}
        result = cli("bench", "run", "--suite", suite_file(more), "--run-id", "r1", "--no-wait")
        assert result.code == 0

    def test_an_unreadable_manifest_is_no_manifest(self, world):
        bench.manifest_path("r1").parent.mkdir(parents=True)
        bench.manifest_path("r1").write_text("{not json", encoding="utf-8")
        assert bench.load_manifest("r1") is None
        bench.manifest_path("r1").write_text('{"arms": "x"}', encoding="utf-8")
        assert bench.load_manifest("r1") is None
        bench.manifest_path("r1").write_text('{"arms": [], "cases": 1}', encoding="utf-8")
        assert bench.load_manifest("r1") is None

    def test_report_for_an_unknown_run(self, world):
        world.reports = [404]
        result = cli("bench", "report", "nope")
        assert result.code == 1
        assert "no benchmark run 'nope'" in result.err

    def test_runs_lists_recent_runs(self, world):
        world.runs_page = {
            "items": [
                {
                    "run_id": "r1",
                    "arms": ["flash", "baseline"],
                    "case_count": 2,
                    "first_finished_at": "2026-12-17T10:00:00+00:00",
                    "last_finished_at": "2026-12-17T11:00:00.123+00:00",
                }
            ]
        }
        result = cli("bench", "runs", "--since", "2026-12-01T00:00:00Z")
        assert result.code == 0
        assert result.out.splitlines()[0].split() == ["RUN", "ARMS", "CASES", "FIRST", "LAST"]
        assert result.out.splitlines()[1].split()[:3] == ["r1", "flash,baseline", "2"]
        assert "2026-12-17T11:00:00+00:00" in result.out
        assert world.harness[0].url.params["since"] == "2026-12-01T00:00:00Z"
        assert json.loads(cli("bench", "runs", "--json").out)["items"][0]["run_id"] == "r1"

    def test_no_runs(self, world):
        result = cli("bench", "runs")
        assert result.code == 0 and result.out == ""
        assert "no benchmark runs" in result.err

    def test_local_reads_this_machines_api_in_process(self, world, monkeypatch):
        app = FastAPI()

        @app.get("/api/v1/agent-jobs/benchmarks/{run_id}")
        def one(run_id: str) -> dict[str, Any]:
            return report(run_id, ALL_DONE)

        monkeypatch.setattr(bench, "_local_app", lambda: app)
        result = cli("bench", "report", "r5", "--local")
        assert result.code == 0
        assert "| on " not in result.err
        assert json.loads(result.out)["run_id"] == "r5"
        assert world.harness == []


class TestRender:
    def test_partial_cost_coverage_and_pair_costs(self):
        document = report("r1", ALL_DONE)
        document["summary"]["flash"]["cost_per_success"] = None
        document["summary"]["flash"]["cost_coverage"] = {"costed": 1, "decided": 10}
        document["pairs"][0]["cost_per_success"] = {"a": 0.5, "b": 1.25, "cases": 3}
        lines = render.benchmark_report_lines(document)
        assert "- (1/10 costed)" in lines[2]
        assert "~$0.2400" in lines[3]
        assert any(
            "cost/success on 3 common costed case(s): flash ~$0.5000, baseline ~$1.25" in line
            for line in lines
        )
        document["summary"]["flash"].pop("cost_coverage")
        document["pairs"][0]["cost_per_success"] = None
        lines = render.benchmark_report_lines(document)
        assert "cost/success on" not in "\n".join(lines)

    def test_rates_in_every_shape(self):
        assert bench_rate(0.5) == "50%"
        assert bench_rate(None) == "-"
        assert bench_rate({"rate": 0.5, "low": 0.1, "high": 0.9}) == "50% (10%-90%)"
        assert bench_rate({"value": 0.5, "interval": [0.1, 0.9]}) == "50% (10%-90%)"
        assert bench_rate({"estimate": 0.25}) == "25%"
        assert bench_rate({"successes": 1}) == "-"
        rate = {"rate": 0.75, "interval": [0.3, 0.95], "successes": 3, "trials": 4}
        assert bench_rate(rate) == "3/4 75% (30%-95%)"

    def test_no_hidden_tests_no_column(self):
        document = report("r1", ALL_DONE)
        for entry in document["summary"].values():
            entry["hidden_test_pass_rate"] = None
            entry["mean_rounds"] = None
            entry["cost_per_success"] = None
            entry["median_duration_ms"] = None
        document["warnings"] = [{"message": "structured warning"}]
        document["pairs"][0]["distinguishable"] = True
        del document["pairs"][0]["metric"]
        lines = render.benchmark_report_lines(document)
        assert "HIDDEN TESTS" not in lines[1]
        assert any("(distinguishable)" in line for line in lines)
        assert lines[-1] == "| warning: structured warning"
        assert any("flash vs baseline: flash only" in line for line in lines)
        document["warnings"], document["truncated"] = [], True
        assert "more jobs than one report reads" in render.benchmark_report_lines(document)[-1]


def bench_rate(value: Any) -> str:
    return render._bench_rate(value)


class TestBases:
    """Every case's arms and trials start from one commit (#94, software-factory-cli #239)."""

    def test_a_named_base_is_resolved_once_and_a_sha_is_sent_as_written(
        self, world, suite_file, monkeypatch
    ):
        world.bases["release"] = SHA_B
        spec = copy.deepcopy(SUITE)
        spec["cases"][0]["base"] = "release"
        spec["cases"][1]["base"] = "c" * 40
        assert (
            cli("bench", "run", "--suite", suite_file(spec), "--run-id", "b1", "--no-wait").code
            == 0
        )
        sent = {b["benchmark"]["caseId"]: b["baseSha"] for b, _ in world.dispatched}
        assert sent == {spec["cases"][0]["id"]: SHA_B, spec["cases"][1]["id"]: "c" * 40}
        assert world.base_calls.count("release") == 1
        assert bench.load_manifest("b1")["bases"] == sent

    def test_a_resume_keeps_the_recorded_base_after_the_branch_moved(self, world, suite_file):
        assert cli("bench", "run", "--suite", suite_file(), "--run-id", "b2", "--no-wait").code == 0
        world.bases["HEAD"] = "f" * 40  # the default branch moved
        world.dispatched.clear()
        assert cli("bench", "run", "--suite", suite_file(), "--run-id", "b2", "--no-wait").code == 0
        assert {b["baseSha"] for b, _ in world.dispatched} == {HEAD_SHA}

    def test_a_resume_cannot_start_a_case_from_another_commit(self, world, suite_file):
        assert cli("bench", "run", "--suite", suite_file(), "--run-id", "b3", "--no-wait").code == 0
        spec = copy.deepcopy(SUITE)
        spec["cases"][0]["base"] = "c" * 40
        result = cli("bench", "run", "--suite", suite_file(spec), "--run-id", "b3", "--no-wait")
        assert result.code == 2
        assert "a resumed run cannot change it" in result.err

    def test_a_base_that_resolves_to_nothing_dispatches_nothing(self, world, suite_file):
        spec = copy.deepcopy(SUITE)
        spec["cases"][0]["base"] = "gone"
        result = cli("bench", "run", "--suite", suite_file(spec), "--run-id", "b4", "--no-wait")
        assert result.code == 2
        assert "'gone' does not resolve to a commit" in result.err
        assert world.dispatched == []

    def test_a_case_without_hidden_tests_may_name_a_base_but_not_a_reference(self):
        spec = copy.deepcopy(SUITE)
        plain = next(c for c in spec["cases"] if "hidden_tests" not in c)
        plain["base"] = "main"
        suite = bench.parse_suite(spec)
        assert next(c for c in suite.cases if c["id"] == plain["id"])["base"] == "main"
        plain["reference"] = "fix"
        with pytest.raises(bench.BenchSuiteError, match="only a case with hidden_tests"):
            bench.parse_suite(spec)


def test_the_report_says_where_each_case_started():
    def case(case_id, planned, observed, status):
        return {
            "case_id": case_id,
            "base": {"planned": planned, "observed": observed, "status": status},
        }

    assert render._bench_base_lines({"cases": []}) == []
    clean = {"cases": [case("a", SHA_A, [SHA_A], "pinned"), case("b", SHA_A, [], "pinned")]}
    assert render._bench_base_lines(clean) == [
        f"start: every case started from its pinned base ({SHA_A[:12]})"
    ]
    two = {"cases": [case("a", SHA_A, [SHA_A], "pinned"), case("b", SHA_B, [SHA_B], "pinned")]}
    assert render._bench_base_lines(two) == [
        "start: every case started from its pinned base (2 pinned commits)"
    ]
    off = {
        "cases": [
            case("a", SHA_A, [SHA_A, SHA_B], "mismatch"),
            case("b", SHA_A, [], "mismatch"),
            case("c", None, [], "unpinned"),
        ]
    }
    assert render._bench_base_lines(off) == [
        f"start: a planned {SHA_A[:12]}, started from {SHA_A[:12]}, {SHA_B[:12]}; "
        "jobs elsewhere are excluded",
        f"start: b planned {SHA_A[:12]}, started from not reported; jobs elsewhere are excluded",
        "start: c has no pinned base (legacy; descriptive only)",
    ]
    lines = render.benchmark_report_lines({"run_id": "r", "summary": {}, **off})
    assert "| start: c has no pinned base (legacy; descriptive only)" in lines
