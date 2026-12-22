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
- #116 would replay events for jobs that finished before a tenant opted in.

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
   `{"enabled":true}`. Events start from that point: earlier jobs are not sent (#116 tracks a
   replay).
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
| `GET /agent-jobs/benchmarks` | Benchmarks seen in a window (see [Benchmarks](#benchmarks)). |
| `GET /agent-jobs/benchmarks/{benchmarkId}` | One benchmark, compared task by task. |
| `PUT /agent-jobs/benchmarks/{benchmarkId}/grades` | Record the hidden-test grade of the benchmark's jobs (see [Hidden tests](#hidden-tests)). |
| `PUT /agent-jobs/benchmarks/{benchmarkId}/grading` | Record which tasks hidden tests grade and the validation each is held to. With `/grades`, the only writes under `/agent-jobs`. |
| `GET /agent-jobs/benchmark-comparison?benchmark=A&benchmark=B` | Whether benchmarks are comparable. |
| `GET /agent-jobs/benchmarks/{benchmarkId}/production` | The benchmark's tier routes beside production outcomes (see [Benchmark vs production](#benchmark-vs-production)). |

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
   - **Hidden tests, Nimbus's own.** `nimbus bench grade` runs each task's hidden tests on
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
| Keep | The suite's **grading remote** (`grading.remote`): a private git repository that is not the benchmark repository | The hidden tests at a frozen commit (`hidden_tests.ref` and `sha`), a known-good `reference` solution, and optional `faults` (deliberately broken solutions). Or one freeze commit holding all of them for every case, as files and patches ([`fixture_source`](cli.md#two-fixture-sources-refs-or-a-freeze-commit)). |
| Qualify | `nimbus bench validate`, on the machine that holds the suite | Isolation, the base gate, the reference gate, repeats and fault sensitivity. An `ok` task is recorded for exactly what was checked. |
| Qualify (stored benches) | `validate_bench` (MCP), `POST /benches/{id}/validate` | The same gates by the same code, on a machine the stack starts (CodeBuild, or a MicroVM). See [below](#validating-hidden-tests-on-the-stack). |
| Dispatch | `nimbus bench run` | Refuses a task whose hidden tests have no `ok` record. Records on the stack which tasks are graded and under which validation (`PUT /agent-jobs/benchmarks/{id}/grading`: task ids, validation keys and the hidden commit, nothing of the tests), and dispatches nothing if that fails. Sends Updraft the issue and the `base` commit, nothing else. |
| Grade | `nimbus bench grade`, after the jobs finish | Each job's pull request head, the hidden paths over it, the command, in the suite's container image. The run is read from its JUnit report and held to the test cases the reference ran. |
| Grade (stored benches) | `grade_bench` (MCP), `POST /benches/{id}/grade` | The same grading by the same code, on a MicroVM per job. See [below](#grading-finished-jobs-on-the-stack). |
| Record | `PUT /agent-jobs/benchmarks/{id}/grades` | One grade per job: `{status, reason, passed, failed, total, sha, head_sha, validation, tests_digest, duration_ms, graded_at, graded_by}`, stored beside the bench (`BENCHMARK#{id}` / `GRADE#{stack}#{jobId}`), up to 200 a request. Held to the same rules as `record_bench_grades`, by the same code: each to its job and the task's recorded definition; the same grade again changes nothing; a different one is refused per job unless the body has `regrade: true` and a `justification`, kept with the superseding grade in the job's history; a grader `error` is kept as an attempt, never a grade. The commands' output stays on the grading machine. |
| Record (stored benches) | `POST /benches/{id}/validations`, `POST /suites/{id}/revisions/{rev}/validations`, `POST /benches/{id}/grades` | The same evidence recorded for a bench or suite built on the stack (the `record_bench_validation` and `record_bench_grades` MCP tools): held to the task's frozen grading fixture, idempotent, history kept, nothing run. See [Grading evidence](mcp-server.md#grading-evidence). |
| Report | `GET /agent-jobs/benchmarks/{id}` | `hidden_tests`, `hidden_tests_passed` and `head_sha` on every trial; `hidden_test_pass_rate` per arm, tag, tier and input size; the `hidden_tests` pair; for a graded benchmark, `grading.ungraded_jobs` and `grading.stale_jobs`. For a stored bench, each graded task is held to the validation of its fixture and each pinned task to its `base`; a task whose fixture's current validation is not `ok` counts no grade and is in `grading.invalidated_tasks`. |

A grade's `status` is `passed`, `failed`, `error` (the grader could not run or timed out, its
report could not be read, or the job's pull request has no recorded head: it says nothing of
the code) or `not-run` (the job opened no pull request). A `failed` grade with a `reason`
failed without a failing test case: no report, a non-zero exit, or other test cases than the
validated ones. A redelivered `Job Finished` event rewrites the job's item and leaves its
grade alone.

A grade counts only for the head it ran on, and only if it was made under its task's
**validation**: the one grading definition (hidden commit, paths, command, report, count,
image, base and reference) every arm and trial of the task is held to. The stack keeps each
task's (`BENCHMARK#{id}` / `GRADING`); a benchmark that recorded none uses the validation its
grades share. A task whose jobs were graded under different validations (a regrade that
reached only some teams, a changed command) is listed in the report's `grading.mixed_tasks`
or named in `grading_issues`, and no ranking rests on it until all are graded again.

#### Stored fixtures

A task's hidden tests, reference and faults can be kept in Nimbus instead of a grading remote.
A stored fixture is a directory laid out as a freeze commit's case is:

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
  may list and (with `bench:write`) upload, but never read content back. Another user's fixture is "not found".
- **Validating.** `validate_bench` runs the same gates, in a MicroVM only
  (`BENCH_VALIDATION=microvm`): the broker hands the run its files. On CodeBuild the task is
  refused with `stored_fixture_needs_microvm`. That is the only way: evidence recorded by hand
  (`record_bench_validation`, and the bench and suite `validations` routes) is refused, since
  only the broker compares it with the files stored.
- **Isolation.** There is no commit to look for, so the gate looks for the files: none of
  their contents may be in the history of any branch, tag or pull request of the benchmark
  repository. A file `base` already has at the same path is a support file and may be; blank
  files are ignored. It finds exact copies only, not an edited one. A fixture whose every
  hidden file is in `base` fails as `nothing_hidden`. So does one whose tests all pass on the
  reference without the files that are not in `base`: another file beside a public test hides
  nothing, whether the fixture holds that test or the command finds it in the repository.
- **Grading.** By `grade_bench` only ([below](#grading-finished-jobs-on-the-stack)): the CLI
  does not read stored fixtures, and a grade recorded by hand is refused.

### Grading finished jobs on the stack

`grade_bench` (`POST /benches/{id}/grade`) grades a stored bench's finished jobs with no CLI:
each job whose task is validated, and which has no grade of its head under that validation,
gets a MicroVM of its own. It fetches the job's pull request head, lays the hidden files over
it and runs the command in the task's pinned image with no network, as `nimbus bench grade`
does. It works for every kind of fixture. It needs `BENCH_VALIDATION=microvm`: a CodeBuild
machine's role reaches more than one run, and this runs entrants' code.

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

`validate_bench` needs a machine that runs containers and read access to the grading remote. Both are
off until you set them up, once per stack:

1. Let the deploy role create it: with administrator credentials, once per account,
   `make deploy-role-policy DEPLOY_ROLE=<AWS_DEPLOY_ROLE_ARN> DEPLOY_REGION=us-east-1`. It
   attaches one policy (`infra/deploy-role-policy.yaml`) to the existing role, scoped to this
   stack's validator resources, and changes nothing else about it. Do this before deploying
   this version at all: the credential's (empty) secret is created even with the flag off.
   It also creates the validator role's permissions boundary, the most that role can ever do,
   without which the role cannot be created. The boundary limits this policy's grants only:
   a deploy role whose other policies allow `iam:*Role*` broadly can still go around it, and
   whoever can change the project can have a build read the grading token.
2. Deploy with `make deploy-backend BENCH_VALIDATION=true`. In CI, set the GitHub
   environment's `BENCH_VALIDATION` variable to `true`. This adds a CodeBuild project, its role
   and a log group. A later deploy without the flag removes them; the credential stays.

   **Or in a Lambda MicroVM (experimental):** `BENCH_VALIDATION=microvm` instead of `true`, for
   `make` and the variable alike. The tool, the gates, the credential and the evidence are the
   same; the project is replaced by a MicroVM image, which the deploy waits for Lambda to build.
   A microVM has no docker daemon, so the pinned image is unpacked and the command runs in it
   under a sandbox (bubblewrap, `server/nimbus/worker/microvm`), again with no network. Where the
   sandbox cannot be made the run fails `container_runtime_unavailable`; it never runs outside
   it. Unlike under docker, the image's own files are read-only: tests may write to the checkout,
   `/tmp`, `/var/tmp` and `/run`. An image with zstd layers cannot be unpacked
   (`image_pull_failed`; the log names the reason). If you applied the policy of step 1 before
   this existed, or before the broker below did, apply it again first.

   Every user's hidden tests run under the microVM's one role, so that role reaches nobody's
   data: it can write logs, read the validator's own package and call one function, the broker
   (`BenchValidatorBroker`, `server/nimbus/agentjobs/validation_broker.py`). The broker answers
   only to a run's one-time token. It hands out that run's fixture and the grading token once,
   checks and records its result for the run's own user, and ends its microVM. A result that says
   anything but counts, hashes and names the broker knows is refused whole (`report_invalid`),
   and only the first one a run accepts counts. In the microVM
   the tokens stay with root: git asks root for the grading one, and root forgets it before the
   first test runs. CodeBuild has no broker: its role reads the secret and every validation item.
3. Create a fine-grained GitHub token with read-only *Contents* on two repositories, the
   grading one and the benchmark one, and store it with `make set-grading-credential` (from
   stdin) or in the secret `/nimbus/<stack>/grading-credential` as `{"token": "..."}`. Only
   the validator can read it (its role in CodeBuild, its broker for a MicroVM). The server cannot, Updraft's GitHub App is not involved,
   and no container is given it. SSH remotes of github.com are fetched over HTTPS with it.

The token reads the benchmark repository, so the isolation gate asks for the hidden commits
with at least an entrant's access there, as the CLI's does. A build log (CloudWatch, 30 days)
carries a failure's full message, which may name a file of the case, never a command's output.
Images are pulled without registry credentials, on x86_64: a private image, or one pinned to an
arm64-only digest, needs the CLI. How it behaves:
[Validating on the stack](mcp-server.md#validating-on-the-stack).

What this does not do:
- **Isolation is checked with the grader's own git credentials.** `validate` proves the hidden
  ref, the reference and the faults (or the freeze commit) cannot be fetched from the
  benchmark repository by name or by commit. It does not check who can read the grading
  repository itself: keep it private. It cannot see Updraft's agent sandbox, so keep the grading remote outside the
  installation Updraft's GitHub App can reach.
- **Grading is not adversarial.** The submitted code runs in the same checkout, and usually
  the same process, as the tests. A pass needs the validated test cases in the report, and
  the command may only start from files the hidden commit supplies, so a submission cannot
  pass by skipping the suite, printing a summary, exiting zero or swapping the script the
  command runs. One written to find the overlaid test files at run time and write a matching
  report itself still could: nothing the grader reads is out of its reach. The grade is
  objective for agents that do not know a grader exists, which is what a benchmark run is;
  it is not proof against a submission built to defeat it, and the container protects the
  host, not the result.
- **The command sees one case, not the grading repository.** Each run gets a new repository
  holding only the tree under test and this task's hidden files. The reference, the faults and
  other cases are fetched elsewhere, never mounted, and removed before entrant code runs. With
  `--host` that code still runs as you, with your files and git credentials: use an image for
  code you do not trust.
- **The paths the hidden tests occupy are overwritten, nothing else.** Runner configuration
  the hidden commit does not supply (a `vitest.config`, a `conftest.py`, the lockfile) is the
  submission's, and the runner loads it. List it among `paths` to grade every head with the
  hidden commit's configuration.
- **Benches built in the app or by the MCP tools carry no hidden tests.** They are graded by
  `nimbus bench grade --suite` with a suite file naming the same task ids.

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
