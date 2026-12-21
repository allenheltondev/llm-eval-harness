"""``nimbus bench validate`` and ``nimbus bench grade``: hidden tests, run by Nimbus.

Updraft executes the agents and reports what they did. It never sees a task's hidden
tests: they live in the suite's **grading remote** (``grading.remote``), a git repository
the benchmark repository's credentials cannot reach, and they run here, on the machine
that holds the suite, with its owner's git credentials.

``validate`` qualifies each task's hidden tests before any paid run. In a scratch
repository, removed afterwards:

1. fetch the task's ``base`` from the benchmark repository, and the hidden ref, the
   ``reference`` and each of the ``faults`` from the grading remote; the hidden ref must
   be at its pinned ``sha``;
2. **isolation**: neither the hidden ref nor the reference, by name or by commit, may be
   retrievable from the benchmark repository;
3. **base gate**: the hidden paths over ``base``, then ``command``: its report must show
   a hidden test *failing*. A command that only exits non-zero (a broken install or build,
   no report) proves nothing ran, and is an error;
4. **reference gate**: the same over ``reference``: it must *pass*, its report holding
   exactly ``expected_total`` test cases, all passed;
5. both again, ``--repeats`` times in all, with the same outcome, counts and test cases
   every time;
6. **sensitivity**: over each fault (a deliberately broken solution) a hidden test must
   *fail*, by the same evidence.

A run is read from the JUnit report the command writes (``hidden_tests.report``), never
from what it printed or how it exited: the code under test runs in the same checkout. The
report is removed before the command starts, and a pass must hold the very test cases the
reference ran (their digest is kept with the validation).

An ``ok`` task is recorded beside the benchmark records, for exactly what was checked.
``bench run`` dispatches no task whose hidden tests have no such record.

``grade`` runs each finished job's hidden tests the same way over its pull request head,
and records the result on the stack (``PUT /agent-jobs/benchmarks/{id}/grades``), where
the report reads it as its primary metric. Each grade names the validation it was made
under, and the stack is told which one each task's jobs are held to
(``PUT .../grading``), so every arm and trial of a task is ranked on one grading
definition. Entrant code runs only inside the suite's container image
(``grading.image``) unless ``--host`` says otherwise.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import json
import os
import secrets
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from nimbus.agentjobs import fixtures, hidden_tests
from nimbus.agentjobs.fixtures import MAX_GRADES_PER_REQUEST
from nimbus.cli import bench, remote, render
from nimbus.config import user_data_dir
from nimbus.errors import AppError

#: A task's validation status. Only ``ok`` passes.
OK = "ok"
PASSES_ON_BASE = "passes_on_base"
FAILS_ON_REFERENCE = "fails_on_reference"
NO_REFERENCE = "no_reference"
FLAKY = "flaky"
MISSES_FAULT = "misses_fault"
NOT_ISOLATED = "not_isolated"
EXPOSED = "exposed"
ERROR = "error"

GIT_TIMEOUT_SECONDS = 180
DEFAULT_REPEATS = 3
MAX_REPEATS = 10
#: How much of a command's output is kept as evidence, and shown when a task is not ok.
OUTPUT_TAIL_CHARS = 4000

#: Beside the benchmark records; the leading dot keeps them outside the benchmark id pattern.
VALIDATED_FILE_NAME = ".validated.json"

_BASE = "refs/nimbus-grading/base"
_TESTS = "refs/nimbus-grading/tests"
_REFERENCE = "refs/nimbus-grading/reference"
_HEAD = "refs/nimbus-grading/head"
_FAULT = "refs/nimbus-grading/fault-{}"


def repository_url(repository: str) -> str:
    """Where the benchmark repository is fetched from. Tests replace this."""
    return f"https://github.com/{repository}"


def grading_remote(suite: bench.Suite) -> str:
    """Where the hidden tests and references live: ``grading.remote``, else the benchmark
    repository itself (which ``validate`` refuses as not isolated)."""
    return suite.grading.get("remote") or repository_url(suite.repository)


def _same_remote(a: str, b: str) -> bool:
    return fixtures.same_remote(a, b)


def isolated(suite: bench.Suite) -> bool:
    """Whether the grading remote is another repository than the one entrants work in."""
    return not _same_remote(grading_remote(suite), repository_url(suite.repository))


def sandbox_of(suite: bench.Suite) -> dict[str, str] | None:
    """The container the hidden tests run in, or ``None`` when the suite names no image."""
    image = suite.grading.get("image")
    if not image:
        return None
    return {
        "runtime": suite.grading.get("runtime") or "docker",
        "image": image,
        "network": suite.grading.get("network") or "none",
    }


class _StepError(Exception):
    """A git step or the command could not be carried out: an ``error``."""


def _git_env() -> dict[str, str]:
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_LITERAL_PATHSPECS": "1"}


def _git(directory: Path, *args: str) -> str:
    """One git step in the scratch repository; its stdout, or :class:`_StepError`."""
    try:
        done = subprocess.run(
            ["git", "-C", str(directory), *args],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            env=_git_env(),
            check=False,
        )
    except FileNotFoundError:
        raise AppError("hidden tests need `git`") from None
    except subprocess.TimeoutExpired:
        raise _StepError(f"git {args[0]} timed out after {GIT_TIMEOUT_SECONDS} s") from None
    if done.returncode != 0:
        last = (done.stderr.strip().splitlines() or [""])[-1]
        raise _StepError(f"git {args[0]} failed (exit {done.returncode}): {last}")
    return done.stdout.strip()


def _fetch(directory: Path, url: str, *refspecs: str) -> None:
    _git(directory, "fetch", "--no-tags", "--depth=1", "--quiet", url, *refspecs)


def _commit(directory: Path, ref: str) -> str:
    return _git(directory, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")


def retrievable(url: str, names: list[str]) -> list[str]:
    """Which of ``names`` (full refs or commit SHAs) can be fetched from ``url``.

    A ref is looked up by name; a commit is asked for outright, in a scratch repository.
    Run with this machine's git credentials, which reach at least what an entrant's do.
    """
    found: list[str] = []
    refs = [name for name in names if not hidden_tests.SHA.match(name)]
    if refs:
        listed = subprocess.run(
            ["git", "ls-remote", "--", url, *refs],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            env=_git_env(),
            check=False,
        )
        if listed.returncode != 0:
            last = (listed.stderr.strip().splitlines() or [""])[-1]
            raise _StepError(f"git ls-remote failed (exit {listed.returncode}): {last}")
        listed_refs = {
            line.split("\t", 1)[1] for line in listed.stdout.splitlines() if "\t" in line
        }
        found += [ref for ref in refs if ref in listed_refs]
    scratch = Path(tempfile.mkdtemp(prefix="nimbus-bench-isolation-"))
    try:
        _git(scratch, "init", "-q")
        for sha in (name for name in names if hidden_tests.SHA.match(name)):
            try:
                _fetch(scratch, url, sha)
            except _StepError:
                continue
            found.append(sha)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return found


# --------------------------------------------------------------------------- #
# Running the command
# --------------------------------------------------------------------------- #


def _argv(command: str, directory: Path, sandbox: dict[str, str] | None, name: str) -> list[str]:
    if sandbox is None:
        return ["/bin/sh", "-c", command]
    return [
        sandbox["runtime"],
        "run",
        "--rm",
        "--name",
        name,
        "--network",
        sandbox["network"],
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--env",
        "HOME=/tmp",
        "--volume",
        f"{directory}:/work",
        "--workdir",
        "/work",
        sandbox["image"],
        "/bin/sh",
        "-c",
        command,
    ]


class _UnsafePathError(Exception):
    """The report's path leaves the checkout: one of its directories is a link."""


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


@contextlib.contextmanager
def _report_parent(directory: Path, relative: str) -> Any:
    """The directory the report is in, as ``(descriptor, file name)``; ``None`` when it
    does not exist.

    The checkout is the entrant's, and may hold a link where a directory of the report's
    path should be (``reports -> /somewhere/else``). So the path is walked one directory
    at a time from the checkout's root, never following a link, and the report is then
    reached through the open directory, not by its path: whatever is removed or read is
    inside the checkout. A link on the way is :class:`_UnsafePathError`.
    """
    *parents, name = relative.split("/")
    at = os.open(directory, _DIR_FLAGS)
    try:
        for part in parents:
            try:
                inner = os.open(part, _DIR_FLAGS, dir_fd=at)
            except FileNotFoundError:
                yield None
                return
            except OSError:
                # ELOOP for a link, ENOTDIR for a file.
                raise _UnsafePathError(part) from None
            os.close(at)
            at = inner
        yield at, name
    finally:
        os.close(at)


def _clear_report(directory: Path, relative: str) -> None:
    """Remove whatever the checkout holds where the report will be written, so that it is
    never taken for the command's own. Raises when it cannot be removed."""
    with _report_parent(directory, relative) as found:
        if found is None:
            return
        at, name = found
        try:
            is_directory = stat.S_ISDIR(os.lstat(name, dir_fd=at).st_mode)
        except FileNotFoundError:
            return
        if is_directory:
            shutil.rmtree(name, dir_fd=at)
        else:
            os.unlink(name, dir_fd=at)


def _read_report(directory: Path, relative: str) -> Any:
    """The report the command left at ``relative``, ``None`` when it left none. A link (the
    file, or a directory on the way to it), or anything but a file of a sane size, is not
    read: the checkout is the entrant's."""
    try:
        with _report_parent(directory, relative) as found:
            if found is None:
                return None
            at, name = found
            try:
                descriptor = os.open(
                    name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=at
                )
            except FileNotFoundError:
                return None
            with os.fdopen(descriptor, "rb") as handle:
                found_stat = os.fstat(handle.fileno())
                if (
                    not stat.S_ISREG(found_stat.st_mode)
                    or found_stat.st_size > hidden_tests.MAX_REPORT_BYTES
                ):
                    return hidden_tests.UNREADABLE
                text = handle.read(hidden_tests.MAX_REPORT_BYTES + 1)
            return hidden_tests.read_report(text.decode("utf-8", errors="replace"))
    except (OSError, _UnsafePathError):
        return hidden_tests.UNREADABLE


def run_command(
    hidden: dict[str, Any],
    directory: Path,
    timeout_seconds: float,
    *,
    tests_digest: str | None = None,
    known: frozenset[str] | None = None,
    seen: dict[str, frozenset[str]] | None = None,
    sandbox: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run the hidden tests' command in the scratch checkout: in the suite's container
    (only the checkout mounted, the suite's network, this user), else ``sh -c`` here.

    The run is read from the report the command writes, which is removed first so that
    one the checkout already held is never taken for it; when it cannot be removed, or its
    path leaves the checkout, the command is not run at all. ``seen``, when given, is
    filled with the report's test cases (``names``) and the failed ones (``failures``)."""
    command = hidden["command"]
    try:
        _clear_report(directory, hidden["report"])
    except (OSError, _UnsafePathError):
        return {
            "status": "error",
            "reason": hidden_tests.UNSAFE_REPORT,
            "exit_code": None,
            "timed_out": False,
            "duration_ms": 0,
            "output_tail": "",
        }
    name = f"nimbus-hidden-tests-{secrets.token_hex(6)}"
    started = time.monotonic()
    try:
        process = subprocess.Popen(
            _argv(command, directory, sandbox, name),
            cwd=directory,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except OSError as exc:
        raise AppError(f"could not start the hidden tests: {exc.strerror or exc}") from None
    timed_out = False
    try:
        output, _ = process.communicate(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        if sandbox is not None:
            # The container outlives its client: stop it by name.
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    [sandbox["runtime"], "kill", name], capture_output=True, timeout=30, check=False
                )
        # The whole group: a test runner's children would otherwise keep running.
        with contextlib.suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
        output, _ = process.communicate()
    code = None if timed_out else process.returncode
    report = None if timed_out else _read_report(directory, hidden["report"])
    if seen is not None and isinstance(report, hidden_tests.Report):
        seen.update(names=report.names, failures=report.failures)
    return {
        **hidden_tests.outcome(
            code,
            report,
            timed_out=timed_out,
            expected_total=hidden["expected_total"],
            tests_digest=tests_digest,
            known=known,
        ),
        "exit_code": code,
        "timed_out": timed_out,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "output_tail": output[-OUTPUT_TAIL_CHARS:],
    }


def _overlay_and_run(
    scratch: Path,
    ref: str,
    hidden: dict[str, Any],
    timeout_seconds: float,
    sandbox: dict[str, str] | None,
    tests_digest: str | None = None,
    *,
    known: frozenset[str] | None = None,
    seen: dict[str, frozenset[str]] | None = None,
) -> dict[str, Any]:
    """A clean checkout of ``ref``, exactly the hidden paths over it, then the command."""
    _git(scratch, "checkout", "-q", "-f", "--detach", ref)
    _git(scratch, "clean", "-q", "-f", "-d", "-x")
    _git(scratch, "checkout", "-q", hidden["sha"], "--", *hidden["paths"])
    return run_command(
        hidden,
        scratch,
        timeout_seconds,
        tests_digest=tests_digest,
        known=known,
        seen=seen,
        sandbox=sandbox,
    )


def _why_error(run: dict[str, Any], where: str, timeout_seconds: float) -> str:
    if run["timed_out"]:
        return f"the command timed out after {timeout_seconds:g} s on {where}"
    if run.get("reason") == "unreadable_report":
        return f"the command's report could not be read as JUnit XML on {where}"
    if run.get("reason") == hidden_tests.UNSAFE_REPORT:
        return (
            f"the report's path on {where} leaves the checkout (a directory of it is a "
            "link) or could not be cleared; the command was not run"
        )
    return f"the command could not run on {where} (exit {run['exit_code']})"


def _why_no_evidence(run: dict[str, Any], where: str, hidden: dict[str, Any]) -> str:
    """Why a run that did not pass is no evidence that a hidden test failed."""
    code = run["exit_code"]
    return {
        hidden_tests.NO_REPORT: f"the command left no report at {hidden['report']} on {where} "
        f"(exit {code}): the hidden tests did not run",
        hidden_tests.EXIT_NONZERO: f"the command exited {code} on {where} with no failing "
        "test in its report",
        hidden_tests.TESTS_MISSING: f"the report on {where} holds {run.get('total')} test "
        f"case(s), {run.get('passed')} passed; expected_total is {hidden['expected_total']}",
        hidden_tests.TESTS_DIFFER: f"the report on {where} holds other test cases than the "
        "first reference run",
        hidden_tests.TESTS_ERRORED: f"{run.get('errored')} test case(s) errored on {where} "
        "before asserting anything (a collection, setup or runner error) and none failed: "
        "the hidden tests must fail by assertion there",
    }.get(run.get("reason") or "", _NOT_THE_HIDDEN_TESTS.format(where=where))


#: A failure on base or a fault that is not of a test case the reference ran.
_NOT_THE_HIDDEN_TESTS = (
    "no test case the reference ran failed on {where}: what failed there is not one of the "
    "hidden tests"
)


def _fetch_tests(scratch: Path, suite: bench.Suite, hidden: dict[str, Any]) -> None:
    """The hidden ref from the grading remote, checked against its pinned commit."""
    _fetch(scratch, grading_remote(suite), f"+{hidden['ref']}:{_TESTS}")
    at = _commit(scratch, _TESTS)
    if at != hidden["sha"]:
        raise _StepError(f"{hidden['ref']} is at {at[:12]}, not the pinned {hidden['sha'][:12]}")


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #


def _signature(run: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(
        run.get(key)
        for key in ("status", "reason", "passed", "failed", "errored", "total", "tests_digest")
    )


def validate_task(
    suite: bench.Suite,
    task: dict[str, Any],
    timeout_seconds: float,
    repeats: int,
    sandbox: dict[str, str] | None,
) -> dict[str, Any]:
    """Qualify one task's hidden tests (module docstring) in a scratch repository."""
    hidden = task["hidden_tests"]
    result: dict[str, Any] = {
        "task_id": task["id"],
        "status": ERROR,
        "ok": False,
        "key": validation_key(suite, task),
        # What the key covers: the stack holds recorded evidence to it.
        "identity": validation_identity(suite, task),
        "ref": hidden["ref"],
        "sha": hidden["sha"],
        "base_sha": task["base"],
        "reference": task.get("reference"),
        "reference_sha": None,
        "expected_total": hidden["expected_total"],
        # The test cases the reference ran: what a graded head must run too.
        "tests_digest": None,
        "image": (sandbox or {}).get("image"),
        "isolation": None,
        "base_runs": [],
        "reference_runs": [],
        "faults": [],
        "error": None,
    }
    scratch = Path(tempfile.mkdtemp(prefix="nimbus-bench-validate-"))
    try:
        _git(scratch, "init", "-q")
        _fetch(scratch, repository_url(suite.repository), f"+{task['base']}:{_BASE}")
        _fetch_tests(scratch, suite, hidden)
        reference = task.get("reference")
        fault_names = task.get("faults") or []
        if reference:
            _fetch(scratch, grading_remote(suite), f"+{reference}:{_REFERENCE}")
            result["reference_sha"] = _commit(scratch, _REFERENCE)
        fault_shas = []
        for index, fault in enumerate(fault_names):
            _fetch(scratch, grading_remote(suite), f"+{fault}:{_FAULT.format(index)}")
            fault_shas.append(_commit(scratch, _FAULT.format(index)))

        if not isolated(suite):
            result["isolation"] = {"separate_remote": False, "checked": [], "exposed": []}
            result["status"] = NOT_ISOLATED
            return result
        secret = [hidden["ref"], hidden["sha"]]
        secret += [reference, result["reference_sha"]] if reference else []
        secret += [*fault_names, *fault_shas]
        secret = list(dict.fromkeys(name for name in secret if name != task["base"]))
        exposed = retrievable(repository_url(suite.repository), secret)
        result["isolation"] = {"separate_remote": True, "checked": secret, "exposed": exposed}
        if exposed:
            result["status"] = EXPOSED
            return result

        known: frozenset[str] = frozenset()
        for _ in range(repeats):
            base_cases: dict[str, frozenset[str]] = {}
            on_base = _overlay_and_run(
                scratch, _BASE, hidden, timeout_seconds, sandbox, seen=base_cases
            )
            result["base_runs"].append(on_base)
            if on_base["status"] == "error":
                raise _StepError(_why_error(on_base, "base", timeout_seconds))
            if on_base["status"] == "passed":
                result["status"] = PASSES_ON_BASE
                return result
            if not hidden_tests.failed_a_test(on_base):
                raise _StepError(_why_no_evidence(on_base, "base", hidden))
            if not reference:
                result["status"] = NO_REFERENCE
                return result
            reference_cases: dict[str, frozenset[str]] = {}
            on_reference = _overlay_and_run(
                scratch,
                _REFERENCE,
                hidden,
                timeout_seconds,
                sandbox,
                result["tests_digest"],
                seen=reference_cases,
            )
            result["reference_runs"].append(on_reference)
            if on_reference["status"] == "error":
                raise _StepError(_why_error(on_reference, "reference", timeout_seconds))
            if on_reference["status"] != "passed":
                if hidden_tests.failed_a_test(on_reference):
                    result["status"] = FAILS_ON_REFERENCE
                    return result
                if on_reference.get("reason") == hidden_tests.TESTS_DIFFER:
                    result["status"] = FLAKY
                    return result
                raise _StepError(_why_no_evidence(on_reference, "reference", hidden))
            result["tests_digest"] = on_reference["tests_digest"]
            known = reference_cases["names"]
            # What failed on base must be a test the reference then passed, not a case
            # only the broken run reported.
            on_base["failed_known"] = len(base_cases["failures"] & known)
            if not hidden_tests.failed_a_test(on_base):
                raise _StepError(_NOT_THE_HIDDEN_TESTS.format(where="base"))
        for runs in (result["base_runs"], result["reference_runs"]):
            if len({_signature(run) for run in runs}) > 1:
                result["status"] = FLAKY
                return result

        for index, (fault, sha) in enumerate(zip(fault_names, fault_shas, strict=True)):
            run = _overlay_and_run(
                scratch, _FAULT.format(index), hidden, timeout_seconds, sandbox, known=known
            )
            result["faults"].append({"fault": fault, "sha": sha, **run})
            if run["status"] == "error":
                raise _StepError(_why_error(run, f"fault {fault}", timeout_seconds))
            if run["status"] == "failed" and not hidden_tests.failed_a_test(run):
                raise _StepError(_why_no_evidence(run, f"fault {fault}", hidden))
        if any(fault["status"] != "failed" for fault in result["faults"]):
            result["status"] = MISSES_FAULT
            return result
        result["status"], result["ok"] = OK, True
        return result
    except _StepError as exc:
        result["error"] = str(exc)
        return result
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def validated_path() -> Path:
    return user_data_dir() / bench.MANIFEST_DIR_NAME / VALIDATED_FILE_NAME


def validation_key(suite: bench.Suite, task: dict[str, Any]) -> str:
    """What a validation covers: the repository, the grading remote, the hidden tests
    (ref, commit, paths, command, expected count), the base, reference and faults they
    ran on, and the image they ran in. Any change to one is another, unvalidated, thing."""
    return fixtures.key_of(validation_identity(suite, task))


def validation_identity(suite: bench.Suite, task: dict[str, Any]) -> dict[str, Any]:
    """Everything one validation covers (:func:`nimbus.agentjobs.fixtures.covered`): what
    the stack holds a recorded validation to (``record_bench_validation``)."""
    return fixtures.covered(
        repository=suite.repository,
        remote=grading_remote(suite),
        hidden=task["hidden_tests"],
        base=task["base"],
        reference=task.get("reference"),
        faults=task.get("faults"),
        sandbox=sandbox_of(suite),
    )


def load_validated() -> dict[str, Any]:
    try:
        data = json.loads(validated_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".grading-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def record_validations(results: list[dict[str, Any]], now: datetime) -> None:
    """Record every ``ok`` task with its evidence, and forget an earlier record of one
    that no longer is. An ``error`` says nothing of the tests and changes nothing."""
    validated = load_validated()
    for result in results:
        if result["ok"]:
            validated[result["key"]] = {
                **_public(result),
                "validated_at": now.isoformat(),
            }
        elif result["status"] != ERROR:
            validated.pop(result["key"], None)
    _atomic_write(validated_path(), validated)


def graded_tasks(suite: bench.Suite) -> list[dict[str, Any]]:
    return [task for task in suite.tasks if task.get("hidden_tests") is not None]


def grading_expectations(suite: bench.Suite, tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """What the stack is told of each task's grading (``PUT .../grading``): that its jobs
    need a hidden-test grade, and the validation every one of them is held to. Nothing of
    the hidden tests themselves beyond the digest of the test cases a pass runs."""
    validated = load_validated()
    return {
        "tasks": [
            {
                "task_id": task["id"],
                "validation": validation_key(suite, task),
                "sha": task["hidden_tests"]["sha"],
                "expected_total": task["hidden_tests"]["expected_total"],
                **(
                    {"tests_digest": digest}
                    if (digest := (validated.get(validation_key(suite, task)) or {}).get(
                        "tests_digest"
                    ))
                    else {}
                ),
            }
            for task in tasks
        ]
    }


def unvalidated_tasks(suite: bench.Suite) -> list[str]:
    """The tasks whose hidden tests have no ``ok`` validation for exactly what the suite
    names now."""
    validated = load_validated()
    return [
        task["id"]
        for task in graded_tasks(suite)
        if not isinstance(validated.get(validation_key(suite, task)), dict)
    ]


def _detail(result: dict[str, Any]) -> str:
    missed = [f["fault"] for f in result["faults"] if f["status"] != "failed"]
    exposed = (result["isolation"] or {}).get("exposed") or []
    return {
        OK: "isolated; a hidden test fails on base, all pass on reference, every time; "
        "catches every fault",
        PASSES_ON_BASE: "the hidden tests pass before the fix",
        FAILS_ON_REFERENCE: "the hidden tests fail on the known-good solution",
        NO_REFERENCE: "fails on base; no `reference` to check a correct solution against",
        FLAKY: "the outcome, the counts or the test cases changed between repeats",
        MISSES_FAULT: "the hidden tests pass a broken solution: " + ", ".join(missed),
        NOT_ISOLATED: "the hidden tests are in the benchmark repository: set grading.remote",
        EXPOSED: "retrievable from the benchmark repository: " + ", ".join(exposed),
        ERROR: result["error"] or "error",
    }[result["status"]]


def _public(result: dict[str, Any]) -> dict[str, Any]:
    """The result as reported and recorded: the commands' output stays on stderr."""

    def bare(run: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in run.items() if key != "output_tail"}

    return {
        **result,
        "base_runs": [bare(run) for run in result["base_runs"]],
        "reference_runs": [bare(run) for run in result["reference_runs"]],
        "faults": [bare(run) for run in result["faults"]],
    }


def _chosen(
    suite: bench.Suite, wanted: list[str], suite_path: Any, err: TextIO
) -> list[dict[str, Any]] | None:
    """The suite's tasks with hidden tests, or only ``--task``'s; ``None`` on a bad name."""
    by_id = {task["id"]: task for task in suite.tasks}
    for task_id in wanted:
        if task_id not in by_id:
            bench._write(err, f"nimbus: --task {task_id!r}: no such task in {suite_path}\n")
            return None
        if by_id[task_id].get("hidden_tests") is None:
            bench._write(err, f"nimbus: --task {task_id!r}: the task has no hidden_tests\n")
            return None
    return [task for task in graded_tasks(suite) if not wanted or task["id"] in wanted]


def _timeout(args: argparse.Namespace, suite: bench.Suite) -> float:
    if args.timeout_seconds is not None:
        return args.timeout_seconds
    return suite.grading.get("timeout_seconds") or bench.DEFAULT_GRADING_TIMEOUT_SECONDS


async def validate(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    suite: bench.Suite = args.bench_suite
    tasks = _chosen(suite, list(dict.fromkeys(args.task or [])), args.suite, err)
    if tasks is None:
        return bench.EXIT_USAGE
    sandbox = sandbox_of(suite)
    if sandbox is None and tasks:
        bench._write(
            err,
            "| warning: no grading.image: the hidden tests run on this machine, not in the "
            "image `bench grade` will use\n",
        )
    results: list[dict[str, Any]] = []
    for task in tasks:
        result = await asyncio.to_thread(
            validate_task, suite, task, _timeout(args, suite), args.repeats, sandbox
        )
        results.append(result)
        bench._write(err, f"| {task['id']}: {result['status']} ({_detail(result)})\n")
        if not result["ok"]:
            runs = [("base", result["base_runs"]), ("reference", result["reference_runs"])]
            runs += [(f"fault {f['fault']}", [f]) for f in result["faults"]]
            for where, found in runs:
                tail = (found[-1].get("output_tail", "") if found else "").rstrip()
                if tail:
                    bench._write(err, f"|   output on {where} (tail):\n{tail}\n")
    if results:
        record_validations(results, datetime.now(UTC))
    else:
        bench._write(err, "| no task has hidden_tests: nothing to validate\n")
    shown = [_public(result) for result in results]
    passed = all(result["ok"] for result in shown)
    document = {
        "type": "benchmark_validation",
        "suite": str(args.suite),
        "repository": suite.repository,
        "ready": sum(1 for result in shown if result["ok"]),
        "tasks_with_hidden_tests": len(graded_tasks(suite)),
        "tasks_without_hidden_tests": len(suite.tasks) - len(graded_tasks(suite)),
        "ok": passed,
        "tasks": shown,
    }
    if args.json:
        bench._write(out, json.dumps(document) + "\n")
    elif shown:
        rows = [[r["task_id"], r["status"], r["sha"][:12], _detail(r)] for r in shown]
        bench._write(out, render.table(rows, ["TASK", "STATUS", "SHA", "DETAIL"]) + "\n")
    bench._write(
        err,
        f"| ready: {document['ready']} of {len(suite.tasks)} task(s)"
        + (
            f" ({document['tasks_without_hidden_tests']} with no hidden_tests)"
            if document["tasks_without_hidden_tests"]
            else ""
        )
        + "\n",
    )
    return bench.EXIT_OK if passed else bench.EXIT_FAILED


# --------------------------------------------------------------------------- #
# Grading
# --------------------------------------------------------------------------- #


def grade_head(
    suite: bench.Suite,
    task: dict[str, Any],
    head_sha: str,
    pull_request: int | None,
    timeout_seconds: float,
    sandbox: dict[str, str] | None,
    tests_digest: str | None = None,
) -> dict[str, Any]:
    """One job's hidden tests over its pull request head, in a scratch repository. A pass
    must hold the test cases the validation's reference ran (``tests_digest``)."""
    hidden = task["hidden_tests"]
    scratch = Path(tempfile.mkdtemp(prefix="nimbus-bench-grade-"))
    try:
        _git(scratch, "init", "-q")
        url = repository_url(suite.repository)
        try:
            _fetch(scratch, url, f"+{head_sha}:{_HEAD}")
        except _StepError:
            if not pull_request:
                raise
            _fetch(scratch, url, f"+refs/pull/{pull_request}/head:{_HEAD}")
        if _commit(scratch, _HEAD) != head_sha:
            raise _StepError("the pull request moved after the job finished")
        _fetch_tests(scratch, suite, hidden)
        run = _overlay_and_run(scratch, _HEAD, hidden, timeout_seconds, sandbox, tests_digest)
        if run["status"] == "error":
            run["error"] = _why_error(run, "the job's head", timeout_seconds)
        return run
    except _StepError as exc:
        return {"status": "error", "error": str(exc), "output_tail": ""}
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def grades_path(benchmark_id: str) -> Path:
    """This machine's evidence for a benchmark's grades, output tails included."""
    return user_data_dir() / bench.MANIFEST_DIR_NAME / f"{benchmark_id}.grades.json"


def _load_grades(benchmark_id: str) -> dict[str, Any]:
    try:
        data = json.loads(grades_path(benchmark_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _trials(report: dict[str, Any], task_id: str) -> list[tuple[str, dict[str, Any]]]:
    """Each finished trial of a task in the report, with its arm."""
    found = []
    for task in report.get("tasks") or []:
        if task.get("task_id") != task_id:
            continue
        for arm, result in (task.get("results") or {}).items():
            for trial in result.get("trials") or []:
                if trial.get("id"):
                    found.append((arm, trial))
    return found


def _current(trial: dict[str, Any], validation: str) -> bool:
    """Whether the trial already has a grade of this head under this validation: the same
    hidden commit, paths, command, report, count and image. A grade made under any other
    is stale, and the job is graded again."""
    grade = trial.get("hidden_tests") or {}
    return (
        grade.get("validation") == validation
        and grade.get("head_sha") == trial.get("head_sha")
        and grade.get("status") in ("passed", "failed", "not-run")
    )


_COUNTS = ("passed", "failed", "errored", "total")

#: A pull request with no recorded head: its final commit is not known, so it is not graded
#: (the branch may have moved since) and not counted as a failure either.
NO_HEAD = "the job's pull request has no recorded head commit"


def grader() -> str:
    """Who ran ``nimbus bench grade``, as recorded with each grade."""
    try:
        return f"nimbus-cli:{getpass.getuser()}"
    except Exception:  # noqa: BLE001 -- no login name in some containers
        return "nimbus-cli"


def _batches(grades: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    size = MAX_GRADES_PER_REQUEST
    return [grades[i : i + size] for i in range(0, len(grades), size)]


async def grade(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    suite: bench.Suite = args.bench_suite
    justification = (getattr(args, "justification", None) or "").strip()
    if args.regrade and not justification:
        bench._write(
            err,
            "nimbus: --regrade needs --justification: a different grade replaces the one on "
            "record only with a written reason, stored with it\n",
        )
        return bench.EXIT_USAGE
    tasks = _chosen(suite, list(dict.fromkeys(args.task or [])), args.suite, err)
    if tasks is None:
        return bench.EXIT_USAGE
    if not tasks:
        bench._write(err, f"nimbus: --suite {args.suite}: no task has hidden_tests to grade\n")
        return bench.EXIT_USAGE
    unvalidated = [task["id"] for task in tasks if task["id"] in unvalidated_tasks(suite)]
    if unvalidated:
        bench._write(
            err,
            f"nimbus: not graded: hidden tests not validated for {', '.join(unvalidated)}: "
            f"nimbus bench validate --suite {args.suite}\n",
        )
        return bench.EXIT_USAGE
    sandbox = sandbox_of(suite)
    if sandbox is None and not args.host:
        bench._write(
            err,
            "nimbus: not graded: the suite names no grading.image, and entrant code runs "
            "only in a container; pass --host to run it on this machine anyway\n",
        )
        return bench.EXIT_USAGE

    manifest = bench.load_manifest(args.benchmark_id) or {}
    async with bench.report_api(args, err) as api:
        try:
            report = await bench.fetch_report(
                api,
                args.benchmark_id,
                stack=args.stack or manifest.get("stack"),
                since=args.since
                or manifest.get("since")
                or bench.benchmark_since(args.benchmark_id, datetime.now(UTC)),
                teams=manifest.get("teams"),
                tasks=manifest.get("tasks"),
                trials=manifest.get("trials"),
            )
        except remote.RemoteNotFoundError:
            raise AppError(f"no benchmark {args.benchmark_id!r} has reported yet") from None

        validated = load_validated()
        # Every arm and trial of a task is held to the validation graded under now.
        await api.put(
            f"/agent-jobs/benchmarks/{args.benchmark_id}/grading",
            grading_expectations(suite, tasks),
        )
        rows: list[dict[str, Any]] = []
        grades: list[dict[str, Any]] = []
        evidence = _load_grades(args.benchmark_id)
        refused: list[dict[str, Any]] = []
        skipped = 0
        graded_by = grader()
        for task in tasks:
            hidden = task["hidden_tests"]
            key = validation_key(suite, task)
            for arm, trial in _trials(report, task["id"]):
                if _current(trial, key) and not args.regrade:
                    skipped += 1
                    continue
                head = trial.get("head_sha")
                if head:
                    run = await asyncio.to_thread(
                        grade_head,
                        suite,
                        task,
                        head,
                        trial.get("pull_request"),
                        _timeout(args, suite),
                        sandbox,
                        (validated.get(key) or {}).get("tests_digest"),
                    )
                elif trial.get("pull_request"):
                    run = {"status": "error", "error": NO_HEAD, "output_tail": ""}
                else:
                    run = {"status": "not-run", "output_tail": ""}
                entry = {
                    "status": run["status"],
                    **({"reason": run["reason"]} if run.get("reason") else {}),
                    **{k: run[k] for k in _COUNTS if run.get(k) is not None},
                    "sha": hidden["sha"],
                    **({"head_sha": head} if head else {}),
                    "validation": key,
                    **(
                        {"duration_ms": run["duration_ms"]}
                        if run.get("duration_ms") is not None
                        else {}
                    ),
                    **(
                        {"tests_digest": digest}
                        if (digest := (validated.get(key) or {}).get("tests_digest"))
                        else {}
                    ),
                    "graded_at": datetime.now(UTC).isoformat(),
                    "graded_by": graded_by,
                }
                grades.append({"job": trial["id"], "hidden_tests": entry})
                row = {
                    "task_id": task["id"],
                    "arm": arm,
                    "trial": trial.get("trial"),
                    "job": trial["id"],
                    **entry,
                    **({"error": run["error"]} if run.get("error") else {}),
                }
                rows.append(row)
                evidence[trial["id"]] = {
                    **row,
                    "validated_at": (validated.get(entry["validation"]) or {}).get("validated_at"),
                    "image": (sandbox or {}).get("image"),
                    "output_tail": run.get("output_tail", ""),
                }
                counts = (
                    f" {entry['passed']}/{entry['total']}" if entry.get("total") is not None else ""
                )
                why = (
                    f" ({run.get('error') or run.get('reason')})"
                    if (run.get("error") or run.get("reason"))
                    else ""
                )
                where = f"{task['id']} x {arm} #{trial.get('trial')}"
                bench._write(err, f"| {where}: {entry['status']}{counts}{why}\n")
        if grades:
            _atomic_write(grades_path(args.benchmark_id), evidence)
            for batch in _batches(grades):
                body: dict[str, Any] = {"grades": batch}
                if args.regrade:
                    body.update(regrade=True, justification=justification)
                answer = await api.put(f"/agent-jobs/benchmarks/{args.benchmark_id}/grades", body)
                for result in (answer or {}).get("results") or []:
                    if result.get("outcome") == "refused":
                        refused.append(result)
    for result in refused:
        bench._write(
            err,
            f"nimbus: not recorded: {result.get('job')}: {result.get('reason') or 'refused'}\n",
        )
    errors = sum(1 for row in rows if row["status"] == "error")
    bench._write(
        err,
        f"| graded {len(rows)} job(s)"
        + (f"; {skipped} already graded" if skipped else "")
        + (f"; {errors} could not be graded" if errors else "")
        + f"\n| report: nimbus bench report {args.benchmark_id}\n",
    )
    document = {
        "type": "benchmark_grades",
        "benchmark_id": args.benchmark_id,
        "graded": len(rows),
        "already_graded": skipped,
        "errors": errors,
        "refused": [result.get("job") for result in refused],
        "grades": rows,
    }
    if args.json:
        bench._write(out, json.dumps(document) + "\n")
    elif rows:
        table = [
            [
                r["task_id"],
                r["arm"],
                str(r["trial"] or "-"),
                r["status"],
                f"{r['passed']}/{r['total']}" if r.get("total") is not None else "-",
                (r.get("head_sha") or "-")[:12],
            ]
            for r in rows
        ]
        headers = ["TASK", "ARM", "TRIAL", "STATUS", "PASSED", "HEAD"]
        bench._write(out, render.table(table, headers) + "\n")
    return bench.EXIT_FAILED if errors or refused else bench.EXIT_OK
