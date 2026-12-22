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
import posixpath
import re
import shlex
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
#: What a task whose fixture is a freeze commit's case directory (``fixture_source``) names
#: instead: the commit and the files overlaid are the source's.
SOURCED_KEYS = {"command", "report", "expected_total"}
#: Package managers that run a script their manifest defines, the subcommands that do,
#: and the options that name the directory the manifest is in.
_PACKAGE_MANAGERS = frozenset({"npm", "pnpm", "yarn"})
_SCRIPT_VERBS = frozenset({"run", "run-script", "test", "t"})
_PACKAGE_DIR_OPTIONS = frozenset({"--prefix", "-C", "--dir", "--cwd"})
_MAKES = frozenset({"make", "gmake"})
_MAKEFILES = ("Makefile", "makefile", "GNUmakefile")
#: Words before a program's name that leave it the program run.
_PREFIXES = frozenset({"env", "exec", "time", "command", "nice"})
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
#: Programs that run the file named after them: that file is the command's entrypoint.
_INTERPRETERS = re.compile(
    r"^(?:\.|source|sh|bash|dash|zsh|ksh|python[0-9.]*|node|nodejs|deno|bun|ruby|perl|php|pwsh|tsx|ts-node)$"
)
#: Interpreter options that take the code itself or a module, not a file.
_INLINE = frozenset({"-c", "-m", "-e", "-p", "--eval", "--print"})
#: Interpreter options whose value is the next word.
_TAKES_VALUE = frozenset({"-X", "-W", "-r", "--require", "--import", "--loader"})
_SHELL_BREAKS = frozenset({"&&", "||", ";", "|", "&", "(", ")"})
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


def command_problems(command: str, paths: list[Any] | None, where: str) -> list[str]:
    """What the command starts from that the overlaid ``paths`` do not supply. With no
    ``paths`` (a freeze commit's, read only when it is fetched) only a file that cannot be
    told from the command is a problem."""
    problems = []
    for what, files in starts_from(command):
        if files is None:
            problems.append(
                f"{where}: it runs {what} in a directory that cannot be told from "
                "the command; `cd` only to a plain path inside the checkout"
            )
        elif paths is not None and not any(supplies(paths, file) for file in files):
            problems.append(
                f"{where}: it runs {what}, which the checkout under test defines; "
                f"add {files[0]} to paths so the hidden commit's own is the one run"
            )
    return problems


def spec_problems(raw: Any, where: str, *, sourced: bool = False) -> list[str]:
    """Everything wrong with a task's ``hidden_tests`` mapping. ``sourced``: the task names a
    ``fixture_source`` or a ``stored_fixture``, which stands for ``ref``, ``sha`` and ``paths``."""
    keys = SOURCED_KEYS if sourced else HIDDEN_KEYS
    if not isinstance(raw, dict):
        named = "" if sourced else "ref, sha, paths, "
        return [f"{where}: expected a mapping of {named}command, report, expected_total"]
    problems = [
        f"{where}.{key}: not with fixture_source or stored_fixture, which name the files"
        if sourced and key in HIDDEN_KEYS
        else f"{where}: unknown key {key!r} (expected: {', '.join(sorted(keys))})"
        for key in sorted(set(raw) - keys, key=str)
    ]
    if not sourced and not ref_ok(raw.get("ref")):
        problems.append(
            f"{where}.ref: expected a full ref outside refs/heads, refs/tags and refs/pull, "
            "e.g. refs/nimbus/hidden/<task>-v1"
        )
    sha = raw.get("sha")
    if not sourced and not (isinstance(sha, str) and SHA.match(sha)):
        problems.append(f"{where}.sha: expected the full commit SHA the ref is frozen at")
    paths = raw.get("paths")
    if not sourced and (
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
    elif sourced or isinstance(paths, list):
        problems += command_problems(command, None if sourced else paths, f"{where}.command")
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


def _words(command: str) -> list[str]:
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        return list(lexer)
    except ValueError:
        return command.split()


def _clean(path: str) -> str:
    path = path.rstrip("/")
    while path.startswith("./"):
        path = path[2:]
    return path


def supplies(paths: list[Any], file: str) -> bool:
    """Whether the overlaid ``paths`` bring ``file`` (a path from the checkout's root)
    from the hidden commit: it is one of them, or lies under one."""
    file = _clean(file)
    return any(
        isinstance(path, str) and (file == _clean(path) or file.startswith(_clean(path) + "/"))
        for path in paths
    )


def _within(directory: str | None, path: str) -> str | None:
    """``path`` taken from ``directory`` (both from the checkout's root), or ``None`` when
    it cannot be told or is not inside the checkout."""
    if directory is None or not path or path.startswith(("/", "~")) or "$" in path or "`" in path:
        return None
    joined = posixpath.normpath(posixpath.join(directory, path))
    if joined == ".." or joined.startswith("../"):
        return None
    return "" if joined == "." else joined


def _option(words: list[str], names: frozenset[str]) -> tuple[str | None, list[str]]:
    """The value of the first of the options ``names`` among ``words`` (``-C dir``,
    ``--prefix=dir``), and the words left without it."""
    for index, word in enumerate(words):
        if word in names and index + 1 < len(words):
            return words[index + 1], words[:index] + words[index + 2 :]
        name, eq, value = word.partition("=")
        if eq and name in names:
            return value, words[:index] + words[index + 1 :]
    return None, words


def starts_from(command: str) -> list[tuple[str, tuple[str, ...] | None]]:
    """The files of the checkout the command starts from, each as ``(what runs it, the
    file's possible paths from the checkout's root)``; ``None`` for the paths when the
    directory it runs in cannot be told.

    The code under test owns every file the hidden commit does not overlay, so a command
    that starts from one of them runs whatever the submission put there. Three kinds are
    found, each resolved against the directory the command is in by then (``cd web &&
    ...``), not the checkout's root:

    * a package manager running a script (``npm test``, ``pnpm run x``, ``yarn run x``):
      the ``package.json`` of that directory, or of the one ``--prefix``/``-C``/``--cwd``
      names;
    * ``make``: the makefile ``-f`` names, else a ``Makefile`` of that directory or of
      the one ``-C`` names;
    * a file run as a program: given to an interpreter (``sh run-tests.sh``, ``python
      tools/check.py``) or run by its path (``./run-tests``). Absolute paths are the
      image's, not the checkout's, and are left alone.
    """
    found: list[tuple[str, tuple[str, ...] | None]] = []
    directory: str | None = ""
    saved: list[str | None] = []
    segment: list[str] = []

    def one(path: str, what: str, base: str | None) -> None:
        at = _within(base, path)
        found.append((what, None if at is None else (at,)))

    def close() -> None:
        nonlocal directory
        words = list(segment)
        segment.clear()
        while words and (_ASSIGNMENT.match(words[0]) or words[0] in _PREFIXES):
            words.pop(0)
        if not words:
            return
        head, rest = words[0], words[1:]
        program = head.rsplit("/", 1)[-1]
        if head == "cd":
            target = next((word for word in rest if not word.startswith("-")), None)
            directory = _within(directory, target) if target else None
        elif program in _PACKAGE_MANAGERS:
            named, rest = _option(rest, _PACKAGE_DIR_OPTIONS)
            verb = next((word for word in rest if not word.startswith("-")), None)
            if verb in _SCRIPT_VERBS:
                base = directory if named is None else _within(directory, named)
                one("package.json", f"`{program} {verb}`", base)
        elif program in _MAKES:
            named, rest = _option(rest, frozenset({"-C", "--directory"}))
            file, rest = _option(rest, frozenset({"-f", "--file", "--makefile"}))
            base = directory if named is None else _within(directory, named)
            if base is None or (file is not None and _within(base, file) is None):
                found.append(("`make`", None))
            else:
                names = (file,) if file is not None else _MAKEFILES
                found.append(("`make`", tuple(_within(base, name) or name for name in names)))
        elif head.startswith("./"):
            one(head, head, directory)
        elif _INTERPRETERS.match(program):
            skip = False
            for argument in rest:
                if argument in _INLINE:
                    break
                if skip or argument.startswith("-"):
                    skip = argument in _TAKES_VALUE
                    continue
                if not argument.startswith("/"):
                    one(argument, argument, directory)
                break

    for word in _words(command):
        if word not in _SHELL_BREAKS:
            segment.append(word)
            continue
        close()
        if word == "(":
            saved.append(directory)
        elif word == ")" and saved:
            # A `cd` in a subshell ends with it.
            directory = saved.pop()
    close()
    return list(dict.fromkeys(found))


def normalized(raw: dict[str, Any]) -> dict[str, Any]:
    """A checked ``hidden_tests`` mapping with only its own keys."""
    if "ref" not in raw:  # a freeze commit's: checked as such (``sourced``)
        return {key: raw[key] for key in ("command", "report", "expected_total")}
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
    #: Test cases that ran and failed an assertion (``<failure>``).
    failed: int
    #: Test cases that never got to assert: collection, setup or runner errors (``<error>``).
    errored: int
    skipped: int
    total: int
    #: A digest of the test cases' names: the same tests, whatever order they ran in.
    digest: str
    #: The test cases' names, and those of them that failed an assertion.
    names: frozenset[str] = frozenset()
    failures: frozenset[str] = frozenset()


#: A report that is there but cannot be read as one (not XML, too large, a link).
UNREADABLE = "unreadable"
#: The most of a report that is read.
MAX_REPORT_BYTES = 20_000_000


def read_report(text: str) -> Report | Literal["unreadable"]:
    """The test cases of a JUnit XML report (pytest, vitest, jest-junit, go-junit-report,
    cargo-nextest, ...), or :data:`UNREADABLE`.

    A test case with a ``failure`` failed, one with an ``error`` errored (it never got to
    assert: a collection, setup or runner error), one ``skipped`` was not run, any other
    passed. The file is written inside a checkout an entrant controls, so a document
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
    failures: set[str] = set()
    for case in root.iter("testcase"):
        name = f"{case.get('classname', '').strip()}::{case.get('name', '').strip()}"
        names.append(name)
        kinds = {child.tag for child in case}
        kind = next((k for k in ("error", "failure", "skipped") if k in kinds), "passed")
        counts[kind] += 1
        if kind == "failure":
            failures.add(name)
    digest = hashlib.sha256("\n".join(sorted(names)).encode()).hexdigest()
    return Report(
        counts["passed"],
        counts["failure"],
        counts["error"],
        counts["skipped"],
        len(names),
        digest,
        frozenset(names),
        frozenset(failures),
    )


#: Why a run that failed did so, when it was not by a failing test.
NO_REPORT = "no_report"
EXIT_NONZERO = "exit_nonzero"
TESTS_MISSING = "tests_missing"
TESTS_DIFFER = "tests_differ"
TESTS_ERRORED = "tests_errored"
UNSAFE_REPORT = "unsafe_report_path"
UNREADABLE_REPORT = "unreadable_report"
#: Every ``reason`` a run may give.
REASONS = frozenset(
    {
        NO_REPORT,
        EXIT_NONZERO,
        TESTS_MISSING,
        TESTS_DIFFER,
        TESTS_ERRORED,
        UNSAFE_REPORT,
        UNREADABLE_REPORT,
    }
)


def outcome(
    code: int | None,
    report: Report | Literal["unreadable"] | None,
    *,
    timed_out: bool = False,
    expected_total: int,
    tests_digest: str | None = None,
    known: frozenset[str] | None = None,
) -> dict[str, Any]:
    """How one run of the command reads: ``{status, reason?, passed?, failed?, errored?,
    total?, tests_digest?, failed_known?}``.

    The command's own output and exit code are never taken as a result: the code under
    test runs in the same checkout and could print or exit as it likes. What counts is the
    report, held against what ``bench validate`` saw of the same hidden tests.

    * ``passed``: it exited zero, and its report holds exactly ``expected_total`` test
      cases, every one passed, none skipped, and (once validated) the very test cases the
      reference solution ran (``tests_digest``).
    * ``failed``: the report holds a test case that failed an assertion (no ``reason``);
      or the run fell short of a pass some other way (``reason``): test cases errored
      before asserting anything, it left no report, exited non-zero, or reported other
      test cases than the validated ones. With ``known`` (the test cases the reference
      ran), ``failed_known`` counts the failed ones among them: a failure of some other
      case is not one of the hidden tests'.
    * ``error``: it says nothing of the code: the command timed out, could not start or
      was killed, or its report cannot be read.
    """
    if timed_out or code is None or code in NOT_RUN_CODES or code < 0:
        return {"status": "error"}
    if report == UNREADABLE:
        return {"status": "error", "reason": UNREADABLE_REPORT}
    if report is None:
        return {"status": "failed", "reason": NO_REPORT}
    assert isinstance(report, Report)
    found = {
        "passed": report.passed,
        "failed": report.failed,
        "errored": report.errored,
        "total": report.total,
        "tests_digest": report.digest,
    }
    if known is not None:
        found["failed_known"] = len(report.failures & known)
    if report.failed > 0:
        return {"status": "failed", **found}
    if report.errored > 0:
        return {"status": "failed", "reason": TESTS_ERRORED, **found}
    if code != 0:
        return {"status": "failed", "reason": EXIT_NONZERO, **found}
    if report.total != expected_total or report.skipped > 0:
        return {"status": "failed", "reason": TESTS_MISSING, **found}
    if tests_digest is not None and report.digest != tests_digest:
        return {"status": "failed", "reason": TESTS_DIFFER, **found}
    return {"status": "passed", **found}


def failed_a_test(run: Mapping[str, Any]) -> bool:
    """Whether a run failed because a hidden test did: the evidence a gate needs that the
    tests ran and caught something. A broken build, a missing report, or a test case that
    errored before asserting (a collection or setup error) is not that; nor, once the
    reference's test cases are known, is a failure of any other case."""
    if run.get("status") != "failed" or run.get("reason"):
        return False
    failed = run.get("failed_known") if "failed_known" in run else run.get("failed")
    return (failed or 0) > 0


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
    errored: int | None = Field(default=None, ge=0)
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
    #: The digest of the test cases the report held (``tests_digest``): which tests ran.
    tests_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    #: Who ran the grader (a login or machine), when the grader says.
    graded_by: str | None = Field(default=None, max_length=200)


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
