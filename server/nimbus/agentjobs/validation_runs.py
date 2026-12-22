"""Validations the stack runs itself: ``validate_bench``, without a CLI or docker of one's own.

The server is a Lambda: it has no container runtime, no git and no grading credential, and
must not run a fixture's code. So it *queues* the validation: one run per validation
identity, on a machine made for it (the template's ``BenchValidatorProject``, a CodeBuild
project with docker). That machine (:mod:`nimbus.worker.bench_validator`) runs the very gates
``nimbus bench validate`` runs (:func:`nimbus.cli.bench_grading.validate_task`) and records an
``ok`` through :func:`nimbus.agentjobs.evidence.record_validation`, as
``record_bench_validation`` does. Nothing else validates a task: a run that fails records no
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
#: A run claimed this long ago and never handed to a machine was abandoned by its request.
START_GRACE = timedelta(minutes=2)
ATTEMPTS = 6


class ValidatorUnavailableError(BadRequestError):
    """This stack has nowhere to run a validation."""

    code = "bench_validator_unavailable"


# --------------------------------------------------------------------------- #
# The machine
# --------------------------------------------------------------------------- #


class Starter(Protocol):
    """Starts the machine one run needs, and says whether it is still there."""

    def start(self, key: str, run_id: str) -> str: ...

    def ended(self, build_id: str) -> bool: ...


class CodeBuildStarter:
    """One build of the stack's validator project per run. A build is given two names (the
    identity's key and the run's id); it reads the rest from the table."""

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

    def start(self, key: str, run_id: str) -> str:
        build = self.client.start_build(
            projectName=self._project,
            idempotencyToken=run_id,
            environmentVariablesOverride=[
                {"name": "NIMBUS_VALIDATION_KEY", "value": key, "type": "PLAINTEXT"},
                {"name": "NIMBUS_VALIDATION_RUN", "value": run_id, "type": "PLAINTEXT"},
            ],
        )
        return str(build["build"]["id"])

    def ended(self, build_id: str) -> bool:
        builds = self.client.batch_get_builds(ids=[build_id]).get("builds") or []
        return not builds or builds[0].get("buildStatus") != "IN_PROGRESS"


# --------------------------------------------------------------------------- #
# The store
# --------------------------------------------------------------------------- #


class RunStore:
    """The latest run of each validation identity, on the shared table."""

    def __init__(self, table: Any) -> None:
        self._table = table

    def get(self, key: str) -> dict[str, Any] | None:
        found = self._read(key)
        return found[0] if found else None

    def _read(self, key: str) -> tuple[dict[str, Any], str] | None:
        item = self._table.get_item(
            Key={"pk": validation_pk(key), "sk": RUN_SK}, ConsistentRead=True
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
                        "pk": validation_pk(key),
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
        run or has finished: nothing it says counts then."""

        def decide(run: dict[str, Any] | None) -> dict[str, Any] | None:
            if run is None or run["run_id"] != run_id or run["state"] == FINISHED:
                return None
            if fields.get("state") == RUNNING and run["state"] != QUEUED:
                return None
            return {**run, **fields}

        run, written = self.change(key, decide)
        return run if written else None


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
    sourced = "fixture_source" in identity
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


def sandbox_problem(sandbox: Mapping[str, Any] | None) -> str | None:
    """Why the validator would not run a fixture's code under this grading: it runs in a
    digest-pinned image under docker with no network, or not at all."""
    if not sandbox:
        return "image_missing"
    if sandbox["runtime"] != "docker":
        return "runtime_not_docker"
    return None if sandbox["network"] == "none" else "network_not_none"


def _new_run(
    bench: Mapping[str, Any], task: Mapping[str, Any], key: str, requested_by: str, now: datetime
) -> dict[str, Any]:
    return {
        "run_id": secrets.token_hex(12),
        "key": key,
        "state": QUEUED,
        "requested_at": now.isoformat(),
        "requested_by": requested_by,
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


def _settled(
    run: dict[str, Any] | None, runs: RunStore, starter: Starter | None, now: datetime
) -> dict[str, Any] | None:
    """The run, finished with an error if its machine is gone without a word."""
    if run is None or run["state"] not in ACTIVE:
        return run
    if not run.get("build_id"):
        error = "runner_never_started" if _abandoned(run, now) else None
    else:
        try:
            error = "runner_stopped" if starter and starter.ended(run["build_id"]) else None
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
    failure, so asking again is always a read; ``rerun`` starts it over. Any other is queued.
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
    views: list[dict[str, Any]] = []
    started = 0
    for task in tasks:
        key = keys.get(task["id"])
        if key is None:
            continue
        # The run before the evidence: a run finishes only after recording its evidence.
        run = _settled(runs.get(key), runs, starter, now)
        record = validations.current(key)
        if is_ok(record):
            assert record is not None
            views.append(
                {
                    "task_id": task["id"],
                    "key": key,
                    "state": "validated",
                    "result": outcome_of(record),
                    "evidence": {
                        field: record.get(field)
                        for field in ("digest", "validated_at", "validated_by", "recorded_by")
                    },
                }
            )
            continue
        # A run that ended ok whose evidence was since superseded (a flaky record, say).
        superseded = bool(run and (run.get("outcome") or {}).get("ok")) and record is not None
        if run is not None and run["state"] in ACTIVE:
            views.append(_view(task["id"], key, run["state"], run))
            continue
        if run is not None and not rerun:
            result = outcome_of(record) if superseded and record else run.get("outcome")
            views.append({**_view(task["id"], key, "failed", run), "result": result})
            continue
        refused = sandbox_problem(
            fixtures.sandbox_of(fixtures.effective_grading(task, bench.get("grading")))
        )
        if refused:
            views.append(
                {
                    **_view(task["id"], key, "failed", None),
                    "result": failed_outcome(RUNNER, refused),
                }
            )
            continue
        if starter is None:
            raise ValidatorUnavailableError(
                "This stack has no bench validator: the server cannot run containers, and no "
                "machine that can is deployed. Deploy with BENCH_VALIDATION=true and set the "
                "grading credential, or run nimbus bench validate and record_bench_validation"
            )
        if started == MAX_STARTS:
            views.append(_view(task["id"], key, "not_started", None))
            continue
        mine = _new_run(bench, task, key, requested_by, now)
        seen = run["run_id"] if run else None

        def claim(
            current: dict[str, Any] | None,
            mine: dict[str, Any] = mine,
            seen: str | None = seen,
        ) -> dict[str, Any] | None:
            # Only over the finished run (or none) this call decided on: another call that
            # got here first is the one whose run stands.
            return mine if (current or {}).get("run_id") == seen else None

        stored, claimed = runs.change(key, claim)
        if claimed:
            started += 1
            stored = _start(mine, runs, starter, now)
        assert stored is not None
        state = "failed" if stored["state"] == FINISHED else stored["state"]
        views.append(
            {
                **_view(task["id"], key, state, stored),
                **({"started": True} if claimed and state != "failed" else {}),
                **({"result": stored["outcome"]} if state == "failed" else {}),
            }
        )
    counts: dict[str, int] = {}
    for view in views:
        counts[view["state"]] = counts.get(view["state"], 0) + 1
    return {
        "benchmark_id": bench["benchmark_id"],
        "all_validated": counts.get("validated", 0) == len(views),
        "counts": counts,
        "tasks": views,
    }


def _start(
    run: dict[str, Any], runs: RunStore, starter: Starter, now: datetime
) -> dict[str, Any] | None:
    """Hand a claimed run to a machine."""
    try:
        build_id = starter.start(run["key"], run["run_id"])
    except (ClientError, BotoCoreError) as exc:
        code = (
            exc.response.get("Error", {}).get("Code")
            if isinstance(exc, ClientError)
            else type(exc).__name__
        )
        logger.warning("A validation run could not be started: %s", code)
        fields: dict[str, Any] = {
            "state": FINISHED,
            "finished_at": now.isoformat(),
            "outcome": failed_outcome(RUNNER, "runner_not_started"),
        }
    else:
        fields = {"build_id": build_id}
    return runs.advance(run["key"], run["run_id"], **fields) or runs.get(run["key"])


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
