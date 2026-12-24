"""The Updraft ``Job Finished`` event, v1 (software-factory-cli #110).

Updraft owns this contract; this module is Nimbus's reading of it. Two rules
make it safe to read a contract someone else evolves:

* **Unknown fields are ignored.** v1 changes are additive by agreement, so a
  field Updraft adds later must not fail ingestion here.
* **Only the identity is required.** Everything that describes the job is
  optional, because events published before the step-model fields existed
  (software-factory-cli #111) still carry a real outcome worth keeping. A
  comparison decides what it can use; ingestion keeps what arrived.

A ``schemaVersion`` other than 1 is rejected rather than guessed at: a v2 is by
definition not additive, so reading it as v1 could store wrong numbers.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, StringConstraints

#: The EventBridge envelope's ``source`` and ``detail-type`` this stack consumes.
EVENT_SOURCE = "updraft.cloud"
EVENT_DETAIL_TYPE = "Job Finished"
SCHEMA_VERSION = 1

#: Synthetic events (:mod:`nimbus.agentjobs.smoke`) name a stack with this
#: prefix. They are stored only by the Nimbus stack their ``smokeTarget`` names,
#: expire after :data:`SYNTHETIC_TTL_SECONDS` whatever the retention, and never
#: count in a comparison -- the default bus delivers them to every subscriber in
#: the account, and a delivery can arrive after the smoke test has cleaned up.
SYNTHETIC_STACK_PREFIX = "nimbus-smoke-"
SYNTHETIC_TTL_SECONDS = 24 * 60 * 60


def is_synthetic(stack: object) -> bool:
    """Whether a job's stack marks it as a smoke test's, not Updraft's."""
    return isinstance(stack, str) and stack.startswith(SYNTHETIC_STACK_PREFIX)


def is_benchmark(job: Mapping[str, Any] | None) -> bool:
    """Whether a benchmark dispatched a stored job: tagged with a benchmark, or carrying the
    ``benchmark.run_id`` of Updraft's dispatch before tags. Either way it is not production."""
    job = job or {}
    return bool((job.get("tags") or {}).get("benchmark_id")) or bool(
        (job.get("benchmark") or {}).get("run_id")
    )


#: Bounds on what one event may carry, so a malformed or hostile event cannot
#: make an item that DynamoDB refuses (400 KB) or a comparison has to wade through.
MAX_STEPS = 24
_NAME = Field(default=None, max_length=256)


class _Lenient(BaseModel):
    """Ignore fields this version of Nimbus does not know about."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class Usage(_Lenient):
    """What one step, or the whole job, used: tokens, cost, tools and time."""

    input_tokens: int | None = Field(default=None, ge=0, alias="inputTokens")
    output_tokens: int | None = Field(default=None, ge=0, alias="outputTokens")
    #: Input tokens served from the provider's prompt cache. Updraft's event does
    #: not carry this yet; either name it uses internally is read when it does.
    cached_input_tokens: int | None = Field(
        default=None,
        ge=0,
        validation_alias=AliasChoices(
            "cachedInputTokens", "cacheReadTokens", "cached_input_tokens"
        ),
    )
    cost_usd: float | None = Field(default=None, ge=0, alias="costUsd")
    tool_calls: int | None = Field(
        default=None,
        ge=0,
        serialization_alias="toolCalls",
        validation_alias=AliasChoices("toolCalls", "toolCallCount", "tool_calls"),
    )
    tool_errors: int | None = Field(
        default=None,
        ge=0,
        serialization_alias="toolErrors",
        validation_alias=AliasChoices("toolErrors", "toolErrorCount", "tool_errors"),
    )
    duration_ms: int | None = Field(default=None, ge=0, alias="durationMs")


_Score = Annotated[int, Field(strict=True, ge=0, le=4)]


class StepRubric(_Lenient):
    """A review run's own rubric scores (benchmark rubric v1), for the head it reviewed."""

    implementation: _Score
    tests: _Score
    security: _Score
    conventions: _Score


class StepReview(_Lenient):
    """A review step's own recorded verdict (#111): the pull request and commit that run
    reviewed, what it concluded, and its rubric when it scored one for that head. Absent
    when the run recorded no verdict."""

    pull_request: int = Field(ge=1, alias="pullRequest")
    head_sha: str = Field(alias="headSha", pattern=r"^[0-9a-f]{40}$")
    verdict: Literal["ready-to-merge", "changes-requested"]
    rubric: StepRubric | None = None


class StepChange(_Lenient):
    """Diff against the step's base, as emitted by Updraft stepsOfEvent."""

    files: int | None = Field(None, ge=0)
    insertions: int | None = Field(None, ge=0)
    deletions: int | None = Field(None, ge=0)


class JobStep(_Lenient):
    """One step of a job: its own work, then reviewer runs and revisions."""

    kind: str = Field(max_length=64)
    #: The agent profile, as the tenant's config names it.
    agent: str | None = _NAME
    #: claude, codex, kiro.
    adapter: str | None = _NAME
    #: The model the agent ran as, as passed to ``--model`` (or as the response
    #: reported it, when they differ). Absent on events from before #111.
    model: str | None = _NAME
    effort: str | None = Field(default=None, max_length=64)
    #: Where ``model`` came from (software-factory-cli #111): ``response`` when
    #: the provider's response named it, ``configured`` when only the tenant's
    #: config did. Kept as a string so a later source does not fail ingestion.
    model_source: str | None = Field(default=None, max_length=32, alias="modelSource")
    run_id: str | None = Field(default=None, max_length=128, alias="runId")
    #: This step's own usage. The job's ``telemetry`` is every step summed.
    usage: Usage | None = None
    measured_tools: bool | None = Field(None, alias="measuredTools")
    change: StepChange | None = None
    outcome: str | None = Field(default=None, max_length=64)
    verification_passed: bool | None = Field(default=None, alias="verificationPassed")
    publication: str | None = Field(default=None, max_length=64)
    #: A ``review`` step's own verdict and the commit it was for.
    review: StepReview | None = None


class PullRequest(_Lenient):
    files_changed: int | None = Field(
        None, ge=0, validation_alias=AliasChoices("filesChanged", "changedFiles", "files_changed")
    )
    additions: int | None = Field(None, ge=0)
    deletions: int | None = Field(None, ge=0)
    url: str | None = Field(default=None, max_length=2048)
    number: int | None = Field(default=None, ge=0)
    #: The commit the job left its pull request at, where Updraft reports it. Not the
    #: revision a judge reviewed: that is the review step's own ``review.head_sha`` (#111).
    head_sha: str | None = Field(default=None, alias="headSha", pattern=r"^[0-9a-f]{40}$")


class Loop(_Lenient):
    """Where the review loop left the job's pull request."""

    rounds: int | None = Field(default=None, ge=0)
    reviews: int | None = Field(default=None, ge=0)
    verdict: str | None = Field(default=None, max_length=64)
    merged: bool | None = None


class Routing(_Lenient):
    """How the job's agent was chosen.

    ``source`` is what makes an observational comparison honest: ``tier`` means
    the router picked the model *because of* the issue's difficulty or risk, so
    those jobs are not a fair sample of what each model can do.
    """

    source: str | None = Field(default=None, max_length=64)
    pool: str | None = _NAME
    tier: str | None = Field(default=None, max_length=64)
    risk: str | None = Field(default=None, max_length=64)
    #: The issue's difficulty tier as Updraft's router assesses it, recorded
    #: whatever chose the agent (a benchmark's fixed arm too), and what decided
    #: it (``label``, ``heuristic`` or ``triage``).
    assessed_tier: str | None = Field(default=None, max_length=64, alias="assessedTier")
    assessed_by: str | None = Field(default=None, max_length=64, alias="assessedBy")


class Telemetry(Usage):
    """The whole job's usage, across every step."""


_SHA = r"^[0-9a-f]{40}$"
_TAG_ID = Field(default=None, max_length=128)


class Tags(_Lenient):
    """The tags a benchmark job was started with, echoed as sent: the benchmark, its task, the
    team (an Updraft pool) and the trial (1-based). Jobs of Updraft's older per-agent dispatch
    carry ``arm`` in place of ``team``."""

    benchmark_id: str | None = Field(default=None, max_length=128, alias="benchmarkId")
    task_id: str | None = Field(default=None, max_length=256, alias="taskId")
    team: str | None = _NAME
    arm: str | None = _NAME
    trial: int | None = Field(default=None, ge=1)


class LegacyBenchmark(_Lenient):
    """The marker of Updraft's dispatch before tags: only its run id is kept, so a delayed or
    replayed event of that era still reads as a benchmark's and stays out of production."""

    run_id: str | None = Field(default=None, max_length=128, alias="runId")


class Ran(_Lenient):
    """What a benchmark job ran with: the commit it started from and a fingerprint of the
    issue's title and body as its agent was given them. Whether two jobs are comparable is
    decided from these, after the run."""

    base_sha: str | None = Field(default=None, alias="baseSha", pattern=_SHA)
    issue_fingerprint: str | None = Field(
        default=None, alias="issueFingerprint", pattern=r"^[0-9a-f]{16}$"
    )


_COUNT = Field(default=None, ge=0)
#: The most severities one ``quality.findings`` may name.
MAX_FINDING_SEVERITIES = 16
_Severity = Annotated[str, StringConstraints(max_length=64)]
_Count = Annotated[int, Field(ge=0)]


class Acceptance(_Lenient):
    """The final review's acceptance criteria, as counts (software-factory-cli #223)."""

    total: int | None = _COUNT
    met: int | None = _COUNT
    unmet: int | None = _COUNT
    unverified: int | None = _COUNT
    needs_clarification: int | None = Field(default=None, ge=0, alias="needsClarification")
    optional_total: int | None = Field(default=None, ge=0, alias="optionalTotal")
    optional_met: int | None = Field(default=None, ge=0, alias="optionalMet")


class SuiteCounts(_Lenient):
    """The last verify run's tests."""

    passed: int | None = _COUNT
    failed: int | None = _COUNT
    skipped: int | None = _COUNT
    total: int | None = _COUNT


class Checks(_Lenient):
    """The last verify run's static checks (tsc, eslint, mypy, ruff)."""

    errors: int | None = _COUNT
    warnings: int | None = _COUNT


class Quality(_Lenient):
    """Updraft's quality signals for the job: counts only, never text (#223)."""

    acceptance: Acceptance | None = None
    #: Open findings on the final review, by severity as Updraft names them.
    findings: dict[_Severity, _Count] | None = Field(
        default=None, max_length=MAX_FINDING_SEVERITIES
    )
    tests: SuiteCounts | None = None
    checks: Checks | None = None


class JobFinished(_Lenient):
    """The ``detail`` of one ``Job Finished`` event."""

    schema_version: Literal[1] = Field(alias="schemaVersion")
    #: The Updraft stack that ran the job. Part of the job's identity here, so
    #: a staging and a production deployment can share this table.
    stack: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    tenant_id: str = Field(min_length=1, max_length=128, alias="tenantId")
    job_id: str = Field(
        min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$", alias="jobId"
    )
    kind: str | None = Field(default=None, max_length=64)
    repository: str | None = Field(default=None, max_length=256)
    issue: int | None = Field(default=None, ge=0)
    pull_request: int | None = Field(default=None, ge=0, alias="pullRequest")
    created_at: str | None = Field(default=None, max_length=64, alias="createdAt")
    finished_at: str | None = Field(default=None, max_length=64, alias="finishedAt")
    queue_wait_seconds: float | None = Field(None, ge=0, alias="queueWaitSeconds")
    run_seconds: float | None = Field(None, ge=0, alias="runSeconds")
    duration_seconds: float | None = Field(default=None, ge=0, alias="durationSeconds")
    config_version: int | None = Field(default=None, ge=0, alias="configVersion")
    status: str | None = Field(default=None, max_length=64)
    outcome: str | None = Field(default=None, max_length=64)
    updraft_outcome: str | None = Field(default=None, max_length=64, alias="updraftOutcome")
    verification_passed: bool | None = Field(default=None, alias="verificationPassed")
    pr: PullRequest | None = None
    loop: Loop | None = None
    steps: list[JobStep] = Field(default_factory=list, max_length=MAX_STEPS)
    routing: Routing | None = None
    telemetry: Telemetry | None = None
    retried_as: str | None = Field(default=None, max_length=128, alias="retriedAs")
    tags: Tags | None = None
    ran: Ran | None = None
    benchmark: LegacyBenchmark | None = None
    quality: Quality | None = None
    #: Nimbus's own field, set only on synthetic events: the one Nimbus stack
    #: that should store it.
    smoke_target: str | None = Field(default=None, max_length=128, alias="smokeTarget")

    def stored(self) -> dict[str, Any]:
        """The job as Nimbus stores and serves it: snake_case, nulls dropped."""
        return self.model_dump(mode="json", exclude_none=True)
