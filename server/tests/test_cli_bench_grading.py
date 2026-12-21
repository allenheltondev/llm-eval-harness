"""``nimbus bench validate`` and ``nimbus bench grade``: hidden tests run by Nimbus.

The benchmark repository and the grading remote are real git repositories in the test's
own directory, and the hidden tests are a shell script, so every git step and gate runs
for real. Updraft and the stack are the in-memory ``World`` of ``test_cli_bench``.
"""

# ruff: noqa: F811 - the `world` fixture is imported, then named as a parameter
from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from nimbus.cli import bench, bench_grading, bench_preflight
from tests.test_cli_bench import KEY, UPDRAFT, World, cli, world  # noqa: F401

HIDDEN_REF = "refs/nimbus/hidden/t1-v1"
REFERENCE_REF = "refs/nimbus/reference/t1-v1"
FAULT_REF = "refs/nimbus/fault/t1-half"

#: The hidden tests: two checks of app.txt, reported as TAP counts.
CHECK = """\
pass=0; fail=0
grep -q first app.txt && pass=$((pass+1)) || fail=$((fail+1))
grep -q second app.txt && pass=$((pass+1)) || fail=$((fail+1))
echo "# pass $pass"
echo "# fail $fail"
test "$fail" -eq 0
"""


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

    def __init__(self, root: Path, check: str = CHECK) -> None:
        self.bench = new_repo(root / "bench")
        self.base = commit(self.bench, {"app.txt": "nothing\n"}, "base")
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

    def tests(self, check: str, ref: str) -> str:
        git(self.grading, "checkout", "-q", "--detach", self.base)
        sha = commit(self.grading, {"hidden/check.sh": check}, ref)
        git(self.grading, "update-ref", ref, sha)
        return sha

    def head(self, app: str, pull_request: int | None = None) -> str:
        """An entrant's pull request head in the benchmark repository."""
        git(self.bench, "checkout", "-q", "--detach", self.base)
        sha = commit(self.bench, {"app.txt": app}, f"entrant {app!r}")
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
        # Anything the validation covered that changes is unvalidated again.
        suite.tasks[0]["hidden_tests"]["command"] = "sh hidden/check.sh --fast"
        assert bench_grading.unvalidated_tasks(suite) == ["t1"]

    def test_the_table_names_each_task(self, repos, write):
        result = cli("bench", "validate", "--suite", write(repos.suite()), "--repeats", "1")
        assert result.code == 0
        assert "TASK" in result.out and "t1" in result.out and "ok" in result.out

    def test_tests_that_pass_before_the_fix_grade_nothing(self, repos, write):
        sha = repos.tests('echo "# pass 2"\necho "# fail 0"\n', HIDDEN_REF)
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

    def test_counts_that_change_between_repeats_are_flaky(self, repos, write, tmp_path):
        counter = tmp_path / "runs"
        flaky = (
            f"echo x >> {counter}\n"
            'grep -q first app.txt || { echo "# pass 0"; echo "# fail 1"; exit 1; }\n'
            f'echo "# pass $(wc -l < {counter} | tr -d " ")"\necho "# fail 0"\n'
        )
        sha = repos.tests(flaky, HIDDEN_REF)
        spec = repos.suite()
        spec["tasks"][0]["hidden_tests"].update(sha=sha, expected_total=None)
        spec["tasks"][0]["hidden_tests"].pop("expected_total")
        result = cli("bench", "validate", "--suite", write(spec), "--json", "--repeats", "2")
        assert result.code == 1 and validated(result)["status"] == "flaky"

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
            ({"command": 'echo "# pass 0"; echo "# fail 0"'}, "found no tests on base"),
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

    def test_a_report_that_does_not_add_up_on_the_reference_is_an_error(self, repos, write):
        spec = repos.suite()
        spec["tasks"][0]["hidden_tests"]["expected_total"] = 3
        result = cli("bench", "validate", "--suite", write(spec), "--json")
        assert result.code == 1
        assert "does not add up on reference" in validated(result)["error"]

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
            "sleep 30",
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
                "true",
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
    return [json.loads(r.content) for r in world.harness if r.method == "PUT"]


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

    def test_the_table_lists_what_was_graded(self, repos, world, ready):
        world.reports = [report_of({"flash": [trial("j1", repos.head("first\nsecond\n"))]})]
        result = cli("bench", "grade", "b1", "--suite", ready, "--host")
        assert result.code == 0
        assert "STATUS" in result.out and "passed" in result.out and "2/2" in result.out
        assert "report: nimbus bench report b1" in result.err

    def test_a_job_already_graded_on_this_head_is_left_alone(self, repos, world, ready):
        head = repos.head("first\nsecond\n")
        done = {"status": "passed", "sha": repos.hidden, "head_sha": head}
        stale = {"status": "passed", "sha": "0" * 40, "head_sha": head}
        erred = {"status": "error", "sha": repos.hidden, "head_sha": head}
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
        again = cli("bench", "grade", "b1", "--suite", ready, "--host", "--json", "--regrade")
        assert json.loads(again.out)["graded"] == 3

    def test_nothing_new_to_grade_records_nothing(self, repos, world, ready):
        head = repos.head("first\nsecond\n")
        done = {"status": "passed", "sha": repos.hidden, "head_sha": head}
        world.reports = [report_of({"flash": [trial("j1", head, hidden_tests=done)]})]
        result = cli("bench", "grade", "b1", "--suite", ready, "--host")
        assert result.code == 0 and puts(world) == [] and result.out == ""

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
            "test -e hidden/check.sh && grep -q first app.txt && exit 127; "
            'echo "# pass 0"; echo "# fail 1"; exit 1'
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
            'grep -q second app.txt && { echo "# pass 2"; echo "# fail 0"; exit 0; }\n'
            "grep -q first app.txt && exit 127\n"
            'echo "# pass 0"; echo "# fail 2"; exit 1\n'
        )
        spec = repos.suite()
        spec["tasks"][0]["hidden_tests"]["sha"] = repos.tests(check, HIDDEN_REF)
        result = cli("bench", "validate", "--suite", write(spec), "--json", "--repeats", "1")
        assert result.code == 1
        task = validated(result)
        assert task["status"] == "error"
        assert f"could not run on fault {FAULT_REF} (exit 127)" in task["error"]

    def test_a_record_that_cannot_be_written_leaves_no_partial_file(self, tmp_path, monkeypatch):
        def broken(*args, **kwargs):
            raise RuntimeError("disk full")

        monkeypatch.setattr(bench_grading.json, "dump", broken)
        target = tmp_path / "records" / "x.json"
        with pytest.raises(RuntimeError):
            bench_grading._atomic_write(target, {"a": 1})
        assert list(target.parent.iterdir()) == []
