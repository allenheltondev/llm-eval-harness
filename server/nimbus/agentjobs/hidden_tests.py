"""Hidden tests: the objective grade of a benchmark job, owned by Nimbus.

A task's hidden tests are a test suite no entrant ever sees. Updraft runs the agents and
reports what they did; it knows nothing of these tests. Nimbus keeps them (in a grading
remote the benchmark repository's credentials cannot reach), checks them before a
benchmark starts (``nimbus bench validate``) and runs them against each finished job's
pull request head (``nimbus bench grade``). The result is a **grade**, stored beside the
job (:mod:`nimbus.agentjobs.grades`) and read by the report
(:mod:`nimbus.agentjobs.benchmark`) as its primary metric.

This module is the pure part: the suite's ``hidden_tests`` mapping, how a run of the test
command reads, and the grade's shape. Nothing here runs a process.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Mapping
from typing import Any, Literal, NamedTuple
from xml.etree import ElementTree

from pydantic import BaseModel, ConfigDict, Field

SHA = re.compile(r"^[0-9a-f]{40}$")
_REF = re.compile(r"^refs/[A-Za-z0-9._/-]{1,240}$")
#: Refs every clone of a repository receives: never a place for hidden tests.
_VISIBLE_REF = re.compile(r"^refs/(heads|tags|pull)/")
_SEGMENT = re.compile(r"^[A-Za-z0-9_@+=,.-]+$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")

HIDDEN_KEYS = {"ref", "sha", "paths", "command", "report", "expected_total"}
#: A command that runs a script the checkout defines, and the file that defines it. The
#: hidden commit must supply that file, or the code under test chooses what "the tests" are.
_SCRIPT_RUNNERS = (
    (
        re.compile(r"(?:^|[\s;&|(])(?:npm|pnpm|yarn)\s+(?:run(?:-script)?|test|t)\b"),
        ("package.json",),
    ),
    (re.compile(r"(?:^|[\s;&|(])make\b"), ("Makefile", "makefile", "GNUmakefile")),
)
MAX_PATHS = 50
MAX_COMMAND_CHARS = 1000
MAX_EXPECTED_TOTAL = 10_000_000

#: How a run of the hidden tests went. ``error`` says nothing about the code under test
#: (the command could not run, timed out, or its report did not add up); ``not-run`` is a
#: job that left no pull request head to test.
Status = Literal["passed", "failed", "error", "not-run"]
#: Exit codes that mean the command never ran as a test.
NOT_RUN_CODES = frozenset({125, 126, 127})


def ref_ok(ref: Any) -> bool:
    """A full ref that is not a branch, tag or pull request head."""
    if not isinstance(ref, str) or not _REF.match(ref) or _VISIBLE_REF.match(ref) or ".." in ref:
        return False
    return all(
        part and not part.startswith(".") and not part.endswith(".lock") for part in ref.split("/")
    )


def path_ok(raw: Any) -> bool:
    """A relative path inside the checkout: no ``..``, no ``.git``, no option-like part."""
    if not isinstance(raw, str) or not 1 <= len(raw) <= 256:
        return False
    parts = (raw[:-1] if raw.endswith("/") else raw).split("/")
    return all(
        _SEGMENT.match(part)
        and part not in (".", "..")
        and part.lower() != ".git"
        and not part.startswith("-")
        for part in parts
    )


def spec_problems(raw: Any, where: str) -> list[str]:
    """Everything wrong with a task's ``hidden_tests`` mapping."""
    if not isinstance(raw, dict):
        return [f"{where}: expected a mapping of ref, sha, paths, command, report, expected_total"]
    problems = [
        f"{where}: unknown key {key!r} (expected: {', '.join(sorted(HIDDEN_KEYS))})"
        for key in sorted(set(raw) - HIDDEN_KEYS, key=str)
    ]
    if not ref_ok(raw.get("ref")):
        problems.append(
            f"{where}.ref: expected a full ref outside refs/heads, refs/tags and refs/pull, "
            "e.g. refs/nimbus/hidden/<task>-v1"
        )
    sha = raw.get("sha")
    if not (isinstance(sha, str) and SHA.match(sha)):
        problems.append(f"{where}.sha: expected the full commit SHA the ref is frozen at")
    paths = raw.get("paths")
    if (
        not isinstance(paths, list)
        or not 1 <= len(paths) <= MAX_PATHS
        or not all(path_ok(path) for path in paths)
    ):
        problems.append(
            f"{where}.paths: expected 1-{MAX_PATHS} relative paths to overlay from the ref"
        )
    command = raw.get("command")
    if (
        not isinstance(command, str)
        or not command.strip()
        or len(command) > MAX_COMMAND_CHARS
        or _CONTROL.search(command)
    ):
        problems.append(f"{where}.command: expected one shell command line")
    elif isinstance(paths, list):
        for pattern, manifests in _SCRIPT_RUNNERS:
            if pattern.search(command) and not any(covers(paths, name) for name in manifests):
                problems.append(
                    f"{where}.command: it runs a script the checkout defines; add "
                    f"{manifests[0]} to paths so the hidden commit's own is the one run, or "
                    "call the test runner directly"
                )
    report = raw.get("report")
    if not path_ok(report) or str(report).endswith("/"):
        problems.append(
            f"{where}.report: expected the relative path of the JUnit XML report the command writes"
        )
    expected = raw.get("expected_total")
    if not (
        isinstance(expected, int)
        and not isinstance(expected, bool)
        and 1 <= expected <= MAX_EXPECTED_TOTAL
    ):
        problems.append(f"{where}.expected_total: expected the number of hidden tests, 1 or more")
    return problems


def covers(paths: list[Any], name: str) -> bool:
    """Whether the overlaid ``paths`` bring a file called ``name`` from the hidden commit."""
    return any(isinstance(path, str) and path.rstrip("/").split("/")[-1] == name for path in paths)


def normalized(raw: dict[str, Any]) -> dict[str, Any]:
    """A checked ``hidden_tests`` mapping with only its own keys."""
    spec = {
        "ref": raw["ref"],
        "sha": raw["sha"],
        "paths": list(raw["paths"]),
        "command": raw["command"],
        "report": raw["report"],
        "expected_total": raw["expected_total"],
    }
    return spec


# --------------------------------------------------------------------------- #
# Reading a run of the command
# --------------------------------------------------------------------------- #


class Report(NamedTuple):
    """What the command's JUnit report says: its test cases, counted, and which they were."""

    passed: int
    failed: int
    skipped: int
    total: int
    #: A digest of the test cases' names: the same tests, whatever order they ran in.
    digest: str


#: A report that is there but cannot be read as one (not XML, too large, a link).
UNREADABLE = "unreadable"
#: The most of a report that is read.
MAX_REPORT_BYTES = 20_000_000


def read_report(text: str) -> Report | Literal["unreadable"]:
    """The test cases of a JUnit XML report (pytest, vitest, jest-junit, go-junit-report,
    cargo-nextest, ...), or :data:`UNREADABLE`.

    A test case with a ``failure`` or ``error`` failed, one ``skipped`` was not run, any
    other passed. The file is written inside a checkout an entrant controls, so a document
    type (which is where entity expansion lives) is refused rather than parsed.
    """
    if len(text) > MAX_REPORT_BYTES or "<!DOCTYPE" in text or "<!ENTITY" in text:
        return UNREADABLE
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError:
        return UNREADABLE
    if root.tag not in ("testsuites", "testsuite"):
        return UNREADABLE
    counts: Counter[str] = Counter()
    names: list[str] = []
    for case in root.iter("testcase"):
        names.append(f"{case.get('classname', '').strip()}::{case.get('name', '').strip()}")
        kinds = {child.tag for child in case}
        counts[
            "failed"
            if kinds & {"failure", "error"}
            else "skipped"
            if "skipped" in kinds
            else "passed"
        ] += 1
    digest = hashlib.sha256("\n".join(sorted(names)).encode()).hexdigest()
    return Report(counts["passed"], counts["failed"], counts["skipped"], len(names), digest)


#: Why a run that failed did so, when it was not by a failing test.
NO_REPORT = "no_report"
EXIT_NONZERO = "exit_nonzero"
TESTS_MISSING = "tests_missing"
TESTS_DIFFER = "tests_differ"
Reason = Literal["no_report", "exit_nonzero", "tests_missing", "tests_differ", "unreadable_report"]


def outcome(
    code: int | None,
    report: Report | Literal["unreadable"] | None,
    *,
    timed_out: bool = False,
    expected_total: int,
    tests_digest: str | None = None,
) -> dict[str, Any]:
    """How one run of the command reads: ``{status, reason?, passed?, failed?, total?,
    tests_digest?}``.

    The command's own output and exit code are never taken as a result: the code under
    test runs in the same checkout and could print or exit as it likes. What counts is the
    report, held against what ``bench validate`` saw of the same hidden tests.

    * ``passed``: it exited zero, and its report holds exactly ``expected_total`` test
      cases, every one passed, none skipped, and (once validated) the very test cases the
      reference solution ran (``tests_digest``).
    * ``failed``: the report holds a failing test case (no ``reason``); or the run fell
      short of a pass some other way (``reason``): it left no report, exited non-zero, or
      reported other test cases than the validated ones.
    * ``error``: it says nothing of the code: the command timed out, could not start or
      was killed, or its report cannot be read.
    """
    if timed_out or code is None or code in NOT_RUN_CODES or code < 0:
        return {"status": "error"}
    if report == UNREADABLE:
        return {"status": "error", "reason": "unreadable_report"}
    if report is None:
        return {"status": "failed", "reason": NO_REPORT}
    assert isinstance(report, Report)
    found = {
        "passed": report.passed,
        "failed": report.failed,
        "total": report.total,
        "tests_digest": report.digest,
    }
    if report.failed > 0:
        return {"status": "failed", **found}
    if code != 0:
        return {"status": "failed", "reason": EXIT_NONZERO, **found}
    if report.total != expected_total or report.skipped > 0:
        return {"status": "failed", "reason": TESTS_MISSING, **found}
    if tests_digest is not None and report.digest != tests_digest:
        return {"status": "failed", "reason": TESTS_DIFFER, **found}
    return {"status": "passed", **found}


def failed_a_test(run: Mapping[str, Any]) -> bool:
    """Whether a run failed because a hidden test did: the evidence a gate needs that the
    tests ran and caught something, which a broken build or a missing report is not."""
    return run.get("status") == "failed" and not run.get("reason") and (run.get("failed") or 0) > 0


# --------------------------------------------------------------------------- #
# The grade
# --------------------------------------------------------------------------- #


class HiddenTestsGrade(BaseModel):
    """One job's hidden-test result, as ``nimbus bench grade`` records it."""

    model_config = ConfigDict(extra="forbid")

    status: Status
    #: Why a ``failed`` run failed when no test case did, or why an ``error`` is one.
    reason: str | None = Field(default=None, max_length=64)
    passed: int | None = Field(default=None, ge=0)
    failed: int | None = Field(default=None, ge=0)
    total: int | None = Field(default=None, ge=0)
    #: The hidden tests' frozen commit, and the pull request head they ran against
    #: (``None`` when the job left no head, or none was recorded).
    sha: str = Field(pattern=SHA.pattern)
    head_sha: str | None = Field(default=None, pattern=SHA.pattern)
    #: The validation the hidden tests were graded under (``bench validate``): the hidden
    #: commit, paths, command, report, count, image, base and reference, as one identity.
    validation: str | None = Field(default=None, max_length=64)
    duration_ms: int | None = Field(default=None, ge=0)
    graded_at: str = Field(max_length=64)


def passed(
    grade: Any,
    head_sha: str | None,
    *,
    pull_request: Any = None,
    validation: str | None = None,
) -> bool | None:
    """Whether the job passed its hidden tests, from its stored grade.

    ``None`` (unknown) when there is no grade, the grader erred, the grade is of another
    head than the job's own, or it was graded under another definition than ``validation``,
    the one the task's jobs are all held to. A job that opened no pull request did not
    pass; one whose pull request has no recorded head is unknown, not a failure.
    """
    if not isinstance(grade, dict):
        return None
    if validation is not None and grade.get("validation") != validation:
        return None
    status = grade.get("status")
    if status == "not-run":
        return False if head_sha is None and pull_request is None else None
    if grade.get("head_sha") != head_sha or status not in ("passed", "failed"):
        return None
    return status == "passed"
