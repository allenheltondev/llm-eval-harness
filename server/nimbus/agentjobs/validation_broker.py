"""What a validation's machine may have, and what it may say: the broker.

Every user's hidden tests run on a machine of the same role, so on a MicroVM
(:mod:`nimbus.worker.microvm`) that role can do nothing but call this function
(``BenchValidatorBroker`` in the template) and write logs. The machine names its run and
presents the one-time token it was started with (:mod:`.validation_runs` keeps only the
hash), and gets

- ``start``: its run's fixture (a stored one with its files) and the grading credential, once.
  A run that is no longer queued is served nothing, so what escapes a sandbox later can ask
  for nothing;
- ``finish``: what it found, recorded for the run's own user. The evidence is held to the
  fixture *stored with the run* (:func:`nimbus.agentjobs.evidence.checked_evidence`), and may
  say nothing but counts, hashes and names known here: at worst a machine lies about its run;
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

from nimbus.agentjobs import fixtures, hidden_tests
from nimbus.agentjobs.evidence import checked_evidence
from nimbus.agentjobs.fixture_store import FixtureFiles, hashes
from nimbus.agentjobs.grade_runs import graded_outcome
from nimbus.agentjobs.validation_runs import (
    FINISHED,
    GATES,
    RUNNER,
    RUNNING,
    RunStore,
    failed_outcome,
    outcome_of,
)
from nimbus.errors import AppError, ConflictError
from nimbus.tenants import TENANT_ID

logger = logging.getLogger("nimbus.bench_validator")

VALIDATED_BY = "nimbus validate_bench"
#: A GitHub token, and nothing that could end the line it is written on.
TOKEN = re.compile(r"^[A-Za-z0-9_.-]{20,1000}$")
#: Every error a machine may name. It is answered over MCP, so any other is not repeated.
ERRORS = frozenset(
    {
        # The machine's own (nimbus.worker), a CodeBuild one's reading of the secret included.
        "broker_unreachable",
        "container_runtime_missing",
        "container_runtime_unavailable",
        "grading_credential_invalid",
        "grading_credential_missing",
        "grading_credential_unreadable",
        "identity_mismatch",
        "image_missing",
        "image_pull_failed",
        "internal_error",
        "network_not_none",
        "runner_failed",
        "runtime_not_docker",
        # The gates' (nimbus.cli.bench_grading).
        "ambiguous_fault_patch",
        "base_not_fetchable",
        "case_file_name_invalid",
        "case_files_changed",
        "case_file_not_regular",
        "case_path_missing",
        "command_not_from_hidden_files",
        "could_not_run",
        "fault_applies_to_neither_tree",
        "freeze_commit_invalid",
        "git_failed",
        "git_timed_out",
        "head_moved",
        "head_not_fetchable",
        "hidden_files_missing",
        "hidden_path_missing",
        "hidden_ref_moved",
        "no_hidden_test_failed",
        "nothing_hidden",
        "patch_does_not_apply",
        "reference_patch_missing",
        "stored_fixture_invalid",
        "stored_fixture_missing",
        "timed_out",
        "too_many_case_files",
        "too_many_faults",
    }
    | hidden_tests.REASONS
)
#: Why a run of the tests failed, or is an error (:func:`nimbus.agentjobs.hidden_tests.outcome`).
REASONS = hidden_tests.REASONS
#: More test cases than any report holds, and a longer run than any machine lives.
MAX_COUNT = 10_000_000
MAX_DURATION_MS = 24 * 60 * 60 * 1000
#: Characters of JSON. The run's item holds it for a moment, and an item holds 400 KB.
MAX_EVIDENCE = 200_000
#: What of a run its machine is given.
GIVEN = ("run_id", "key", "repository", "task", "grading")
#: And of one that grades a job (:mod:`nimbus.agentjobs.grade_runs`).
GIVEN_TO_GRADE = ("kind", "validation", "tests_digest", "files", "head_sha", "pull_request")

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
    table: Any,
    tenant: str,
    run: Mapping[str, Any],
    report: Mapping[str, Any],
    files: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Settle a run on what its machine reported. Returns the run's outcome, or ``None`` when
    it is no longer the identity's run and nothing it says counts.

    ``report`` is ``{"error": name}``, ``{"result": bench validate's entry, "failure":
    {"gate", "error"}}`` or, of a run that grades a job, ``{"grade": what its tests did}``, and
    is not taken at its word. The first report the run accepts is the only one: an ``ok``'s
    evidence is bound to the run before it is recorded (:meth:`RunStore.complete`), so a second
    call, at the same moment or after a failure halfway, records that same evidence or none.
    ``files`` is a stored fixture's hashes."""
    runs = RunStore(table, tenant=tenant)
    now = datetime.now(UTC).isoformat()
    outcome, evidence = _outcome(run, report, now, files)
    settled: dict[str, Any] = {"finished_at": now, "outcome": outcome}
    fields = {"accepted": {**settled, "evidence": evidence}} if evidence else settled
    if not evidence:
        fields["state"] = FINISHED
    stored = runs.advance(run["key"], run["run_id"], **fields) or runs.get(run["key"])
    if stored is None or stored["run_id"] != run["run_id"]:
        return None
    if stored.get("accepted"):
        stored = runs.complete(stored)
        if stored is None or stored["run_id"] != run["run_id"]:
            return outcome  # recorded by another call, and started over since
    return stored["outcome"]


def _outcome(
    run: Mapping[str, Any],
    report: Mapping[str, Any],
    now: str,
    files: Mapping[str, str] | None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """What is kept of a report: the outcome and, of an ``ok``, the evidence to record."""
    if run.get("kind") == "grade" and isinstance(report.get("grade"), Mapping):
        graded = graded_outcome(
            run,
            report["grade"],
            datetime.fromisoformat(now),
            reasons=REASONS,
            max_count=MAX_COUNT,
            max_duration_ms=MAX_DURATION_MS,
        )
        return graded, None
    result = report.get("result") if run.get("kind") != "grade" else None
    if not isinstance(result, Mapping):
        return failed_outcome(RUNNER, _name(report.get("error"), "runner_failed")), None
    status = result.get("status")
    failure: dict[str, str] = {}
    if status in ("error", "patch_failed"):
        given = report.get("failure")
        given = given if isinstance(given, Mapping) else {}
        failure["error"] = _name(given.get("error"), str(status))
        if given.get("gate") in GATES:
            failure["gate"] = given["gate"]
    entry = {
        **result,
        # Its own message may quote the fixture, and stays on the machine.
        "error": failure.get("error"),
        "started_at": run["started_at"],
        "validated_at": now,
        "validated_by": VALIDATED_BY,
    }
    try:
        evidence = checked_evidence(
            repository=run["repository"],
            default_grading=run["grading"],
            tasks=[run["task"]],
            body={"task_id": run["task"]["id"], "evidence": entry},
        )
        problems = _unaccountable(evidence, run["task"])
        # A stored fixture's files are known here; a run that ended early may have read none.
        if run["task"].get("stored_fixture") and (
            evidence.identity["files"] != files and (evidence.ok or evidence.identity["files"])
        ):
            problems.append("files")
        found = evidence.model_dump(exclude_none=True)
        if len(json.dumps(found)) > MAX_EVIDENCE:
            problems.append("size")
    except AppError as exc:
        # Not the message: it quotes the evidence.
        problems = [exc.code]
    if problems:
        logger.warning("The report was refused: %s", ", ".join(problems))
        return failed_outcome(RUNNER, "report_invalid"), None
    return outcome_of(found, failure), found if evidence.ok else None


def _unaccountable(evidence: fixtures.ValidationEvidence, task: Mapping[str, Any]) -> list[str]:
    """The fields that say something other than a count, a hash, or a name this module or the
    run's own fixture already has. The evidence has been held to the fixture's identity, which
    leaves what the machine alone reports."""
    problems = []
    cased = fixtures.cased(task)
    for run in (*evidence.base_runs, *evidence.reference_runs, *evidence.faults):
        if run.reason is not None and run.reason not in REASONS:
            problems.append("reason")
        counts = (run.passed, run.failed, run.errored, run.total, run.failed_known)
        if any(count is not None and count > MAX_COUNT for count in counts):
            problems.append("counts")
        if abs(run.exit_code or 0) > MAX_COUNT or (run.duration_ms or 0) > MAX_DURATION_MS:
            problems.append("exit_code or duration_ms")
    # Faults run in the order they are named, up to the one that ended the run.
    if cased:
        files = evidence.identity["files"]
        faults = fixtures.fault_files(files)
        stored = task.get("stored_fixture")
        refs = {stored, *files.values()} if stored else {task["fixture_source"]["commit"]}
    else:
        faults = list(task.get("faults") or [])
        hidden = task["hidden_tests"]
        refs = {hidden["ref"], hidden["sha"], task.get("reference"), *faults}
    if [fault.fault for fault in evidence.faults] != faults[: len(evidence.faults)]:
        problems.append("faults")
    if any((fault.fault_semantics is not None) != cased for fault in evidence.faults):
        problems.append("fault_semantics")
    if evidence.isolation:
        named = {*evidence.isolation.checked, *evidence.isolation.exposed}
        # A ref's commit is the machine's to resolve.
        if any(
            name not in refs and (cased or not hidden_tests.SHA.fullmatch(name)) for name in named
        ):
            problems.append("isolation")
    return problems


def _name(given: Any, otherwise: str) -> str:
    return given if isinstance(given, str) and given in ERRORS else otherwise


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
        bucket: str | None = None,
        s3: Any | None = None,
    ) -> None:
        self._table = table
        self._secret_id = secret_id
        self._region = region
        self._secrets = secrets
        self._microvms = microvms
        self._bucket = bucket
        self._s3 = s3

    def _files(self, tenant: str, run: Mapping[str, Any]) -> dict[str, dict[str, Any]] | None:
        """The files of the run's stored fixture, from the run's own user's."""
        stored = run["task"].get("stored_fixture")
        if not stored or not self._bucket:
            return None
        return FixtureFiles(self._bucket, self._region, tenant=tenant, client=self._s3).read(stored)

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
        names = (*GIVEN, *GIVEN_TO_GRADE) if taken.get("kind") == "grade" else GIVEN
        given = {name: taken[name] for name in names}
        stored = bool(taken["task"].get("stored_fixture"))
        credential: str | None = None
        try:
            if stored:
                given["fixture"] = self._files(tenant, taken)
                if given["fixture"] is None:
                    raise RunnerError("stored_fixture_missing")
            credential = grading_token(self._secret_id, self._region, self._secrets)
        except RunnerError as exc:
            # A stored fixture needs one only for a private benchmark repository.
            if not (stored and str(exc) == "grading_credential_missing"):
                finish(self._table, tenant, taken, {"error": str(exc)})
                return REFUSED
        return {"ok": True, "run": given, "credential": credential}

    def _finish(
        self, tenant: str, run: dict[str, Any], request: Mapping[str, Any]
    ) -> dict[str, Any]:
        report = request.get("report")
        if not isinstance(report, Mapping):
            return BAD_REQUEST
        if run["state"] == FINISHED:
            return {"ok": True}  # said again: the answer to the first was lost
        if run["state"] != RUNNING and "error" not in report:
            return REFUSED  # it was never given anything to find a result with
        try:
            files = self._files(tenant, run) if "result" in report else None
            known = hashes(files) if files is not None else None
            outcome = finish(self._table, tenant, run, report, known)
        except ConflictError:
            return UNAVAILABLE  # accepted: asked again, it is finished from there
        if outcome is None:
            return REFUSED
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
        bucket=os.environ.get("NIMBUS_FIXTURE_BUCKET"),
    ).handle(event)
