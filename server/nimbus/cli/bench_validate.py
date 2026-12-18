"""``nimbus bench validate``: check a suite's hidden tests before any paid run.

A hidden test that passes before the fix, or fails on a correct solution, grades
noise. For every case with ``hidden_tests``, in a scratch repository on this
machine (the user's own git credentials; nothing is dispatched):

1. fetch the case's ``base`` (default: the repository's default branch), its
   hidden ref and, when named, its ``reference``;
2. check that the hidden ref is at the pinned ``sha`` (when the file gives one);
3. check out ``base``, check out exactly the hidden ``paths`` from that commit
   over it, run ``command``: it must **fail**;
4. the same on ``reference``: it must **pass**.

Steps 2-3 are what Updraft's runner does with a job's final head
(``deploy/aws-microvm/image/runner/hidden-tests.mjs``), so a case that validates
here is overlaid there the same way.

An ``ok`` case is recorded in the local data directory, beside the run manifests;
``bench run`` warns about hidden tests with no such record at their pinned SHA.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from nimbus.cli import bench, render
from nimbus.cli.bench_report_counts import parse_counts
from nimbus.config import user_data_dir
from nimbus.errors import AppError

#: A case's status. Only ``ok`` passes; ``no_reference`` means the base check held
#: but there was no known-good solution to run the tests against.
OK = "ok"
PASSES_ON_BASE = "passes_on_base"
FAILS_ON_REFERENCE = "fails_on_reference"
ERROR = "error"
NO_REFERENCE = "no_reference"

#: Each git step's time limit (Updraft's runner allows the same).
GIT_TIMEOUT_SECONDS = 180
#: The test command's time limit, per run (``--timeout-seconds``); Updraft's
#: budget for the whole step is ten minutes.
DEFAULT_COMMAND_TIMEOUT_SECONDS = 600.0
#: How much of a command's output is shown when a case is not ``ok``.
OUTPUT_TAIL_CHARS = 2000
#: Exit codes that mean the command never ran as a test (Updraft's ``hiddenTestsOutcome``).
_NOT_RUN_CODES = {125, 126, 127}

#: Beside the run manifests; the leading dot keeps it outside the run id pattern.
VALIDATED_FILE_NAME = ".validated.json"
#: Each case's last outcome at an exact base and hidden commit, whatever it was (#97).
OUTCOMES_FILE_NAME = ".validation-outcomes.json"

_BASE_REF = "refs/nimbus-validate/base"
_REFERENCE_REF = "refs/nimbus-validate/reference"
_TESTS_REF = "refs/nimbus-validate/tests"


def clone_url(repository: str) -> str:
    """Where the suite's repository is fetched from. Tests replace this."""
    return f"https://github.com/{repository}"


class _StepError(Exception):
    """A git step or the command could not be carried out; the case is ``error``."""


def _git(directory: Path, *args: str) -> str:
    """One git step in the scratch repository; its stdout, or :class:`_StepError`."""
    try:
        done = subprocess.run(
            ["git", "-C", str(directory), *args],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_LITERAL_PATHSPECS": "1"},
            check=False,
        )
    except FileNotFoundError:
        raise AppError("`bench validate` needs `git`") from None
    except subprocess.TimeoutExpired:
        raise _StepError(f"git {args[0]} timed out after {GIT_TIMEOUT_SECONDS} s") from None
    if done.returncode != 0:
        last = (done.stderr.strip().splitlines() or [""])[-1]
        raise _StepError(f"git {args[0]} failed (exit {done.returncode}): {last}")
    return done.stdout.strip()


def run_command(
    command: str, directory: Path, timeout_seconds: float, *, expected_total: int | None = None
) -> dict[str, Any]:
    """Run the suite's test command in the scratch checkout, as Updraft does (``sh -c``).

    Pinned suites use the hidden runner report and exit rules. Unpinned suites use exit status.
    """
    if expected_total is not None:
        # Only the launcher's fd 3 reaches the report pipe, as on the runner.
        command = "exec 3>&1 1>&2\n" + command
    started = time.monotonic()
    process = subprocess.Popen(
        ["/bin/sh", "-c", command],
        cwd=directory,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if expected_total is not None else subprocess.STDOUT,
        text=True,
        errors="replace",
        start_new_session=True,
    )
    timed_out = False
    try:
        output, diagnostics = process.communicate(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        # The whole group: a test runner's children would otherwise keep running.
        with contextlib.suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
        output, diagnostics = process.communicate()
    code = None if timed_out else process.returncode
    if timed_out or code in _NOT_RUN_CODES or (code is not None and code < 0):
        outcome = "error"
    elif expected_total is None:
        outcome = "passed" if code == 0 else "failed"
    else:
        counts = parse_counts(output)
        if code != 0:
            # No summary can mean a build failure. All passing but nonzero is a grader error.
            outcome = "error" if counts and counts.failed == 0 else "failed"
        elif counts and counts.failed > 0:
            outcome = "failed"
        elif counts and counts.passed > 0 and counts.passed == counts.total == expected_total:
            outcome = "passed"
        else:
            outcome = "error"
    return {
        "outcome": outcome,
        "exit_code": code,
        "timed_out": timed_out,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "output_tail": ((diagnostics or "") + output)[-OUTPUT_TAIL_CHARS:],
    }


def _why_error(run: dict[str, Any], where: str, timeout_seconds: float) -> str:
    if run["timed_out"]:
        return f"the command timed out after {timeout_seconds:g} s on {where}"
    if (
        run["exit_code"] is not None
        and run["exit_code"] >= 0
        and run["exit_code"] not in _NOT_RUN_CODES
    ):
        return f"bad report on {where} (exit {run['exit_code']}): check fd 3 and expectedTotal"
    return f"the command could not run on {where} (exit {run['exit_code']})"


def validate_case(repository: str, case: dict[str, Any], timeout_seconds: float) -> dict[str, Any]:
    """Check one case's hidden tests in a scratch repository, removed afterwards."""
    hidden = case["hidden_tests"]
    result: dict[str, Any] = {
        "case_id": case["id"],
        "status": ERROR,
        "ok": False,
        "ref": hidden["ref"],
        "sha": hidden.get("sha"),
        "base": case.get("base"),
        "base_sha": None,
        "reference": case.get("reference"),
        "reference_sha": None,
        "base_run": None,
        "reference_run": None,
        "error": None,
    }
    scratch = Path(tempfile.mkdtemp(prefix="nimbus-bench-validate-"))
    try:
        _git(scratch, "init", "-q")
        refspecs = [f"+{case.get('base') or 'HEAD'}:{_BASE_REF}", f"+{hidden['ref']}:{_TESTS_REF}"]
        if case.get("reference"):
            refspecs.append(f"+{case['reference']}:{_REFERENCE_REF}")
        _git(
            scratch, "fetch", "--no-tags", "--depth=1", "--quiet", clone_url(repository), *refspecs
        )
        at = _git(scratch, "rev-parse", "--verify", "--quiet", f"{_TESTS_REF}^{{commit}}")
        if hidden.get("sha") and at != hidden["sha"]:
            raise _StepError(
                f"{hidden['ref']} is at {at[:12]}, not the pinned {hidden['sha'][:12]}"
            )
        result["sha"] = at
        result["base_sha"] = _git(
            scratch, "rev-parse", "--verify", "--quiet", f"{_BASE_REF}^{{commit}}"
        )

        def overlay_and_run(ref: str) -> dict[str, Any]:
            # A clean checkout of the head, then exactly the hidden paths over it.
            _git(scratch, "checkout", "-q", "-f", "--detach", ref)
            _git(scratch, "clean", "-q", "-f", "-d", "-x")
            _git(scratch, "checkout", "-q", at, "--", *hidden["paths"])
            return run_command(
                hidden["command"],
                scratch,
                timeout_seconds,
                expected_total=hidden.get("expectedTotal"),
            )

        on_base = result["base_run"] = overlay_and_run(_BASE_REF)
        if on_base["outcome"] == "error":
            raise _StepError(_why_error(on_base, "base", timeout_seconds))
        if on_base["outcome"] == "passed":
            result["status"] = PASSES_ON_BASE
            return result
        if not case.get("reference"):
            result["status"] = NO_REFERENCE
            return result
        result["reference_sha"] = _git(
            scratch, "rev-parse", "--verify", "--quiet", f"{_REFERENCE_REF}^{{commit}}"
        )
        on_reference = result["reference_run"] = overlay_and_run(_REFERENCE_REF)
        if on_reference["outcome"] == "error":
            raise _StepError(_why_error(on_reference, "reference", timeout_seconds))
        result["status"] = OK if on_reference["outcome"] == "passed" else FAILS_ON_REFERENCE
        result["ok"] = result["status"] == OK
        return result
    except _StepError as exc:
        result["error"] = str(exc)
        return result
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


# --------------------------------------------------------------------------- #
# The validation record
# --------------------------------------------------------------------------- #


def validated_path() -> Path:
    return user_data_dir() / bench.MANIFEST_DIR_NAME / VALIDATED_FILE_NAME


def validation_key(repository: str, case: dict[str, Any]) -> str:
    """What a validation covers: the repository, the pinned hidden tests (ref, SHA,
    paths, command, expected count) and the base and reference they were run on. Any change to
    one of them is a different, unvalidated, thing."""
    hidden = case["hidden_tests"]
    covered = {
        "repository": repository,
        "ref": hidden["ref"],
        "sha": hidden.get("sha"),
        "paths": list(hidden["paths"]),
        "command": hidden["command"],
        **(
            {"expectedTotal": hidden["expectedTotal"], "report_version": 1}
            if "expectedTotal" in hidden
            else {}
        ),
        "base": case.get("base"),
        "reference": case.get("reference"),
    }
    return hashlib.sha256(json.dumps(covered, sort_keys=True).encode()).hexdigest()


def load_validated() -> dict[str, Any]:
    try:
        data = json.loads(validated_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def outcomes_path() -> Path:
    return user_data_dir() / bench.MANIFEST_DIR_NAME / OUTCOMES_FILE_NAME


def outcome_key(repository: str, hidden: dict[str, Any], base_sha: str) -> str:
    """What an outcome at a base holds for: the repository, the hidden tests at their exact
    commit (ref, SHA, paths, command, expected count) and the exact base commit."""
    covered = {
        "repository": repository,
        "ref": hidden["ref"],
        "sha": hidden.get("sha"),
        "paths": list(hidden["paths"]),
        "command": hidden["command"],
        "expectedTotal": hidden.get("expectedTotal"),
        "base_sha": base_sha,
    }
    return hashlib.sha256(json.dumps(covered, sort_keys=True).encode()).hexdigest()


def _load(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def base_outcomes(suite: bench.Suite) -> dict[str, str]:
    """Each case's last validation status at the base its arms are pinned to and its pinned
    hidden commit (call after :func:`nimbus.cli.bench.pin_bases`); a case never checked
    there is left out. An ``error`` is never recorded: it says nothing of the tests."""
    recorded = _load(outcomes_path())
    found = {}
    for case in suite.cases:
        hidden = case.get("hidden_tests")
        if hidden is None or not hidden.get("sha") or not case.get("base_sha"):
            continue
        entry = recorded.get(outcome_key(suite.repository, hidden, case["base_sha"]))
        if isinstance(entry, dict) and isinstance(entry.get("status"), str):
            found[case["id"]] = entry["status"]
    return found


def _atomic_write(path: Path, data: dict[str, Any], prefix: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=prefix, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def record_validations(
    repository: str, checked: list[tuple[dict[str, Any], dict[str, Any]]], now: datetime
) -> None:
    """Record every ``ok`` case, and forget an earlier record of one that no longer is;
    written to a temporary file and moved into place, as the run manifest is. Every outcome
    but ``error`` is also kept by the exact base and hidden commit it ran on
    (:func:`base_outcomes`), so a run can refuse a base its tests already pass on."""
    outcomes = _load(outcomes_path())
    for case, result in checked:
        if result["sha"] is None or result["base_sha"] is None or result["status"] == ERROR:
            continue
        hidden = {**case["hidden_tests"], "sha": result["sha"]}
        outcomes[outcome_key(repository, hidden, result["base_sha"])] = {
            "repository": repository,
            "case_id": case["id"],
            "status": result["status"],
            "sha": result["sha"],
            "base_sha": result["base_sha"],
            "checked_at": now.isoformat(),
        }
    _atomic_write(outcomes_path(), outcomes, ".outcomes-")
    validated = load_validated()
    for case, result in checked:
        if result["sha"] is None:
            continue
        pinned = {**case, "hidden_tests": {**case["hidden_tests"], "sha": result["sha"]}}
        key = validation_key(repository, pinned)
        if result["ok"]:
            validated[key] = {
                "repository": repository,
                "case_id": case["id"],
                "ref": result["ref"],
                "sha": result["sha"],
                "base_sha": result["base_sha"],
                "reference_sha": result["reference_sha"],
                "validated_at": now.isoformat(),
            }
        else:
            validated.pop(key, None)
    path = validated_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".validated-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(validated, handle, indent=2)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def resolve_ref(repository: str, ref: str) -> str | None:
    """The commit ``ref`` (a branch, tag, full ref or ``HEAD``) names in the repository
    now, by ``git ls-remote`` as :func:`nimbus.cli.bench.ls_remote` does; ``None`` when
    it names none or the lookup fails. Tests replace this."""
    try:
        listed = subprocess.run(
            ["git", "ls-remote", "--", clone_url(repository), ref, f"{ref}^{{}}"],
            capture_output=True,
            text=True,
            timeout=bench.LS_REMOTE_TIMEOUT_SECONDS,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if listed.returncode != 0:
        return None
    found = dict(
        reversed(line.split("\t", 1)) for line in listed.stdout.splitlines() if "\t" in line
    )
    # The order `git fetch` resolves a short name in; an annotated tag's commit is its `^{}` line.
    for name in (ref, f"refs/{ref}", f"refs/tags/{ref}", f"refs/heads/{ref}"):
        sha = found.get(f"{name}^{{}}") or found.get(name)
        if sha and bench._HIDDEN_SHA.fullmatch(sha):
            return sha
    return None


def unvalidated_cases(suite: bench.Suite) -> list[str]:
    """The cases whose hidden tests have no ``ok`` validation at their pinned SHA
    (call after :func:`nimbus.cli.bench.pin_hidden_tests`).

    A record counts only while the case's ``base`` and ``reference`` still name the
    commits it was validated on: each distinct ref is looked up once (a full SHA needs
    no lookup), and one that has moved, or cannot be looked up, leaves the case unvalidated.
    """
    validated = load_validated()
    resolved: dict[str, str | None] = {}

    def current(ref: str) -> str | None:
        if bench._HIDDEN_SHA.fullmatch(ref):
            return ref
        if ref not in resolved:
            resolved[ref] = resolve_ref(suite.repository, ref)
        return resolved[ref]

    def still_valid(case: dict[str, Any]) -> bool:
        record = validated.get(validation_key(suite.repository, case))
        if not isinstance(record, dict):
            return False
        for ref, key in (
            # The commit the run pins its arms to (bench.pin_bases), once pinned.
            (case.get("base_sha") or case.get("base") or "HEAD", "base_sha"),
            (case["reference"], "reference_sha"),
        ):
            now = current(ref)
            if now is None or now != record.get(key):
                return False
        return True

    return [
        case["id"]
        for case in suite.cases
        if case.get("hidden_tests") is not None and not still_valid(case)
    ]


def run_warning(suite: bench.Suite, suite_path: Any, cases: list[str] | None = None) -> str | None:
    """``bench run``'s one line about hidden tests never validated (``cases``, else looked
    up), or ``None``."""
    cases = unvalidated_cases(suite) if cases is None else cases
    if not cases:
        return None
    return (
        f"| warning: hidden tests never validated at their pinned SHA for {len(cases)} case(s) "
        f"({', '.join(cases)}): nimbus bench validate --suite {suite_path}\n"
    )


# --------------------------------------------------------------------------- #
# The command
# --------------------------------------------------------------------------- #


def _detail(result: dict[str, Any]) -> str:
    return {
        OK: "fails on base, passes on reference",
        PASSES_ON_BASE: "the hidden tests pass before the fix",
        FAILS_ON_REFERENCE: "the hidden tests fail on the known-good solution",
        NO_REFERENCE: "fails on base; no `reference` to check a correct solution against",
        ERROR: result["error"] or "error",
    }[result["status"]]


def _public(result: dict[str, Any]) -> dict[str, Any]:
    """The result as reported: the commands' output stays on stderr."""
    shown = dict(result)
    for key in ("base_run", "reference_run"):
        if shown[key] is not None:
            shown[key] = {k: v for k, v in shown[key].items() if k != "output_tail"}
    return shown


async def validate(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    suite: bench.Suite = args.bench_suite
    wanted = list(dict.fromkeys(args.case or []))
    by_id = {case["id"]: case for case in suite.cases}
    for case_id in wanted:
        if case_id not in by_id:
            bench._write(err, f"nimbus: --case {case_id!r}: no such case in {args.suite}\n")
            return bench.EXIT_USAGE
        if by_id[case_id].get("hidden_tests") is None:
            bench._write(err, f"nimbus: --case {case_id!r}: the case has no hidden_tests\n")
            return bench.EXIT_USAGE
    cases = [
        case
        for case in suite.cases
        if case.get("hidden_tests") is not None and (not wanted or case["id"] in wanted)
    ]
    timeout = (
        args.timeout_seconds
        if args.timeout_seconds is not None
        else DEFAULT_COMMAND_TIMEOUT_SECONDS
    )
    checked: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for case in cases:
        result = await asyncio.to_thread(validate_case, suite.repository, case, timeout)
        checked.append((case, result))
        bench._write(err, f"| {case['id']}: {result['status']} ({_detail(result)})\n")
        if not result["ok"]:
            for name in ("base_run", "reference_run"):
                tail = (result[name] or {}).get("output_tail", "").rstrip()
                if tail:
                    where = name.removesuffix("_run")
                    bench._write(err, f"|   output on {where} (tail):\n{tail}\n")
    if checked:
        record_validations(suite.repository, checked, datetime.now(UTC))
    else:
        bench._write(err, "| no case has hidden_tests: nothing to validate\n")
    results = [_public(result) for _, result in checked]
    passed = all(result["ok"] for result in results)
    document = {
        "type": "benchmark_validation",
        "suite": str(args.suite),
        "repository": suite.repository,
        "ok": passed,
        "cases": results,
    }
    if args.json:
        bench._write(out, json.dumps(document) + "\n")
    elif results:
        rows = [[r["case_id"], r["status"], (r["sha"] or "-")[:12], _detail(r)] for r in results]
        bench._write(out, render.table(rows, ["CASE", "STATUS", "SHA", "DETAIL"]) + "\n")
    return bench.EXIT_OK if passed else bench.EXIT_FAILED
