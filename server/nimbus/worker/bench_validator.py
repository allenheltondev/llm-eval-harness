"""The machine behind ``validate_bench``: one validation run, in the grading image.

Runs in the stack's CodeBuild project (``BenchValidatorProject``), or in a MicroVM
(``BenchValidatorImage``, :mod:`nimbus.worker.microvm`), started by the server for one run
(:mod:`nimbus.agentjobs.validation_runs`). :func:`work` is the same on both. It

1. checks that the fixture stored with the run still has the run's key, that its sandbox is
   docker, a digest-pinned image and no network, and that the image can be had. There is no
   fallback to running on this host;
2. runs the CLI's own gates (:func:`nimbus.cli.bench_grading.validate_task`), with the CLI's
   own repeats and time limit. git has the stack's grading credential, for github.com only,
   until everything is fetched; it is gone before any of the fixture's code runs;
3. answers what it found, and touches no store.

What differs is who takes the run and records the answer
(:mod:`nimbus.agentjobs.validation_broker`): in CodeBuild this process (:func:`execute`); in a
MicroVM the broker, asked by root, and this process (:func:`given`) has no AWS access at all.

The commands' output is never kept. The build log (this account's) gets a failure's full
message, which may name a file of the case; the stored outcome gets its name only.

No model is called: nothing here runs an agent or loads a provider's client, and no role
of a validation may invoke one.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from nimbus.agentjobs import fixtures
from nimbus.agentjobs.validation_broker import RunnerError, begin, finish, grading_token
from nimbus.agentjobs.validation_runs import RunStore, sandbox_problem
from nimbus.cli import bench, bench_grading
from nimbus.errors import AppError
from nimbus.tenants import DEFAULT_TENANT

logger = logging.getLogger("nimbus.bench_validator")

CREDENTIAL = "credential"
PULL_TIMEOUT_SECONDS = 1200
#: Waits between tries of a pull: a public registry limits how often one address asks.
PULL_WAITS = (15.0, 45.0, 120.0)


def git_access(token: str, directory: Path) -> dict[str, str]:
    """The environment that gives git the token for ``https://github.com`` alone, SSH
    remotes of github.com included. It is in a file only this user reads, in no process's
    arguments or environment, and no container mounts it."""
    secret = directory / CREDENTIAL
    secret.touch(mode=0o600)
    secret.write_text(answer(token), encoding="utf-8")
    return git_config(directory, f"cat '{secret}'")


def answer(token: str) -> str:
    """What a git credential helper says."""
    return f"username=x-access-token\npassword={token}\n"


def git_config(directory: Path, command: str) -> dict[str, str]:
    """git's environment when ``command`` prints the credential for ``https://github.com``."""
    config = directory / "gitconfig"
    # A helper that only ever answers: git's own store forgets a credential once refused.
    config.write_text(
        '[credential "https://github.com"]\n'
        f'\thelper = "!f() {{ test \\"$1\\" = get && {command}; }}; f"\n'
        '[url "https://github.com/"]\n'
        "\tinsteadOf = git@github.com:\n"
        "\tinsteadOf = ssh://git@github.com/\n",
        encoding="utf-8",
    )
    return {"GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1"}


def _docker(*args: str, timeout: float) -> bool:
    try:
        done = subprocess.run(
            ["docker", *args], capture_output=True, text=True, timeout=timeout, check=False
        )
    except FileNotFoundError:
        raise RunnerError("container_runtime_missing") from None
    except subprocess.TimeoutExpired:
        return False
    if done.returncode != 0:
        logger.warning("docker %s: %s", args[0], done.stderr.strip()[-500:])
    return done.returncode == 0


def ensure_image(image: str) -> None:
    """Have the grading image here before the gates start: a slow or refused pull is not a
    test command that timed out or could not run."""
    if not _docker("info", timeout=60):
        raise RunnerError("container_runtime_unavailable")
    if _docker("image", "inspect", image, timeout=60):
        return
    for wait in (*PULL_WAITS, None):
        if _docker("pull", "--quiet", image, timeout=PULL_TIMEOUT_SECONDS):
            return
        if wait is not None:
            time.sleep(wait)
    raise RunnerError("image_pull_failed")


#: What is said of a graded job: nothing of its output.
GRADE = ("status", "reason", "passed", "failed", "errored", "total", "duration_ms")


def _validate(run: Mapping[str, Any], forget: Callable[[], None]) -> dict[str, Any]:
    """Run the gates over the run's fixture, or grade its job by it. Returns the report."""
    task = dict(run["task"])
    grading = run["grading"]
    repository = run["repository"]
    grades = run.get("kind") == "grade"
    if fixtures.validation_key(repository, task, grading) != run["validation" if grades else "key"]:
        raise RunnerError("identity_mismatch")
    sandbox = fixtures.sandbox_of(grading)
    problem = sandbox_problem(sandbox)
    if problem:
        raise RunnerError(problem)
    assert sandbox is not None
    ensure_image(sandbox["image"])
    suite = bench.Suite(
        url="",
        repository=repository,
        workflow="",
        actor="",
        teams=[],
        tasks=[task],
        grading=dict(grading),
    )
    if grades:
        found = bench_grading.grade_head(
            suite,
            task,
            run["head_sha"],
            run["pull_request"],
            bench.DEFAULT_GRADING_TIMEOUT_SECONDS,
            sandbox,
            run["tests_digest"],
            run["files"],
            before_tests=forget,
            stored=run.get("fixture"),
        )
        if found["status"] == "error":
            logger.warning("The job could not be graded: %s", found["error"])
            return {"error": found["code"]}
        return {"grade": {name: found.get(name) for name in GRADE}}
    failure: dict[str, str] = {}
    result = bench_grading.validate_task(
        suite,
        task,
        bench.DEFAULT_GRADING_TIMEOUT_SECONDS,
        bench_grading.DEFAULT_REPEATS,
        sandbox,
        failure=failure,
        before_tests=forget,
        stored=run.get("fixture"),
    )
    if result["error"]:
        logger.warning("%s: %s", result["status"], result["error"])
    return {"result": {**bench_grading._public(result), "error": None}, "failure": failure}


def work(
    run: Mapping[str, Any], git: Mapping[str, str], forget: Callable[[], None]
) -> dict[str, Any]:
    """Carry out one run: the report for :func:`nimbus.agentjobs.validation_broker.finish`.

    ``git`` is the environment that gives git its credential, and ``forget`` takes the
    credential away: if it cannot, no test is run."""
    before = dict(os.environ)
    try:
        os.environ.update(git)
        return _validate(run, forget)
    except RunnerError as exc:
        return {"error": str(exc)}
    except AppError as exc:
        # git or docker is missing.
        logger.exception("The run failed")
        return {"error": exc.code}
    except Exception:
        logger.exception("The run failed")
        return {"error": "runner_failed"}
    finally:
        os.environ.clear()
        os.environ.update(before)


def execute(
    table: Any,
    key: str,
    run_id: str,
    *,
    tenant: str = DEFAULT_TENANT,
    secret_id: str | None,
    region: str,
    build_id: str | None = None,
    secrets_client: Any | None = None,
) -> dict[str, Any] | None:
    """One run in a machine whose role reaches the table and the credential (CodeBuild); its
    outcome, or ``None`` when it was not this machine's to do."""
    run = begin(RunStore(table, tenant=tenant), key, run_id, build_id)
    if run is None:
        logger.info("Run %s of %s is not queued: nothing to do", run_id, key)
        return None
    private = Path(tempfile.mkdtemp(prefix="nimbus-grading-credential-"))
    try:
        git = git_access(grading_token(secret_id, region, secrets_client), private)
        report = work(run, git, (private / CREDENTIAL).unlink)
    except RunnerError as exc:
        report = {"error": str(exc)}
    finally:
        shutil.rmtree(private, ignore_errors=True)
    outcome = finish(table, tenant, run, report)
    if outcome is None:
        logger.info("Run %s was superseded: nothing it found counts", run_id)
        return None
    logger.info(
        "%s: %s%s",
        run["task"]["id"],
        outcome["status"],
        "" if outcome["ok"] else f" at {outcome['failing_gate']} ({outcome['error']})",
    )
    return outcome


def given(run: Mapping[str, Any]) -> dict[str, Any]:
    """One run in a MicroVM, which root took and will report. git's credential is root's too:
    asked for over a socket (:mod:`nimbus.worker.microvm.hooks`) that stops answering when
    told to, so it is in no file and not in this process, which the tests' user is."""
    from nimbus.worker.microvm import sandbox

    private = Path(tempfile.mkdtemp(prefix="nimbus-git-"))
    try:
        ask = f"{sys.executable} -P -m nimbus.worker.microvm.sandbox credential"
        return work(run, git_config(private, ask), sandbox.close_credential)
    finally:
        shutil.rmtree(private, ignore_errors=True)


def main() -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(message)s")
    from nimbus.evals.ddb_reader import build_table

    region = os.environ["NIMBUS_AWS_REGION"]
    execute(
        build_table(os.environ["NIMBUS_EVAL_TABLE"], region),
        os.environ["NIMBUS_VALIDATION_KEY"],
        os.environ["NIMBUS_VALIDATION_RUN"],
        tenant=os.environ["NIMBUS_VALIDATION_TENANT"],
        secret_id=os.environ.get("NIMBUS_GRADING_CREDENTIAL_SECRET"),
        region=region,
        build_id=os.environ.get("CODEBUILD_BUILD_ID"),
    )
    # A fixture that fails is the run's answer, not a broken build.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
