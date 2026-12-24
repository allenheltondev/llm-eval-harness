"""Grading fixtures on stored benches and suite versions, and the evidence recorded of them.

A benchmark task graded by hidden tests carries a **grading fixture**: the commit every team
starts from (``base``), the image its hidden tests run in (``grading.image``, pinned by
digest), a **stored fixture** (``stored_fixture``: the hidden tests, the known-good reference
and the deliberately broken faults, kept in Nimbus and named by the digest of their files,
:mod:`nimbus.agentjobs.fixture_store`), and how the tests are run (``hidden_tests``:
``command``, ``report``, ``expected_total``). No test content is ever part of a task.

Fixtures used to live in a private git repository, named by ref or by freeze commit
(``fixture_source``). A task stored with one is **retired** (:func:`retired`): its identity,
evidence and grades are read as before, but no new task may name one, and none is validated,
dispatched or graded by one again.

Everything a fixture names is one **validation identity** (:func:`identity`,
:func:`validation_key`). Change any field and it is another, unvalidated, identity.

:func:`validation_problems` checks a validation's internal consistency,
:func:`grade_problems` a job grade's. Both name the field at fault; nothing is coerced.

This module is pure: it reads and writes nothing.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from nimbus.agentjobs import hidden_tests

#: The most job grades one request records.
MAX_GRADES_PER_REQUEST = 200

#: The fields of a task that make up its fixture (``base`` may stand alone: a pinned task).
FIXTURE_KEYS = (
    "base",
    "grading",
    "fixture_source",
    "stored_fixture",
    "hidden_tests",
    "reference",
    "faults",
)
#: The fields whose presence makes a task graded; with any of them, all of
#: :data:`REQUIRED_GRADED` must be there too.
GRADED_KEYS = ("grading", "stored_fixture", "hidden_tests")
REQUIRED_GRADED = ("base", "hidden_tests", "stored_fixture")
#: What a task named its fixture by when that lived in a git repository of its own.
RETIRED_KEYS = ("fixture_source", "reference", "faults")
#: Why a task that still does is not validated, dispatched or graded.
FIXTURE_RETIRED = "fixture_retired"
USE_STORED = (
    "fixtures are kept in Nimbus: upload the case with `nimbus bench fixture push` and name "
    "its id as stored_fixture"
)
#: What a case directory holds.
HIDDEN_DIR = "hidden"
REFERENCE_PATCH = "reference.patch"
FAULTS_DIR = "faults"
#: What a fault patch is a diff of: ``base`` (full), or the reference (incremental).
FULL_FAULT = "base+fault"
INCREMENTAL_FAULT = "reference+fault"
FAULT_SEMANTICS = (FULL_FAULT, INCREMENTAL_FAULT)
#: The most files one case may hold: their hashes are stored with its validation.
MAX_CASE_FILES = 1000
GRADING_KEYS = {"image", "runtime", "network"}
RUNTIMES = ("docker", "podman")
DEFAULT_RUNTIME = "docker"
DEFAULT_NETWORK = "none"
MAX_FAULTS = 20
#: A container image pinned by digest: ``name[:tag]@sha256:<64 hex>``.
IMAGE_DIGEST = re.compile(r"^[a-z0-9][a-z0-9._/:-]{0,300}@sha256:[0-9a-f]{64}$")
_NETWORK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
VALIDATION_KEY = re.compile(r"^[0-9a-f]{64}$")

#: ``nimbus bench validate``'s statuses. Only ``ok`` validates a task.
VALIDATION_STATUSES = (
    "ok",
    "passes_on_base",
    "fails_on_reference",
    "no_reference",
    "flaky",
    "misses_fault",
    "patch_failed",
    "not_isolated",
    "exposed",
    "error",
)


class FixtureError(ValueError):
    """A fixture that cannot be stored, with every problem found in it."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


# --------------------------------------------------------------------------- #
# Checking a fixture
# --------------------------------------------------------------------------- #


def grading_problems(raw: Any, where: str) -> tuple[dict[str, Any], list[str]]:
    """A ``grading`` mapping, checked: a digest-pinned ``image``, with an optional ``runtime``
    and ``network``."""
    if not isinstance(raw, Mapping):
        return {}, [f"{where}: expected an object of image (runtime, network)"]
    problems = [
        f"{where}: unknown key {key!r} (expected: {', '.join(sorted(GRADING_KEYS))})"
        for key in sorted(set(raw) - GRADING_KEYS - {"remote"}, key=str)
    ]
    if raw.get("remote") is not None:
        problems.append(f"{where}.remote: no longer supported; {USE_STORED}")
    found: dict[str, Any] = {}
    image = raw.get("image")
    if not isinstance(image, str) or not IMAGE_DIGEST.match(image):
        problems.append(
            f"{where}.image: expected a container image pinned by digest, "
            "e.g. node:22@sha256:<64 hex>"
        )
    else:
        found["image"] = image
    runtime = raw.get("runtime")
    if runtime is not None:
        if runtime in RUNTIMES:
            found["runtime"] = runtime
        else:
            problems.append(f"{where}.runtime: expected one of {', '.join(RUNTIMES)}")
    network = raw.get("network")
    if network is not None:
        if isinstance(network, str) and _NETWORK.match(network):
            found["network"] = network
        else:
            problems.append(f"{where}.network: expected a container network name, e.g. none")
    return found, problems


def task_fixture(raw: Mapping[str, Any], where: str) -> dict[str, Any]:
    """A task's fixture fields, checked and normalized; ``{}`` for an ungraded task.

    ``base`` alone pins the task's starting commit. Any of :data:`GRADED_KEYS` makes the task
    graded, and a graded task names every one of :data:`REQUIRED_GRADED` (its ``grading`` may
    come from the bench or suite instead).

    Raises:
        FixtureError: listing every problem, the missing fields by name.
    """
    problems: list[str] = []
    found: dict[str, Any] = {}
    base = raw.get("base")
    if base is not None:
        if isinstance(base, str) and hidden_tests.SHA.match(base):
            found["base"] = base
        else:
            problems.append(f"{where}.base: expected the full 40-character commit SHA")
    if raw.get("grading") is not None:
        grading, issues = grading_problems(raw["grading"], f"{where}.grading")
        problems += issues
        found["grading"] = grading
    old = [key for key in RETIRED_KEYS if raw.get(key) is not None]
    problems += [f"{where}.{key}: no longer supported; {USE_STORED}" for key in old]
    stored = raw.get("stored_fixture")
    if stored is not None:
        if isinstance(stored, str) and VALIDATION_KEY.fullmatch(stored):
            found["stored_fixture"] = stored
        else:
            problems.append(f"{where}.stored_fixture: expected a stored fixture's id (64 hex)")
    hidden = raw.get("hidden_tests")
    if hidden is not None:
        issues = hidden_tests.spec_problems(hidden, f"{where}.hidden_tests")
        problems += issues
        if not issues:
            found["hidden_tests"] = hidden_tests.normalized(hidden)
    if any(raw.get(key) is not None for key in GRADED_KEYS):
        missing = [key for key in REQUIRED_GRADED if raw.get(key) is None]
        if missing:
            problems.append(
                f"{where}: a task with a grading fixture needs {', '.join(REQUIRED_GRADED)}; "
                f"missing: {', '.join(missing)}"
            )
    if problems:
        raise FixtureError(problems)
    return found


def graded(task: Mapping[str, Any]) -> bool:
    return task.get("hidden_tests") is not None


def retired(task: Mapping[str, Any]) -> bool:
    """Whether a graded task's fixture is in a git repository Nimbus no longer reads."""
    return graded(task) and not task.get("stored_fixture")


def cased(named: Mapping[str, Any]) -> bool:
    """Whether a task's (or an identity's) fixture is one case's files, hidden tests, reference
    and faults together: a freeze commit's or a stored one, not a ref for each."""
    return bool(named.get("fixture_source") or named.get("stored_fixture"))


def hidden_sha(task: Mapping[str, Any]) -> str:
    """The commit a graded task's hidden tests are frozen at: its ``fixture_source``'s, else
    the one its hidden ref is pinned to. A stored fixture is no commit: the start of its id
    stands for one, where evidence and grades name one."""
    if task.get("stored_fixture"):
        return task["stored_fixture"][:40]
    source = task.get("fixture_source")
    return source["commit"] if source else task["hidden_tests"]["sha"]


def hidden_name(task: Mapping[str, Any]) -> str:
    """The hidden tests' ref, or what stands for it: of a freeze commit's case, in git's own
    syntax."""
    if task.get("stored_fixture"):
        return f"stored:{task['stored_fixture']}/{HIDDEN_DIR}"
    source = task.get("fixture_source")
    if not source:
        return task["hidden_tests"]["ref"]
    return f"{source['commit']}:{source['case_path']}/{HIDDEN_DIR}"


def effective_grading(
    task: Mapping[str, Any], default: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """The grading a task runs under: its own, else the bench's or suite's."""
    own = task.get("grading")
    if own:
        return dict(own)
    return dict(default) if default else None


def missing_grading(task: Mapping[str, Any], default: Mapping[str, Any] | None) -> bool:
    """Whether a graded task has no grading image from anywhere."""
    return graded(task) and not (effective_grading(task, default) or {}).get("image")


def sandbox_of(grading: Mapping[str, Any] | None) -> dict[str, str] | None:
    """The container the hidden tests run in (``nimbus bench validate``'s own shape)."""
    if not grading or not grading.get("image"):
        return None
    return {
        "runtime": grading.get("runtime") or DEFAULT_RUNTIME,
        "image": grading["image"],
        "network": grading.get("network") or DEFAULT_NETWORK,
    }


def covered(
    *,
    repository: str,
    remote: str,
    hidden: Mapping[str, Any],
    base: str,
    reference: str | None,
    faults: list[str] | None,
    sandbox: Mapping[str, Any] | None,
    source: Mapping[str, Any] | None = None,
    stored: str | None = None,
) -> dict[str, Any]:
    """What one validation covers: the repository, the stored fixture (``stored``), how its
    hidden tests are run, the base and the image. ``files`` is the SHA-256 of each of the
    fixture's files, filled in by the machine that ran them and left empty here.

    The other two forms are retired fixtures', in a git repository by one commit (``source``)
    or by a ref for each: their keys must stay what they were for what is on record under
    them to be read."""
    if source is not None or stored is not None:
        return {
            "repository": repository,
            **({"stored_fixture": stored} if source is None else {"fixture_source": dict(source)}),
            "files": {},
            "hidden_tests": dict(hidden),
            "base": base,
            "sandbox": dict(sandbox) if sandbox is not None else None,
        }
    return {
        "repository": repository,
        "remote": remote,
        "hidden_tests": dict(hidden),
        "base": base,
        "reference": reference,
        "faults": list(faults or []),
        "sandbox": dict(sandbox) if sandbox is not None else None,
    }


def key_of(identity_: Mapping[str, Any]) -> str:
    """The validation key: the digest of what it covers .

    ``files`` is left out: the fixture's id (or its freeze commit) already fixes every
    file's content, and the stack must reach the same key without reading them."""
    named = {key: value for key, value in identity_.items() if key != "files"}
    return hashlib.sha256(json.dumps(named, sort_keys=True).encode()).hexdigest()


def identity(
    repository: str, task: Mapping[str, Any], default: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """A stored task's validation identity, or ``None`` for an ungraded task (or one whose
    grading names no remote and image)."""
    if not graded(task) or missing_grading(task, default):
        return None
    grading = effective_grading(task, default) or {}
    return covered(
        repository=repository,
        remote=grading.get("remote") or "",
        hidden=task["hidden_tests"],
        base=task["base"],
        reference=task.get("reference"),
        faults=task.get("faults"),
        sandbox=sandbox_of(grading),
        source=task.get("fixture_source"),
        stored=task.get("stored_fixture"),
    )


def validation_key(
    repository: str, task: Mapping[str, Any], default: Mapping[str, Any] | None
) -> str | None:
    found = identity(repository, task, default)
    return key_of(found) if found is not None else None


def fixture_view(task: Mapping[str, Any]) -> dict[str, Any]:
    """A task's fixture fields alone, as stored."""
    return {key: task[key] for key in FIXTURE_KEYS if task.get(key) is not None}


# --------------------------------------------------------------------------- #
# Validation evidence
# --------------------------------------------------------------------------- #


class EvidenceRun(BaseModel):
    """One run of the hidden tests' command, as ``bench validate --json`` reports it."""

    model_config = ConfigDict(extra="forbid")

    output_tail: str | None = Field(default=None, max_length=4000)
    status: hidden_tests.Status
    reason: str | None = Field(default=None, max_length=64)
    passed: int | None = Field(default=None, ge=0)
    failed: int | None = Field(default=None, ge=0)
    errored: int | None = Field(default=None, ge=0)
    total: int | None = Field(default=None, ge=0)
    tests_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    failed_known: int | None = Field(default=None, ge=0)
    exit_code: int | None = None
    timed_out: bool | None = None
    duration_ms: int | None = Field(default=None, ge=0)


class FaultRun(EvidenceRun):
    fault: str = Field(max_length=256)
    sha: str = Field(pattern=hidden_tests.SHA.pattern)
    #: How a freeze commit's fault was built (:data:`FAULT_SEMANTICS`), found by applying it.
    fault_semantics: Literal["base+fault", "reference+fault"] | None = None


class Isolation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    separate_remote: bool
    checked: list[str] = Field(default_factory=list, max_length=100)
    exposed: list[str] = Field(default_factory=list, max_length=100)


class ValidationEvidence(BaseModel):
    """One task's ``nimbus bench validate --json`` entry, with what it covered
    (``identity``), when it ran and who ran it."""

    model_config = ConfigDict(extra="forbid")

    task_id: str | None = Field(default=None, max_length=64)
    status: Literal[
        "ok",
        "passes_on_base",
        "fails_on_reference",
        "no_reference",
        "flaky",
        "misses_fault",
        "patch_failed",
        "not_isolated",
        "exposed",
        "error",
    ]
    ok: bool
    key: str = Field(pattern=VALIDATION_KEY.pattern)
    identity: dict[str, Any]
    ref: str = Field(max_length=256)
    sha: str = Field(pattern=hidden_tests.SHA.pattern)
    base_sha: str = Field(pattern=hidden_tests.SHA.pattern)
    reference: str | None = Field(default=None, max_length=256)
    reference_sha: str | None = Field(default=None, pattern=hidden_tests.SHA.pattern)
    expected_total: int = Field(ge=1)
    tests_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    image: str | None = Field(default=None, max_length=400)
    isolation: Isolation | None = None
    base_runs: list[EvidenceRun] = Field(default_factory=list, max_length=20)
    reference_runs: list[EvidenceRun] = Field(default_factory=list, max_length=20)
    faults: list[FaultRun] = Field(default_factory=list, max_length=MAX_FAULTS)
    error: str | None = Field(default=None, max_length=2000)
    started_at: str | None = Field(default=None, max_length=64)
    validated_at: str = Field(min_length=1, max_length=64)
    validated_by: str = Field(min_length=1, max_length=200)


def _run_dict(run: BaseModel) -> dict[str, Any]:
    return run.model_dump(exclude_none=True)


def files_problems(files: Any, *, complete: bool) -> list[str]:
    """What is wrong with the ``files`` of an identity: each a path in the case
    directory the grader reads, with its SHA-256. ``complete`` (an ``ok``): at least one
    hidden file and the reference patch."""
    if not isinstance(files, Mapping):
        return ["identity.files: expected each case file's SHA-256 by its path"]
    problems = []
    if len(files) > MAX_CASE_FILES:
        problems.append(f"identity.files: more than {MAX_CASE_FILES} files")
    for path, digest in files.items():
        if not case_file(path):
            problems.append(
                f"identity.files: {path!r} is not {HIDDEN_DIR}/**, {REFERENCE_PATCH} or "
                f"{FAULTS_DIR}/*.patch"
            )
        if not isinstance(digest, str) or not VALIDATION_KEY.fullmatch(digest):
            problems.append(f"identity.files[{path}]: expected a SHA-256")
    if complete and REFERENCE_PATCH not in files:
        problems.append(f"identity.files: ok needs the hash of {REFERENCE_PATCH}")
    if complete and not any(str(path).startswith(f"{HIDDEN_DIR}/") for path in files):
        problems.append(f"identity.files: ok needs the hashes of the {HIDDEN_DIR}/ files")
    return problems


def case_file(path: Any) -> bool:
    """Whether a path in a case directory is one of the fixture's inputs."""
    if not isinstance(path, str):
        return False
    first, _, rest = path.partition("/")
    return (
        path == REFERENCE_PATCH
        or (first == HIDDEN_DIR and bool(rest))
        or (first == FAULTS_DIR and rest.endswith(".patch") and "/" not in rest)
    )


def fault_files(files: Mapping[str, Any]) -> list[str]:
    """The fault patches among a case's files, in the order they are run."""
    return sorted(path for path in files if path.startswith(f"{FAULTS_DIR}/"))


def validation_problems(
    evidence: ValidationEvidence, expected: Mapping[str, Any] | None = None
) -> list[str]:
    """Everything inconsistent in one validation's evidence, each naming its field.

    ``expected`` is the frozen fixture's identity (:func:`identity`): every identity field of
    the evidence must equal it exactly. With or without it, the evidence must hold together:
    its ``key`` is the digest of its ``identity``, its top-level fields repeat the identity,
    and an ``ok`` needs every gate passed -- isolated, a hidden test failing *by assertion* on
    ``base`` in every repeat, the reference passing exactly ``expected_total`` test cases with
    none skipped every time and the same cases each time, every fault caught, no error.
    """
    problems: list[str] = []
    found = evidence.identity
    named = expected if expected is not None else found
    stored = named.get("stored_fixture")
    shape = set(
        covered(
            repository="",
            remote="",
            hidden={},
            base="",
            reference=None,
            faults=None,
            sandbox=None,
            stored=stored if isinstance(stored, str) else "",
        )
    )
    if set(found) != shape:
        problems.append(
            "identity: expected exactly "
            + ", ".join(sorted(shape))
            + f"; got {', '.join(sorted(map(str, found)))}"
        )
        return problems
    if expected is not None:
        # The identity does not hold the files' hashes: those are checked below.
        for field in sorted(shape - {"files"}):
            if found.get(field) != expected.get(field):
                if field == "hidden_tests" and isinstance(found.get(field), Mapping):
                    wanted = expected.get(field) or {}
                    for sub in sorted(set(wanted) | set(found[field])):
                        if found[field].get(sub) != wanted.get(sub):
                            problems.append(
                                f"identity.{field}.{sub}: the evidence has "
                                f"{found[field].get(sub)!r}; the task's fixture has "
                                f"{wanted.get(sub)!r}"
                            )
                else:
                    problems.append(
                        f"identity.{field}: the evidence has {found.get(field)!r}; the task's "
                        f"fixture has {expected.get(field)!r}"
                    )
    if key_of(found) != evidence.key:
        problems.append("key: not the digest of identity (the evidence was changed after it ran)")
    hidden = found.get("hidden_tests") if isinstance(found.get("hidden_tests"), Mapping) else {}
    sandbox = found.get("sandbox") if isinstance(found.get("sandbox"), Mapping) else None
    issues = files_problems(found["files"], complete=evidence.status == "ok")
    if not VALIDATION_KEY.fullmatch(str(found["stored_fixture"])):
        issues.append("identity.stored_fixture: expected a stored fixture's id (64 hex)")
    if issues:
        return problems + issues
    for field, value, wanted in (
        ("ref", evidence.ref, hidden_name(found)),
        ("sha", evidence.sha, hidden_sha(found)),
        ("expected_total", evidence.expected_total, hidden.get("expected_total")),
        ("base_sha", evidence.base_sha, found.get("base")),
        ("reference", evidence.reference, REFERENCE_PATCH),
        ("image", evidence.image, (sandbox or {}).get("image")),
    ):
        if value != wanted:
            problems.append(f"{field}: {value!r} is not identity's {wanted!r}")
    if evidence.ok != (evidence.status == "ok"):
        problems.append(f"ok: {evidence.ok} with status {evidence.status!r}")
    problems += _status_problems(evidence, found)
    return problems


def _status_problems(evidence: ValidationEvidence, found: Mapping[str, Any]) -> list[str]:
    status = evidence.status
    base = [_run_dict(run) for run in evidence.base_runs]
    reference = [_run_dict(run) for run in evidence.reference_runs]
    isolation = evidence.isolation
    if status == "ok":
        return _ok_problems(evidence, found, base, reference)
    if status == "error":
        return [] if evidence.error else ["error: an error validation names what went wrong"]
    if status == "patch_failed":
        return [] if evidence.error else ["error: patch_failed names the patch that failed"]
    if status == "not_isolated":
        if isolation is not None and isolation.separate_remote:
            return ["isolation.separate_remote: true, yet the status is not_isolated"]
        return []
    if status == "exposed":
        if isolation is None or not isolation.exposed:
            return ["isolation.exposed: empty, yet the status is exposed"]
        return []
    if status == "passes_on_base":
        if not base or base[-1]["status"] != "passed":
            return [
                "base_runs: the last run on base did not pass, yet the status is passes_on_base"
            ]
        return []
    if status == "fails_on_reference":
        if not reference or not hidden_tests.failed_a_test(reference[-1]):
            return [
                "reference_runs: the last run on the reference did not fail a test, yet the "
                "status is fails_on_reference"
            ]
        return []
    if status == "misses_fault":
        if not evidence.faults or all(fault.status == "failed" for fault in evidence.faults):
            return ["faults: every fault failed, yet the status is misses_fault"]
        return []
    return []  # flaky: the runs differ, which is the point


def _ok_problems(
    evidence: ValidationEvidence,
    found: Mapping[str, Any],
    base: list[dict[str, Any]],
    reference: list[dict[str, Any]],
) -> list[str]:
    problems: list[str] = []
    expected_total = evidence.expected_total
    isolation = evidence.isolation
    if isolation is None or not isolation.separate_remote:
        problems.append(
            "isolation.separate_remote: ok needs the fixture kept apart from the "
            "benchmark repository"
        )
    elif isolation.exposed:
        problems.append(f"isolation.exposed: ok with {', '.join(isolation.exposed)} exposed")
    if evidence.error:
        problems.append("error: ok with an error")
    if evidence.reference_sha is None:
        problems.append("reference_sha: ok needs the commit the reference resolved to")
    if not base:
        problems.append("base_runs: ok needs the runs on base")
    if len(reference) != len(base):
        problems.append(
            f"reference_runs: {len(reference)} run(s) on the reference beside {len(base)} on "
            "base; ok repeats both alike"
        )
    for index, run in enumerate(base):
        if not hidden_tests.failed_a_test(run):
            why = run.get("reason") or run["status"]
            problems.append(
                f"base_runs[{index}]: ok needs a hidden test failing by assertion on base "
                f"(this run: {why})"
            )
    digests = set()
    for index, run in enumerate(reference):
        if (
            run["status"] != "passed"
            or run.get("reason")
            or run.get("total") != expected_total
            or run.get("passed") != expected_total
            or run.get("failed")
            or run.get("errored")
        ):
            problems.append(
                f"reference_runs[{index}]: ok needs exactly expected_total ({expected_total}) "
                f"test cases passed with none failed, errored or skipped (this run: "
                f"{run['status']}, {run.get('passed')}/{run.get('total')})"
            )
        digests.add(run.get("tests_digest"))
    if reference and (len(digests) != 1 or evidence.tests_digest not in digests):
        problems.append(
            "tests_digest: ok needs the same test cases on every reference run, recorded as "
            "tests_digest"
        )
    wanted = fault_files(found["files"]) if cased(found) else list(found.get("faults") or [])
    ran = [fault.fault for fault in evidence.faults]
    if ran != wanted:
        problems.append(f"faults: ran {ran}; identity names {wanted}")
    for index, fault in enumerate(evidence.faults):
        if cased(found) and fault.fault_semantics is None:
            problems.append(
                f"faults[{index}].fault_semantics: ok needs what {fault.fault} was applied to"
            )
        if not hidden_tests.failed_a_test(_run_dict(fault)):
            problems.append(
                f"faults[{index}]: ok needs {fault.fault} caught by a failing hidden test"
            )
    return problems


def evidence_digest(evidence: ValidationEvidence) -> str:
    """The digest of a validation's evidence: the same evidence is the same record."""
    return hashlib.sha256(
        json.dumps(evidence.model_dump(exclude_none=True), sort_keys=True).encode()
    ).hexdigest()


# --------------------------------------------------------------------------- #
# Grades
# --------------------------------------------------------------------------- #


def grade_problems(
    grade: Mapping[str, Any],
    *,
    expected_total: int | None,
    validation: str,
    sha: str,
    head_sha: str | None,
    pull_request: Any,
    tests_digest: str | None = None,
) -> list[str]:
    """Everything inconsistent in one job's grade (a ``hidden_tests`` grade, ``nimbus bench
    grade``'s shape) against its task's current fixture and its job.

    ``passed`` is every one of ``expected_total`` test cases passed, none failed, errored or
    skipped (with no ``expected_total`` on record, every test case the grade counted);
    ``failed`` needs a failing test case or a ``reason``; ``not-run`` is a job that
    left no pull request. The head graded is the job's own head. With the validated
    ``tests_digest`` on record, a pass must name exactly it: the same count of other test
    cases is not a pass of these hidden tests."""
    problems: list[str] = []
    status = grade.get("status")
    if grade.get("validation") != validation:
        problems.append(
            f"validation: {grade.get('validation')!r} is not the task's current validation "
            f"{validation!r}"
        )
    if grade.get("sha") != sha:
        problems.append(f"sha: {grade.get('sha')!r} is not the fixture's hidden commit {sha!r}")
    counts = {key: grade.get(key) for key in ("passed", "failed", "errored", "total")}
    if status == "not-run":
        if head_sha is not None or pull_request is not None:
            problems.append(
                "status: not-run is for a job that left no pull request; this job left "
                + (f"head {head_sha}" if head_sha else f"pull request {pull_request}")
            )
        if grade.get("head_sha") is not None:
            problems.append("head_sha: a not-run grade names no head")
        if any(value is not None for value in counts.values()):
            problems.append("passed/failed/errored/total: a not-run grade has no counts")
        return problems
    if grade.get("head_sha") is None:
        problems.append(f"head_sha: a {status} grade names the head it graded")
    elif grade.get("head_sha") != head_sha:
        problems.append(f"head_sha: {grade.get('head_sha')!r} is not the job's head {head_sha!r}")
    total = counts["total"]
    # A definition recorded before it named its count is held to the count the grade ran.
    wanted = expected_total if expected_total is not None else total
    if status == "passed":
        if grade.get("reason"):
            problems.append("reason: a passed grade has none")
        if not wanted or total != wanted or counts["passed"] != wanted:
            problems.append(
                f"passed/total: a pass is all {wanted} expected test cases passed; "
                f"got {counts['passed']}/{total}"
            )
        if counts["failed"] or counts["errored"]:
            problems.append("failed/errored: a passed grade has none")
        if tests_digest is not None and grade.get("tests_digest") != tests_digest:
            problems.append(
                f"tests_digest: {grade.get('tests_digest')!r} is not the validated test "
                f"cases {tests_digest!r}; a pass must run exactly those"
            )
    elif status == "failed":
        if not grade.get("reason") and not counts["failed"]:
            problems.append("failed: a failed grade names a failing test case or a reason")
        if not grade.get("reason") and wanted and total == wanted and counts["passed"] == wanted:
            problems.append("passed/total: every expected test case passed, yet it failed")
    if total is not None:
        parts = sum(counts[key] or 0 for key in ("passed", "failed", "errored"))
        if parts > total:
            problems.append(f"total: {total} is fewer than passed + failed + errored ({parts})")
    return problems


def grade_signature(grade: Mapping[str, Any]) -> tuple[Any, ...]:
    """What makes two grades of one head under one validation the same grade."""
    return tuple(
        grade.get(key)
        for key in (
            "status",
            "reason",
            "passed",
            "failed",
            "errored",
            "total",
            "sha",
            "tests_digest",
        )
    )
