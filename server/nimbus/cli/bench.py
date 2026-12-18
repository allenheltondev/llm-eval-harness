"""``nimbus bench``: a paired Updraft benchmark, end to end.

``bench run`` dispatches every case x arm (x trial, when the suite repeats
them) of a suite file to Updraft's ``POST /api/benchmark/jobs`` (with this
installation's API key, ``NIMBUS_UPDRAFT_API_KEY`` or the suite's ``updraft.api_key``;
with neither, for one release, SigV4-signed for ``execute-api``), waits for the jobs
to finish by polling the harness's paired report
(``GET /agent-jobs/benchmarks/{run_id}``), and prints it. ``bench report`` and
``bench runs`` read the same routes later.

Dispatch is idempotent on Updraft's side -- the job id is derived from the
run id, case and arm, and a repeat answers ``disposition: duplicate`` -- so
``--run-id`` resumes a run safely. A cell Updraft refuses (``409
benchmark_identity_conflict``, any other 4xx) is reported and the rest go on.

The report is read through the same client as every other targeted command:
the signed-in stack, or with ``--local`` (or no login) this machine's own API,
served in-process.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import secrets
import subprocess
import tempfile
import time
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from importlib import resources
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import urlencode

import httpx
import yaml

from nimbus.agentjobs import updraft as contract
from nimbus.cli import remote, render
from nimbus.config import Settings, user_data_dir
from nimbus.errors import AppError

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2

#: Updraft's benchmark identity pattern (run id, case id, arm): benchmarks/config.ts.
ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
#: What Updraft's dispatch accepts for these fields: benchmarks/dispatch.ts.
_REPOSITORY = re.compile(r"^[\w.-]{1,100}/[\w.-]{1,100}$")
_AGENT = re.compile(r"^[\w.-]{1,64}$")
_ACTOR = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}$")

_TOP_KEYS = {
    "updraft",
    "repository",
    "workflow",
    "actor",
    "config_version",
    "arms",
    "cases",
    "timeout_minutes",
    "trials",
    "judge",
}
_REQUIRED = ("updraft", "repository", "workflow", "actor", "arms", "cases")
_UPDRAFT_KEYS = {"url", "region", "api_key"}
_ARM_KEYS = {"agent"}
_JUDGE_KEYS = {"agent"}
_CASE_KEYS = {"id", "issue", "hidden_tests", "tags", "base", "reference"}
#: ``base`` and ``reference``: a branch, tag, full ref or commit SHA, read only by
#: ``bench validate`` (never sent to Updraft).
_COMMITTISH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]{0,239}")
_HIDDEN_KEYS = {"ref", "paths", "command"}
#: ``sha`` is optional in the file (resolved from ``ref`` when absent), required by Updraft.
_HIDDEN_OPTIONAL = {"sha", "expectedTotal"}
_HIDDEN_SHA = re.compile(r"[0-9a-f]{40}")
#: Updraft's hidden-test rules (cloud/server/src/benchmarks/hidden-tests.ts, #225).
_HIDDEN_REF = re.compile(r"refs/[A-Za-z0-9._/-]{1,240}")
_VISIBLE_REF = re.compile(r"refs/(heads|tags|pull)/")
_HIDDEN_SEGMENT = re.compile(r"[A-Za-z0-9_@+=,.-]+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
MAX_HIDDEN_PATHS = 50
#: The most arms and cases one paired report covers (``GET /agent-jobs/benchmarks/{run_id}``
#: answers ``400 benchmark_too_large`` past them), so a suite past them is refused
#: before any paid job is dispatched rather than producing a run nobody can report.
MAX_ARMS = 16
MAX_CASES = 500
#: The most times a suite repeats each case x arm, and the most case x arm x trial
#: cells one run holds (the report's own cap: what one trial of the largest grid is).
MAX_TRIALS = 10
MAX_CELLS = MAX_ARMS * MAX_CASES
#: The most tags one case carries.
MAX_CASE_TAGS = 16
MAX_HIDDEN_PATH_LENGTH = 256
MAX_HIDDEN_COMMAND_LENGTH = 1000

DEFAULT_TIMEOUT_MINUTES = 180
#: How many dispatch requests are in flight at once.
DISPATCH_CONCURRENCY = 4
#: A throttled (429), failed (5xx) or unreachable dispatch is retried this many
#: times -- safe, because dispatch is idempotent -- after these pauses.
DISPATCH_RETRY_SECONDS = (2.0, 5.0)
#: The report is polled at this interval, growing by half each time up to the cap.
POLL_INITIAL_SECONDS = 15.0
POLL_MAX_SECONDS = 120.0
LS_REMOTE_TIMEOUT_SECONDS = 60
#: The longest window the report routes read.
MAX_WINDOW_DAYS = 366

STARTER_BENCH = "bench-starter.yaml"


class BenchSuiteError(Exception):
    """A suite file that cannot be run, with every problem found in it."""


@dataclass
class Suite:
    #: Updraft's base URL (``https://updraft.<domain>``), or -- as files written before
    #: API keys name it -- the full jobs route; :func:`updraft_url` reads either.
    url: str
    #: The AWS region to sign in, for the SigV4 fallback only (no API key); else empty.
    region: str
    repository: str
    workflow: str
    actor: str
    arms: dict[str, str]
    cases: list[dict[str, Any]]
    config_version: int | None = None
    timeout_minutes: float = DEFAULT_TIMEOUT_MINUTES
    #: How many times every case x arm is dispatched.
    trials: int = 1
    #: The Updraft agent that reviews every arm's final head, or ``None``: no judge.
    judge: str | None = None
    #: This installation's Updraft API key: ``NIMBUS_UPDRAFT_API_KEY``, else the file's
    #: ``updraft.api_key``. Never printed (not in ``repr`` either).
    api_key: str | None = field(default=None, repr=False)


@dataclass
class Cell:
    """One case x arm (x trial), and what Updraft said to dispatching it."""

    case_id: str
    arm: str
    #: ``None`` in a suite that runs each case x arm once: the body then names no trial.
    trial: int | None = None
    status: int | None = None
    disposition: str | None = None
    job_id: str | None = None
    message: str | None = None

    @property
    def dispatched(self) -> bool:
        return self.status is not None and 200 <= self.status < 300

    def as_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "arm": self.arm,
            **({} if self.trial is None else {"trial": self.trial}),
            "status": self.status,
            "disposition": self.disposition,
            "job_id": self.job_id,
            "message": self.message,
        }


# --------------------------------------------------------------------------- #
# The suite file
# --------------------------------------------------------------------------- #


def _positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _unknown(keys: Any, allowed: set[str], where: str, problems: list[str]) -> None:
    for key in sorted(set(keys) - allowed, key=str):
        problems.append(f"{where}unknown key {key!r} (expected: {', '.join(sorted(allowed))})")


def hidden_ref_ok(ref: Any) -> bool:
    """A full ref outside heads/tags/pull, valid for git (Updraft's ``refOk``)."""
    if not isinstance(ref, str) or not _HIDDEN_REF.fullmatch(ref) or _VISIBLE_REF.match(ref):
        return False
    parts = ref.split("/")
    return ".." not in ref and all(
        part and not part.startswith(".") and not part.endswith(".lock") for part in parts
    )


def hidden_path_ok(path: Any) -> bool:
    """A repository-relative path (Updraft's ``hiddenTestsPathOk``)."""
    if not isinstance(path, str) or not 1 <= len(path) <= MAX_HIDDEN_PATH_LENGTH:
        return False
    parts = (path[:-1] if path.endswith("/") else path).split("/")
    return all(
        _HIDDEN_SEGMENT.fullmatch(part)
        and part not in (".", "..")
        and part.lower() != ".git"
        and not part.startswith("-")
        for part in parts
    )


def _hidden_tests(raw: Any, where: str, problems: list[str]) -> dict[str, Any] | None:
    """The rules Updraft applies to ``hiddenTests`` (benchmarks/hidden-tests.ts), so a suite
    it would refuse part of is refused here, before any paid job starts."""
    if not isinstance(raw, dict):
        problems.append(f"{where}: expected a mapping of ref, paths, command")
        return None
    _unknown(raw, _HIDDEN_KEYS | _HIDDEN_OPTIONAL, f"{where}: ", problems)
    if "expectedTotal" in raw:
        expected = raw["expectedTotal"]
        if type(expected) is not int or not 1 <= expected <= 10_000_000:
            problems.append(f"{where}.expectedTotal: expected an integer from 1 to 10000000")
    if "sha" in raw and not (isinstance(raw["sha"], str) and _HIDDEN_SHA.fullmatch(raw["sha"])):
        problems.append(f"{where}.sha: expected a full commit SHA (40 lowercase hex characters)")
    for key in sorted(_HIDDEN_KEYS - set(raw)):
        problems.append(f"{where}: missing {key!r}")
    if "ref" in raw and not hidden_ref_ok(raw["ref"]):
        problems.append(
            f"{where}.ref: expected a full ref such as refs/updraft/hidden/<case>, "
            "not under refs/heads, refs/tags or refs/pull, with no '..', empty, "
            "dot-led or .lock components"
        )
    command = raw.get("command")
    if "command" in raw and not (
        isinstance(command, str)
        and command.strip()
        and len(command) <= MAX_HIDDEN_COMMAND_LENGTH
        and not _CONTROL.search(command)
    ):
        problems.append(
            f"{where}.command: expected one line of at most {MAX_HIDDEN_COMMAND_LENGTH} "
            "characters, with no control characters"
        )
    paths = raw.get("paths")
    if "paths" in raw:
        if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_HIDDEN_PATHS:
            problems.append(f"{where}.paths: expected a list of 1-{MAX_HIDDEN_PATHS} paths")
        else:
            for path in paths:
                if not hidden_path_ok(path):
                    problems.append(
                        f"{where}.paths: {path!r} must be relative (1-{MAX_HIDDEN_PATH_LENGTH} "
                        "characters; letters, digits, _@+=,.- in each component; no '.', "
                        "'..', '.git', leading '-' or wildcards)"
                    )
    return dict(raw)


def parse_suite(spec: Any) -> Suite:
    """Validate a parsed suite file, collecting every problem before giving up."""
    if not isinstance(spec, dict):
        raise BenchSuiteError("expected a mapping at the top level")
    problems: list[str] = []
    _unknown(spec, _TOP_KEYS, "", problems)
    for key in _REQUIRED:
        if key not in spec:
            problems.append(f"missing {key!r}")

    updraft = spec.get("updraft")
    url = region = ""
    api_key = None
    if "updraft" in spec:
        if not isinstance(updraft, dict):
            problems.append("updraft: expected a mapping of url (and api_key or region)")
        else:
            _unknown(updraft, _UPDRAFT_KEYS, "updraft: ", problems)
            url, region = updraft.get("url"), updraft.get("region", "")
            api_key = updraft.get("api_key")
            try:
                if not isinstance(url, str):
                    raise ValueError("expected Updraft's https:// URL")
                contract.checked_base_url(url)
            except ValueError as exc:
                problems.append(f"updraft.url: {exc}, e.g. https://updraft.example.com")
            if region != "" and not (isinstance(region, str) and region.strip()):
                problems.append("updraft.region: expected an AWS region, e.g. us-east-1")
            # Never echoed: it is a secret, whatever is wrong with it.
            if api_key is not None and not contract.key_ok(api_key):
                problems.append("updraft.api_key: expected one Updraft API key (no spaces)")

    repository, workflow, actor = spec.get("repository"), spec.get("workflow"), spec.get("actor")
    if "repository" in spec and not (isinstance(repository, str) and _REPOSITORY.match(repository)):
        problems.append("repository: expected owner/name")
    if "workflow" in spec and not (isinstance(workflow, str) and 1 <= len(workflow) <= 160):
        problems.append("workflow: expected a published workflow id")
    if "actor" in spec and not (isinstance(actor, str) and _ACTOR.match(actor)):
        problems.append("actor: expected a GitHub login")
    config_version = spec.get("config_version")
    if config_version is not None and not _positive_int(config_version):
        problems.append("config_version: expected a positive integer")
    timeout = spec.get("timeout_minutes", DEFAULT_TIMEOUT_MINUTES)
    if isinstance(timeout, bool) or not isinstance(timeout, int | float) or timeout <= 0:
        problems.append("timeout_minutes: expected a positive number")
    trials = spec.get("trials", 1)
    if not _positive_int(trials) or trials > MAX_TRIALS:
        problems.append(f"trials: expected an integer from 1 to {MAX_TRIALS}")
        trials = 1

    arms: dict[str, str] = {}
    raw_arms = spec.get("arms")
    if "arms" in spec:
        if not isinstance(raw_arms, dict) or not raw_arms:
            problems.append("arms: expected a mapping of arm name to { agent: ... }")
        else:
            for name, arm in raw_arms.items():
                where = f"arms.{name}"
                if not (isinstance(name, str) and ID.match(name)):
                    problems.append(f"{where}: an arm name is 1-64 letters, digits, '_', '.', '-'")
                if not isinstance(arm, dict):
                    problems.append(f"{where}: expected {{ agent: ... }}")
                    continue
                _unknown(arm, _ARM_KEYS, f"{where}: ", problems)
                agent = arm.get("agent")
                if not (isinstance(agent, str) and _AGENT.match(agent)):
                    problems.append(f"{where}.agent: expected an Updraft agent id")
                else:
                    arms[str(name)] = agent

    judge = None
    if spec.get("judge") is not None:
        raw_judge = spec["judge"]
        if not isinstance(raw_judge, dict):
            problems.append("judge: expected { agent: ... }")
        else:
            _unknown(raw_judge, _JUDGE_KEYS, "judge: ", problems)
            judge = raw_judge.get("agent")
            if not (isinstance(judge, str) and _AGENT.match(judge)):
                problems.append("judge.agent: expected an Updraft agent id")
                judge = None
            # Updraft refuses a job judged by its own agent; so no arm is dispatched
            # from a file one arm of would be refused.
            for name in [name for name, agent in arms.items() if agent == judge]:
                problems.append(
                    f"judge.agent: {judge!r} is the agent of arm {name!r}; "
                    "a judge must not grade its own work"
                )

    cases: list[dict[str, Any]] = []
    raw_cases = spec.get("cases")
    if "cases" in spec:
        if not isinstance(raw_cases, list) or not raw_cases:
            problems.append("cases: expected a list of { id, issue }")
        else:
            seen: set[str] = set()
            for index, case in enumerate(raw_cases):
                where = f"cases[{index}]"
                if not isinstance(case, dict):
                    problems.append(f"{where}: expected {{ id, issue }}")
                    continue
                _unknown(case, _CASE_KEYS, f"{where}: ", problems)
                case_id = case.get("id")
                if not (isinstance(case_id, str) and ID.match(case_id)):
                    problems.append(f"{where}.id: a case id is 1-64 letters, digits, '_', '.', '-'")
                elif case_id in seen:
                    problems.append(f"{where}.id: duplicate case id {case_id!r}")
                else:
                    seen.add(case_id)
                if not _positive_int(case.get("issue")):
                    problems.append(f"{where}.issue: expected an issue number")
                entry = {"id": case_id, "issue": case.get("issue")}
                if "hidden_tests" in case:
                    entry["hidden_tests"] = _hidden_tests(
                        case["hidden_tests"], f"{where}.hidden_tests", problems
                    )
                if "tags" in case:
                    tags = case["tags"]
                    if (
                        not isinstance(tags, list)
                        or len(tags) > MAX_CASE_TAGS
                        or len(set(map(str, tags))) != len(tags)
                        or not all(isinstance(tag, str) and ID.match(tag) for tag in tags)
                    ):
                        problems.append(
                            f"{where}.tags: expected a list of at most {MAX_CASE_TAGS} distinct "
                            "tags, each 1-64 letters, digits, '_', '.', '-'"
                        )
                    else:
                        entry["tags"] = list(tags)
                for key in ("base", "reference"):
                    if key not in case:
                        continue
                    value = case[key]
                    # Any case starts from a base; only hidden tests have a reference.
                    if key == "reference" and "hidden_tests" not in case:
                        problems.append(f"{where}.{key}: only a case with hidden_tests has one")
                    elif not (
                        isinstance(value, str)
                        and _COMMITTISH.fullmatch(value)
                        and ".." not in value
                    ):
                        problems.append(
                            f"{where}.{key}: expected a branch, tag, full ref or commit SHA"
                        )
                    else:
                        entry[key] = value
                cases.append(entry)

    if len(arms) > MAX_ARMS:
        problems.append(f"arms: at most {MAX_ARMS} (one report covers no more), got {len(arms)}")
    if len(cases) > MAX_CASES:
        problems.append(f"cases: at most {MAX_CASES} (one report covers no more), got {len(cases)}")

    if len(arms) * len(cases) * trials > MAX_CELLS:
        problems.append(
            f"trials: {len(cases)} case(s) x {len(arms)} arm(s) x {trials} trial(s) is "
            f"{len(arms) * len(cases) * trials} jobs; one run holds at most {MAX_CELLS}"
        )

    if problems:
        raise BenchSuiteError("; ".join(problems))
    return Suite(
        url=url,
        region=region,
        repository=repository,
        workflow=workflow,
        actor=actor,
        arms=arms,
        cases=cases,
        config_version=config_version,
        timeout_minutes=float(timeout),
        trials=trials,
        judge=judge,
        api_key=api_key,
    )


def load_suite(path: Path) -> Suite:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BenchSuiteError(exc.strerror or str(exc)) from None
    try:
        spec = yaml.safe_load(text)
    except yaml.YAMLError:
        raise BenchSuiteError("not valid YAML or JSON") from None
    return parse_suite(spec)


def new_run_id() -> str:
    """``bench-20261217T153000Z-1a2b3c``: sortable, and inside Updraft's id pattern."""
    return f"bench-{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"


# --------------------------------------------------------------------------- #
# Dispatch
# --------------------------------------------------------------------------- #


def dispatch_body(
    suite: Suite, run_id: str, case: dict[str, Any], arm: str, trial: int | None = None
) -> dict[str, Any]:
    """The ``POST /api/benchmark/jobs`` body for one case x arm.

    ``trial`` is named only in a suite that repeats its cases (software-factory-cli
    #227): it is part of the job's identity there, and without it the body -- and so
    the job id -- is what a suite of one trial always sent.
    """
    body: dict[str, Any] = {
        "repository": suite.repository,
        "issue": case["issue"],
        "workflow": suite.workflow,
        "agent": suite.arms[arm],
        "actor": suite.actor,
    }
    if suite.config_version is not None:
        body["configVersion"] = suite.config_version
    body["benchmark"] = {"runId": run_id, "caseId": case["id"], "arm": arm}
    if trial is not None:
        body["benchmark"]["trial"] = trial
    if case.get("hidden_tests") is not None:
        body["hiddenTests"] = case["hidden_tests"]
    # Every arm and trial of the case starts from this commit (software-factory-cli #239).
    if case.get("base_sha"):
        body["baseSha"] = case["base_sha"]
    # One independent review of the arm's final head (software-factory-cli #228).
    if suite.judge is not None:
        body["judge"] = {"agent": suite.judge}
    return body


def updraft_url(suite: Suite, path: str) -> str:
    """``path`` (one of :mod:`nimbus.agentjobs.updraft`'s routes) on the suite's Updraft."""
    return contract.base_url(suite.url) + path


def updraft_headers(
    suite: Suite, method: str, url: str, payload: bytes | None, credentials: Any = None
) -> dict[str, str]:
    """The headers of one call to Updraft: the API key, or -- with none, for one release --
    SigV4 (``credentials``, or the standard chain's)."""
    if suite.api_key:
        return contract.headers(suite.api_key, json_body=payload is not None)
    if not suite.region:
        raise AppError(
            "no Updraft API key: set NIMBUS_UPDRAFT_API_KEY (or the suite's updraft.api_key); "
            "updraft.region signs with AWS credentials instead, until that fallback is removed"
        )
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest

    headers = {"Content-Type": "application/json"} if payload is not None else {}
    request = AWSRequest(method=method, url=url, data=payload or b"", headers=headers)
    SigV4Auth(credentials or aws_credentials(), "execute-api", suite.region).add_auth(request)
    return dict(request.headers.items())


def aws_credentials() -> Any:
    """The standard AWS credential chain, frozen; tests replace this."""
    import botocore.session

    credentials = botocore.session.Session().get_credentials()
    if credentials is None:
        raise AppError(
            "no AWS credentials: Updraft's benchmark route is IAM-authenticated "
            "(set AWS_PROFILE, or run `aws sso login`)"
        )
    return credentials.get_frozen_credentials()


def signed_headers(url: str, region: str, payload: bytes, credentials: Any) -> dict[str, str]:
    """SigV4 headers (service ``execute-api``) for a JSON ``POST`` of ``payload``."""
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest

    request = AWSRequest(
        method="POST", url=url, data=payload, headers={"Content-Type": "application/json"}
    )
    SigV4Auth(credentials, "execute-api", region).add_auth(request)
    return dict(request.headers.items())


async def _dispatch_one(
    http: httpx.AsyncClient, suite: Suite, credentials: Any, cell: Cell, body: dict[str, Any]
) -> None:
    payload = json.dumps(body).encode()
    url = updraft_url(suite, contract.JOBS_PATH)
    for attempt in range(len(DISPATCH_RETRY_SECONDS) + 1):
        headers = updraft_headers(suite, "POST", url, payload, credentials)
        try:
            response = await http.post(url, content=payload, headers=headers)
        except httpx.HTTPError as exc:
            cell.status, cell.disposition, cell.message = None, "unreachable", str(exc)
        else:
            try:
                answer = response.json()
            except ValueError:
                answer = {}
            answer = answer if isinstance(answer, dict) else {}
            cell.status = response.status_code
            cell.disposition = answer.get("disposition") or answer.get("message")
            cell.job_id = answer.get("jobId")
            cell.message = answer.get("message") or answer.get("reason")
            problem = contract.auth_error(response.status_code, contract.JOBS_PATH, answer)
            if suite.api_key and problem is not None:
                # The key's problem, said as such: not the request's.
                cell.disposition, cell.message = problem.code, problem.message
            if response.status_code != 429 and response.status_code < 500:
                return
        if attempt < len(DISPATCH_RETRY_SECONDS):
            await asyncio.sleep(DISPATCH_RETRY_SECONDS[attempt])


def _cell_line(cell: Cell) -> str:
    where = f"{cell.case_id} x {cell.arm}" + ("" if cell.trial is None else f" #{cell.trial}")
    if cell.dispatched:
        return f"| {where}: {cell.disposition or 'dispatched'} {cell.job_id or ''}".rstrip()
    status = "" if cell.status is None else f"{cell.status} "
    detail = f" ({cell.message})" if cell.message and cell.message != cell.disposition else ""
    return f"| {where}: FAILED {status}{cell.disposition or 'error'}{detail}"


async def dispatch(suite: Suite, run_id: str, err: TextIO) -> list[Cell]:
    """Dispatch every case x arm x trial, a few at a time; a refused cell does not stop
    the rest."""
    credentials = None if suite.api_key else aws_credentials()
    gate = asyncio.Semaphore(DISPATCH_CONCURRENCY)
    cells: list[Cell] = []

    async def one(
        http: httpx.AsyncClient, case: dict[str, Any], arm: str, trial: int | None
    ) -> None:
        cell = Cell(case["id"], arm, trial)
        cells.append(cell)
        async with gate:
            await _dispatch_one(
                http, suite, credentials, cell, dispatch_body(suite, run_id, case, arm, trial)
            )
        _write(err, _cell_line(cell) + "\n")

    async with remote.http_client() as http:
        await asyncio.gather(*(one(http, case, arm, trial) for case, arm, trial in _grid(suite)))
    order = {(case["id"], arm, trial): i for i, (case, arm, trial) in enumerate(_grid(suite))}
    cells.sort(key=lambda cell: order[(cell.case_id, cell.arm, cell.trial)])
    return cells


def _grid(suite: Suite) -> list[tuple[dict[str, Any], str, int | None]]:
    """Every case x arm x trial; the trial is ``None`` in a suite of one."""
    trials: list[int | None] = [None] if suite.trials == 1 else list(range(1, suite.trials + 1))
    return [(case, arm, trial) for case in suite.cases for arm in suite.arms for trial in trials]


# --------------------------------------------------------------------------- #
# The report
# --------------------------------------------------------------------------- #


def _local_app() -> Any:
    """This machine's API, served in-process (tests replace this)."""
    from nimbus.main import create_app

    return create_app()


@contextlib.asynccontextmanager
async def report_api(args: argparse.Namespace, err: TextIO) -> AsyncIterator[remote.RemoteApi]:
    """The signed-in stack's API, or this machine's, behind the same client."""
    target: remote.Login | None = getattr(args, "target", None)
    if target is not None:
        who = f" as {target.email}" if target.email else ""
        _write(err, f"| on {target.url}{who}\n")
        async with remote.http_client() as http:
            yield remote.RemoteApi(http, target)
        return
    transport = httpx.ASGITransport(app=_local_app())
    async with httpx.AsyncClient(transport=transport) as http:
        yield remote.RemoteApi(http, remote.Login(url="http://localhost"))


async def fetch_report(
    api: remote.RemoteApi,
    run_id: str,
    *,
    stack: str | None = None,
    since: str | None = None,
    arms: list[str] | None = None,
    cases: list[str] | None = None,
    trials: int | None = None,
) -> dict[str, Any]:
    """``GET /agent-jobs/benchmarks/{run_id}``.

    ``arm`` and ``case`` repeat once per dispatched arm and case: they are what
    makes a cell with no finished job yet show as ``pending`` rather than not
    at all; ``trials`` (sent only for a run that repeats its cases) does the same
    for each trial. ``since`` bounds the window the server reads (default: 30 days).
    """
    query = [("since", since), ("stack", stack)]
    query += [("trials", str(trials))] if trials and trials > 1 else []
    query += [("arm", arm) for arm in arms or []]
    query += [("case", case) for case in cases or []]
    given = urlencode([(key, value) for key, value in query if value is not None])
    path = f"/agent-jobs/benchmarks/{run_id}"
    return await api.get(f"{path}?{given}" if given else path)


#: Jobs finish after they are dispatched; this much slack covers clock skew.
SINCE_SLACK = timedelta(minutes=10)
_RUN_ID_TIME = re.compile(r"^bench-(\d{8}T\d{6}Z)-")


def run_since(run_id: str, now: datetime) -> str | None:
    """The report window's start for a run: when it was first dispatched.

    A generated run id carries its creation time, so a resumed run still reads
    the jobs its first dispatch started. Any other id leaves the server's
    default window (the last 30 days).
    """
    match = _RUN_ID_TIME.match(run_id)
    if match:
        started = datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        if timedelta(0) <= now - started <= timedelta(days=MAX_WINDOW_DAYS):
            return (started - SINCE_SLACK).isoformat()
        return None
    return None


# --------------------------------------------------------------------------- #
# The dispatch manifest
# --------------------------------------------------------------------------- #

#: Under the user data directory, beside the history: one file per run id.
MANIFEST_DIR_NAME = "benchmarks"


def manifest_path(run_id: str) -> Path:
    return user_data_dir() / MANIFEST_DIR_NAME / f"{run_id}.json"


def load_manifest(run_id: str) -> dict[str, Any] | None:
    """What ``bench run`` dispatched for this run id, or ``None`` (not from here, or unreadable)."""
    try:
        data = json.loads(manifest_path(run_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("arms"), list):
        return None
    if not isinstance(data.get("cases"), list):
        return None
    return data


def ls_remote(repository: str, ref: str) -> str | None:
    """The commit ``ref`` names in the GitHub repository, by ``git ls-remote`` with the
    user's own git credentials (the benchmark repository is private); ``None`` when it
    names none. Tests replace this."""
    try:
        listed = subprocess.run(
            ["git", "ls-remote", "--", f"https://github.com/{repository}", ref],
            capture_output=True,
            text=True,
            timeout=LS_REMOTE_TIMEOUT_SECONDS,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            check=False,
        )
    except FileNotFoundError:
        raise AppError("hidden tests need `git` to resolve their ref to a commit") from None
    except subprocess.TimeoutExpired:
        return None
    if listed.returncode != 0:
        return None
    for line in listed.stdout.splitlines():
        sha, _, name = line.partition("\t")
        if name == ref and _HIDDEN_SHA.fullmatch(sha):
            return sha
    return None


def case_spec(case: Mapping[str, Any]) -> dict[str, Any]:
    """What grades a case, as a resumed run must repeat it: its issue and its hidden
    tests' ref, paths, command and expected count (or their absence). The SHA is pinned separately
    (:func:`pin_hidden_tests`), as a suite may leave it to be resolved."""
    hidden = case.get("hidden_tests")
    return {
        "issue": case.get("issue"),
        "hidden_tests": None
        if hidden is None
        else {
            "ref": hidden["ref"],
            "paths": list(hidden["paths"]),
            "command": hidden["command"],
            **({"expectedTotal": hidden["expectedTotal"]} if "expectedTotal" in hidden else {}),
        },
    }


def check_run_identity(suite: Suite, run_id: str) -> None:
    """Refuse a resumed run that grades differently from what the run already dispatched.

    A new arm on a resumed run is paired with the arms already dispatched, so it must
    get the same repository, workflow and config version and, case by case, the same
    issue and hidden tests (or the same absence of them); an arm already dispatched
    keeps its agent, or two agents' jobs would be reported as one arm. The number of
    trials is fixed too: it decides whether a job names its trial, so changing it would
    dispatch the same work again under new job ids. So is the judge: arms graded by
    different judges, or only some of them graded, are not comparable. Any change is
    refused before anything is dispatched; a manifest from before these were recorded
    checks what it has.
    """
    earlier = load_manifest(run_id) or {}
    problems: list[str] = []
    for key in ("repository", "workflow"):
        recorded = earlier.get(key)
        if recorded is not None and recorded != getattr(suite, key):
            problems.append(
                f"{key}: run {run_id} dispatched {recorded!r}; a resumed run cannot change it"
            )
    # Recorded as sent, absent included: a run pinned to a config version stays on it,
    # and one that let Updraft pick the active version cannot be pinned halfway through.
    if "config_version" in earlier and earlier["config_version"] != suite.config_version:
        problems.append(
            f"config_version: run {run_id} dispatched {earlier['config_version']!r}; "
            "a resumed run cannot change it"
        )
    # A run recorded before trials existed dispatched each case x arm once.
    if earlier and earlier.get("trials", 1) != suite.trials:
        problems.append(
            f"trials: run {run_id} dispatched {earlier.get('trials', 1)} trial(s) of each "
            "case and arm; a resumed run cannot change it"
        )
    # A run is graded by one judge or by none: a run recorded before judges had none.
    recorded_judge = (earlier.get("judge") or {}).get("agent")
    if earlier and recorded_judge != suite.judge:
        problems.append(
            f"judge: run {run_id} dispatched "
            + (f"judge agent {recorded_judge!r}" if recorded_judge else "no judge")
            + "; a resumed run cannot change it"
        )
    agents = earlier.get("arm_agents")
    if isinstance(agents, dict):
        for arm, agent in suite.arms.items():
            recorded = agents.get(arm)
            if recorded is not None and recorded != agent:
                problems.append(
                    f"arms.{arm}.agent: run {run_id} dispatched this arm as {recorded!r}; "
                    "a resumed run cannot change an arm's agent (name a new arm instead)"
                )
    specs = earlier.get("case_specs")
    if isinstance(specs, dict):
        for case in suite.cases:
            recorded = specs.get(case["id"])
            if recorded is not None and recorded != case_spec(case):
                problems.append(
                    f"cases[{case['id']}]: run {run_id} dispatched it with "
                    f"{json.dumps(recorded, sort_keys=True)}; a resumed run must grade it the "
                    "same way (issue, hidden_tests ref/paths/command/expectedTotal, or none)"
                )
    if problems:
        raise BenchSuiteError("; ".join(problems))


def check_run_grid(suite: Suite, run_id: str) -> None:
    """Refuse a resumed run whose arms or cases, with those already recorded, would
    exceed what one report covers (:data:`MAX_ARMS`, :data:`MAX_CASES`, and
    :data:`MAX_CELLS` once every one is repeated ``trials`` times)."""
    earlier = load_manifest(run_id) or {}
    arms = {*(earlier.get("arms") or []), *suite.arms}
    cases = {*(earlier.get("cases") or []), *(c["id"] for c in suite.cases)}
    problems = []
    if len(arms) > MAX_ARMS:
        problems.append(
            f"run {run_id} would have {len(arms)} arms with those already dispatched; "
            f"one report covers at most {MAX_ARMS}"
        )
    if len(cases) > MAX_CASES:
        problems.append(
            f"run {run_id} would have {len(cases)} cases with those already dispatched; "
            f"one report covers at most {MAX_CASES}"
        )
    cells = len(arms) * len(cases) * suite.trials
    if cells > MAX_CELLS:
        problems.append(
            f"run {run_id} would have {cells} jobs ({len(cases)} cases x {len(arms)} arms x "
            f"{suite.trials} trials) with those already dispatched; one run holds at most "
            f"{MAX_CELLS}"
        )
    if problems:
        raise BenchSuiteError("; ".join(problems))


async def pin_hidden_tests(suite: Suite, run_id: str) -> None:
    """Give every case's hidden tests the commit its arms all run against.

    An explicit ``sha`` is used as written; otherwise a resumed run reuses the SHA
    its manifest recorded (never re-resolved, so every arm of a case gets the same
    commit even if the ref has moved since), and a new one resolves its ref once.
    Raises :class:`BenchSuiteError`, before anything is dispatched, for a ref that
    resolves to nothing or a suite that contradicts what the run recorded.
    """
    recorded = (load_manifest(run_id) or {}).get("hidden_tests") or {}
    resolved: dict[str, str | None] = {}
    problems: list[str] = []
    for case in suite.cases:
        hidden = case.get("hidden_tests")
        if hidden is None:
            continue
        where = f"cases[{case['id']}].hidden_tests"
        earlier = recorded.get(case["id"]) if isinstance(recorded, dict) else None
        if isinstance(earlier, dict) and earlier.get("sha"):
            if earlier.get("ref") != hidden["ref"]:
                problems.append(
                    f"{where}.ref: run {run_id} dispatched {earlier.get('ref')!r}; "
                    "a resumed run cannot change it"
                )
            elif hidden.get("sha") not in (None, earlier["sha"]):
                problems.append(
                    f"{where}.sha: run {run_id} dispatched {earlier['sha']}; "
                    "a resumed run cannot change it"
                )
            hidden["sha"] = earlier["sha"]
            continue
        if hidden.get("sha"):
            continue
        ref = hidden["ref"]
        if ref not in resolved:
            resolved[ref] = await asyncio.to_thread(ls_remote, suite.repository, ref)
        if resolved[ref] is None:
            problems.append(
                f"{where}.ref: {ref!r} does not resolve to a commit in {suite.repository} "
                "(git ls-remote); push it, or give `sha`"
            )
        else:
            hidden["sha"] = resolved[ref]
    if problems:
        raise BenchSuiteError("; ".join(problems))


async def pin_bases(suite: Suite, run_id: str) -> None:
    """Give every case the commit all its arms and trials start from (software-factory-cli
    #239): its ``base`` (the default branch when it names none), resolved once.

    A full SHA is used as written. A resumed run reuses the commit its manifest recorded --
    never re-resolved, so a branch that has moved since cannot move the experiment -- and
    a suite that names another commit is refused. A new run resolves each base once by
    ``git ls-remote``. Raises :class:`BenchSuiteError`, before anything is dispatched, for
    a base that resolves to nothing.
    """
    from nimbus.cli import bench_validate

    recorded = (load_manifest(run_id) or {}).get("bases") or {}
    resolved: dict[str, str | None] = {}
    problems: list[str] = []
    for case in suite.cases:
        where = f"cases[{case['id']}].base"
        ref = case.get("base") or "HEAD"
        explicit = ref if _HIDDEN_SHA.fullmatch(ref) else None
        earlier = recorded.get(case["id"]) if isinstance(recorded, dict) else None
        if isinstance(earlier, str) and _HIDDEN_SHA.fullmatch(earlier):
            if explicit not in (None, earlier):
                problems.append(
                    f"{where}: run {run_id} started this case from {earlier}; "
                    "a resumed run cannot change it"
                )
            case["base_sha"] = earlier
            continue
        if explicit:
            case["base_sha"] = explicit
            continue
        if ref not in resolved:
            resolved[ref] = await asyncio.to_thread(
                bench_validate.resolve_ref, suite.repository, ref
            )
        if resolved[ref] is None:
            problems.append(
                f"{where}: {ref!r} does not resolve to a commit in {suite.repository} "
                "(git ls-remote); push it, or give a full SHA"
            )
        else:
            case["base_sha"] = resolved[ref]
    if problems:
        raise BenchSuiteError("; ".join(problems))


def record_manifest(suite: Suite, run_id: str, stack: str | None, now: datetime) -> dict[str, Any]:
    """Record the run's expected grid before dispatching, merged with what an earlier
    invocation of the same run id recorded; written to a temporary file and moved into
    place, as the saved login is."""
    earlier = load_manifest(run_id) or {}
    since = run_since(run_id, now) or (now - SINCE_SLACK).isoformat()
    if earlier.get("since"):
        since = min(since, str(earlier["since"]), key=datetime.fromisoformat)
    manifest = {
        "run_id": run_id,
        "arms": list(dict.fromkeys([*(earlier.get("arms") or []), *suite.arms])),
        "cases": list(
            dict.fromkeys([*(earlier.get("cases") or []), *(c["id"] for c in suite.cases)])
        ),
        "stack": stack if stack is not None else earlier.get("stack"),
        "since": since,
        "repository": suite.repository,
        "workflow": suite.workflow,
        "config_version": suite.config_version,
        "trials": suite.trials,
        "judge": None if suite.judge is None else {"agent": suite.judge},
        "arm_agents": {**(earlier.get("arm_agents") or {}), **suite.arms},
        "case_specs": {
            **(earlier.get("case_specs") or {}),
            **{case["id"]: case_spec(case) for case in suite.cases},
        },
        # For the report's per-tag table only: tags never reach Updraft and do not
        # grade a case, so a resumed run may change them (the latest file wins).
        "case_tags": {
            **(earlier.get("case_tags") or {}),
            **{case["id"]: list(case.get("tags") or []) for case in suite.cases},
        },
        # The commit each case's arms start from: fixed for the run (:func:`pin_bases`).
        "bases": {
            **(earlier.get("bases") or {}),
            **{case["id"]: case["base_sha"] for case in suite.cases if case.get("base_sha")},
        },
        # The cells Updraft took (2xx), by cell key: only these count as sent on a resume
        # (:func:`record_dispatched`); the grid above is what was planned, not what was sent.
        "dispatched": list(earlier.get("dispatched") or []),
        "hidden_tests": {
            **(earlier.get("hidden_tests") or {}),
            **{
                case["id"]: {"ref": case["hidden_tests"]["ref"], "sha": case["hidden_tests"]["sha"]}
                for case in suite.cases
                if case.get("hidden_tests") is not None
            },
        },
    }
    _save_manifest(run_id, manifest)
    return manifest


def record_dispatched(run_id: str, cells: list[Cell]) -> None:
    """Add the cells Updraft took in this invocation to the run's manifest. A cell refused,
    unreachable or never attempted (an interrupted run) is not recorded, so a resume counts
    it as still to send."""
    from nimbus.agentjobs.benches import cell_key

    manifest = load_manifest(run_id)
    if manifest is None:
        return
    taken = [cell_key(c.case_id, c.arm, c.trial) for c in cells if c.dispatched]
    manifest["dispatched"] = list(dict.fromkeys([*(manifest.get("dispatched") or []), *taken]))
    _save_manifest(run_id, manifest)


def _save_manifest(run_id: str, manifest: dict[str, Any]) -> None:
    path = manifest_path(run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".manifest-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, indent=2)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


#: In a report read without the run's manifest (``observation_only``).
OBSERVATION_ONLY_WARNING = (
    "no dispatch record for this run on this machine: the report shows only the arms and "
    "cases with finished jobs, so it cannot say whether the run is complete"
)


def _outcome(
    report: dict[str, Any] | None, case_id: str, arm: str, trial: int | None = None
) -> str:
    """A cell's outcome in the report: its own trial's, where the report lists trials."""
    for case in (report or {}).get("cases") or []:
        if case.get("case_id") == case_id:
            result = (case.get("results") or {}).get(arm) or {}
            listed = result.get("trials")
            if trial is not None and isinstance(listed, list):
                result = next(
                    (t for t in listed if isinstance(t, dict) and t.get("trial") == trial), {}
                )
            return str(result.get("outcome") or "pending")
    return "pending"


def pending_cells(report: dict[str, Any] | None, cells: list[Cell]) -> list[Cell]:
    """The dispatched cells the report does not have a decided outcome for yet.

    The report's own ``complete`` settles it; otherwise each dispatched cell is
    looked up, because a cell Updraft refused stays ``pending`` there forever.
    """
    if (report or {}).get("complete") is True:
        return []
    return [
        cell
        for cell in cells
        if cell.dispatched and _outcome(report, cell.case_id, cell.arm, cell.trial) == "pending"
    ]


def progress_line(report: dict[str, Any] | None, cells: list[Cell], elapsed: float) -> str:
    waiting = {id(cell) for cell in pending_cells(report, cells)}
    parts = []
    for arm in dict.fromkeys(cell.arm for cell in cells):
        mine = [cell for cell in cells if cell.arm == arm and cell.dispatched]
        done = sum(1 for cell in mine if id(cell) not in waiting)
        parts.append(f"{arm} {done}/{len(mine)} done")
    return f"| waiting ({int(elapsed // 60)}m): " + ", ".join(parts)


async def wait_for_report(
    api: remote.RemoteApi,
    run_id: str,
    cells: list[Cell],
    timeout_seconds: float,
    stack: str | None,
    err: TextIO,
    since: str | None = None,
    arms: list[str] | None = None,
    cases: list[str] | None = None,
    trials: int | None = None,
) -> tuple[dict[str, Any] | None, list[Cell]]:
    """Poll the report until no dispatched cell is pending, or the timeout passes."""
    started = time.monotonic()
    interval = POLL_INITIAL_SECONDS
    last_line = None
    report: dict[str, Any] | None = None
    while True:
        # Before the first job of a run is ingested the stack may not know the
        # run at all: that is "everything pending", not an error.
        with contextlib.suppress(remote.RemoteNotFoundError):
            report = await fetch_report(
                api,
                run_id,
                stack=stack,
                since=since,
                arms=arms or list(dict.fromkeys(cell.arm for cell in cells)),
                cases=cases or list(dict.fromkeys(cell.case_id for cell in cells)),
                trials=trials,
            )
        waiting = pending_cells(report, cells)
        elapsed = time.monotonic() - started
        line = progress_line(report, cells, elapsed)
        if line != last_line:
            _write(err, line + "\n")
            last_line = line
        if not waiting or elapsed >= timeout_seconds:
            return report, waiting
        await asyncio.sleep(min(interval, max(0.0, timeout_seconds - elapsed)))
        interval = min(interval * 1.5, POLL_MAX_SECONDS)


def _graded(successes: int, trials: int) -> dict[str, Any] | None:
    """A rate in the report's own shape, or ``None`` with nothing to count."""
    from nimbus.agentjobs.compare import wilson

    interval = wilson(successes, trials)
    if interval is None:
        return None
    return {
        "rate": successes / trials,
        "interval": list(interval),
        "successes": successes,
        "trials": trials,
    }


def tag_summary(report: Mapping[str, Any], case_tags: Any) -> dict[str, Any]:
    """Each tag's success and hidden-test rate per arm, from the report's case results.

    Counted as the report counts an arm: every decided trial of every case carrying
    the tag, and hidden tests by the same statuses. A report from before cells listed
    their trials is read as one trial per cell.
    """
    from nimbus.agentjobs.benchmark import HIDDEN_TEST_PASSES

    if not isinstance(case_tags, dict):
        return {}
    arms = list(report.get("arms") or [])
    tags: dict[str, dict[str, Any]] = {}
    for case in report.get("cases") or []:
        for tag in case_tags.get(case.get("case_id")) or []:
            entry = tags.setdefault(
                str(tag), {"cases": 0, "counts": {arm: [0, 0, 0, 0] for arm in arms}}
            )
            entry["cases"] += 1
            for arm in arms:
                result = (case.get("results") or {}).get(arm) or {}
                listed = result.get("trials")
                counts = entry["counts"][arm]
                for trial in listed if isinstance(listed, list) else [result]:
                    decided = trial.get("outcome") in ("success", "failure")
                    if decided:
                        counts[0] += trial["outcome"] == "success"
                        counts[1] += 1
                    # Hidden tests count wherever the report observed them: a decided
                    # trial, or one whose judge failed (benchmark._observed).
                    if not (decided or trial.get("judge_failed")):
                        continue
                    passed = HIDDEN_TEST_PASSES.get((trial.get("hidden_tests") or {}).get("status"))
                    if passed is not None:
                        counts[2] += passed
                        counts[3] += 1
    return {
        tag: {
            "cases": entry["cases"],
            "arms": {
                arm: {
                    "success_rate": _graded(counts[0], counts[1]),
                    "hidden_test_pass_rate": _graded(counts[2], counts[3]),
                }
                for arm, counts in entry["counts"].items()
            },
        }
        for tag, entry in sorted(tags.items())
    }


def unjudged_warning(report: Mapping[str, Any], judge: Any) -> str | None:
    """A run that named a judge, with decided jobs and not one judge review among them.

    The stack's report cannot tell that from a run with no judge; the run's record can.
    """
    agent = judge.get("agent") if isinstance(judge, dict) else None
    reviews = [
        entry["judge"]
        for entry in (report.get("summary") or {}).values()
        if isinstance(entry, dict) and isinstance(entry.get("judge"), dict)
    ]
    if not agent or not reviews or any(review.get("judged") for review in reviews):
        return None
    if not any(review.get("decided") for review in reviews):
        return None
    return (
        f"this run named a judge ({agent}) but no decided job carries a judge review, so "
        "acceptance was not graded: check that Updraft's benchmark dispatch supports `judge`"
    )


def _present(
    args: argparse.Namespace,
    report: dict[str, Any],
    out: TextIO,
    err: TextIO,
    case_tags: Any = None,
    judge: Any = None,
) -> None:
    """The report: JSON on stdout, the human table on stderr (as `compare` does).

    ``tags`` is added here, not by the server: which case has which tag is in the
    run's manifest on this machine.
    """
    tags = tag_summary(report, case_tags)
    if tags:
        report["tags"] = tags
    unjudged = unjudged_warning(report, judge)
    if unjudged:
        report["warnings"] = [*(report.get("warnings") or []), unjudged]
    if args.json:
        _write(out, json.dumps({"type": "benchmark_report", **report}, default=str) + "\n")
        return
    for line in render.benchmark_report_lines(report):
        _write(err, line + "\n")
    _write(out, render.dumps(report) + "\n")


# --------------------------------------------------------------------------- #
# The commands
# --------------------------------------------------------------------------- #


def _write(stream: TextIO, text: str) -> None:
    stream.write(text)
    stream.flush()


def starter() -> str:
    return resources.files("nimbus.cli").joinpath(STARTER_BENCH).read_text(encoding="utf-8")


async def _init(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    path = args.file
    if path.exists() and not args.force:
        raise AppError(f"{path} already exists; pass --force to replace it")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(starter(), encoding="utf-8")
    if args.json:
        _write(out, render.dumps({"path": str(path)}) + "\n")
    _write(err, f"| wrote {path}: two cases on two arms; fill in updraft, repository, actor\n")
    _write(err, f"| run it:   nimbus bench run --suite {path}\n")
    return EXIT_OK


async def _run(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    suite: Suite = args.bench_suite
    run_id = args.run_id or new_run_id()
    cells_total = len(suite.cases) * len(suite.arms) * suite.trials
    _write(
        err,
        f"| benchmark run {run_id}: {len(suite.cases)} case(s) x {len(suite.arms)} arm(s)"
        + (f" x {suite.trials} trial(s)" if suite.trials > 1 else "")
        + "\n",
    )
    try:
        check_run_identity(suite, run_id)
        check_run_grid(suite, run_id)
        await pin_hidden_tests(suite, run_id)
        await pin_bases(suite, run_id)
    except BenchSuiteError as exc:
        _write(err, f"nimbus: --suite {args.suite}: {exc}\n")
        return EXIT_USAGE
    from nimbus.cli import bench_preflight, bench_validate

    unvalidated = await asyncio.to_thread(bench_validate.unvalidated_cases, suite)
    _write(err, bench_validate.run_warning(suite, args.suite, unvalidated) or "")
    # Nothing is dispatched or recorded until the preflight is clear (#97).
    checked = await bench_preflight.run_preflight(suite, run_id, unvalidated, args)
    for line in bench_preflight.preflight_lines(checked):
        _write(err, line + "\n")
    if args.preflight:
        if args.json:
            _write(out, render.dumps(checked) + "\n")
        return EXIT_OK if checked["ready"] else EXIT_FAILED
    if checked["blockers"]:
        _write(err, "nimbus: not dispatched: the preflight found blockers\n")
        return EXIT_USAGE
    if checked["warnings"] and not (
        args.yes
        or bench_preflight.confirm(
            f"| dispatch {checked['cells']['to_send']} job(s) despite "
            f"{len(checked['warnings'])} warning(s)? [y/N] ",
            err,
        )
    ):
        _write(err, "nimbus: not dispatched: confirm the preflight's warnings, or pass --yes\n")
        return EXIT_USAGE
    manifest = record_manifest(suite, run_id, args.stack, datetime.now(UTC))
    cells = await dispatch(suite, run_id, err)
    record_dispatched(run_id, cells)
    failed = [cell for cell in cells if not cell.dispatched]
    duplicates = sum(1 for cell in cells if cell.dispatched and cell.disposition == "duplicate")
    _write(
        err,
        f"| dispatched {cells_total - len(failed)} of {cells_total}"
        + (f" ({duplicates} already dispatched)" if duplicates else "")
        + (f"; {len(failed)} failed" if failed else "")
        + "\n",
    )
    dispatch_summary = [cell.as_dict() for cell in cells]

    if args.no_wait or len(failed) == cells_total:
        if args.json:
            _write(out, json.dumps({"run_id": run_id, "dispatch": dispatch_summary}) + "\n")
        else:
            _write(out, run_id + "\n")
            if not failed:
                _write(err, f"| report later: nimbus bench report {run_id}\n")
        return EXIT_FAILED if failed else EXIT_OK

    timeout = (
        args.timeout_minutes if args.timeout_minutes is not None else suite.timeout_minutes
    ) * 60
    async with report_api(args, err) as api:
        report, waiting = await wait_for_report(
            api,
            run_id,
            cells,
            timeout,
            manifest["stack"],
            err,
            since=manifest["since"],
            arms=manifest["arms"],
            cases=manifest["cases"],
            trials=manifest["trials"],
        )
    if report is not None:
        _present(args, report, out, err, manifest["case_tags"], manifest["judge"])
    elif args.json:
        _write(out, json.dumps({"run_id": run_id, "dispatch": dispatch_summary}) + "\n")
    for cell in failed:
        _write(err, _cell_line(cell).replace("| ", "| not dispatched: ", 1) + "\n")
    if waiting:
        _write(err, f"| timed out with {len(waiting)} job(s) still pending:\n")
        for cell in waiting:
            trial = "" if cell.trial is None else f" #{cell.trial}"
            _write(
                err, f"|   {cell.case_id} x {cell.arm}{trial} {cell.job_id or ''}".rstrip() + "\n"
            )
        _write(err, f"| resume: nimbus bench run --suite {args.suite} --run-id {run_id}\n")
    return EXIT_FAILED if (waiting or failed) else EXIT_OK


async def _report(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """The run's report, over the grid ``bench run`` recorded for it.

    Without that record the report holds only what has finished, so it is marked
    ``observation_only`` and never called complete.
    """
    manifest = load_manifest(args.run_id)
    recorded = manifest or {}
    async with report_api(args, err) as api:
        try:
            report = await fetch_report(
                api,
                args.run_id,
                stack=args.stack or recorded.get("stack"),
                since=args.since
                or recorded.get("since")
                or run_since(args.run_id, datetime.now(UTC)),
                arms=recorded.get("arms"),
                cases=recorded.get("cases"),
                trials=recorded.get("trials"),
            )
        except remote.RemoteNotFoundError:
            raise AppError(f"no benchmark run {args.run_id!r} has reported yet") from None
    report["observation_only"] = manifest is None
    if manifest is None:
        report["complete"] = False
        _write(err, f"| warning: {OBSERVATION_ONLY_WARNING}\n")
    _present(args, report, out, err, recorded.get("case_tags"), recorded.get("judge"))
    return EXIT_OK


def _when(value: Any) -> str:
    if value is None:
        return "-"
    try:
        return datetime.fromisoformat(str(value)).isoformat(timespec="seconds")
    except ValueError:
        return str(value)


async def _runs(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    async with report_api(args, err) as api:
        page = await api.get(
            "/agent-jobs/benchmarks",
            {"since": args.since, "until": args.until, "stack": args.stack},
        )
    items = (page or {}).get("items") or []
    if args.json:
        _write(out, render.dumps(page) + "\n")
        return EXIT_OK
    rows = [
        [
            str(item.get("run_id", "")),
            ",".join(item.get("arms") or []),
            str(item.get("case_count", "-")),
            _when(item.get("first_finished_at")),
            _when(item.get("last_finished_at")),
        ]
        for item in items
    ]
    if rows:
        _write(out, render.table(rows, ["RUN", "ARMS", "CASES", "FIRST", "LAST"]) + "\n")
    else:
        _write(err, "| no benchmark runs reported in this window\n")
    return EXIT_OK


async def _validate(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    from nimbus.cli import bench_validate

    return await bench_validate.validate(args, out, err)


async def _production(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    from nimbus.cli import bench_production

    return await bench_production.production(args, out, err)


async def _patch_jobs(
    api: remote.RemoteApi, dataset: Mapping[str, Any], err: TextIO
) -> dict[str, dict[str, Any]]:
    """Each patch's stored job (by patch id), for the patches that name one."""
    from urllib.parse import quote

    found: dict[str, dict[str, Any]] = {}
    for patch in dataset["patches"]:
        if not patch.get("job"):
            continue
        try:
            found[patch["id"]] = await api.get(f"/agent-jobs/{quote(patch['job'], safe='')}")
        except remote.RemoteNotFoundError:
            _write(err, f"| warning: {patch['id']}: no stored job {patch['job']!r}\n")
    return found


def _load_dataset(path: Path, *, reviewed: bool = True) -> dict[str, Any]:
    from nimbus.agentjobs import calibration

    try:
        spec = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise AppError(
            f"{path}: {getattr(exc, 'strerror', None) or 'not valid YAML or JSON'}"
        ) from None
    try:
        return calibration.parse_dataset(spec, reviewed=reviewed)
    except calibration.CalibrationError as exc:
        raise AppError(f"{path}: {exc}") from None


async def _calibrate(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """How the benchmark judge's calls agree with people's on the dataset (#95)."""
    from nimbus.agentjobs import calibration

    dataset = _load_dataset(args.dataset)
    automated: dict[str, Any] = {}
    if any(p["automated"] is None for p in dataset["patches"]):
        async with report_api(args, err) as api:
            jobs = await _patch_jobs(api, dataset, err)
        automated = {
            patch_id: found
            for patch_id, job in jobs.items()
            if (found := calibration.automated_from_job(job)) is not None
        }
    report = calibration.calibration_report(dataset, automated)
    if args.json:
        _write(out, json.dumps({"type": "calibration_report", **report}, default=str) + "\n")
    else:
        for line in render.calibration_report_lines(report):
            _write(err, line + "\n")
        _write(out, render.dumps(report) + "\n")
    return EXIT_OK


async def _blind(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """The review packet for the dataset's patches, with nothing that names a model (#95)."""
    from nimbus.agentjobs import calibration

    # Before anyone has reviewed it: a patch needs no review to be in the packet.
    dataset = _load_dataset(args.dataset, reviewed=False)
    async with report_api(args, err) as api:
        jobs = await _patch_jobs(api, dataset, err)
    packet = calibration.blind_packet(dataset, jobs, seed=args.seed)
    text = json.dumps({"version": dataset["version"], "patches": packet}, indent=2) + "\n"
    if args.out:
        args.out.write_text(text, encoding="utf-8")
        _write(err, f"| wrote {len(packet)} patch(es) for review to {args.out}\n")
    else:
        _write(out, text)
    return EXIT_OK


async def _suite(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    from nimbus.cli import bench_suite

    return await bench_suite.suite(args, out, err)


_ACTIONS = {
    "init": _init,
    "run": _run,
    "report": _report,
    "runs": _runs,
    "validate": _validate,
    "calibrate": _calibrate,
    "blind": _blind,
    "production": _production,
    "suite": _suite,
}


async def bench(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    suite = getattr(args, "bench_suite", None)
    if isinstance(suite, Suite) and settings.updraft_api_key:
        _use_environment_key(suite, settings, err)
    return await _ACTIONS[args.bench_command](args, out, err)


def _use_environment_key(suite: Suite, settings: Settings, err: TextIO) -> None:
    """Give the suite ``NIMBUS_UPDRAFT_API_KEY`` -- winning over the file's own key -- only
    when the suite's ``updraft.url`` is the Updraft named by ``NIMBUS_UPDRAFT_URL``: a suite
    file names any host it likes, and a reusable key is never sent to one it was not issued
    for. Elsewhere the file's own key (or the SigV4 fallback) is all the suite has."""
    trusted = settings.updraft_url
    if trusted and contract.same_updraft(suite.url, trusted):
        suite.api_key = contract.require_key(settings.updraft_api_key, "NIMBUS_UPDRAFT_API_KEY")
        return
    if suite.api_key is None:
        _write(
            err,
            "| NIMBUS_UPDRAFT_API_KEY is not sent: the suite's updraft.url is not "
            + ("NIMBUS_UPDRAFT_URL" if trusted else "named by NIMBUS_UPDRAFT_URL (unset)")
            + "\n",
        )
