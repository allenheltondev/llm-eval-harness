"""Calibrate a benchmark's automated quality judgments against human review (#95).

A benchmark's judge (software-factory-cli #228) and its rubric decide whether a patch
is merge-ready and how good it is (:func:`nimbus.agentjobs.benchmark._grade`). Until
those calls are shown to agree with people reviewing the same patches, every quality
ranking and routing recommendation built on them is advisory. This module measures
that agreement.

**The dataset** is a versioned file of patches, each reviewed by one or more people who
saw the patch and the issue but not the model, the arm or any automated score (see
:func:`blind_packet`)::

    version: cal-2026-12-v1        # the dataset's own version, required
    judge: {agent: judge, model: gpt-5-codex}   # what made the automated calls
    rubric_version: 1              # the rubric those calls used (benchmark rubric v1)
    patches:
      - id: p01                    # a blind id, never the arm or model
        split: calibration         # or heldout: never used to tune anything
        job: updraft-prod#job_x    # the stored job its automated calls are read from
        automated: {ready: true, rubric: {implementation: 4, ...}}  # or given here
        human:
          - {reviewer: r1, ready: false, rubric: {implementation: 2, ...}, evidence: "..."}

**Provenance.** The dataset names the judge (agent and model) and the rubric version its
calls came from, and every automated call must show it came from that judge: a call
read from a stored job carries the job's judge step, and a call given in the file may
name its judge. A call from another judge is left out and keeps the verdict
``advisory``; so does one whose judge is not shown. Only a *completed judge review* is a
judge's call: the job's composite readiness (which a failed run, failing hidden tests
or failed verification also decide) is not. Each patch is a distinct job: a job named
twice, in one split or both, is refused -- and so is one *revision* named twice: each
patch names the immutable revision reviewed (``revision: {repository, head_sha}``), two
jobs that left the same head are one patch, and the review packet points reviewers at
that commit, never at a pull request that can still move. A stored job's repository must
match its patch's revision, and its head too where Updraft reports it
(the judge's review step's ``review.headSha``, never ``pr.headSha``); a head not
reported leaves the verdict ``advisory``. The report's
``evidence_hash`` covers the
dataset and every automated call it measured, so a stored job that changes later gives
another hash.

**Human consensus**: a patch is ready when most of its reviewers said so (a tie is
left out and counted); its rubric is the reviewers' mean per dimension. Reviewers'
agreement with each other is reported when two of them reviewed common patches.

**Judge vs people**, on each split: agreement with a Wilson interval; Cohen's kappa
with a seeded bootstrap 95% interval over patches; false approvals (judge ready,
people not) as a rate of the patches people blocked, and false rejections as a rate
of those people approved, each with a Wilson interval; and per rubric dimension the
mean bias (judge minus people, on the 0-4 scale) with a bootstrap interval and the
mean absolute error.

**Tuning** happens on the calibration split only: the rubric weights and readiness
threshold that best agree with people there (Cohen's kappa; a coarse grid, the
current weights winning ties). Every candidate is scored on the same patches -- those
whose automated rubric has every dimension -- so no weighting wins by leaving hard
patches out; how many were left out is reported. The tuned rule is then scored on the
held-out split's complete patches, which nothing was tuned on, beside the judge's own
calls.

**Credible** only on held-out evidence: at least :data:`MIN_HELDOUT` patches, kappa's
lower bound at least :data:`MIN_KAPPA_LOWER`, and the false-approval rate's upper
bound at most :data:`MAX_FALSE_APPROVAL_UPPER`. Otherwise the verdict is
``advisory``, with each reason.

The report carries the dataset's version and a hash of its content, the judge and the
rubric version, so a result is tied to exactly what was measured.

Run ``nimbus bench calibrate FILE`` (or ``python -m nimbus.agentjobs.calibration``).
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import random
import re
import statistics
import sys
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from nimbus.agentjobs.compare import wilson

#: The benchmark rubric (v1) and its weights in a quality score (benchmark._grade).
DIMENSIONS = ("implementation", "tests", "security", "conventions")
RUBRIC_V1_WEIGHTS = {"implementation": 10, "tests": 10, "security": 5, "conventions": 5}
SPLITS = ("calibration", "heldout")

#: What a credible calibration needs, on held-out patches.
MIN_HELDOUT = 30
MIN_KAPPA_LOWER = 0.6
MAX_FALSE_APPROVAL_UPPER = 0.2

BOOTSTRAP_RESAMPLES = 2000
BOOTSTRAP_SEED = 95
#: The weight grid tuning searches (each weight a multiple of this, summing to 1).
WEIGHT_STEP = 0.1
THRESHOLDS = tuple(round(0.5 + 0.05 * i, 2) for i in range(10))  # 0.50 .. 0.95


class CalibrationError(ValueError):
    """The dataset is not one this module can measure; the message says why."""


# --------------------------------------------------------------------------- #
# Agreement on two sets of binary labels
# --------------------------------------------------------------------------- #


def kappa(pairs: list[tuple[bool, bool]]) -> float | None:
    """Cohen's kappa of ``(reference, rater)`` pairs; ``None`` when chance agreement is
    total (every label the same), where kappa is undefined."""
    n = len(pairs)
    if not n:
        return None
    observed = sum(a == b for a, b in pairs) / n
    a = sum(r for r, _ in pairs) / n
    b = sum(j for _, j in pairs) / n
    expected = a * b + (1 - a) * (1 - b)
    return None if expected == 1 else (observed - expected) / (1 - expected)


def _bootstrap(
    values: list[Any],
    statistic: Callable[[list[Any]], float | None],
    *,
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
) -> tuple[float, float] | None:
    """A percentile-bootstrap 95% interval of ``statistic`` over ``values``, resampling
    them (patches) with a seeded generator; resamples where it is undefined are skipped.
    ``None`` with fewer than two values or too few defined resamples."""
    if len(values) < 2:
        return None
    rng = random.Random(seed)
    found = sorted(
        s
        for _ in range(resamples)
        if (s := statistic(rng.choices(values, k=len(values)))) is not None
    )
    if len(found) < resamples // 2:
        return None
    return found[math.floor(0.025 * len(found))], found[math.ceil(0.975 * len(found)) - 1]


def binary_agreement(pairs: list[tuple[bool, bool]]) -> dict[str, Any]:
    """How a rater's ready/blocked calls agree with the reference's on the same patches."""
    n = len(pairs)
    matches = sum(a == b for a, b in pairs)
    approved = [j for r, j in pairs if r]
    blocked = [j for r, j in pairs if not r]
    false_approvals = sum(blocked)
    false_rejections = sum(not j for j in approved)
    return {
        "patches": n,
        "agreement": matches / n if n else None,
        "agreement_interval": wilson(matches, n),
        "cohens_kappa": kappa(pairs),
        "kappa_interval": _bootstrap(pairs, kappa),
        "false_approvals": false_approvals,
        "false_approval_rate": false_approvals / len(blocked) if blocked else None,
        "false_approval_interval": wilson(false_approvals, len(blocked)),
        "false_rejections": false_rejections,
        "false_rejection_rate": false_rejections / len(approved) if approved else None,
        "false_rejection_interval": wilson(false_rejections, len(approved)),
    }


def agreement(reference: Mapping[str, bool], judge: Mapping[str, bool]) -> dict:
    """Two raters' ready/blocked labels on the same patches (by id): the simple form."""
    if not reference or set(reference) != set(judge):
        raise ValueError("Provide the same nonempty set of patch IDs for both raters")
    if any(type(v) is not bool for labels in (reference, judge) for v in labels.values()):
        raise ValueError("Each label must be true (ready) or false (blocked)")
    ids = sorted(reference)
    found = binary_agreement([(reference[k], judge[k]) for k in ids])
    return {
        "patches": found["patches"],
        "agreement": found["agreement"],
        "interval": found["agreement_interval"],
        "cohens_kappa": found["cohens_kappa"],
        "false_approvals": found["false_approvals"],
        "false_rejections": found["false_rejections"],
        "disagreements": [k for k in ids if reference[k] != judge[k]],
    }


# --------------------------------------------------------------------------- #
# The dataset
# --------------------------------------------------------------------------- #


def _rubric(raw: Any, where: str, problems: list[str]) -> dict[str, float] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) - set(DIMENSIONS):
        problems.append(f"{where}: a mapping of {', '.join(DIMENSIONS)} to 0-4")
        return None
    out = {}
    for name, score in raw.items():
        if isinstance(score, bool) or not isinstance(score, int | float) or not 0 <= score <= 4:
            problems.append(f"{where}.{name}: a score from 0 to 4")
            continue
        out[name] = float(score)
    return out


def _judge(raw: Any) -> dict[str, str] | None:
    if (
        isinstance(raw, dict)
        and isinstance(raw.get("agent"), str)
        and raw["agent"]
        and isinstance(raw.get("model"), str)
        and raw["model"]
    ):
        return {"agent": raw["agent"], "model": raw["model"]}
    return None


_REPOSITORY = re.compile(r"^[\w.-]{1,100}/[\w.-]{1,100}$")
_SHA = re.compile(r"^[0-9a-f]{40}$")


def _revision(raw: Any) -> dict[str, str] | None:
    if (
        isinstance(raw, dict)
        and isinstance(raw.get("repository"), str)
        and _REPOSITORY.match(raw["repository"])
        and isinstance(raw.get("head_sha"), str)
        and _SHA.match(raw["head_sha"])
    ):
        return {"repository": raw["repository"], "head_sha": raw["head_sha"]}
    return None


#: The rubric versions this module can measure: the benchmark rubric v1 (DIMENSIONS).
RUBRIC_VERSIONS = (1,)


def parse_dataset(spec: Any, *, reviewed: bool = True) -> dict[str, Any]:
    """Check a calibration dataset, collecting every problem before giving up.

    ``reviewed=False`` checks a dataset still waiting for its reviews (for a blind
    packet): a patch may have none yet.
    """
    if not isinstance(spec, dict):
        raise CalibrationError("expected a mapping at the top level")
    problems: list[str] = []
    version = spec.get("version")
    if not isinstance(version, str) or not version.strip():
        problems.append("version: the dataset's own version, e.g. cal-2026-12-v1")
    judge = _judge(spec.get("judge"))
    if judge is None:
        problems.append("judge: {agent, model}: the judge the automated calls must come from")
    rubric_version = spec.get("rubric_version")
    if type(rubric_version) is not int or rubric_version not in RUBRIC_VERSIONS:
        problems.append(
            "rubric_version: the rubric those calls used; only 1 (benchmark rubric v1) is supported"
        )
    patches_in = spec.get("patches")
    if not isinstance(patches_in, list) or not patches_in:
        problems.append("patches: a nonempty list")
        patches_in = []
    patches: list[dict[str, Any]] = []
    seen: set[str] = set()
    jobs_seen: set[str] = set()
    revisions_seen: dict[tuple[str, str], str] = {}
    for index, raw in enumerate(patches_in):
        where = f"patches[{index}]"
        if not isinstance(raw, dict):
            problems.append(f"{where}: a mapping")
            continue
        patch_id = raw.get("id")
        if not isinstance(patch_id, str) or not patch_id:
            problems.append(f"{where}.id: a blind patch id")
        elif patch_id in seen:
            problems.append(f"{where}.id: duplicate id {patch_id!r}")
        else:
            seen.add(patch_id)
        split = raw.get("split")
        if split not in SPLITS:
            problems.append(f"{where}.split: one of {', '.join(SPLITS)}")
        automated = raw.get("automated")
        if automated is not None:
            if not isinstance(automated, dict) or type(automated.get("ready")) is not bool:
                problems.append(f"{where}.automated: {{ready: true|false, rubric: ...}}")
                automated = None
            else:
                automated = {
                    "ready": automated["ready"],
                    "rubric": _rubric(
                        automated.get("rubric"), f"{where}.automated.rubric", problems
                    ),
                    "judge": _judge(automated.get("judge")),
                }
        job = raw.get("job")
        if automated is None and not (isinstance(job, str) and job):
            problems.append(f"{where}: give `job` (a stored job id) or `automated`")
        if isinstance(job, str) and job:
            # One job is one patch: named twice, it would count twice, or in both splits.
            if job in jobs_seen:
                problems.append(f"{where}.job: job {job!r} is already another patch")
            jobs_seen.add(job)
        revision = _revision(raw.get("revision"))
        if revision is None:
            problems.append(
                f"{where}.revision: {{repository: owner/name, head_sha: <40-hex>}}: "
                "the immutable revision reviewed"
            )
        else:
            key = (revision["repository"].lower(), revision["head_sha"])
            if key in revisions_seen:
                problems.append(
                    f"{where}.revision: the same revision as patch {revisions_seen[key]!r}; "
                    "one revision is one patch"
                )
            revisions_seen.setdefault(key, str(patch_id))
        human_in = raw.get("human")
        if human_in is None and not reviewed:
            human_in = []
        if not isinstance(human_in, list) or (reviewed and not human_in):
            problems.append(f"{where}.human: a nonempty list of reviews")
            human_in = []
        human = []
        for r, review in enumerate(human_in):
            at = f"{where}.human[{r}]"
            if not isinstance(review, dict) or type(review.get("ready")) is not bool:
                problems.append(f"{at}: {{reviewer, ready: true|false, rubric, evidence}}")
                continue
            reviewer = review.get("reviewer")
            if not isinstance(reviewer, str) or not reviewer:
                problems.append(f"{at}.reviewer: who reviewed it (a pseudonym is fine)")
                continue
            human.append(
                {
                    "reviewer": reviewer,
                    "ready": review["ready"],
                    "rubric": _rubric(review.get("rubric"), f"{at}.rubric", problems),
                    "evidence": review.get("evidence"),
                }
            )
        if len({h["reviewer"] for h in human}) != len(human):
            problems.append(f"{where}.human: one review per reviewer")
        patches.append(
            {
                "id": patch_id,
                "split": split,
                "job": job,
                "revision": revision,
                "automated": automated,
                "human": human,
            }
        )
    if problems:
        raise CalibrationError("; ".join(problems))
    return {
        "version": version,
        "judge": judge,
        "rubric_version": rubric_version,
        "patches": patches,
        # What exactly was measured: the dataset as given, canonically.
        "dataset_hash": hashlib.sha256(
            json.dumps(spec, sort_keys=True, default=str).encode()
        ).hexdigest(),
    }


def blind_packet(
    dataset: Mapping[str, Any], jobs: Mapping[str, Mapping[str, Any]], *, seed: int = BOOTSTRAP_SEED
) -> list[dict[str, Any]]:
    """What reviewers see: per patch only its blind id, the issue, and the immutable
    revision to review (repository and head commit, and a link to that commit) -- never
    the arm, agent, model, judge or any automated score -- in a seeded random order (not
    the dataset's, which may follow arms), with blank fields to fill. The pull request is
    context only: it may have moved since, the revision has not."""
    packet = []
    for patch in dataset["patches"]:
        job = jobs.get(patch["id"]) or {}
        revision = patch["revision"]
        packet.append(
            {
                "id": patch["id"],
                "revision": dict(revision),
                "commit_url": f"https://github.com/{revision['repository']}/commit/{revision['head_sha']}",
                "issue": job.get("issue"),
                "pull_request_context": (job.get("pr") or {}).get("url"),
                "review": {
                    "reviewer": None,
                    "ready": None,
                    "rubric": dict.fromkeys(DIMENSIONS),
                    "evidence": None,
                },
            }
        )
    random.Random(seed).shuffle(packet)
    return packet


def automated_from_job(job: Mapping[str, Any]) -> dict[str, Any] | None:
    """A stored job's judge call: whether its completed review found the patch ready to
    merge, its rubric, and the judge who made it. ``None`` without a completed review --
    no judge, or a judge whose run failed -- however the job's composite readiness went:
    a failed run, failing hidden tests or failed verification are not a judge's call.

    The call is one review step's own record (``step.review``, #111): the last ``review``
    step on the job's pull request with a recorded verdict gives the verdict, the judge,
    the head it reviewed and its rubric, together -- a step without a rubric makes a call
    without one (``quality.rubric`` is not used). A later review that may be on that pull
    request but recorded no verdict leaves the head unverified. Without any step's
    ``review`` (older events, or a run that recorded no verdict) the call keeps
    ``loop.verdict`` and ``quality.rubric`` with an unverified head: ``pr.headSha`` may be
    another push's, and the loop verdict another pull request's."""
    from nimbus.agentjobs.benchmark import _judge_failed, _judge_step, case_result

    steps = [s for s in job.get("steps") or [] if isinstance(s, Mapping)]
    reviews = [s for s in steps if s.get("kind") == "review"]
    pr = job.get("pr") or {}
    if any(isinstance(s.get("review"), Mapping) for s in reviews):
        found = _recorded_call(reviews, pr.get("number"))
        if found is None:
            return None
        step, verdict, head = found
        rubric = step["review"].get("rubric") or None
    else:
        result = case_result(job)
        step = _judge_step(job)
        verdict = result["judge_verdict"]
        if step is None or result["judge_failed"] or _judge_failed(job):
            return None
        # No atomic review record: nothing ties pr.headSha to this verdict.
        head = None
        rubric = (job.get("quality") or {}).get("rubric") or None
    if verdict not in ("ready-to-merge", "changes-requested"):
        return None
    return {
        "ready": verdict == "ready-to-merge",
        "rubric": {k: float(v) for k, v in rubric.items() if k in DIMENSIONS} if rubric else None,
        "judge": _judge({"agent": step.get("agent"), "model": step.get("model")}),
        # What the job says it reviewed: checked against the patch's revision.
        "revision": {"repository": job.get("repository"), "head_sha": head},
    }


def _recorded_call(
    reviews: list[Mapping[str, Any]], number: Any
) -> tuple[Mapping[str, Any], Any, str | None] | None:
    """The last review step on pull request ``number`` with its own verdict, as (step,
    verdict, head), or ``None``. The head is ``None`` when a later review may have been
    on that pull request and recorded no verdict: the latest call there is unknown."""
    from nimbus.agentjobs.benchmark import STEP_SUCCEEDED

    def own(step: Mapping[str, Any]) -> Mapping[str, Any]:
        return step.get("review") if isinstance(step.get("review"), Mapping) else {}

    index = next(
        (
            i
            for i in range(len(reviews) - 1, -1, -1)
            if number is not None
            and own(reviews[i]).get("pull_request") == number
            and own(reviews[i]).get("verdict")
        ),
        None,
    )
    if index is None:
        return None
    step = reviews[index]
    # The review step's own outcome: a failed review made no call.
    if step.get("outcome") not in (None, STEP_SUCCEEDED):
        return None
    unknown_later = any(
        own(later).get("pull_request") in (None, number) for later in reviews[index + 1 :]
    )
    return step, own(step)["verdict"], None if unknown_later else own(step).get("head_sha")


# --------------------------------------------------------------------------- #
# The report
# --------------------------------------------------------------------------- #


def consensus(human: list[Mapping[str, Any]]) -> dict[str, Any]:
    """People's call on a patch: ready by majority (``None`` on a tie), and the mean of
    their rubric scores per dimension."""
    ready_votes = sum(h["ready"] for h in human)
    ready = None if ready_votes * 2 == len(human) else ready_votes * 2 > len(human)
    rubric: dict[str, float] = {}
    for name in DIMENSIONS:
        scores = [h["rubric"][name] for h in human if h.get("rubric") and name in h["rubric"]]
        if scores:
            rubric[name] = statistics.fmean(scores)
    return {"ready": ready, "rubric": rubric}


def _reviewer_agreement(patches: list[Mapping[str, Any]]) -> dict[str, Any] | None:
    """The two reviewers with the most patches in common, on those patches."""
    by_reviewer: dict[str, dict[str, bool]] = {}
    for patch in patches:
        for review in patch["human"]:
            by_reviewer.setdefault(review["reviewer"], {})[patch["id"]] = review["ready"]
    best = None
    for a, b in itertools.combinations(sorted(by_reviewer), 2):
        common = sorted(set(by_reviewer[a]) & set(by_reviewer[b]))
        if len(common) >= 2 and (best is None or len(common) > len(best[2])):
            best = (a, b, common)
    if best is None:
        return None
    a, b, common = best
    found = binary_agreement([(by_reviewer[a][k], by_reviewer[b][k]) for k in common])
    return {
        "reviewers": [a, b],
        **{k: found[k] for k in ("patches", "agreement", "cohens_kappa", "kappa_interval")},
    }


def _dimension_bias(rows: list[tuple[dict[str, float], dict[str, float]]]) -> dict[str, Any]:
    out = {}
    for name in DIMENSIONS:
        diffs = [j[name] - h[name] for h, j in rows if name in h and name in j]
        if not diffs:
            continue
        out[name] = {
            "patches": len(diffs),
            "bias": statistics.fmean(diffs),
            "bias_interval": _bootstrap(diffs, statistics.fmean) if len(diffs) > 1 else None,
            "mean_absolute_error": statistics.fmean(abs(d) for d in diffs),
        }
    return out


def complete(row: Mapping[str, Any]) -> bool:
    """Whether a patch's automated rubric scores every dimension: only those are scored
    by a tuned rule, and every candidate rule is scored on the same ones."""
    return set(DIMENSIONS) <= set(row["automated"].get("rubric") or {})


def _rule_pairs(
    rows: list[dict[str, Any]], weights: Mapping[str, float], threshold: float
) -> list[tuple[bool, bool]]:
    """``rows`` must all be :func:`complete`: the cohort never depends on the weights."""
    return [
        (
            row["human"]["ready"],
            sum(weights[n] * row["automated"]["rubric"][n] / 4 for n in DIMENSIONS) >= threshold,
        )
        for row in rows
    ]


def _weight_grid() -> Iterable[dict[str, float]]:
    steps = round(1 / WEIGHT_STEP)
    for parts in itertools.product(range(steps + 1), repeat=len(DIMENSIONS) - 1):
        last = steps - sum(parts)
        if last < 0:
            continue
        yield {
            name: round(part * WEIGHT_STEP, 10)
            for name, part in zip(DIMENSIONS, (*parts, last), strict=True)
        }


def tune(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The rubric weights and threshold that agree best with people on ``rows`` (the
    calibration split only), by Cohen's kappa; the v1 weights at 0.75 win any tie. Every
    candidate is scored on the same patches: those with a complete rubric."""
    scored = [r for r in rows if complete(r)]
    if len(scored) < 2:
        return None
    total = sum(RUBRIC_V1_WEIGHTS.values())
    current = {k: v / total for k, v in RUBRIC_V1_WEIGHTS.items()}
    best: tuple[float, dict[str, float], float] | None = None
    candidates = [(current, 0.75), *((w, t) for w in _weight_grid() for t in THRESHOLDS)]
    for weights, threshold in candidates:
        found = kappa(_rule_pairs(scored, weights, threshold))
        if found is not None and (best is None or found > best[0] + 1e-12):
            best = (found, weights, threshold)
    if best is None:
        return None
    return {
        "weights": best[1],
        "threshold": best[2],
        "calibration_kappa": best[0],
        "calibration_coverage": {"scored": len(scored), "excluded": len(rows) - len(scored)},
    }


def calibration_report(dataset: Mapping[str, Any], automated: Mapping[str, Any]) -> dict[str, Any]:
    """Measure ``dataset`` (:func:`parse_dataset`) against the automated calls by patch id
    (each patch's own ``automated``, else ``automated[id]``, e.g. from its stored job)."""
    rows: list[dict[str, Any]] = []
    tied = missing = 0
    other_judge: list[str] = []
    unshown_judge: list[str] = []
    other_revision: list[str] = []
    unverified_revision: list[str] = []
    evidence: dict[str, Any] = {}
    for patch in dataset["patches"]:
        auto = patch["automated"] or automated.get(patch["id"])
        if auto is None:
            missing += 1
            continue
        evidence[patch["id"]] = auto
        seen = auto.get("revision")
        if seen is not None:
            declared = patch["revision"]
            if (seen.get("repository") or "").lower() != declared["repository"].lower() or (
                seen.get("head_sha") not in (None, declared["head_sha"])
            ):
                # The job reviewed another patch than the one people reviewed.
                other_revision.append(patch["id"])
                continue
            if seen.get("head_sha") is None:
                unverified_revision.append(patch["id"])
        judge = auto.get("judge")
        if judge is None:
            unshown_judge.append(patch["id"])
        elif judge != dataset["judge"]:
            # Another judge's call measures that judge, not the one named.
            other_judge.append(patch["id"])
            continue
        human = consensus(patch["human"])
        if human["ready"] is None:
            tied += 1
            continue
        rows.append({"id": patch["id"], "split": patch["split"], "human": human, "automated": auto})

    def judged(split_rows: list[dict[str, Any]]) -> dict[str, Any]:
        found = binary_agreement(
            [(r["human"]["ready"], r["automated"]["ready"]) for r in split_rows]
        )
        found["dimensions"] = _dimension_bias(
            [(r["human"]["rubric"], r["automated"]["rubric"] or {}) for r in split_rows]
        )
        found["disagreements"] = sorted(
            r["id"] for r in split_rows if r["human"]["ready"] != r["automated"]["ready"]
        )
        return found

    splits = {name: judged([r for r in rows if r["split"] == name]) for name in SPLITS}
    tuned = tune([r for r in rows if r["split"] == "calibration"])
    if tuned is not None:
        heldout = [r for r in rows if r["split"] == "heldout"]
        scored = [r for r in heldout if complete(r)]
        tuned["heldout"] = binary_agreement(
            _rule_pairs(scored, tuned["weights"], tuned["threshold"])
        )
        tuned["heldout_coverage"] = {"scored": len(scored), "excluded": len(heldout) - len(scored)}
    verdict, reasons = credibility(splits["heldout"])
    if other_judge:
        reasons.append(
            f"{len(other_judge)} automated call(s) came from another judge than "
            f"{dataset['judge']['model']} and were left out"
        )
    if unshown_judge:
        reasons.append(f"{len(unshown_judge)} automated call(s) do not show which judge made them")
    if other_revision:
        reasons.append(
            f"{len(other_revision)} stored job(s) reviewed another revision than their patch "
            "names and were left out"
        )
    if unverified_revision:
        reasons.append(
            f"{len(unverified_revision)} stored job(s) do not report the head they reviewed "
            "(their review step's headSha), so their revision is unverified"
        )
    if reasons:
        verdict = "advisory"
    return {
        "version": dataset["version"],
        "dataset_hash": dataset["dataset_hash"],
        # The dataset and every automated call measured: a stored job that changes
        # later gives another hash.
        "evidence_hash": hashlib.sha256(
            json.dumps(
                {"dataset": dataset["dataset_hash"], "automated": evidence},
                sort_keys=True,
                default=str,
            ).encode()
        ).hexdigest(),
        "other_judge": sorted(other_judge),
        "unshown_judge": sorted(unshown_judge),
        "other_revision": sorted(other_revision),
        "unverified_revision": sorted(unverified_revision),
        "judge": dataset.get("judge"),
        "rubric_version": dataset.get("rubric_version"),
        "patches": len(dataset["patches"]),
        "compared": len(rows),
        "human_ties": tied,
        "without_automated_call": missing,
        "reviewers": _reviewer_agreement(dataset["patches"]),
        "splits": splits,
        "tuned": tuned,
        "verdict": verdict,
        "reasons": reasons,
    }


def credibility(heldout: Mapping[str, Any]) -> tuple[str, list[str]]:
    """``credible`` on held-out evidence alone (module docstring), else ``advisory``."""
    reasons = []
    if heldout["patches"] < MIN_HELDOUT:
        reasons.append(f"{heldout['patches']} held-out patches; at least {MIN_HELDOUT} needed")
    interval = heldout.get("kappa_interval")
    if interval is None or interval[0] < MIN_KAPPA_LOWER:
        lower = "unknown" if interval is None else f"{interval[0]:.2f}"
        reasons.append(f"Cohen's kappa's lower bound is {lower}; at least {MIN_KAPPA_LOWER} needed")
    approvals = heldout.get("false_approval_interval")
    if approvals is None or approvals[1] > MAX_FALSE_APPROVAL_UPPER:
        upper = "unknown" if approvals is None else f"{approvals[1]:.2f}"
        reasons.append(
            f"the false-approval rate's upper bound is {upper}; "
            f"at most {MAX_FALSE_APPROVAL_UPPER} allowed"
        )
    return ("advisory" if reasons else "credible"), reasons


if __name__ == "__main__":  # pragma: no cover - a thin wrapper for offline use
    import yaml

    with open(sys.argv[1], encoding="utf-8") as source:
        spec = yaml.safe_load(source)
    if "reference" in spec:  # the original two-rater form
        print(json.dumps(agreement(spec["reference"], spec["judge"]), indent=2))
    else:
        print(json.dumps(calibration_report(parse_dataset(spec), {}), indent=2))
