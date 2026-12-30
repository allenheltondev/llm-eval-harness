"""Select compatible suite-evaluation history for suite optimization (#115).

Pure functions over stored evaluations (``EvaluationDetail`` dicts): no reads,
no model calls. The router lists history and hands it here, so the UI, the API
and any CLI caller mean the same thing by "compatible".

What compatible means
---------------------
A source suite is picked by name. Within the requested window, the *latest*
completed evaluation of that suite fixes the canonical definition -- the case
definitions, rubric and pass threshold optimization will reason about -- and
every other evaluation in the window is either compatible with that definition
or excluded with a reason. (There is no registry of "the current suite file"
for ordinary evaluations to consult; the newest run of the named suite is the
closest stored statement of what the suite now asks. An older definition is
therefore reported as incompatible, never silently merged.)

Case identity is the case ``id``: reordering cases changes nothing. A case
definition is everything that decides what a good answer is -- ``input``,
``expected``, ``criteria``, ``assert``, ``judge`` and ``critical`` -- but not
``category``, which only labels the question (the same rule as
:func:`nimbus.evals.compare.suite_fingerprint`). The rubric is the request's
``rubric`` (or the suite default when unset) plus the judge that applied it
(grader model, provider, system prompt, and panel): scores from a different
judge are not the same measurement. The run config (model, system prompt,
inference) is the *arm* and is expected to differ; ``repeats`` may differ too,
because repeats stay inside their own evaluation (below) and are never pooled.

Outcomes keep three things apart that a pass rate would blur:

* ``missing`` -- the case has no result in the evaluation at all;
* ``error`` -- the case did not produce a scored answer (``error``: no repeat
  ran; ``judge_error``: an answer went unjudged). The subtype is preserved;
* ``failed`` -- the case was scored and did not pass.

Repeats are reported per evaluation, in run order, exactly as stored. Paired
reference/candidate outcomes list each arm's per-evaluation case outcomes;
nothing averages repeats across evaluations, so a later backtest can weight
evaluations itself instead of inheriting a pooled number.

Restricted history: when the viewer is a signed-in user (``viewer_user``) and
an evaluation records a different owner (``config.user``, set from the token
at admission), it is excluded as ``restricted`` with no id or detail leaked.
Local history has no viewer and no owners, so nothing is restricted there.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from nimbus.errors import AppError
from nimbus.evals.rubrics import SUITE_RUBRIC, SUITE_SYSTEM_PROMPT

#: Exclusion reasons, in the order they are decided for one evaluation.
REASONS = (
    "restricted",
    "not_suite",
    "different_suite",
    "outside_window",
    "incomplete",
    "malformed",
    "incompatible_case_definition",
    "incompatible_rubric",
    "incompatible_threshold",
)

#: Case-definition fields: what decides a good answer. ``category`` is absent
#: on purpose (it labels the question); unknown fields are kept, so a field a
#: newer server adds still changes the definition instead of being ignored.
_LABEL_ONLY = frozenset({"category"})

#: How many stored runs :func:`comparisons` reads to say what cases cost and take.
MAX_USAGE_RUNS = 500


class OptimizeHistoryError(AppError):
    """A selection request that cannot be answered as asked, and why."""

    status_code = 400
    code = "optimize_history_failed"


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:16]


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _suite_of(evaluation: Mapping[str, Any]) -> Mapping[str, Any]:
    config = evaluation.get("config") or {}
    suite = config.get("suite") if isinstance(config, Mapping) else None
    return suite if isinstance(suite, Mapping) else {}


def arm_label(evaluation: Mapping[str, Any]) -> str:
    """The arm an evaluation ran as: its tag name, else ``provider:model_id``."""
    config = evaluation.get("config") or {}
    tag = config.get("arm") or {}
    if isinstance(tag, Mapping) and tag.get("name"):
        return str(tag["name"])
    run_config = _suite_of(evaluation).get("run_config") or config.get("run_config") or {}
    provider = run_config.get("provider") or "bedrock"
    model_id = run_config.get("model_id") or "unknown"
    return f"{provider}:{model_id}"


def case_definitions(suite: Mapping[str, Any]) -> dict[str, dict[str, Any]] | None:
    """Case definitions by stable id, or ``None`` when they cannot be read.

    ``None`` for a missing/empty case list, a case without an id, or a repeated
    id: identity is the whole basis of compatibility, so a suite whose cases
    cannot be told apart is malformed, not approximately compatible.
    """
    cases = suite.get("cases")
    if not isinstance(cases, list) or not cases:
        return None
    definitions: dict[str, dict[str, Any]] = {}
    for case in cases:
        if not isinstance(case, Mapping) or not case.get("id"):
            return None
        case_id = str(case["id"])
        if case_id in definitions:
            return None
        definitions[case_id] = {key: value for key, value in case.items() if key not in _LABEL_ONLY}
    return definitions


def _labelled_cases(evaluation: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The evaluation's cases by id, each with its tags and whether it is critical.

    A case's tag is its category: the author's, else the one the judge gave it in
    this evaluation (:mod:`nimbus.evals.categories`). A case with neither has none.
    """
    results = (evaluation.get("result") or {}).get("cases") or []
    judged = {case.get("id"): case.get("category") for case in results if isinstance(case, Mapping)}
    cases = []
    for case in sorted(_suite_of(evaluation)["cases"], key=lambda case: str(case["id"])):
        category = case.get("category") or judged.get(case["id"])
        cases.append(
            {
                "id": str(case["id"]),
                "tags": [category] if category else [],
                "critical": bool(case.get("critical")),
            }
        )
    return cases


def rubric_definition(evaluation: Mapping[str, Any]) -> dict[str, Any]:
    """What graded the evaluation: rubric text and the judge(s) that applied it."""
    config = evaluation.get("config") or {}

    def judge(raw: Any) -> dict[str, Any]:
        raw = raw if isinstance(raw, Mapping) else {}
        return {
            "provider": raw.get("provider") or "bedrock",
            "model_id": raw.get("model_id"),
            "system_prompt": raw.get("system_prompt") or SUITE_SYSTEM_PROMPT,
        }

    return {
        "rubric": config.get("rubric") or SUITE_RUBRIC,
        "grader": judge(config.get("grader")),
        "panel": [judge(entry) for entry in config.get("panel") or []],
    }


def definition_of(evaluation: Mapping[str, Any]) -> dict[str, Any] | None:
    """The comparable definition of one evaluation, or ``None`` when malformed."""
    suite = _suite_of(evaluation)
    cases = case_definitions(suite)
    if cases is None:
        return None
    threshold = suite.get("pass_threshold", 0.7)
    if not isinstance(threshold, int | float) or isinstance(threshold, bool):
        return None
    return {
        "cases": cases,
        "rubric": rubric_definition(evaluation),
        "pass_threshold": float(threshold),
    }


def _changed_cases(canonical: Mapping[str, Any], other: Mapping[str, Any]) -> list[str]:
    """Case ids added, removed or redefined between two definitions, sorted."""
    return sorted(
        case_id
        for case_id in set(canonical) | set(other)
        if canonical.get(case_id) != other.get(case_id)
    )


def _case_outcome(case_id: str, result_case: Mapping[str, Any] | None) -> dict[str, Any]:
    """One case's outcome in one evaluation: missing, error, failed or passed."""
    if result_case is None:
        return {
            "id": case_id,
            "outcome": "missing",
            "status": None,
            "score": None,
            "scores": [],
            "repeats": [],
            "run_ids": [],
        }
    status = result_case.get("status")
    if status in ("error", "judge_error"):
        outcome = "error"
    elif status == "passed":
        outcome = "passed"
    elif status == "failed":
        outcome = "failed"
    else:  # A status this version does not know is not a verdict either way.
        outcome = "error"
    return {
        "id": case_id,
        "outcome": outcome,
        "status": status,
        "score": result_case.get("score"),
        "scores": list(result_case.get("scores") or []),
        # Repeats stay with their evaluation, in run order, as stored.
        "repeats": list(result_case.get("repeats") or []),
        "run_ids": list(result_case.get("run_ids") or []),
        **({"error": result_case.get("error")} if result_case.get("error") else {}),
    }


def _compatible_entry(evaluation: Mapping[str, Any], case_ids: list[str]) -> dict[str, Any]:
    result = evaluation.get("result") or {}
    by_id: dict[str, Mapping[str, Any]] = {}
    extra: list[str] = []
    for case in result.get("cases") or []:
        if isinstance(case, Mapping) and case.get("id"):
            if str(case["id"]) in case_ids:
                by_id[str(case["id"])] = case
            else:
                extra.append(str(case["id"]))
    cases = [_case_outcome(case_id, by_id.get(case_id)) for case_id in case_ids]
    counts = {name: 0 for name in ("passed", "failed", "error", "missing")}
    for case in cases:
        counts[case["outcome"]] += 1
    suite = _suite_of(evaluation)
    entry: dict[str, Any] = {
        "evaluation_id": evaluation.get("id"),
        "ts": evaluation.get("ts"),
        "arm": arm_label(evaluation),
        "status": evaluation.get("status"),
        "repeats": suite.get("repeats", 1),
        "cases": cases,
        "counts": counts,
    }
    if extra:
        entry["warnings"] = [
            {
                "code": "result_cases_not_in_suite",
                "message": "The result names cases the suite does not define; "
                "they are not counted: " + ", ".join(sorted(extra)),
                "cases": sorted(extra),
            }
        ]
    return entry


def _paired(
    compatible: list[dict[str, Any]],
    case_ids: list[str],
    reference_arm: str,
    candidate_arm: str,
) -> dict[str, Any]:
    """Per-case outcomes for the two selected arms, repeats unpooled."""
    if reference_arm == candidate_arm:
        raise OptimizeHistoryError(
            "The reference and candidate arms must differ",
            detail={"arm": reference_arm},
            code="optimize_same_arm",
        )
    by_arm: dict[str, list[dict[str, Any]]] = {reference_arm: [], candidate_arm: []}
    for entry in compatible:
        if entry["arm"] in by_arm:
            by_arm[entry["arm"]].append(entry)
    for arm, entries in by_arm.items():
        if not entries:
            raise OptimizeHistoryError(
                f"No compatible evaluation ran as arm {arm!r} in this window",
                detail={"arm": arm, "arms": sorted({e["arm"] for e in compatible})},
                code="optimize_unknown_arm",
            )

    def outcomes(entries: list[dict[str, Any]], case_id: str) -> list[dict[str, Any]]:
        found = []
        for entry in entries:
            case = next(c for c in entry["cases"] if c["id"] == case_id)
            found.append({"evaluation_id": entry["evaluation_id"], **case})
        return found

    rows = []
    for case_id in case_ids:
        reference = outcomes(by_arm[reference_arm], case_id)
        candidate = outcomes(by_arm[candidate_arm], case_id)
        rows.append(
            {
                "id": case_id,
                "reference": reference,
                "candidate": candidate,
                # A pair is only decidable when each side has exactly one
                # evaluation and both produced a verdict for this case.
                "paired": len(reference) == 1
                and len(candidate) == 1
                and reference[0]["outcome"] in ("passed", "failed")
                and candidate[0]["outcome"] in ("passed", "failed"),
            }
        )
    return {
        "reference_arm": reference_arm,
        "candidate_arm": candidate_arm,
        "reference_evaluations": [e["evaluation_id"] for e in by_arm[reference_arm]],
        "candidate_evaluations": [e["evaluation_id"] for e in by_arm[candidate_arm]],
        "cases": rows,
        "paired_cases": sum(1 for row in rows if row["paired"]),
    }


def comparisons(
    preview: Mapping[str, Any],
    load_run: Callable[[str], Any | None],
    *,
    max_runs: int = MAX_USAGE_RUNS,
) -> list[dict[str, Any]]:
    """The two paired arms as comparisons to find regressions in (#116), newest first.

    One per candidate evaluation, and named by it: its outcomes beside those of the
    reference evaluation nearest to it in time (the earlier on a tie), which is the
    one it ran next to when a suite's arms are run together. A candidate that broke
    a case is then one regression, however many reference evaluations there are.

    ``usage`` is what each case takes when the candidate arm runs it at the source
    suite's repeats: the mean of the runs that answered, times the repeats.
    ``load_run`` returns a stored run, or ``None`` when it is gone. What no run
    recorded is ``None``, never ``0``. At most ``max_runs`` runs are read, whole
    evaluations at a time from the newest; the rest have no ``usage``.
    """
    paired, repeats = preview["paired"], preview["source"]["repeats"]
    by_arm: dict[str, list[dict[str, Any]]] = {}
    for entry in preview["compatible"]:  # oldest first
        by_arm.setdefault(entry["arm"], []).append(entry)

    found = []
    readable = max_runs
    for entry in reversed(by_arm[paired["candidate_arm"]]):
        ts = _parse_ts(entry["ts"])
        nearest = min(
            by_arm[paired["reference_arm"]], key=lambda other: abs(_parse_ts(other["ts"]) - ts)
        )
        usage: dict[str, dict[str, float | None]] = {}
        readable -= sum(len(case["run_ids"]) for case in entry["cases"])
        if readable >= 0:
            usage = {
                case["id"]: _usage(case["run_ids"], repeats, load_run) for case in entry["cases"]
            }
        found.append(
            {
                "id": entry["evaluation_id"],
                "reference_evaluation_id": nearest["evaluation_id"],
                "reference": _outcomes(nearest),
                "candidate": _outcomes(entry),
                "usage": usage,
            }
        )
    return found


def _outcomes(entry: Mapping[str, Any]) -> dict[str, str | None]:
    """Case id to outcome, with ``None`` for a case that has no result."""
    return {
        case["id"]: None if case["outcome"] == "missing" else case["outcome"]
        for case in entry["cases"]
    }


def _usage(
    run_ids: list[str], repeats: int, load_run: Callable[[str], Any | None]
) -> dict[str, float | None]:
    """What ``repeats`` runs like ``run_ids`` cost and take, or ``None`` where none says."""
    costs: list[float] = []
    seconds: list[float] = []
    for run in map(load_run, run_ids):
        metrics = (run.metrics if run is not None else None) or {}
        if metrics.get("cost_usd") is not None:
            costs.append(metrics["cost_usd"])
        # The model's own latency, plus its tool calls. Several providers report no
        # latency at all, which a run stores as 0: that is unknown, not instant.
        if metrics.get("latency_ms"):
            tools = sum(call.get("duration_ms") or 0 for call in run.tool_transcript or [])
            seconds.append((metrics["latency_ms"] + tools) / 1000)
    return {
        "cost_usd": sum(costs) / len(costs) * repeats if costs else None,
        "duration_s": sum(seconds) / len(seconds) * repeats if seconds else None,
    }


def select_compatible_history(
    evaluations: list[dict[str, Any]],
    *,
    suite_name: str,
    since: datetime | None = None,
    until: datetime | None = None,
    reference_arm: str | None = None,
    candidate_arm: str | None = None,
    viewer_user: str | None = None,
) -> dict[str, Any]:
    """Preview the compatible history of ``suite_name`` in ``[since, until]``.

    Returns ``source`` (the canonical definition, from the latest completed
    evaluation of the suite in the window; ``None`` when there is none),
    ``compatible`` evaluations with per-case outcomes, ``exclusions`` with a
    reason each, the ``arms`` present among the compatible evaluations, and --
    when both arms are named -- ``paired`` per-case outcomes for them.
    """
    if (reference_arm is None) != (candidate_arm is None):
        raise OptimizeHistoryError(
            "Select both a reference arm and a candidate arm, or neither",
            code="optimize_arm_selection_incomplete",
        )
    start = _parse_ts(since) if since is not None else None
    end = _parse_ts(until) if until is not None else None
    if start is not None and end is not None and start > end:
        raise OptimizeHistoryError(
            "`since` is after `until`",
            detail={"since": start.isoformat(), "until": end.isoformat()},
            code="optimize_window_inverted",
        )

    exclusions: list[dict[str, Any]] = []

    def exclude(evaluation: Mapping[str, Any], reason: str, message: str, **detail: Any) -> None:
        entry: dict[str, Any] = {
            "evaluation_id": evaluation.get("id"),
            "reason": reason,
            "message": message,
        }
        if detail:
            entry["detail"] = detail
        exclusions.append(entry)

    # First pass: everything decidable without the canonical definition.
    candidates: list[tuple[datetime, dict[str, Any], dict[str, Any]]] = []
    for evaluation in evaluations:
        config = evaluation.get("config") or {}
        owner = config.get("user") if isinstance(config, Mapping) else None
        if viewer_user is not None and owner is not None and owner != viewer_user:
            # No id, no suite, no dates: existence is all that is reported.
            exclusions.append(
                {
                    "evaluation_id": None,
                    "reason": "restricted",
                    "message": "Recorded by another user; its history is not shown.",
                }
            )
            continue
        if evaluation.get("kind") != "suite":
            exclude(evaluation, "not_suite", "Not a suite evaluation.")
            continue
        if _suite_of(evaluation).get("name") != suite_name:
            exclude(
                evaluation,
                "different_suite",
                f"Ran suite {_suite_of(evaluation).get('name')!r}, not {suite_name!r}.",
            )
            continue
        ts = _parse_ts(evaluation.get("ts"))
        if ts is None or (start is not None and ts < start) or (end is not None and ts > end):
            exclude(evaluation, "outside_window", "Outside the selected date window.")
            continue
        if evaluation.get("status") != "completed" or not evaluation.get("result"):
            exclude(
                evaluation,
                "incomplete",
                f"Evaluation is {evaluation.get('status')!r} with "
                + ("no result." if not evaluation.get("result") else "a partial result."),
            )
            continue
        definition = definition_of(evaluation)
        if definition is None:
            exclude(
                evaluation,
                "malformed",
                "The stored suite has no readable, uniquely identified cases.",
            )
            continue
        candidates.append((ts, evaluation, definition))

    compatible: list[dict[str, Any]] = []
    source: dict[str, Any] | None = None
    case_ids: list[str] = []
    if candidates:
        # The latest completed run states what the suite now asks.
        candidates.sort(key=lambda item: item[0])
        _, canonical_eval, canonical = candidates[-1]
        case_ids = sorted(canonical["cases"])
        source = {
            "suite_name": suite_name,
            "definition_fingerprint": _fingerprint(canonical),
            "case_ids": case_ids,
            "cases": _labelled_cases(canonical_eval),
            "repeats": _suite_of(canonical_eval).get("repeats", 1),
            "pass_threshold": canonical["pass_threshold"],
            "rubric_fingerprint": _fingerprint(canonical["rubric"]),
            "canonical_evaluation_id": canonical_eval.get("id"),
        }
        for _, evaluation, definition in candidates:
            changed = _changed_cases(canonical["cases"], definition["cases"])
            if changed:
                exclude(
                    evaluation,
                    "incompatible_case_definition",
                    "Case definitions differ from the source suite on: " + ", ".join(changed) + ".",
                    changed_cases=changed,
                )
            elif definition["rubric"] != canonical["rubric"]:
                exclude(
                    evaluation,
                    "incompatible_rubric",
                    "Graded under a different rubric or judge.",
                )
            elif definition["pass_threshold"] != canonical["pass_threshold"]:
                exclude(
                    evaluation,
                    "incompatible_threshold",
                    f"Pass threshold {definition['pass_threshold']} differs from "
                    f"the source suite's {canonical['pass_threshold']}.",
                )
            else:
                compatible.append(_compatible_entry(evaluation, case_ids))

    arms: dict[str, list[Any]] = {}
    for entry in compatible:
        arms.setdefault(entry["arm"], []).append(entry["evaluation_id"])

    result: dict[str, Any] = {
        "source": source,
        "window": {
            "since": start.isoformat() if start else None,
            "until": end.isoformat() if end else None,
        },
        "compatible": compatible,
        "exclusions": exclusions,
        "arms": [
            {"arm": arm, "evaluations": ids, "count": len(ids)} for arm, ids in sorted(arms.items())
        ],
    }
    if reference_arm is not None and candidate_arm is not None:
        result["paired"] = _paired(compatible, case_ids, reference_arm, candidate_arm)
    return result
