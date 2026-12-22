"""The machine behind ``validate_bench``: one validation run, in the grading image.

Runs in the stack's CodeBuild project (``BenchValidatorProject``), or in a MicroVM
(``BenchValidatorImage``, :mod:`nimbus.worker.microvm`), started by the server with a
validation key and a run id (:mod:`nimbus.agentjobs.validation_runs`). It

1. takes the run (one that is no longer queued, or was superseded, runs nothing);
2. checks that the fixture stored with it still has that key, that its sandbox is docker,
   a digest-pinned image and no network, and that the image can be had. There is no
   fallback to running on this host;
3. gives git the stack's grading credential, for github.com only;
4. runs the CLI's own gates (:func:`nimbus.cli.bench_grading.validate_task`), with the CLI's
   own repeats and time limit;
5. records an ``ok`` as ``record_bench_validation`` does, and the outcome on the run. A
   validation that is not ``ok`` records no evidence.

The commands' output is never kept. The build log (this account's) gets a failure's full
message, which may name a file of the case; the stored outcome gets its name only.

No model is called: nothing here runs an agent or loads a provider's client, and the
project's role may not invoke one.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nimbus.agentjobs import fixtures
from nimbus.agentjobs.evidence import record_validation
from nimbus.agentjobs.validation_runs import (
    FINISHED,
    RUNNER,
    RUNNING,
    RunStore,
    failed_outcome,
    outcome_of,
    sandbox_problem,
)
from nimbus.agentjobs.validations import ValidationStore
from nimbus.cli import bench, bench_grading
from nimbus.errors import AppError
from nimbus.tenants import DEFAULT_TENANT

logger = logging.getLogger("nimbus.bench_validator")

VALIDATED_BY = "nimbus validate_bench"
#: A GitHub token, and nothing that could end the line it is written on.
TOKEN = re.compile(r"^[A-Za-z0-9_.-]{20,1000}$")
PULL_TIMEOUT_SECONDS = 1200
#: Waits between tries of a pull: a public registry limits how often one address asks.
PULL_WAITS = (15.0, 45.0, 120.0)


class RunnerError(Exception):
    """The run cannot reach the gates; ``str()`` is the error's name."""


def grading_token(secret_id: str | None, region: str, client: Any | None = None) -> str:
    """The grading credential from the stack's secret: ``{"token": "..."}``."""
    if not secret_id:
        raise RunnerError("grading_credential_missing")
    if client is None:
        import boto3

        client = boto3.client("secretsmanager", region_name=region)
    from botocore.exceptions import ClientError

    try:
        value = client.get_secret_value(SecretId=secret_id).get("SecretString") or ""
    except ClientError as exc:
        # A secret created empty has no value yet.
        if exc.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
            raise RunnerError("grading_credential_missing") from None
        raise RunnerError("grading_credential_unreadable") from None
    try:
        token = json.loads(value)["token"]
    except (ValueError, KeyError, TypeError):
        raise RunnerError("grading_credential_invalid") from None
    if not isinstance(token, str) or not TOKEN.match(token):
        raise RunnerError("grading_credential_invalid")
    return token


def git_access(token: str, directory: Path) -> dict[str, str]:
    """The environment that gives git the token for ``https://github.com`` alone, SSH
    remotes of github.com included. It is in a file only this user reads, in no process's
    arguments or environment, and no container mounts it."""
    secret = directory / "credential"
    secret.touch(mode=0o600)
    secret.write_text(f"username=x-access-token\npassword={token}\n", encoding="utf-8")
    config = directory / "gitconfig"
    # A helper that only ever answers: git's own store forgets a credential once refused.
    config.write_text(
        '[credential "https://github.com"]\n'
        f'\thelper = "!f() {{ test \\"$1\\" = get && cat \'{secret}\'; }}; f"\n'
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


def _validate(run: Mapping[str, Any], validations: ValidationStore) -> dict[str, Any]:
    """Run the gates over the run's fixture; record an ``ok``. Returns the outcome."""
    task = dict(run["task"])
    grading = run["grading"]
    repository = run["repository"]
    if fixtures.validation_key(repository, task, grading) != run["key"]:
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
    failure: dict[str, str] = {}
    started_at = datetime.now(UTC).isoformat()
    result = bench_grading.validate_task(
        suite,
        task,
        bench.DEFAULT_GRADING_TIMEOUT_SECONDS,
        bench_grading.DEFAULT_REPEATS,
        sandbox,
        failure=failure,
    )
    if result["error"]:
        logger.warning("%s: %s", result["status"], result["error"])
    if result["ok"]:
        record_validation(
            validations,
            repository=repository,
            default_grading=grading,
            tasks=[task],
            body={
                "task_id": task["id"],
                "evidence": {
                    **bench_grading._public(result),
                    "started_at": started_at,
                    "validated_at": datetime.now(UTC).isoformat(),
                    "validated_by": VALIDATED_BY,
                },
            },
            recorded_by=run["requested_by"],
            recorded_for={"benchmark_id": run["benchmark_id"]},
        )
    return outcome_of(result, failure)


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
    """Carry out one run; its outcome, or ``None`` when it was not this machine's to do."""
    runs = RunStore(table, tenant=tenant)
    started = {"state": RUNNING, "started_at": datetime.now(UTC).isoformat()}
    if build_id:
        started["build_id"] = build_id
    run = runs.advance(key, run_id, **started)
    if run is None:
        logger.info("Run %s of %s is not queued: nothing to do", run_id, key)
        return None
    private = Path(tempfile.mkdtemp(prefix="nimbus-grading-credential-"))
    before = dict(os.environ)
    try:
        os.environ.update(git_access(grading_token(secret_id, region, secrets_client), private))
        outcome = _validate(run, ValidationStore(table, tenant=tenant))
    except RunnerError as exc:
        outcome = failed_outcome(RUNNER, str(exc))
    except AppError as exc:
        # git or docker is missing, or the store refused the evidence. Not the message: a
        # refusal quotes the evidence.
        logger.exception("The run failed")
        outcome = failed_outcome(RUNNER, exc.code)
    except Exception:
        logger.exception("The run failed")
        outcome = failed_outcome(RUNNER, "runner_failed")
    finally:
        os.environ.clear()
        os.environ.update(before)
        shutil.rmtree(private, ignore_errors=True)
    runs.advance(
        key,
        run_id,
        state=FINISHED,
        finished_at=datetime.now(UTC).isoformat(),
        outcome=outcome,
    )
    logger.info(
        "%s: %s%s",
        run["task"]["id"],
        outcome["status"],
        "" if outcome["ok"] else f" at {outcome['failing_gate']} ({outcome['error']})",
    )
    return outcome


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
        build_id=os.environ.get("CODEBUILD_BUILD_ID")
        or os.environ.get("NIMBUS_VALIDATION_MACHINE"),
    )
    # A fixture that fails is the run's answer, not a broken build.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
