"""``nimbus bench validate``: hidden tests must fail on base and pass on reference.

Nothing here touches the network: the suite's repository is a real git repository
built in the test's own directory, and ``bench_validate.clone_url`` points at it.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from botocore.credentials import Credentials

from nimbus.cli import bench, bench_preflight, bench_validate, remote
from tests.test_cli_bench import STACK, SUITE, World, cli

HIDDEN_REF = "refs/updraft/hidden/add-retry-backoff"
CASE = "add-retry-backoff"
#: The hidden test: passes only where the fix is in.
CHECK = "grep -q fixed value.txt\n"
COMMAND = "sh tests/hidden/check.sh"


def git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    done = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, check=True
    )
    return done.stdout.strip()


def commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


class Repo:
    """The benchmark repository: ``main`` without the fix, ``solution`` with it, and
    the hidden tests on a ref of their own."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir()
        git(path, "init", "-q", "-b", "main")
        self.base = commit(path, {"value.txt": "broken\n"}, "base")
        git(path, "checkout", "-q", "-b", "solution")
        self.solution = commit(path, {"value.txt": "fixed\n"}, "the fix")
        git(path, "checkout", "-q", "-b", "hidden", "main")
        self.hidden = commit(path, {"tests/hidden/check.sh": CHECK}, "hidden tests")
        git(path, "update-ref", HIDDEN_REF, self.hidden)
        git(path, "checkout", "-q", "main")
        git(path, "branch", "-q", "-D", "hidden")


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Repo:
    repo = Repo(tmp_path / "origin")
    monkeypatch.setattr(bench_validate, "clone_url", lambda repository: str(repo.path))
    # Scratch checkouts land where the test can see that they were removed.
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(bench_validate.tempfile, "tempdir", str(scratch))
    return repo


@pytest.fixture
def suite_file(tmp_path):
    def write(*, hidden: dict[str, Any] | None = None, **case: Any) -> str:
        spec = copy.deepcopy(SUITE)
        spec["cases"][0]["hidden_tests"]["command"] = COMMAND
        spec["cases"][0]["hidden_tests"].update(hidden or {})
        spec["cases"][0].update(case)
        path = tmp_path / "bench.yaml"
        path.write_text(yaml.safe_dump(spec), encoding="utf-8")
        return str(path)

    return write


def validate(path: str, *flags: str) -> tuple[Any, dict[str, Any]]:
    result = cli("bench", "validate", "--suite", path, "--json", *flags)
    return result, json.loads(result.out)


class TestSuiteKeys:
    def test_base_and_reference_are_optional_case_keys(self):
        spec = copy.deepcopy(SUITE)
        spec["cases"][0].update(base="main", reference="a" * 40)
        case = bench.parse_suite(spec).cases[0]
        assert (case["base"], case["reference"]) == ("main", "a" * 40)
        # Read only by `validate`: never sent to Updraft, never part of a run's identity.
        suite = bench.parse_suite(spec)
        assert "base" not in json.dumps(bench.dispatch_body(suite, "r1", case, "flash"))
        assert bench.case_spec(case) == bench.case_spec(bench.parse_suite(SUITE).cases[0])

    @pytest.mark.parametrize("value", ["", "-x", "a..b", "has space", 7])
    def test_a_bad_value_is_refused(self, value):
        spec = copy.deepcopy(SUITE)
        spec["cases"][0]["reference"] = value
        with pytest.raises(bench.BenchSuiteError, match=r"cases\[0\]\.reference"):
            bench.parse_suite(spec)

    def test_only_a_case_with_hidden_tests_has_a_reference(self):
        spec = copy.deepcopy(SUITE)
        # Any case starts from a base (#239); only hidden tests are checked on a reference.
        spec["cases"][1]["base"] = "main"
        bench.parse_suite(spec)
        spec["cases"][1]["reference"] = "solution"
        with pytest.raises(bench.BenchSuiteError, match=r"cases\[1\]\.reference"):
            bench.parse_suite(spec)


class TestValidate:
    def test_pinned_launcher_can_write_to_report_descriptor(self, repo, suite_file):
        command = (
            f"if {COMMAND} 3>&-; then echo 'Tests: 1 passed, 1 total' >&3; "
            "else echo 'Tests: 1 failed, 1 total' >&3; exit 1; fi"
        )
        result, document = validate(
            suite_file(reference="solution", hidden={"command": command, "expectedTotal": 1})
        )
        assert result.code == 0 and document["ok"]

    @pytest.mark.parametrize(
        "report",
        [
            "true",
            "echo 'Tests: 100 passed, 100 total'; echo 'Tests: 100 passed, 100 total' >&2",
            "echo 'Tests: 1 passed, 1 total' >&3",
            "echo 'Tests: 0 passed, 0 total' >&3",
            "echo 'Tests 99 passed | 1 skipped (100)' >&3",
        ],
    )
    def test_invalid_reference_report_never_cached(self, repo, suite_file, report):
        command = f"if {COMMAND} 3>&-; then {report}; else exit 1; fi"
        result, document = validate(
            suite_file(reference="solution", hidden={"command": command, "expectedTotal": 100})
        )
        case = document["cases"][0]
        assert result.code == 1 and case["status"] == "error"
        assert "reference" in case["error"]
        assert not bench_validate.load_validated()

    @pytest.mark.parametrize(
        "command",
        [
            "true",
            "echo 'Tests: 1 passed, 1 total' >&3; exit 1",
            "echo 'Tests: 1 failed, 1 total' >&3; exit 125",
        ],
    )
    def test_grader_error_is_not_a_failing_base(self, repo, suite_file, command):
        result, document = validate(
            suite_file(reference="solution", hidden={"command": command, "expectedTotal": 1})
        )
        case = document["cases"][0]
        assert result.code == 1 and case["status"] == "error"
        assert case["reference_run"] is None
        assert not bench_validate.load_validated()

    def test_ok_fails_on_base_and_passes_on_reference(self, repo, suite_file, tmp_path):
        result, document = validate(suite_file(reference="solution"))
        assert result.code == 0
        assert document["type"] == "benchmark_validation" and document["ok"] is True
        (case,) = document["cases"]  # the case without hidden tests is not checked
        assert case["case_id"] == CASE and case["status"] == "ok" and case["ok"] is True
        assert case["sha"] == repo.hidden
        assert (case["base_sha"], case["reference_sha"]) == (repo.base, repo.solution)
        assert case["base_run"]["outcome"] == "failed" and case["base_run"]["exit_code"] == 1
        assert case["reference_run"]["outcome"] == "passed"
        assert case["error"] is None
        assert list((tmp_path / "scratch").iterdir()) == []  # scratch removed

    def test_the_table_without_json(self, repo, suite_file):
        result = cli("bench", "validate", "--suite", suite_file(reference="solution"))
        assert result.code == 0
        assert "CASE" in result.out and "ok" in result.out
        assert f"| {CASE}: ok" in result.err

    def test_base_and_reference_may_be_commits(self, repo, suite_file):
        result, document = validate(suite_file(base=repo.base, reference=repo.solution))
        assert result.code == 0 and document["cases"][0]["status"] == "ok"

    def test_passes_on_base(self, repo, suite_file):
        result, document = validate(suite_file(base="solution", reference="solution"))
        assert result.code == 1 and document["ok"] is False
        case = document["cases"][0]
        assert case["status"] == "passes_on_base" and case["reference_run"] is None

    def test_fails_on_reference(self, repo, suite_file, tmp_path):
        result, document = validate(suite_file(reference="main"))
        assert result.code == 1
        assert document["cases"][0]["status"] == "fails_on_reference"
        assert list((tmp_path / "scratch").iterdir()) == []

    def test_no_reference_checks_base_only_and_is_flagged(self, repo, suite_file):
        result, document = validate(suite_file())
        assert result.code == 1
        case = document["cases"][0]
        assert case["status"] == "no_reference" and case["ok"] is False
        assert case["base_run"]["outcome"] == "failed" and case["reference_run"] is None
        assert "no `reference`" in result.err

    def test_a_command_that_cannot_run_is_an_error(self, repo, suite_file):
        path = suite_file(hidden={"command": "no-such-command-xyz"}, reference="solution")
        result, document = validate(path)
        assert result.code == 1
        case = document["cases"][0]
        assert case["status"] == "error" and "exit 127" in case["error"]

    def test_a_command_past_its_time_limit_is_an_error(self, repo, suite_file, tmp_path):
        path = suite_file(hidden={"command": "sleep 30"}, reference="solution")
        result, document = validate(path, "--timeout-seconds", "0.2")
        assert result.code == 1
        case = document["cases"][0]
        assert case["status"] == "error" and "timed out" in case["error"]
        assert case["base_run"]["timed_out"] is True and case["base_run"]["exit_code"] is None
        assert list((tmp_path / "scratch").iterdir()) == []

    def test_a_hidden_ref_not_at_its_pinned_sha_is_an_error(self, repo, suite_file):
        result, document = validate(suite_file(hidden={"sha": "c" * 40}, reference="solution"))
        assert result.code == 1
        assert "not the pinned cccccccccccc" in document["cases"][0]["error"]

    def test_a_ref_that_is_not_there_is_an_error(self, repo, suite_file):
        result, document = validate(suite_file(reference="no-such-branch"))
        assert result.code == 1
        case = document["cases"][0]
        assert case["status"] == "error" and "git fetch failed" in case["error"]

    def test_only_the_hidden_paths_are_overlaid(self, repo, suite_file):
        # The hidden commit also changes a file outside `paths`: it must not come along.
        git(repo.path, "checkout", "-q", "--detach", repo.hidden)
        moved = commit(repo.path, {"value.txt": "fixed\n"}, "hidden tests that leak the fix")
        git(repo.path, "update-ref", HIDDEN_REF, moved)
        git(repo.path, "checkout", "-q", "main")
        result, document = validate(suite_file(reference="solution"))
        assert result.code == 0 and document["cases"][0]["sha"] == moved

    def test_case_selects_and_is_checked(self, repo, suite_file):
        path = suite_file(reference="solution")
        result, document = validate(path, "--case", CASE)
        assert result.code == 0 and len(document["cases"]) == 1
        assert cli("bench", "validate", "--suite", path, "--case", "nope").code == 2
        no_hidden = cli("bench", "validate", "--suite", path, "--case", "fix-pagination")
        assert no_hidden.code == 2 and "no hidden_tests" in no_hidden.err

    def test_a_bad_suite_or_time_limit_is_a_usage_error(self, repo, suite_file, tmp_path):
        path = suite_file(reference="solution")
        assert cli("bench", "validate", "--suite", path, "--timeout-seconds", "0").code == 2
        assert cli("bench", "validate", "--suite", str(tmp_path / "missing.yaml")).code == 2


class TestRunWarning:
    @pytest.fixture
    def world(self, tmp_path, monkeypatch, repo) -> World:
        monkeypatch.setenv("NIMBUS_CONFIG_DIR", str(tmp_path / "config"))
        remote.save_login(remote.Login(url=STACK))
        world = World()
        world.refs[HIDDEN_REF] = repo.hidden
        monkeypatch.setattr(remote, "transport", httpx.MockTransport(world.handle))
        monkeypatch.setattr(bench, "aws_credentials", lambda: Credentials("AKIDEXAMPLE", "secret"))
        monkeypatch.setattr(bench, "ls_remote", world.ls_remote)
        monkeypatch.setattr(bench_preflight, "confirm", lambda question, err: True)
        return world

    def test_tests_that_pass_at_the_pinned_base_block_the_run_even_with_yes(
        self, world, repo, suite_file
    ):
        path = suite_file(base="solution", reference="solution")
        assert cli("bench", "validate", "--suite", path).code == 1
        result = cli("bench", "run", "--suite", path, "--run-id", "r1", "--no-wait", "--yes")
        assert result.code == 2
        assert "| blocker: Hidden tests already pass at the pinned base of " + CASE in result.err
        assert world.dispatched == [] and bench.load_manifest("r1") is None
        # The outcome holds only at that base: another one is merely unvalidated.
        other = cli("bench", "run", "--suite", suite_file(reference="solution"), "--no-wait")
        assert other.code == 0 and "blocker" not in other.err

    def test_a_failed_validation_is_a_warning_not_unvalidated(self, world, repo, suite_file):
        path = suite_file(reference="main")
        assert cli("bench", "validate", "--suite", path).code == 1
        result = cli("bench", "run", "--suite", path, "--preflight", "--json")
        assert json.loads(result.out)["validation"]["cases"][CASE] == "failed"

    def test_run_warns_until_the_pinned_sha_is_validated(self, world, repo, suite_file):
        path = suite_file(reference="solution")
        before = cli("bench", "run", "--suite", path, "--no-wait")
        assert before.code == 0
        (warning,) = [line for line in before.err.splitlines() if "never validated" in line]
        assert CASE in warning and "nimbus bench validate --suite" in warning

        assert cli("bench", "validate", "--suite", path).code == 0
        assert bench_validate.validated_path().parent == bench.manifest_path("r").parent
        after = cli("bench", "run", "--suite", path, "--no-wait")
        assert after.code == 0 and "never validated" not in after.err

        # The record is for that commit: once the hidden ref moves, it is unvalidated again.
        world.refs[HIDDEN_REF] = "d" * 40
        moved = cli("bench", "run", "--suite", path, "--no-wait")
        assert "never validated" in moved.err

    def test_a_case_that_is_not_ok_stays_unvalidated(self, world, repo, suite_file):
        path = suite_file()  # no reference
        assert cli("bench", "validate", "--suite", path).code == 1
        assert "never validated" in cli("bench", "run", "--suite", path, "--no-wait").err

    def test_a_failed_revalidation_forgets_the_record(self, world, repo, suite_file):
        path = suite_file(reference="solution")
        assert cli("bench", "validate", "--suite", path).code == 0
        git(repo.path, "checkout", "-q", "solution")
        commit(repo.path, {"value.txt": "broken again\n"}, "regress")
        git(repo.path, "checkout", "-q", "main")
        assert cli("bench", "validate", "--suite", path).code == 1
        assert "never validated" in cli("bench", "run", "--suite", path, "--no-wait").err

    def test_a_base_that_moved_is_unvalidated_again(self, world, repo, suite_file):
        path = suite_file(reference="solution")  # base: the default branch
        assert cli("bench", "validate", "--suite", path).code == 0
        assert "never validated" not in cli("bench", "run", "--suite", path, "--no-wait").err
        # main takes the fix: the hidden tests would now pass on base, at the same hidden SHA.
        commit(repo.path, {"value.txt": "fixed\n"}, "the fix lands on main")
        assert world.refs[HIDDEN_REF] == repo.hidden
        assert "never validated" in cli("bench", "run", "--suite", path, "--no-wait").err

    def test_a_reference_that_moved_is_unvalidated_again(self, world, repo, suite_file):
        path = suite_file(base="main", reference="solution")
        assert cli("bench", "validate", "--suite", path).code == 0
        git(repo.path, "checkout", "-q", "solution")
        commit(repo.path, {"notes.txt": "more\n"}, "the solution moves")
        git(repo.path, "checkout", "-q", "main")
        assert "never validated" in cli("bench", "run", "--suite", path, "--no-wait").err

    def test_each_ref_is_looked_up_once_and_a_failed_lookup_warns(
        self, world, repo, suite_file, monkeypatch
    ):
        path = suite_file(base="main", reference="solution")
        assert cli("bench", "validate", "--suite", path).code == 0
        real, calls = bench_validate.resolve_ref, []

        def counted(repository: str, ref: str) -> str | None:
            calls.append(ref)
            return real(repository, ref)

        monkeypatch.setattr(bench_validate, "resolve_ref", counted)
        assert "never validated" not in cli("bench", "run", "--suite", path, "--no-wait").err
        # Each base once, to pin where the arms start (the case without one: the default
        # branch); the validation then checks against that pinned base, not a new lookup.
        assert sorted(calls) == ["HEAD", "main", "solution"]

        def no_solution(repository: str, ref: str) -> str | None:
            return None if ref == "solution" else real(repository, ref)

        monkeypatch.setattr(bench_validate, "resolve_ref", no_solution)
        assert "never validated" in cli("bench", "run", "--suite", path, "--no-wait").err

    def test_refs_given_as_commits_need_no_lookup(self, world, repo, suite_file, monkeypatch):
        path = suite_file(base=repo.base, reference=repo.solution)
        assert cli("bench", "validate", "--suite", path).code == 0

        real = bench_validate.resolve_ref

        def never(repository: str, ref: str) -> str | None:
            # Only the case without a base is looked up: it starts from the default branch.
            if ref == "HEAD":
                return real(repository, ref)
            raise AssertionError(f"looked up {ref}")

        monkeypatch.setattr(bench_validate, "resolve_ref", never)
        assert "never validated" not in cli("bench", "run", "--suite", path, "--no-wait").err

    def test_resolve_ref_reads_branches_tags_and_head(self, repo):
        git(repo.path, "tag", "-a", "v1", "-m", "annotated", repo.solution)
        assert bench_validate.resolve_ref("o/r", "HEAD") == repo.base
        assert bench_validate.resolve_ref("o/r", "solution") == repo.solution
        assert bench_validate.resolve_ref("o/r", "refs/heads/main") == repo.base
        assert bench_validate.resolve_ref("o/r", "v1") == repo.solution  # the tag's commit
        assert bench_validate.resolve_ref("o/r", "no-such") is None


@pytest.mark.parametrize(
    ("report", "counts"),
    [
        (" Tests  1 passed (1)\n Tests  1 failed | 1 skipped (2)", (1, 1, 3)),
        ("Tests: 1 passed, 1 total\nTests: 2 passed, 2 total", (3, 0, 3)),
        ("=== 2 passed, 1 error, 1 xfailed in 0.1s ===", (2, 1, 4)),
        ("test result: ok. 2 passed; 0 failed; 1 ignored;", (2, 0, 3)),
        ("--- PASS: a\n--- FAIL: b\n--- SKIP: c", (1, 1, 3)),
        ("ok pkg (cached)\nFAIL pkg2 0.1s", (1, 1, 2)),
        ("  3 passing\n  2 failing\n  1 pending", (3, 2, 6)),
        ("3 examples, 1 failure, 1 pending", (1, 1, 3)),
        ("# pass 2\n# fail 1\n# skipped 0", (2, 1, 3)),
        ("No tests found", None),
    ],
)
def test_runner_summary_formats(report, counts):
    from nimbus.cli.bench_report_counts import parse_counts

    assert parse_counts(report) == counts
