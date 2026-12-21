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

import re
from collections import Counter
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field

SHA = re.compile(r"^[0-9a-f]{40}$")
_REF = re.compile(r"^refs/[A-Za-z0-9._/-]{1,240}$")
#: Refs every clone of a repository receives: never a place for hidden tests.
_VISIBLE_REF = re.compile(r"^refs/(heads|tags|pull)/")
_SEGMENT = re.compile(r"^[A-Za-z0-9_@+=,.-]+$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")

HIDDEN_KEYS = {"ref", "sha", "paths", "command", "expected_total"}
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
        return [f"{where}: expected a mapping of ref, sha, paths, command"]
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
    expected = raw.get("expected_total")
    if expected is not None and not (
        isinstance(expected, int)
        and not isinstance(expected, bool)
        and 1 <= expected <= MAX_EXPECTED_TOTAL
    ):
        problems.append(f"{where}.expected_total: expected the number of tests, 1 or more")
    return problems


def normalized(raw: dict[str, Any]) -> dict[str, Any]:
    """A checked ``hidden_tests`` mapping with only its own keys."""
    spec = {
        "ref": raw["ref"],
        "sha": raw["sha"],
        "paths": list(raw["paths"]),
        "command": raw["command"],
    }
    if raw.get("expected_total") is not None:
        spec["expected_total"] = raw["expected_total"]
    return spec


# --------------------------------------------------------------------------- #
# Reading a run of the command
# --------------------------------------------------------------------------- #


class Counts(NamedTuple):
    passed: int
    failed: int
    total: int


def _counts(text: str, *, total: int | None = None, cargo: bool = False) -> Counts:
    counts: Counter[str] = Counter()
    for number, name in re.findall(r"([0-9]+) (\w+)\b", text):
        counts[name] += int(number)
    passed, failed = counts["passed"], counts["failed"]
    skipped = counts["ignored"] if cargo else counts["skipped"] + counts["todo"]
    return Counts(passed, failed, total if total is not None else passed + failed + skipped)


def parse_counts(output: str) -> Counts | None:
    """The test counts a runner's summary reports (vitest, jest, pytest, cargo, go, mocha,
    rspec, TAP), or ``None`` when the output holds no summary this reads."""
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", output).replace("\r", "")
    vitest = re.findall(r"^\s*Tests\s+((?:\d+ \w+\s*+(?:\|\s*)?)+)\((\d+)\)\s*$", text, re.M)
    if vitest:
        return _counts(" ".join(s for s, _ in vitest), total=sum(int(n) for _, n in vitest))
    jest = re.findall(r"^Tests:\s+(.+)$", text, re.M)
    if jest:
        summary = ", ".join(jest)
        totals = re.findall(r"(\d+) total\b", summary)
        return _counts(summary, total=sum(map(int, totals)) if totals else None)
    pytest = re.findall(
        r"^=+ (.*?\b(?:passed|failed|errors?|skipped|deselected|xfailed|xpassed|no tests ran)\b.*?)"
        r" in [\d.]+s(?: \([^)]*\))? =+$",
        text,
        re.M,
    )
    if pytest:
        summary = re.sub(r"\berrors?\b", "failed", pytest[-1])
        return _counts(summary.replace("xpassed", "passed").replace("xfailed", "skipped"))
    cargo = re.findall(r"^test result: \w+\. (.+)$", text, re.M)
    if cargo:
        return _counts("; ".join(cargo), cargo=True)
    go = re.findall(r"^\s*--- (PASS|FAIL|SKIP): ", text, re.M)
    if go:
        return Counts(go.count("PASS"), go.count("FAIL"), len(go))
    ok = len(re.findall(r"^ok\s+\S+\s+(?:[\d.]+s|\(cached\))", text, re.M))
    failed = len(re.findall(r"^FAIL\s+\S+\s+[\d.]+s", text, re.M))
    if ok or failed:
        return Counts(ok, failed, ok + failed)

    def first(pattern: str) -> int | None:
        match = re.search(pattern, text, re.M)
        return int(match[1]) if match else None

    passing = first(r"^\s+(\d+) passing\b")
    if passing is not None:
        failed = first(r"^\s+(\d+) failing\b") or 0
        return Counts(passing, failed, passing + failed + (first(r"^\s+(\d+) pending\b") or 0))
    rspec = re.search(r"^(\d+) examples?, (\d+) failures?(?:, (\d+) pending)?", text, re.M)
    if rspec:
        total, failed, skipped = map(int, rspec.groups("0"))
        return Counts(total - failed - skipped, failed, total)
    tap_pass, tap_fail = first(r"^# pass (\d+)$"), first(r"^# fail (\d+)$")
    if tap_pass is not None or tap_fail is not None:
        passing, failed = tap_pass or 0, tap_fail or 0
        return Counts(passing, failed, passing + failed + (first(r"^# skip(?:ped)? (\d+)$") or 0))
    return None


def outcome(
    code: int | None, output: str, *, timed_out: bool = False, expected_total: int | None = None
) -> dict[str, Any]:
    """How one run of the command reads: ``{status, passed?, failed?, total?}``.

    * ``error``: it never ran as a test (timed out, could not start, killed), it found no
      test at all, it exited zero without the pinned ``expected_total`` tests all passing
      (a skipped or missing test), or it exited non-zero with every counted test passing.
    * ``failed``: it exited non-zero otherwise (a failing test, or code that does not
      build), or printed a failing count.
    * ``passed``: it exited zero and every test it counted passed. Without
      ``expected_total`` an exit of zero with no summary this reads also passes.
    """
    counts = parse_counts(output)
    found = counts._asdict() if counts else {}
    if timed_out or code is None or code in NOT_RUN_CODES or code < 0:
        return {"status": "error", **found}
    if counts is not None and counts.total == 0:
        # Zero discovered tests say nothing about the code, whatever the exit code.
        return {"status": "error", **found}
    if code != 0:
        return {"status": "error" if counts and counts.failed == 0 else "failed", **found}
    if counts is not None and counts.failed > 0:
        return {"status": "failed", **found}
    if counts is None:
        return {"status": "error" if expected_total is not None else "passed"}
    complete = counts.passed == counts.total and expected_total in (None, counts.total)
    return {"status": "passed" if complete else "error", **found}


# --------------------------------------------------------------------------- #
# The grade
# --------------------------------------------------------------------------- #


class HiddenTestsGrade(BaseModel):
    """One job's hidden-test result, as ``nimbus bench grade`` records it."""

    model_config = ConfigDict(extra="forbid")

    status: Status
    passed: int | None = Field(default=None, ge=0)
    failed: int | None = Field(default=None, ge=0)
    total: int | None = Field(default=None, ge=0)
    #: The hidden tests' frozen commit, and the pull request head they ran against
    #: (``None`` for ``not-run``: the job left no head).
    sha: str = Field(pattern=SHA.pattern)
    head_sha: str | None = Field(default=None, pattern=SHA.pattern)
    #: The validation record the hidden tests were frozen under (``bench validate``).
    validation: str | None = Field(default=None, max_length=64)
    duration_ms: int | None = Field(default=None, ge=0)
    graded_at: str = Field(max_length=64)


def passed(grade: Any, head_sha: str | None) -> bool | None:
    """Whether the job passed its hidden tests, from its stored grade.

    ``None`` when there is no grade, the grader erred, or the grade is of another head
    than the job's own. A job that left no head to test did not pass.
    """
    if not isinstance(grade, dict):
        return None
    status = grade.get("status")
    if status == "not-run":
        return False if head_sha is None else None
    if grade.get("head_sha") != head_sha or status not in ("passed", "failed"):
        return None
    return status == "passed"
