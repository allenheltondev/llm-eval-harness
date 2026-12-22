"""``nimbus bench validate`` and ``nimbus bench grade``: hidden tests run by Nimbus.

The benchmark repository and the grading remote are real git repositories in the test's
own directory, and the hidden tests are a shell script, so every git step and gate runs
for real. Updraft and the stack are the in-memory ``World`` of ``test_cli_bench``.
"""

# ruff: noqa: F811 - the `world` fixture is imported, then named as a parameter
from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest
import yaml

from nimbus.agentjobs import fixtures, hidden_tests
from nimbus.cli import bench, bench_grading, bench_preflight
from tests.test_cli_bench import KEY, UPDRAFT, World, cli, world  # noqa: F401

HIDDEN_REF = "refs/nimbus/hidden/t1-v1"
REFERENCE_REF = "refs/nimbus/reference/t1-v1"
FAULT_REF = "refs/nimbus/fault/t1-half"

#: The report the hidden tests' command writes, and where.
REPORT = "report.xml"
#: The hidden tests: two test cases, one per line app.txt must hold, written as a JUnit
#: report. What it prints is for a person; nothing reads a result from it.
CHECK = """\
fail=0
check() {
  if grep -q "$1" app.txt; then printf '<testcase classname="hidden" name="%s"/>' "$1"
  else fail=$((fail+1)); printf '<testcase classname="hidden" name="%s"><failure/></testcase>' "$1"
  fi
}
{ printf '<testsuites><testsuite name="hidden">'; check first; check second
  printf '</testsuite></testsuites>'; } > report.xml
echo "# fail $fail"
test "$fail" -eq 0
"""
#: `emit PASSED FAILED`: a report of that many passing and then failing test cases (named
#: c1, c2, ... whichever they are), on one line so that it fits in a suite's `command` as
#: well as in a script.
EMIT = (
    "emit() { { printf '<testsuites><testsuite>'; i=0; n=0; "
    'while [ "$n" -lt "$1" ]; do n=$((n+1)); i=$((i+1)); '
    'printf \'<testcase classname="hidden" name="c%s"/>\' "$i"; done; n=0; '
    'while [ "$n" -lt "$2" ]; do n=$((n+1)); i=$((i+1)); '
    'printf \'<testcase classname="hidden" name="c%s"><failure/></testcase>\' "$i"; done; '
    "printf '</testsuite></testsuites>'; } > report.xml; "
    'echo "# pass $1"; echo "# fail $2"; }; '
)


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def new_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    # As GitHub does: a commit can be fetched by its SHA.
    git(path, "config", "uploadpack.allowAnySHA1InWant", "true")
    return path


class Repos:
    """The benchmark repository (``base`` and the entrants' heads) and the grading remote
    (the hidden tests, a reference solution and a half-fixed fault)."""

    def __init__(
        self, root: Path, check: str = CHECK, base_files: dict[str, str] | None = None
    ) -> None:
        self.bench = new_repo(root / "bench")
        self.base = commit(self.bench, {"app.txt": "nothing\n", **(base_files or {})}, "base")
        self.grading = root / "grading"
        subprocess.run(["git", "clone", "-q", str(self.bench), str(self.grading)], check=True)
        git(self.grading, "config", "uploadpack.allowAnySHA1InWant", "true")
        self.reference = self.solution("first\nsecond\n", REFERENCE_REF)
        self.fault = self.solution("first\n", FAULT_REF)
        self.hidden = self.tests(check, HIDDEN_REF)

    def solution(self, app: str, ref: str) -> str:
        git(self.grading, "checkout", "-q", "--detach", self.base)
        sha = commit(self.grading, {"app.txt": app}, ref)
        git(self.grading, "update-ref", ref, sha)
        return sha

    def tests(self, check: str, ref: str, files: dict[str, str] | None = None) -> str:
        git(self.grading, "checkout", "-q", "--detach", self.base)
        sha = commit(self.grading, {"hidden/check.sh": check, **(files or {})}, ref)
        git(self.grading, "update-ref", ref, sha)
        return sha

    def head(
        self, app: str, pull_request: int | None = None, files: dict[str, str] | None = None
    ) -> str:
        """An entrant's pull request head in the benchmark repository."""
        git(self.bench, "checkout", "-q", "--detach", self.base)
        sha = commit(self.bench, {"app.txt": app, **(files or {})}, f"entrant {app!r}")
        if pull_request:
            git(self.bench, "update-ref", f"refs/pull/{pull_request}/head", sha)
        git(self.bench, "checkout", "-q", "main")
        return sha

    def suite(self, **task: Any) -> dict[str, Any]:
        return {
            "updraft": {"url": UPDRAFT, "api_key": KEY},
            "repository": "owner/benchmark-repo",
            "workflow": "implement",
            "actor": "octocat",
            "teams": ["flash", "baseline"],
            "grading": {"remote": str(self.grading)},
            "tasks": [
                {
                    "id": "t1",
                    "issue": 14,
                    "base": self.base,
                    "reference": REFERENCE_REF,
                    "faults": [FAULT_REF],
                    "hidden_tests": {
                        "ref": HIDDEN_REF,
                        "sha": self.hidden,
                        "paths": ["hidden/"],
                        "command": "sh hidden/check.sh",
                        "report": REPORT,
                        "expected_total": 2,
                    },
                    **task,
                }
            ],
        }


@pytest.fixture
def repos(tmp_path, monkeypatch) -> Repos:
    found = Repos(tmp_path / "repos")
    monkeypatch.setattr(bench_grading, "repository_url", lambda repository: str(found.bench))
    return found


@pytest.fixture
def write(tmp_path):
    def to_file(spec: dict[str, Any]) -> str:
        path = tmp_path / "bench.yaml"
        path.write_text(yaml.safe_dump(spec), encoding="utf-8")
        return str(path)

    return to_file


def validated(result) -> dict[str, Any]:
    return json.loads(result.out)["tasks"][0]


def without(spec: dict[str, Any], *keys: str) -> dict[str, Any]:
    task = {k: v for k, v in spec["tasks"][0].items() if k not in keys}
    return {**spec, "tasks": [task]}


# --------------------------------------------------------------------------- #
# The suite file
# --------------------------------------------------------------------------- #


class TestSuite:
    def test_grading_fields_are_read_and_never_dispatched(self, repos):
        suite = bench.parse_suite(
            {
                **repos.suite(),
                "grading": {
                    "remote": "git@github.com:o/g.git",
                    "image": "node:22",
                    "runtime": "podman",
                    "network": "bridge",
                    "timeout_seconds": 90,
                },
            }
        )
        task = suite.tasks[0]
        assert task["base"] == repos.base and task["reference"] == REFERENCE_REF
        assert task["faults"] == [FAULT_REF] and task["hidden_tests"]["expected_total"] == 2
        assert suite.grading == {
            "remote": "git@github.com:o/g.git",
            "image": "node:22",
            "runtime": "podman",
            "network": "bridge",
            "timeout_seconds": 90.0,
        }
        assert bench_grading.sandbox_of(suite) == {
            "runtime": "podman",
            "image": "node:22",
            "network": "bridge",
        }
        # Updraft and the stack are told the task's id, issue and tags: nothing of its grading.
        assert bench.as_bench(suite, "b1")["tasks"] == [{"id": "t1", "issue": 14, "tags": []}]

    def test_a_task_needs_neither_a_base_nor_hidden_tests(self, repos):
        plain = without(repos.suite(), "base", "reference", "faults", "hidden_tests")
        suite = bench.parse_suite(plain)
        assert suite.tasks == [{"id": "t1", "issue": 14, "tags": []}]
        assert bench_grading.sandbox_of(suite) is None
        only_base = bench.parse_suite({**plain, "tasks": [{**plain["tasks"][0], "base": "a" * 40}]})
        assert only_base.tasks[0]["base"] == "a" * 40

    @pytest.mark.parametrize(
        ("change", "problem"),
        [
            ({"base": "main"}, "tasks[0].base: expected the full commit SHA"),
            ({"base": None}, "a task with hidden_tests names the commit"),
            ({"hidden_tests": {"ref": "refs/heads/x"}}, "tasks[0].hidden_tests.ref"),
            ({"reference": "main"}, "tasks[0].reference"),
            ({"faults": []}, "tasks[0].faults"),
            ({"faults": [FAULT_REF, FAULT_REF]}, "tasks[0].faults"),
            ({"faults": ["refs/heads/x"]}, "tasks[0].faults"),
            ({"hidden_tests": None}, "tasks[0].reference: only a task with hidden_tests"),
        ],
    )
    def test_task_problems_are_named(self, repos, change, problem):
        spec = repos.suite()
        task = {k: v for k, v in {**spec["tasks"][0], **change}.items() if v is not None}
        with pytest.raises(bench.BenchSuiteError) as caught:
            bench.parse_suite({**spec, "tasks": [task]})
        assert problem in str(caught.value)

    @pytest.mark.parametrize(
        ("grading", "problem"),
        [
            ("docker", "grading: expected a mapping"),
            ({"remote": "a b"}, "grading.remote"),
            ({"image": "--privileged"}, "grading.image"),
            ({"network": 3}, "grading.network"),
            ({"runtime": "sudo"}, "grading.runtime"),
            ({"timeout_seconds": 0}, "grading.timeout_seconds"),
            ({"timeout_seconds": True}, "grading.timeout_seconds"),
            ({"sandbox": "x"}, "grading: unknown key 'sandbox'"),
        ],
    )
    def test_grading_problems_are_named(self, repos, grading, problem):
        with pytest.raises(bench.BenchSuiteError) as caught:
            bench.parse_suite({**repos.suite(), "grading": grading})
        assert problem in str(caught.value)

    def test_the_grading_remote_is_isolated_only_as_another_repository(self, repos, monkeypatch):
        monkeypatch.undo()
        suite = bench.parse_suite(repos.suite())
        for remote, isolated in [
            ("https://github.com/owner/benchmark-repo", False),
            ("https://github.com/Owner/Benchmark-Repo.git", False),
            ("git@github.com:owner/benchmark-repo.git", False),
            ("ssh://git@github.com/owner/benchmark-repo/", False),
            ("https://github.com/owner/benchmark-grading", True),
            ("git@github.com:owner/benchmark-grading.git", True),
        ]:
            suite.grading["remote"] = remote
            assert bench_grading.isolated(suite) is isolated, remote
        suite.grading.pop("remote")
        assert bench_grading.grading_remote(suite) == "https://github.com/owner/benchmark-repo"
        assert bench_grading.isolated(suite) is False


# --------------------------------------------------------------------------- #
# validate
# --------------------------------------------------------------------------- #


class TestValidate:
    def test_a_qualified_task_is_ok_and_recorded_with_its_evidence(self, repos, write):
        path = write(repos.suite())
        result = cli("bench", "validate", "--suite", path, "--json")
        assert result.code == 0, result.err
        document = json.loads(result.out)
        assert document["ok"] is True and document["ready"] == 1
        task = document["tasks"][0]
        assert task["status"] == "ok" and task["sha"] == repos.hidden
        assert task["base_sha"] == repos.base and task["reference_sha"] == repos.reference
        assert [run["status"] for run in task["base_runs"]] == ["failed"] * 3
        assert [run["status"] for run in task["reference_runs"]] == ["passed"] * 3
        assert task["reference_runs"][0]["total"] == 2
        assert [run["failed"] for run in task["base_runs"]] == [2] * 3
        # The test cases the reference ran are kept: a graded head must run the same.
        assert task["tests_digest"] == task["reference_runs"][0]["tests_digest"]
        assert task["faults"][0]["status"] == "failed" and task["faults"][0]["sha"] == repos.fault
        assert task["isolation"]["separate_remote"] is True
        assert task["isolation"]["exposed"] == []
        assert {HIDDEN_REF, repos.hidden, repos.reference} <= set(task["isolation"]["checked"])
        assert "output_tail" not in task["base_runs"][0]
        assert "ready: 1 of 1 task(s)" in result.err
        assert "no grading.image" in result.err

        suite = bench.load_suite(Path(path))
        assert bench_grading.unvalidated_tasks(suite) == []
        record = bench_grading.load_validated()[bench_grading.validation_key(suite, suite.tasks[0])]
        assert record["status"] == "ok" and record["validated_at"]
        assert record["tests_digest"] == task["tests_digest"]
        # Anything the validation covered that changes is unvalidated again.
        suite.tasks[0]["hidden_tests"]["command"] = "sh hidden/check.sh --fast"
        assert bench_grading.unvalidated_tasks(suite) == ["t1"]

    def test_the_table_names_each_task(self, repos, write):
        result = cli("bench", "validate", "--suite", write(repos.suite()), "--repeats", "1")
        assert result.code == 0
        assert "TASK" in result.out and "t1" in result.out and "ok" in result.out

    def test_tests_that_pass_before_the_fix_grade_nothing(self, repos, write):
        sha = repos.tests(EMIT + "emit 2 0\n", HIDDEN_REF)
        spec = repos.suite()
        spec["tasks"][0]["hidden_tests"]["sha"] = sha
        result = cli("bench", "validate", "--suite", write(spec), "--json")
        assert result.code == 1
        assert validated(result)["status"] == "passes_on_base"
        assert "pass before the fix" in result.err

    def test_tests_that_fail_the_known_good_solution_are_wrong(self, repos, write):
        sha = repos.tests(CHECK.replace("second", "third"), HIDDEN_REF)
        spec = repos.suite()
        spec["tasks"][0]["hidden_tests"]["sha"] = sha
        result = cli("bench", "validate", "--suite", write(spec), "--json")
        assert result.code == 1
        assert validated(result)["status"] == "fails_on_reference"
        assert "output on reference (tail):" in result.err and "# fail 1" in result.err

    def test_without_a_reference_only_half_is_checked(self, repos, write):
        result = cli(
            "bench",
            "validate",
            "--suite",
            write(without(repos.suite(), "reference", "faults")),
            "--json",
        )
        assert result.code == 1 and validated(result)["status"] == "no_reference"

    def test_a_fault_the_tests_let_through_is_named(self, repos, write):
        spec = repos.suite()
        spec["tasks"][0]["faults"] = [FAULT_REF, repos.reference]
        result = cli("bench", "validate", "--suite", write(spec), "--json")
        assert result.code == 1
        task = validated(result)
        assert task["status"] == "misses_fault"
        assert [fault["status"] for fault in task["faults"]] == ["failed", "passed"]
        assert repos.reference in result.err

    def test_a_reference_that_fails_a_test_on_a_later_repeat_is_not_ok(
        self, repos, write, tmp_path
    ):
        counter = tmp_path / "runs"
        flaky = (
            EMIT + f"echo x >> {counter}\n"
            "grep -q first app.txt || { emit 0 1; exit 1; }\n"
            # On the reference: one failing case on its second run.
            f'[ "$(wc -l < {counter} | tr -d " ")" -lt 4 ] && emit 2 0 || {{ emit 1 1; exit 1; }}\n'
        )
        sha = repos.tests(flaky, HIDDEN_REF)
        spec = repos.suite()
        spec["tasks"][0]["hidden_tests"]["sha"] = sha
        result = cli("bench", "validate", "--suite", write(spec), "--json", "--repeats", "3")
        assert result.code == 1 and validated(result)["status"] == "fails_on_reference"

    def test_test_cases_that_change_between_repeats_are_flaky(self, repos, write, tmp_path):
        """The same counts, other tests: the reference's second run reports two cases under
        other names."""
        counter = tmp_path / "runs"
        renamed = "<testsuites><testsuite>" + "".join(
            f'<testcase classname="hidden" name="other{n}"/>' for n in (1, 2)
        )
        flaky = (
            EMIT + f"echo x >> {counter}\n"
            "grep -q first app.txt || { emit 0 1; exit 1; }\n"
            f'[ "$(wc -l < {counter} | tr -d " ")" -lt 4 ] && emit 2 0 '
            f"|| printf '%s' '{renamed}</testsuite></testsuites>' > report.xml\n"
        )
        spec = repos.suite()
        spec["tasks"][0]["hidden_tests"]["sha"] = repos.tests(flaky, HIDDEN_REF)
        result = cli("bench", "validate", "--suite", write(spec), "--json", "--repeats", "3")
        assert result.code == 1 and validated(result)["status"] == "flaky"
        assert "test cases changed between repeats" in result.err

    def test_a_base_that_fails_without_running_a_hidden_test_qualifies_nothing(self, repos, write):
        """A broken install: the command exits 1 on base before any test runs, and passes
        on the reference. Nothing shows the hidden tests can fail."""
        setup = (
            EMIT
            + "grep -q first app.txt || { echo 'npm ERR! install failed'; exit 1; }\nemit 2 0\n"
        )
        spec = repos.suite()
        spec["tasks"][0]["hidden_tests"]["sha"] = repos.tests(setup, HIDDEN_REF)
        result = cli("bench", "validate", "--suite", write(spec), "--json")
        assert result.code == 1
        task = validated(result)
        assert task["status"] == "error" and task["ok"] is False
        assert "left no report at report.xml on base (exit 1)" in task["error"]
        assert "the hidden tests did not run" in task["error"]
        assert task["base_runs"][0]["reason"] == "no_report" and task["reference_runs"] == []
        assert bench_grading.unvalidated_tasks(bench.load_suite(Path(write(spec)))) == ["t1"]

    @pytest.mark.parametrize(
        ("on_base", "why"),
        [
            # pytest's collection error: one case named for the module, with an <error>.
            (
                'printf \'<testsuites><testsuite><testcase classname="" '
                'name="tests.hidden"><error message="collection failure"/></testcase>'
                "</testsuite></testsuites>' > report.xml; exit 2",
                "1 test case(s) errored on base before asserting anything",
            ),
            # A failure, but of a case the reference never runs.
            (
                'printf \'<testsuites><testsuite><testcase classname="setup" '
                'name="environment"><failure/></testcase>'
                "</testsuite></testsuites>' > report.xml; exit 1",
                "no test case the reference ran failed on base",
            ),
        ],
    )
    def test_a_base_that_fails_outside_the_hidden_tests_qualifies_nothing(
        self, repos, write, on_base, why
    ):
        """The reference passes the real hidden tests, but on base the run broke before
        any of them asserted: a collection or setup error, not a hidden test failing."""
        check = f"grep -q first app.txt || {{ {on_base}; }}\n" + CHECK
        spec = repos.suite()
        spec["tasks"][0]["hidden_tests"]["sha"] = repos.tests(check, HIDDEN_REF)
        result = cli("bench", "validate", "--suite", write(spec), "--json", "--repeats", "1")
        assert result.code == 1
        task = validated(result)
        assert task["status"] == "error" and task["ok"] is False and why in task["error"]
        assert bench_grading.unvalidated_tasks(bench.load_suite(Path(write(spec)))) == ["t1"]

    def test_a_fault_that_errors_before_a_hidden_test_asserts_is_not_caught(self, repos, write):
        """The half-fixed fault makes the runner error, or fail a case of its own: neither
        shows a hidden test catching it."""
        for on_fault, why in (
            ('<error message="import failed"/>', "errored on fault"),
            ("<failure/>", f"no test case the reference ran failed on fault {FAULT_REF}"),
        ):
            broken = (
                "grep -q second app.txt || { grep -q first app.txt && { "
                'printf \'<testsuites><testsuite><testcase classname="runner" name="load">'
                f"{on_fault}</testcase></testsuite></testsuites>' > report.xml; exit 1; }}; }}\n"
            )
            spec = repos.suite()
            spec["tasks"][0]["hidden_tests"]["sha"] = repos.tests(broken + CHECK, HIDDEN_REF)
            result = cli("bench", "validate", "--suite", write(spec), "--json", "--repeats", "1")
            task = validated(result)
            assert task["status"] == "error" and why in task["error"], task["error"]

    def test_a_fault_that_only_breaks_the_build_is_not_caught_by_a_test(self, repos, write):
        """On the half-fixed fault the command exits 1 with no report: no hidden test
        failed, so the suite is not shown to be sensitive to it."""
        check = (
            EMIT + "grep -q second app.txt && { emit 2 0; exit 0; }\n"
            "grep -q first app.txt && exit 1\n"
            "emit 0 2; exit 1\n"
        )
        spec = repos.suite()
        spec["tasks"][0]["hidden_tests"]["sha"] = repos.tests(check, HIDDEN_REF)
        result = cli("bench", "validate", "--suite", write(spec), "--json", "--repeats", "1")
        task = validated(result)
        assert task["status"] == "error"
        assert f"left no report at report.xml on fault {FAULT_REF} (exit 1)" in task["error"]

    @pytest.mark.parametrize(
        ("on_base", "why"),
        [
            ("emit 2 0; exit 3", "exited 3 on base with no failing test in its report"),
            ("emit 1 0; exit 0", "holds 1 test case(s), 1 passed; expected_total is 2"),
            ("printf 'not xml' > report.xml; exit 1", "could not be read as JUnit XML on base"),
            ("ln -s /etc/passwd report.xml; exit 1", "could not be read as JUnit XML on base"),
            ("mkdir report.xml; exit 1", "could not be read as JUnit XML on base"),
        ],
    )
    def test_a_base_run_that_shows_no_failing_test_is_an_error(self, repos, write, on_base, why):
        check = EMIT + f"grep -q first app.txt || {{ {on_base}; }}\nemit 2 0\n"
        spec = repos.suite()
        spec["tasks"][0]["hidden_tests"]["sha"] = repos.tests(check, HIDDEN_REF)
        result = cli("bench", "validate", "--suite", write(spec), "--json")
        task = validated(result)
        assert task["status"] == "error" and why in task["error"], task["error"]

    def test_a_report_the_checkout_already_held_is_never_read(self, repos, write):
        """A stale all-green report committed on the reference: the command writes none, so
        there is none."""
        sha = repos.solution("first\nsecond\n", REFERENCE_REF)
        git(repos.grading, "checkout", "-q", "--detach", sha)
        planted = (
            '<testsuites><testsuite><testcase classname="hidden" name="first"/>'
            '<testcase classname="hidden" name="second"/></testsuite></testsuites>'
        )
        git(
            repos.grading,
            "update-ref",
            REFERENCE_REF,
            commit(repos.grading, {REPORT: planted}, "p"),
        )
        check = EMIT + "grep -q first app.txt || { emit 0 2; exit 1; }\nexit 0\n"
        spec = repos.suite()
        spec["tasks"][0]["hidden_tests"]["sha"] = repos.tests(check, HIDDEN_REF)
        result = cli("bench", "validate", "--suite", write(spec), "--json")
        task = validated(result)
        assert task["status"] == "error"
        assert "left no report at report.xml on reference (exit 0)" in task["error"]

    def test_hidden_tests_in_the_benchmark_repository_are_not_isolated(self, repos, write):
        spec = repos.suite()
        spec.pop("grading")
        # The same refs, pushed where the entrants work.
        for ref in (HIDDEN_REF, REFERENCE_REF, FAULT_REF):
            git(repos.grading, "push", "-q", str(repos.bench), f"{ref}:{ref}")
        result = cli("bench", "validate", "--suite", write(spec), "--json")
        assert result.code == 1
        task = validated(result)
        assert task["status"] == "not_isolated" and task["base_runs"] == []
        assert "set grading.remote" in result.err

    def test_a_hidden_ref_also_in_the_benchmark_repository_is_exposed(self, repos, write):
        git(repos.grading, "push", "-q", str(repos.bench), f"{HIDDEN_REF}:{HIDDEN_REF}")
        result = cli("bench", "validate", "--suite", write(repos.suite()), "--json")
        assert result.code == 1
        task = validated(result)
        assert task["status"] == "exposed"
        assert task["isolation"]["exposed"] == [HIDDEN_REF, repos.hidden]
        assert task["base_runs"] == []

    def test_a_validation_that_no_longer_holds_is_forgotten(self, repos, write):
        path = write(repos.suite())
        assert cli("bench", "validate", "--suite", path).code == 0
        git(repos.grading, "push", "-q", str(repos.bench), f"{HIDDEN_REF}:{HIDDEN_REF}")
        assert cli("bench", "validate", "--suite", path).code == 1
        assert bench_grading.unvalidated_tasks(bench.load_suite(Path(path))) == ["t1"]

    @pytest.mark.parametrize(
        ("change", "why"),
        [
            ({"sha": "f" * 40}, "not the pinned ffffffffffff"),
            ({"command": "no-such-runner"}, "could not run on base (exit 127)"),
            ({"command": EMIT + "emit 0 0"}, "holds 0 test case(s)"),
            ({"ref": "refs/nimbus/hidden/missing"}, "git fetch failed"),
        ],
    )
    def test_an_error_says_why_and_keeps_an_earlier_record(self, repos, write, change, why):
        path = write(repos.suite())
        assert cli("bench", "validate", "--suite", path).code == 0
        spec = repos.suite()
        spec["tasks"][0]["hidden_tests"].update(change)
        result = cli("bench", "validate", "--suite", write(spec), "--json")
        assert result.code == 1
        task = validated(result)
        assert task["status"] == "error" and why in task["error"], task["error"]
        assert len(bench_grading.load_validated()) == 1

    def test_a_reference_that_runs_another_number_of_tests_is_an_error(self, repos, write):
        spec = repos.suite()
        spec["tasks"][0]["hidden_tests"]["expected_total"] = 3
        result = cli("bench", "validate", "--suite", write(spec), "--json")
        assert result.code == 1
        error = validated(result)["error"]
        assert (
            "the report on reference holds 2 test case(s), 2 passed; expected_total is 3" in error
        )

    def test_a_command_that_runs_too_long_is_stopped(self, repos, write):
        spec = repos.suite()
        spec["tasks"][0]["hidden_tests"]["command"] = "sleep 30"
        result = cli(
            "bench", "validate", "--suite", write(spec), "--json", "--timeout-seconds", "0.3"
        )
        assert result.code == 1
        assert "timed out after 0.3 s on base" in validated(result)["error"]

    def test_only_the_named_tasks_are_checked(self, repos, write):
        spec = repos.suite()
        spec["tasks"].append({"id": "t2", "issue": 15})
        path = write(spec)
        assert cli("bench", "validate", "--suite", path, "--task", "nope").code == 2
        no_tests = cli("bench", "validate", "--suite", path, "--task", "t2")
        assert no_tests.code == 2 and "has no hidden_tests" in no_tests.err
        result = cli("bench", "validate", "--suite", path, "--task", "t1", "--json")
        assert result.code == 0
        document = json.loads(result.out)
        assert document["tasks_without_hidden_tests"] == 1
        assert "ready: 1 of 2 task(s) (1 with no hidden_tests)" in result.err

    def test_a_suite_with_no_hidden_tests_has_nothing_to_validate(self, repos, write):
        plain = without(repos.suite(), "base", "reference", "faults", "hidden_tests")
        result = cli("bench", "validate", "--suite", write(plain))
        assert result.code == 0 and "nothing to validate" in result.err

    def test_bad_options_are_refused_before_anything_runs(self, repos, write):
        path = write(repos.suite())
        assert cli("bench", "validate", "--suite", path, "--repeats", "0").code == 2
        assert cli("bench", "validate", "--suite", path, "--timeout-seconds", "0").code == 2
        assert cli("bench", "grade", ".bad", "--suite", path).code == 2
        assert cli("bench", "validate", "--suite", write({"tasks": []})).code == 2

    def test_unreadable_records_are_empty(self, repos, tmp_path):
        path = bench_grading.validated_path()
        path.parent.mkdir(parents=True)
        path.write_text("[1]", encoding="utf-8")
        assert bench_grading.load_validated() == {}
        path.write_text("{", encoding="utf-8")
        assert bench_grading.load_validated() == {}


# --------------------------------------------------------------------------- #
# The container
# --------------------------------------------------------------------------- #

#: A stand-in container runtime: it records its arguments and runs the command here.
FAKE_RUNTIME = """\
#!/bin/sh
echo "$@" >> "$FAKE_RUNTIME_LOG"
if [ "$1" = kill ]; then exit 0; fi
for last; do :; done
exec /bin/sh -c "$last"
"""


@pytest.fixture
def runtime(tmp_path, monkeypatch) -> Path:
    directory = tmp_path / "bin"
    directory.mkdir()
    binary = directory / "docker"
    binary.write_text(FAKE_RUNTIME, encoding="utf-8")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "runtime.log"
    monkeypatch.setenv("FAKE_RUNTIME_LOG", str(log))
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
    return log


class TestContainer:
    def test_the_command_runs_in_the_suites_image_with_only_the_checkout(
        self, repos, write, runtime
    ):
        spec = repos.suite()
        spec["grading"]["image"] = "node:22"
        result = cli("bench", "validate", "--suite", write(spec), "--json", "--repeats", "1")
        assert result.code == 0, result.err
        assert validated(result)["image"] == "node:22"
        assert "no grading.image" not in result.err
        first = runtime.read_text(encoding="utf-8").splitlines()[0].split()
        assert first[:2] == ["run", "--rm"]
        assert first[first.index("--network") + 1] == "none"
        assert first[first.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
        assert first[first.index("--volume") + 1].endswith(":/work")
        assert first[first.index("--workdir") + 1] == "/work"
        assert "node:22" in first

    def test_a_container_past_its_time_limit_is_killed_by_name(self, tmp_path, runtime):
        run = bench_grading.run_command(
            {"command": "sleep 30", "report": REPORT, "expected_total": 1},
            tmp_path,
            0.3,
            sandbox={"runtime": "docker", "image": "node:22", "network": "none"},
        )
        assert run["status"] == "error" and run["timed_out"] is True
        lines = runtime.read_text(encoding="utf-8").splitlines()
        name = lines[0].split()[lines[0].split().index("--name") + 1]
        assert lines[-1] == f"kill {name}"

    def test_a_missing_runtime_is_said_plainly(self, tmp_path):
        with pytest.raises(Exception) as caught:
            bench_grading.run_command(
                {"command": "true", "report": REPORT, "expected_total": 1},
                tmp_path,
                5,
                sandbox={"runtime": "no-such-runtime", "image": "x", "network": "none"},
            )
        assert "could not start the hidden tests" in str(caught.value)


# --------------------------------------------------------------------------- #
# The preflight and the dispatch
# --------------------------------------------------------------------------- #


class TestRun:
    def test_unvalidated_hidden_tests_block_the_dispatch(self, repos, write, world):
        path = write(repos.suite())
        result = cli("bench", "run", "--suite", path, "--no-wait")
        assert result.code == 2 and world.dispatched == []
        assert "blocker: Hidden tests not validated for 1 task(s) (t1)" in result.err
        preflight = cli("bench", "run", "--suite", path, "--preflight", "--json")
        assert preflight.code == 1
        checked = json.loads(preflight.out)
        assert checked["ready"] is False
        assert checked["grading"] == {"tasks_with_hidden_tests": 1, "validated": 0, "tasks": 1}
        assert checked["blockers"][-1]["code"] == "hidden_tests_not_validated"

    def test_a_validated_suite_dispatches_from_its_pinned_base(self, repos, write, world):
        spec = repos.suite()
        spec["tasks"].append({"id": "t2", "issue": 15})
        path = write(spec)
        assert cli("bench", "validate", "--suite", path).code == 0
        result = cli("bench", "run", "--suite", path, "--no-wait", "--benchmark-id", "b1")
        assert result.code == 0, result.err
        assert "hidden tests: 1 of 2 task(s) ready (1 with hidden_tests)" in result.err
        assert "1 task(s) have no hidden_tests and will have no objective grade (t2)" in result.err
        assert "grade it: nimbus bench grade b1 --suite" in result.err
        sent = {body["tags"]["taskId"]: body for body, _ in world.dispatched}
        assert sent["t1"]["baseSha"] == repos.base
        assert "baseSha" not in sent["t2"]
        # Nothing of the grading leaves for Updraft.
        assert set(sent["t1"]) == {
            "repository",
            "issue",
            "workflow",
            "actor",
            "teams",
            "runKey",
            "tags",
            "baseSha",
        }
        assert bench.load_manifest("b1")["task_bases"]["t1"] == repos.base
        # Before any job started, the stack was told which task hidden tests grade and
        # under which validation: no command, path or ref of the tests themselves.
        suite = bench.load_suite(Path(path))
        (recorded,) = gradings(world)
        assert recorded == {
            "tasks": [
                {
                    "task_id": "t1",
                    "validation": bench_grading.validation_key(suite, suite.tasks[0]),
                    "sha": repos.hidden,
                    "expected_total": 2,
                    "tests_digest": bench_grading.load_validated()[
                        bench_grading.validation_key(suite, suite.tasks[0])
                    ]["tests_digest"],
                }
            ]
        }
        first_put = next(n for n, r in enumerate(world.harness) if r.method == "PUT")
        assert world.harness[first_put].url.path.endswith("/benchmarks/b1/grading")

    def test_nothing_is_dispatched_when_the_grading_cannot_be_recorded(self, repos, write, world):
        """Without that record the report would rank the benchmark on its reviewer."""
        path = write(repos.suite())
        assert cli("bench", "validate", "--suite", path).code == 0
        world.refuse_records = True
        result = cli("bench", "run", "--suite", path, "--no-wait", "--benchmark-id", "b1")
        assert result.code == 1 and world.dispatched == []
        assert "no table configured" in result.err
        assert bench.load_manifest("b1") is None

    def test_a_suite_with_no_hidden_tests_records_no_grading(self, repos, write, world):
        plain = without(repos.suite(), "base", "reference", "faults", "hidden_tests")
        result = cli("bench", "run", "--suite", write(plain), "--no-wait", "--benchmark-id", "b1")
        assert result.code == 0, result.err
        assert gradings(world) == []

    def test_a_resume_cannot_move_a_tasks_base(self, repos, write, world):
        path = write(repos.suite())
        assert cli("bench", "validate", "--suite", path).code == 0
        assert cli("bench", "run", "--suite", path, "--no-wait", "--benchmark-id", "b1").code == 0
        moved = repos.suite(base="9" * 40)
        result = cli("bench", "run", "--suite", write(moved), "--no-wait", "--benchmark-id", "b1")
        assert result.code == 2 and "started it from" in result.err

    def test_a_suite_with_no_hidden_tests_is_not_warned_about_them(self, repos):
        plain = bench.parse_suite(
            without(repos.suite(), "base", "reference", "faults", "hidden_tests")
        )
        checked = bench_preflight.with_grading(
            {"blockers": [], "warnings": [], "ready": True}, plain, "f"
        )
        assert checked["blockers"] == [] and checked["warnings"] == [] and checked["ready"] is True


# --------------------------------------------------------------------------- #
# grade
# --------------------------------------------------------------------------- #


def trial(
    job: str, head: str | None, pull_request: int | None = None, **more: Any
) -> dict[str, Any]:
    return {
        "id": f"updraft-prod#{job}",
        "job_id": job,
        "outcome": "success",
        "head_sha": head,
        "pull_request": pull_request,
        "hidden_tests": None,
        "trial": 1,
        **more,
    }


def report_of(results: dict[str, list[dict[str, Any]]], task: str = "t1") -> dict[str, Any]:
    return {
        "benchmark_id": "b1",
        "arms": list(results),
        "tasks": [
            {
                "task_id": task,
                "results": {arm: {"trials": trials} for arm, trials in results.items()},
            },
            {"task_id": "other", "results": {"flash": {"trials": [trial("zz", None)]}}},
        ],
    }


def puts(world: World) -> list[dict[str, Any]]:
    """The grades recorded on the stack."""
    return [
        json.loads(r.content)
        for r in world.harness
        if r.method == "PUT" and r.url.path.endswith("/grades")
    ]


def gradings(world: World) -> list[dict[str, Any]]:
    """What the stack was told of the tasks hidden tests grade."""
    return [
        json.loads(r.content)
        for r in world.harness
        if r.method == "PUT" and r.url.path.endswith("/grading")
    ]


def key_of(path: str) -> str:
    suite = bench.load_suite(Path(path))
    return bench_grading.validation_key(suite, suite.tasks[0])


@pytest.fixture
def ready(repos, write) -> str:
    """A validated suite file."""
    path = write(repos.suite())
    assert cli("bench", "validate", "--suite", path, "--repeats", "1").code == 0
    return path


class TestGrade:
    def test_each_finished_job_is_graded_on_its_head_and_recorded(self, repos, world, ready):
        good, bad = repos.head("first\nsecond\n", 7), repos.head("first\n", 8)
        world.reports = [
            report_of(
                {
                    "flash": [trial("j1", good, 7)],
                    "baseline": [
                        trial("j2", bad, 8),
                        trial("j3", None, trial=2),
                        {"outcome": "pending"},
                    ],
                }
            )
        ]
        result = cli("bench", "grade", "b1", "--suite", ready, "--host", "--json")
        assert result.code == 0, result.err
        document = json.loads(result.out)
        assert document["graded"] == 3 and document["errors"] == 0
        by_job = {row["job"]: row for row in document["grades"]}
        assert by_job["updraft-prod#j1"]["status"] == "passed"
        assert by_job["updraft-prod#j1"]["passed"] == 2 and by_job["updraft-prod#j1"]["total"] == 2
        assert by_job["updraft-prod#j2"]["status"] == "failed"
        assert by_job["updraft-prod#j2"]["head_sha"] == bad
        assert by_job["updraft-prod#j3"]["status"] == "not-run"
        assert "head_sha" not in by_job["updraft-prod#j3"]
        assert "t1 x flash #1: passed 2/2" in result.err

        (sent,) = puts(world)
        assert [g["job"] for g in sent["grades"]] == [
            "updraft-prod#j1",
            "updraft-prod#j2",
            "updraft-prod#j3",
        ]
        first = sent["grades"][0]["hidden_tests"]
        assert first["sha"] == repos.hidden and first["head_sha"] == good
        suite = bench.load_suite(Path(ready))
        assert first["validation"] == bench_grading.validation_key(suite, suite.tasks[0])
        # The output stays on this machine, as evidence; the stack gets the result only.
        assert "output_tail" not in first and "error" not in first
        evidence = json.loads(bench_grading.grades_path("b1").read_text(encoding="utf-8"))
        assert "# fail 1" in evidence["updraft-prod#j2"]["output_tail"]
        assert evidence["updraft-prod#j1"]["validated_at"]
        # The stack is told the validation the task is graded under, before the grades.
        assert gradings(world) == [
            {
                "tasks": [
                    {
                        "task_id": "t1",
                        "validation": first["validation"],
                        "sha": repos.hidden,
                        "expected_total": 2,
                        # The test cases the validation saw pass: a pass must run exactly them.
                        "tests_digest": first["tests_digest"],
                    }
                ]
            }
        ]
        # Every grade names who ran the grader; the stack refuses one that does not.
        assert all(g["hidden_tests"]["graded_by"].startswith("nimbus-cli") for g in sent["grades"])
        assert "regrade" not in sent

    def test_a_pull_request_with_no_recorded_head_is_an_error_not_a_failure(
        self, repos, world, ready
    ):
        """An older event, or a publish that lost its head: the final commit is unknown.
        The pull request's current head is not graded in its place: it may have moved."""
        repos.head("first\nsecond\n", 9)
        world.reports = [
            report_of({"flash": [trial("j1", None, 9)], "baseline": [trial("j2", None)]})
        ]
        result = cli("bench", "grade", "b1", "--suite", ready, "--host", "--json")
        assert result.code == 1
        by_job = {row["job"]: row for row in json.loads(result.out)["grades"]}
        assert by_job["updraft-prod#j1"]["status"] == "error"
        assert "has no recorded head commit" in by_job["updraft-prod#j1"]["error"]
        # No pull request at all is a job that produced nothing to test.
        assert by_job["updraft-prod#j2"]["status"] == "not-run"
        assert "1 could not be graded" in result.err
        sent = {g["job"]: g["hidden_tests"] for g in puts(world)[0]["grades"]}
        assert sent["updraft-prod#j1"]["status"] == "error"
        assert "head_sha" not in sent["updraft-prod#j1"]

    def test_the_table_lists_what_was_graded(self, repos, world, ready):
        world.reports = [report_of({"flash": [trial("j1", repos.head("first\nsecond\n"))]})]
        result = cli("bench", "grade", "b1", "--suite", ready, "--host")
        assert result.code == 0
        assert "STATUS" in result.out and "passed" in result.out and "2/2" in result.out
        assert "report: nimbus bench report b1" in result.err

    def test_a_job_already_graded_on_this_head_is_left_alone(self, repos, world, ready):
        head = repos.head("first\nsecond\n")
        key = key_of(ready)
        done = {"status": "passed", "sha": repos.hidden, "head_sha": head, "validation": key}
        # The same hidden commit, graded under another validation (or before grades named
        # one): not a grade by these tests as they are run now.
        stale = {"status": "passed", "sha": repos.hidden, "head_sha": head, "validation": "0" * 64}
        erred = {"status": "error", "sha": repos.hidden, "head_sha": head, "validation": key}
        world.reports = [
            report_of(
                {
                    "flash": [trial("j1", head, hidden_tests=done)],
                    "baseline": [
                        trial("j2", head, hidden_tests=stale),
                        trial("j3", head, hidden_tests=erred, trial=2),
                    ],
                }
            )
        ]
        result = cli("bench", "grade", "b1", "--suite", ready, "--host", "--json")
        document = json.loads(result.out)
        assert document["already_graded"] == 1
        assert [row["job"] for row in document["grades"]] == ["updraft-prod#j2", "updraft-prod#j3"]
        assert "1 already graded" in result.err
        # A regrade replaces grades on record only with a written reason, sent with them.
        unjustified = cli("bench", "grade", "b1", "--suite", ready, "--host", "--regrade")
        assert unjustified.code == 2 and "--regrade needs --justification" in unjustified.err
        again = cli(
            "bench",
            "grade",
            "b1",
            "--suite",
            ready,
            "--host",
            "--json",
            "--regrade",
            "--justification",
            "runner image fixed",
        )
        assert json.loads(again.out)["graded"] == 3
        last = puts(world)[-1]
        assert last["regrade"] is True and last["justification"] == "runner image fixed"

    def test_a_grade_the_stack_refuses_is_reported_and_fails_the_run(self, repos, world, ready):
        world.reports = [report_of({"flash": [trial("j1", repos.head("first\nsecond\n"))]})]
        world.grades_answer = {
            "benchmark_id": "b1",
            "recorded": 0,
            "counts": {"refused": 1},
            "results": [
                {
                    "job": "updraft-prod#j1",
                    "outcome": "refused",
                    "reason": "a different grade of this head under this validation is on record",
                }
            ],
        }
        result = cli("bench", "grade", "b1", "--suite", ready, "--host", "--json")
        assert result.code == 1
        assert json.loads(result.out)["refused"] == ["updraft-prod#j1"]
        assert "not recorded: updraft-prod#j1: a different grade" in result.err

    def test_many_grades_are_sent_in_batches_the_stack_accepts(self, monkeypatch):
        monkeypatch.setattr(bench_grading, "MAX_GRADES_PER_REQUEST", 2)
        batches = bench_grading._batches([{"job": str(n)} for n in range(5)])
        assert [len(b) for b in batches] == [2, 2, 1]

    def test_nothing_new_to_grade_records_nothing(self, repos, world, ready):
        head = repos.head("first\nsecond\n")
        done = {
            "status": "passed",
            "sha": repos.hidden,
            "head_sha": head,
            "validation": key_of(ready),
        }
        world.reports = [report_of({"flash": [trial("j1", head, hidden_tests=done)]})]
        result = cli("bench", "grade", "b1", "--suite", ready, "--host")
        assert result.code == 0 and puts(world) == [] and result.out == ""

    def test_a_changed_command_grades_every_team_again(self, repos, write, world, ready):
        """The hidden commit is the same; the command changed and was validated again. A
        grade made under the old validation is stale for every team, however it reads."""
        head = repos.head("first\nsecond\n")
        old = key_of(ready)
        spec = repos.suite()
        spec["tasks"][0]["hidden_tests"]["command"] = "sh hidden/check.sh # v2"
        path = write(spec)
        assert cli("bench", "validate", "--suite", path, "--repeats", "1").code == 0
        new = key_of(path)
        assert new != old
        before = {"status": "passed", "sha": repos.hidden, "head_sha": head, "validation": old}
        after = {**before, "validation": new}
        # A regrade that was interrupted: flash is on the new validation, baseline is not.
        world.reports = [
            report_of(
                {
                    "flash": [trial("j1", head, hidden_tests=after)],
                    "baseline": [trial("j2", head, hidden_tests=before)],
                }
            )
        ]
        result = cli("bench", "grade", "b1", "--suite", path, "--host", "--json")
        assert result.code == 0, result.err
        document = json.loads(result.out)
        assert document["already_graded"] == 1
        assert [row["job"] for row in document["grades"]] == ["updraft-prod#j2"]
        assert document["grades"][0]["validation"] == new
        assert gradings(world)[0]["tasks"][0]["validation"] == new

    def test_a_head_that_cannot_be_fetched_is_an_error_not_a_failure(self, repos, world, ready):
        world.reports = [report_of({"flash": [trial("j1", "7" * 40)]})]
        result = cli("bench", "grade", "b1", "--suite", ready, "--host", "--json")
        assert result.code == 1
        row = json.loads(result.out)["grades"][0]
        assert row["status"] == "error" and "git fetch failed" in row["error"]
        assert "1 could not be graded" in result.err
        assert puts(world)[0]["grades"][0]["hidden_tests"]["status"] == "error"

    def test_a_head_only_its_pull_request_names_is_fetched_from_it(
        self, repos, world, ready, monkeypatch
    ):
        head = repos.head("first\nsecond\n", 7)
        real = bench_grading._fetch

        def by_ref_only(directory, url, *refspecs):
            if refspecs[0].startswith(f"+{head}:"):
                raise bench_grading._StepError("git fetch failed: not our ref")
            real(directory, url, *refspecs)

        monkeypatch.setattr(bench_grading, "_fetch", by_ref_only)
        world.reports = [report_of({"flash": [trial("j1", head, 7), trial("j2", head, trial=2)]})]
        result = cli("bench", "grade", "b1", "--suite", ready, "--host", "--json")
        rows = json.loads(result.out)["grades"]
        assert rows[0]["status"] == "passed"
        # Without a pull request there is nothing else to fetch it by.
        assert rows[1]["status"] == "error" and "not our ref" in rows[1]["error"]

    def test_a_pull_request_that_moved_is_not_graded(self, repos, world, ready, monkeypatch):
        old = repos.head("first\nsecond\n")
        repos.head("first\n", 7)
        real = bench_grading._fetch

        def by_ref_only(directory, url, *refspecs):
            if refspecs[0].startswith(f"+{old}:"):
                raise bench_grading._StepError("git fetch failed: not our ref")
            real(directory, url, *refspecs)

        monkeypatch.setattr(bench_grading, "_fetch", by_ref_only)
        world.reports = [report_of({"flash": [trial("j1", old, 7)]})]
        result = cli("bench", "grade", "b1", "--suite", ready, "--host", "--json")
        row = json.loads(result.out)["grades"][0]
        assert row["status"] == "error" and "moved after the job finished" in row["error"]

    def test_a_grader_that_cannot_run_is_an_error_with_its_reason(self, repos, write, world):
        spec = repos.suite()
        spec["tasks"][0]["hidden_tests"]["command"] = (
            EMIT + "test -e hidden/check.sh && grep -q first app.txt && exit 127; emit 0 1; exit 1"
        )
        path = write(without(spec, "faults"))
        assert cli("bench", "validate", "--suite", path, "--repeats", "1").code == 1
        # Validated another way: record it by hand so the grader's own error path runs.
        suite = bench.load_suite(Path(path))
        bench_grading._atomic_write(
            bench_grading.validated_path(),
            {bench_grading.validation_key(suite, suite.tasks[0]): {"status": "ok"}},
        )
        world.reports = [report_of({"flash": [trial("j1", repos.head("first\nsecond\n"))]})]
        result = cli("bench", "grade", "b1", "--suite", path, "--host", "--json")
        row = json.loads(result.out)["grades"][0]
        assert (
            row["status"] == "error"
            and "could not run on the job's head (exit 127)" in row["error"]
        )

    def test_entrant_code_runs_in_the_container_by_default(self, repos, write, world, runtime):
        spec = repos.suite()
        spec["grading"]["image"] = "node:22"
        path = write(spec)
        assert cli("bench", "validate", "--suite", path, "--repeats", "1").code == 0
        runtime.write_text("", encoding="utf-8")
        world.reports = [report_of({"flash": [trial("j1", repos.head("first\nsecond\n"))]})]
        result = cli("bench", "grade", "b1", "--suite", path, "--json")
        assert result.code == 0, result.err
        assert "node:22" in runtime.read_text(encoding="utf-8")
        evidence = json.loads(bench_grading.grades_path("b1").read_text(encoding="utf-8"))
        assert evidence["updraft-prod#j1"]["image"] == "node:22"

    def test_without_an_image_entrant_code_runs_only_when_asked(self, repos, world, ready):
        world.reports = [report_of({"flash": [trial("j1", repos.head("first\n"))]})]
        result = cli("bench", "grade", "b1", "--suite", ready)
        assert result.code == 2 and "pass --host" in result.err
        assert world.harness == []

    def test_unvalidated_hidden_tests_are_not_used_to_grade(self, repos, write, world):
        result = cli("bench", "grade", "b1", "--suite", write(repos.suite()), "--host")
        assert result.code == 2 and "hidden tests not validated for t1" in result.err
        assert world.harness == []

    def test_a_suite_with_nothing_to_grade_or_an_unknown_task_is_refused(self, repos, write, ready):
        plain = without(repos.suite(), "base", "reference", "faults", "hidden_tests")
        nothing = cli("bench", "grade", "b1", "--suite", write(plain), "--host")
        assert nothing.code == 2 and "no task has hidden_tests" in nothing.err
        assert cli("bench", "grade", "b1", "--suite", ready, "--task", "nope").code == 2

    def test_a_benchmark_nothing_has_reported_cannot_be_graded(self, repos, world, ready):
        world.reports = [404]
        result = cli("bench", "grade", "b1", "--suite", ready, "--host")
        assert result.code == 1 and "has reported yet" in result.err

    def test_unreadable_evidence_starts_again(self, repos):
        self._unreadable_evidence(repos)

    @pytest.mark.parametrize(
        ("runner", "reason"),
        [
            # The script the command runs is the pull request's own. It skips the suite...
            ("exit 0\n", "no_report"),
            ("echo '2 passed, 0 failed'; echo '# pass 2'; exit 0\n", "no_report"),
            # ...or writes a green report of the pinned size, without the hidden tests...
            (EMIT + "emit 2 0\n", "tests_differ"),
            # ...or runs fewer of them.
            (
                'printf \'<testsuites><testsuite><testcase classname="hidden" name="first"/>'
                "</testsuite></testsuites>' > report.xml\n",
                "tests_missing",
            ),
        ],
    )
    def test_a_submission_that_fakes_the_test_run_does_not_pass(
        self, tmp_path, monkeypatch, write, world, runner, reason
    ):
        """The suite runs the hidden tests through a script in the repository that it does
        not overlay, in a way the suite check does not see through. A submission that
        rewrites the script still cannot make its head pass by skipping the tests or
        reporting others: a pass is the validated test cases, in a report."""
        honest = "sh hidden/check.sh\n"
        repos = Repos(tmp_path / "scripted", base_files={"run-tests.sh": honest})
        monkeypatch.setattr(bench_grading, "repository_url", lambda repository: str(repos.bench))
        spec = repos.suite()
        spec["tasks"][0]["hidden_tests"]["command"] = "cat run-tests.sh | sh"
        path = write(spec)
        assert cli("bench", "validate", "--suite", path, "--repeats", "1").code == 0
        # The code is wrong (one line of two) and the runner is replaced.
        cheat = repos.head("first\n", files={"run-tests.sh": runner})
        fair = repos.head("first\nsecond\n")
        world.reports = [
            report_of({"flash": [trial("j1", cheat)], "baseline": [trial("j2", fair)]})
        ]
        result = cli("bench", "grade", "b1", "--suite", path, "--host", "--json")
        assert result.code == 0, result.err
        by_job = {row["job"]: row for row in json.loads(result.out)["grades"]}
        assert by_job["updraft-prod#j1"]["status"] == "failed"
        assert by_job["updraft-prod#j1"]["reason"] == reason
        assert by_job["updraft-prod#j2"]["status"] == "passed"
        sent = {g["job"]: g["hidden_tests"] for g in puts(world)[0]["grades"]}
        assert sent["updraft-prod#j1"]["reason"] == reason
        assert "t1 x flash #1: failed" in result.err and reason in result.err

    def test_a_suite_that_starts_from_the_submissions_own_script_is_refused(self, repos, write):
        """`sh run-tests.sh`, with run-tests.sh left to the pull request: the submission
        would decide what the hidden tests' run is, so the suite is not accepted at all."""
        spec = repos.suite()
        spec["tasks"][0]["hidden_tests"]["command"] = "sh run-tests.sh"
        result = cli("bench", "validate", "--suite", write(spec))
        assert result.code == 2
        assert "it runs run-tests.sh, which the checkout under test defines" in result.err

    def test_a_report_directory_linked_out_of_the_checkout_is_never_touched(
        self, tmp_path, monkeypatch, write, world
    ):
        """The report is at reports/report.xml, and the pull request makes `reports` a link
        to a directory elsewhere on this machine, holding a green report. Nothing there is
        removed or read, the command is not run, and the job is not graded."""
        green = (
            '<testsuites><testsuite><testcase classname="hidden" name="first"/>'
            '<testcase classname="hidden" name="second"/></testsuite></testsuites>'
        )
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        (outside / "report.xml").write_text(green, encoding="utf-8")
        (outside / "keep.txt").write_text("keep", encoding="utf-8")
        check = "mkdir -p reports\n" + CHECK.replace("> report.xml", "> reports/report.xml")
        repos = Repos(tmp_path / "linked", check=check)
        monkeypatch.setattr(bench_grading, "repository_url", lambda repository: str(repos.bench))
        spec = repos.suite()
        spec["tasks"][0]["hidden_tests"]["report"] = "reports/report.xml"
        path = write(spec)
        assert cli("bench", "validate", "--suite", path, "--repeats", "1").code == 0

        git(repos.bench, "checkout", "-q", "--detach", repos.base)
        (repos.bench / "reports").symlink_to(outside, target_is_directory=True)
        cheat = commit(repos.bench, {"app.txt": "first\n"}, "linked reports")
        git(repos.bench, "checkout", "-q", "main")
        world.reports = [report_of({"flash": [trial("j1", cheat)]})]
        result = cli("bench", "grade", "b1", "--suite", path, "--host", "--json")
        assert result.code == 1, result.err
        row = json.loads(result.out)["grades"][0]
        assert (row["status"], row["reason"]) == ("error", "unsafe_report_path")
        assert "leaves the checkout" in row["error"] and "was not run" in row["error"]
        assert (outside / "report.xml").read_text(encoding="utf-8") == green
        assert sorted(p.name for p in outside.iterdir()) == ["keep.txt", "report.xml"]

    def test_a_runner_the_hidden_commit_supplies_is_the_one_that_runs(
        self, tmp_path, monkeypatch, write, world
    ):
        """With the runner script among the overlaid paths, the submission's own never
        runs: its head is graded by the real tests."""
        honest = "sh hidden/check.sh\n"
        repos = Repos(tmp_path / "scripted", base_files={"run-tests.sh": honest})
        monkeypatch.setattr(bench_grading, "repository_url", lambda repository: str(repos.bench))
        spec = repos.suite()
        hidden = spec["tasks"][0]["hidden_tests"]
        hidden["sha"] = repos.tests(CHECK, HIDDEN_REF, files={"run-tests.sh": honest})
        hidden["command"] = "sh run-tests.sh"
        hidden["paths"] = ["hidden/", "run-tests.sh"]
        path = write(spec)
        assert cli("bench", "validate", "--suite", path, "--repeats", "1").code == 0
        cheat = repos.head("first\n", files={"run-tests.sh": EMIT + "emit 2 0\n"})
        world.reports = [report_of({"flash": [trial("j1", cheat)]})]
        result = cli("bench", "grade", "b1", "--suite", path, "--host", "--json")
        row = json.loads(result.out)["grades"][0]
        assert row["status"] == "failed" and "reason" not in row
        assert (row["passed"], row["failed"], row["total"]) == (1, 1, 2)

    def _unreadable_evidence(self, repos):
        path = bench_grading.grades_path("b1")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("[1]", encoding="utf-8")
        assert bench_grading._load_grades("b1") == {}
        path.write_text("{", encoding="utf-8")
        assert bench_grading._load_grades("b1") == {}


# --------------------------------------------------------------------------- #
# What can go wrong underneath
# --------------------------------------------------------------------------- #


class TestEdges:
    def test_git_missing_or_stuck_is_said_plainly(self, tmp_path, monkeypatch):
        def missing(*args, **kwargs):
            raise FileNotFoundError("git")

        monkeypatch.setattr(bench_grading.subprocess, "run", missing)
        with pytest.raises(Exception) as caught:
            bench_grading._git(tmp_path, "init")
        assert "hidden tests need `git`" in str(caught.value)

        def stuck(*args, **kwargs):
            raise subprocess.TimeoutExpired("git", 1)

        monkeypatch.setattr(bench_grading.subprocess, "run", stuck)
        with pytest.raises(bench_grading._StepError) as timed_out:
            bench_grading._git(tmp_path, "fetch")
        assert "git fetch timed out" in str(timed_out.value)

    def test_a_benchmark_repository_that_cannot_be_listed_is_an_error(self, tmp_path):
        with pytest.raises(bench_grading._StepError) as caught:
            bench_grading.retrievable(str(tmp_path / "nowhere"), ["refs/nimbus/hidden/x"])
        assert "git ls-remote failed" in str(caught.value)

    def test_a_fault_the_command_cannot_run_on_is_an_error(self, repos, write):
        check = (
            EMIT + "grep -q second app.txt && { emit 2 0; exit 0; }\n"
            "grep -q first app.txt && exit 127\n"
            "emit 0 2; exit 1\n"
        )
        spec = repos.suite()
        spec["tasks"][0]["hidden_tests"]["sha"] = repos.tests(check, HIDDEN_REF)
        result = cli("bench", "validate", "--suite", write(spec), "--json", "--repeats", "1")
        assert result.code == 1
        task = validated(result)
        assert task["status"] == "error"
        assert f"could not run on fault {FAULT_REF} (exit 127)" in task["error"]

    def test_the_report_is_only_ever_reached_inside_the_checkout(self, tmp_path):
        checkout, outside = tmp_path / "checkout", tmp_path / "outside"
        (checkout / "out").mkdir(parents=True)
        outside.mkdir()
        (outside / "r.xml").write_text("<testsuites/>", encoding="utf-8")
        # Nothing there yet, or no such directory: nothing to clear, no report.
        for relative in ("out/r.xml", "missing/deep/r.xml"):
            bench_grading._clear_report(checkout, relative)
            assert bench_grading._read_report(checkout, relative) is None
        # A report, or a whole directory in its place, is cleared.
        (checkout / "out" / "r.xml").write_text("<testsuites/>", encoding="utf-8")
        assert bench_grading._read_report(checkout, "out/r.xml").total == 0
        bench_grading._clear_report(checkout, "out/r.xml")
        (checkout / "out" / "r.xml").mkdir()
        (checkout / "out" / "r.xml" / "inner").write_text("x", encoding="utf-8")
        bench_grading._clear_report(checkout, "out/r.xml")
        assert list((checkout / "out").iterdir()) == []
        # A link to a file is removed as a link; its target stays.
        (checkout / "out" / "r.xml").symlink_to(outside / "r.xml")
        assert bench_grading._read_report(checkout, "out/r.xml") == hidden_tests.UNREADABLE
        bench_grading._clear_report(checkout, "out/r.xml")
        assert (outside / "r.xml").exists() and not (checkout / "out" / "r.xml").is_symlink()
        # A directory of the path that is a link, or a file, is never walked through.
        (checkout / "linked").symlink_to(outside, target_is_directory=True)
        (checkout / "file").write_text("x", encoding="utf-8")
        for relative in ("linked/r.xml", "file/r.xml", "linked/deeper/r.xml"):
            with pytest.raises(bench_grading._UnsafePathError):
                bench_grading._clear_report(checkout, relative)
            assert bench_grading._read_report(checkout, relative) == hidden_tests.UNREADABLE
        assert (outside / "r.xml").read_text(encoding="utf-8") == "<testsuites/>"

    def test_a_report_that_cannot_be_cleared_stops_the_run(self, tmp_path, monkeypatch):
        """Reading on would take whatever was left there for the command's own report."""
        (tmp_path / "report.xml").write_text("<testsuites/>", encoding="utf-8")

        def refuse(*args, **kwargs):
            raise PermissionError("read-only")

        monkeypatch.setattr(bench_grading.os, "unlink", refuse)
        spec = {"command": "touch ran", "report": "report.xml", "expected_total": 1}
        run = bench_grading.run_command(spec, tmp_path, 30)
        assert (run["status"], run["reason"]) == ("error", "unsafe_report_path")
        assert not (tmp_path / "ran").exists()

    def test_a_record_that_cannot_be_written_leaves_no_partial_file(self, tmp_path, monkeypatch):
        def broken(*args, **kwargs):
            raise RuntimeError("disk full")

        monkeypatch.setattr(bench_grading.json, "dump", broken)
        target = tmp_path / "records" / "x.json"
        with pytest.raises(RuntimeError):
            bench_grading._atomic_write(target, {"a": 1})
        assert list(target.parent.iterdir()) == []


# --------------------------------------------------------------------------- #
# Freeze commits (`fixture_source`)
# --------------------------------------------------------------------------- #

#: The reference rewrites base's one line as two; the first fault is incremental (a diff of
#: the reference), the second full (a diff of base).
REFERENCE_PATCH = """\
diff --git a/app.txt b/app.txt
--- a/app.txt
+++ b/app.txt
@@ -1 +1,2 @@
-nothing
+first
+second
"""
INCREMENTAL = """\
diff --git a/app.txt b/app.txt
--- a/app.txt
+++ b/app.txt
@@ -1,2 +1 @@
 first
-second
"""
WHOLE = """\
diff --git a/app.txt b/app.txt
--- a/app.txt
+++ b/app.txt
@@ -1 +1 @@
-nothing
+second
"""
#: Applies to base and to the reference alike.
EITHER = """\
diff --git a/extra.txt b/extra.txt
new file mode 100644
--- /dev/null
+++ b/extra.txt
@@ -0,0 +1 @@
+harmless
"""
CASE = "cases/t1"


def freeze(repos: Repos, **files: str | None) -> str:
    """A freeze commit of the grading remote holding the case; ``files`` by path in it
    (``None`` leaves one out)."""
    case: dict[str, str | None] = {
        "hidden/hidden/check.sh": CHECK,
        "reference.patch": REFERENCE_PATCH,
        "faults/incremental.patch": INCREMENTAL,
        "faults/whole.patch": WHOLE,
        "case.yaml": "id: t1\n",
        **files,
    }
    git(repos.grading, "checkout", "-q", "--orphan", "freeze")
    git(repos.grading, "rm", "-rfq", "--ignore-unmatch", ".")
    kept = {
        os.path.normpath(f"{CASE}/{path}"): text for path, text in case.items() if text is not None
    }
    sha = commit(repos.grading, kept, "freeze")
    git(repos.grading, "checkout", "-q", "--detach")
    git(repos.grading, "branch", "-qD", "freeze")
    git(repos.grading, "update-ref", "refs/heads/freeze-v1", sha)
    return sha


def sourced(repos: Repos, sha: str) -> dict[str, Any]:
    """The suite with its task's fixture taken from the freeze commit alone."""
    spec = without(repos.suite(), "reference", "faults")
    task = spec["tasks"][0]
    task["fixture_source"] = {"repo": str(repos.grading), "commit": sha, "case_path": CASE}
    task["hidden_tests"] = {
        "command": "sh hidden/check.sh",
        "report": REPORT,
        "expected_total": 2,
    }
    return {key: value for key, value in spec.items() if key != "grading"}


def check(path: str):
    return cli("bench", "validate", "--suite", path, "--json", "--repeats", "1")


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class TestFreezeCommit:
    def test_a_case_is_validated_from_the_freeze_commit(self, repos, write):
        sha = freeze(repos)
        path = write(sourced(repos, sha))
        result = check(path)
        assert result.code == 0, result.err
        task = validated(result)
        assert task["status"] == "ok"
        assert task["base_runs"][0]["failed_known"] == 2
        assert task["reference_runs"][0]["passed"] == 2
        assert [(f["fault"], f["status"], f["fault_semantics"]) for f in task["faults"]] == [
            ("faults/incremental.patch", "failed", "reference+fault"),
            ("faults/whole.patch", "failed", "base+fault"),
        ]
        # Each fault is its own broken tree: one line of the two is missing, not both.
        assert [f["failed"] for f in task["faults"]] == [1, 1]
        assert task["sha"] == sha and task["ref"] == f"{sha}:{CASE}/hidden"
        assert task["isolation"] == {"separate_remote": True, "checked": [sha], "exposed": []}
        assert task["identity"]["fixture_source"] == {
            "repo": str(repos.grading),
            "commit": sha,
            "case_path": CASE,
        }
        assert task["identity"]["files"] == {
            "hidden/hidden/check.sh": sha256(CHECK),
            "reference.patch": sha256(REFERENCE_PATCH),
            "faults/incremental.patch": sha256(INCREMENTAL),
            "faults/whole.patch": sha256(WHOLE),
        }
        assert bench_grading.unvalidated_tasks(bench.load_suite(Path(path))) == []

        # The patched commits are the same on every machine and run.
        again = validated(check(path))
        assert again["reference_sha"] == task["reference_sha"]
        assert [f["sha"] for f in again["faults"]] == [f["sha"] for f in task["faults"]]

        # What it printed is evidence the stack takes for the same fixture, unread there.
        image = "node:22@sha256:" + "0" * 64
        sandbox = {"runtime": "docker", "image": image, "network": "none"}
        entry = {**task, "image": image, "identity": {**task["identity"], "sandbox": sandbox}}
        entry["key"] = fixtures.key_of(entry["identity"])
        expected = fixtures.identity(
            "owner/benchmark-repo",
            bench.load_suite(Path(path)).tasks[0],
            {"remote": str(repos.grading), "image": image},
        )
        evidence = fixtures.ValidationEvidence.model_validate(
            {**entry, "validated_at": "2026-12-22T00:00:00Z", "validated_by": "x"}
        )
        assert fixtures.validation_problems(evidence, expected) == []

    def test_a_fault_that_applies_to_both_trees_is_refused_as_ambiguous(self, repos, write):
        path = write(sourced(repos, freeze(repos, **{"faults/either.patch": EITHER})))
        result = check(path)
        task = validated(result)
        assert result.code == 1 and task["status"] == "patch_failed"
        assert f"ambiguous fault patch: {CASE}/faults/either.patch" in task["error"]
        assert task["faults"] == [] and "ambiguous" in result.err
        assert bench_grading.unvalidated_tasks(bench.load_suite(Path(path))) == ["t1"]

    def test_a_fault_that_applies_to_neither_tree_carries_both_apply_errors(self, repos, write):
        bad = WHOLE.replace("-nothing", "-something else")
        error = validated(
            check(write(sourced(repos, freeze(repos, **{"faults/whole.patch": bad}))))
        )["error"]
        assert "does not apply to base: " in error
        assert "does not apply to base with reference.patch: " in error
        assert error.count("app.txt: patch does not apply") == 2

    @pytest.mark.parametrize(
        ("patch", "text"),
        [
            ("reference.patch", REFERENCE_PATCH.replace("-nothing", "-something else")),
            ("reference.patch", ""),
            ("faults/whole.patch", WHOLE.replace("-nothing", "-something else")),
            ("faults/whole.patch", "not a patch\n"),
        ],
    )
    def test_a_patch_that_does_not_apply_fails_validation_by_name(self, repos, write, patch, text):
        path = write(sourced(repos, freeze(repos, **{patch: text})))
        result = check(path)
        task = validated(result)
        assert result.code == 1 and task["status"] == "patch_failed" and task["ok"] is False
        assert f"{CASE}/{patch} does not apply to base" in task["error"]
        assert f"{CASE}/{patch}" in result.err
        assert task["base_runs"] == [] and task["faults"] == []
        assert bench_grading.unvalidated_tasks(bench.load_suite(Path(path))) == ["t1"]

    @pytest.mark.parametrize(
        ("files", "problem"),
        [
            ({"hidden/hidden/check.sh": None}, "has no hidden/ files"),
            ({"reference.patch": None}, "has no reference.patch"),
            (
                {"hidden/hidden/check.sh": None, "hidden/other.sh": CHECK},
                "it runs hidden/check.sh, which the checkout under test defines",
            ),
        ],
    )
    def test_an_incomplete_case_is_an_error(self, repos, write, files, problem):
        result = check(write(sourced(repos, freeze(repos, **files))))
        task = validated(result)
        assert result.code == 1 and task["status"] == "error" and problem in task["error"]

    def test_a_missing_case_directory_is_an_error(self, repos, write):
        spec = sourced(repos, freeze(repos))
        spec["tasks"][0]["fixture_source"]["case_path"] = "cases/t2"
        assert "has no directory cases/t2" in validated(check(write(spec)))["error"]

    def test_another_freeze_commit_is_unvalidated(self, repos, write):
        path = write(sourced(repos, freeze(repos)))
        assert check(path).code == 0
        changed = freeze(repos, **{"hidden/hidden/check.sh": CHECK + "# v2\n"})
        path = write(sourced(repos, changed))
        assert bench_grading.unvalidated_tasks(bench.load_suite(Path(path))) == ["t1"]
        result = cli("bench", "grade", "b1", "--suite", path, "--host")
        assert result.code == 2 and "not validated for t1" in result.err

    def test_a_freeze_commit_entrants_can_fetch_is_exposed(self, repos, write):
        sha = freeze(repos)
        git(repos.bench, "fetch", "-q", str(repos.grading), sha)
        task = validated(check(write(sourced(repos, sha))))
        assert task["status"] == "exposed" and task["isolation"]["exposed"] == [sha]

    def test_the_benchmark_repository_is_no_place_for_a_freeze_commit(self, repos, write):
        sha = freeze(repos)
        git(repos.bench, "fetch", "-q", str(repos.grading), sha)
        spec = sourced(repos, sha)
        spec["tasks"][0]["fixture_source"]["repo"] = str(repos.bench)
        assert validated(check(write(spec)))["status"] == "not_isolated"

    def test_heads_are_graded_with_the_case(self, repos, world, write):
        sha = freeze(repos)
        path = write(sourced(repos, sha))
        assert check(path).code == 0
        good, bad = repos.head("first\nsecond\n", 7), repos.head("first\n", 8)
        jobs = {"flash": [trial("j1", good, 7)], "baseline": [trial("j2", bad, 8)]}
        world.reports = [report_of(jobs)]
        result = cli("bench", "grade", "b1", "--suite", path, "--host", "--json")
        assert result.code == 0, result.err
        (sent,) = puts(world)
        grades = [entry["hidden_tests"] for entry in sent["grades"]]
        assert [grade["status"] for grade in grades] == ["passed", "failed"]
        assert {grade["sha"] for grade in grades} == {sha}
        assert {grade["validation"] for grade in grades} == {key_of(path)}
        assert gradings(world)[0]["tasks"][0]["sha"] == sha

    @pytest.mark.parametrize("source", ["freeze", "ref"])
    def test_entrant_code_can_read_no_fixture_but_its_own_hidden_files(
        self, repos, world, write, runtime, tmp_path, monkeypatch, source
    ):
        """The entrant's code dumps every file and git object it is given, the container's
        one mount, and lists the temporary directory beside it (what --host would show)."""
        temporary = tmp_path / "tmp"
        temporary.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(temporary))
        dump = tmp_path / "dump"
        probed = CHECK + "if [ -f probe.sh ]; then sh probe.sh; fi\n"
        if source == "freeze":
            sha = freeze(
                repos,
                **{
                    "hidden/hidden/check.sh": probed,
                    "../t2/hidden/other.sh": "SENTINEL-OTHER-CASE\n",
                    "reference.patch": "SENTINEL-REFERENCE\n" + REFERENCE_PATCH,
                    "faults/whole.patch": "SENTINEL-FAULT\n" + WHOLE,
                },
            )
            spec = sourced(repos, sha)
        else:
            sha = repos.tests(probed, HIDDEN_REF, {"unlisted.sh": "SENTINEL-UNLISTED\n"})
            spec = repos.suite()
            spec["tasks"][0]["hidden_tests"]["sha"] = sha
        spec["grading"] = {"remote": str(repos.grading), "image": "node:22"}
        path = write(spec)
        assert check(path).code == 0
        probe = (
            f"{{ git cat-file --batch-all-objects --batch; find . -type f -exec cat {{}} +; "
            f"git for-each-ref; ls {temporary}; }} > {dump} 2>&1\n"
        )
        head = repos.head("first\nsecond\n", 7, {"probe.sh": probe})
        world.reports = [report_of({"flash": [trial("j1", head, 7)]})]
        runtime.write_text("", encoding="utf-8")
        result = cli("bench", "grade", "b1", "--suite", path, "--json")
        assert result.code == 0, result.err
        assert json.loads(result.out)["grades"][0]["status"] == "passed"

        # The one mount is the workspace, and all of it was dumped.
        words = runtime.read_text(encoding="utf-8").split()
        assert words.count("--volume") == 1
        mounted = words[words.index("--volume") + 1].removesuffix(":/work")
        assert Path(mounted).name.startswith("nimbus-bench-workspace-")
        seen = dump.read_bytes().decode(errors="replace")
        assert "probe.sh" in seen and 'classname="hidden"' in seen  # its own hidden file
        assert "SENTINEL" not in seen
        assert sha not in seen and str(repos.grading) not in seen
        assert "nimbus-bench-grade-" not in seen
        assert list(temporary.iterdir()) == []

    def test_files_other_than_the_validated_ones_grade_nothing(self, repos, world, write):
        path = write(sourced(repos, freeze(repos)))
        assert check(path).code == 0
        records = bench_grading.load_validated()
        records[key_of(path)]["identity"]["files"]["reference.patch"] = "0" * 64
        bench_grading.validated_path().write_text(json.dumps(records), encoding="utf-8")
        world.reports = [report_of({"flash": [trial("j1", repos.head("first\nsecond\n", 7), 7)]})]
        result = cli("bench", "grade", "b1", "--suite", path, "--host")
        assert result.code == 1 and "their hashes differ" in result.err

    @pytest.mark.parametrize(
        ("change", "problem"),
        [
            ({"reference": REFERENCE_REF}, "tasks[0].reference: not with fixture_source"),
            ({"faults": [FAULT_REF]}, "tasks[0].faults: not with fixture_source"),
            ({"hidden_tests": {"ref": HIDDEN_REF}}, "hidden_tests.ref: not with fixture_source"),
            ({"hidden_tests": None}, "fixture_source: only a task with hidden_tests"),
            ({"fixture_source": {"commit": "main"}}, "fixture_source.commit"),
            ({"fixture_source": {"repo": "owner/grading"}}, "fixture_source.repo"),
            ({"fixture_source": {"case_path": "../x"}}, "fixture_source.case_path"),
        ],
    )
    def test_problems_are_named(self, repos, change, problem):
        spec = sourced(repos, "a" * 40)
        task = {**spec["tasks"][0], **change}
        with pytest.raises(bench.BenchSuiteError) as caught:
            bench.parse_suite({**spec, "tasks": [task]})
        assert problem in str(caught.value)


def test_a_repository_that_cannot_be_reached_is_not_called_isolated(tmp_path):
    with pytest.raises(bench_grading._StepError, match="ls-remote"):
        bench_grading.retrievable(str(tmp_path / "nowhere"), ["a" * 40])
