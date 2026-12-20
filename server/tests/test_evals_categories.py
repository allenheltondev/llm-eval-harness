"""Case categories: the kind of work each suite case is, and results broken down by it.

The classifier is driven through the real engine and a real ``strands`` agent,
with the fake judge answering the classification's structured-output tool, so
the wiring (which cases are asked, with what prompt, through which factory) is
the real thing.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from nimbus.cli import commands, render
from nimbus.config import Settings
from nimbus.engine.fake_model import FakeModel, Text, ToolUseStep
from nimbus.errors import BadRequestError
from nimbus.evals import categories, cloud, compare, judge
from nimbus.evals import engine as evals_engine
from nimbus.evals.compare import Arm, build_comparison, suite_fingerprint
from nimbus.evals.judge import FakeJudgeModel, build_judge_model
from nimbus.evals.schemas import EvaluationRequest, GraderConfig, Suite, SuiteCase
from nimbus.store import db
from tests.test_evals_seam import Recorder, RecordingStore
from tests.test_evals_suite import AnswerBook

RUN_CONFIG = {"model_id": "fake.model", "system_prompt": "You are helpful."}
SORT = {
    "id": "sort",
    "input": "Write a function that sorts a list in O(n log n).",
    "expected": "A merge sort.",
    "criteria": "Must be O(n log n).",
}
BUTTON = {"id": "button", "input": "Style a primary button for a dark theme."}
ESSAY = {"id": "essay", "input": "Summarise this paragraph in one sentence."}


@pytest.fixture
def initialized_db(tmp_path):
    return db.init_db(str(tmp_path / "categories.db"))


def suite_spec(cases: list[dict[str, Any]], **fields: Any) -> dict[str, Any]:
    return {"name": "kinds", "run_config": RUN_CONFIG, "cases": cases, **fields}


def suite_request(cases: list[dict[str, Any]], **fields: Any) -> EvaluationRequest:
    return EvaluationRequest.model_validate({"kind": "suite", "suite": suite_spec(cases, **fields)})


def by_keyword(prompt: str) -> str:
    """A fake classifier that reads the task: what a real judge is asked to do."""
    task = prompt.split("</Task>")[0]
    if "button" in task:
        return "ui"
    if "sorts" in task:
        return "algorithmic"
    return "writing"


class CountingFactory:
    """A judge factory that hands out one judge and counts the builds."""

    def __init__(self, model: Any) -> None:
        self.model = model
        self.builds: list[tuple[str, str]] = []

    def __call__(self, model_id: str, provider: str = "bedrock") -> Any:
        self.builds.append((model_id, provider))
        return self.model


async def run(
    request: EvaluationRequest, judge_factory: Any, answers: dict[str, str] | None = None
) -> dict[str, Any]:
    recorder = Recorder()
    terminal = await evals_engine.execute_evaluation_with_seam(
        request,
        recorder.emit,
        RecordingStore("eval-categories"),
        recorder.cancelled,
        deps=evals_engine.EvalDeps(
            settings=Settings(),
            model_factory=AnswerBook(answers or {}),
            judge_factory=judge_factory,
        ),
    )
    return terminal


# --------------------------------------------------------------------------- #
# The suite file
# --------------------------------------------------------------------------- #


def test_unset_categories_and_classify_are_not_serialized():
    """Older stacks forbid unknown suite fields; unset settings must not be sent."""
    stored = suite_request([SORT]).stored_config()["suite"]
    assert "categories" not in stored
    assert "classify" not in stored
    assert "category" not in stored["cases"][0]


def test_set_categories_classify_and_a_case_category_are_serialized():
    request = suite_request(
        [{**SORT, "category": "algo"}, BUTTON], categories=["algo", "ui"], classify=False
    )
    stored = request.stored_config()["suite"]
    assert stored["categories"] == ["algo", "ui"]
    assert stored["classify"] is False
    assert stored["cases"][0]["category"] == "algo"
    assert Suite.model_validate(stored).cases[0].category == "algo"


@pytest.mark.parametrize(
    ("names", "needle"),
    [
        (["ui", "Bad Name"], "lowercase"),
        (["ui", "ui", "api"], "repeated: ui"),
        (["ui"], "2 to 30"),
        ([f"c{index}" for index in range(31)], "2 to 30"),
    ],
)
def test_a_bad_category_list_is_refused(names, needle):
    with pytest.raises(BadRequestError) as caught:
        suite_request([SORT], categories=names)
    assert caught.value.code == "suite_invalid_categories"
    assert needle in caught.value.message


def test_a_case_category_must_be_on_the_suites_list():
    with pytest.raises(BadRequestError) as caught:
        suite_request([{**SORT, "category": "algorithmic"}], categories=["ui", "api"])
    assert caught.value.code == "suite_unknown_category"
    assert caught.value.detail == {"unknown": ["algorithmic"], "categories": ["ui", "api"]}


def test_a_case_category_is_checked_against_the_default_list():
    assert suite_request([{**SORT, "category": "algorithmic"}]).suite.cases[0].category
    with pytest.raises(BadRequestError) as caught:
        suite_request([{**SORT, "category": "frontend"}])
    assert caught.value.code == "suite_unknown_category"


def test_planned_classifications_count_the_cases_without_a_category():
    assert suite_request([SORT, BUTTON]).suite.planned_classifications == 2
    assert suite_request([{**SORT, "category": "data"}, BUTTON]).suite.planned_classifications == 1
    assert suite_request([SORT, BUTTON], classify=False).suite.planned_classifications == 0


def test_an_assertion_only_suite_is_not_classified_unless_it_asks():
    checked = {**BUTTON, "judge": False, "assert": [{"contains": "css"}]}
    assert suite_request([checked]).suite.planned_classifications == 0
    assert suite_request([checked], classify=True).suite.planned_classifications == 1


@pytest.mark.parametrize(("fields", "planned"), [({"classify": True}, 1), ({}, 0)])
def test_an_assertion_only_suites_choice_survives_being_sent(fields, planned):
    """The CLI (``_remote_payload``) and the cloud lane (``worker_payload``) send
    ``model_dump()``; validated again on the other side, an explicit opt-in must
    still classify and the default must still not."""
    checked = {**BUTTON, "judge": False, "assert": [{"contains": "css"}]}
    request = suite_request([checked], **fields)
    assert request.suite.planned_classifications == planned
    sent = [
        request.model_dump(mode="json"),
        commands._remote_payload(request),
        cloud.worker_payload("eval-1", request)["request"],
    ]
    for body in sent:
        assert ("classify" in body["suite"]) is bool(fields)
        again = EvaluationRequest.model_validate(body)
        assert again.suite.planned_classifications == planned


def test_the_classification_tool_name_matches_the_answer_model():
    assert judge.CLASSIFICATION_TOOL_NAME == categories.CLASSIFICATION_TOOL_NAME


# --------------------------------------------------------------------------- #
# The classifier
# --------------------------------------------------------------------------- #


def test_the_prompt_shows_the_task_never_an_answer_and_explains_default_categories():
    prompt = categories.build_prompt(
        SuiteCase.model_validate(SORT), list(categories.DEFAULT_CATEGORIES)
    )
    assert "<Task>Write a function" in prompt
    assert "<ReferenceAnswer>A merge sort.</ReferenceAnswer>" in prompt
    assert "<Criteria>Must be O(n log n).</Criteria>" in prompt
    assert "- ui: user interfaces" in prompt
    assert "<Output>" not in prompt


def test_a_suites_own_categories_are_listed_by_name():
    prompt = categories.build_prompt(SuiteCase.model_validate(BUTTON), ["ui", "other"])
    assert "- ui\n- other\n" in prompt
    assert "Reference" not in prompt and "Criteria" not in prompt


@pytest.mark.parametrize(
    ("answer", "names", "settled"),
    [
        (" UI ", ["ui", "other"], ("ui", False)),
        ("frontend", ["ui", "other"], ("other", True)),
        ("frontend", ["ui", "api"], (None, True)),
    ],
)
def test_an_answer_off_the_list_becomes_other_or_nothing(answer, names, settled):
    category, note = categories.settle_answer(answer, names)
    assert (category, note is not None) == settled
    if note:
        assert "frontend" in note


async def test_classify_cases_records_remaps_and_off_list_errors():
    cases = [SuiteCase.model_validate(case) for case in (SORT, BUTTON)]

    def answer(prompt: str) -> str:
        return "frontend" if "button" in prompt else "algorithmic"

    with_other = await categories.classify_cases(
        cases,
        categories=["algorithmic", "other"],
        grader=GraderConfig(),
        judge_factory=lambda *_: FakeJudgeModel(category=answer),
        concurrency=1,
    )
    assert with_other.categories == {"sort": "algorithmic", "button": "other"}
    assert with_other.remapped == {"button": "frontend"}
    assert with_other.errors == {}

    without_other = await categories.classify_cases(
        cases,
        categories=["algorithmic", "ui"],
        grader=GraderConfig(),
        judge_factory=lambda *_: FakeJudgeModel(category=answer),
        concurrency=1,
    )
    assert without_other.categories == {"sort": "algorithmic"}
    assert "not one of the suite's categories" in without_other.errors["button"]


async def test_a_judge_that_never_answers_the_tool_leaves_the_case_uncategorized():
    """A plain text answer, even when forced, is a recorded error and never a hang."""
    cases = [SuiteCase.model_validate(SORT)]
    classification = await categories.classify_cases(
        cases,
        categories=list(categories.DEFAULT_CATEGORIES),
        grader=GraderConfig(),
        judge_factory=lambda *_: FakeModel(script=[Text("It is algorithmic.")]),
        concurrency=4,
    )
    assert classification.categories == {}
    assert classification.errors["sort"]


async def test_a_judge_that_calls_the_wrong_tool_stops_at_the_turn_limit():
    class WrongTool(FakeModel):
        def stream(self, *args, **kwargs):  # type: ignore[override]
            self._cursor = 0
            return super().stream(*args, **kwargs)

    model = WrongTool(script=[ToolUseStep("EvaluationOutput", {"score": 1})])
    classification = await categories.classify_cases(
        [SuiteCase.model_validate(SORT)],
        categories=list(categories.DEFAULT_CATEGORIES),
        grader=GraderConfig(),
        judge_factory=lambda *_: model,
        concurrency=1,
    )
    assert classification.errors == {"sort": "the judge gave no category"}
    assert len(model.calls) == categories.MAX_CLASSIFICATION_TURNS


async def test_a_judge_that_cannot_be_built_leaves_every_case_uncategorized():
    def broken(*_args):
        raise RuntimeError("no judge credentials")

    classification = await categories.classify_cases(
        [SuiteCase.model_validate(case) for case in (SORT, BUTTON)],
        categories=list(categories.DEFAULT_CATEGORIES),
        grader=GraderConfig(),
        judge_factory=broken,
        concurrency=1,
    )
    assert classification.errors == {
        "sort": "no judge credentials",
        "button": "no judge credentials",
    }


async def test_classifying_nothing_builds_nothing():
    def never(*_args):
        raise AssertionError("built a classifier for no cases")

    classification = await categories.classify_cases(
        [], categories=["a", "b"], grader=GraderConfig(), judge_factory=never, concurrency=1
    )
    assert classification.requested == []


def test_the_fake_settings_build_a_judge_that_classifies():
    model = build_judge_model("judge", Settings(fake_model=True))
    assert isinstance(model, FakeJudgeModel)
    assert model.category == judge.FAKE_CATEGORY


# --------------------------------------------------------------------------- #
# Through the engine
# --------------------------------------------------------------------------- #


async def test_the_judge_classifies_the_uncategorized_cases_once_each(initialized_db):
    model = FakeJudgeModel(score=0.9, category=by_keyword)
    factory = CountingFactory(model)
    request = suite_request([SORT, BUTTON, {**ESSAY, "category": "writing"}], repeats=3)

    terminal = await run(request, factory)

    result = terminal["result"]
    by_id = {case["id"]: case for case in result["cases"]}
    assert (by_id["sort"]["category"], by_id["sort"]["category_source"]) == (
        "algorithmic",
        "judge",
    )
    assert (by_id["button"]["category"], by_id["button"]["category_source"]) == ("ui", "judge")
    assert (by_id["essay"]["category"], by_id["essay"]["category_source"]) == (
        "writing",
        "author",
    )
    # One call per uncategorized case: not per repeat, and never the authored one.
    assert len(model.classification_calls) == 2
    assert not any("Summarise" in prompt for prompt in model.classification_calls)
    # The classifier is never shown an answer.
    assert not any("<Output>" in prompt for prompt in model.classification_calls)
    # In the suite's order, only categories with cases.
    assert result["categories"] == [
        {"category": "ui", "cases": 1, "cases_passed": 1, "pass_rate": 1.0, "mean_score": 0.9},
        {
            "category": "algorithmic",
            "cases": 1,
            "cases_passed": 1,
            "pass_rate": 1.0,
            "mean_score": 0.9,
        },
        {
            "category": "writing",
            "cases": 1,
            "cases_passed": 1,
            "pass_rate": 1.0,
            "mean_score": 0.9,
        },
    ]
    assert result["classification"] == {
        "enabled": True,
        "model_id": request.grader.model_id,
        "categories": list(categories.DEFAULT_CATEGORIES),
        "author": 1,
        "requested": 2,
        "classified": 2,
        "uncategorized": 0,
        "errors": [],
        "remapped": [],
    }


async def test_classification_spend_is_metered_with_the_judges(initialized_db):
    pricing_judge = FakeJudgeModel(category="data")
    request = suite_request([SORT, BUTTON])
    terminal = await run(request, CountingFactory(pricing_judge))
    tokens = terminal["result"]["cost"]["judge_tokens"]
    in_per_call, out_per_call = pricing_judge.usage_per_turn
    # Two grading calls and two classification calls, all counted.
    assert tokens["input_tokens"] == 4 * in_per_call
    assert tokens["output_tokens"] == 4 * out_per_call


async def test_a_suite_that_opts_out_makes_no_classification_calls(initialized_db):
    model = FakeJudgeModel(category=by_keyword)
    factory = CountingFactory(model)

    terminal = await run(
        suite_request([SORT, {**BUTTON, "category": "ui"}], classify=False), factory
    )

    assert model.classification_calls == []
    assert len(factory.builds) == 1  # the grading judge only
    result = terminal["result"]
    assert [case["category"] for case in result["cases"]] == [None, "ui"]
    assert [case["category_source"] for case in result["cases"]] == [None, "author"]
    assert result["classification"]["enabled"] is False
    assert result["classification"]["model_id"] is None
    assert result["classification"]["uncategorized"] == 1


async def test_a_fully_authored_suite_builds_no_classifier(initialized_db):
    model = FakeJudgeModel()
    factory = CountingFactory(model)
    await run(suite_request([{**SORT, "category": "algorithmic"}]), factory)
    assert len(factory.builds) == 1
    assert model.classification_calls == []


async def test_an_assertion_only_suite_never_builds_a_judge(initialized_db):
    def no_judge(*_args):
        raise AssertionError("an assertion-only suite built a judge")

    checked = {**BUTTON, "judge": False, "assert": [{"contains": "css"}]}
    terminal = await run(suite_request([checked]), no_judge, {BUTTON["input"]: "Use css."})
    result = terminal["result"]
    assert result["cases"][0]["status"] == "passed"
    assert result["categories"] == []
    assert result["classification"]["requested"] == 0


async def test_a_failed_classification_never_fails_the_evaluation(initialized_db):
    class GradesButCannotClassify(FakeJudgeModel):
        def _classify(self, messages):
            raise RuntimeError("classifier unavailable " + "x" * 3_000)

    factory = CountingFactory(GradesButCannotClassify(score=0.9))

    terminal = await run(suite_request([SORT, BUTTON]), factory)

    assert terminal["status"] == "completed"
    result = terminal["result"]
    assert all(case["status"] == "passed" for case in result["cases"])
    assert all(case["category"] is None for case in result["cases"])
    assert result["categories"] == []
    errors = result["classification"]["errors"]
    assert [entry["id"] for entry in errors] == ["sort", "button"]
    assert errors[0]["message"].startswith("classifier unavailable")
    assert len(errors[0]["message"]) < 1_100  # clipped like the judge's own prose
    assert result["classification"]["uncategorized"] == 2


def test_the_result_fits_its_budget_with_classification_errors():
    result = {
        "cases": [],
        "failed_runs": [],
        "classification": {"errors": [{"id": "a", "message": "y" * 200_000}]},
    }
    fitted = evals_engine._fit_suite_result(result)
    assert fitted["truncated"] is True
    assert len(json.dumps(fitted)) <= evals_engine.MAX_RESULT_BYTES


async def test_the_breakdown_counts_failures_and_unscored_cases(initialized_db):
    def judge_by_case(prompt: str) -> str:
        return "algorithmic"

    model = FakeJudgeModel(score=0.2, test_pass=False, category=judge_by_case)
    terminal = await run(
        suite_request([SORT, BUTTON], categories=["algorithmic", "other"]),
        CountingFactory(model),
    )
    assert terminal["result"]["categories"] == [
        {
            "category": "algorithmic",
            "cases": 2,
            "cases_passed": 0,
            "pass_rate": 0.0,
            "mean_score": 0.2,
        }
    ]


def test_a_category_with_no_scored_case_has_no_mean():
    suite = suite_request([{**SORT, "category": "data"}], classify=False).suite
    result = {
        "cases": [{"id": "sort", "passed": False, "score": None}],
    }
    evals_engine._categorize(result, suite, GraderConfig(), None)
    assert result["categories"][0]["mean_score"] is None


# --------------------------------------------------------------------------- #
# Comparisons
# --------------------------------------------------------------------------- #


def evaluation(
    eval_id: str,
    name: str,
    cases: list[tuple[str, str, float | None, str | None]],
    *,
    baseline: bool = False,
    authored: dict[str, str] | None = None,
    names: list[str] | None = None,
    status: str = "completed",
) -> dict[str, Any]:
    """A stored suite evaluation: ``cases`` are ``(id, status, score, judge category)``."""
    authored = authored or {}
    suite: dict[str, Any] = {
        "run_config": {"model_id": f"model-{name}"},
        "cases": [
            {
                "id": case_id,
                "input": f"q-{case_id}",
                **({"category": authored[case_id]} if case_id in authored else {}),
            }
            for case_id, *_ in cases
        ],
    }
    if names:
        suite["categories"] = names
    return {
        "id": eval_id,
        "kind": "suite",
        "status": status,
        "config": {
            "suite": suite,
            "arm": {"name": name, **({"baseline": True} if baseline else {})},
        },
        "result": {
            "metrics": {"pass_rate": 0.5, "cases_total": len(cases)},
            "suite": {"repeats": 3},
            "cases": [
                {
                    "id": case_id,
                    "status": state,
                    "score": score,
                    "category": authored.get(case_id, category),
                    "category_source": "author"
                    if case_id in authored
                    else ("judge" if category else None),
                }
                for case_id, state, score, category in cases
            ],
        },
    }


def test_a_comparison_settles_one_category_per_case_and_breaks_each_arm_down():
    base = evaluation(
        "e1",
        "base",
        [
            ("sort", "passed", 0.9, "algorithmic"),
            ("tree", "passed", 0.8, "algorithmic"),
            ("button", "passed", 0.9, "ui"),
        ],
        baseline=True,
    )
    cand = evaluation(
        "e2",
        "cand",
        [
            ("sort", "passed", 1.0, "algorithmic"),
            ("tree", "passed", 0.9, "algorithmic"),
            ("button", "failed", 0.3, "ui"),
        ],
    )

    comparison = build_comparison([base, cand])

    assert [row["category"] for row in comparison["cases"]] == ["algorithmic", "algorithmic", "ui"]
    assert comparison["categories"] == [
        {
            "category": "ui",
            "cases": 1,
            "arms": {
                "base": {"cases": 1, "cases_passed": 1, "pass_rate": 1.0, "mean_score": 0.9},
                "cand": {
                    "cases": 1,
                    "cases_passed": 0,
                    "pass_rate": 0.0,
                    "mean_score": 0.3,
                    "pass_rate_delta": -1.0,
                    "score_delta": -0.6,
                },
            },
        },
        {
            "category": "algorithmic",
            "cases": 2,
            "arms": {
                "base": {"cases": 2, "cases_passed": 2, "pass_rate": 1.0, "mean_score": 0.85},
                "cand": {
                    "cases": 2,
                    "cases_passed": 2,
                    "pass_rate": 1.0,
                    "mean_score": 0.95,
                    "pass_rate_delta": 0.0,
                    "score_delta": 0.1,
                },
            },
        },
    ]
    assert not any(w["code"] == "category_disagreement" for w in comparison["warnings"])


def test_disagreeing_arms_are_settled_by_author_then_baseline_then_majority():
    rows = [
        ("authored", "passed", 1.0, None),
        ("base-says", "passed", 1.0, "ui"),
        ("majority", "passed", 1.0, None),
        ("tie", "passed", 1.0, None),
        ("nobody", "passed", 1.0, None),
    ]
    base = evaluation("e1", "base", rows, baseline=True, authored={"authored": "data"})
    others = [
        evaluation(
            "e2",
            "b",
            [
                ("authored", "passed", 1.0, None),
                ("base-says", "passed", 1.0, "api"),
                ("majority", "passed", 1.0, "agent"),
                ("tie", "passed", 1.0, "writing"),
                ("nobody", "passed", 1.0, None),
            ],
            authored={"authored": "data"},
        ),
        evaluation(
            "e3",
            "c",
            [
                ("authored", "passed", 1.0, None),
                ("base-says", "passed", 1.0, "api"),
                ("majority", "passed", 1.0, "agent"),
                ("tie", "passed", 1.0, "ui"),
                ("nobody", "passed", 1.0, None),
            ],
            authored={"authored": "data"},
        ),
        evaluation(
            "e4",
            "d",
            [
                ("authored", "passed", 1.0, None),
                ("base-says", "passed", 1.0, "api"),
                ("majority", "passed", 1.0, "ui"),
                ("tie", "passed", 1.0, None),
                ("nobody", "passed", 1.0, None),
            ],
            authored={"authored": "data"},
        ),
    ]

    comparison = build_comparison([base, *others])

    settled = {row["id"]: row["category"] for row in comparison["cases"]}
    assert settled == {
        "authored": "data",
        "base-says": "ui",
        "majority": "agent",
        "tie": "ui",  # one each: the earlier in the suite's list
        "nobody": None,
    }
    warning = next(w for w in comparison["warnings"] if w["code"] == "category_disagreement")
    assert warning["cases"] == ["base-says", "majority", "tie"]
    assert "base-says, majority, tie" in warning["message"]


def test_without_a_baseline_there_are_no_deltas_and_unknown_categories_come_last():
    one = evaluation("e1", "one", [("a", "passed", 1.0, "zeta"), ("b", "failed", None, "ui")])
    two = evaluation("e2", "two", [("a", "failed", 0.1, "zeta"), ("b", "failed", None, "ui")])
    comparison = build_comparison([one, two])
    assert [entry["category"] for entry in comparison["categories"]] == ["ui", "zeta"]
    ui = comparison["categories"][0]["arms"]["one"]
    assert ui == {"cases": 1, "cases_passed": 0, "pass_rate": 0.0, "mean_score": None}


def test_an_arm_missing_a_case_and_an_unfinished_baseline():
    base = evaluation("e1", "base", [("a", "passed", 1.0, "ui")], baseline=True, status="error")
    cand = evaluation("e2", "cand", [("a", "passed", 1.0, "ui")])
    cand["result"]["cases"] = []
    comparison = build_comparison([base, cand])
    entry = comparison["categories"][0]["arms"]
    assert entry["cand"] == {"cases": 0, "cases_passed": 0, "pass_rate": None, "mean_score": None}
    assert "pass_rate_delta" not in entry["cand"]


def test_results_from_before_categories_compare_as_before():
    one = evaluation("e1", "one", [("a", "passed", 1.0, None)])
    two = evaluation("e2", "two", [("a", "passed", 1.0, None)])
    for entry in (one, two):
        for case in entry["result"]["cases"]:
            del case["category"], case["category_source"]
    comparison = build_comparison([one, two])
    assert comparison["categories"] == []
    assert comparison["cases"][0]["category"] is None


def test_a_suites_own_category_list_orders_the_breakdown():
    names = ["slow", "fast"]
    one = evaluation(
        "e1", "one", [("a", "passed", 1.0, "fast"), ("b", "passed", 1.0, "slow")], names=names
    )
    two = evaluation(
        "e2", "two", [("a", "passed", 1.0, "fast"), ("b", "passed", 1.0, "slow")], names=names
    )
    arm = compare.arm_from_evaluation(one)
    assert isinstance(arm, Arm) and arm.category_names == ("slow", "fast")
    comparison = build_comparison([one, two])
    assert [entry["category"] for entry in comparison["categories"]] == ["slow", "fast"]


def test_a_category_does_not_change_the_suites_fingerprint():
    plain = {"cases": [{"id": "a", "input": "q"}]}
    labelled = {"cases": [{"id": "a", "input": "q", "category": "ui"}]}
    assert suite_fingerprint(plain) == suite_fingerprint(labelled)


# --------------------------------------------------------------------------- #
# The CLI's rendering
# --------------------------------------------------------------------------- #


def test_a_suite_result_prints_a_table_by_category():
    result = {
        "grade": "B",
        "score": 80,
        "metrics": {"cases_passed": 2, "cases_total": 3},
        "cases": [],
        "categories": [
            {"category": "ui", "cases": 2, "cases_passed": 1, "pass_rate": 0.5, "mean_score": 0.6},
            {
                "category": "algorithmic",
                "cases": 1,
                "cases_passed": 1,
                "pass_rate": None,
                "mean_score": None,
            },
        ],
        "classification": {
            "uncategorized": 1,
            "errors": [{"id": "c", "message": "throttled\nby the provider"}],
        },
    }
    lines = render.suite_result_lines(result)
    text = "\n".join(lines)
    assert "CATEGORY" in text and "PASSED" in text
    assert any("ui" in line and "1/2 (50%)" in line and "0.60" in line for line in lines)
    assert any(
        "algorithmic" in line and "1/1" in line and line.rstrip().endswith("-") for line in lines
    )
    assert "1 case(s) have no category; classifying failed: c: throttled by the provider" in text


def test_a_suite_result_without_categories_prints_no_table():
    assert render.category_lines({"cases": []}) == []
    quiet = {"categories": [], "classification": {"uncategorized": 2, "errors": []}}
    assert render.category_lines(quiet) == []
    unclassified = {
        "categories": [{"category": "ui", "cases": 1, "cases_passed": 1, "pass_rate": 1.0}],
        "classification": {"uncategorized": 1, "errors": []},
    }
    assert render.category_lines(unclassified)[-1].endswith("1 case(s) have no category")


def test_a_comparison_prints_each_arms_pass_rate_per_category():
    base = evaluation(
        "e1", "base", [("a", "passed", 1.0, "ui"), ("b", "passed", 1.0, "data")], baseline=True
    )
    cand = evaluation("e2", "cand", [("a", "failed", 0.2, "ui"), ("b", "passed", 1.0, "data")])
    comparison = build_comparison([base, cand])
    comparison["categories"][1]["arms"]["cand"].update(pass_rate=None, pass_rate_delta=None)
    lines = render.comparison_lines(comparison)
    text = "\n".join(lines)
    assert "by category (pass rate; change from the baseline in points):" in text
    assert any("ui" in line and "100%" in line and "0% (-100)" in line for line in lines)
    assert any(line.split()[1:3] == ["data", "1"] and line.rstrip().endswith("-") for line in lines)


def test_a_comparison_without_categories_prints_no_category_table():
    one = evaluation("e1", "one", [("a", "passed", 1.0, None)])
    two = evaluation("e2", "two", [("a", "passed", 1.0, None)])
    assert "by category" not in "\n".join(render.comparison_lines(build_comparison([one, two])))
