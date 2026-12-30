# Comparing two attempts

An *attempt* is one try at a task: a run Nimbus executed itself, or a coding-agent job Updraft ran
and reported. Compare sets two of them side by side on the evidence each one recorded, and says how
far that evidence lets them be compared. It reads what is already stored: no model call, no cost.

- **History:** check two runs. A run that a suite made shows its case under its model, so you can
  find two models' attempts at one case, or repeated trials of one model.
- **Benchmarks:** press **Compare** beside a task under *Task by task*, then pick an arm and trial
  for each side. A task needs two finished attempts.
- **API:** `GET /api/v1/trajectories/compare` (below).

## What each side shows

The two sources record different things. Each is read by its own rules, and neither is filled in to
look like the other.

| | Run (`native_run`) | Updraft job (`updraft_job`) |
|---|---|---|
| Task | The suite case (`config.case_id`) | `tags.task_id`, with the repository and issue |
| Arm | The model | The team (`tags.team`, or `tags.arm` on older jobs) |
| Trial | Not recorded | `tags.trial` |
| Starting revision | Not recorded | `ran.base_sha` |
| Task fingerprint | A hash of the system and user prompts | `ran.issue_fingerprint` |
| Steps | Every recorded tool call, in order | Each agent's step, in order, as Updraft summarized it |
| Credited step | None | The first implement or revision step (the first review step of a review job) |
| Outcome | `completed` succeeded, `error` failed, anything else is not known | As every [agent job report](agent-jobs.md#what-this-can-and-cannot-tell-you) reads it; undecided outcomes are not known |

A field nobody recorded is `null` and named in `missing_fields`. A missing model is never guessed,
and a missing cost is never `0`. Runs made before suites recorded their case have no task id; their
prompts still identify the task.

`evidence_level` is the most an attempt recorded: `detailed` (tool calls), `step_summary` (agent
steps), `aggregate` (tokens, cost or time only) or `identity_only`.

## How far a pair compares

`paired_conclusion` is one of:

| `level` | Meaning |
|---|---|
| `none` | Refused (`allowed: false`), with the `reasons`. Both sides are still shown. |
| `outcome_only` | One outcome can be set against the other. Nothing follows about cost, time or how each got there. |
| `detailed` | Both sides recorded every tool call, so how each got there can be compared too. |

`flags` lists what does not match or cannot be checked. Every flag but `mixed_evidence_levels`
refuses a conclusion:

| `code` | Raised when |
|---|---|
| `same_attempt` | Both sides are one attempt. |
| `different_task` | The task ids, the issues, or two fingerprints of the same kind differ. This outweighs anything that matches: a task id is only unique within its benchmark or suite, and an issue can be edited between two jobs. |
| `unverifiable_task` | Nothing recorded on both sides (task id, repository and issue, or fingerprint) matches. |
| `different_starting_revision` | The jobs started from different commits. |
| `unverifiable_starting_revision` | A side has no starting commit. Two runs are exempt: they start from their prompts alone. A run beside a job is not, so that pair is always refused. |
| `mixed_evidence_levels` | The sides recorded different kinds of evidence. The pair never gets past `outcome_only`. |
| `outcome_unresolved` | A side's outcome is not known. |

A comparison never names a winner. One pair of attempts is one observation: to rank arms, use a
[benchmark report](agent-jobs.md#benchmarks) or [compare suite evaluations](cli.md#comparing-models).

## Secrets

Tool calls can carry credentials, so these are replaced with `[redacted]` before the comparison is
shown or exported (`server/nimbus/redaction.py`):

- the value under a key that names a secret: `api_key`, `Authorization`, `password`, `secret`,
  `token` and longer names ending in one, such as `OPENAI_API_KEY`;
- the value given to such a name in text: `password=...`, `Authorization: Bearer ...`, JSON inside a
  string;
- any repeat, on either side, of a value found under such a key (six characters or longer).

A secret that nothing names is not recognised. This covers the comparison and its export only: a
run's own detail, in History or from `GET /runs/{id}`, shows its transcript as recorded.

## The API

```
GET /api/v1/trajectories/compare
      ?left_source=native_run&left=<run id>
      &right_source=updraft_job&right=<stack>%23<jobId>
```

The response is `{attempts: [left, right], flags, paired_conclusion}`, plain JSON. **Export JSON** in
the app saves exactly this. Tool calls are included; prompts are not, only their fingerprint.

| Status | When |
|---|---|
| `403 trajectory_restricted` | A side is not yours to see. The message names the side and nothing about it. |
| `404` | An attempt does not exist. |
| `400 agent_jobs_unavailable` | A job was asked for on a server with no jobs table. |

Access follows the routes the records come from. A run that names an owner (`config.user`) can be
compared only by that user. Nimbus does not record an owner on runs today, and a run without one is
open to everyone granted the stack, as it is in History. Jobs are open to them too, as they are on
`/agent-jobs`.
