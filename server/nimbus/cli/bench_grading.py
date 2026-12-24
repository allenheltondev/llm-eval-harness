"""Hidden tests, run by Nimbus: the gates of ``validate_bench`` and the runs of ``grade_bench``.

Updraft executes the agents and reports what they did. It never sees a task's hidden tests:
they are a **stored fixture** (:mod:`nimbus.agentjobs.fixture_store`), and they run on a
machine of the stack's own (:mod:`nimbus.worker.bench_validator`).

:func:`validate_task` qualifies a task's hidden tests before any paid run. In a scratch
repository, removed afterwards:

1. fetch the task's ``base`` from the benchmark repository and commit the fixture's files
   beside it. ``hidden/`` is what is overlaid, the reference is ``base`` with
   ``reference.patch`` applied, and each fault is one ``faults/*.patch`` applied to that or to
   ``base``, whichever it is a diff of (:func:`_apply_fault`). A patch that does not apply, or
   a fault's that applies to both, is ``patch_failed``;
2. **isolation**: no file of the fixture may be in the history of the benchmark repository,
   and the hidden ones must be what the tests need (:func:`_hides_nothing`);
3. **base gate**: the hidden files over ``base``, then ``command``: its report must show
   a hidden test *failing*. A command that only exits non-zero (a broken install or build,
   no report) proves nothing ran, and is an error;
4. **reference gate**: the same over the reference: it must *pass*, its report holding
   exactly ``expected_total`` test cases, all passed;
5. both again, ``repeats`` times in all, with the same outcome, counts and test cases
   every time;
6. **sensitivity**: over each fault (a deliberately broken solution) a hidden test must
   *fail*, by the same evidence.

:func:`grade_head` runs a finished job's hidden tests the same way over its pull request head.

A run is read from the JUnit report the command writes (``hidden_tests.report``), never
from what it printed or how it exited: the code under test runs in the same checkout. The
report is removed before the command starts, and a pass must hold the very test cases the
reference ran (their digest is kept with the validation).

Everything is fetched into a *store*; each run gets a new *workspace*, a repository of its own
holding only the tree under test and this task's hidden files (:func:`_workspace`). The command
sees the workspace alone: not the reference or the faults, even in ``.git``.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import secrets
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from nimbus.agentjobs import fixture_store, fixtures, hidden_tests
from nimbus.cli import bench
from nimbus.errors import AppError

#: A task's validation status. Only ``ok`` passes.
OK = "ok"
PASSES_ON_BASE = "passes_on_base"
FAILS_ON_REFERENCE = "fails_on_reference"
FLAKY = "flaky"
MISSES_FAULT = "misses_fault"
PATCH_FAILED = "patch_failed"
EXPOSED = "exposed"
ERROR = "error"

GIT_TIMEOUT_SECONDS = 180
#: For every ref of the benchmark repository, its commits and trees (:func:`published`).
HISTORY_TIMEOUT_SECONDS = 900
DEFAULT_REPEATS = 3
#: How much of a command's output is kept as evidence, and shown when a task is not ok.
OUTPUT_TAIL_CHARS = 4000

_BASE = "refs/nimbus-grading/base"
_TESTS = "refs/nimbus-grading/tests"
#: Only the files overlaid, as a commit of their own: all a workspace gets of the fixtures.
_HIDDEN = "refs/nimbus-grading/hidden"
#: Of the hidden files, those ``base`` has too.
_SUPPORT = "refs/nimbus-grading/support"
_REFERENCE = "refs/nimbus-grading/reference"
_HEAD = "refs/nimbus-grading/head"
_FAULT = "refs/nimbus-grading/fault-{}"


def repository_url(repository: str) -> str:
    """Where the benchmark repository is fetched from. Tests replace this."""
    return f"https://github.com/{repository}"


class _StepError(Exception):
    """A git step or the command could not be carried out: an ``error``. ``code`` names the
    problem without quoting anything of the fixture (the message may name its files)."""

    def __init__(self, message: str, code: str = "git_failed") -> None:
        super().__init__(message)
        self.code = code


class _PatchError(Exception):
    """A fixture's patch does not apply, or a fault's is ambiguous: a verdict on the
    fixture, ``patch_failed``. ``code`` as for :class:`_StepError`."""

    def __init__(self, message: str, code: str = "patch_does_not_apply") -> None:
        super().__init__(message)
        self.code = code


def _git_env() -> dict[str, str]:
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_LITERAL_PATHSPECS": "1"}


def _run_git(
    directory: Path,
    *args: str,
    stdin: bytes = b"",
    env: dict[str, str] | None = None,
    timeout: int = GIT_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[bytes]:
    """One git step in the scratch repository, whatever its exit code."""
    try:
        return subprocess.run(
            ["git", "-C", str(directory), *args],
            input=stdin,
            capture_output=True,
            timeout=timeout,
            env={**_git_env(), **(env or {})},
            check=False,
        )
    except FileNotFoundError:
        raise AppError("hidden tests need `git`") from None
    except subprocess.TimeoutExpired:
        raise _StepError(f"git {args[0]} timed out after {timeout} s", "git_timed_out") from None


def _git_bytes(directory: Path, *args: str, **given: Any) -> bytes:
    """One git step's stdout as it is, or :class:`_StepError`. ``given`` as for
    :func:`_run_git`."""
    done = _run_git(directory, *args, **given)
    if done.returncode != 0:
        last = (done.stderr.decode(errors="replace").strip().splitlines() or [""])[-1]
        raise _StepError(f"git {args[0]} failed (exit {done.returncode}): {last}")
    return done.stdout


def _git(directory: Path, *args: str, **given: Any) -> str:
    """One git step in the scratch repository; its stdout, or :class:`_StepError`."""
    return _git_bytes(directory, *args, **given).decode(errors="replace").strip()


def _fetch(directory: Path, url: str, *refspecs: str) -> None:
    _git(directory, "fetch", "--no-tags", "--depth=1", "--quiet", url, *refspecs)


def _commit(directory: Path, ref: str) -> str:
    return _git(directory, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")


def published(url: str, blobs: set[str]) -> set[str]:
    """Which of ``blobs`` (git's names for files' contents) are in the history of any ref of
    ``url``, pull requests included: what an entrant can read there. Fetches commits and trees
    alone; they name every blob there ever was."""
    scratch = Path(tempfile.mkdtemp(prefix="nimbus-bench-history-"))
    try:
        _git(scratch, "init", "-q")
        _git(
            scratch,
            *("fetch", "--no-tags", "--quiet", "--filter=blob:none", "--no-write-fetch-head"),
            *("--", url, "+refs/*:refs/nimbus-history/*"),
            timeout=HISTORY_TIMEOUT_SECONDS,
        )
        # A blob that was not fetched is listed as `?<name>`, one that was as `<name> <path>`.
        listed = _git_bytes(
            scratch,
            *("rev-list", "--objects", "--all", "--missing=print"),
            env={"GIT_NO_LAZY_FETCH": "1"},
            timeout=HISTORY_TIMEOUT_SECONDS,
        )
        names = (line.lstrip(b"?").split(b" ", 1)[0].decode() for line in listed.splitlines())
        return {name for name in names if name in blobs}
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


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


def _workspace(store: Path, ref: str, *, overlay: str = _HIDDEN) -> Path:
    """A new repository, for one run, with ``ref`` of the store checked out and the hidden
    files over it. Only those two trees are copied, without their history: nothing else the
    store fetched is in it, nor where the store is. ``overlay`` is what goes over ``ref``.
    The caller removes it."""
    workspace = Path(tempfile.mkdtemp(prefix="nimbus-bench-workspace-"))
    try:
        _git(workspace, "init", "-q")
        _git(
            workspace,
            *("fetch", "--no-tags", "--depth=1", "--quiet", "--no-write-fetch-head"),
            *(store.as_uri(), f"+{ref}:{_HEAD}", f"+{overlay}:{overlay}"),
        )
        _git(workspace, "checkout", "-q", "-f", "--detach", _HEAD)
        if _git(workspace, "ls-tree", overlay):
            _git(workspace, "checkout", "-q", overlay, "--", ".")
    except BaseException:
        shutil.rmtree(workspace, ignore_errors=True)
        raise
    return workspace


def _overlay_and_run(
    store: Path,
    ref: str,
    hidden: dict[str, Any],
    timeout_seconds: float,
    sandbox: dict[str, str] | None,
    tests_digest: str | None = None,
    *,
    known: frozenset[str] | None = None,
    seen: dict[str, frozenset[str]] | None = None,
) -> dict[str, Any]:
    """The command in a new workspace of ``ref`` with exactly the hidden files over it."""
    workspace = _workspace(store, ref)
    try:
        return run_command(
            hidden,
            workspace,
            timeout_seconds,
            tests_digest=tests_digest,
            known=known,
            seen=seen,
            sandbox=sandbox,
        )
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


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


def _run_code(run: dict[str, Any]) -> str:
    """The name of what went wrong in a run that is no evidence (:func:`_why_error`,
    :func:`_why_no_evidence`)."""
    if run["timed_out"]:
        return "timed_out"
    if run.get("reason"):
        return str(run["reason"])
    return "could_not_run" if run["status"] == "error" else "no_hidden_test_failed"


#: A failure on base or a fault that is not of a test case the reference ran.
_NOT_THE_HIDDEN_TESTS = (
    "no test case the reference ran failed on {where}: what failed there is not one of the "
    "hidden tests"
)


def _apply_fault(scratch: Path, patch: str, ref: str) -> tuple[str, str]:
    """Commit a fault as ``ref``; the commit, and which shape its patch turned out to be
    (:data:`nimbus.agentjobs.fixtures.FAULT_SEMANTICS`).

    A fault patch is either full (base to faulty) or incremental (reference to faulty), by
    how its case was written, so each is tried on both trees. One that applies to both is
    never guessed at: the wrong tree may not be faulty in the way intended (a broken change
    over bare ``base`` fails the hidden tests for want of the fix alone). That, or applying
    to neither, is :class:`_PatchError`."""
    shas: dict[str, str] = {}
    failures: list[str] = []
    for semantics, onto in ((fixtures.FULL_FAULT, _BASE), (fixtures.INCREMENTAL_FAULT, _REFERENCE)):
        try:
            shas[semantics] = _apply_patch(scratch, patch, onto, ref)
        except _PatchError as exc:
            failures.append(str(exc))
    if not shas:
        raise _PatchError("; ".join(failures), "fault_applies_to_neither_tree")
    if len(shas) > 1:
        raise _PatchError(
            f"ambiguous fault patch: {patch} applies both to base and to "
            "base with reference.patch, so which broken solution it means cannot be told",
            "ambiguous_fault_patch",
        )
    ((semantics, sha),) = shas.items()
    return sha, semantics


def _commit_case(
    scratch: Path, task: dict[str, Any], stored: fixture_store.Files | None
) -> dict[str, str]:
    """Commit the task's stored fixture (``stored``, its files) in the store as ``_TESTS``, and
    what a workspace overlays, alone, as ``_HIDDEN``. Returns the SHA-256 of each file."""
    if stored is None or fixture_store.fixture_id(stored) != task["stored_fixture"]:
        raise _StepError("the files are not the stored fixture's", "stored_fixture_invalid")
    entries = []
    for path, file in stored.items():
        blob = _git(scratch, "hash-object", "-w", "--stdin", stdin=fixture_store.content_of(file))
        mode = "100755" if file["executable"] else "100644"
        entries.append(f"{mode} {blob}\t{path}\0")
    _commit_index(scratch, "".join(entries).encode(), "case", _TESTS)
    files = _read_case(scratch)
    names = [path.split("/", 1)[1] for path in files if path.startswith("hidden/")]
    command = task["hidden_tests"]["command"]
    problems = hidden_tests.command_problems(command, names, "hidden_tests.command")
    if problems:
        raise _StepError("; ".join(problems), "command_not_from_hidden_files")
    # `hidden/` is itself a tree of the checkout's shape: its root goes over the root.
    sha = _git(scratch, "commit-tree", f"{_TESTS}:hidden", "-m", "hidden", env=_PATCH_ENV)
    _git(scratch, "update-ref", _HIDDEN, sha)
    return files


def _commit_index(scratch: Path, entries: bytes, message: str, ref: str) -> None:
    """Commit exactly ``entries`` (``git update-index --index-info``'s) as ``ref``."""
    _git(scratch, "read-tree", "--empty")
    _git(scratch, "update-index", "-z", "--index-info", stdin=entries)
    tree = _git(scratch, "write-tree")
    _git(
        scratch,
        *("update-ref", ref, _git(scratch, "commit-tree", tree, "-m", message, env=_PATCH_ENV)),
    )


def _blobs(scratch: Path, tree: str) -> dict[str, str]:
    """git's name for each file's content under ``tree``, by path."""
    listed = _git_bytes(scratch, "ls-tree", "-r", "-z", tree).decode(errors="surrogateescape")
    found = {}
    for entry in filter(None, listed.split("\0")):
        about, path = entry.split("\t", 1)
        found[path] = about.split(" ")[2]
    return found


def _in_base(scratch: Path) -> set[str]:
    """The stored fixture's hidden files that ``base`` has at the same path: support files
    their author laid over themselves, which hide nothing."""
    base = _blobs(scratch, _BASE)
    return {
        path
        for path, blob in _blobs(scratch, _TESTS).items()
        if path.startswith("hidden/") and base.get(path.removeprefix("hidden/")) == blob
    }


def _published_files(
    scratch: Path, url: str, files: dict[str, str], in_base: set[str]
) -> list[str]:
    """The hashes of the stored fixture's files whose content the benchmark repository holds.

    Those ``in_base`` are not looked for, and a blank file says nothing. One of ``hidden/``
    must be left; whether the tests need it is seen once they have run
    (:func:`_hides_nothing`)."""
    secret = {}
    for path, blob in _blobs(scratch, _TESTS).items():
        if path in in_base:
            continue
        if _git_bytes(scratch, "cat-file", "blob", blob).strip():
            secret[path] = blob
    if not any(path.startswith("hidden/") for path in secret):
        raise _StepError("every file of hidden/ is in base already", "nothing_hidden")
    found = published(url, set(secret.values()))
    return sorted({files[path] for path, blob in secret.items() if blob in found})


def _hides_nothing(
    scratch: Path,
    hidden: dict[str, Any],
    timeout_seconds: float,
    sandbox: dict[str, str] | None,
    tests_digest: str,
    in_base: set[str],
) -> bool:
    """Whether the same tests pass on the reference with only the hidden files ``in_base``
    laid over it: they are then in the repository for any entrant to read, whatever else
    ``hidden/`` holds. Seen by running them, for a command does not say which files its tests
    are in (``pytest`` finds the repository's own)."""
    entries = _git_bytes(scratch, "ls-tree", "-r", "-z", f"{_TESTS}:hidden").split(b"\0")
    support = [
        entry
        for entry in entries
        if entry and "hidden/" + os.fsdecode(entry.split(b"\t", 1)[1]) in in_base
    ]
    _commit_index(scratch, b"".join(entry + b"\0" for entry in support), "support", _SUPPORT)
    workspace = _workspace(scratch, _REFERENCE, overlay=_SUPPORT)
    try:
        run = run_command(
            hidden, workspace, timeout_seconds, tests_digest=tests_digest, sandbox=sandbox
        )
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
    return run["status"] == "passed"


def _read_case(scratch: Path) -> dict[str, str]:
    """The SHA-256 of each of the fixture's files, by path, once it is known to hold all of
    what the gates need."""
    listed = _git_bytes(scratch, "ls-tree", "-r", "-z", _TESTS).decode()
    files: dict[str, str] = {}
    for entry in filter(None, listed.split("\0")):
        about, path = entry.split("\t", 1)
        blob = about.split(" ")[2]
        files[path] = hashlib.sha256(_git_bytes(scratch, "cat-file", "blob", blob)).hexdigest()
    if not any(path.startswith("hidden/") for path in files):
        raise _StepError(f"no {fixtures.HIDDEN_DIR}/ files", "hidden_files_missing")
    if fixtures.REFERENCE_PATCH not in files:
        raise _StepError(f"no {fixtures.REFERENCE_PATCH}", "reference_patch_missing")
    return files


#: The commits patches make are the same wherever they are made.
_PATCH_ENV = {
    f"GIT_{who}_{what}": value
    for who in ("AUTHOR", "COMMITTER")
    for what, value in (
        ("NAME", "nimbus"),
        ("EMAIL", "nimbus@localhost"),
        ("DATE", "1970-01-01T00:00:00Z"),
    )
}


def _apply_patch(scratch: Path, patch: str, onto: str, ref: str) -> str:
    """Commit the tree of ``onto`` with one of the case's patches applied, as ``ref``. It
    applies whole and exactly, or is :class:`_PatchError` naming it."""
    content = _git_bytes(scratch, "cat-file", "blob", f"{_TESTS}:{patch}")
    # In the index only: no checkout filter or line-ending setting touches the content.
    _git(scratch, "read-tree", onto)
    done = _run_git(
        scratch,
        *("-c", "apply.ignoreWhitespace=no"),
        *("apply", "--cached", "--whitespace=nowarn", "-"),
        stdin=content,
    )
    if done.returncode != 0:
        why = "; ".join(done.stderr.decode(errors="replace").strip().splitlines())
        where = "base" if onto == _BASE else "base with reference.patch"
        raise _PatchError(f"{patch} does not apply to {where}: {why[:500]}")
    tree = _git(scratch, "write-tree")
    sha = _git(scratch, "commit-tree", tree, "-p", onto, "-m", patch, env=_PATCH_ENV)
    _git(scratch, "update-ref", ref, sha)
    return sha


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
    *,
    failure: dict[str, str] | None = None,
    before_tests: Callable[[], None] | None = None,
    stored: fixture_store.Files | None = None,
) -> dict[str, Any]:
    """Qualify one task's hidden tests (module docstring) in a scratch repository.

    ``failure``, when given, is filled
    for an ``error`` or a ``patch_failed`` with the ``gate`` it happened at
    (:data:`nimbus.agentjobs.validation_runs.GATES`) and the ``error``'s name, neither of
    which quotes the fixture. ``before_tests``, when given, is called once everything has been
    fetched and before any of the fixture's code runs: git needs no credential after it.
    ``stored`` is the files of the task's ``stored_fixture``."""
    gate = "fetch"
    hidden = task["hidden_tests"]
    result: dict[str, Any] = {
        "task_id": task["id"],
        "status": ERROR,
        "ok": False,
        "key": validation_key(suite, task),
        # What the key covers: the stack holds recorded evidence to it.
        "identity": validation_identity(suite, task),
        "ref": fixtures.hidden_name(task),
        "sha": fixtures.hidden_sha(task),
        "base_sha": task["base"],
        "reference": fixtures.REFERENCE_PATCH,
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
        try:
            _fetch(scratch, repository_url(suite.repository), f"+{task['base']}:{_BASE}")
        except _StepError as exc:
            raise _StepError(str(exc), "base_not_fetchable") from None
        files = _commit_case(scratch, task, stored)
        result["identity"]["files"] = files

        gate = "isolation"
        # There is nothing to ask for by name: what could be read there is the files themselves.
        in_base = _in_base(scratch)
        exposed = _published_files(scratch, repository_url(suite.repository), files, in_base)
        result["isolation"] = {
            "separate_remote": True,
            "checked": [task["stored_fixture"]],
            "exposed": exposed[:100],
        }
        if exposed:
            result["status"] = EXPOSED
            return result

        gate = "patches"
        result["reference_sha"] = _apply_patch(scratch, fixtures.REFERENCE_PATCH, _BASE, _REFERENCE)
        faults = [
            (fault, *_apply_fault(scratch, fault, _FAULT.format(index)))
            for index, fault in enumerate(fixtures.fault_files(files))
        ]

        if before_tests is not None:
            before_tests()
        known: frozenset[str] = frozenset()
        for _ in range(repeats):
            gate = "base"
            base_cases: dict[str, frozenset[str]] = {}
            on_base = _overlay_and_run(
                scratch, _BASE, hidden, timeout_seconds, sandbox, seen=base_cases
            )
            result["base_runs"].append(on_base)
            if on_base["status"] == "error":
                raise _StepError(_why_error(on_base, "base", timeout_seconds), _run_code(on_base))
            if on_base["status"] == "passed":
                result["status"] = PASSES_ON_BASE
                return result
            if not hidden_tests.failed_a_test(on_base):
                raise _StepError(_why_no_evidence(on_base, "base", hidden), _run_code(on_base))
            gate = "reference"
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
                raise _StepError(
                    _why_error(on_reference, "reference", timeout_seconds), _run_code(on_reference)
                )
            if on_reference["status"] != "passed":
                if hidden_tests.failed_a_test(on_reference):
                    result["status"] = FAILS_ON_REFERENCE
                    return result
                if on_reference.get("reason") == hidden_tests.TESTS_DIFFER:
                    result["status"] = FLAKY
                    return result
                raise _StepError(
                    _why_no_evidence(on_reference, "reference", hidden), _run_code(on_reference)
                )
            result["tests_digest"] = on_reference["tests_digest"]
            known = reference_cases["names"]
            # What failed on base must be a test the reference then passed, not a case
            # only the broken run reported.
            on_base["failed_known"] = len(base_cases["failures"] & known)
            if not hidden_tests.failed_a_test(on_base):
                gate = "base"
                raise _StepError(_NOT_THE_HIDDEN_TESTS.format(where="base"), _run_code(on_base))
        for runs in (result["base_runs"], result["reference_runs"]):
            if len({_signature(run) for run in runs}) > 1:
                result["status"] = FLAKY
                return result

        gate = "isolation"
        if _hides_nothing(
            scratch, hidden, timeout_seconds, sandbox, result["tests_digest"], in_base
        ):
            raise _StepError(
                "the same tests pass without the files base does not have", "nothing_hidden"
            )

        gate = "faults"
        for index, (fault, sha, semantics) in enumerate(faults):
            run = _overlay_and_run(
                scratch, _FAULT.format(index), hidden, timeout_seconds, sandbox, known=known
            )
            named = {"fault": fault, "sha": sha, "fault_semantics": semantics}
            result["faults"].append({**named, **run})
            if run["status"] == "error":
                raise _StepError(_why_error(run, f"fault {fault}", timeout_seconds), _run_code(run))
            if run["status"] == "failed" and not hidden_tests.failed_a_test(run):
                raise _StepError(_why_no_evidence(run, f"fault {fault}", hidden), _run_code(run))
        if any(fault["status"] != "failed" for fault in result["faults"]):
            result["status"] = MISSES_FAULT
            return result
        result["status"], result["ok"] = OK, True
        return result
    except _PatchError as exc:
        result["status"], result["error"] = PATCH_FAILED, str(exc)
        if failure is not None:
            failure.update(gate=gate, error=exc.code)
        return result
    except _StepError as exc:
        result["error"] = str(exc)
        if failure is not None:
            failure.update(gate=gate, error=exc.code)
        return result
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def validation_key(suite: bench.Suite, task: dict[str, Any]) -> str:
    """The digest of what a validation covers. Any change to it is another, unvalidated, thing."""
    return fixtures.key_of(validation_identity(suite, task))


def validation_identity(suite: bench.Suite, task: dict[str, Any]) -> dict[str, Any]:
    """Everything one validation covers (:func:`nimbus.agentjobs.fixtures.identity`)."""
    found = fixtures.identity(suite.repository, task, suite.grading)
    assert found is not None
    return found


def _public(result: dict[str, Any]) -> dict[str, Any]:
    """The result as reported and recorded: only a missing report needs command output."""

    def bare(run: dict[str, Any]) -> dict[str, Any]:
        if run.get("reason") == hidden_tests.NO_REPORT:
            return {**run, "output_tail": run.get("output_tail", "")[-OUTPUT_TAIL_CHARS:]}
        return {key: value for key, value in run.items() if key != "output_tail"}

    return {
        **result,
        "base_runs": [bare(run) for run in result["base_runs"]],
        "reference_runs": [bare(run) for run in result["reference_runs"]],
        "faults": [bare(run) for run in result["faults"]],
    }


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
    files: dict[str, str] | None = None,
    *,
    before_tests: Callable[[], None] | None = None,
    stored: fixture_store.Files | None = None,
) -> dict[str, Any]:
    """One job's hidden tests over its pull request head, in a workspace of its own; what was
    fetched to make it is removed before the entrant's code runs. A pass must hold the test
    cases the validation's reference ran (``tests_digest``). ``files`` are the hashes the
    fixture was validated with: it must still have them. ``before_tests``
    and ``stored`` are as for :func:`validate_task`. An ``error`` has its ``code`` too."""
    scratch = Path(tempfile.mkdtemp(prefix="nimbus-bench-grade-"))
    workspace: Path | None = None
    try:
        _git(scratch, "init", "-q")
        url = repository_url(suite.repository)
        try:
            _fetch(scratch, url, f"+{head_sha}:{_HEAD}")
        except _StepError:
            if not pull_request:
                raise
            try:
                _fetch(scratch, url, f"+refs/pull/{pull_request}/head:{_HEAD}")
            except _StepError as exc:
                raise _StepError(str(exc), "head_not_fetchable") from None
        if _commit(scratch, _HEAD) != head_sha:
            raise _StepError("the pull request moved after the job finished", "head_moved")
        if _commit_case(scratch, task, stored) != files:
            raise _StepError(
                "the case's files are not the ones validated (their hashes differ)",
                "case_files_changed",
            )
        workspace = _workspace(scratch, _HEAD)
        shutil.rmtree(scratch)
        if before_tests is not None:
            before_tests()
        run = run_command(
            task["hidden_tests"],
            workspace,
            timeout_seconds,
            tests_digest=tests_digest,
            sandbox=sandbox,
        )
        if run["status"] == "error":
            run["error"] = _why_error(run, "the job's head", timeout_seconds)
            run["code"] = _run_code(run)
        return run
    except _StepError as exc:
        return {"status": "error", "error": str(exc), "code": exc.code, "output_tail": ""}
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        if workspace is not None:
            shutil.rmtree(workspace, ignore_errors=True)
