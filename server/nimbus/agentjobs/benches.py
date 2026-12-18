"""Benchmarks defined on the stack: created, appended to and dispatched from the app.

A *bench* is what ``nimbus bench run`` keeps on one machine in its run record, kept here
in the shared table instead, so the Benchmarks tab can build one, add to it and run it
from any device, and the report knows every cell it dispatched::

    pk  BENCH#{run_id}   sk  META               the bench (JSON in ``bench``), GSI1 BENCH
    pk  BENCH#{run_id}   sk  CELL#{case}#{arm}#{trial}   how dispatching one cell went

What a bench may be is what Updraft's catalog says
(``GET /api/benchmark/catalog``, software-factory-cli #235): its repository, workflows,
the agents that can be an arm or the judge, the actors allowed to dispatch, and the
commit each hidden-test ref is at. Appending follows ``nimbus bench run``'s resume rules
(:func:`nimbus.cli.bench.check_run_identity`): arms and cases may be added and a case's
tags changed; the repository, workflow, config version, judge, trials, an arm's agent and
how a case is graded may not, as the arms already run would no longer be comparable.

Dispatch is Updraft's ``POST /api/benchmark/jobs``, sent with this installation's API key
(:mod:`nimbus.agentjobs.updraft`; SigV4-signed with this server's role, for one release,
on a stack with no key), cell by cell, idempotent there: a cell sent twice answers
``duplicate``. One call sends at most :data:`DISPATCH_BATCH` cells and starts none after
:data:`DISPATCH_BUDGET_SECONDS`, each cell's result stored as soon as it is known, so it
returns inside the API's timeout however slow Updraft is; the app calls again, with the
same *pass*, until nothing is left. A pass tries each cell at most once, so cells Updraft
refuses never hold back the ones after them.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

import httpx
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from nimbus.agentjobs import updraft as contract
from nimbus.agentjobs.benchmark import HIDDEN_TEST_PASSES
from nimbus.agentjobs.compare import wilson
from nimbus.cli.bench import (
    MAX_ARMS,
    MAX_CASE_TAGS,
    MAX_CASES,
    MAX_CELLS,
    MAX_HIDDEN_COMMAND_LENGTH,
    MAX_HIDDEN_PATHS,
    MAX_TRIALS,
    hidden_path_ok,
    hidden_ref_ok,
)
from nimbus.errors import AppError, BadRequestError, ConflictError, NotFoundError
from nimbus.store import ddb_items
from nimbus.store.ddb_items import GSI1_PK, GSI1_SK, META_SK

BENCH_PARTITION = "BENCH"
CELL_PREFIX = "CELL#"
#: Updraft's identity pattern for run, case and arm ids (benchmarks/config.ts).
ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
#: New cells one dispatch call sends; the app calls again for the rest.
DISPATCH_BATCH = 40
#: Cells dispatched at once.
DISPATCH_CONCURRENCY = 6
#: Waits before retrying a throttled or failed dispatch, as ``nimbus bench run`` does.
DISPATCH_RETRY_SECONDS = (1.0, 3.0)
# How long one dispatch call may spend sending: the API in front of the server gives up
# at 30 seconds, and a request still waiting at the budget is cut off then.
DISPATCH_BUDGET_SECONDS = 20.0
# The longest one request to Updraft may take, inside the budget.
DISPATCH_ATTEMPT_SECONDS = 10.0
#: The most benches one listing returns.
MAX_LISTED = 200


class UpdraftUnavailableError(AppError):
    """This stack is not set up to reach Updraft's benchmark API."""

    status_code = 400
    code = "updraft_unavailable"


class UpdraftError(AppError):
    """Updraft answered, but not with what was asked for."""

    status_code = 502
    code = "updraft_error"


class UpdraftRefusedError(AppError):
    """Updraft understood the request and refused it; ``detail`` says why (its disposition)."""

    status_code = 409
    code = "updraft_refused"


def bench_key(run_id: str) -> str:
    return f"{BENCH_PARTITION}#{run_id}"


def cell_key(case_id: str, arm: str, trial: int | None) -> str:
    return f"{CELL_PREFIX}{case_id}#{arm}#{trial or 1}"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _id(value: Any, what: str) -> str:
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise BadRequestError(
            f"{what} must be 1-64 letters, digits, '_', '.' or '-', "
            "starting with a letter or digit",
            detail={"field": what},
        )
    return value


# --------------------------------------------------------------------------- #
# The catalog
# --------------------------------------------------------------------------- #


def _workflow(catalog: Mapping[str, Any], workflow: str) -> Mapping[str, Any]:
    for entry in catalog.get("workflows") or []:
        if entry.get("id") == workflow:
            return entry
    raise BadRequestError(
        "That workflow is not a benchmark workflow in Updraft's published config",
        detail={"workflow": workflow},
    )


def _names(agents: Iterable[Mapping[str, Any]]) -> set[str]:
    return {str(agent.get("name")) for agent in agents}


# --------------------------------------------------------------------------- #
# Creating and appending: the rules
# --------------------------------------------------------------------------- #


def new_bench(spec: Mapping[str, Any], catalog: Mapping[str, Any]) -> dict[str, Any]:
    """A new, empty bench on one of the catalog's workflows, its config version pinned."""
    run_id = spec.get("run_id") or f"bench-{datetime.now(UTC):%Y%m%d}-{secrets.token_hex(3)}"
    _id(run_id, "run_id")
    workflow = _workflow(catalog, str(spec.get("workflow")))
    actor = spec.get("actor")
    actors = list(workflow.get("actors") or [])
    if actor is None and len(actors) == 1:
        actor = actors[0]
    if actor not in actors:
        raise BadRequestError(
            "Pick the GitHub login allowed to dispatch this workflow that applied the "
            "benchmark label to its issues",
            detail={"actors": actors},
        )
    trials = spec.get("trials", 1)
    if type(trials) is not int or not 1 <= trials <= MAX_TRIALS:
        raise BadRequestError(f"trials must be a whole number from 1 to {MAX_TRIALS}")
    judge = spec.get("judge")
    if judge is not None and judge not in _names(workflow.get("judges") or []):
        raise BadRequestError(
            "That agent cannot judge this workflow (it must be enabled with a model, and the "
            "workflow's action needs a review prompt)",
            detail={"judge": judge},
        )
    now = _now()
    return {
        "run_id": run_id,
        "repository": catalog["repository"],
        "workflow": workflow["id"],
        "actor": actor,
        "config_version": catalog["configVersion"],
        "trials": trials,
        "judge": judge,
        "arms": {},
        "cases": [],
        "created_at": now,
        "updated_at": now,
        "version": 0,
    }


def _same_repository(bench: Mapping[str, Any], catalog: Mapping[str, Any]) -> None:
    if catalog.get("repository") != bench["repository"]:
        raise ConflictError(
            "Updraft now benchmarks another repository than this bench was built on; "
            "create a new benchmark",
            detail={"bench": bench["repository"], "updraft": catalog.get("repository")},
        )


def add_arm(
    bench: dict[str, Any], name: Any, agent: Any, catalog: Mapping[str, Any]
) -> dict[str, Any]:
    """The bench with arm ``name`` running ``agent``. Adding an arm that is already there
    with the same agent changes nothing; with another agent it is refused.

    The catalog describes Updraft's active config, and a bench dispatches with the config
    version it was created on; once they differ, the catalog cannot say whether an agent
    exists in the bench's version, so a new arm is refused rather than accepted here and
    refused by every dispatch."""
    _id(name, "arm")
    arms: dict[str, str] = dict(bench["arms"])
    if name in arms:
        if arms[name] != agent:
            raise ConflictError(
                "That arm already runs another agent; name a new arm instead",
                detail={"arm": name, "agent": arms[name]},
            )
        return bench
    _same_repository(bench, catalog)
    if catalog.get("configVersion") != bench["config_version"]:
        raise ConflictError(
            f"Updraft's config has changed since this bench was created (it runs config "
            f"version {bench['config_version']}, Updraft is on {catalog.get('configVersion')}), "
            "so a new arm can't be checked against it; create a new benchmark to compare "
            "agents on the current config",
            detail={
                "config_version": bench["config_version"],
                "active": catalog.get("configVersion"),
            },
        )
    workflow = _workflow(catalog, bench["workflow"])
    if agent not in _names(workflow.get("builders") or []):
        raise BadRequestError(
            "That agent cannot build for this workflow (it must be enabled with a model, in "
            "one of the workflow's builder pools)",
            detail={"agent": agent},
        )
    if agent == bench.get("judge"):
        raise BadRequestError("The judge cannot also be an arm's agent", detail={"agent": agent})
    if len(arms) >= MAX_ARMS:
        raise BadRequestError(f"One benchmark holds at most {MAX_ARMS} arms")
    _check_cells(len(arms) + 1, len(bench["cases"]), bench["trials"])
    arms[name] = agent
    return {**bench, "arms": arms}


def _check_cells(arms: int, cases: int, trials: int) -> None:
    if arms * cases * trials > MAX_CELLS:
        raise BadRequestError(
            f"That would be {arms * cases * trials} jobs; one benchmark holds at most {MAX_CELLS}"
        )


def _hidden_tests(raw: Any, catalog: Mapping[str, Any]) -> dict[str, Any] | None:
    """A case's hidden tests as Updraft takes them, pinned to the commit the catalog says
    their ref is at."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise BadRequestError("hidden_tests must have a ref, paths and a command")
    ref = raw.get("ref")
    if not hidden_ref_ok(ref):
        raise BadRequestError(
            "hidden_tests.ref must be a full ref such as refs/updraft/hidden/<case>, not "
            "under refs/heads, refs/tags or refs/pull",
            detail={"ref": ref},
        )
    sha = next((r["sha"] for r in catalog.get("hiddenRefs") or [] if r.get("ref") == ref), None)
    if sha is None:
        raise BadRequestError(
            "Updraft does not see that hidden-test ref in the benchmark repository",
            detail={"ref": ref},
        )
    if not catalog.get("private"):
        raise BadRequestError(
            "Hidden tests need a private benchmark repository: Updraft refuses them otherwise"
        )
    paths = raw.get("paths")
    if (
        not isinstance(paths, list)
        or not 1 <= len(paths) <= MAX_HIDDEN_PATHS
        or not all(hidden_path_ok(path) for path in paths)
    ):
        raise BadRequestError(
            f"hidden_tests.paths must be 1-{MAX_HIDDEN_PATHS} relative paths (no '.', '..', "
            "'.git', leading '-' or wildcards)"
        )
    command = raw.get("command")
    if not (
        isinstance(command, str)
        and command.strip()
        and len(command) <= MAX_HIDDEN_COMMAND_LENGTH
        and not re.search(r"[\x00-\x1f\x7f]", command)
    ):
        raise BadRequestError(
            f"hidden_tests.command must be one line of at most {MAX_HIDDEN_COMMAND_LENGTH} "
            "characters"
        )
    expected = raw.get("expectedTotal")
    if expected is not None and (type(expected) is not int or not 1 <= expected <= 10_000_000):
        raise BadRequestError("hidden_tests.expectedTotal must be a whole number from 1")
    return {
        "ref": ref,
        "sha": sha,
        "paths": list(paths),
        "command": command,
        **({"expectedTotal": expected} if expected is not None else {}),
    }


def _grading(case: Mapping[str, Any]) -> dict[str, Any]:
    """What grades a case (as :func:`nimbus.cli.bench.case_spec`): its issue, its hidden
    tests with their pinned SHA, and the commit every arm starts from."""
    return {
        "issue": case.get("issue"),
        "hidden_tests": case.get("hidden_tests"),
        "base_sha": case.get("base_sha"),
    }


SHA = re.compile(r"^[0-9a-f]{40}$")


def _base_sha(raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not SHA.fullmatch(raw):
        raise BadRequestError("base_sha must be a full commit SHA (40 lowercase hex characters)")
    return raw


def add_case(
    bench: dict[str, Any], raw: Mapping[str, Any], catalog: Mapping[str, Any]
) -> dict[str, Any]:
    """The bench with case ``raw`` added -- or, for a case already there, its tags updated;
    a case already there graded any other way is refused."""
    case_id = _id(raw.get("id"), "case id")
    _same_repository(bench, catalog)
    issue = raw.get("issue")
    if type(issue) is not int or issue < 1:
        raise BadRequestError("issue must be the number of an issue in the benchmark repository")
    tags = raw.get("tags") or []
    if (
        not isinstance(tags, list)
        or len(tags) > MAX_CASE_TAGS
        or not all(isinstance(t, str) and ID.fullmatch(t) for t in tags)
    ):
        raise BadRequestError(
            f"tags must be at most {MAX_CASE_TAGS} ids (letters, digits, '_', '.', '-')"
        )
    base_sha = _base_sha(raw.get("base_sha"))
    cases = [dict(case) for case in bench["cases"]]
    existing = next((case for case in cases if case["id"] == case_id), None)
    if existing is not None:
        # The starting commit is part of the case: another one is another case.
        if base_sha is not None and base_sha != existing.get("base_sha"):
            raise ConflictError(
                "That case starts from another commit; add it under a new id",
                detail={"case": case_id, "grading": _grading(existing)},
            )
        # The tags group a case in the report; they never grade it, so they may change.
        wanted = {"issue": issue, "hidden_tests": raw.get("hidden_tests")}
        same_ref = (wanted["hidden_tests"] or {}).get("ref") == (
            existing.get("hidden_tests") or {}
        ).get("ref")
        if issue != existing["issue"] or not same_ref or not _same_hidden(existing, wanted):
            raise ConflictError(
                "That case was dispatched graded another way; add it under a new id",
                detail={"case": case_id, "grading": _grading(existing)},
            )
        existing["tags"] = list(dict.fromkeys(tags))
        return {**bench, "cases": cases}
    if len(cases) >= MAX_CASES:
        raise BadRequestError(f"One benchmark holds at most {MAX_CASES} cases")
    _check_cells(len(bench["arms"]), len(cases) + 1, bench["trials"])
    hidden = _hidden_tests(raw.get("hidden_tests"), catalog)
    cases.append(
        {
            "id": case_id,
            "issue": issue,
            "hidden_tests": hidden,
            "base_sha": base_sha,
            "tags": list(dict.fromkeys(tags)),
        }
    )
    return {**bench, "cases": cases}


def pin_base(bench: dict[str, Any], case_id: str, sha: str) -> dict[str, Any]:
    """The bench with an unpinned case pinned to start from ``sha``; unchanged once the
    case is frozen (:func:`freeze_cases`), as an arm may already have started it."""
    if case_id in (bench.get("frozen_cases") or []):
        return bench
    cases = [
        {**case, "base_sha": sha} if case["id"] == case_id and not case.get("base_sha") else case
        for case in bench["cases"]
    ]
    return {**bench, "cases": cases}


#: How often a save that lost a race is tried again on the bench as it is now.
SAVE_ATTEMPTS = 4


def freeze_cases(
    bench: dict[str, Any],
    store: BenchStore,
    check: Callable[[Mapping[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """The bench with every case frozen (``frozen_cases``), saved before the first dispatch
    attempt of any of them: from then on how a case starts cannot change, as an attempt
    whose answer was lost may have started an arm. The save is conditional on the version
    read, so a pin saved meanwhile is seen -- the bench is read again and dispatched as it
    now is -- and a pin read before it fails its own save (:func:`settle_validation`).
    ``check`` is called on every bench read before it is frozen, the one read again after a
    lost race included; it raises to stop the freeze (a plan that changed since it was
    cleared)."""
    for _ in range(SAVE_ATTEMPTS):
        if check is not None:
            check(bench)
        frozen = set(bench.get("frozen_cases") or [])
        ids = {case["id"] for case in bench["cases"]}
        if ids <= frozen:
            return bench
        try:
            return store.save(
                {**bench, "frozen_cases": sorted(frozen | ids)}, expected_version=bench["version"]
            )
        except ConflictError:
            bench = store.require(bench["run_id"])
    raise ConflictError(
        "The benchmark kept changing while it was being dispatched; try again",
        detail={"run_id": bench["run_id"]},
    )


def settle_validation(bench: dict[str, Any], case_id: str, store: BenchStore) -> dict[str, Any]:
    """Pin an unpinned case to the base its finished ``valid`` validation ran on, unless it
    is frozen, or (a bench from before freezing) some arm already started it."""
    case = next((c for c in bench["cases"] if c["id"] == case_id), None) or {}
    done = case.get("validation") or {}
    base = done.get("base")
    if (
        done.get("state") == "finished"
        and (done.get("result") or {}).get("status") == "valid"
        and isinstance(base, str)
        and SHA.fullmatch(base)
        and not case.get("base_sha")
        and case_id not in (bench.get("frozen_cases") or [])
        and not case_dispatched(bench, store, case_id)
    ):
        return pin_base(bench, case_id, base)
    return bench


def save_validation(
    store: BenchStore,
    run_id: str,
    case_id: str,
    answer: Mapping[str, Any],
    requested: Mapping[str, Any] | None = None,
    *,
    refreshing: str | None = None,
    prior: str | None = None,
) -> dict[str, Any]:
    """Keep Updraft's answer on the case (and pin it, :func:`settle_validation`), saved on
    the bench as it is now: a save that lost a race is redone on the bench read again, and
    the answer is checked against that bench first, so an old answer never wins.

    ``refreshing`` is the validation a refresh read: if the case has another one by now,
    the answer is dropped. For a new request, ``prior`` is the validation the case had
    when it was asked for: if the case has a third one by now, or has been pinned to
    another base than the one asked for, the answer is refused (409). Either way a
    finished validation never goes back to pending.
    """
    answer_id = answer.get("validationId")
    for _ in range(SAVE_ATTEMPTS):
        bench = store.require(run_id)
        case = next((c for c in bench["cases"] if c["id"] == case_id), None) or {}
        current = case.get("validation") or {}
        if refreshing is not None and current.get("id") != refreshing:
            return bench
        if refreshing is None:
            if current.get("id") not in (prior, answer_id):
                raise ConflictError(
                    "Another validation of this case was started meanwhile",
                    detail={"case": case_id, "validation": current.get("id")},
                )
            asked = (requested or {}).get("base")
            if case.get("base_sha") and asked != case["base_sha"]:
                raise ConflictError(
                    "This case was pinned to another base meanwhile; validate it again",
                    detail={"case": case_id, "base_sha": case["base_sha"]},
                )
        if (
            current.get("id") == answer_id
            and current.get("state") == "finished"
            and answer.get("state") != "finished"
        ):
            return bench
        changed = settle_validation(
            with_validation(bench, case_id, answer, requested), case_id, store
        )
        try:
            return store.save(changed, expected_version=bench["version"])
        except ConflictError:
            continue
    raise ConflictError(
        "The benchmark kept changing while the validation was saved; try again",
        detail={"run_id": run_id},
    )


def case_dispatched(bench: Mapping[str, Any], store: BenchStore, case_id: str) -> bool:
    """Whether Updraft took any cell of the case."""
    done = store.cells(bench["run_id"])
    return any(
        dispatched(done.get(cell_key(case["id"], arm, trial)) or {})
        for case, arm, trial in cells(bench)
        if case["id"] == case_id
    )


def _same_hidden(existing: Mapping[str, Any], wanted: Mapping[str, Any]) -> bool:
    before, after = existing.get("hidden_tests"), wanted.get("hidden_tests")
    if before is None or after is None:
        return before is None and after is None
    return (
        list(after.get("paths") or []) == before["paths"]
        and after.get("command") == before["command"]
        and after.get("expectedTotal") == before.get("expectedTotal")
    )


# --------------------------------------------------------------------------- #
# The cells, and what Updraft is sent for each
# --------------------------------------------------------------------------- #


def cells(bench: Mapping[str, Any]) -> list[tuple[dict[str, Any], str, int | None]]:
    """Every case x arm x trial; the trial is ``None`` in a bench of one trial."""
    trials: list[int | None] = (
        [None] if bench["trials"] == 1 else list(range(1, bench["trials"] + 1))
    )
    return [
        (case, arm, trial) for case in bench["cases"] for arm in bench["arms"] for trial in trials
    ]


def dispatch_body(
    bench: Mapping[str, Any], case: Mapping[str, Any], arm: str, trial: int | None
) -> dict[str, Any]:
    """The ``POST /api/benchmark/jobs`` body for one cell, as ``nimbus bench run`` sends it."""
    body: dict[str, Any] = {
        "repository": bench["repository"],
        "issue": case["issue"],
        "workflow": bench["workflow"],
        "agent": bench["arms"][arm],
        "actor": bench["actor"],
        "configVersion": bench["config_version"],
        "benchmark": {"runId": bench["run_id"], "caseId": case["id"], "arm": arm},
    }
    if trial is not None:
        body["benchmark"]["trial"] = trial
    if case.get("hidden_tests") is not None:
        body["hiddenTests"] = case["hidden_tests"]
    # Every arm and trial starts from this commit (software-factory-cli #239).
    if case.get("base_sha"):
        body["baseSha"] = case["base_sha"]
    if bench.get("judge"):
        body["judge"] = {"agent": bench["judge"]}
    return body


# --------------------------------------------------------------------------- #
# Updraft
# --------------------------------------------------------------------------- #


class UpdraftClient:
    """Updraft's benchmark routes: sent with this installation's API key, or -- with none,
    for one release -- SigV4-signed with this server's role. The key never leaves the
    headers of a request: it is not logged, and not in any error."""

    def __init__(
        self,
        base_url: str,
        region: str,
        *,
        api_key: str | None = None,
        credentials: Callable[[], Any] | None = None,
        http: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._base = contract.base_url(base_url)
        self._region = region
        # Checked before anything is built with it: an invalid value is never sent.
        self._api_key = contract.require_key(api_key, "this request") if api_key else None
        self._credentials = credentials or _role_credentials
        self._http = http or httpx.Client(timeout=30.0)
        self._sleep = sleep
        self.clock = clock

    @property
    def auth_mode(self) -> str:
        """``api_key``, or ``sigv4`` (the fallback)."""
        return "api_key" if self._api_key else "sigv4"

    def _check_auth(self, response: httpx.Response, path: str) -> None:
        """A keyed call's ``401`` or scope ``403`` is the key's problem, not a refusal of
        the request: raised as such (:func:`nimbus.agentjobs.updraft.auth_error`)."""
        if self._api_key and response.status_code in (401, 403):
            try:
                body = response.json()
            except ValueError:
                body = None
            error = contract.auth_error(response.status_code, path, body)
            if error is not None:
                raise error

    def _signed(self, method: str, url: str, payload: bytes | None) -> dict[str, str]:
        if self._api_key:
            return contract.headers(self._api_key, json_body=payload is not None)
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest

        headers = {"Content-Type": "application/json"} if payload is not None else {}
        request = AWSRequest(method=method, url=url, data=payload or b"", headers=headers)
        SigV4Auth(self._credentials(), "execute-api", self._region).add_auth(request)
        return dict(request.headers.items())

    def catalog(self) -> dict[str, Any]:
        url = f"{self._base}{contract.CATALOG_PATH}"
        try:
            response = self._http.get(url, headers=self._signed("GET", url, None))
        except httpx.HTTPError as exc:
            raise UpdraftError(f"Updraft could not be reached: {exc}") from exc
        self._check_auth(response, contract.CATALOG_PATH)
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code != 200 or not isinstance(body, dict):
            raise UpdraftError(
                "Updraft did not return its benchmark catalog",
                detail={
                    "status": response.status_code,
                    "disposition": (body or {}).get("disposition"),
                },
            )
        return body

    def _call(
        self, method: str, path: str, body: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """One signed call that must answer JSON: a 4xx is Updraft's refusal, anything else
        not 2xx (or no answer) is an upstream error."""
        url = f"{self._base}{path}"
        payload = json.dumps(body).encode() if body is not None else None
        try:
            response = self._http.request(
                method,
                url,
                content=payload,
                headers=self._signed(method, url, payload),
                timeout=DISPATCH_ATTEMPT_SECONDS,
            )
        except httpx.HTTPError as exc:
            raise UpdraftError(f"Updraft could not be reached: {exc}") from exc
        self._check_auth(response, path)
        try:
            answer = response.json()
        except ValueError:
            answer = {}
        answer = answer if isinstance(answer, dict) else {}
        if 400 <= response.status_code < 500:
            disposition = answer.get("disposition")
            raise UpdraftRefusedError(
                VALIDATION_REFUSALS.get(disposition, f"Updraft refused it ({disposition})"),
                detail={"status": response.status_code, "disposition": disposition},
            )
        if not 200 <= response.status_code < 300:
            raise UpdraftError(
                "Updraft did not answer",
                detail={"status": response.status_code, "disposition": answer.get("disposition")},
            )
        return answer

    def validate(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """Start (or find) the validation of a case: software-factory-cli #236."""
        return self._call("POST", contract.VALIDATIONS_PATH, body)

    def validation(self, validation_id: str) -> dict[str, Any]:
        return self._call("GET", contract.validation_path(validation_id))

    def dispatch(self, body: Mapping[str, Any], *, deadline: float | None = None) -> dict[str, Any]:
        """One cell; a throttle, a 5xx or no answer is retried, as ``nimbus bench run`` does,
        but never past ``deadline`` (on :attr:`clock`): an attempt is cut short there and
        no retry starts that would pass it. A keyed call's ``401``/``403`` stops the pass:
        no other cell would be taken either."""
        url = f"{self._base}{contract.JOBS_PATH}"
        payload = json.dumps(body).encode()
        result: dict[str, Any] = {}
        for attempt in range(len(DISPATCH_RETRY_SECONDS) + 1):
            timeout = DISPATCH_ATTEMPT_SECONDS
            if deadline is not None:
                timeout = min(timeout, max(deadline - self.clock(), 1.0))
            try:
                response = self._http.post(
                    url,
                    content=payload,
                    headers=self._signed("POST", url, payload),
                    timeout=timeout,
                )
            except httpx.HTTPError as exc:
                result = {"status": None, "disposition": "unreachable", "message": str(exc)}
            else:
                self._check_auth(response, contract.JOBS_PATH)
                try:
                    answer = response.json()
                except ValueError:
                    answer = {}
                answer = answer if isinstance(answer, dict) else {}
                result = {
                    "status": response.status_code,
                    "disposition": answer.get("disposition") or answer.get("message"),
                    "job_id": answer.get("jobId"),
                }
                if response.status_code != 429 and response.status_code < 500:
                    return result
            if attempt == len(DISPATCH_RETRY_SECONDS):
                break
            wait = DISPATCH_RETRY_SECONDS[attempt]
            if deadline is not None and self.clock() + wait + 1.0 > deadline:
                break
            self._sleep(wait)
        return result


def _role_credentials() -> Any:
    import botocore.session

    credentials = botocore.session.Session().get_credentials()
    if credentials is None:
        raise UpdraftUnavailableError("This server has no AWS credentials to sign Updraft calls")
    return credentials.get_frozen_credentials()


# What Updraft's validation refusals mean, for the person who pressed Validate.
VALIDATION_REFUSALS = {
    "commit_not_found": "The base or reference isn't a branch, tag or commit in the repository",
    "base_is_reference": "The base and the reference are the same commit",
    "hidden_tests_need_private_repo": "Hidden tests need a private benchmark repository",
    "benchmark_workflow_not_found": "The bench's workflow is no longer a benchmark workflow",
    "invalid_validation": "Updraft could not read that validation request",
    "validation_not_found": "Updraft has no such validation",
    "throttled": "Updraft is at capacity; try again in a minute",
    "validation_retries_exhausted": "Validation failed to run 10 times; check the job logs",
}

VALIDATION_ID = re.compile(r"^val_[A-Za-z0-9_-]{16}$")


def _case(bench: Mapping[str, Any], case_id: str) -> dict[str, Any]:
    case = next((c for c in bench["cases"] if c["id"] == case_id), None)
    if case is None:
        raise NotFoundError("That case is not in the benchmark", detail={"case": case_id})
    return case


def validation_body(
    bench: Mapping[str, Any], case_id: str, base: Any, reference: Any
) -> dict[str, Any]:
    """What Updraft validates a case with: its pinned hidden tests at two commits."""
    case = _case(bench, case_id)
    hidden = case.get("hidden_tests")
    if not hidden or not hidden.get("expectedTotal"):
        raise BadRequestError(
            "Only a case with hidden tests and an expected test count can be validated"
        )
    pinned = case.get("base_sha")
    if pinned:
        # A validation holds only for the commit the arms start from.
        if base not in (None, "", pinned):
            raise BadRequestError(
                f"This case starts from {pinned[:12]}; validate it at that commit",
                detail={"base_sha": pinned},
            )
        base = pinned
    for name, value in (("base", base), ("reference", reference)):
        if not isinstance(value, str) or not value.strip() or len(value) > 200:
            raise BadRequestError(f"{name} must be a branch, tag or commit")
    return {
        "repository": bench["repository"],
        "issue": case["issue"],
        "workflow": bench["workflow"],
        "actor": bench["actor"],
        "hiddenTests": hidden,
        "base": base.strip(),
        "reference": reference.strip(),
        # Pressing Validate is asking for a run: one that could not run before runs again.
        # A pending validation, or one with a real result, is answered as it is.
        "retry": True,
    }


def with_validation(
    bench: dict[str, Any],
    case_id: str,
    answer: Mapping[str, Any],
    requested: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The bench with Updraft's answer about a case's validation kept on the case: the commits
    it resolved once it says them, else the names asked for, and the hidden tests' commit it
    ran (a validation holds only for that suite and that base)."""
    validation_id = answer.get("validationId")
    if not isinstance(validation_id, str) or not VALIDATION_ID.fullmatch(validation_id):
        raise UpdraftError("Updraft did not name the validation", detail=dict(answer))
    kept: dict[str, Any] = {
        "id": validation_id,
        "state": "finished" if answer.get("state") == "finished" else "pending",
        "base": answer.get("base") or (requested or {}).get("base"),
        "reference": answer.get("reference") or (requested or {}).get("reference"),
        "checked_at": _now(),
    }
    earlier = next((c.get("validation") for c in bench["cases"] if c["id"] == case_id), None)
    hidden_sha = ((requested or {}).get("hiddenTests") or {}).get("sha") or (
        (earlier or {}).get("hidden_sha") if (earlier or {}).get("id") == validation_id else None
    )
    if hidden_sha:
        kept["hidden_sha"] = hidden_sha
    if kept["state"] == "finished" and isinstance(answer.get("result"), dict):
        kept["result"] = answer["result"]
    cases = [
        {**case, "validation": kept} if case["id"] == case_id else case for case in bench["cases"]
    ]
    return {**bench, "cases": cases}


def dispatched(result: Mapping[str, Any]) -> bool:
    status = result.get("status")
    return isinstance(status, int) and 200 <= status < 300


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #


class BenchStore:
    """Benches and their dispatched cells on the shared table."""

    def __init__(self, table: Any) -> None:
        self._table = table

    def get(self, run_id: str) -> dict[str, Any] | None:
        item = self._table.get_item(
            Key={"pk": bench_key(run_id), "sk": META_SK}, ConsistentRead=True
        ).get("Item")
        return ddb_items.parse_json(item.get("bench"), default=None) if item else None

    def require(self, run_id: str) -> dict[str, Any]:
        bench = self.get(run_id)
        if bench is None:
            raise NotFoundError("No benchmark with that run id", detail={"run_id": run_id})
        return bench

    def list(self) -> list[dict[str, Any]]:
        response = self._table.query(
            IndexName=ddb_items.GSI1_INDEX_NAME,
            KeyConditionExpression=Key(GSI1_PK).eq(BENCH_PARTITION),
            ScanIndexForward=False,
            Limit=MAX_LISTED,
        )
        return [
            bench
            for item in response.get("Items") or []
            if (bench := ddb_items.parse_json(item.get("bench"), default=None))
        ]

    def create(self, bench: dict[str, Any]) -> dict[str, Any]:
        """Store a new bench; a run id already taken is a conflict."""
        try:
            self._table.put_item(
                Item=self._item(bench), ConditionExpression=Attr("pk").not_exists()
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                raise ConflictError(
                    "A benchmark with that run id already exists",
                    detail={"run_id": bench["run_id"]},
                ) from exc
            raise
        return bench

    def save(self, bench: dict[str, Any], *, expected_version: int) -> dict[str, Any]:
        """Store a changed bench, unless someone else changed it since it was read."""
        updated = {**bench, "version": expected_version + 1, "updated_at": _now()}
        try:
            self._table.put_item(
                Item=self._item(updated), ConditionExpression=Attr("version").eq(expected_version)
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                raise ConflictError(
                    "The benchmark changed while you were editing it; reload and try again",
                    detail={"run_id": bench["run_id"]},
                ) from exc
            raise
        return updated

    def _item(self, bench: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "pk": bench_key(bench["run_id"]),
            "sk": META_SK,
            GSI1_PK: BENCH_PARTITION,
            GSI1_SK: bench["created_at"],
            "version": bench["version"],
            "bench": ddb_items.dump_json(dict(bench)),
        }

    def cells(self, run_id: str) -> dict[str, dict[str, Any]]:
        """Each dispatched cell's last result, by cell key."""
        found: dict[str, dict[str, Any]] = {}
        start: dict[str, Any] | None = None
        while True:
            kwargs: dict[str, Any] = {
                "KeyConditionExpression": Key("pk").eq(bench_key(run_id))
                & Key("sk").begins_with(CELL_PREFIX)
            }
            if start is not None:
                kwargs["ExclusiveStartKey"] = start
            response = self._table.query(**kwargs)
            for item in response.get("Items") or []:
                found[item["sk"]] = ddb_items.parse_json(item.get("result"), default={}) or {}
            start = response.get("LastEvaluatedKey")
            if not start:
                return found

    def put_cell(self, run_id: str, key: str, result: Mapping[str, Any]) -> None:
        self._table.put_item(
            Item={
                "pk": bench_key(run_id),
                "sk": key,
                "result": ddb_items.dump_json({**result, "at": _now()}),
            }
        )


# --------------------------------------------------------------------------- #
# Running
# --------------------------------------------------------------------------- #


def run_bench(
    bench: Mapping[str, Any],
    store: BenchStore,
    updraft: UpdraftClient,
    *,
    batch: int = DISPATCH_BATCH,
    pass_id: str | None = None,
    budget: float = DISPATCH_BUDGET_SECONDS,
    plan: str | None = None,
) -> dict[str, Any]:
    """Dispatch up to ``batch`` of the cells not yet dispatched; record how each went.

    A cell Updraft refused (a 4xx) is recorded and tried again later, as a resumed
    ``nimbus bench run`` does: the refusal may have been fixed meanwhile (the issue
    labeled, the agent enabled). Within one *pass* (``pass_id``, the app's one press of
    Run) a cell is tried once: cells already tried in it are skipped, so a batch of
    refusals never keeps the loop from reaching the cells after them. Cells never sent come
    before refused ones. No cell starts after ``budget`` seconds; those left count in
    ``remaining``. Returns what this call sent, what it could not, and how many cells are
    still to try in this pass.
    """
    if not bench["arms"] or not bench["cases"]:
        raise BadRequestError("Add at least one arm and one case before running")
    deadline = updraft.clock() + budget
    done = store.cells(bench["run_id"])
    unsent: list[tuple[dict[str, Any], str, int | None]] = []
    refused: list[tuple[dict[str, Any], str, int | None]] = []
    for cell in cells(bench):
        result = done.get(cell_key(cell[0]["id"], cell[1], cell[2]))
        if result is None:
            unsent.append(cell)
        elif not dispatched(result) and (pass_id is None or result.get("pass") != pass_id):
            refused.append(cell)
    todo = unsent + refused

    def one(cell: tuple[dict[str, Any], str, int | None]) -> dict[str, Any] | None:
        if updraft.clock() >= deadline:
            return None
        case, arm, trial = cell
        result = updraft.dispatch(dispatch_body(bench, case, arm, trial), deadline=deadline)
        recorded = {**result, "pass": pass_id} if pass_id else dict(result)
        if plan is not None:
            # The plan the pass was cleared for: a later batch goes on only under it.
            recorded["plan"] = plan
        store.put_cell(bench["run_id"], cell_key(case["id"], arm, trial), recorded)
        return {"case_id": case["id"], "arm": arm, "trial": trial, **result}

    with ThreadPoolExecutor(max_workers=DISPATCH_CONCURRENCY) as pool:
        results = [r for r in pool.map(one, todo[:batch]) if r is not None]
    return {
        "run_id": bench["run_id"],
        "sent": [r for r in results if dispatched(r)],
        "refused": [r for r in results if not dispatched(r)],
        "remaining": len(todo) - len(results),
        "total": len(cells(bench)),
    }


def progress(bench: Mapping[str, Any], store: BenchStore) -> dict[str, int]:
    """How many of the bench's cells have been dispatched, refused, or not sent yet."""
    done = store.cells(bench["run_id"])
    counts = {"dispatched": 0, "refused": 0, "unsent": 0}
    for case, arm, trial in cells(bench):
        result = done.get(cell_key(case["id"], arm, trial))
        key = "unsent" if result is None else "dispatched" if dispatched(result) else "refused"
        counts[key] += 1
    return counts


# --------------------------------------------------------------------------- #
# The report's tag table
# --------------------------------------------------------------------------- #


def tag_summary(report: Mapping[str, Any], case_tags: Mapping[str, list[str]]) -> dict[str, Any]:
    """Each tag's success and hidden-test rate per arm, counted from the report's case
    results as the report counts an arm: decided trials for success, and the hidden-test
    result the report counted (``hidden_test_passed``) for hidden tests."""
    arms = list(report.get("arms") or [])
    tags: dict[str, dict[str, Any]] = {}
    for case in report.get("cases") or []:
        for tag in case_tags.get(case.get("case_id")) or []:
            entry = tags.setdefault(
                tag, {"cases": 0, "counts": {arm: [0, 0, 0, 0] for arm in arms}}
            )
            entry["cases"] += 1
            for arm in arms:
                result = (case.get("results") or {}).get(arm) or {}
                listed = result.get("trials")
                counts = entry["counts"][arm]
                for trial in listed if isinstance(listed, list) and listed else [result]:
                    if trial.get("outcome") in ("success", "failure"):
                        counts[0] += trial["outcome"] == "success"
                        counts[1] += 1
                    passed = trial.get("hidden_test_passed")
                    if passed is None and "hidden_test_passed" not in trial:
                        # A report from before results carried it.
                        passed = HIDDEN_TEST_PASSES.get(
                            (trial.get("hidden_tests") or {}).get("status")
                        )
                    if passed is not None:
                        counts[2] += bool(passed)
                        counts[3] += 1
    return {
        tag: {
            "cases": entry["cases"],
            "arms": {
                arm: {
                    "success_rate": _rate(counts[0], counts[1]),
                    "hidden_test_pass_rate": _rate(counts[2], counts[3]),
                }
                for arm, counts in entry["counts"].items()
            },
        }
        for tag, entry in sorted(tags.items())
    }


def _rate(successes: int, trials: int) -> dict[str, Any] | None:
    """A rate in the report's own shape, or ``None`` with nothing to count."""
    interval = wilson(successes, trials)
    if interval is None:
        return None
    return {
        "rate": successes / trials,
        "interval": list(interval),
        "successes": successes,
        "trials": trials,
    }
