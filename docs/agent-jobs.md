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

On Updraft's side (software-factory-cli):

- #110 publishes the event, and #111 adds each step's model and usage. Both have shipped.
- #112 adds pinned benchmark dispatch and is in progress.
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
| `GET /agent-jobs/benchmarks` | Benchmark runs seen in a window (see [Paired benchmarks](#paired-benchmarks)). |
| `GET /agent-jobs/benchmarks/{runId}` | One benchmark run, compared case by case. |
| `GET /agent-jobs/benchmarks/{runId}/production` | The run's tier routes beside production outcomes (see [Benchmark vs production](#benchmark-vs-production)). |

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

To answer "which model should we use" quickly, run a paired benchmark: the same issues, once per
model. That needs software-factory-cli #112. Jobs it dispatches carry a `benchmark` field, and
this comparison leaves them out by default, so benchmark results never mix into the real-work
numbers.

## Paired benchmarks

A benchmark (software-factory-cli #112) dispatches the same cases once per arm. Each job carries
`benchmark.runId`, `caseId` and `arm`. Every arm got the same work, so the report compares arms
case by case and reports `basis: "paired"`.

**`GET /agent-jobs/benchmarks`** lists the runs with jobs finished in the window: `run_id`,
`arms`, `case_count`, `trials` (the highest trial some job reported; 1 without trials), `jobs`,
`first_finished_at` and `last_finished_at`, most recent first.

**`GET /agent-jobs/benchmarks/{runId}`** reports one run. It takes these query parameters:

| Parameter | Default | Meaning |
|---|---|---|
| `since`, `until` | the last 30 days | The window, by finish time, as for `compare`. |
| `stack` | – | Keep only jobs from this Updraft stack. |
| `arm`, `case` | – | What the run dispatched, repeated once per value (`?arm=a&arm=b&case=c1`). A listed case/arm with no job yet is reported `pending`. Without them only arms and cases some job reported are known. |
| `trials` | `1` | How many times the run dispatched each case and arm (1–20). Each trial with no job yet is `pending`. If some job reports a higher trial, that many are shown. |

`arm` and `case` must be ids Updraft's dispatch accepts (`^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$`), or
the request is refused with `400 invalid_benchmark_id`. One report covers at most 16 arms, 500
cases, 20 trials and 8,000 case × arm × trial cells in all, counting those asked for and those
seen on stored jobs; more is `400 benchmark_too_large`, refused before anything is built.

A run with no job in the window answers `404`, unless `arm` and `case` describe it. Then every
result is `pending`, so a runner can poll from the moment it dispatches. Poll until `complete` is
`true`, which means no case/arm (and no trial of one) is `pending`.

### Building benchmarks in the app

A run can also be built in the Benchmarks tab instead of from a suite file. This needs the
stack connected to Updraft (#105, software-factory-cli #241):

- **`UpdraftUrl`**, Updraft's well-known URL (`make deploy-backend
  UPDRAFT_URL=https://updraft.<domain>`): `https`, with no user info, query or fragment
  (`http` only to exactly `localhost`/`127.0.0.1`/`::1`, for local development). The server calls `{UpdraftUrl}/api/benchmark/...`,
  which Updraft's CloudFront forwards to its API; the two stacks may be in different accounts.
- **An API key** for this installation, created in Updraft with the scopes
  `benchmark:read` (the catalog), `benchmark:dispatch` (jobs) and `benchmark:validate`
  (validations). It is sent as `x-api-key` and kept in the stack's Secrets Manager secret
  `/nimbus/<stack>/updraft-api-key` (`UpdraftApiKeySecret`). Set or rotate it on the app's
  **Settings** screen: it is write-only there, showing only the key's first characters and
  when it was set. From a terminal, `make set-updraft-key` does the same: it reads the key
  from stdin (a hidden prompt, or a pipe) and writes it through a private temp file, so it is
  never on a command line. No deploy parameter carries it, and the stack creates the secret
  empty, so no deploy ever overwrites it. A key is one URL-safe ASCII token of 16-512
  characters (letters, digits, `_.~+/=-`); anything else is refused, and a stored value that
  is not one is never sent (`400 updraft_key_invalid`). A local server reads `NIMBUS_UPDRAFT_URL` and
  `NIMBUS_UPDRAFT_API_KEY` from its environment (an environment key wins over the secret,
  and cannot be changed from the app).

`GET /settings/updraft` shows the connection: `url`, `auth` (`api_key` or `none`),
and the key's `prefix`, `set_at` and `source` -- never the key. `PUT
/settings/updraft/api-key {api_key}` sets it (`409` when the key comes from the
environment, `400 updraft_key_store_unavailable` on a server with no secret).

When Updraft refuses the key, the API says so rather than passing its status on (a `401`
from Nimbus means *your* session ended):

| Updraft answers | Nimbus answers | Means |
|---|---|---|
| `401` | `502 updraft_key_rejected` | the key is missing, unknown or revoked: set a current one |
| `403` (scope check) | `502 updraft_scope_missing`, `detail.scope` | the key lacks the route's scope |
| `400 updraft_unavailable` | (no call made) | no URL (`detail.missing: url`) or no key (`api_key`) |

A `403` that names another disposition (`actor_not_allowed`, say) is still Updraft refusing
the request, recorded on the cell as before.

The API key is the only way in: Updraft's benchmark routes no longer accept SigV4
(software-factory-cli #242), so the old `UpdraftApiId`/`UPDRAFT_API_ID` fallback and its
`execute-api:Invoke` grant are gone (#109). A stack without `UpdraftUrl` and a key is not
connected to Updraft.

A **bench** is what `nimbus bench run` records on one machine, stored in the shared table
instead (`BENCH#<run id>`):
- its repository, workflow, actor, pinned config version, judge and trials;
- its arms, each named with the Updraft agent it runs;
- its cases, each with an issue, hidden tests pinned to a commit, and tags;
- how dispatching each cell went (`CELL#...` items).

The forms are filled from Updraft's catalog (`GET /benchmark-catalog`, which is
software-factory-cli's `GET /api/benchmark/catalog`). It lists the benchmark workflows,
the agents that can be an arm or the judge, the open `updraft:benchmark` issues, and the
`refs/updraft/hidden/*` refs with their commits.

- `POST /benches` creates one, pinning the active config version.
- `POST /benches/{run_id}/arms` and `POST /benches/{run_id}/cases` append to it, under the
  same rules as a resumed `nimbus bench run`:
  - arms and cases may be added, and a case's tags changed;
  - an arm's agent, and a case's issue or hidden tests (ref, paths, command,
    `expectedTotal`), may not change, because the arms already run would no longer be
    comparable. Name a new arm or case instead.
- `POST /benches/{run_id}/preflight` says what a dispatch now would do, before anything is
  sent (below). It writes nothing and dispatches nothing.
- `POST /benches/{run_id}/dispatch` `{pass, plan, acknowledge}` sends up to 40 cells that have not
  been dispatched and returns how many remain; the app calls it until none do. A cell Updraft
  refused (for example, an issue without the label) is recorded and tried again on the next
  dispatch. One Updraft already took is never sent again. The first call of a pass runs the
  preflight again: a blocker is refused (`409 preflight_blocked`), and warnings are refused
  (`409 preflight_unacknowledged`, with the current `acknowledge` in `detail`) unless
  `acknowledge` names them as they are now. Later calls of the same pass go on. Every call
  names the preflight's `plan`, a fingerprint of what would be sent (each arm and agent, each
  case's issue, hidden tests and pinned base, trials, judge, config version), and is refused
  (`409 preflight_plan_changed`) once the bench is another plan: an arm or case appended or a
  base pinned after the preflight, seen before the freeze, on a freeze that lost a race and
  read the bench again, or between batches. Then check the preflight again.
- `POST /benches/{run_id}/cases/{case_id}/validate` `{base, reference}` checks a case's hidden
  tests before agents are spent on it (software-factory-cli #236). Updraft runs them with no
  agent, in the grading sandbox: at `base` (where an arm starts) they must fail, and at
  `reference` (a known-good solution) they must pass with exactly `expectedTotal` tests. Only
  a case with hidden tests and `expectedTotal` can be validated. The validation is kept on the
  case. `POST .../validation/refresh` reads it from Updraft again until it finishes, and the
  app does that every 15 seconds while one runs. The result is `valid`, `passes_on_base`,
  `fails_on_reference`, `count_mismatch` or `error`. The key needs the `benchmark:validate`
  scope.

`GET /agent-jobs/benchmarks/{run_id}` reads the stored bench, so its report lists every arm,
case and trial dispatched (pending until each job finishes), from any device. It also adds
`progress` (dispatched, refused, unsent) and `tags`, the per-tag rates. Its window starts at
the bench's creation. `GET /agent-jobs/benchmarks` lists stored benches too, including those
with no finished jobs yet.

### Suite versions and repeatable experiments

A bench is one run: its cases, arms and dispatched cells together. A **suite version**
separates what is measured from the run that measures it (#96). It is a content-hashed,
immutable snapshot of a set of cases, stored as `SUITE#<suite id>` / `REV#<revision>` in the
shared table, and any number of runs are launched from it.

What a version holds, all covered by its `hash`:
- the repository;
- per case, the issue with a fingerprint of its title as the catalog showed it, the pinned
  base commit every arm starts from, the hidden tests (ref, pinned SHA, paths, command,
  `expectedTotal`), and the reference validation evidence. A validation is kept only when it
  finished at exactly that base and hidden-test commit;
- each case's tags and difficulty (`easy`, `medium` or `hard`).

A case without a pinned base cannot be in a suite: validate or pin it first. Cases are kept
in id order, so the same cases give the same hash wherever they came from.

**Versions never change.** Each one is written once, conditionally on its key not existing.
- `POST /suites {suite_id, bench}` snapshots a stored bench's cases. With Updraft connected,
  it reads issue titles from the catalog.
- `POST /suites {suite_id, from: {suite_id, revision}}` clones a version under another id
  (same hash), or revises it under the same id. `difficulty`, `tags` (maps by case id) and
  `drop` (case ids) change cases on the way.
- `POST /suites {suite_id, document}` imports an exported version. A document that carries
  its `hash` must still match it, so an edited export is refused rather than taken as the
  original. Remove `hash` to import the edit as a new revision.
- Any change makes the suite's next revision, with `parent` naming the one it came from.
  Saving content identical to the latest revision returns that revision (`created: false`).
  A suite stays on one repository.
- `GET /suites`, `GET /suites/{id}` and `GET /suites/{id}/revisions/{n|latest}` read them.
  The last is the export document.

**Launching** (`POST /suites/{id}/revisions/{n|latest}/launch {workflow, arms: {name:
agent}, judge?, trials?, actor?, run_id?}`) creates a bench with the version's cases, frozen
from the start, and an experiment `manifest`. The manifest records:
- the suite version, repository, workflow, actor and config version;
- the judge and every arm, with the agent, adapter, model and effort the catalog showed at
  launch;
- the rubric version and the trial plan (cases × arms × trials), with a digest of what each
  case is dispatched with (issue, base commit, hidden tests), so a case changed under the same
  id fails the check.

Its `hash` covers all of it. Arms and cases cannot be added to such a bench (`409`), and
every dispatch checks the bench still matches its manifest, before the preflight's plan
check (#97), so resuming a run
(`POST /benches/{run_id}/dispatch` again) sends exactly what was planned.

**Changed issues.** Updraft gives an arm the live issue, so an issue edited since its case
was captured is another task under the same number. Each case keeps a fingerprint of its
issue: the title, plus a digest of the body when the catalog shows it (`body` or
`bodySha256`).
- A launch on a changed issue is refused (`409`, `detail.issue_drift`).
- Every dispatch of a launched run checks again, so a resume is refused too.
- `accept_issue_drift: true` (CLI `--accept-issue-drift`, or the app's checkbox at launch)
  runs it anyway, and records the drift on the run (`issue_drift`). Such a run never compares
  with another.
- To measure on the new text, make a new suite revision instead.

A case's task is **verified** only when both the title and the body digest match the
captured ones. A missing digest never counts as a match. A case is **unverified** when:
- the catalog does not list the issue (for example, the list is truncated);
- the catalog does not show the body (today's catalog lists only number and title);
- the case captured no body.

Unverified tasks don't block a launch or a dispatch. Each launch and dispatch records them on
the run (`task_unverified`, by case id with the reason), and once recorded they stay. Such a
run is descriptive only: it compares with no other run ("task text unverified for N
case(s)"). The CLI prints the cases, and the app shows them on the run.

**Comparing runs.** Two runs compare only when their suite hash and their *grading identity*
match, every task of both was verified, and neither ran a changed issue. The grading identity is the suite hash, workflow, judge (agent, adapter, model, effort)
and rubric version. The arms may differ, which is the point when comparing model releases, and
so may the config version that brought them. A run not launched from a suite version is
descriptive only and never compares.
- `GET /suites/compare?run=A&run=B` says whether runs compare and, if not, why.
- `GET /suites/{id}/revisions/{n}/runs` lists the runs of a version's cases, under any suite
  id, each with its grading identity.

In the app, the **Suites** panel on the Benchmarks tab does all of this: snapshot the open
bench, import, open a version, export it, clone or revise it, launch a run, and see whether
its runs compare. From the terminal, use `nimbus bench suite` (see
[the CLI](cli.md#nimbus-bench-suite)).

### The preflight

Before a bench is dispatched, the app's **Run** (and `nimbus bench run`, see the
[CLI](cli.md#the-preflight)) shows its preflight and asks for confirmation:

- **cells**: the case × arm × trial cells, how many are dispatched already (a resumed bench)
  and how many would be sent, per arm;
- **sample**: cases, arms and trials. Fewer than 20 cases is a `small_sample` warning; with
  fewer than 6, no exact McNemar test can call any difference between two arms significant;
- **validation**: each case's validation status (`valid`, `unvalidated`, `pending`, `stale`
  for another base or hidden suite than it will run, `failed`, `incompatible_base`,
  `no_hidden_tests`) and how many cases each covers;
- **availability**: the pinned config version against Updraft's active one, and whether each
  arm's agent and the judge can still run on it. When the versions differ, the catalog cannot
  vouch for the pinned one, so availability is `unknown` and that is a `config_changed`
  warning;
- **estimates**: each arm's and the total cost, and each arm's job time (p50, p90), from the
  stored jobs of the last 90 days credited to the same agent (`implement` jobs, benchmark jobs
  only when the agent has any). Cost is the whole job's `telemetry.costUsd`, the judge's
  included. A job that reported no cost is missing, never zero: the mean is over the jobs
  that did, `coverage` says how many that was (`partial_cost` warns when not all), and an arm
  with none has no estimate (`unknown_cost`). The total is then `null`, with
  `known_cost_usd` and `unknown_arms` instead. The 95% interval covers both the jobs' own
  spread and the uncertainty of the mean; it needs two costed jobs.

**Blockers** refuse the dispatch: no arms or cases, too many cells, a repository, workflow,
agent or judge Updraft no longer has on the pinned config, the judge as an arm's agent, hidden
tests without a pinned commit or on a public repository, and an **incompatible pinned base**:
a finished validation, at the case's pinned base and hidden suite, whose tests already pass
there (`passes_on_base`), so they would grade nothing.

**Warnings** need confirming: `validation_unvalidated`, `validation_pending`,
`validation_stale`, `validation_failed`, `unpinned_base`, `hidden_ref_moved` (the run still
uses the pinned commit), `hidden_ref_gone`, `config_changed`, `catalog_unavailable`,
`small_sample`, `unknown_cost`, `partial_cost`. Only cases with cells still to send raise
them. Each issue has a `code`, a `message` and its `subjects` (cases or arms). `acknowledge`
is a fingerprint of the warnings' codes and subjects: a new warning, or one about another case
or arm, needs confirming again. `GET /benchmark-cost-history?agent=a&agent=b` serves the same
per-agent history to the CLI.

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

After a benchmark has routed its tiers (and the judge is calibrated), check those routes
against real work: `GET /agent-jobs/benchmarks/{runId}/production`, `nimbus bench production
RUN_ID`, or **Compare with production** on the Benchmarks tab. It is read-only. Nothing here
changes a routing config.

Two populations are summarized separately and never pooled:
- **Benchmark:** the run's own jobs, each case at the tier its jobs report.
- **Production:** jobs finished in the window (`since`/`until`, default the last 30 days) that
  no benchmark dispatched and no smoke test sent, of one job kind (`kind`, default the kind the
  run's jobs ran as; Updraft's event carries no workflow id). `stack` and `repository` narrow it.
  A production job counts only with a known outcome, a difficulty tier
  (`routing.assessedTier`) and a model; the rest are counted in `production.excluded`.

They are joined on **tier × model**: each `rows[]` entry has both sides' decided-job counts,
success rate with a 95% Wilson interval, mean cost per job and median duration (each over the
jobs that reported it, with how many did), and the production − benchmark difference in success
rate with a Newcombe interval. Hidden tests exist only in the benchmark and merges only in
production, so each is reported on its own side (`benchmark.quality`, `production.approval_rate`)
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
benchmark's, the router chose each job's model, and people merge where the benchmark's judge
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

### The starting commit

Every arm and trial of a case must start from the same commit, or they did not get the same
work (software-factory-cli #239). A case is pinned to a **base** commit: `nimbus bench run`
resolves each case's `base` (the default branch when it names none) once and records it with
the run. In the app, give a case a full SHA when you add it, or let a `valid` validation pin it
to the base it ran on, whether Updraft answers at once or after a refresh. That happens only
before the case is *frozen*: the first dispatch of a bench freezes every case in it
(`frozen_cases`) before any job is sent, in a save conditional on the bench's version. A pin
saved first is what the dispatch sends; a freeze saved first stops the pin. A case frozen
unpinned stays that way, as a job whose answer was lost may have started it. Every dispatch of a pinned case sends it as `baseSha`.
A validation counts only for the case's pinned base and hidden-test commit. Validating a
pinned case always runs at its base.

Updraft echoes the planned commit on the job (`benchmarkBase.sha`), reports the commit its
workspace actually started from (`quality.startingSha`), and gives its own verdict
(`benchmarkBase.status`: `verified`, `incomparable` or `legacy_unpinned`). Events from before
software-factory-cli #240 sent `benchmark.baseSha` and `benchmark.startingSha`; those are still
read. The report compares them to the case's base: the stored bench's, else what the jobs were
dispatched with. Where Updraft gave a verdict on that pin, it decides: `verified` matches and
`incomparable` mismatches.
- A job that started elsewhere is `excluded` as `base_mismatch`.
- A job that does not say where it started is `excluded` as `base_unverified`. A job from an
  Updraft that predates #239 is one of these.
- Either one blocks the quality ranking and every tier's recommendation, with a warning.
- A case with no pinned base (a legacy run) is shown, but the report is descriptive only.

Each case in the report has `base: {planned, observed, status}`. `status` is `pinned`,
`mismatch` or `unpinned`, and `observed` lists the commits its jobs started from. Each trial
has `base_check` (`match`, `mismatch`, `unverified` or `unpinned`) and `starting_sha`.

### The judge

Benchmark dispatch turns review off, so without hidden tests a benchmark "success" only means
the agent's own verify commands passed. A run may name one judge (software-factory-cli #228):
an agent, never the arm's own, that reviews each arm's final head exactly once, with no revision
after it. That review is the job's `review` step, with the judge's agent, adapter, model and
effort, and `quality.acceptance` and `quality.findings` come from it. The report treats a
benchmark job's last `review` step as its judge.

- Each result has `judge_model`, `judge_verdict` and `judge_failed`, and each arm's summary has `judge` (below).
- `acceptance_met_rate` counts only judged jobs: acceptance with no review behind it is nobody's
  verdict.
- The report warns when the judge's verdict isn't one independent one:
  - the judge's model family is also an arm's (a judge may favour its own family's work);
  - arms were judged by different models;
  - some decided jobs have no judge review (how many, per arm).

  A run in which no job was judged gets none of these: it simply has no acceptance rate.

**What "success" means for a judged job.** The same as for any other: the arm's own work
succeeded. Updraft reports the *event's* outcome at the job level, which is the worst of the
arm's job and the judge's, so the report reads it like this:

| What happened | `outcome` / `updraftOutcome` | Review step `outcome` | Result | Acceptance, findings, verdict | Hidden tests, cost, usage, time |
|---|---|---|---|---|---|
| Arm succeeded, review completed with **ready-to-merge** | `succeeded` / `succeeded` | `succeeded` | `success` | counted | counted |
| Arm succeeded, review completed with **changes-requested** | `succeeded` / `succeeded` | `succeeded` | `success` | counted | counted |
| **Judge's run failed**, arm's `verificationPassed: true` | `failed` / `failed` (or `publish-failed`) | not `succeeded` | `success` | not counted | counted |
| **Judge's run failed**, arm's `verificationPassed: false` | `failed` / `failed` | not `succeeded` | `failure` | not counted | counted |
| **Judge's run failed**, no `verificationPassed` | `failed` / `failed` | not `succeeded` | `excluded`, `excluded_reason: "judge_failed"` | not counted | counted |
| **Arm failed** | `failed` / `failed` | no review step | `failure` | none | counted |

- A verdict never changes the outcome: a review that completes is a succeeded reviewer run
  whatever it concludes, and nothing acts on it (no revision, no merge). Read the verdict in
  the result's `judge_verdict` (`ready-to-merge` or `changes-requested`) and the criteria in
  `acceptance` and `findings`.
- A failed judge run (a crash, a timeout, a review that could not be posted) fails the whole
  job in Updraft, so the job's outcome no longer says how the arm did. Only what the judge
  alone produces is lost with it. The result has `judge_failed: true`, and:
  - **Not counted:** `acceptance`, `findings` and `judge_verdict`. The job is in no acceptance
    rate, and in the arm's `judge` it is under `failed`, not `judged`.
  - **Counted as for any finished job:** its hidden tests, in `hidden_test_pass_rate` and the
    `hidden_tests` pairs (they run apart from the judge), and its cost, tokens, tool counts
    and duration. The whole job's cost and duration include what the failed judge run spent;
    `mean_step_cost_usd` and the token and tool figures are the arm's step alone.
  - **Success, from the arm's own step.** A review is only queued once the arm published a
    head, so the implement step's `verificationPassed` decides it: `true` is a `success`,
    `false` a `failure`. With none reported the outcome isn't known, and the result is
    `excluded` as `judge_failed`: out of `success_rate`, cost per success and the `success`
    pairs only.
  - The implement step's own `outcome` isn't used: for a job of one arm Updraft reports the
    event's outcome there too, so it reads `failed` when only the judge did.
  - Each arm's summary has `judge_failed` (all such jobs) and `judge_failed_undecided` (those
    with no outcome, which are also in `excluded`), and `judge` is
    `{…, judged, failed, decided}`. The report warns with the count per arm. To get them
    judged, run them again under a new trial or run id.
  - A review step with no `outcome` (an older event) says nothing, and the job keeps the
    outcome it has.

**What a judged job carries.**

- `quality.acceptance` only when the issue has acceptance criteria, and `quality.findings` only
  when the review has a structured findings block. A judged job without criteria is judged and
  still not in `acceptance_met_rate`.
- The review step has `effort` only when the judge's profile sets one.
- A judge on the same provider as an arm (another model of it) uses the tenant's one key for
  that provider; on different providers each step gets only its own key.
- The judge is part of an arm's identity in Updraft but not of its job id. Resubmitting an arm
  with a different judge is `409 benchmark_identity_conflict`; to judge an arm again, use a new
  run id or trial.

### Trials

One job per case and arm can't tell a better model from a lucky run, so a run may repeat each
(software-factory-cli #227). A repeated job carries `benchmark.trial`, 1-based; a job without one
is trial 1. Each trial is its own job and is judged like any other.

- An arm's rates in `summary` count **trials**: three trials of ten cases is 30 in the
  denominator. Trials of one case aren't independent, so those intervals are narrower than the
  cases support, and the report warns about it. `small_sample` counts cases, not trials.
- `pairs` still compare **cases**, which are independent (see below).

The response has these parts:

- **`trials`:** how many trials each case/arm has in this report.
- **`cases`:** one result per case and arm, with `outcome` (`success`, `failure`, `excluded` or
  `pending`), `excluded_reason`, the job's `job_id` and `id`, `hidden_tests`, `acceptance`,
  `rounds`, `merged`, `cost_usd` (the whole job), `duration_ms`, `judge_model` (the model
  whose review `acceptance` is; `null` unjudged), `judge_verdict` and `judge_failed`.
  - Each result also has `trials` (one such result per trial, each with its `trial` number),
    `passes` (trials that succeeded), `decided` (trials that succeeded or failed) and `pass_rate`
    (`passes / decided`, `null` with none decided).
  - With one trial, the result's own fields are that trial's, as they always were. With several,
    `outcome` is `pending` until every trial has a result, then the majority of the decided
    trials: `excluded` when none was decided, or with `excluded_reason: "tied_trials"` when they
    split evenly. The per-job fields (`job_id`, `cost_usd`, …) are `null`: read them in `trials`.
  - Outcomes follow `compare`'s rules exactly. A `not_attributable` or `unresolved_outcome` job is
    `excluded` under that reason and is never counted either way. A job whose judge's run failed
    keeps the arm's own outcome where that is known (see [The judge](#the-judge)).
  - A job that was retried (`retried_as`) is replaced by its retry. Until the retry finishes, the
    case/arm is `pending`.
- **`summary`, per arm:** `success_rate`, `hidden_test_pass_rate` and `acceptance_met_rate`. Each
  is `{rate, interval, successes, trials}` with a 95% Wilson interval, or `null` with no data. The
  summary also has `mean_rounds`, `cost_per_success`, `cost_coverage`, `median_duration_ms`, and
  the counts `decided`, `excluded`, `judge_failed`, `judge_failed_undecided`, `completed` and `pending` (of trials). An arm with fewer than
  20 cases that have a decided trial is flagged `small_sample`.
  - `cost_per_success` is `null` unless every decided job reported its cost, so an arm whose
    unpriced jobs are its failures can't look cheap. `cost_coverage` is `{costed, decided}`.
  - If any job reports a hidden suite, every arm and family uses `hidden_test_pass_rate` as its headline. Otherwise the run reports `success_rate` for operations only.
  - Hidden tests count only on decided cases. `passed` is a pass, while `failed` and `not-run` are
    fails, because `not-run` means the agent never produced a head to test. `error` is the
    harness's failure, so it is left out.
  - Acceptance is met when every mandatory criterion is (`met == total`). `unverified` counts as
    not met. `acceptance_met_rate` counts only decided jobs a judge reviewed (see
    [The judge](#the-judge)).
  - **What ran the arm:** `agent`, `adapter`, `model` and `effort`, from the step each decided
    job is credited to (the one that wrote the code, as in `compare`), and `model_family`
    (`claude`, `mistral`, `gpt`, …, from the model id). Each is `null` unless every decided job
    agrees; `mixed` lists the values seen and `unreported` counts the jobs that named none.
    `model_family` can be set while `model` is `null`: two models of one family.
  - **Tool use:** `tool_error_rate` is `{rate, tool_errors, tool_calls, jobs}`: the credited
    step's tool errors over its tool calls, summed over the decided jobs that reported both
    (`jobs`). `rate` is `null` with no calls.
  - **Tokens:** `mean_input_tokens`, `mean_output_tokens` and `mean_cached_input_tokens`, of the
    credited step, over the jobs that reported each. Updraft's event doesn't send cached tokens
    yet, so the last is `null` until it does (read as `cachedInputTokens` or `cacheReadTokens`).
  - **Cost and time:** `mean_cost_usd` is the mean cost per decided job (the whole job, every
    step); `mean_step_cost_usd` is the credited step alone, so it leaves out a reviewer or
    judge. `duration_ms_p50` and `duration_ms_p90` are the whole job's duration, interpolated.
  - **Input size:** `input_size` is `{buckets, unreported}`. `buckets` has one entry for each of
    `<50k`, `50-200k` and `>200k`, by the credited step's input tokens (50,000 and 200,000 both
    fall in the middle bucket): `{bucket, jobs, success_rate, hidden_test_pass_rate}`.
    `unreported` counts decided jobs that sent no input tokens. Input tokens are the step's
    total across its turns, so this is a proxy for how much context the work needed, not the
    size of one prompt.
  - **`judge`:** `{agent, adapter, model, effort, models, model_family, judged, failed,
    decided}`: who reviewed the arm's decided jobs. `judged` of `decided` jobs carry a completed
    review, and `failed` had a judge whose run failed. The four identity
    fields and `model_family` are `null` unless every review agrees; `models` lists every model
    that judged.
- **`families`, per model family:** the same summary, over every arm whose `model_family` it is,
  plus `arms` (which those are). An arm with no single family, or nothing decided yet, is under
  `unknown`. A case counts once toward `small_sample` however many of the family's arms ran it.
- **`pairs`:** every pair of arms, on `metric: "success"` and, where both arms ran hidden tests,
  on `metric: "hidden_tests"`. Only cases both arms decided count. `a_only`, `b_only`, `both` and
  `neither` count those cases. `mcnemar_p` is an exact McNemar test on the discordant cases, and
  `distinguishable` means `adjusted_p < 0.05` after Bonferroni correction across arm pairs within the metric. `small_sample` flags fewer than 20 paired cases.
  - A case is paired only when every trial of it has finished on **both** arms. One with a trial
    still pending on either is left out of the counts, McNemar, `pass_rate_difference` and
    `cost_per_success`, and counted in `pending_cases`: a majority over the trials in so far can
    reverse. The report warns while any pair has such cases. An arm's own rates in `summary`
    count the trials finished so far, so they are provisional until `complete`.
  - With several trials a case passes for an arm when most of its decided trials did. A case
    where either arm's trials split evenly has no majority: it is left out of the counts and
    McNemar, and counted in `ties`.
  - `pass_rate_difference` is `{mean, interval, cases}`: each case's pass rate on `a` minus its
    pass rate on `b`, averaged over the cases both decided (ties included). `interval` is a 95%
    percentile bootstrap that resamples cases (1,000 resamples, fixed seed, so the same jobs
    always give the same interval); it is `null` with fewer than two cases.
  - A `success` pair also has `cost_per_success: {a, b, cases}`: each arm's cost per success over
    the cases both arms decided and both reported a cost for (`null` when there are none). This is
    the cost to compare arms on.
- **`pending`** (a count), **`complete`**, **`warnings`**, `window` and `truncated`.
  - When arms ran on different adapters, a warning names them: those arms differ in model *and*
    harness, so a gap between them isn't the model's alone.

The event's `quality` object (software-factory-cli #223 and #224) is stored with the job as sent,
in snake_case. It holds `acceptance`, `findings`, `tests`, `checks` and `hidden_tests`, all
optional and all counts.

## Benchmark grading v1

Use `primary_metric` for the entire run. Supply all expected arms, cases and trial
counts so missing submissions appear as pending. Check each pair's
`ranking_eligible` and `distinguishable` before drawing a conclusion. Only
matched hidden-test pairs with at least 20 decided cases can qualify.
Missing or mismatched xpectedTotal, missing fingerprints, inconsistent case inputs, mixed judges, hidden-test
errors, excluded trials, pending trials and duplicate jobs prevent ranking.
Historical results remain descriptive. Inspect `grading_issues` and `warnings`.

The diagnostic quality score uses these weights.

| Component | Points |
| --- | ---: |
| Entire hidden suite passes | 40 |
| Fraction of mandatory requirements verified | 20 |
| Configured verification passes | 10 |
| Implementation quality | 10 |
| Submitted tests | 10 |
| Security and robustness | 5 |
| Repository conventions | 5 |

The last four use evidence-backed 0 to 4 scores divided by four. Missing inputs
leave `quality_score` null. `scored_trials` is the denominator for the mean.
`requirements_coverage` averages per-trial fractions over `coverage_trials`.
An unverified criterion earns zero credit. The acceptance counts distinguish
unverified, unclear and unmet items. A complete score alone cannot grant
`merge_ready`. The job and both test gates must succeed, all requirements
must be verified, and the judge must report zero blockers and ready-to-merge.
`merge_ready_rate` uses known decisions only. `cost_per_merge_ready` includes
the costs of unsuccessful attempts and requires known readiness and cost
for every decided trial. Compare rates alongside their denominators.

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
