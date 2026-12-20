"""What kind of work each suite case is: UI, algorithmic, agent, ...

A suite's pass rate says how good a model is on *these* cases. A breakdown by
the kind of work says *where*: "A wins on algorithmic cases but loses on UI".
Every case therefore ends up with at most one category from the suite's list.

Classify the task, not the answer
---------------------------------
A category is a property of the *case* -- its ``input``, and its ``expected``
answer and ``criteria`` when it has them -- never of a model's response. The
classifier is never shown a run's output, so every arm of a comparison sees the
same question and, normally, gets the same category: a per-category breakdown
compares like with like rather than rewarding an answer for looking like UI
work.

Author first
------------
A case whose author set ``category`` keeps it, and is never sent to the judge.
Only the rest are classified, once per case per evaluation (not per repeat, and
not per panel judge), by the primary grader's model through the same metered
judge factory as the grading itself, so the calls are counted in the
evaluation's judge spend. A suite with ``classify: false`` makes no calls at
all, and neither, unless it asks with ``classify: true``, does one whose every
case is ``judge: false``.

Failure policy
--------------
Classification is best-effort. A call that fails leaves that case without a
category and records why; it never fails the evaluation. An answer that is not
on the suite's list becomes ``other`` when the list has it, and no category
otherwise (recorded either way).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from nimbus.evals.judge import JudgeFactory, call_judge_factory

if TYPE_CHECKING:  # pragma: no cover - imports for annotations only
    from nimbus.evals.schemas import GraderConfig, Suite, SuiteCase

logger = logging.getLogger(__name__)

#: The categories a suite uses when it does not list its own.
DEFAULT_CATEGORIES: tuple[str, ...] = (
    "ui",
    "algorithmic",
    "agent",
    "api",
    "data",
    "writing",
    "reasoning",
    "other",
)
#: What each default category means, shown to the classifier. A suite's own
#: categories are shown by name alone: the author chose names that say it.
DEFAULT_DESCRIPTIONS: dict[str, str] = {
    "ui": "user interfaces: front-end components, layout, styling, accessibility, UX copy",
    "algorithmic": "algorithms and data structures: correctness, complexity, puzzles, maths",
    "agent": "multi-step tool use or planning: acting through tools, orchestration, workflows",
    "api": "services and integrations: HTTP/API design, SDK usage, backends, protocols",
    "data": "data work: SQL, parsing, transformation, analysis, schemas",
    "writing": "prose: summaries, explanations, documentation, rewriting, tone",
    "reasoning": "logic, judgement or knowledge questions with no code to write",
    "other": "none of the above",
}
#: An answer off the suite's list becomes this, when the list has it.
FALLBACK_CATEGORY = "other"
#: A category name: short, lowercase, URL- and label-safe.
CATEGORY_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,39}$"
MIN_CATEGORIES = 2
MAX_CATEGORIES = 30
#: Agent-loop turns one classification may take: the answer, plus one forced
#: retry when the model ends its turn without calling the answer tool. A model
#: that keeps calling something else stops here instead of looping.
MAX_CLASSIFICATION_TURNS = 3

CLASSIFY_SYSTEM_PROMPT = """You sort test cases for evaluating language models by \
the kind of work each one asks for. You are shown one test case: the task a model \
is given, and sometimes the reference answer or the criteria a good answer must \
meet. You are never shown a model's answer, and you must not guess at one: \
classify the TASK.

Choose exactly one category from the list you are given, spelled exactly as \
listed. Pick the category of the main work the task demands; when a task spans \
several, pick the one a reviewer would need the most expertise in to judge it. \
Keep the reason to one short sentence."""


class CaseCategory(BaseModel):
    """The classifier's structured answer for one case.

    Strands registers a structured-output model as a tool named after the
    class, which is how the fake judge recognises a classification call (see
    :class:`nimbus.evals.judge.FakeJudgeModel`).
    """

    category: str = Field(description="Exactly one category name from the list given.")
    reason: str = Field(default="", description="One short sentence: why this category.")


#: The structured-output tool a classification call asks the model to use.
CLASSIFICATION_TOOL_NAME = CaseCategory.__name__


def effective_categories(suite: Suite) -> list[str]:
    """The suite's own category list, else :data:`DEFAULT_CATEGORIES`."""
    return list(suite.categories) if suite.categories else list(DEFAULT_CATEGORIES)


def to_classify(suite: Suite) -> list[SuiteCase]:
    """The cases the judge will be asked to classify: those without a ``category``.

    None when the suite opts out with ``classify: false``. None either, by
    default, when no case goes to the judge at all (every case ``judge: false``):
    such a suite runs on its assertions alone and needs no judge model or
    credentials, and classifying would add both. Setting ``classify: true``
    explicitly classifies it anyway.
    """
    if not suite.classify:
        return []
    if all(not case.judge for case in suite.cases) and "classify" not in suite.model_fields_set:
        return []
    return [case for case in suite.cases if case.category is None]


def build_prompt(case: SuiteCase, categories: list[str]) -> str:
    """The classifier's prompt for one case. The case only: never an answer."""
    listed = "\n".join(
        f"- {name}: {DEFAULT_DESCRIPTIONS[name]}"
        if categories_are_default(categories) and name in DEFAULT_DESCRIPTIONS
        else f"- {name}"
        for name in categories
    )
    parts = [f"<Task>{case.input}</Task>"]
    if case.expected:
        parts.append(f"<ReferenceAnswer>{case.expected}</ReferenceAnswer>")
    if case.criteria:
        parts.append(f"<Criteria>{case.criteria}</Criteria>")
    parts.append(f"<Categories>\n{listed}\n</Categories>")
    return "\n".join(parts)


def categories_are_default(categories: list[str]) -> bool:
    return tuple(categories) == DEFAULT_CATEGORIES


def settle_answer(answer: str, categories: list[str]) -> tuple[str | None, str | None]:
    """``(category, note)`` for the classifier's raw answer.

    An answer on the list (ignoring case and surrounding space) is taken as is.
    Anything else becomes :data:`FALLBACK_CATEGORY` when the list has it, and no
    category otherwise; ``note`` then says what the judge actually answered.
    """
    cleaned = answer.strip().lower()
    if cleaned in categories:
        return cleaned, None
    note = f"the judge answered {answer.strip()[:60]!r}, which is not one of the suite's categories"
    if FALLBACK_CATEGORY in categories:
        return FALLBACK_CATEGORY, note
    return None, note


@dataclass
class Classification:
    """What the judge decided about the uncategorized cases of one evaluation."""

    model_id: str
    provider: str
    #: Case ids sent to the classifier, in suite order.
    requested: list[str] = field(default_factory=list)
    #: Per case id: the category the judge settled on.
    categories: dict[str, str] = field(default_factory=dict)
    #: Per case id: why the case has no judge category (a failed call, or an
    #: answer off a list without ``other``).
    errors: dict[str, str] = field(default_factory=dict)
    #: Per case id: an off-list answer that was mapped to ``other``.
    remapped: dict[str, str] = field(default_factory=dict)


async def classify_cases(
    cases: list[SuiteCase],
    *,
    categories: list[str],
    grader: GraderConfig,
    judge_factory: JudgeFactory,
    concurrency: int,
) -> Classification:
    """Classify each case with one call to ``grader``'s model; never raises.

    The model is built once, through ``judge_factory`` (the engine passes the
    metered one), and the calls run at most ``concurrency`` at a time.
    """
    classification = Classification(
        model_id=grader.model_id,
        provider=grader.provider,
        requested=[case.id for case in cases],
    )
    if not cases:
        return classification
    try:
        model = call_judge_factory(judge_factory, grader.model_id, grader.provider)
    except Exception as exc:  # best-effort: the cases just go uncategorized
        logger.warning("could not build the classifier: %s", exc, exc_info=True)
        message = str(exc) or exc.__class__.__name__
        classification.errors = {case.id: message for case in cases}
        return classification

    gate = asyncio.Semaphore(max(1, concurrency))

    async def one(case: SuiteCase) -> None:
        async with gate:
            try:
                answer = await _ask(model, case, categories)
            except Exception as exc:
                logger.warning("classifying case %s failed: %s", case.id, exc)
                classification.errors[case.id] = str(exc) or exc.__class__.__name__
                return
        category, note = settle_answer(answer.category, categories)
        if category is not None:
            classification.categories[case.id] = category
        if note is None:
            return
        if category is None:
            classification.errors[case.id] = note
        else:
            classification.remapped[case.id] = answer.category.strip()[:60]

    await asyncio.gather(*(one(case) for case in cases))
    return classification


async def _ask(model: Any, case: SuiteCase, categories: list[str]) -> CaseCategory:
    """One classification call. Raises when the model gave no usable answer."""
    # Imported here, as the grader's own judge agents are built by strands_evals.
    from strands import Agent

    agent = Agent(model=model, system_prompt=CLASSIFY_SYSTEM_PROMPT, callback_handler=None)
    result = await agent.invoke_async(
        build_prompt(case, categories),
        structured_output_model=CaseCategory,
        limits={"turns": MAX_CLASSIFICATION_TURNS},
    )
    answer = result.structured_output
    if not isinstance(answer, CaseCategory):
        raise RuntimeError("the judge gave no category")
    return answer
