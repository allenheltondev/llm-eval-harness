"""Validations the stack runs itself: ``validate_bench``, without a CLI or docker of one's own.

The server is a Lambda: it has no container runtime, no git and no grading credential, and
must not run a fixture's code. So it *queues* the validation: one run per validation
identity, on a machine made for it (the template's ``BenchValidatorProject``, a CodeBuild
project with docker, or ``BenchValidatorImage``, a MicroVM). That machine
(:mod:`nimbus.worker.bench_validator`) runs the very gates
``nimbus bench validate`` runs (:func:`nimbus.cli.bench_grading.validate_task`), and an ``ok``
is held to :func:`nimbus.agentjobs.evidence.checked_evidence` and recorded, as
``record_bench_validation``'s is. Nothing else validates a task: a run that fails records no
evidence, only its own outcome here.

One item per identity, beside its evidence::

    pk  VALIDATION#{key}   sk  RUN     the latest run: queued, running or finished

Every write replaces the item only if it is still the one read (``rev``), so two calls at the
same moment start one run, and a run that was superseded can write nothing.

What a run found is kept, and answered over MCP, as :func:`outcome_of`: counts, hashes and
error names. The names of a case's files, a command's output and git's messages stay on the
machine that ran it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from boto3.dynamodb.conditions import Attr
from botocore.exceptions import BotoCoreError, ClientError

from nimbus.agentjobs import fixtures
from nimbus.agentjobs.validations import ValidationStore, is_ok, parse_time, validation_pk
from nimbus.errors import BadRequestError, ConflictError, NotFoundError
from nimbus.store import ddb_items
from nimbus.tenants import DEFAULT_TENANT

logger = logging.getLogger(__name__)

RUN_SK = "RUN"
QUEUED, RUNNING, FINISHED = "queued", "running", "finished"
ACTIVE = (QUEUED, RUNNING)
#: The gates in the order they run. ``patches`` is a freeze commit's alone.
GATES = ("fetch", "isolation", "patches", "base", "reference", "repeats", "faults")
#: Where a run that never reached the gates failed.
RUNNER = "runner"
#: The gate each verdict on a fixture is of (an ``error``'s is named by the run itself).
GATE_OF = {
    "passes_on_base": "base",
    "fails_on_reference": "reference",
    "no_reference": "reference",
    "flaky": "repeats",
    "misses_fault": "faults",
    "patch_failed": "patches",
    "not_isolated": "isolation",
    "exposed": "isolation",
}
#: The most runs one request starts: it must answer within an MCP request's time.
MAX_STARTS = 20
#: On a failed run: a retry was asked for that its call had no start left for.
RETRY = "retry_requested"
#: A run claimed this long ago and never handed to a machine was abandoned by its request.
START_GRACE = timedelta(minutes=2)
#: How long a run on a host this stack no longer uses is waited for: nothing here can ask
#: whether its machine is still there, and most runs take minutes.
OTHER_HOST_GRACE = timedelta(hours=1)
#: The host of the runs stored before there was a choice.
CODEBUILD = "codebuild"
MICROVM = "microvm"
ATTEMPTS = 6


class ValidatorUnavailableError(BadRequestError):
    """This stack has nowhere to run a validation."""

    code = "bench_validator_unavailable"


# --------------------------------------------------------------------------- #
# The machine
# --------------------------------------------------------------------------- #


class Starter(Protocol):
    """Starts the machine one run needs, and says whether it is still there."""

    #: What kind of machine: only a starter of the same kind can be asked about one.
    host: str

    def start(self, key: str, run_id: str, tenant: str, token: str) -> str: ...

    def ended(self, build_id: str) -> bool: ...


class CodeBuildStarter:
    """One build of the stack's validator project per run. A build is given three names (the
    identity's key, the run's id and the tenant); it reads the rest from the table, with a role
    of its own, so it has no use for the run's token."""

    host = CODEBUILD

    def __init__(self, project: str, region: str, client: Any | None = None) -> None:
        self._project = project
        self._region = region
        self._client = client

    @property
    def client(self) -> Any:
        if self._client is None:
            import boto3

            self._client = boto3.client("codebuild", region_name=self._region)
        return self._client

    def start(self, key: str, run_id: str, tenant: str, token: str) -> str:
        build = self.client.start_build(
            projectName=self._project,
            idempotencyToken=run_id,
            environmentVariablesOverride=[
                {"name": "NIMBUS_VALIDATION_KEY", "value": key, "type": "PLAINTEXT"},
                {"name": "NIMBUS_VALIDATION_RUN", "value": run_id, "type": "PLAINTEXT"},
                {"name": "NIMBUS_VALIDATION_TENANT", "value": tenant, "type": "PLAINTEXT"},
            ],
        )
        return str(build["build"]["id"])

    def ended(self, build_id: str) -> bool:
        builds = self.client.batch_get_builds(ids=[build_id]).get("builds") or []
        return not builds or builds[0].get("buildStatus") != "IN_PROGRESS"


class MicrovmStarter:
    """One MicroVM of the stack's validator image per run (:mod:`nimbus.worker.microvm`). It
    is given the same three names as a build and the run's one-time token, which is all it can
    do anything with: its role reaches only the broker (:mod:`.validation_broker`)."""

    host = MICROVM
    #: Three repeats on two trees and up to 20 faults, at 10 minutes a run: as the build's.
    MAX_SECONDS = 5 * 60 * 60

    def __init__(
        self, image: str, role: str, log_group: str, region: str, client: Any | None = None
    ) -> None:
        self._image = image
        self._role = role
        self._log_group = log_group
        self._region = region
        self._client = client

    @property
    def client(self) -> Any:
        if self._client is None:
            import boto3

            self._client = boto3.client("lambda-microvms", region_name=self._region)
        return self._client

    def start(self, key: str, run_id: str, tenant: str, token: str) -> str:
        partition = self._image.split(":")[1]
        connector = (
            f"arn:{partition}:lambda:{self._region}:aws:network-connector:aws-network-connector"
        )
        started = self.client.run_microvm(
            imageIdentifier=self._image,
            executionRoleArn=self._role,
            ingressNetworkConnectors=[f"{connector}:NO_INGRESS"],
            # For the grading remote and the image's registry; the tests' sandbox has none.
            egressNetworkConnectors=[f"{connector}:INTERNET_EGRESS"],
            maximumDurationInSeconds=self.MAX_SECONDS,
            # Idle means no inbound traffic, and there never is any.
            idlePolicy={
                "maxIdleDurationSeconds": self.MAX_SECONDS,
                "suspendedDurationSeconds": 0,
                "autoResumeEnabled": False,
            },
            logging={"cloudWatch": {"logGroup": self._log_group, "logStream": f"run/{run_id}"}},
            runHookPayload=json.dumps(
                {"key": key, "run_id": run_id, "tenant": tenant, "token": token}
            ),
            clientToken=run_id,
        )
        return str(started["microvmId"])

    def ended(self, build_id: str) -> bool:
        try:
            state = self.client.get_microvm(microvmIdentifier=build_id).get("state")
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
                return True
            raise
        return state in ("TERMINATING", "TERMINATED")


# --------------------------------------------------------------------------- #
# The store
# --------------------------------------------------------------------------- #


class RunStore:
    """The latest run of each of one tenant's validation identities, on the shared table."""

    def __init__(self, table: Any, *, tenant: str = DEFAULT_TENANT) -> None:
        self._table = table
        self.tenant = tenant

    def get(self, key: str) -> dict[str, Any] | None:
        found = self._read(key)
        return found[0] if found else None

    def _read(self, key: str) -> tuple[dict[str, Any], str] | None:
        item = self._table.get_item(
            Key={"pk": validation_pk(key, self.tenant), "sk": RUN_SK}, ConsistentRead=True
        ).get("Item")
        run = ddb_items.parse_json(item.get("run"), default=None) if item else None
        return (run, item["rev"]) if isinstance(run, dict) else None

    def change(
        self, key: str, decide: Callable[[dict[str, Any] | None], dict[str, Any] | None]
    ) -> tuple[dict[str, Any] | None, bool]:
        """Replace the identity's run with what ``decide`` makes of the current one, unless
        it answers ``None``. Returns the run now stored and whether this call wrote it. When
        another write came first, ``decide`` is asked again of what that one left."""
        for _ in range(ATTEMPTS):
            found = self._read(key)
            current, rev = found if found else (None, None)
            wanted = decide(current)
            if wanted is None:
                return current, False
            try:
                self._table.put_item(
                    Item={
                        "pk": validation_pk(key, self.tenant),
                        "sk": RUN_SK,
                        "rev": secrets.token_hex(8),
                        "run": ddb_items.dump_json(wanted),
                    },
                    ConditionExpression=Attr("rev").eq(rev) if rev else Attr("pk").not_exists(),
                )
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
                continue
            return wanted, True
        raise ConflictError(
            "Other requests kept changing this validation run; try again", detail={"key": key}
        )

    def advance(self, key: str, run_id: str, **fields: Any) -> dict[str, Any] | None:
        """Change fields of run ``run_id``; ``None`` when it is no longer the identity's
        run, has finished or has had a report accepted: nothing else said of it counts."""

        def decide(run: dict[str, Any] | None) -> dict[str, Any] | None:
            if run is None or run["run_id"] != run_id or run["state"] == FINISHED:
                return None
            if run.get("accepted"):
                return None
            if fields.get("state") == RUNNING and run["state"] != QUEUED:
                return None
            return {**run, **fields}

        run, written = self.change(key, decide)
        return run if written else None

    def complete(self, run: Mapping[str, Any]) -> dict[str, Any] | None:
        """Finish a run whose ``ok`` report was accepted: record the evidence kept with it,
        then its outcome. Whoever finds such a run may do it, and more than once: it is the
        same evidence each time, so the same record. Returns the identity's run now."""
        accepted = run["accepted"]
        ValidationStore(self._table, tenant=self.tenant).record(
            fixtures.ValidationEvidence.model_validate(accepted["evidence"]),
            recorded_by=run["requested_by"],
            recorded_for={"benchmark_id": run["benchmark_id"], "task_id": run["task"]["id"]},
        )

        def decide(current: dict[str, Any] | None) -> dict[str, Any] | None:
            if current is None or current["run_id"] != run["run_id"]:
                return None
            if current["state"] == FINISHED:
                return None
            rest = {name: value for name, value in current.items() if name != "accepted"}
            settled = {name: accepted[name] for name in ("finished_at", "outcome")}
            return {**rest, "state": FINISHED, **settled}

        return self.change(run["key"], decide)[0]


# --------------------------------------------------------------------------- #
# What a run found
# --------------------------------------------------------------------------- #


def _counts(run: Mapping[str, Any]) -> dict[str, Any]:
    keys = ("status", "reason", "passed", "failed", "errored", "total")
    return {key: run[key] for key in keys if run.get(key) is not None}


def failed_outcome(gate: str, error: str, **detail: Any) -> dict[str, Any]:
    """The outcome of a run that ended before the gates had anything to say."""
    return {"status": "error", "ok": False, "failing_gate": gate, "error": error, **detail}


def outcome_of(
    evidence: Mapping[str, Any], failure: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """One validation's result per gate, from its evidence (``bench validate``'s entry):
    counts, hashes and error names, never a test case, a file of the case or an output.

    ``failure`` names the gate and error of an ``error`` or ``patch_failed``."""
    status = str(evidence["status"])
    identity = dict(evidence.get("identity") or {})
    sourced = fixtures.cased(identity)
    files = identity.pop("files", None) or {}
    failing = None
    error = None
    if status != "ok":
        failing = (failure or {}).get("gate") or GATE_OF.get(status, RUNNER)
        error = (failure or {}).get("error") or status
    order = [gate for gate in GATES if gate != "patches" or sourced]
    gates: dict[str, dict[str, Any]] = {}
    reached = True
    for gate in order:
        gates[gate] = {"result": "fail" if gate == failing else "pass" if reached else "not_run"}
        reached = reached and gate != failing
    if failing == RUNNER:
        gates = {gate: {"result": "not_run"} for gate in order}
    isolation = evidence.get("isolation")
    if isolation:
        gates["isolation"] |= {
            "separate_remote": isolation["separate_remote"],
            "checked": len(isolation.get("checked") or []),
            "exposed": list(isolation.get("exposed") or []),
        }
    for gate in ("base", "reference"):
        gates[gate]["runs"] = [_counts(run) for run in evidence.get(f"{gate}_runs") or []]
    gates["reference"]["expected_total"] = evidence.get("expected_total")
    faults = []
    for index, fault in enumerate(evidence.get("faults") or [], start=1):
        name = fault["fault"]
        faults.append(
            {
                "fault": index,
                # A ref is the bench's own argument; a patch's name is the case's to keep.
                **({"patch_sha256": files.get(name)} if sourced else {"ref": name}),
                "sha": fault["sha"],
                **({"semantics": fault["fault_semantics"]} if fault.get("fault_semantics") else {}),
                "caught": fixtures.hidden_tests.failed_a_test(fault),
                **_counts(fault),
            }
        )
    gates["faults"]["runs"] = faults
    if status == "ok" and not faults:
        # As the CLI says of it: an ok, with nothing to be sensitive to.
        gates["faults"]["result"] = "no_faults"
    return {
        "status": status,
        "ok": status == "ok",
        "failing_gate": failing,
        "error": error,
        "gates": gates,
        "identity": {
            **identity,
            **(
                {
                    "files": {
                        "count": len(files),
                        "sha256": hashlib.sha256(
                            json.dumps(files, sort_keys=True).encode()
                        ).hexdigest(),
                    }
                }
                if files
                else {}
            ),
        },
        "reference_sha": evidence.get("reference_sha"),
        "tests_digest": evidence.get("tests_digest"),
    }


# --------------------------------------------------------------------------- #
# Asking for one
# --------------------------------------------------------------------------- #


def host_problem(task: Mapping[str, Any], host: str) -> str | None:
    """Why this kind of machine cannot validate the task. A build has no broker, and reads no
    one's stored fixtures."""
    if task.get("stored_fixture") and host != MICROVM:
        return "stored_fixture_needs_microvm"
    return None


def sandbox_problem(sandbox: Mapping[str, Any] | None) -> str | None:
    """Why the validator would not run a fixture's code under this grading: it runs in a
    digest-pinned image under docker with no network, or not at all."""
    if not sandbox:
        return "image_missing"
    if sandbox["runtime"] != "docker":
        return "runtime_not_docker"
    return None if sandbox["network"] == "none" else "network_not_none"


def new_run(
    bench: Mapping[str, Any],
    task: Mapping[str, Any],
    key: str,
    requested_by: str,
    now: datetime,
    host: str,
    token: str,
) -> dict[str, Any]:
    return {
        "run_id": secrets.token_hex(12),
        # What the machine proves the run is its own with. Only its hash is kept.
        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
        "key": key,
        "state": QUEUED,
        "requested_at": now.isoformat(),
        "requested_by": requested_by,
        "host": host,
        "benchmark_id": bench["benchmark_id"],
        "repository": bench["repository"],
        # The fixture as it is now: refs and SHAs only. The validator reaches the same key
        # from it, or runs nothing.
        "task": {"id": task["id"], **fixtures.fixture_view(task)},
        "grading": fixtures.effective_grading(task, bench.get("grading")),
    }


def _abandoned(run: Mapping[str, Any], now: datetime) -> bool:
    at = parse_time(run.get("requested_at"))
    return (
        run["state"] == QUEUED
        and not run.get("build_id")
        and (at is None or now - at > START_GRACE)
    )


def settled(
    run: dict[str, Any] | None,
    runs: RunStore,
    starter: Starter | None,
    now: datetime,
    rerun: bool,
) -> dict[str, Any] | None:
    """The run, finished with an error if its machine is gone without a word, or is on a host
    this stack has left: then after a while, or at once when a rerun is asked for. Should that
    machine still be at work, nothing it says counts any more. A run whose report was accepted
    and whose machine got no further is finished from there."""
    if run is None or run["state"] not in ACTIVE:
        return run
    if run.get("accepted"):
        try:
            return runs.complete(run)
        except ConflictError:
            return run
    if not run.get("build_id"):
        error = "runner_never_started" if _abandoned(run, now) else None
    elif starter is None or run.get("host", CODEBUILD) != starter.host:
        at = parse_time(run.get("started_at") or run.get("requested_at"))
        waited = at is None or now - at > OTHER_HOST_GRACE
        error = "runner_host_changed" if waited or (rerun and starter is not None) else None
    else:
        try:
            error = "runner_stopped" if starter.ended(run["build_id"]) else None
        except (ClientError, BotoCoreError):
            logger.warning("The state of validation build %s could not be read", run["build_id"])
            error = None
    if error is None:
        return run
    lost = runs.advance(
        run["key"],
        run["run_id"],
        state=FINISHED,
        finished_at=now.isoformat(),
        outcome=failed_outcome(RUNNER, error),
    )
    # Not written: the machine reported before it went. What it said is what is stored.
    return lost or runs.get(run["key"])


def _view(task_id: str, key: str, state: str, run: Mapping[str, Any] | None) -> dict[str, Any]:
    view: dict[str, Any] = {"task_id": task_id, "key": key, "state": state}
    for field in ("run_id", "requested_at", "started_at", "finished_at"):
        if run and run.get(field):
            view[field] = run[field]
    return view


def _standing(
    task_id: str, key: str, run: Mapping[str, Any] | None, record: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Where a task with a run or evidence stands. ``ok`` evidence settles it, whatever its
    run says."""
    if record is not None and is_ok(record):
        fields = ("digest", "validated_at", "validated_by", "recorded_by")
        return {
            **_view(task_id, key, "validated", None),
            "result": outcome_of(record),
            "evidence": {field: record.get(field) for field in fields},
        }
    assert run is not None
    if run["state"] in ACTIVE:
        return _view(task_id, key, run["state"], run)
    outcome = run.get("outcome") or {}
    # A run that ended ok whose evidence was since superseded (a flaky record, say).
    result = outcome_of(record) if outcome.get("ok") and record is not None else outcome
    return {**_view(task_id, key, "failed", run), "result": result}


def request_validations(
    bench: Mapping[str, Any],
    *,
    task_id: str | None,
    rerun: bool,
    validations: ValidationStore,
    runs: RunStore,
    starter: Starter | None,
    requested_by: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Each graded task's validation (or ``task_id``'s alone), started where there is none.

    A task whose current evidence is ``ok`` is answered from it: nothing runs. One being
    validated is answered as it stands. One whose last run failed is answered with that
    failure, so asking again is a read; ``rerun`` starts it over, and one that did not fit in
    this call's :data:`MAX_STARTS` is started by the next. Any other is queued.
    """
    now = now or datetime.now(UTC)
    tasks = [task for task in bench["tasks"] if task_id is None or task["id"] == task_id]
    if task_id is not None and not tasks:
        raise NotFoundError("No task with that id", detail={"task_id": task_id})
    keys = {
        task["id"]: key
        for task in tasks
        if (key := fixtures.validation_key(bench["repository"], task, bench.get("grading")))
    }
    if not keys:
        raise BadRequestError(
            f"Task {task_id} has no grading fixture: there is nothing to validate"
            if task_id is not None
            else "No task of this bench has a grading fixture: there is nothing to validate"
        )
    graded = [task for task in tasks if task["id"] in keys]
    # Each run is read before its evidence: a run finishes only after recording it.
    found = {
        task["id"]: settled(runs.get(keys[task["id"]]), runs, starter, now, rerun)
        for task in graded
    }
    views: dict[str, dict[str, Any]] = {}
    started = 0
    # The never-run first, then the longest since their last run: however often a call is
    # repeated, the bound on starts keeps no task from its turn.
    for task in sorted(graded, key=lambda task: (found[task["id"]] or {}).get("requested_at", "")):
        name, key = task["id"], keys[task["id"]]
        run = found[name]
        record = validations.current(key)
        again = rerun or bool(run and run.get(RETRY))
        if is_ok(record) or (run is not None and (run["state"] in ACTIVE or not again)):
            views[name] = _standing(name, key, run, record)
            continue
        refused = sandbox_problem(
            fixtures.sandbox_of(fixtures.effective_grading(task, bench.get("grading")))
        )
        if refused is None and starter is not None:
            refused = host_problem(task, starter.host)
        if refused:
            views[name] = {
                **_view(name, key, "failed", None),
                "result": failed_outcome(RUNNER, refused),
            }
            continue
        if starter is None:
            raise ValidatorUnavailableError(
                "This stack has no bench validator: the server cannot run containers, and no "
                "machine that can is deployed. Deploy with BENCH_VALIDATION=true and set the "
                "grading credential, or run nimbus bench validate and record_bench_validation"
            )
        seen = run["run_id"] if run else None
        full = started == MAX_STARTS
        if full and run is None:
            views[name] = _view(name, key, "not_started", None)
            continue
        # Past the bound, the failed run is marked instead: the retry asked for here is
        # owed, and the next call starts it whether or not that call says rerun.
        token = secrets.token_urlsafe(32)
        mine = (
            {**run, RETRY: True}
            if full and run
            else new_run(bench, task, key, requested_by, now, starter.host, token)
        )

        def claim(
            current: dict[str, Any] | None,
            mine: dict[str, Any] = mine,
            seen: str | None = seen,
        ) -> dict[str, Any] | None:
            # Only over the finished run (or none) this call decided on: another call that
            # got here first is the one whose run stands.
            return mine if (current or {}).get("run_id") == seen else None

        stored, claimed = runs.change(key, claim)
        if claimed and full:
            views[name] = _view(name, key, "not_started", None)
            continue
        if claimed:
            started += 1
            stored = hand_over(mine, runs, starter, now, token)
        assert stored is not None
        # Read again: another call's run may have started and finished, and its evidence been
        # recorded, since this call looked.
        views[name] = _standing(name, key, stored, validations.current(key))
        if claimed and views[name]["state"] in ACTIVE:
            views[name]["started"] = True
    answered = [views[task["id"]] for task in graded]
    counts: dict[str, int] = {}
    for view in answered:
        counts[view["state"]] = counts.get(view["state"], 0) + 1
    return {
        "benchmark_id": bench["benchmark_id"],
        "all_validated": counts.get("validated", 0) == len(answered),
        "counts": counts,
        "tasks": answered,
    }


def hand_over(
    run: dict[str, Any], runs: RunStore, starter: Starter, now: datetime, token: str
) -> dict[str, Any] | None:
    """Hand a claimed run to a machine."""
    try:
        build_id = starter.start(run["key"], run["run_id"], runs.tenant, token)
    except (ClientError, BotoCoreError) as exc:
        code = (
            exc.response.get("Error", {}).get("Code")
            if isinstance(exc, ClientError)
            else type(exc).__name__
        )
        logger.warning("A validation run could not be started: %s", code)
        failed = runs.advance(
            run["key"],
            run["run_id"],
            state=FINISHED,
            finished_at=now.isoformat(),
            outcome=failed_outcome(RUNNER, "runner_not_started"),
        )
        return failed or runs.get(run["key"])

    def started(current: dict[str, Any] | None) -> dict[str, Any] | None:
        # Even on a run that is already over: its machine is ended by this name.
        if current is None or current["run_id"] != run["run_id"]:
            return None
        return {**current, "build_id": build_id}

    return runs.change(run["key"], started)[0]


def latest_failure(run: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """What the preflight says of an unvalidated task's run on this stack."""
    if run is None:
        return None
    if run["state"] in ACTIVE:
        return {"state": run["state"]}
    outcome = run.get("outcome") or {}
    if outcome.get("ok"):
        return None  # superseded since: the current record's status says why
    return {
        "state": "failed",
        "failing_gate": outcome.get("failing_gate"),
        "error": outcome.get("error"),
    }
