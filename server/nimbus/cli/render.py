"""Turning engine and evaluation events into terminal output.

Two streams, always, and the split is the whole design:

**stdout carries the product** -- the model's text, a listing, a JSON document.
**stderr carries the progress** -- run ids, tool calls, token counts, grades.

That is what makes the obvious pipeline do the obvious thing::

    nimbus run -m <model> -p 'summarise this' > summary.txt

``summary.txt`` holds the answer and nothing else, while the operator still
watches tool calls and token counts scroll past on the terminal. ``--json``
moves the raw NDJSON events onto stdout instead, unchanged from what the API
streams, which is the seam every wrapper (scripts, an MCP server) should read.

Everything here is a pure function from one event to at most one line, so the
rendering is tested directly rather than through a captured terminal.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from nimbus.engine.events import (
    ErrorEvent,
    GuardrailTraceEvent,
    MetricsEvent,
    RunCompleteEvent,
    RunEvent,
    RunStartEvent,
    ToolResultEvent,
)

#: Prefix on every progress line, so stderr from a run is visually distinct
#: from whatever else is sharing the terminal and is trivial to grep away.
MARKER = "|"


def _line(text: str) -> str:
    return f"{MARKER} {text}"


def _count(value: int) -> str:
    """Thousands-separated, because six-figure token counts are unreadable raw."""
    return f"{value:,}"


def _duration(milliseconds: int) -> str:
    """``840ms`` under a second, ``12.4s`` above it."""
    if milliseconds < 1000:
        return f"{milliseconds}ms"
    return f"{milliseconds / 1000:.1f}s"


def _one_line(text: object, limit: int) -> str:
    """Collapse to a single line, then truncate.

    Judge reasoning arrives as a multi-line block. Printed raw it breaks out of
    the progress column and every line after the first loses its marker, so the
    summary stops being one grep-able line per fact.
    """
    collapsed = " ".join(str(text).split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1] + "…"


def run_progress_line(event: RunEvent) -> str | None:
    """The stderr progress line for one run event, or ``None`` if it has none.

    Text deltas deliberately return ``None``: they are the product and belong
    on stdout, which is the caller's job, not this function's.
    """
    match event:
        case RunStartEvent():
            return _line(f"run {event.run_id}  model={event.model_id}")
        case ToolResultEvent():
            return _line(_tool_summary(event))
        case MetricsEvent():
            return _line(
                f"tokens in={_count(event.input_tokens)} "
                f"out={_count(event.output_tokens)} "
                f"total={_count(event.total_tokens)}  "
                f"latency={_duration(event.latency_ms)}  "
                f"cycles={event.cycle_count}  "
                f"cost={usd(event.cost_usd)}"
            )
        case GuardrailTraceEvent():
            return _line("guardrail assessment recorded")
        case ErrorEvent():
            retryable = "  (retryable)" if event.retryable else ""
            return _line(f"error [{event.code}] {event.message}{retryable}")
        case RunCompleteEvent():
            return _line(f"{event.status}  run={event.run_id}")
        case _:
            return None


def _tool_summary(event: ToolResultEvent) -> str:
    """``tool <name> (<duration>)``, or the failure when the call errored."""
    head = f"tool {event.name} ({_duration(event.duration_ms)})"
    if event.error:
        return f"{head} failed: {event.error.get('message', 'unknown error')}"
    return head


def eval_progress_line(entry: dict[str, Any]) -> str | None:
    """The stderr progress line for one evaluation event.

    Takes the plain dict the engine's emitter seam publishes -- the same shape
    that goes to DynamoDB and down the NDJSON stream -- rather than a model, so
    the CLI reads exactly what every other consumer reads.
    """
    match entry.get("type"):
        case "eval_start":
            tags = entry.get("tags") or []
            return _line(
                f"evaluation {entry.get('evaluation_id', '')}  "
                f"kind={entry.get('kind', '')}  n={entry.get('n', 0)}"
                + (f"  tags={','.join(map(str, tags))}" if tags else "")
            )
        case "run_started":
            return _line(f"{_run_label(entry)} started")
        case "run_completed":
            return _line(_repeat_summary(entry))
        case "run_failed":
            return _line(f"{_run_label(entry)} failed: {_error_text(entry.get('error'))}")
        case "grading_started":
            return _line("grading")
        case "eval_complete":
            return _line(str(entry.get("status", "")))
        case _:
            return None


def _run_label(entry: dict[str, Any]) -> str:
    """``run 3``, or ``run 3 [refund-window]`` when the run answers a suite case."""
    label = f"run {entry.get('index', 0)}"
    case_id = entry.get("case_id")
    return f"{label} [{case_id}]" if case_id else label


def _repeat_summary(entry: dict[str, Any]) -> str:
    summary = entry.get("summary") or {}
    return (
        f"{_run_label(entry)} {entry.get('status', '')}  "
        f"id={entry.get('run_id', '')}  "
        f"{_count(summary.get('output_chars', 0))} chars, "
        f"{summary.get('tool_calls', 0)} tools, "
        f"{_duration(summary.get('duration_ms', 0))}"
    )


def _error_text(error: Any) -> str:
    if isinstance(error, dict):
        return str(error.get("message") or error.get("code") or error)
    return str(error)


def usd(value: Any) -> str:
    """An estimated cost for a human: ``~$0.0123``, or ``unknown`` when unpriced.

    A positive cost too small for four decimals reads ``<$0.0001``, never
    ``$0.0000``: it was not free, and zero means something else.
    """
    if not isinstance(value, int | float) or isinstance(value, bool):
        return "unknown"
    if 0 < value < 0.0001:
        return "<$0.0001"
    return f"~${value:.4f}" if value < 1 else f"~${value:,.2f}"


def cost_lines(result: dict[str, Any]) -> list[str]:
    """The spend summary of a result, plus a note when the budget stopped it."""
    cost = result.get("cost")
    if not isinstance(cost, dict):
        return []
    lines = [
        _line(
            f"cost {usd(cost.get('total_usd'))}  "
            f"(runs {usd(cost.get('runs_usd'))}, judge {usd(cost.get('judge_usd'))}; estimate)"
        )
    ]
    if result.get("budget_exhausted"):
        lines.append(
            _line(
                f"budget of {usd(cost.get('max_cost_usd'))} reached: "
                f"{result.get('skipped_runs', 0)} runs not started"
            )
        )
    return lines


def eval_result_lines(result: dict[str, Any] | None) -> list[str]:
    """The grade summary printed to stderr once an evaluation settles.

    The machine-readable result still goes to stdout as JSON; this is the
    human's two-line version of it.
    """
    if not result:
        return []
    if "cases" in result:
        return suite_result_lines(result)
    lines = [_line(f"grade {result.get('grade', '?')}  score={result.get('score', '?')}")]
    reasoning = result.get("reasoning")
    if reasoning:
        lines.append(_line(f"       {_one_line(reasoning, 160)}"))
    return lines + cost_lines(result)


#: How each suite-case status reads in the summary. Fixed width, so the scores
#: and ids line up and `grep FAIL` finds exactly the failures.
_CASE_LABELS = {
    "passed": "PASS",
    "failed": "FAIL",
    "error": "ERR ",
    "judge_error": "????",
}


def suite_result_lines(result: dict[str, Any]) -> list[str]:
    """A suite's summary: the totals, then one grep-able line per case.

    A passing case is one line. A case that did not pass also gets the judge's
    reason or the error, because "what went wrong" is the reason to look.
    """
    metrics = result.get("metrics") or {}
    lines = [
        _line(
            f"grade {result.get('grade') or '-'}  score={result.get('score')}  "
            f"{metrics.get('cases_passed', 0)}/{metrics.get('cases_total', 0)} cases passed"
        )
    ]
    for case in result.get("cases") or []:
        label = _CASE_LABELS.get(case.get("status", ""), "?   ")
        score = case.get("score")
        shown = f"{score:.2f}" if isinstance(score, int | float) else "  - "
        line = f"  {label}  {shown}  {case.get('id', '')}"
        tally = case.get("assertions") or {}
        failed_checks = _failed_assertion_lines(case)
        if failed_checks:
            line += f"  {tally.get('failed', len(failed_checks))} of {tally.get('total', '?')}"
            line += " assertion checks failed"
        elif case.get("status") == "failed" and case.get("reasoning"):
            line += f"  {_one_line(case['reasoning'], 120)}"
        elif case.get("error"):
            line += f"  {_one_line(_error_text(case['error']), 120)}"
        lines.append(_line(line))
        lines.extend(failed_checks)
    if result.get("judge_error"):
        lines.append(_line(f"judge error: {_one_line(result['judge_error'], 160)}"))
    return lines + category_lines(result) + calibration_lines(result) + cost_lines(result)


def _score(value: Any) -> str:
    return f"{value:.2f}" if isinstance(value, int | float) else "-"


def category_lines(result: dict[str, Any]) -> list[str]:
    """A suite's results by kind of work: one row per category, then what went unclassified.

    Nothing for a result from before categories existed, or with no case in any.
    """
    breakdown = result.get("categories") or []
    classification = result.get("classification") or {}
    lines: list[str] = []
    if breakdown:
        rows = []
        for entry in breakdown:
            rate = entry.get("pass_rate")
            passed = f"{entry.get('cases_passed', 0)}/{entry.get('cases', 0)}"
            if isinstance(rate, int | float):
                passed += f" ({rate:.0%})"
            rows.append([str(entry.get("category")), passed, _score(entry.get("mean_score"))])
        lines += [_line(row) for row in table(rows, ["CATEGORY", "PASSED", "SCORE"]).splitlines()]
    errors = classification.get("errors") or []
    if classification.get("uncategorized") and (breakdown or errors):
        note = f"{classification['uncategorized']} case(s) have no category"
        if errors:
            first = errors[0]
            message = _one_line(first.get("message"), 100)
            note += f"; classifying failed: {first.get('id')}: {message}"
        lines.append(_line(note))
    return lines


def calibration_lines(result: dict[str, Any]) -> list[str]:
    """A calibrated suite's judge check: the probe means, then each flagged probe.

    Nothing at all for a suite that did not ask for calibration.
    """
    calibration = result.get("calibration")
    if not isinstance(calibration, dict):
        return []

    def shown(score: Any) -> str:
        return f"{score:.2f}" if isinstance(score, int | float) else "-"

    flagged = calibration.get("flagged") or []
    lines = [
        _line(
            f"calibration  reference={shown(calibration.get('reference_mean'))}  "
            f"empty={shown(calibration.get('empty_mean'))}  "
            f"{len(flagged)} flagged"
        )
    ]
    reading = {
        "reference": "judge fails the case's own expected answer",
        "empty": "judge passes an empty answer",
    }
    for flag in flagged:
        why = reading.get(flag.get("probe"), str(flag.get("probe")))
        lines.append(_line(f"  FLAG  {shown(flag.get('score'))}  {flag.get('id', '')}  {why}"))
    return lines


def _failed_assertion_lines(case: dict[str, Any]) -> list[str]:
    """One line per assertion that failed on any repeat, under its case's line.

    A check that failed on several repeats is one line naming them (``repeats
    1, 3 of 3``) with the first failure's detail, rather than one line per
    repeat: the same broken check ten times over is one fact.
    """
    repeats = case.get("repeats") or []
    failures: dict[int, list[tuple[int, dict[str, Any]]]] = {}
    for number, repeat in enumerate(repeats, start=1):
        for position, check in enumerate(repeat.get("assertions") or []):
            if not check.get("passed"):
                failures.setdefault(position, []).append((number, check))
    lines = []
    for position in sorted(failures):
        hits = failures[position]
        first = hits[0][1]
        text = f"          x {first.get('type', '?')}"
        if len(repeats) > 1:
            numbers = ", ".join(str(number) for number, _check in hits)
            noun = "repeat" if len(hits) == 1 else "repeats"
            text += f" ({noun} {numbers} of {len(repeats)})"
        if first.get("detail"):
            text += f": {_one_line(first['detail'], 120)}"
        lines.append(_line(text))
    return lines


_VERDICT_LABELS = {"ready": "READY", "not_ready": "NOT READY", "inconclusive": "INCONCLUSIVE"}


def _names(ids: list[str], limit: int = 8) -> str:
    """Case ids for a line, shortened so a long list does not bury the rest."""
    shown = ", ".join(ids[:limit])
    return shown if len(ids) <= limit else f"{shown} (+{len(ids) - limit} more)"


def _effects_line(effects: dict[str, Any]) -> str:
    spread = {name: round(value * 100) for name, value in effects["spread"].items()}
    moves = ", ".join(f"{name} {points} points" for name, points in spread.items())
    dominant = effects["dominant"]
    verdict = (
        f"{dominant} matters more" if dominant else "neither clearly matters more than the other"
    )
    return f"effects: the pass rate moves by {moves}: {verdict}"


def comparison_lines(comparison: dict[str, Any]) -> list[str]:
    """A comparison for a human: one row per arm, best first, then what to make of it.

    Arms are listed in ranking order, arms with no result last. Without a
    baseline the rest is the winner (or the tie, which is what level quality is)
    and the cases the arms disagree on. With one, each other arm also gets its
    verdict and the reasons for it, the cases it broke and fixed, and what it
    changes; then which axis moves the score, and any warnings about how far to
    trust the result.
    """
    by_label = {arm["label"]: arm for arm in comparison["arms"]}
    ranked = [by_label[label] for label in comparison["ranking"]]
    unranked = [arm for arm in comparison["arms"] if arm["label"] not in comparison["ranking"]]
    baseline = comparison.get("baseline")
    show_latency = any(arm.get("latency_p95_ms") for arm in comparison["arms"])

    headers = ["MODEL", "PASSED", "SCORE"]
    if show_latency:
        headers.append("P95")
    headers.append("COST")
    if baseline:
        headers.append("VS BASELINE")

    rows: list[list[str]] = []
    for arm in ranked + unranked:
        label = f"{arm['label']} (baseline)" if arm["label"] == baseline else arm["label"]
        latency = _duration(arm["latency_p95_ms"]) if arm.get("latency_p95_ms") else "-"
        if arm["pass_rate"] is None:
            cells = [label, f"no result ({arm['status']})", "-"]
            cells += ["-"] if show_latency else []
            cells += ["-"]
        elif arm["label"] not in comparison["ranking"]:
            cells = [label, f"not ranked ({arm['status']})", "-"]
            cells += [latency] if show_latency else []
            cells += [usd(arm["cost_usd"])]
        else:
            passed = f"{arm['cases_passed']}/{arm['cases_total']} ({arm['pass_rate']:.0%})"
            score = "-" if arm["score"] is None else f"{arm['score']} {arm['grade'] or ''}".strip()
            cells = [label, passed, score]
            cells += [latency] if show_latency else []
            cells += [usd(arm["cost_usd"])]
        if baseline:
            vs = arm.get("vs_baseline")
            cells.append(
                "-"
                if arm["label"] == baseline
                else _VERDICT_LABELS.get((vs or {}).get("status"), "?")
            )
        rows.append(cells)
    lines = table(rows, headers).splitlines()

    if comparison["winner"]:
        lines.append(f"winner: {comparison['winner']}")
    elif comparison["tied"]:
        lines.append(f"tie at the top: {', '.join(comparison['tied'])}")
    if comparison["split_cases"]:
        lines.append(f"models disagree on: {', '.join(comparison['split_cases'])}")

    if baseline:
        for arm in comparison["arms"]:
            vs = arm.get("vs_baseline")
            if arm["label"] == baseline or vs is None:
                continue
            lines.append("")
            lines.append(f"{arm['label']}: {_VERDICT_LABELS[vs['status']]}")
            lines += [f"  - {reason}" for reason in vs["reasons"]]
            detail = []
            if vs["regressions"]:
                detail.append(f"broke: {_names(vs['regressions'])}")
            if vs["improvements"]:
                detail.append(f"fixed: {_names(vs['improvements'])}")
            if vs["changes"]:
                detail.append(f"changes: {', '.join(vs['changes'])}")
            if detail:
                lines.append("  " + "; ".join(detail))
            differing = len(vs["regressions"]) + len(vs["improvements"])
            if differing:
                lines.append(
                    f"  differs from the baseline on {differing} case(s); "
                    f"sign test p={vs['sign_test_p']:.2f}"
                )
    if comparison.get("effects"):
        lines.append("")
        lines.append(_effects_line(comparison["effects"]))
    lines += _comparison_category_lines(comparison, [arm["label"] for arm in ranked + unranked])
    for warning in comparison.get("warnings") or []:
        lines.append(f"warning: {warning['message']}")
    return [_line(line) if line else _line("") for line in lines]


def _comparison_category_lines(comparison: dict[str, Any], labels: list[str]) -> list[str]:
    """Each arm's pass rate per category, with the change from the baseline in points."""
    breakdown = comparison.get("categories") or []
    if not breakdown:
        return []
    rows = []
    for entry in breakdown:
        cells = [str(entry["category"]), str(entry["cases"])]
        for label in labels:
            figures = entry["arms"].get(label) or {}
            rate = figures.get("pass_rate")
            cell = "-" if rate is None else f"{rate:.0%}"
            delta = figures.get("pass_rate_delta")
            if isinstance(delta, int | float):
                cell += f" ({round(delta * 100):+d})"
            cells.append(cell)
        rows.append(cells)
    return ["", "by category (pass rate; change from the baseline in points):"] + table(
        rows, ["CATEGORY", "CASES", *labels]
    ).splitlines()


def _bench_rate(value: Any) -> str:
    """A rate from the benchmark report: a bare fraction, or a Wilson-interval object."""
    if isinstance(value, int | float) and not isinstance(value, bool):
        return f"{value:.0%}"
    if not isinstance(value, dict):
        return "-"
    rate = next((value[key] for key in ("rate", "value", "estimate") if key in value), None)
    if not isinstance(rate, int | float):
        return "-"
    text = f"{rate:.0%}"
    low = value.get("low", value.get("lower"))
    high = value.get("high", value.get("upper"))
    interval = value.get("interval")
    if low is None and isinstance(interval, list) and len(interval) == 2:
        low, high = interval
    if isinstance(low, int | float) and isinstance(high, int | float):
        text += f" ({low:.0%}-{high:.0%})"
    successes, trials = value.get("successes"), value.get("trials")
    if isinstance(successes, int) and isinstance(trials, int):
        text = f"{successes}/{trials} {text}"
    return text


def _bench_cost(entry: dict[str, Any]) -> str:
    """Cost per success; when not every decided job was costed, how many were."""
    if entry.get("cost_per_success") is not None:
        return usd(entry["cost_per_success"])
    coverage = entry.get("cost_coverage") or {}
    if isinstance(coverage.get("costed"), int) and isinstance(coverage.get("decided"), int):
        return f"- ({coverage['costed']}/{coverage['decided']} costed)"
    return "-"


def _pair_cost(pair: dict[str, Any]) -> str:
    """A pair's cost per success over the tasks both arms have costed."""
    cost = pair.get("cost_per_success")
    if not isinstance(cost, dict):
        return ""
    a, b = pair.get("a"), pair.get("b")
    return (
        f"; cost/success on {cost.get('tasks', 0)} common costed task(s): "
        f"{a} {usd(cost.get('a'))}, {b} {usd(cost.get('b'))}"
    )


def _pair_difference(pair: dict[str, Any]) -> str:
    """A pair's mean per-task pass-rate difference (a - b), with its bootstrap interval."""
    difference = pair.get("pass_rate_difference")
    if not isinstance(difference, dict) or not isinstance(difference.get("mean"), int | float):
        return ""
    text = f"; mean pass-rate difference {difference['mean'] * 100:+.0f} pts"
    interval = difference.get("interval")
    if isinstance(interval, list) and len(interval) == 2:
        text += f" ({interval[0] * 100:+.0f} to {interval[1] * 100:+.0f})"
    return text


def _bench_tool_errors(entry: dict[str, Any]) -> str:
    tools = entry.get("tool_error_rate")
    if not isinstance(tools, dict) or not isinstance(tools.get("rate"), int | float):
        return "-"
    return f"{tools.get('tool_errors', 0)}/{tools.get('tool_calls', 0)} {tools['rate']:.1%}"


def _bench_reviewer(entry: dict[str, Any]) -> str:
    """Who reviewed an arm's decided jobs, and how many of them it reviewed."""
    review = entry.get("review") or {}
    who = ",".join(review.get("reviewers") or review.get("models") or []) or "-"
    return f"{who} {review.get('reviewed', 0)}/{review.get('decided', 0)}"


def _bench_tokens(entry: dict[str, Any]) -> str:
    """Mean input/output/cached tokens of the credited step, ``-`` where unreported."""
    means = [
        entry.get(key)
        for key in ("mean_input_tokens", "mean_output_tokens", "mean_cached_input_tokens")
    ]
    return "/".join(f"{mean:,.0f}" if isinstance(mean, int | float) else "-" for mean in means)


def _bench_usage(entry: dict[str, Any]) -> list[str]:
    cost = entry.get("mean_cost_usd")
    return [
        _bench_tool_errors(entry),
        _bench_tokens(entry),
        usd(cost) if isinstance(cost, int | float) else "-",
        *(
            _duration(int(value)) if isinstance(value, int | float) else "-"
            for value in (entry.get("duration_ms_p50"), entry.get("duration_ms_p90"))
        ),
    ]


_IDENTITY = ("model", "model_family", "adapter", "effort")
_USAGE_HEADERS = ["TOOL ERRORS", "TOKENS IN/OUT/CACHED", "COST/JOB", "P50", "P90"]


_GRADED = ["SUCCESS", "MERGE READY"]


def _bench_rates(entry: dict[str, Any]) -> list[str]:
    return [_bench_rate(entry.get("success_rate")), _bench_rate(entry.get("merge_ready_rate"))]


def _bench_profile_lines(report: dict[str, Any], arms: list[str]) -> list[str]:
    """What ran and reviewed each arm and what it used; the same by model family; then
    success and merge-readiness by input size and by task tag. Each table only where the
    report carries it."""
    summary = report.get("summary") or {}
    lines: list[str] = []
    described = [arm for arm in arms if "model_family" in (summary.get(arm) or {})]
    if described:
        rows = [
            [
                arm,
                *(str(summary[arm].get(key) or "-") for key in _IDENTITY),
                _bench_reviewer(summary[arm]),
                *_bench_usage(summary[arm]),
            ]
            for arm in described
        ]
        headers = ["ARM", "MODEL", "FAMILY", "ADAPTER", "EFFORT", "REVIEWED BY"]
        lines += table(rows, headers + _USAGE_HEADERS).splitlines()
    families = report.get("families")
    if isinstance(families, dict) and families:
        rows = [
            [str(family), ",".join(entry.get("arms") or []), *_bench_rates(entry)]
            + _bench_usage(entry)
            for family, entry in families.items()
        ]
        lines += table(rows, ["FAMILY", "ARMS", *_GRADED, *_USAGE_HEADERS]).splitlines()
    rows = [
        [arm, str(bucket.get("bucket")), str(bucket.get("jobs")), *_bench_rates(bucket)]
        for arm in described
        for bucket in (summary[arm].get("input_size") or {}).get("buckets") or []
        if bucket.get("jobs")
    ]
    lines += table(rows, ["ARM", "INPUT TOKENS", "JOBS", *_GRADED]).splitlines()
    tags = report.get("tags")
    rows = [
        [str(tag), str(arm), str(entry.get("tasks", "-")), *_bench_rates(result)]
        for tag, entry in (tags.items() if isinstance(tags, dict) else [])
        for arm, result in (entry.get("arms") or {}).items()
    ]
    lines += table(rows, ["TAG", "ARM", "TASKS", *_GRADED]).splitlines()
    return lines + _bench_tier_lines(report)


#: How a tier's recommended arm was chosen, for a person.
_TIER_BASIS = {
    "cheapest_noninferior": "cheapest of {candidates}, each within {margin} of {best}",
    "best_none_noninferior": "best; no cheaper arm shown within {margin} of it",
    "best_too_few_cases": "best; too few tasks to show a cheaper arm within {margin}",
    "best_unpriced": "best; {candidates} within {margin} but not every step priced",
    "descriptive_only": "none; descriptive only ({issues})",
    "no_results": "no results yet",
}


def _bench_tier_lines(
    report: dict[str, Any],
    rates: Callable[[dict[str, Any]], list[str]] = _bench_rates,
    graded: list[str] = _GRADED,
) -> list[str]:
    """Each difficulty tier's rates per arm (``rates``, under the ``graded`` headers), then
    the arm each tier would route to."""
    tiers = report.get("tiers")
    if not isinstance(tiers, dict) or not tiers:
        return []
    rows = [
        [
            str(tier),
            str(arm),
            str(entry.get("tasks", "-")),
            *rates(result),
            _bench_cost(result),
        ]
        for tier, entry in tiers.items()
        for arm, result in (entry.get("arms") or {}).items()
    ]
    lines = table(rows, ["TIER", "ARM", "TASKS", *graded, "COST/SUCCESS"]).splitlines()
    for tier, entry in tiers.items():
        rec = entry.get("recommendation")
        if not isinstance(rec, dict):
            continue
        margin = rec.get("margin")
        basis = _TIER_BASIS.get(str(rec.get("basis")), str(rec.get("basis"))).format(
            candidates=", ".join(rec.get("candidates") or []),
            best=rec.get("best"),
            margin=f"{margin:.0%}" if isinstance(margin, int | float) else "the margin",
            issues="; ".join(rec.get("issues") or []) or "grading issues",
        )
        model = f" ({rec['model']})" if rec.get("model") else ""
        advisory = " (advisory)" if rec.get("advisory") else ""
        lines.append(f"route {tier} to {rec.get('arm') or '-'}{model}: {basis}{advisory}")
    return lines


def _interval(value: Any) -> str:
    return f" [{value[0]:.2f}, {value[1]:.2f}]" if isinstance(value, list | tuple) else ""


def _number(value: Any) -> str:
    return f"{value:.2f}" if isinstance(value, int | float) else "-"


def calibration_report_lines(report: dict[str, Any]) -> list[str]:
    """A judge calibration (``nimbus bench calibrate``) for a human (#95)."""
    judge = report.get("judge") or {}
    lines = [
        f"calibration {report.get('version')} (evidence {str(report.get('evidence_hash'))[:12]}): "
        f"judge {judge.get('model') or judge.get('agent') or 'unknown'}, "
        f"rubric v{report.get('rubric_version')}",
        f"{report.get('compared')} of {report.get('patches')} patches compared"
        + (f"; {report['human_ties']} tied among reviewers" if report.get("human_ties") else "")
        + (
            f"; {report['without_automated_call']} without an automated call"
            if report.get("without_automated_call")
            else ""
        ),
    ]
    for key, what in (
        ("other_judge", "from another judge, left out"),
        ("unshown_judge", "with no judge shown"),
        ("other_revision", "of another revision, left out"),
        ("unverified_revision", "with the reviewed head unverified"),
    ):
        if report.get(key):
            lines.append(f"{len(report[key])} automated call(s) {what}: {', '.join(report[key])}")
    reviewers = report.get("reviewers")
    if reviewers:
        lines.append(
            f"reviewers {' and '.join(reviewers['reviewers'])} on {reviewers['patches']} patches: "
            f"kappa {_number(reviewers.get('cohens_kappa'))}"
            f"{_interval(reviewers.get('kappa_interval'))}"
        )
    for name, split in (report.get("splits") or {}).items():
        if not split.get("patches"):
            lines.append(f"{name}: no patches")
            continue
        lines.append(
            f"{name}: {split['patches']} patches, agreement {_number(split.get('agreement'))}"
            f"{_interval(split.get('agreement_interval'))}, kappa "
            f"{_number(split.get('cohens_kappa'))}{_interval(split.get('kappa_interval'))}, "
            f"false approvals {split['false_approvals']} "
            f"({_number(split.get('false_approval_rate'))}), false rejections "
            f"{split['false_rejections']} ({_number(split.get('false_rejection_rate'))})"
        )
        for dimension, bias in (split.get("dimensions") or {}).items():
            lines.append(
                f"  {dimension}: bias {bias['bias']:+.2f}{_interval(bias.get('bias_interval'))}, "
                f"mean absolute error {bias['mean_absolute_error']:.2f}"
            )
    tuned = report.get("tuned")
    if tuned:
        weights = ", ".join(f"{k} {v:.1f}" for k, v in tuned["weights"].items())
        held = tuned.get("heldout") or {}
        lines.append(
            f"tuned on calibration: {weights}; ready at {tuned['threshold']:.2f} "
            f"(kappa {_number(tuned.get('calibration_kappa'))}); on held-out kappa "
            f"{_number(held.get('cohens_kappa'))}{_interval(held.get('kappa_interval'))}"
        )
        for split in ("calibration", "heldout"):
            left = (tuned.get(f"{split}_coverage") or {}).get("excluded")
            if left:
                lines.append(f"  {left} {split} patch(es) without a complete rubric not scored")
    lines.append(f"verdict: {report.get('verdict')}")
    lines += [f"  {reason}" for reason in report.get("reasons") or []]
    return lines


def _bench_ran_lines(report: dict[str, Any]) -> list[str]:
    """Whether each task's arms ran the same base commit and issue text (``ran``): one line
    when every task did, else a line for each task that did not."""
    tasks = [t for t in report.get("tasks") or [] if isinstance(t.get("ran"), dict)]
    if not tasks:
        return []
    off = [t for t in tasks if t["ran"].get("status") != "comparable"]
    if not off:
        return [f"ran: every task's arms ran the same base commit and issue text ({len(tasks)})"]
    lines = []
    for task in off:
        ran = task["ran"]
        status = ran.get("status")
        if status == "differs":
            bases = ", ".join(str(sha)[:12] for sha in ran.get("base_shas") or []) or "-"
            issues = len(ran.get("issue_fingerprints") or [])
            detail = f"differs: base {bases}; {issues} issue text(s); left out of the pairs"
        elif status == "unreported":
            detail = "unreported: a job did not say what it ran; left out of the pairs"
        else:
            detail = str(status or "pending")
        lines.append(f"ran: {task.get('task_id')} {detail}")
    return lines


def benchmark_report_lines(report: dict[str, Any]) -> list[str]:
    """A paired benchmark report (``GET /agent-jobs/benchmarks/{benchmark_id}``) for a human.

    One row per arm -- hidden-test pass, merge-ready, success, acceptance and CI rates --
    then what ran and
    reviewed each arm and what it used, the same by model family, rates by input size, by
    task tag and by tier (each where the report has it), each pair of arms on the tasks
    both decided (by each task's majority outcome when the benchmark repeats its tasks),
    whether each task's arms ran the same work, then the report's warnings.
    """
    summary = report.get("summary") or {}
    arms = list(report.get("arms") or summary)
    headers = ["ARM", "DONE", "HIDDEN TESTS", "MERGE READY", "SUCCESS", "ACCEPTANCE", "CI"]
    headers += ["ROUNDS", "COST/SUCCESS", "MEDIAN TIME"]
    rows: list[list[str]] = []
    for arm in arms:
        entry = summary.get(arm) or {}
        completed, pending = entry.get("completed") or 0, entry.get("pending") or 0
        rounds = entry.get("mean_rounds")
        duration = entry.get("median_duration_ms")
        rows.append(
            [
                arm,
                f"{completed}/{completed + pending}",
                _bench_rate(entry.get("hidden_test_pass_rate")),
                _bench_rate(entry.get("merge_ready_rate")),
                _bench_rate(entry.get("success_rate")),
                _bench_rate(entry.get("acceptance_met_rate")),
                _bench_rate(entry.get("ci_pass_rate")),
                "-" if not isinstance(rounds, int | float) else f"{rounds:.1f}",
                _bench_cost(entry),
                "-" if not isinstance(duration, int | float) else _duration(int(duration)),
            ]
        )
    lines = [f"benchmark {report.get('benchmark_id', '')}".rstrip()]
    if report.get("primary_metric"):
        lines.append(f"primary metric: {report['primary_metric']}")
    trials = report.get("trials")
    if isinstance(trials, int) and trials > 1:
        lines.append(f"{trials} trials of each task and arm; DONE and the rates count trials")
    lines += table(rows, headers).splitlines()
    lines += _bench_profile_lines(report, arms)
    for pair in report.get("pairs") or []:
        a, b = pair.get("a"), pair.get("b")
        p = pair.get("mcnemar_p")
        verdict = "distinguishable" if pair.get("distinguishable") else "not distinguishable"
        metric = f" on {pair['metric']}" if pair.get("metric") else ""
        lines.append(
            f"{a} vs {b}{metric}: {a} only {pair.get('a_only', 0)}, "
            f"{b} only {pair.get('b_only', 0)}, "
            f"both {pair.get('both', 0)}, neither {pair.get('neither', 0)}"
            + (f", tied {pair['ties']}" if pair.get("ties") else "")
            + (f", waiting {pair['pending_tasks']}" if pair.get("pending_tasks") else "")
            + (f"; McNemar p={p:.2f}" if isinstance(p, int | float) else "")
            + f" ({verdict})"
            + _pair_difference(pair)
            + _pair_cost(pair)
        )
    lines += _bench_ran_lines(report)
    for issue in report.get("grading_issues") or []:
        lines.append(f"grading: {issue}")
    for warning in report.get("warnings") or []:
        message = warning.get("message") if isinstance(warning, dict) else warning
        lines.append(f"warning: {message}")
    if report.get("truncated") and not report.get("warnings"):
        lines.append("warning: the window held more jobs than one report reads")
    return [_line(line) for line in lines]


def table(rows: list[list[str]], headers: list[str]) -> str:
    """A plain column-aligned table, no borders -- greppable and cut-friendly.

    Returns the empty string for no rows so a caller can print a "nothing here"
    line instead of a lone header.
    """
    if not rows:
        return ""
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))

    # The last column is never padded: trailing whitespace is noise in a pipe.
    def render(cells: list[str]) -> str:
        return "  ".join(
            cell.ljust(widths[index]) if index < len(cells) - 1 else cell
            for index, cell in enumerate(cells)
        )

    return "\n".join([render(headers)] + [render(row) for row in rows])


def dumps(value: Any) -> str:
    """Pretty JSON for stdout, with non-JSON values (datetimes) stringified."""
    return json.dumps(value, indent=2, default=str)
