"""The gates of ``validate_bench`` and the runs of ``grade_bench`` (nimbus.cli.bench_grading).

The benchmark repository is a real git repository in the test's own directory, the fixture is
a stored one's files, and the hidden tests are a shell script, so every git step and gate runs
for real.
"""

from __future__ import annotations

import base64
import hashlib
import os
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest

from nimbus.agentjobs import hidden_tests
from nimbus.agentjobs.fixture_store import fixture_id
from nimbus.cli import bench, bench_grading
from tests.test_cli_bench import KEY, UPDRAFT

IMAGE = "node:22@sha256:" + "0" * 64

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


def file(text: str | bytes, executable: bool = False) -> dict[str, Any]:
    data = text.encode() if isinstance(text, str) else text
    return {"content": base64.b64encode(data).decode(), "executable": executable}


def case(**changes: Any) -> dict[str, Any]:
    """A fixture's files as they are uploaded; ``None`` leaves one out."""
    files = {
        "hidden/hidden/check.sh": file(CHECK),
        "reference.patch": file(REFERENCE_PATCH),
        "faults/incremental.patch": file(INCREMENTAL),
        "faults/whole.patch": file(WHOLE),
        **changes,
    }
    return {path: found for path, found in files.items() if found is not None}


class Repos:
    """The benchmark repository: ``base`` and the entrants' heads."""

    def __init__(self, root: Path, base_files: dict[str, str] | None = None) -> None:
        self.bench = new_repo(root / "bench")
        self.base = commit(self.bench, {"app.txt": "nothing\n", **(base_files or {})}, "base")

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


@pytest.fixture
def repos(tmp_path, monkeypatch) -> Repos:
    found = Repos(tmp_path / "repos")
    monkeypatch.setattr(bench_grading, "repository_url", lambda repository: str(found.bench))
    return found


def task_of(repos: Repos, files: dict[str, Any], **hidden: Any) -> dict[str, Any]:
    return {
        "id": "t1",
        "issue": 14,
        "base": repos.base,
        "stored_fixture": fixture_id(files),
        "hidden_tests": {
            "command": "sh hidden/check.sh",
            "report": REPORT,
            "expected_total": 2,
            **hidden,
        },
    }


def suite_of(task: dict[str, Any]) -> bench.Suite:
    return bench.Suite(
        url="",
        repository="owner/benchmark-repo",
        workflow="",
        actor="",
        teams=[],
        tasks=[task],
        grading={"image": IMAGE},
    )


def check(
    repos: Repos,
    script: str | None = None,
    *,
    repeats: int = 1,
    timeout: float = 60,
    sandbox: dict[str, str] | None = None,
    hidden: dict[str, Any] | None = None,
    **files: str | None,
) -> dict[str, Any]:
    """Qualify a case: the usual one but for its ``script`` (hidden/check.sh) and ``files``."""
    if script is not None:
        files["hidden/hidden/check.sh"] = script
    given = case(**{path: None if text is None else file(text) for path, text in files.items()})
    task = task_of(repos, given, **(hidden or {}))
    return bench_grading.validate_task(
        suite_of(task), task, timeout, repeats, sandbox, stored=given
    )


def grade(
    repos: Repos,
    head: str,
    pull_request: int | None = None,
    *,
    files: dict[str, Any] | None = None,
    sandbox: dict[str, str] | None = None,
    validated: dict[str, Any] | None = None,
    **hidden: Any,
) -> dict[str, Any]:
    """Validate a case, then run it over an entrant's head."""
    given = files or case()
    task = task_of(repos, given, **hidden)
    suite = suite_of(task)
    ok = validated or bench_grading.validate_task(suite, task, 60, 1, sandbox, stored=given)
    assert ok["status"] == "ok", ok["error"]
    return bench_grading.grade_head(
        suite,
        task,
        head,
        pull_request,
        60,
        sandbox,
        ok["tests_digest"],
        ok["identity"]["files"],
        stored=given,
    )


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# --------------------------------------------------------------------------- #
# The suite file
# --------------------------------------------------------------------------- #


class TestSuite:
    def spec(self, **task: Any) -> dict[str, Any]:
        return {
            "updraft": {"url": UPDRAFT, "api_key": KEY},
            "repository": "owner/benchmark-repo",
            "workflow": "implement",
            "actor": "octocat",
            "teams": ["flash", "baseline"],
            "tasks": [{"id": "t1", "issue": 14, **task}],
        }

    def test_a_task_may_pin_its_base(self):
        assert bench.parse_suite(self.spec()).tasks == [{"id": "t1", "issue": 14, "tags": []}]
        assert bench.parse_suite(self.spec(base="a" * 40)).tasks[0]["base"] == "a" * 40
        with pytest.raises(bench.BenchSuiteError, match="expected the full commit SHA"):
            bench.parse_suite(self.spec(base="main"))

    @pytest.mark.parametrize(
        "name", ["hidden_tests", "stored_fixture", "fixture_source", "reference", "faults"]
    )
    def test_hidden_tests_are_for_a_bench_on_the_stack(self, name):
        with pytest.raises(bench.BenchSuiteError) as caught:
            bench.parse_suite(self.spec(**{name: "x"}))
        said = str(caught.value)
        assert f"tasks[0].{name}: hidden tests run on the stack" in said
        assert "nimbus bench fixture push" in said and "unknown key" not in said

    def test_a_files_grading_is_refused_the_same_way(self):
        with pytest.raises(bench.BenchSuiteError) as caught:
            bench.parse_suite({**self.spec(), "grading": {"image": IMAGE}})
        assert "grading: hidden tests run on the stack" in str(caught.value)
        assert "unknown key" not in str(caught.value)


# --------------------------------------------------------------------------- #
# The gates
# --------------------------------------------------------------------------- #


class TestValidate:
    def test_a_qualified_case_is_ok_with_its_evidence(self, repos):
        found = check(repos, repeats=3)
        assert found["status"] == "ok" and found["ok"] is True and found["error"] is None
        assert [r["status"] for r in found["base_runs"]] == ["failed"] * 3
        assert [r["failed_known"] for r in found["base_runs"]] == [2] * 3
        assert [r["passed"] for r in found["reference_runs"]] == [2] * 3
        # The test cases the reference ran are kept: a graded head must run the same.
        assert found["tests_digest"] == found["reference_runs"][0]["tests_digest"]
        assert [(f["fault"], f["status"], f["fault_semantics"]) for f in found["faults"]] == [
            ("faults/incremental.patch", "failed", "reference+fault"),
            ("faults/whole.patch", "failed", "base+fault"),
        ]
        # Each fault is its own broken tree: one line of the two is missing, not both.
        assert [f["failed"] for f in found["faults"]] == [1, 1]
        assert found["isolation"]["exposed"] == []
        assert found["identity"]["files"] == {
            "hidden/hidden/check.sh": sha256(CHECK),
            "reference.patch": sha256(REFERENCE_PATCH),
            "faults/incremental.patch": sha256(INCREMENTAL),
            "faults/whole.patch": sha256(WHOLE),
        }
        public = bench_grading._public(found)
        for runs in ("base_runs", "reference_runs", "faults"):
            assert all("output_tail" not in r for r in public[runs])
        # The patched commits are the same on every machine and run.
        again = check(repos)
        assert again["reference_sha"] == found["reference_sha"]
        assert [f["sha"] for f in again["faults"]] == [f["sha"] for f in found["faults"]]

    def test_tests_that_pass_before_the_fix_grade_nothing(self, repos):
        assert check(repos, EMIT + "emit 2 0\n")["status"] == "passes_on_base"

    def test_tests_that_fail_the_known_good_solution_are_wrong(self, repos):
        found = check(repos, CHECK.replace("second", "third"))
        assert found["status"] == "fails_on_reference"
        assert "# fail 1" in found["reference_runs"][0]["output_tail"]

    def test_a_fault_the_tests_let_through_is_named(self, repos):
        found = check(repos, **{"faults/zz.patch": REFERENCE_PATCH})
        assert found["status"] == "misses_fault"
        assert [f["status"] for f in found["faults"]] == ["failed", "failed", "passed"]

    def test_a_reference_that_fails_a_test_on_a_later_repeat_is_not_ok(self, repos, tmp_path):
        counter = tmp_path / "runs"
        flaky = (
            EMIT + f"echo x >> {counter}\n"
            "grep -q first app.txt || { emit 0 1; exit 1; }\n"
            # On the reference: one failing case on its second run.
            f'[ "$(wc -l < {counter} | tr -d " ")" -lt 4 ] && emit 2 0 || {{ emit 1 1; exit 1; }}\n'
        )
        assert check(repos, flaky, repeats=3)["status"] == "fails_on_reference"

    def test_test_cases_that_change_between_repeats_are_flaky(self, repos, tmp_path):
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
        assert check(repos, flaky, repeats=3)["status"] == "flaky"

    def test_a_base_that_fails_without_running_a_hidden_test_qualifies_nothing(self, repos):
        """A broken install: the command exits 1 on base before any test runs, and passes
        on the reference. Nothing shows the hidden tests can fail."""
        found = check(
            repos,
            EMIT
            + "grep -q first app.txt || { echo stdout; echo conftest >&2; exit 1; }\nemit 2 0\n",
        )
        assert found["status"] == "error" and found["ok"] is False
        assert "left no report at report.xml on base (exit 1)" in found["error"]
        assert "the hidden tests did not run" in found["error"]
        assert bench_grading._public(found)["base_runs"][0]["output_tail"].endswith(
            "stdout\nconftest\n"
        )
        assert found["base_runs"][0]["reason"] == "no_report" and found["reference_runs"] == []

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
        self, repos, on_base, why
    ):
        """The reference passes the real hidden tests, but on base the run broke before
        any of them asserted: a collection or setup error, not a hidden test failing."""
        found = check(repos, f"grep -q first app.txt || {{ {on_base}; }}\n" + CHECK)
        assert found["status"] == "error" and why in found["error"]

    @pytest.mark.parametrize(
        ("on_fault", "why"),
        [
            ('<error message="import failed"/>', "errored on fault"),
            (
                "<failure/>",
                "no test case the reference ran failed on fault faults/incremental.patch",
            ),
        ],
    )
    def test_a_fault_that_errors_before_a_hidden_test_asserts_is_not_caught(
        self, repos, on_fault, why
    ):
        """The half-fixed fault makes the runner error, or fail a case of its own: neither
        shows a hidden test catching it."""
        broken = (
            "grep -q second app.txt || { grep -q first app.txt && { "
            'printf \'<testsuites><testsuite><testcase classname="runner" name="load">'
            f"{on_fault}</testcase></testsuite></testsuites>' > report.xml; exit 1; }}; }}\n"
        )
        found = check(repos, broken + CHECK)
        assert found["status"] == "error" and why in found["error"], found["error"]

    @pytest.mark.parametrize(
        ("code", "said"),
        [
            (1, "left no report at report.xml on fault faults/incremental.patch (exit 1)"),
            (127, "could not run on fault faults/incremental.patch (exit 127)"),
        ],
    )
    def test_a_fault_that_only_breaks_the_build_is_not_caught_by_a_test(self, repos, code, said):
        """On the half-fixed fault no hidden test failed: the tests are not shown to be
        sensitive to it."""
        script = (
            EMIT + "grep -q second app.txt && grep -q first app.txt && { emit 2 0; exit 0; }\n"
            f"grep -q first app.txt && exit {code}\n"
            "emit 0 2; exit 1\n"
        )
        found = check(repos, script)
        assert found["status"] == "error" and said in found["error"], found["error"]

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
    def test_a_base_run_that_shows_no_failing_test_is_an_error(self, repos, on_base, why):
        found = check(repos, EMIT + f"grep -q first app.txt || {{ {on_base}; }}\nemit 2 0\n")
        assert found["status"] == "error" and why in found["error"], found["error"]

    def test_a_report_the_checkout_already_held_is_never_read(self, repos):
        """A stale all-green report committed on the reference: the command writes none, so
        there is none."""
        planted = (
            "diff --git a/report.xml b/report.xml\nnew file mode 100644\n--- /dev/null\n"
            "+++ b/report.xml\n@@ -0,0 +1 @@\n"
            '+<testsuites><testsuite><testcase classname="hidden" name="first"/>'
            '<testcase classname="hidden" name="second"/></testsuite></testsuites>\n'
        )
        found = check(
            repos,
            EMIT + "grep -q first app.txt || { emit 0 2; exit 1; }\nexit 0\n",
            **{"reference.patch": REFERENCE_PATCH + planted},
        )
        assert "left no report at report.xml on reference (exit 0)" in found["error"]

    @pytest.mark.parametrize(
        ("hidden", "why"),
        [
            ({"command": "no-such-runner"}, "could not run on base (exit 127)"),
            ({"command": EMIT + "emit 0 0"}, "holds 0 test case(s)"),
            (
                {"expected_total": 3},
                "the report on reference holds 2 test case(s), 2 passed; expected_total is 3",
            ),
        ],
    )
    def test_an_error_says_why(self, repos, hidden, why):
        found = check(repos, hidden=hidden)
        assert found["status"] == "error" and why in found["error"], found["error"]

    def test_a_command_that_runs_too_long_is_stopped(self, repos):
        found = check(repos, timeout=0.3, hidden={"command": "sleep 30"})
        assert "timed out after 0.3 s on base" in found["error"]

    def test_a_fault_that_applies_to_both_trees_is_refused_as_ambiguous(self, repos):
        found = check(repos, **{"faults/either.patch": EITHER})
        assert found["status"] == "patch_failed" and found["faults"] == []
        assert "ambiguous fault patch: faults/either.patch" in found["error"]

    def test_a_fault_that_applies_to_neither_tree_carries_both_apply_errors(self, repos):
        bad = WHOLE.replace("-nothing", "-something else")
        error = check(repos, **{"faults/whole.patch": bad})["error"]
        assert "does not apply to base: " in error
        assert "does not apply to base with reference.patch: " in error
        assert error.count("app.txt: patch does not apply") == 2

    @pytest.mark.parametrize(
        ("patch", "text"),
        [
            ("reference.patch", REFERENCE_PATCH.replace("-nothing", "-something else")),
            ("reference.patch", ""),
            ("faults/whole.patch", "not a patch\n"),
        ],
    )
    def test_a_patch_that_does_not_apply_fails_validation_by_name(self, repos, patch, text):
        found = check(repos, **{patch: text})
        assert found["status"] == "patch_failed" and found["ok"] is False
        assert f"{patch} does not apply to base" in found["error"]
        assert found["base_runs"] == [] and found["faults"] == []

    @pytest.mark.parametrize(
        ("files", "problem"),
        [
            ({"hidden/hidden/check.sh": None}, "no hidden/ files"),
            ({"reference.patch": None}, "no reference.patch"),
            (
                {"hidden/hidden/check.sh": None, "hidden/other.sh": CHECK},
                "it runs hidden/check.sh, which the checkout under test defines",
            ),
        ],
    )
    def test_an_incomplete_case_is_an_error(self, repos, files, problem):
        found = check(repos, **files)
        assert found["status"] == "error" and problem in found["error"]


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


SANDBOX = {"runtime": "docker", "image": "node:22", "network": "none"}


class TestContainer:
    def test_the_command_runs_in_the_image_with_only_the_checkout(self, repos, runtime):
        found = check(repos, sandbox=SANDBOX)
        assert found["status"] == "ok" and found["image"] == "node:22"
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
# Grading
# --------------------------------------------------------------------------- #


class TestGrade:
    def test_a_head_is_graded_by_the_case(self, repos):
        good, bad = repos.head("first\nsecond\n", 7), repos.head("first\n", 8)
        assert grade(repos, good, 7)["status"] == "passed"
        found = grade(repos, bad, 8)
        assert (found["status"], found["passed"], found["failed"]) == ("failed", 1, 1)

    def test_a_head_that_cannot_be_fetched_is_an_error_not_a_failure(self, repos):
        found = grade(repos, "7" * 40)
        assert found["status"] == "error" and "git fetch failed" in found["error"]
        assert grade(repos, "7" * 40, 9)["code"] == "head_not_fetchable"

    def test_a_head_only_its_pull_request_names_is_fetched_from_it(self, repos, monkeypatch):
        head = repos.head("first\nsecond\n", 7)
        self.by_ref_only(monkeypatch, head)
        assert grade(repos, head, 7)["status"] == "passed"
        # Without a pull request there is nothing else to fetch it by.
        assert "not our ref" in grade(repos, head)["error"]

    def test_a_pull_request_that_moved_is_not_graded(self, repos, monkeypatch):
        old = repos.head("first\nsecond\n")
        repos.head("first\n", 7)
        self.by_ref_only(monkeypatch, old)
        found = grade(repos, old, 7)
        assert found["code"] == "head_moved" and "moved after the job finished" in found["error"]

    def by_ref_only(self, monkeypatch, head: str) -> None:
        real = bench_grading._fetch

        def fetch(directory, url, *refspecs):
            if refspecs[0].startswith(f"+{head}:"):
                raise bench_grading._StepError("git fetch failed: not our ref")
            real(directory, url, *refspecs)

        monkeypatch.setattr(bench_grading, "_fetch", fetch)

    def test_a_grader_that_cannot_run_is_an_error_with_its_reason(self, repos):
        head = repos.head("first\nsecond\n", files={"broken": "x"})
        files = case(**{"hidden/hidden/check.sh": file("test -e broken && exit 127\n" + CHECK)})
        found = grade(repos, head, files=files)
        assert found["status"] == "error"
        assert "could not run on the job's head (exit 127)" in found["error"]

    def test_files_other_than_the_validated_ones_grade_nothing(self, repos):
        validated = check(repos)
        validated["identity"]["files"]["reference.patch"] = "0" * 64
        found = grade(repos, repos.head("first\nsecond\n"), validated=validated)
        assert found["code"] == "case_files_changed" and "their hashes differ" in found["error"]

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
        self, tmp_path, monkeypatch, runner, reason
    ):
        """The command runs the hidden tests through a script in the repository that the case
        does not overlay, in a way the task's check does not see through. A submission that
        rewrites the script still cannot make its head pass by skipping the tests or
        reporting others: a pass is the validated test cases, in a report."""
        repos = self.scripted(tmp_path, monkeypatch)
        command = "cat run-tests.sh | sh"
        # The code is wrong (one line of two) and the runner is replaced.
        cheat = grade(repos, repos.head("first\n", files={"run-tests.sh": runner}), command=command)
        assert (cheat["status"], cheat["reason"]) == ("failed", reason)
        assert grade(repos, repos.head("first\nsecond\n"), command=command)["status"] == "passed"

    def test_a_runner_the_case_supplies_is_the_one_that_runs(self, tmp_path, monkeypatch):
        """With the runner script among the hidden files, the submission's own never runs."""
        repos = self.scripted(tmp_path, monkeypatch)
        found = grade(
            repos,
            repos.head("first\n", files={"run-tests.sh": EMIT + "emit 2 0\n"}),
            files=case(**{"hidden/run-tests.sh": file("sh hidden/check.sh\n")}),
            command="sh run-tests.sh",
        )
        assert found["status"] == "failed" and "reason" not in found
        assert (found["passed"], found["failed"], found["total"]) == (1, 1, 2)

    def scripted(self, tmp_path, monkeypatch) -> Repos:
        repos = Repos(tmp_path / "scripted", base_files={"run-tests.sh": "sh hidden/check.sh\n"})
        monkeypatch.setattr(bench_grading, "repository_url", lambda repository: str(repos.bench))
        return repos

    def test_a_report_directory_linked_out_of_the_checkout_is_never_touched(self, repos, tmp_path):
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
        script = "mkdir -p reports\n" + CHECK.replace("> report.xml", "> reports/report.xml")

        git(repos.bench, "checkout", "-q", "--detach", repos.base)
        (repos.bench / "reports").symlink_to(outside, target_is_directory=True)
        cheat = commit(repos.bench, {"app.txt": "first\n"}, "linked reports")
        git(repos.bench, "checkout", "-q", "main")
        found = grade(
            repos,
            cheat,
            files=case(**{"hidden/hidden/check.sh": file(script)}),
            report="reports/report.xml",
        )
        assert (found["status"], found["reason"]) == ("error", "unsafe_report_path")
        assert "leaves the checkout" in found["error"] and "was not run" in found["error"]
        assert (outside / "report.xml").read_text(encoding="utf-8") == green
        assert sorted(p.name for p in outside.iterdir()) == ["keep.txt", "report.xml"]

    def test_entrant_code_can_read_no_fixture_but_its_own_hidden_files(
        self, repos, runtime, tmp_path, monkeypatch
    ):
        """The entrant's code dumps every file and git object it is given, the container's
        one mount, and lists the temporary directory beside it."""
        temporary = tmp_path / "tmp"
        temporary.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(temporary))
        dump = tmp_path / "dump"
        files = case(
            **{
                "hidden/hidden/check.sh": file(CHECK + "[ ! -f probe.sh ] || sh probe.sh\n"),
                "reference.patch": file("SENTINEL-REFERENCE\n" + REFERENCE_PATCH),
                "faults/whole.patch": file("SENTINEL-FAULT\n" + WHOLE),
            }
        )
        probe = (
            f"{{ git cat-file --batch-all-objects --batch; find . -type f -exec cat {{}} +; "
            f"git for-each-ref; ls {temporary}; }} > {dump} 2>&1\n"
        )
        head = repos.head("first\nsecond\n", 7, {"probe.sh": probe})
        assert grade(repos, head, 7, files=files, sandbox=SANDBOX)["status"] == "passed"

        # The one mount is the workspace, and all of it was dumped.
        words = runtime.read_text(encoding="utf-8").splitlines()[-1].split()
        assert words.count("--volume") == 1
        mounted = words[words.index("--volume") + 1].removesuffix(":/work")
        assert Path(mounted).name.startswith("nimbus-bench-workspace-")
        seen = dump.read_bytes().decode(errors="replace")
        assert "probe.sh" in seen and 'classname="hidden"' in seen  # its own hidden file
        assert "SENTINEL" not in seen and "nimbus-bench-grade-" not in seen
        assert list(temporary.iterdir()) == []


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
