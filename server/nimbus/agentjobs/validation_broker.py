"""What a validation's machine may have, and what it may say: the broker.

Every user's hidden tests run on a machine of the same role, so on a MicroVM
(:mod:`nimbus.worker.microvm`) that role can do nothing but call this function
(``BenchValidatorBroker`` in the template) and write logs. The machine names its run and
presents the one-time token it was started with (:mod:`.validation_runs` keeps only the
hash), and gets

- ``start``: its run's fixture and the grading credential, once. A run that is no longer
  queued is served nothing, so what escapes a sandbox later can ask for nothing;
- ``finish``: what it found, recorded for the run's own user. The evidence is held to the
  fixture *stored with the run* (:func:`nimbus.agentjobs.evidence.record_validation`), and an
  outcome is made here of counts, hashes and names: at worst a machine lies about its own run;
- ``terminate``: an end to its own microVM, the one the server recorded.

An unknown run, a wrong token and a run that is over are refused alike, without a reason.

A CodeBuild machine calls :func:`begin` and :func:`finish` in its own process: its role still
reaches the table and the credential itself.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from nimbus.agentjobs import fixtures
from nimbus.agentjobs.evidence import record_validation
from nimbus.agentjobs.validation_runs import (
    FINISHED,
    GATES,
    RUNNER,
    RUNNING,
    RunStore,
    failed_outcome,
    outcome_of,
)
from nimbus.agentjobs.validations import ValidationStore
from nimbus.errors import AppError
from nimbus.tenants import TENANT_ID

logger = logging.getLogger("nimbus.bench_validator")

VALIDATED_BY = "nimbus validate_bench"
#: A GitHub token, and nothing that could end the line it is written on.
TOKEN = re.compile(r"^[A-Za-z0-9_.-]{20,1000}$")
#: An error is answered over MCP, so it is a name and can be nothing else.
ERROR_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
#: What of a run its machine is given.
GIVEN = ("run_id", "key", "repository", "task", "grading")

REFUSED = {"ok": False, "error": "refused"}
BAD_REQUEST = {"ok": False, "error": "bad_request"}
#: The server has not recorded the microVM yet: ask again.
UNAVAILABLE = {"ok": False, "error": "unavailable"}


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
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise RunnerError("grading_credential_invalid")
    return token


# --------------------------------------------------------------------------- #
# A run's two ends
# --------------------------------------------------------------------------- #


def begin(
    runs: RunStore, key: str, run_id: str, build_id: str | None = None
) -> dict[str, Any] | None:
    """Take a queued run; ``None`` when it is not there to take."""
    started = {"state": RUNNING, "started_at": datetime.now(UTC).isoformat()}
    if build_id:
        started["build_id"] = build_id
    return runs.advance(key, run_id, **started)


def finish(
    table: Any, tenant: str, run: Mapping[str, Any], report: Mapping[str, Any]
) -> dict[str, Any]:
    """Record what a run's machine reported, an ``ok``'s evidence first. Returns the outcome.

    ``report`` is ``{"error": name}``, or ``{"result": bench validate's entry, "failure":
    {"gate", "error"}}``, and is not taken at its word."""
    try:
        outcome = _outcome(ValidationStore(table, tenant=tenant), run, report)
    except AppError as exc:
        # The store or the fixture refused the evidence. Not the message: it quotes it.
        logger.warning("The evidence was refused: %s", exc.code)
        outcome = failed_outcome(RUNNER, exc.code)
    RunStore(table, tenant=tenant).advance(
        run["key"],
        run["run_id"],
        state=FINISHED,
        finished_at=datetime.now(UTC).isoformat(),
        outcome=outcome,
    )
    return outcome


def _outcome(
    validations: ValidationStore, run: Mapping[str, Any], report: Mapping[str, Any]
) -> dict[str, Any]:
    result = report.get("result")
    if not isinstance(result, Mapping):
        return failed_outcome(RUNNER, _name(report.get("error"), "runner_failed"))
    entry = {
        **result,
        # Its message may quote the fixture, and stays on the machine.
        "error": None,
        "started_at": run["started_at"],
        "validated_at": datetime.now(UTC).isoformat(),
        "validated_by": VALIDATED_BY,
    }
    try:
        checked = fixtures.ValidationEvidence.model_validate(entry)
    except ValidationError:
        return failed_outcome(RUNNER, "report_invalid")
    if checked.ok != (checked.status == "ok"):
        return failed_outcome(RUNNER, "report_invalid")
    if checked.ok:
        record_validation(
            validations,
            repository=run["repository"],
            default_grading=run["grading"],
            tasks=[run["task"]],
            body={"task_id": run["task"]["id"], "evidence": entry},
            recorded_by=run["requested_by"],
            recorded_for={"benchmark_id": run["benchmark_id"]},
        )
    given = report.get("failure")
    failure: dict[str, str] = {}
    if isinstance(given, Mapping) and given.get("gate") in GATES:
        failure = {"gate": given["gate"], "error": _name(given.get("error"), checked.status)}
    found = checked.model_dump(exclude_none=True)
    # The identity is the stored fixture's; of the machine's, only the case's files, which
    # are answered as a count and a digest.
    files = found["identity"].get("files")
    found["identity"] = {
        **(fixtures.identity(run["repository"], run["task"], run["grading"]) or {}),
        **({"files": files} if isinstance(files, dict) else {}),
    }
    return outcome_of(found, failure)


def _name(given: Any, otherwise: str) -> str:
    return given if isinstance(given, str) and ERROR_NAME.fullmatch(given) else otherwise


# --------------------------------------------------------------------------- #
# The function a microVM calls
# --------------------------------------------------------------------------- #


class Broker:
    def __init__(
        self,
        table: Any,
        *,
        secret_id: str | None,
        region: str,
        secrets: Any | None = None,
        microvms: Any | None = None,
    ) -> None:
        self._table = table
        self._secret_id = secret_id
        self._region = region
        self._secrets = secrets
        self._microvms = microvms

    def handle(self, request: Any) -> dict[str, Any]:
        if not isinstance(request, Mapping):
            return BAD_REQUEST
        act = {"start": self._start, "finish": self._finish, "terminate": self._terminate}.get(
            str(request.get("action"))
        )
        if act is None:
            return BAD_REQUEST
        tenant, key, run_id, token = (
            request.get(name) for name in ("tenant", "key", "run_id", "token")
        )
        if not (
            isinstance(tenant, str)
            and TENANT_ID.fullmatch(tenant)
            and isinstance(key, str)
            and fixtures.VALIDATION_KEY.fullmatch(key)
            and isinstance(run_id, str)
            and isinstance(token, str)
        ):
            return REFUSED
        run = RunStore(self._table, tenant=tenant).get(key)
        digest = hashlib.sha256(token.encode()).hexdigest()
        if (
            run is None
            or run["run_id"] != run_id
            or not hmac.compare_digest(digest, str(run.get("token_sha256")))
        ):
            return REFUSED
        return act(tenant, run, request)

    def _start(self, tenant: str, run: dict[str, Any], _: Mapping[str, Any]) -> dict[str, Any]:
        taken = begin(RunStore(self._table, tenant=tenant), run["key"], run["run_id"])
        if taken is None:
            return REFUSED
        try:
            credential = grading_token(self._secret_id, self._region, self._secrets)
        except RunnerError as exc:
            finish(self._table, tenant, taken, {"error": str(exc)})
            return REFUSED
        return {"ok": True, "run": {name: taken[name] for name in GIVEN}, "credential": credential}

    def _finish(
        self, tenant: str, run: dict[str, Any], request: Mapping[str, Any]
    ) -> dict[str, Any]:
        report = request.get("report")
        if not isinstance(report, Mapping):
            return BAD_REQUEST
        if run["state"] == FINISHED:
            return {"ok": True}  # said again: the answer to the first was lost
        if run["state"] != RUNNING and "result" in report:
            return REFUSED  # it was never given anything to find a result with
        outcome = finish(self._table, tenant, run, report)
        logger.info("Run %s: %s (%s)", run["run_id"], outcome["status"], outcome.get("error"))
        return {"ok": True}

    def _terminate(self, _: str, run: dict[str, Any], __: Mapping[str, Any]) -> dict[str, Any]:
        """Whatever the run's state: it only ever ends the one microVM that is its own."""
        if not run.get("build_id"):
            return UNAVAILABLE
        if self._microvms is None:
            import boto3

            self._microvms = boto3.client("lambda-microvms", region_name=self._region)
        self._microvms.terminate_microvm(microvmIdentifier=run["build_id"])
        return {"ok": True}


def handler(event: Any, _: Any) -> dict[str, Any]:
    """The Lambda entry point. The event holds a token and is never logged."""
    from nimbus.evals.ddb_reader import build_table

    logging.getLogger("nimbus").setLevel(logging.INFO)
    region = os.environ["NIMBUS_AWS_REGION"]
    return Broker(
        build_table(os.environ["NIMBUS_EVAL_TABLE"], region),
        secret_id=os.environ.get("NIMBUS_GRADING_CREDENTIAL_SECRET"),
        region=region,
    ).handle(event)
