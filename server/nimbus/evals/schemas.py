"""Request models for ``POST /api/v1/evaluations``."""

from __future__ import annotations

import re
from collections import Counter
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from nimbus import pricing
from nimbus.engine.schemas import RunRequest
from nimbus.errors import BadRequestError
from nimbus.evals import categories as categories_module
from nimbus.evals import tags as tagging
from nimbus.evals.assertions import MAX_CASE_ASSERTIONS, Assertion, expand_shorthand
from nimbus.evals.judge import DEFAULT_JUDGE_MODEL_ID
from nimbus.evals.readiness import ReadinessBar
from nimbus.providers import DEFAULT_PROVIDER, Provider
from nimbus.spend import Principal

MIN_RUNS = 2
MAX_RUNS = 25
DEFAULT_DETERMINISM_RUNS = 10

#: Bounds on a test suite. Rejected when exceeded, never clamped: silently
#: dropping cases from a suite would report a pass rate for tests nobody ran.
MAX_SUITE_CASES = 100
MAX_SUITE_REPEATS = 10
MAX_SUITE_RUNS = 200
#: At most this many assertion verdicts in one suite (checks x repeats, summed
#: over the cases). Each is recorded in the result, which has a byte budget
#: (``engine.MAX_RESULT_BYTES``); this keeps the verdicts inside it even when
#: every other part of the result is at its own limit.
MAX_SUITE_ASSERTION_CHECKS = 1_000
#: Judges beyond the primary one a suite may add. Every extra judge grades every
#: answer, so each is another full pass of judge spend.
MAX_PANEL_JUDGES = 3
#: A case passes when its mean judge score (0-1) reaches this, unless the suite
#: sets its own ``pass_threshold``.
DEFAULT_PASS_THRESHOLD = 0.7


class GraderConfig(BaseModel):
    """Which model judges, and with what system prompt.

    ``system_prompt`` reaches the judge agent verbatim (see
    :mod:`nimbus.evals.grader`).
    """

    model_config = ConfigDict(extra="forbid")

    #: Defaults to a *Bedrock* model id, which is why the validator below
    #: exists: the default is only meaningful on the default provider.
    model_id: str = Field(default=DEFAULT_JUDGE_MODEL_ID, min_length=1)
    #: Which SDK runs the judge. Independent of the graded runs' provider -- an
    #: OpenAI judge grading Bedrock runs is a perfectly reasonable setup.
    provider: Provider = DEFAULT_PROVIDER
    system_prompt: str | None = None

    @model_validator(mode="after")
    def _judge_model_belongs_to_its_provider(self) -> GraderConfig:
        """A non-Bedrock judge must name its own model.

        ``model_id`` defaults to a Bedrock model id, and
        :func:`~nimbus.evals.judge.build_judge_model` hands whatever it is
        given straight to the named provider. Inheriting the default onto
        OpenAI, Anthropic or Ollama therefore builds a judge that can only fail
        at the provider, minutes into an evaluation, after the repeats have
        already been executed and paid for.

        Rejected up front rather than defaulted per provider: model ids churn,
        and for a local Ollama the right judge depends entirely on what the
        caller has pulled. Guessing here would rot; asking cannot.
        """
        if self.provider != "bedrock" and "model_id" not in self.model_fields_set:
            raise BadRequestError(
                f"A {self.provider!r} judge needs an explicit grader.model_id: "
                f"the default ({DEFAULT_JUDGE_MODEL_ID}) is a Bedrock model id",
                detail={"provider": self.provider, "default_model_id": DEFAULT_JUDGE_MODEL_ID},
                code="judge_model_requires_provider",
            )
        return self


class ArmTag(BaseModel):
    """Which variant of a suite an evaluation is: a name, and where it sits in a grid.

    An *arm* is a model and prompt pair (with its inference settings) that runs
    the same suite as other arms, so they can be compared. The tag is
    descriptive: the engine ignores it. It is stored with the evaluation so a
    comparison built later can name the arm, find the baseline, and see which
    axis (model, prompt) the arm varies on.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/:+-]*$")
    #: The arm the others are measured against (usually the primary model and prompt).
    baseline: bool = False
    #: Where the arm sits in a models-by-prompts grid, e.g. ``{"model": "sonnet",
    #: "prompt": "terse"}``. Lets a comparison say which axis moves the score.
    axes: dict[str, str] = Field(default_factory=dict, max_length=4)

    def stored(self) -> dict:
        """The tag as persisted: only what is set, so an untagged suite stores nothing."""
        stored: dict = {"name": self.name}
        if self.baseline:
            stored["baseline"] = True
        if self.axes:
            stored["axes"] = dict(self.axes)
        return stored


class SuiteRunConfig(RunRequest):
    """What every case in a suite runs with: a ``RunRequest`` minus the prompt.

    A subclass rather than a copy of the fields, so a setting added to runs is
    automatically a setting suites accept -- and the guardrail/provider rule
    and every other ``RunRequest`` validator apply here too.

    ``user_prompt`` is each case's ``input``. Setting it here is rejected rather
    than ignored: a suite file that sets one is written by someone who thinks it
    does something.

    It is excluded from serialization *at the field*, not at each call site.
    Otherwise every ``model_dump()`` carries the default ``user_prompt: ""``,
    and whatever re-validates that dump -- the cloud worker, parsing the payload
    the server sent -- sees the field as set and rejects the suite. Excluding it
    here means no serialization path can leak it.
    """

    user_prompt: str = Field(default="", exclude=True)

    @model_validator(mode="after")
    def _prompt_comes_from_the_cases(self) -> SuiteRunConfig:
        if "user_prompt" in self.model_fields_set:
            raise BadRequestError(
                "A suite's run_config cannot set user_prompt: each case's `input` is the prompt",
                code="suite_user_prompt",
            )
        return self

    def for_case(self, case: SuiteCase) -> RunRequest:
        """The run one execution of ``case`` performs. Never streamed."""
        settings = self.model_dump(exclude={"user_prompt", "stream"})
        return RunRequest(**settings, user_prompt=case.input, stream=False)


class SuiteCase(BaseModel):
    """One test: a prompt, and what a good answer looks like.

    ``expected`` is a reference answer the judge compares against (facts, not
    wording). ``criteria`` is what *this* case must satisfy, in plain language,
    added to the suite's rubric for this case alone. Either, both, or neither --
    a case with neither is judged on the rubric by itself.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True, serialize_by_alias=True)

    id: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    input: str = Field(min_length=1)
    expected: str | None = None
    criteria: str | None = None
    #: Deterministic checks every repeat's answer must pass (see
    #: :mod:`nimbus.evals.assertions`). ``assert`` is a Python keyword, hence
    #: the alias.
    assert_: list[Assertion] = Field(
        default_factory=list, alias="assert", max_length=MAX_CASE_ASSERTIONS
    )
    #: ``False`` skips the LLM judge for this case: it is scored 1.0 / 0.0 per
    #: repeat from its assertions alone.
    judge: bool = True
    #: A case a fallback must never regress on: if the baseline passes it and a
    #: candidate does not, the candidate is not ready, whatever its overall rate.
    critical: bool = False
    #: The kind of work this case is (one of the suite's ``categories``). Set,
    #: it is never sent to the judge to classify. See
    #: :mod:`nimbus.evals.categories`.
    category: str | None = Field(default=None, pattern=categories_module.CATEGORY_PATTERN)

    @field_validator("assert_", mode="before")
    @classmethod
    def _expand_shorthand(cls, value: object) -> object:
        if isinstance(value, list):
            return [expand_shorthand(entry) for entry in value]
        return value

    @model_validator(mode="after")
    def _something_scores_it(self) -> SuiteCase:
        if not self.judge and not self.assert_:
            raise ValueError("a case with `judge: false` needs at least one `assert` check")
        return self

    @model_serializer(mode="wrap")
    def _omit_defaults(self, handler: SerializerFunctionWrapHandler) -> dict:
        """Leave ``assert`` / ``judge`` / ``critical`` / ``category`` out when unset, so a
        suite without them serializes (and is stored) exactly as it did before they existed."""
        data = handler(self)
        if self.category is None:
            data.pop("category", None)
        if not self.critical:
            data.pop("critical", None)
        if not self.assert_:
            data.pop("assert", None)
            data.pop("assert_", None)
        if self.judge:
            data.pop("judge", None)
        return data


class Suite(BaseModel):
    """A named set of cases, run against one shared configuration."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    run_config: SuiteRunConfig
    cases: list[SuiteCase] = Field(min_length=1)
    #: How many times each case runs. More than one exposes a case that passes
    #: only some of the time; the case's score is the mean across repeats.
    repeats: int = Field(default=1, ge=1, le=MAX_SUITE_REPEATS)
    pass_threshold: float = Field(default=DEFAULT_PASS_THRESHOLD, ge=0.0, le=1.0)
    #: The fraction of cases (0-1) that must pass for ``nimbus eval --gate`` to
    #: succeed. Unset means every case. Read by the CLI's gate, not the engine.
    min_pass_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    #: Also have the judge score each judged case's own ``expected`` answer
    #: (which should pass) and an empty answer (which should not), to show
    #: whether the rubric and judge can tell them apart. Two extra judge calls
    #: per case; never changes a case's verdict. See ``docs/suites.md``.
    calibrate: bool = False
    #: Labels for the evaluations that run this suite (see :mod:`nimbus.evals.tags`).
    tags: tagging.Tags = Field(default_factory=list)
    #: The kinds of work the suite's cases are sorted into, for a per-category
    #: breakdown of the result. Unset means
    #: :data:`~nimbus.evals.categories.DEFAULT_CATEGORIES`.
    categories: list[str] | None = None
    #: Have the judge classify each case that has no ``category`` of its own:
    #: one judge call per such case per evaluation. ``False`` makes no calls;
    #: authors' categories still apply. See ``docs/suites.md``.
    classify: bool = True

    @model_serializer(mode="wrap")
    def _omit_unset_min_pass_rate(self, handler: SerializerFunctionWrapHandler) -> dict:
        """Leave ``min_pass_rate``, ``calibrate``, ``tags``, ``categories`` and ``classify``
        out when they are unset.

        ``Suite`` forbids unknown fields, and the CLI sends suites to stacks
        that may run older server code. An unset setting is the old behaviour,
        so not sending it keeps those stacks accepting the suite.
        """
        data = handler(self)
        if isinstance(data, dict) and data.get("min_pass_rate") is None:
            data.pop("min_pass_rate", None)
        if isinstance(data, dict) and not data.get("calibrate"):
            data.pop("calibrate", None)
        if isinstance(data, dict) and not data.get("tags"):
            data.pop("tags", None)
        if isinstance(data, dict) and data.get("categories") is None:
            data.pop("categories", None)
        # An explicit ``classify: true`` is kept: on a suite with no judged case it
        # opts in to classification (``categories.to_classify``), which the default
        # does not, and dropping it would lose that on the server's side.
        if (
            isinstance(data, dict)
            and data.get("classify") is True
            and "classify" not in self.model_fields_set
        ):
            data.pop("classify", None)
        return data

    @model_validator(mode="after")
    def _categories_are_valid(self) -> Suite:
        """A category list is 2-30 distinct names, and every case's category is on it."""
        if self.categories is not None:
            names = self.categories
            invalid = [
                name for name in names if not re.match(categories_module.CATEGORY_PATTERN, name)
            ]
            repeated = sorted({name for name in names if names.count(name) > 1})
            low, high = categories_module.MIN_CATEGORIES, categories_module.MAX_CATEGORIES
            problem = None
            if invalid:
                problem = (
                    "category names are lowercase letters, digits, '_' and '-' "
                    f"(at most 40); not: {', '.join(repr(name) for name in invalid)}"
                )
            elif repeated:
                problem = f"categories must be unique; repeated: {', '.join(repeated)}"
            elif not low <= len(names) <= high:
                problem = f"a suite lists {low} to {high} categories; this one lists {len(names)}"
            if problem is not None:
                raise BadRequestError(
                    f"Invalid suite categories: {problem}",
                    detail={"categories": names},
                    code="suite_invalid_categories",
                )
        allowed = categories_module.effective_categories(self)
        unknown = sorted(
            {case.category for case in self.cases if case.category and case.category not in allowed}
        )
        if unknown:
            raise BadRequestError(
                f"Case categories must be among the suite's categories ({', '.join(allowed)}); "
                f"not: {', '.join(unknown)}",
                detail={"unknown": unknown, "categories": allowed},
                code="suite_unknown_category",
            )
        return self

    @model_validator(mode="after")
    def _cases_are_distinct_and_bounded(self) -> Suite:
        counts = Counter(case.id for case in self.cases)
        duplicates = sorted(case_id for case_id, count in counts.items() if count > 1)
        if duplicates:
            raise BadRequestError(
                f"Case ids must be unique within a suite; repeated: {', '.join(duplicates)}",
                detail={"duplicates": duplicates},
                code="suite_duplicate_case",
            )
        if len(self.cases) > MAX_SUITE_CASES:
            raise BadRequestError(
                f"A suite may have at most {MAX_SUITE_CASES} cases; this one has {len(self.cases)}",
                detail={"cases": len(self.cases), "max_cases": MAX_SUITE_CASES},
                code="suite_too_large",
            )
        if self.planned_runs > MAX_SUITE_RUNS:
            raise BadRequestError(
                f"{len(self.cases)} cases x {self.repeats} repeats is {self.planned_runs} runs; "
                f"a suite may make at most {MAX_SUITE_RUNS}",
                detail={"runs": self.planned_runs, "max_runs": MAX_SUITE_RUNS},
                code="suite_too_large",
            )
        if self.planned_checks > MAX_SUITE_ASSERTION_CHECKS:
            raise BadRequestError(
                f"{self.planned_checks} assertion checks (each case's `assert` entries x "
                f"{self.repeats} repeats); a suite may make at most {MAX_SUITE_ASSERTION_CHECKS}",
                detail={
                    "checks": self.planned_checks,
                    "max_checks": MAX_SUITE_ASSERTION_CHECKS,
                },
                code="suite_too_large",
            )
        return self

    @property
    def planned_runs(self) -> int:
        return len(self.cases) * self.repeats

    @property
    def planned_classifications(self) -> int:
        """Judge calls spent classifying cases: one per case without a ``category``."""
        return len(categories_module.to_classify(self))

    @property
    def planned_checks(self) -> int:
        """Assertion verdicts the result will record: every check, on every repeat."""
        return sum(len(case.assert_) for case in self.cases) * self.repeats


class EvaluationRequest(BaseModel):
    """Body of ``POST /api/v1/evaluations``.

    ``kind="determinism"``
        Execute ``run_config`` ``n`` times and grade the batch for determinism.
    ``kind="grade"``
        Grade the already-stored runs named by ``run_ids``.
    ``kind="suite"``
        Run every case of ``suite`` (``repeats`` times each) and grade each
        answer against that case's expectations. See ``docs/suites.md``.

    Unknown fields are ignored (same policy as ``RunRequest``), and ``n`` is
    clamped into ``[2, 25]`` rather than rejected.
    """

    model_config = ConfigDict(extra="ignore")

    kind: Literal["determinism", "grade", "suite"]
    run_config: RunRequest | None = None
    suite: Suite | None = None
    n: int = DEFAULT_DETERMINISM_RUNS
    run_ids: list[str] = Field(default_factory=list)
    rubric: str | None = None
    grader: GraderConfig = Field(default_factory=GraderConfig)
    #: Further judges for a suite, beside ``grader``. Each grades every answer
    #: and a repeat's score is the mean of the judges that scored it, which
    #: dilutes one judge's bias (a model favouring its own family's answers, say).
    #: Empty means ``grader`` alone. A panel member with no ``system_prompt``
    #: uses ``grader``'s.
    panel: list[GraderConfig] = Field(default_factory=list, max_length=MAX_PANEL_JUDGES)
    #: Which lane executes this evaluation -- in-process ("local", the default)
    #: or the worker Lambda ("cloud"). See ``docs/cloud-evals.md``.
    execution: Literal["local", "cloud"] = "local"
    #: Which front door started it: the CLI, the web UI, or anything else
    #: calling the API directly. Descriptive only -- nothing branches on it --
    #: and stored with the evaluation so its history can say where it came from.
    source: Literal["cli", "ui", "api"] = "api"
    #: Who the server says this evaluation belongs to, and what it reserved
    #: against their spend window. Set from the verified token by
    #: :func:`nimbus.evals.admission.admit`, which overwrites anything a client
    #: sends; it only travels in a request so the cloud worker can settle it.
    principal: Principal | None = None
    #: Which arm of a comparison this suite evaluation is. Descriptive only; see
    #: :class:`ArmTag`. Suites only.
    arm: ArmTag | None = None
    #: What a fallback must meet, kept with the evaluation so a later comparison
    #: (the API, the web app) judges by the bar the suite's author set. It does
    #: not affect how this evaluation runs. Suites only.
    readiness: ReadinessBar | None = None
    #: Stop scheduling new runs once the estimated spend would pass this many
    #: USD; the evaluation still completes, with ``budget_exhausted: true``.
    #: See ``nimbus.evals.budget``.
    max_cost_usd: float | None = Field(default=None, gt=0)
    #: Labels to slice the history by. After validation this is the evaluation's
    #: whole set: these, then the suite's own ``tags``. See :mod:`nimbus.evals.tags`.
    tags: tagging.Tags = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_kind_requirements(self) -> EvaluationRequest:
        if self.kind == "determinism":
            if self.run_config is None:
                raise BadRequestError("run_config is required when kind is 'determinism'")
            # The runs are consumed internally, never streamed to a client.
            self.run_config = self.run_config.model_copy(update={"stream": False})
            self.n = max(MIN_RUNS, min(self.n, MAX_RUNS))
        elif self.kind == "suite":
            if self.suite is None:
                raise BadRequestError("suite is required when kind is 'suite'")
        elif not self.run_ids:
            raise BadRequestError("run_ids is required when kind is 'grade'")
        self._check_panel()
        self._check_arm()
        self._check_budget_is_enforceable()
        self._merge_suite_tags()
        return self

    def _merge_suite_tags(self) -> None:
        """The request's tags, then the suite's: the evaluation's whole set."""
        if self.suite is None or not self.suite.tags:
            return
        merged = tagging.dedupe([*self.tags, *self.suite.tags])
        if len(merged) > tagging.MAX_TAGS:
            raise BadRequestError(
                f"An evaluation may have at most {tagging.MAX_TAGS} tags; the request's and "
                f"the suite's together make {len(merged)}",
                detail={"tags": len(merged), "max_tags": tagging.MAX_TAGS},
                code="too_many_tags",
            )
        self.tags = merged

    def _check_arm(self) -> None:
        """An arm tag and a readiness bar describe suites; nothing else has arms."""
        if (self.arm is not None or self.readiness is not None) and self.kind != "suite":
            raise BadRequestError(
                f"arm and readiness describe a suite's place in a comparison; "
                f"they do nothing for kind {self.kind!r}",
                code="arm_requires_suite",
            )

    def _check_panel(self) -> None:
        """A panel grades a suite, and each judge is a different model."""
        if not self.panel:
            return
        if self.kind != "suite":
            raise BadRequestError(
                f"panel judges a suite's cases; it does nothing for kind {self.kind!r}",
                code="panel_requires_suite",
            )
        labels = [f"{judge.provider}:{judge.model_id}" for judge in (self.grader, *self.panel)]
        repeated = sorted({label for label in labels if labels.count(label) > 1})
        if repeated:
            raise BadRequestError(
                f"Every judge must be a different model; repeated: {', '.join(repeated)}",
                detail={"duplicates": repeated},
                code="panel_duplicate_judge",
            )

    def _check_budget_is_enforceable(self) -> None:
        """A budget needs a price: an unpriced model's spend cannot be counted."""
        config = self.suite.run_config if self.suite is not None else self.run_config
        if self.max_cost_usd is None or self.kind == "grade" or config is None:
            return
        if not pricing.is_priced(config.provider, config.model_id):
            raise BadRequestError(
                f"max_cost_usd needs a price for {config.model_id!r}, and there is none; "
                f"add one with {pricing.PRICING_FILE_ENV} (see docs/suites.md)",
                detail={"provider": config.provider, "model_id": config.model_id},
                code="budget_model_unpriced",
            )

    def stored_config(self) -> dict:
        """The ``config`` JSON persisted on the evaluation row."""
        config = {
            "kind": self.kind,
            "n": self.planned_runs,
            "run_config": self.run_config.model_dump() if self.run_config else None,
            "rubric": self.rubric,
            "grader": self.grader.model_dump(),
            "source": self.source,
        }
        if self.max_cost_usd is not None:
            config["max_cost_usd"] = self.max_cost_usd
        if self.tags:
            config["tags"] = list(self.tags)
        if self.principal is not None:
            config["user"] = self.principal.user
            if self.principal.email:
                config["user_email"] = self.principal.email
        if self.panel:
            config["panel"] = [judge.model_dump() for judge in self.panel]
        if self.arm is not None:
            config["arm"] = self.arm.stored()
        if self.readiness is not None:
            config["readiness"] = self.readiness.model_dump(exclude_none=True)
        if self.suite is not None:
            # The whole suite, so a stored evaluation says exactly what was tested.
            config["suite"] = self.suite.model_dump()
            config["run_config"] = config["suite"]["run_config"]
        return config

    @property
    def planned_runs(self) -> int:
        """How many runs this evaluation will report on."""
        if self.kind == "determinism":
            return self.n
        if self.kind == "suite":
            assert self.suite is not None
            return self.suite.planned_runs
        return len(self.run_ids)


class OptimizeSelectionCandidate(BaseModel):
    """One candidate case for budgeted selection (#117).

    Mirrors the candidate dict :func:`nimbus.evals.optimize_selection.select_budgeted_cases`
    takes: the case id, its tags (``category`` is the fallback label, as in
    #116), the per-run cost/runtime estimates (``None`` = unknown), and the
    historical regressions it catches (comparison ids from #116).
    """

    model_config = ConfigDict(extra="ignore")

    id: str
    tags: list[str] | None = None
    category: str | None = None
    cost_usd: float | None = None
    runtime_s: float | None = None
    detections: list[str] = Field(default_factory=list)


class OptimizeSelectionRequest(BaseModel):
    """Body of ``POST /api/v1/evaluations/optimize-selection`` (#117).

    The candidates come from the caller (#116's reliability analysis); the
    limits, pins and required tags are enforced together by
    :func:`nimbus.evals.optimize_selection.select_budgeted_cases`. Unknown
    fields are ignored, like ``EvaluationRequest``.
    """

    model_config = ConfigDict(extra="ignore")

    candidates: list[OptimizeSelectionCandidate] = Field(default_factory=list)
    max_cases: int | None = None
    max_cost_usd: float | None = None
    max_runtime_s: float | None = None
    pinned_ids: list[str] = Field(default_factory=list)
    required_tags: list[str] = Field(default_factory=list)
