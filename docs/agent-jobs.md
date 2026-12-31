# Agent jobs: comparing models on real Updraft work

Nimbus usually runs the model itself. Agent jobs go the other way. Updraft
(software-factory-cli) runs coding agents on real GitHub issues, and each time a
job finishes, Updraft Cloud publishes an event. Nimbus stores those events and
compares the models that did the work.

```
Updraft Cloud                                     Nimbus (this stack)
-------------                                     -------------------
UpdraftTable stream
  -> JobFinishedEventsFunction
  -> account's default bus ── rule: updraft.cloud / Job Finished ──> AgentJobIngestFunction
                                                                       -> AGENTJOB# items (EvalTable)
                                                                     GET /api/v1/agent-jobs/compare
```

Both sides meet on the account's **default** EventBridge bus, so neither stack needs the
other's name and they can deploy in any order. Several Updraft stacks in one account share the
bus; each event's `stack` field tells them apart, and it is part of every stored job's key.

**Who does what.** Updraft executes: it runs the agents, the review loop and CI, and reports
what happened (outcome, steps, models, tokens, cost, tool errors, the commit each job started
from and the head it left). Nimbus evaluates: it owns the benchmark's tasks, its hidden tests
and reference solutions, the grade of every job, the statistics and the report. Nothing about
grading is sent to Updraft, and Updraft decides nothing about a benchmark's result.

On Updraft's side (software-factory-cli):

- #110 publishes the event, and #111 adds each step's model and usage. Both have shipped.
- Updraft has no benchmark concept. A benchmark's jobs are ordinary jobs of Updraft team
  runs (`POST /api/team-runs`): several teams started on one issue from one commit, carrying
  the tags Nimbus sends. Nimbus finds a benchmark's jobs by those tags.
- An admin can replay the events of jobs that finished before a tenant opted in
  ([below](#a-dispatched-job-that-stays-pending)).

## Turning it on

Nothing passes between the stacks: Updraft always publishes to the default bus, and the harness
subscribes there. The ingest function reuses the eval worker's zip.

**Which harness stack subscribes.** The default bus is account-wide, so every stack that
subscribes receives every opted-in tenant's jobs. Ingestion is therefore off by default
(the `IngestAgentJobs` parameter), and only the intended consumer turns it on:

- The Staging and Production workflows deploy with `INGEST_AGENT_JOBS=true`.
- Any other deployment, such as a dev stack in the same account, ingests nothing unless it is
  deployed with `make deploy-backend INGEST_AGENT_JOBS=true`.
- Both environments deploy the same stack name (`llm-eval-harness`) in the same region, which
  can't coexist in one account. So Staging and Production are separate accounts, and production
  jobs can't reach the staging stack. `tests/test_infra_template.py` checks this invariant
  against the workflows.

Two things remain:

1. **Opt tenants in, in Updraft.** Publishing is per tenant and off by default, because it is
   the control over whether a tenant's job data leaves Updraft. A platform admin opts a tenant
   in with `PUT /api/v1/admin/tenants/<installation-id>/job-finished-events` and the body
   `{"enabled":true}`. Events start from that point: earlier jobs are sent only by a replay
   ([below](#a-dispatched-job-that-stays-pending)). **While a tenant is not opted in, dispatch
   works and every job stays pending here:** Updraft sends nothing and says nothing.
2. **Smoke-test the harness side** (optional):

   ```sh
   make smoke-agent-jobs   # against a stack with ingestion on
   ```

   This sends one synthetic `Job Finished` event to the default bus, waits for the stack to
   store it, checks that the dead-letter queue gained nothing, and deletes the item again. The
   synthetic job uses a `smoke-<timestamp>` stack and is a `review` job, so even before it is
   deleted it can't appear in a default comparison. It needs AWS credentials that can call
   `PutEvents` and `GetItem`/`DeleteItem` on the table. It makes no model calls. It proves the
   harness half only; a real job finishing in Updraft for an opted-in tenant is what tests
   Updraft's side.

| Resource | What it is |
|---|---|
| `AgentJobIngestFunction` | Validates each event and writes one `AGENTJOB#` item. Its policy grants `PutItem` only, and only on `AGENTJOB#*` keys. |
| `AgentJobIngestDeadLetterQueue` | Receives events that could not be stored. Two kinds land here: events EventBridge failed to deliver (after up to 24 h of retries), and events the function failed on after 2 retries. Messages are kept 14 days. |
| `AgentJobIngestDeadLetterAlarm` | Goes off when the queue holds any message. |

### A dispatched job that stays pending

A job is on record here once its event is stored, and Updraft may never send one: events are off
by default for an installation. So Nimbus can also ask. `sync_bench` (MCP), `POST
/benches/{id}/sync` and `nimbus bench sync` ask Updraft about each dispatched job of the bench
with no result here (`GET /api/team-runs/jobs/{jobId}`, with the installation's team run key,
which needs `team-runs:read`), and store each finished one exactly as its event would have been.
`grade_bench` does the same before it grades. Nothing is dispatched, nothing is asked for in the
background, and it works whether or not the events are on. Updraft keeps a job 30 days.

An answer is stored only when it is the job that cell was dispatched as: its id and tags match,
and its installation is the caller's. Two Updraft stacks that ran the same bench made jobs with
the same ids, so a bench has one source stack, recorded once, for good: the one the dispatch's
answer names, when Updraft names it, else the one of the first finished job Updraft answers with.
From then on only that stack's jobs count as the bench's, and an answer from another is refused.

Until then a job that came as an event is shown in the report and counted as `unverified` in
`ingestion`, and `grade_bench` does not grade it. For jobs Updraft no longer has, the user can
name the stack: `confirm_bench_source` (MCP), `POST /benches/{id}/source` with `{"stack": ...}`,
or `nimbus bench source`. It takes no result, only one of `ingestion`'s `unverified_stacks`: those
that sent the stored jobs of this bench's dispatches.

The sync's answer counts the jobs `asked` about: `stored`,
`running`, `not_found` and `failed`. `not_asked` are those there was no time for (call again), and
`error` is set when no job could be asked about: the key, no answer, or an Updraft from before
the route.

`ingestion`, in `get_bench_report` and in the answers of `sync_bench` and `grade_bench`, says what
is known of the dispatched jobs with no result here:

| Field | Meaning |
|---|---|
| `dispatched`, `received` | How many of the bench's jobs were started, and how many are on record here. |
| `waiting[]`, `waiting_total` | The others, at most 100 of them, those that need attention first, and how many there are: task, team, trial, `job_id`, `dispatched_at`, `reason` and `last_sync` (`at`, `state`, `error`: what asking about it last found; `null` if never asked). `running`: Updraft said so when last asked. `no_event`: no event came, so it is still running or Updraft did not send it. `event_rejected`: one came and could not be read, with the `error` (field names, never values) and `rejected_at`. `just_stored`: it was fetched, and the listing shows it in a moment. |
| `needs_attention` | Whether some of them look lost, rather than still on their way. |
| `last_job_received` | The newest finished job of the caller's installations, of any repository. `null` means none is on record, which is what events being off looks like. |
| `if_finished_in_updraft` | The two admin calls below, filled in with the installation and window. |

To have jobs arrive by themselves, a platform admin of Updraft turns the events on, then sends
the missed ones (at most 30 days, once per 15 minutes):

```http
PUT  /api/v1/admin/tenants/<installation-id>/job-finished-events
{"enabled": true}

POST /api/v1/admin/tenants/<installation-id>/job-finished-events/replay
{"since": "2026-12-22T00:00:00Z", "until": "2026-12-23T12:00:00Z"}
```

A replay starts no job, and an event sent twice is stored once. If it answers `200` with the
jobs in `replayed` and they are still `no_event` here, the events are not reaching this stack:
check that both stacks are in one account and region, and that this one was deployed with
`INGEST_AGENT_JOBS=true`. An `event_rejected` job needs a Nimbus that reads the event, then a
sync or a replay.

## The event (v1)

Updraft owns the contract. The full shape is in software-factory-cli #110, and
`server/nimbus/agentjobs/schemas.py` is how Nimbus reads it. The rules:

- **`source: updraft.cloud`, `detail-type: Job Finished`, `detail.schemaVersion: 1`.**
  - The rule matches on the source and detail-type only.
  - The function checks `schemaVersion` itself, so a v2 event fails into the DLQ instead of being
    quietly filtered out.
- **Only the identity is required:** `stack`, `tenantId`, `jobId`.
  - Every other field is optional. Events from before #111 still record their outcome, even
    without a model.
  - Fields Nimbus does not know about are ignored, because v1 only ever adds fields.
- **Storing is idempotent.** Each job is stored under `AGENTJOB#{stack}#{jobId}`, so a redelivered
  event simply overwrites its own item.
  - A retried job is a separate job with its own id.
  - Including `stack` in the key lets staging and production share one table.

The item shape is listed with the others in [cloud-evals.md](cloud-evals.md#dynamodb-item-shapes-existing-table-pksk--gsi1). Agent
jobs count as history and expire under `HistoryRetentionDays` like evaluations do.

## The API

All routes need the same sign-in as the rest of `/api/v1`. A server with no `NIMBUS_EVAL_TABLE`
answers `400 agent_jobs_unavailable`.

| Route | Returns |
|---|---|
| `GET /agent-jobs?limit=&cursor=` | Stored jobs, newest first. |
| `GET /agent-jobs/{stack}%23{jobId}` | One job. |
| `GET /agent-jobs/compare` | A comparison of jobs grouped by model (below). |
| `GET /agent-jobs/trajectory-compare` | Two attempts side by side (below). |
| `GET /agent-jobs/benchmarks` | Benchmarks seen in a window (see [Benchmarks](#benchmarks)). |
| `GET /agent-jobs/benchmarks/{benchmarkId}` | One benchmark, compared task by task. |
| `GET /agent-jobs/benchmark-comparison?benchmark=A&benchmark=B` | Whether benchmarks are comparable. |
| `GET /agent-jobs/benchmarks/{benchmarkId}/production` | The benchmark's tier routes beside production outcomes (see [Benchmark vs production](#benchmark-vs-production)). |
| `GET /attempts/compare?left_source=&left=&right_source=&right=` | Two attempts side by side, jobs or runs (see [Comparing two attempts](#comparing-two-attempts)). |

`compare` takes these query parameters:

| Parameter | Default | Meaning |
|---|---|---|
| `since`, `until` | the last 30 days | The window, by finish time. At most 366 days. |
| `group_by` | `model` | What counts as one arm: `model`, `model_effort`, `agent` or `adapter`. |
| `kind` | `implement` | The job kind compared: `implement`, `revision` or `review`. `all` mixes them (see below). Any other value, including a blank one, is rejected with `422`. |
| `repository`, `tenant_id`, `stack` | – | Keep only jobs that match. |
| `include_routed` | `false` | Keep tier-routed jobs (see below). |
| `include_benchmarks` | `false` | Keep jobs started by a benchmark. |

Each arm reports the following:

- **Its identity:** `model`, `effort`, `agent` and `adapter`. Each is set only when every job in
  the arm reports it and they all report the same value. Otherwise the field is `null`.
  - `mixed` lists the values that were reported. That's several values when, for example, an
    `adapter` arm holds two models, or one value when some jobs reported it and others didn't.
  - `unreported` counts the jobs that didn't report the field at all.
- **Success rate,** with a 95% Wilson interval. The denominator is only jobs with a known
  outcome (see below).
- **Rates where the jobs reported the data:** verification pass rate, PR-opened rate and merge
  rate.
- **Mean revision rounds** and **median duration**.
- **Cost (`cost`) and mean tokens:** taken from the credited step's own `usage`, so an arm is
  charged only for its own model's work. Costs are per job and per success, counted only over
  jobs that reported a cost; a job with no reported usage is never averaged in as zero.
- **Whole-job cost (`job_cost`):** every step summed, reviewer runs and revisions included. Use
  this for what a job cost to run, not for what one model cost.
- **`model_source`:** how each job's model was known. `response` means the provider's response
  named it. `configured` means only the tenant's configuration did, which a fallback may not
  have honoured. `unreported` means a model with no source, and `no_model` means none was named.
- **`versus_leader`:** the difference in success rate from the leader, with a Newcombe 95%
  interval and a `distinguishable` flag.

A job is credited to the step that did its work. For an implement or revision job, that is the
first step that wrote code. A review job is credited to its first review step. The reviewer
inside an implement job's loop judged the work and did not do it, so it never gets the credit.
If a job reports no step of the kind it needs, for example an implement job whose only reported
step is its reviewer, no step is credited and the job is grouped as `unknown`.

### Comparing two attempts

**Compare attempts** (in History, with two runs ticked, and on a benchmark's
page) puts two attempts at the same task side by side. Each side is a native
run, an Updraft job, or a benchmark attempt picked by case, arm and trial —
repeated trials are distinct attempts and must be named. Native recorded
calls and Updraft job steps are normalized separately, preserving ordering,
source ids, the credited step and missing fields, and each side states its
evidence level (detailed transcript, step summary, aggregate, or identity
only), its starting revision where one was recorded, and its outcome.
Mismatched or unverifiable inputs — different tasks, different or missing
starting revisions, unresolved outcomes, mixed evidence — are flagged, and
the response says what paired conclusion the pair supports (`detailed`,
`outcome_only`, or `none`) rather than implying one. The same comparison is
`GET /api/v1/agent-jobs/trajectory-compare` with `left_source`/`right_source`
(`run`, `job` or `benchmark`) and each side's id or case/arm/trial.

The response also carries `metrics` (#124, `nimbus.agentjobs.trajectory_metrics.compare_metrics`):
a side-by-side table of outcome, tokens, cost, elapsed time, tool calls and errors, plus, where
the evidence is detailed, distinct files read and changed, repeated reads, failed commands, test
invocations, recovered errors and time to first edit. Each row has a unit, both values, the delta
(right minus left), a percent change, the source and coverage (`full`, `partial` or
`unavailable`) of each side, and an explanation. The response also lists the action mapping, the
usage aliases and the path normalization rules it applied.

- An unavailable value is `null`, never 0, and has no delta. A real 0 stays 0; against a zero
  baseline the percent change is `null` and the explanation says so.
- Whole-job token and cost rows use the job's own usage only. The credited step's usage appears
  only in the `credited_step_*` rows.
- Detailed-action rows come from detailed steps or an attached trace, and the row's source says
  which. Summary-only steps make them unavailable; they are never inferred from counts.
- Tool calls count attempts and `successful_tool_calls` the ones that succeeded. A test
  invocation is one run of the tests (a `test` action, or a command such as `npm test` or
  `pytest`), not a count of tests run or passed. A failed test run also counts in
  `failed_commands`.
- Actions map to read, edit, command or test by tool name (`ReadFile`, `read_file`, `Edit`,
  `str_replace_editor` by its `command`, `Bash`, and so on). Paths are normalized before files
  are counted: backslashes become `/`, repeated slashes and `.` segments go, `..` is resolved,
  and case is kept. A read or edit with no path makes the file metrics `partial`.
- Elapsed time uses the whole-job duration, else the sum of event durations when every event has
  one. Time to first edit needs timestamps. `recovered_errors` counts failed actions later
  followed by a success of the same type and target.

### Timeline alignment (#125)

`nimbus.agentjobs.trajectory_alignment.align_timelines(left, right, *,
max_events=500)` aligns two event timelines into comparison rows. Each side
is an event list or a #122 attempt dict (`steps`/`events` plus
`evidence_level`). Events match on normalized type+target — the type is
case-folded and whitespace-collapsed, the target takes #124's path
normalization, and the same target with a different type does not match.
Original order is preserved in both lanes and events are never re-sorted by
timestamp, so parallel same-timestamp events keep their recorded order;
repeated calls pair in occurrence order, and a matched key occurring more
than once on either side is flagged `ambiguous` with an explanation.
Unmatched and inserted events are preserved as `left_only`/`right_only`
rows; when occurrence-order pairs would cross, the pairs that cannot be
emitted without re-ordering a lane stay unmatched and say so. The result
carries `rows`, `first_divergence_index` (first non-matched row or `None`),
`jumps` (first divergence, failures, retries as row indices), per-lane
`lanes` totals, `bounded` (per-lane truncation at `max_events` with the
true totals), and a human-readable `explanation`. Summary-only attempts
(`evidence_level` step_summary/aggregate/identity_only) align steps by
kind, set `summary_only`, and state that no action sequence is inferred
from counts. Inputs are never mutated. The `TrajectoryAlignmentLanes`
component renders the result as synchronized lanes with an
independent-scrolling toggle, jump buttons for first divergence, failures
and retries, keyboard-accessible event detail, and a stacked narrow-screen
view.
No API route returns an alignment yet and the compare panel does not mount the
component; both are follow-up work.

## What this can and cannot tell you

The comparison reports `basis: "observational"` because these are real jobs, and different
models were given different issues.

- **Tier-routed jobs are left out by default.** Tier routing sends harder or riskier issues to
  stronger models on purpose, so including those jobs would compare the work rather than the
  models. Jobs from round-robin pools and fixed agents are kept, because there the issue does not
  decide the model.
- **Only known outcomes count, judged on both fields.** Every job carries two outcomes, and the
  comparison reads both:
  - `outcome` comes from the microVM runner. It is `succeeded` whenever `updraft run-event`
    exits 0, which also happens when no agent did any work.
  - `updraft_outcome` is Updraft's own result for the run: whether the agent actually ran, and
    how that went.

  Every job left out is counted under `excluded`, by reason. The rules are applied in order:

  1. **Not the agent's doing (`not_attributable`):**
     - the runner says `launch_failed`, `throttled`, `superseded`, `microvm_gone`,
       `released_by_admin`, `terminated`, `runner_error` or `state_not_saved`; or
     - Updraft says no agent work was judged (`nothing-to-do`, `canceled`, `superseded`,
       `deferred`, `not-started`, `state-pending`, or `error`, meaning the command itself failed),
       or that the agent succeeded and only publishing to GitHub failed (`publish-failed`). This
       applies whatever the runner said.
  2. **A failure:** the runner says `failed` or `timed_out`, or the runner says `succeeded` while
     Updraft says `failed`.
  3. **A success:** both fields say `succeeded`.
  4. **Anything else (`unresolved_outcome`):** for example a missing outcome on either side (such
     as a runner success whose Updraft summary was lost), `unknown` or `unconfirmed`, or a value
     added later. These jobs are never counted as successes or failures, and a warning gives
     their number.
- **One kind at a time.** Implement, revision and review jobs succeed by different standards, so
  the default compares `implement` jobs only. `kind=all` mixes every kind into the same arms. It
  is an explicit opt-in, and the response warns that each arm's rate blends the kinds.
- **Volume limits what you can conclude.** At around 100 jobs a month across two or three models,
  each arm gets roughly 30 to 40 comparable jobs, which gives intervals of about ±15 points.
  - A gap of 70% against 90% shows up within a month or two.
  - A gap of 75% against 85% needs on the order of 100 to 150 jobs per model.
  - The comparison says so: `distinguishable: false`, plus a warning whenever no arm can be told
    apart from the leader. An arm with fewer than 20 jobs is flagged `small_sample`.

Jobs a benchmark started carry `tags.benchmarkId`, and this comparison leaves them out by
default, so benchmark results never mix into the real-work numbers.

## Benchmarks

A benchmark runs the same issues once per **team** (an Updraft pool: a one-agent team is a
fixed model) and compares the teams task by task (`basis: "paired"`). Each run is an ordinary
Updraft job.

1. **Build.** In the Benchmarks tab, with `nimbus bench`, or from a saved suite version. A
   benchmark is one repository and workflow from Updraft's catalog (any repository of its
   published config; name it when Updraft has several), the actor who dispatches
   it, its teams, its tasks (each an id, an issue and optional tags) and a number of trials.
   A suite version is an immutable, hashed list of tasks that any number of benchmarks launch
   from. The catalog lists Updraft's teams and the repository's open issues labeled
   `updraft:team-run`, so the preflight names a team Updraft has no pool for and an issue
   without the label before anything is sent. A team is runnable only with at least one enabled
   agent, read from the catalog's `pools` (every pool, each agent with `enabled`), or from
   `teams` (only what can run) when an older Updraft sends no `pools`. Adding a
   team or launching a suite version refuses one that is not, and the preflight has a blocker:
   `team_unknown` (no such pool) or `team_no_enabled_agent` (naming its disabled agents). A preflight shows the jobs left to send, what the catalog would
   refuse and an estimated cost from each team's earlier jobs. It is information only and does
   not gate a dispatch, except that the jobs of a team that is not runnable are not sent (they come back in
   `blocked`): Updraft would answer `400 invalid_team` and refuse the request's other teams too.
   The catalog is of the active config, and Updraft keeps each task and trial on the config its first
   accepted request found. So a task and trial that may have started are never held back by it: their
   jobs are sent, with a `team_config_pinned` warning, and Updraft decides. A team held back or refused
   while the others start cannot join that task and trial later, whatever changes in Updraft: it needs a
   new benchmark (`new_benchmark_needed`). When Updraft refuses one team (`invalid_team`, which also
   covers a team its workflow cannot run, such as a builder who would be the only reviewer), that team's
   jobs are refused with Updraft's `message` and the others are sent again under the same `runKey`.
   Nimbus records each task and trial before its first request, with the config version its catalog
   described, and names that `configVersion` in every request of it, so what was checked is what runs.
   Only a plain refusal of the first request removes the record: after a lost answer or a crash the run
   counts as possibly started. With `single_agent_teams`, the record also says which pools were one enabled
   agent in that config; a team it does not show to be one is held back (`team_unverified`) and needs a
   new benchmark, whatever the active config says.
2. **Dispatch.** Each task and trial is one `POST {UpdraftUrl}/api/team-runs` with the
   installation's team run key: `{repository, issue, workflow, actor, teams, runKey, tags:
   {benchmarkId, taskId, trial}, baseSha?}`. The `runKey` is `benchmarkId:taskId:trial`; the
   tags are Nimbus's own and Updraft repeats them on each job without reading them. Updraft
   starts one job per team, once per run key, so a resend starts only what has not started. Updraft does not queue a job it has no room for (`429`,
   `throttled`): `nimbus bench run` and `nimbus bench suite launch`/`dispatch` keep sending it
   until it starts ([cli.md](cli.md#more-jobs-than-updraft-runs-at-once)); the app sends it
   again on the next Run. Later
   requests of a task (another trial, a team added afterwards) send the `baseSha` the first was
   answered with, so every job of a task starts from one commit. If a request gets no answer
   before the task's base is known, Updraft may have pinned that trial anyway, so the task's
   other trials are held (`held`) until a later pass replays it, with the same run key and no
   `baseSha`, and learns the pin. A refused replay (a 429 included) keeps the task held: only
   an answer naming the base releases it. One dispatch at a time sends a task and trial: jobs another one
   is sending are `held` too, for at most a minute if that one died. Jobs get the normal review,
   revisions and CI, and are never merged. The issue must carry `updraft:team-run`, applied by the actor. A task that names a `base`
   in its suite file sends it as `baseSha` with its first request.
3. **Ingest.** Each `Job Finished` event is stored with its `tags` (`{benchmarkId, taskId, team,
   trial}`; older per-agent jobs carry `arm`) and `ran: {baseSha, issueFingerprint}`.
   `GET /agent-jobs/benchmarks/{benchmarkId}` groups the jobs by tags: task, then team, then
   trial.
4. **Comparability, decided after the run.** A task's teams are comparable when every job
   reported the same `baseSha` and `issueFingerprint` (`tasks[].ran.status`: `comparable`,
   `differs`, `unreported` or `pending`). Only comparable tasks are paired or used for tier
   routes; the rest are shown and warned of. Two benchmarks compare
   (`GET /agent-jobs/benchmark-comparison?benchmark=A&benchmark=B`) when they cover the same
   tasks, each task ran on the same base and issue text in both, and one reviewer (the review
   steps' agent and model) reviewed every decided job.
5. **Grading.** Two grades, kept apart:
   - **Hidden tests, Nimbus's own.** `grade_bench` runs each task's hidden tests on
     every finished job's pull request head and records the result
     (see [Hidden tests](#hidden-tests)). A trial's `hidden_tests_passed` is `true` or `false`
     for a grade of the job's own head made under the task's validation, `false` for a job
     that opened no pull request, and unknown for a grader error, no grade, a pull request
     with no recorded head, or a grade made under another validation.
   - **The review, read from the event.** `ci_passed` is the job's verification, test and
     static check results, each where reported. A job is `merge_ready` when it succeeded, CI
     passed, the reviewer said `ready-to-merge`, no blocker finding was left and no acceptance
     criterion was unmet. The reviewer sits inside Updraft's loop and its feedback drives the
     entrant's revisions, so this is an opinion about the patch, not an independent test.

   The headline is `hidden_test_pass_rate` for a benchmark recorded as having hidden tests
   (`bench run` records it before the first job starts, so such a benchmark is never ranked
   on its reviewer while it waits to be graded) and for any other once a job is graded; else
   `merge_ready_rate` once any job's readiness is known, else `success_rate`. Arms are paired on `success`,
   `merge_ready` and `hidden_tests`. Pairs are compared with exact McNemar tests (Bonferroni-adjusted) and a
   bootstrap interval of the per-task difference; trials of a task vote by majority. Each
   difficulty tier routes to the cheapest team whose shortfall against the best stays under 5
   points (an exact or Hoeffding bound). Quality rankings and routes are withheld
   (`grading_issues`) when a decided job of a graded task has no hidden-test grade for its
   head, or was graded under another validation than its task's (or, with no hidden tests,
   its readiness is unknown), the reviewer is missing or varies, the builder
   varies within a team, or trials were excluded. A ranking also needs 20 decided, paired
   tasks: trials of one task do not add to that.

### Whose benchmarks

Benches, suites, grades and validation evidence belong to a **user**, by their Cognito `sub`:
that of the sign-in, or of the user an MCP key acts as. A request cannot name one. Another
user's bench answers 404, two users may use the same ids, and the same fixture is validated
for each.

**Moving what was there before.** What a stack stored before this names no user, so nobody
sees it until it is moved to one. After deploying, run this once per stack, with
administrator credentials for its account (AWS CloudShell has all it needs):

```bash
python3 scripts/move_benches_to_user.py --stack llm-eval-harness --email you@example.com
```

It lists what it would do; add `--apply` to do it. It copies the benches, suites, grades and
evidence, the ownership of the Updraft installations whose jobs are stored, and the stack's
Updraft API key. It never overwrites what the user has: a bench or suite whose id they already
used again, or changed before all of it was moved, is left where it is, and said. The old items stay, unseen, until it is run with
`--apply --delete-old`, which removes only what was moved whole.

| Whose | Key |
|---|---|
| a user's | `BENCHMARK#T#{sub}#{id}`, `BENCHSUITE#T#{sub}#{id}`, `VALIDATION#T#{sub}#{key}` |
| from before, or a server nobody signs in to | `BENCHMARK#{id}`, `BENCHSUITE#{id}`, `VALIDATION#{key}` |

**Updraft.** Each user saves their own API key under Settings, and cannot dispatch until they
do. Nimbus asks Updraft whether it accepts the key, then makes the installation the key names
theirs: they see its jobs, those already stored included. An installation is one user's, for
good. A key of someone else's is refused, when it is set and at every dispatch, because its
jobs would be reported to them. Jobs of an installation nobody has are stored, and seen by
nobody until someone saves a key of it.

Not separated: evaluations and runs outside benches, saved MCP servers and the list of MCP
keys are the whole stack's.

### Hidden tests

A task's hidden tests are a test suite no entrant sees. They are Nimbus's, start to finish:

| Step | Where | What |
|---|---|---|
| Keep | Nimbus: a [stored fixture](#stored-fixtures), one task's | The hidden tests, a known-good `reference.patch`, and optional `faults/*.patch` (deliberately broken solutions). A bench's or suite's task names it by id, with the `base` commit, how the tests are run (`hidden_tests`) and the image they run in (`grading`). |
| Qualify | `validate_bench` (MCP), `POST /benches/{id}/validate`, `nimbus bench validate` | Isolation, the base gate, the reference gate, repeats and fault sensitivity, on a MicroVM the stack starts. An `ok` is recorded for exactly what was checked. See [below](#validating-hidden-tests-on-the-stack). |
| Dispatch | `dispatch_bench` (MCP), `POST /benches/{id}/dispatch` | Refuses a task whose hidden tests have no `ok` record. Sends Updraft the issue and the `base` commit, nothing of the tests. |
| Grade | `grade_bench` (MCP), `POST /benches/{id}/grade`, `nimbus bench grade` | Each finished job's pull request head, the hidden files over it, the command in the pinned image, on a MicroVM per job. The run is read from its JUnit report and held to the test cases the reference ran. See [below](#grading-finished-jobs-on-the-stack). |
| Record | The same call, once a grade is ready | One grade per job: `{status, reason, passed, failed, total, sha, head_sha, validation, tests_digest, duration_ms, graded_at, graded_by}`, stored beside the bench (`BENCHMARK#{id}` / `GRADE#{stack}#{jobId}`). A grader `error` is kept as an attempt, never a grade. No route or tool takes a validation or a grade from a caller. |
| Report | `GET /agent-jobs/benchmarks/{id}` | `hidden_tests`, `hidden_tests_passed` and `head_sha` on every trial; `hidden_test_pass_rate` per arm, tag, tier and input size; the `hidden_tests` pair; for a graded benchmark, `grading.ungraded_jobs` and `grading.stale_jobs`. For a stored bench, each graded task is held to the validation of its fixture and each pinned task to its `base`; a task whose fixture's current validation is not `ok` counts no grade and is in `grading.invalidated_tasks`. |

A grade's `status` is `passed`, `failed`, `error` (the grader could not run or timed out, its
report could not be read, or the job's pull request has no recorded head: it says nothing of
the code) or `not-run` (the job opened no pull request: `reason`
`no_submission`, counted as not passed). A `failed` grade with a `reason`
failed without a failing test case: no report, a non-zero exit, or other test cases than the
validated ones. A redelivered `Job Finished` event rewrites the job's item and leaves its
grade alone.

A grade counts only for the head it ran on, and only if it was made under its task's
**validation**: the one grading definition (fixture, command, report, count, image and
base) every arm and trial of the task is held to. A benchmark `nimbus bench run` once graded
from a suite file has each task's as it was recorded then (`BENCHMARK#{id}` / `GRADING#{task}`). A task whose jobs were graded under different validations (a regrade that
reached only some teams, a changed command) is listed in the report's `grading.mixed_tasks`
or named in `grading_issues`, and no ranking rests on it until all are graded again.

#### Stored fixtures

A task's hidden tests, reference and faults are kept in Nimbus. A stored fixture is a
directory laid out so:

```
hidden/            files at repository-relative paths, laid over the checkout
reference.patch    the known-good solution, as a patch of the task's base
faults/*.patch     deliberately broken solutions (optional)
```

`nimbus bench fixture push DIR` keeps it and prints its id: the SHA-256 of every file's path,
content and executable bit. A task names it as `stored_fixture`. Any change to a file is
another id, so a fixture no validation covers. At most 3.5 MB in all. The MCP tool
`upload_bench_fixture` keeps one the same way, from the files' text; the assistant that sends
them sees the hidden tests, so use one that takes no part in the benchmark.

- **Where it is.** The files are in the stack's fixture bucket under the user's own prefix;
  the table has the id, label, counts and sizes. The bucket outlives the stack.
- **Who reads it.** The user who stored it, signed in themselves
  (`GET /fixtures/{id}/content`, `nimbus bench fixture pull`); each read is logged. An MCP key
  may list and (with `bench:write`) upload, but never read content back. Another user's
  fixture is "not found".
- **Validating.** `validate_bench` runs the gates, and the broker hands the run its files. That
  is the only way a validation is recorded: the broker compares what the run reports with the
  files stored.
- **Isolation.** There is no commit to look for, so the gate looks for the files: none of
  their contents may be in the history of any branch, tag or pull request of the benchmark
  repository. A file `base` already has at the same path is a support file and may be; blank
  files are ignored. It finds exact copies only, not an edited one. A fixture whose every
  hidden file is in `base` fails as `nothing_hidden`. So does one whose tests all pass on the
  reference without the files that are not in `base`: another file beside a public test hides
  nothing, whether the fixture holds that test or the command finds it in the repository.
- **Fixtures in a git repository.** Earlier versions named fixtures by refs or by a freeze
  commit of a private grading repository. Nothing new can, and a task stored with one is
  **retired**: its evidence, grades and reports read as before, and it is never validated,
  dispatched or graded again (`fixture_retired`). To go on with it, store its files and name
  the id in a new bench.

### Grading finished jobs on the stack

`grade_bench` (`POST /benches/{id}/grade`) grades a stored bench's finished jobs:
each job whose task is validated, and which has no grade of its head under that validation,
gets a MicroVM of its own. It fetches the job's pull request head, lays the hidden files over
it and runs the command in the task's pinned image with no network.

The call answers at once with each job as `graded`, `queued`, `running`, `failed` (with an
`error`), `not_started` or `not_validated`. **A grade that is ready is recorded by the next
call**, not by the machine, so call it until none is queued or running. At most 20 machines
start per call. A job that left no pull request is graded `not-run` without one. A failed
grading is no grade, and starts over only with `rerun`.

A grade on record is replaced in one case only. A pass is `stale` when a newer validation of the
same fixture recorded other test cases, and the report does not count it. With a
`regrade_reason` such jobs are graded again; the reason and the old grade stay in the history.
Only the stale grade it was chosen for is replaced, never one recorded meanwhile. A result whose
task was validated anew before it was recorded is dropped (`validation_changed`): call again.

Every job of the bench is counted, however many the stack holds. One call looks into 500 without
a grade and lists as many; the rest are `not_looked_into`, and `next_after`, passed as `after`,
goes on from there. `all_graded` is true only when every finished job is graded.

The machine is believed only for a status, a known reason and counts, which must agree with the
validated test count; the head, validation and test digest in the grade are the run's own.

### Validating hidden tests on the stack

Every deployed stack can: `make deploy-backend` always deploys what `validate_bench` and
`grade_bench` run on, a Lambda MicroVM image, its role, its broker and a log group. There is no
switch. Two things are set up by hand, once:

1. **Before the first deploy of this version**, let the deploy role create it. With administrator
   credentials, once per account: `make deploy-role-policy DEPLOY_ROLE=<AWS_DEPLOY_ROLE_ARN>
   DEPLOY_REGION=us-east-1`. It attaches one policy (`infra/deploy-role-policy.yaml`) to the
   existing role, scoped to this stack's validator resources, and changes nothing else about it.
   Apply it again if you applied an earlier version: a deploy checks for the current one before it
   starts, and stops with this command if it is missing.

   Coming from a version that ran the validator on CodeBuild (`BENCH_VALIDATION=true`): apply
   the policy, then deploy. It keeps what the deploy needs to remove the old project, or to put
   it back if the deploy rolls back. From the moment it is applied until that deploy succeeds,
   validations on CodeBuild fail and record nothing: the boundary no longer allows them the
   GitHub token or the table.

   It also creates the validator role's permissions boundary, the most that role can ever do,
   without which the role cannot be created. The boundary limits this policy's grants only:
   a deploy role whose other policies allow `iam:*Role*` broadly can still go around it.
2. If the benchmark repository is private, create a fine-grained GitHub token with read-only
   *Contents* on it alone, and store it with `make set-grading-credential` (from stdin) or in
   the secret `/nimbus/<stack>/grading-credential` as `{"token": "..."}`. Only the broker can
   read it. The server cannot, Updraft's GitHub App is not involved, and no container is given
   it. There is one for the whole stack. A public repository needs none.

**The machine.** A deploy waits for Lambda to build the image. A microVM has no docker daemon, so
the pinned image is unpacked and the command runs in it under a sandbox (bubblewrap,
`server/nimbus/worker/microvm`), with no network. Where the sandbox cannot be made the run fails
`container_runtime_unavailable`; it never runs outside it. Unlike under docker, the image's own
files are read-only: tests may write to the checkout, `/tmp`, `/var/tmp` and `/run`. An image with
zstd layers cannot be unpacked (`image_pull_failed`; the log names the reason).

**What it can reach.** Every user's hidden tests run under the microVM's one role, so that role
reaches nobody's data: it can write logs, read the validator's own package and call one function,
the broker (`BenchValidatorBroker`, `server/nimbus/agentjobs/validation_broker.py`). The broker
answers only to a run's one-time token. It hands out that run's fixture and the GitHub token
once, checks and records its result for the run's own user, and ends its microVM. A result that
says anything but counts, hashes and names the broker knows is refused whole (`report_invalid`),
and only the first one a run accepts counts. In the microVM the tokens stay with root: git asks
root for the GitHub one, and root forgets it before the first test runs.

The isolation gate looks through the benchmark repository with that token, so with at least an
entrant's access. A machine's log (CloudWatch, 30 days)
carries a failure's full message, which may name a file of the case, never a command's output.
Images are pulled without registry credentials, on x86_64: a private image, or one pinned to an
arm64-only digest, cannot be used. The benchmark repositories' images:
[Grading images](grading-images.md). How it behaves:
[Validating on the stack](mcp-server.md#validating-on-the-stack).

What this does not do:
- **Isolation is checked in the benchmark repository only.** `validate` proves that no hidden
  file is in the history of its branches, tags and pull requests. It cannot see Updraft's agent
  sandbox, nor any other copy of the files you keep: keep those where agents cannot read them.
- **Grading is not adversarial.** The submitted code runs in the same checkout, and usually
  the same process, as the tests. A pass needs the validated test cases in the report, and
  the command may only start from files the fixture supplies, so a submission cannot
  pass by skipping the suite, printing a summary, exiting zero or swapping the script the
  command runs. One written to find the overlaid test files at run time and write a matching
  report itself still could: nothing the grader reads is out of its reach. The grade is
  objective for agents that do not know a grader exists, which is what a benchmark run is;
  it is not proof against a submission built to defeat it, and the container protects the
  host, not the result.
- **The command sees the tree under test and the hidden files, nothing else.** The reference
  and the faults are kept elsewhere, never mounted, and removed before entrant code runs.
- **The paths the hidden tests occupy are overwritten, nothing else.** Runner configuration
  the fixture does not supply (a `vitest.config`, a `conftest.py`, the lockfile) is the
  submission's, and the runner loads it. Put it among the hidden files to grade every head
  with the same configuration.
- **A suite file's benchmark carries no hidden tests.** Build the bench on the stack to have
  them.

### Calibrating the judge

The judge's calls (merge-ready, rubric scores) are an automated opinion. Nimbus measures them
against people who reviewed the same patches blind (`nimbus bench blind`, `nimbus bench
calibrate`; see [the CLI](cli.md#nimbus-bench-calibrate-and-nimbus-bench-blind)) and only
calls them **credible** on held-out patches nothing was tuned on. Each call is one review step's own
record on the job's pull request (`steps[].review: {pullRequest, headSha, verdict, rubric?}`), so its
verdict, judge, rubric and reviewed commit belong to the same review; a revision after it can't be
mistaken for what it judged. Until then every tier
recommendation carries `advisory: true`. Nothing routes on it, and the app and `report` say
so.

Limitations:
- A calibration holds for the judge model, the rubric version and the kind of patches in its
  dataset. A new judge, rubric or domain needs a new dataset version.
- Tuned weights are fitted to a few dozen patches: use them only once the held-out split
  agrees.
- Human labels disagree too. Check the reviewers' own kappa before trusting either.

### Benchmark vs production

After a benchmark has routed its tiers (and the reviewer is calibrated), check those routes
against real work: `GET /agent-jobs/benchmarks/{benchmarkId}/production`, `nimbus bench production
BENCHMARK_ID`, or **Compare with production** on the Benchmarks tab. It is read-only. Nothing here
changes a routing config.

Two populations are summarized separately and never pooled:
- **Benchmark:** the benchmark's own jobs, each task at the tier its jobs report.
- **Production:** jobs finished in the window (`since`/`until`, default the last 30 days) that
  no benchmark dispatched and no smoke test sent, of one job kind (`kind`, default the kind the
  run's jobs ran as; Updraft's event carries no workflow id). `stack` and `repository` narrow it.
  A production job counts only with a known outcome, a difficulty tier
  (`routing.assessedTier`) and a model; the rest are counted in `production.excluded`.

They are joined on **tier × model**: each `rows[]` entry has both sides' decided-job counts,
success rate with a 95% Wilson interval, mean cost per job and median duration (each over the
jobs that reported it, with how many did), and the production − benchmark difference in success
rate with a Newcombe interval. Merge readiness is graded only in the benchmark and merges only
happen in production, so each is reported on its own side (`benchmark.quality`, `production.approval_rate`)
and never differenced. `coverage` says how many joinable production jobs ran a model the
benchmark tested at their tier.

Each row is flagged where its numbers may not transfer:

| Flag | Meaning |
|---|---|
| `sparse` | Fewer than 20 decided jobs on a side, or a side missing. |
| `config_drift` | Production ran under a config version the benchmark didn't, or the benchmark's is unknown. |
| `selection_bias` | Most of the row's production jobs were tier-routed: the model was chosen for the issue. |
| `workload_mismatch` | Production jobs from repositories the benchmark never ran on. |
| `trend_shift` | The row's production success rate in the window's later half is distinguishable from its earlier half. |
| `inconsistent` | Production and benchmark success rates are distinguishable. |
| `ambiguous_join` | Two benchmark arms ran the same model. The row's benchmark side is the recommended arm's, and no difference is drawn. |

The comparison is observational, and it says so (`caveat`): production issues aren't the
benchmark's, the router chose each job's model, and people merge where the benchmark's reviewer
grades. A gap may be the work, the selection or the model.

`proposals[]` sets each tier's recommended route beside what production runs that tier on now
(its most common model). Every proposal has `requires_human_approval: true` and `applied:
false`. Its `status`:
- `proposed`: the route differs from production and nothing holds it.
- `hold`: config drift anywhere in the tier (the current route's jobs included), a benchmark
  arm under 20 decided jobs, another arm on the same model, or production doing
  distinguishably worse with that model in that tier than the benchmark did.
- `no_change`: production already runs the tier on that model.
- `none`: the benchmark named no route for the tier, with its reasons.

An advisory recommendation (judge not yet calibrated) says so in `reasons`. Each proposal that
would change routing carries `rollback` criteria fixed before the change: watch the first 20
decided jobs on the new route, roll back if their success rate's 95% upper bound falls below the
floor (the current production rate, or the benchmark's with no production history, less 5
points), or if their mean cost per job exceeds 1.5× the reference, and re-run the benchmark
before keeping the route under another config version. A scheduled run (#51) can call the same
route to watch these over time.

### Judge calibration

Randomly sample immutable patch revisions, including failures. Have people
label the same patches independently with author and model information hidden.
For each patch use the same opaque ID for every rater. Save labels like
`{"reference":{"p1":true,"p2":false},"judge":{"p1":true,"p2":true}}`
where true means ready. From the server directory run
`uv run python -m nimbus.agentjobs.calibration reviews.json`.
The output includes agreement, its Wilson interval, Cohen's kappa, counts of
false approvals and rejections, and IDs for adjudication. Kappa is null when
both raters always give the same constant label. Repeat with a second judge
or a second review of the same patches to measure consistency. Keep calibration
samples separate from final evaluation cases.

## Comparing two attempts

The reports above are about arms. This is about two single attempts: what each one's
trajectory recorded, whether they are attempts at the same thing, and what the pair can
support. In the app, press **Compare** beside a task on the Benchmarks tab and pick each side
by task, arm and trial, or tick two runs on the History tab. The API is
`GET /attempts/compare` with, for each side, a source and an id:

| Source | Id | Its steps |
|---|---|---|
| `native_run` | A run's id | Every tool call the run recorded, in order: input, output, time and error. |
| `updraft_job` | A job's `{stack}#{jobId}` | The job's steps, in order. Each is a summary of one agent run: who ran, on which model, what it used, how it ended. The step the job is [credited to](#the-api) is marked. |

The two are read by separate rules and either may be on either side. Whatever an attempt did
not record is `null` and named in `missing_fields`: a cost nobody reported is never `0`, and a
model nobody named is never filled in from another step.

**Flags** say where the two do not match, or cannot be shown to:

| Flag | Meaning |
|---|---|
| `same_attempt` | Both sides are one attempt. |
| `different_task` | Their task ids (for a run, the suite case it answered), issues, or issue texts (for two runs, prompts) differ. Any one that differs is enough, whatever else agrees. |
| `unverifiable_task` | Nothing that identifies the task was recorded on both sides. |
| `different_starting_revision` | They started from different commits. |
| `unverifiable_starting_revision` | A job is on one side, and a side has no starting commit. Runs never have one, so a run beside a job always carries this. |
| `mixed_evidence_levels` | One recorded more than the other: every call, step summaries, totals only, or the outcome only. |
| `outcome_unresolved` | A side did not end in a known success or failure. Jobs are judged as in every report above. |

**`paired_conclusion`** is what the pair supports, and nothing in the app goes past it:

- `none`: any flag but `mixed_evidence_levels` refuses a conclusion. `reasons` lists which.
- `outcome_only`: how the two ended compares, and nothing else. This is the most that mixed
  evidence, or two jobs, can support.
- `detailed`: both recorded every tool call, so what they did, used and took compares too. It is
  still one pair, and says nothing about the arms: that is what a benchmark's report is for.

**Who may compare what.** On a stack with sign-in, a run is compared only by the person who made
it: anyone else gets `403 trajectory_restricted`, naming the side and nothing else. Jobs, and
runs from before runs kept their user, belong to the stack, so anyone granted it may compare
them.

**Export JSON** saves the API's answer as it is. Values under secret names (`api_key`,
`Authorization`, `password` and the like) and in text such as `password=…` are replaced by
`[redacted]`, as is the same secret wherever else the pair repeats it. A secret that nothing
names is not recognised, so read an export before sharing it.

### Filtering, sharing and exporting comparisons (#126)

`nimbus.agentjobs.trajectory_export` reads a comparison document and
returns new ones, never mutating its input. `filter_comparison` narrows
both lanes by action type, file and errors — all given criteria must
match — and reports `counts`, the filtered count beside the full total
for each side, plus the `filters` applied; a metric's supporting event
ids are pruned to the surviving events with `supporting_counts` keeping
the filtered and full counts apart, and no criteria means a reset that
returns the full comparison. `swap_comparison` exchanges the two sides —
attempts, metric values, supporting ids, source and coverage — and
recomputes each delta against the new baseline, the percent `None` on a
zero baseline. `share_link` builds a URL carrying only the stored
`left_id`/`right_id`/`left_source`/`right_source`; local attachment
content and names never enter the URL, their presence sets
`requires_reattachment` so the recipient knows to attach the trace
again, and a side the viewer may not see refuses the link with error
code `trajectory_restricted`, naming the side and no identity.
`export_json` and `export_html` write the comparison redacted — tool
input/output, arguments and raw payloads dropped, secret keys and
secret-looking strings replaced with `[redacted]` — as deterministic
sorted-key JSON that round-trips, or as a standalone offline HTML
document with no remote resources, no script and all untrusted text
escaped. Run as `python -m nimbus.agentjobs.trajectory_export`, the
module reads `{comparison, filters?, swap?}` as JSON on stdin and writes
the same engine's filtered/swapped comparison as redacted JSON on
stdout, so the CLI and the UI apply identical rules. The comparison
panel exposes the same controls: filter by action type, file and errors
with a reset, swap sides, copy a share link with its reattachment note,
and download the JSON or HTML export.
