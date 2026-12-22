"""Fixtures with known answers, put through Nimbus's own gate code.

    cases.py IMAGE      prints {case: outcome} as JSON

The gate code is nimbus.cli.bench_grading.validate_task, untouched, and it runs whatever
``docker`` is on PATH: a real one (compare.sh, for the expected answers) or the sandbox.
Every commit has a fixed author and date, so two machines must agree to the last digest.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from nimbus.agentjobs.validation_runs import outcome_of
from nimbus.cli import bench, bench_grading

ROOT = Path("/tmp/nimbus-spike-cases")
CASE = "cases/t1"
TIMEOUT_CASE_SECONDS = 5.0

CHECK = """\
fail=0
check() {
  if grep -q "$1" app.txt; then printf '<testcase classname="hidden" name="%s"/>' "$1"
  else fail=$((fail+1)); printf '<testcase classname="hidden" name="%s"><failure/></testcase>' "$1"
  fi
}
{ printf '<testsuites><testsuite name="hidden">'; check first; check second
  printf '</testsuite></testsuites>'; } > report.xml
test "$fail" -eq 0
"""
PASSES_ANYWHERE = """\
printf '<testsuites><testsuite><testcase classname="hidden" name="first"/>\
<testcase classname="hidden" name="second"/></testsuite></testsuites>' > report.xml
"""
FIXED = {
    "GIT_AUTHOR_NAME": "spike",
    "GIT_AUTHOR_EMAIL": "spike@example.com",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
    "GIT_COMMITTER_NAME": "spike",
    "GIT_COMMITTER_EMAIL": "spike@example.com",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, **FIXED},
    )
    return done.stdout


def commit(repo: Path, files: dict[str, str]) -> str:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "spike")
    return git(repo, "rev-parse", "HEAD").strip()


class Repos:
    def __init__(self) -> None:
        shutil.rmtree(ROOT, ignore_errors=True)
        self.bench, self.grading = ROOT / "bench", ROOT / "grading"
        self.bench.mkdir(parents=True)
        git(self.bench, "init", "-q", "-b", "main")
        self.base = commit(self.bench, {"app.txt": "nothing\n"})
        subprocess.run(["git", "clone", "-q", str(self.bench), str(self.grading)], check=True)
        for repo in (self.bench, self.grading):
            git(repo, "config", "uploadpack.allowAnySHA1InWant", "true")

    def on_base(self, files: dict[str, str], ref: str) -> str:
        git(self.grading, "checkout", "-q", "--detach", self.base)
        sha = commit(self.grading, files)
        git(self.grading, "update-ref", ref, sha)
        return sha

    def diff(self, old: str, new: str) -> str:
        return git(self.grading, "diff", old, new)

    def freeze(self, files: dict[str, str]) -> str:
        git(self.grading, "checkout", "-q", "--orphan", "freeze")
        git(self.grading, "rm", "-rfq", "--ignore-unmatch", ".")
        sha = commit(self.grading, {f"{CASE}/{name}": text for name, text in files.items()})
        git(self.grading, "checkout", "-q", "--detach")
        git(self.grading, "branch", "-qD", "freeze")
        git(self.grading, "update-ref", f"refs/heads/freeze-{sha[:8]}", sha)
        return sha


def fixtures(repos: Repos) -> dict[str, dict[str, Any]]:
    """Each case's task. What it must answer is expected.json, taken from real docker."""
    refs = "refs/nimbus/spike"
    reference = repos.on_base({"app.txt": "first\nsecond\n"}, f"{refs}/reference")
    fault = repos.on_base({"app.txt": "first\n"}, f"{refs}/fault")
    tests = {"command": "sh hidden/check.sh", "report": "report.xml", "expected_total": 2}

    def by_ref(name: str, check: str) -> dict[str, Any]:
        sha = repos.on_base({"hidden/check.sh": check}, f"{refs}/hidden-{name}")
        return {
            "id": "t1",
            "issue": 1,
            "base": repos.base,
            "reference": f"{refs}/reference",
            "faults": [f"{refs}/fault"],
            "hidden_tests": {
                "ref": f"{refs}/hidden-{name}",
                "sha": sha,
                "paths": ["hidden/"],
                **tests,
            },
        }

    frozen = repos.freeze(
        {
            "hidden/hidden/check.sh": CHECK,
            "reference.patch": repos.diff(repos.base, reference),
            "faults/incremental.patch": repos.diff(reference, fault),
            "faults/whole.patch": repos.diff(repos.base, fault),
        }
    )
    return {
        "freeze_commit": {
            "id": "t1",
            "issue": 1,
            "base": repos.base,
            "fixture_source": {
                "repo": str(repos.grading),
                "commit": frozen,
                "case_path": CASE,
            },
            "hidden_tests": tests,
        },
        "by_ref": by_ref("ok", CHECK),
        "passes_on_base": by_ref("lenient", PASSES_ANYWHERE),
        "writes_no_report": by_ref("silent", "exit 1\n"),
        "never_ends": by_ref("slow", "sleep 600 & sleep 600\n"),
        # As an ordinary user, in the image's own system, whatever the machine around it is.
        "needs_the_image": by_ref(
            "image",
            'test "$(id -u)" -ne 0 && python3 -c "import sqlite3" && ' + "{\n" + CHECK + "}\n",
        ),
    }


def main(image: str) -> int:
    repos = Repos()
    bench_grading.repository_url = lambda repository: str(repos.bench)
    sandbox = {"runtime": "docker", "image": image, "network": "none"}
    found: dict[str, Any] = {}
    for name, task in fixtures(repos).items():
        suite = bench.Suite(
            url="",
            repository="owner/benchmark",
            workflow="",
            actor="",
            teams=[],
            tasks=[task],
            grading={"remote": str(repos.grading), "image": image},
        )
        failure: dict[str, str] = {}
        result = bench_grading.validate_task(
            suite,
            task,
            TIMEOUT_CASE_SECONDS if name == "never_ends" else 120.0,
            3,
            sandbox,
            failure=failure,
        )
        found[name] = outcome_of(result, failure)
        if result["error"]:
            print(f"{name}: {result['error']}", file=sys.stderr)
    shutil.rmtree(ROOT, ignore_errors=True)
    print(json.dumps(found, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
