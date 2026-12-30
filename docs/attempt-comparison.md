# Comparing two attempts

An evaluation or a benchmark report says how arms did over many tasks. This is the other end: two
attempts at one task, side by side, on the evidence each one left, and what may be concluded
from the two.

An **attempt** is one of:

- a **native run** (`native_run`): Nimbus called the model itself, so every tool call is stored
  with its input and output;
- an **Updraft job** (`updraft_job`): a coding agent ran elsewhere and reported a summary of
  each step it took (see [agent-jobs.md](agent-jobs.md)), not what it did inside one.

**In the app.** In **History**, check two runs, from the list or from **Cloud runs**; a suite's
runs name their case. In **Benchmarks**, press **Compare** on a task, then pick each side by
case, arm and trial: two arms, or two trials of one. **Export JSON** saves the document below.

**Over the API.**

```
GET /api/v1/trajectories/compare?left=<id>&left_source=native_run&right=<id>&right_source=native_run
```

A run's id is the one `GET /runs` lists. A job's is `{stack}#{jobId}`, as `GET /agent-jobs` and
a benchmark report's trials (`id`) give it: encode the `#` as `%23`. The route only reads.
`nimbus.trajectory.compare_attempts` is the same comparison as a pure function.

## The document

`{attempts: [left, right], flags, paired_conclusion}`. The response is also what is exported.

Each attempt is normalized by its own source's rules into one shape. **A field the record does
not say is `null` and named in `missing_fields`.** Nothing is filled in from somewhere else: a
step with no model does not get the reviewer's, and a cost no one reported is `null`, not `0`.

`evidence_level` is the most the record shows: `detailed` (a run's recorded calls),
`step_summary` (a job's reported steps), `aggregate` (only what was used) or `identity_only`.

| Field | Native run | Updraft job |
|---|---|---|
| `identity.attempt_id` | the run's id | `{stack}#{jobId}` |
| `identity.task_id` | the suite case (`config.case_id`) | `tags.taskId` |
| `identity.arm` | the model | the team (`tags.team`, or the older `tags.arm`) |
| `identity.trial`, `benchmark_id` | `null` | from `tags` |
| `identity.repository`, `issue`, `kind` | `null` | the job's |
| `starting_revision` | `null`: a run starts from prompts, not a commit | `ran.baseSha` |
| `task_fingerprint` (`_kind`) | a hash of the system and user prompts (`prompt`) | `ran.issueFingerprint` (`issue`) |
| `outcome` | `status`, `outcome_class`, and `error` when it failed | `status`, `outcome`, `verification_passed`, `outcome_class`, and `updraft_outcome` when reported |
| `credited_step` | `null` | `{index, source_id, kind, agent, model, effort}` of the first step that did the job's work |
| `steps[]`, in stored order | `source_id` (the tool-use id), `name`, `input`, `output`, `duration_ms`, `error` | `source_id` (the run id), `kind`, `agent`, `adapter`, `model`, `effort`, `model_source`, `usage`, `outcome`, `verification_passed`, `publication`, `review` |
| `usage` | the run's metrics | the job's telemetry |

Every step also has `credited` and its own `missing_fields`. The credited step is chosen as every
other report chooses it: the first `implement` or `revision` step, or a review job's first
`review`. `outcome_class` is:

- `success` or `failure`. A run that completed is a `success`, which says that it answered, not
  that the answer is right: an evaluation grades that. A job is classified as in
  [agent-jobs.md](agent-jobs.md#what-this-can-and-cannot-tell-you). Where a job does not report
  `updraft_outcome`, its runner's `succeeded` counts only if its verification passed or, with
  none reported, its credited step succeeded.
- `not_attributable`: a job stopped by something other than its agent.
- `unresolved`: not finished, cancelled, or not known.

## Whether they are a pair

`flags[]` is `{code, severity, message}`. An `error` is a mismatch. A `warning` is something that
cannot be shown to match, or that shows too little.

| Code | Severity | When |
|---|---|---|
| `same_attempt` | `error` | Both sides are one attempt. |
| `different_task` | `error` | Their task ids, repositories, issues, or fingerprints of one kind differ. |
| `unverifiable_task` | `warning` | None of those differs, but no task id, repository and issue, or fingerprint is the same on both either. |
| `different_starting_revision` | `error` | They started from different commits. |
| `unverifiable_starting_revision` | `warning` | A side has no recorded starting commit. Two native runs are exempt. |
| `mixed_evidence_levels` | `warning` | One side recorded more than the other. |
| `outcome_unresolved` | `warning` | A side is neither a `success` nor a `failure`. |

`paired_conclusion` is `{level, allowed, reasons}`, the most the two support:

- **`none`** (`allowed: false`): nothing. Any flag but `mixed_evidence_levels` refuses it, and so
  do jobs of different kinds, which succeed by different standards. `reasons` says why.
- **`outcome_only`**: which of them succeeded. Not which was cheaper, faster or took better
  steps: that takes every call recorded on both sides.
- **`detailed`**: their recorded calls too. Both sides are `detailed`.

A native run and a job are therefore never a pair, whatever they are called. And one pair is one
observation: to say which arm is better, use the evaluation's comparison or the benchmark's
report.

## Secrets

A transcript holds whatever its tools were given. In the document, `[redacted]` stands for:

- any value under a key that names a secret (`api_key`, `Authorization`, `password`, `client_secret`,
  `access_token`, `cookie`, however spelled or prefixed), at any depth, and the `value` of a
  `{"name": "Authorization", "value": ...}` entry;
- a value written beside such a name in text (`password=...`, `"api_key": "..."`, an
  `Authorization:` header), a `Bearer` credential, and the password in a
  `scheme://user:password@host` URL;
- any other occurrence, on either side, of a secret found in one of those ways. One too short to
  tell from an ordinary word is removed only where it was found.

A secret that nothing names is not recognized. Steps of a job are limited to the fields above,
so anything else reported on one is left out. The stored run is not changed: `GET /runs/{id}` and
History's run detail show it as it was recorded.

## Who may compare what

Both sides are checked before anything of either is compared or shown. A side the caller may
not see is `403 trajectory_restricted`, which names the side and says nothing about it.

- **Runs.** Where people sign in, a run is compared only for the person who started it. Runs record
  that (`config.user`, the token's subject) from this version on. A run that records no one is
  compared for anyone granted the stack, who can open it in History already.
- **Jobs.** Everyone granted a stack may read all of its jobs, so none is held back. The function
  takes `viewer_tenants` for a caller that has tenants to tell apart; the route has none.

An attempt that is gone is a `404` naming its side; a source other than the two is a `400
trajectory_unknown_source`.
