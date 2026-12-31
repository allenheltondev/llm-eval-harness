# MCP server

Nimbus is a [Model Context Protocol](https://modelcontextprotocol.io) server, so an AI
assistant (Claude Code, Claude Desktop, any MCP client) can operate it in conversation:
see what is running, build, preflight and dispatch a benchmark, read its paired report,
start runs and evaluations, and look through history. It is the other direction from
[`nimbus mcp`](cli.md#mcp), which manages the MCP servers a *run* connects to.

- **Endpoint:** `POST <api>/api/v1/mcp`: `http://localhost:8000/api/v1/mcp` with
  `make dev` or `nimbus serve`, and `https://<your-stack>/api/v1/mcp` on a deployed stack,
  where `<your-stack>` is the address you open the web app at. It is under `/api/` because
  that is the only path CloudFront forwards to the server. See [Where to connect](#where-to-connect).
- **Transport:** Streamable HTTP, served statelessly by the official `mcp` Python SDK
  with plain JSON answers. Every request builds a fresh server for its caller, and a
  client may skip `initialize`.
- **Auth:** none locally. On a deployed stack, `Authorization: Bearer nimbusmcp_…`, a
  [personal key](#keys).
- **Code:** `server/nimbus/mcpserver/`: `endpoint.py` (the key, user and origin checks,
  the SDK), `server.py` (assembly, scopes, instructions), `tools/*.py` (one module per
  area), `backend.py` (how tools reach the API), `keys.py`, `key_store.py` and
  `directory.py` (keys and the user pool), `grant.py` (what a caller may do).

## Connecting a client

### Where to connect

| Where Nimbus runs | MCP server address |
|---|---|
| `make dev` or `nimbus serve` on this machine | `http://localhost:8000/api/v1/mcp` |
| A deployed stack | `https://<your-stack>/api/v1/mcp`: the web app's address with `/api/v1/mcp` after it |

On a deployed stack, three places show the address:
- **The web app:** at the top of **Settings → AI assistant keys**, with a copy button. It's there before you have a key.
- **The stack's outputs:** the `McpServerUrl` output, next to `AppUrl`:

  ```bash
  aws cloudformation describe-stacks --stack-name <stack> \
    --query "Stacks[0].Outputs[?OutputKey=='McpServerUrl'].OutputValue" --output text
  ```
- **The CLI:** `nimbus whoami` shows the stack you are signed in to. Add `/api/v1/mcp` to it.

The transport is Streamable HTTP, so in Claude Code use `--transport http`. The server doesn't use OAuth and has
no callback URLs: a client connects by sending the key as `Authorization: Bearer <key>`. A
client that can only connect through an OAuth sign-in can't connect yet.

**Claude Code in this repository** picks the server up from the checked-in
[`.mcp.json`](../.mcp.json) as `nimbus`. It holds no key and points at
`http://localhost:8000/api/v1/mcp` unless you set otherwise: start `make dev`, approve
the project server when asked, and ask *"whoami"*.

For a deployed stack, set the URL and your key in the environment before starting
Claude Code:

```bash
# macOS / Linux, in your shell profile
export NIMBUS_MCP_URL='https://<your-stack>/api/v1/mcp'
export NIMBUS_MCP_KEY='nimbusmcp_…'
```

```powershell
# Windows, once, as user environment variables. Paste the key at the prompt so it stays
# out of your command history, then restart Claude (the desktop app too).
[Environment]::SetEnvironmentVariable('NIMBUS_MCP_URL', 'https://<your-stack>/api/v1/mcp', 'User')
[Environment]::SetEnvironmentVariable('NIMBUS_MCP_KEY', (Read-Host 'Paste your MCP key'), 'User')
```

**Anywhere else**, add it yourself:

```bash
# Claude Code, outside this repository (the same in PowerShell)
claude mcp add --transport http --scope user nimbus https://<your-stack>/api/v1/mcp \
  --header 'Authorization: Bearer ${NIMBUS_MCP_KEY}'
```

Keep the single quotes. The shell does not expand `${NIMBUS_MCP_KEY}` inside them, so the
key is never a process argument and is never written to `~/.claude.json`; Claude Code
expands it from the environment each time it connects. The web app's **Settings → AI
assistant keys** shows the server address at the top, and these steps right after it creates a key.

Any client that speaks Streamable HTTP and can send a header works the same way. Then
ask, for example: *"What's running?"*, *"Preflight bench release-12 and tell me what it
would cost"*, *"Show me the paired report for bench-20261219-a1b2c3"*, *"Run the support
suite against Sonnet and tell me if it clears 90"*.

## Keys

A deployed stack only answers a key. A key is `nimbusmcp_<id>.<secret>`, shown once
when it is made and never stored: its row in the stack's table keeps the SHA-256 of the
secret, a label, its scopes, the user it acts as, when it expires (90 days by default,
at most 366) and when it was last used. One user may hold at most 5 live keys, a limit
held atomically.

Make one in the web app (**Settings → AI assistant keys**, as yourself, within 15
minutes of signing in) or with your AWS credentials (`nimbus keys create`; see
[`nimbus keys`](cli.md#keys)). No MCP tool can make, list or revoke a key, and a key
cannot reach the key routes: those take only a Cognito session.

**A key acts as a person.** On every request the server checks the key's row (so a
revoked key is refused at once) and then asks the user pool whether that person is
still enabled and in the stack's access group (`NIMBUS_AUTH_REQUIRED_GROUP`), so taking
someone out of the group switches off every key they hold. If the user pool cannot
answer, the request is refused (fail closed). Every change a tool makes goes through the
same API route the web app uses, with its validation and records, as that person.

| Status | When |
|---|---|
| `401` | No key, or one that is malformed, unknown, revoked, expired or wrong (all alike). The challenge is `WWW-Authenticate: Bearer`; through the Lambda Function URL it arrives as `x-amzn-remapped-www-authenticate`, which clients that are given a key up front do not need. |
| `403` | The key's user is disabled or no longer in the access group; or a browser `Origin` not in `NIMBUS_MCP_ALLOWED_ORIGINS`. |
| `503` | The user pool or the key store could not answer, or the stack has no table or user pool for keys. |

Every response carries `x-correlation-id` (yours, if you sent a sensible one), which
the server's logs use for every request and tool failure.

**Locally** (`make dev`, `nimbus serve`, sign-in off), there are no keys: the endpoint
is open on localhost with every scope, as the rest of the local API is.

## Scopes

A key is granted per area: `runs`, `evals`, `bench`, `suites` and `history`, each
`:read` or `:write` (`all:read` / `all:write` grant every area). With `<area>:write` a
key gets every tool in that area; with `<area>:read` only the tools annotated
`readOnlyHint`, and that annotation is the single source of truth. A tool a key may not
use is never registered: it is absent from `tools/list`, and calling it is an
unknown-tool error. A tool whose dependency this stack lacks (the deployed table,
Updraft) is not registered either.

**`bench:write` is the only scope that reaches anything Updraft charges for**
(`dispatch_bench`) **or that writes grading evidence or chooses which jobs a ranking counts** (`validate_bench`, `grade_bench`, `retry_bench_cell`, `replace_bench_fixture`), and a test holds both there. So `all:read` plus `evals:write` is an
assistant that can read everything and start evaluations, and can never dispatch a
benchmark or record what its ranking rests on.

## Tools

| Tool | Scope | What it does |
|---|---|---|
| `whoami` | every key | This key's label, scopes, expiry and the user it acts as, and what this stack has (its table, Updraft) with the tools that lack means are not offered. |
| `whats_running` | `history:read` | Start here. Benchmarks with cells not yet dispatched or not finished, evaluations in flight, the few waiting longest; says which parts it skipped (scope, stack) or could not read. |
| `list_runs` | `history:read` | Stored runs, newest first, as compact rows; pages with `next_cursor`. |
| `show` | `history:read` | One run or evaluation by id, in full, as `nimbus show` gives it. |
| `list_models` | `runs:read` | Every model this stack can run, across providers. |
| `list_toolsets` | `runs:read` | The toolsets a run may name, with their tool names. |
| `start_run` | `runs:write` | One prompt against one model; returns the finished run. Spends money on a model call. Stopped (and recorded `cancelled`) after 25 seconds: use `start_evaluation` for long work. |
| `start_evaluation` | `evals:write` | An evaluation from a suite file (an object or YAML text), inline cases, or by grading existing runs; returns its id at once. Optional `tags` label it (a suite's own are added). Spends money on model calls. |
| `get_evaluation` | `evals:read` | Status and progress, and once finished the graded result; with `fail_under`, `fail_on_case_failure` or `gate`, the same verdict `nimbus eval` gates on. |
| `list_evaluations` | `evals:read` | Evaluations newest first, by kind, status or `tags` (every one named). |
| `compare_evaluations` | `evals:read` | Suite evaluations of the same suite as different arms, case by case and per category of work. |
| `list_benchmarks` | `bench:read` | Benchmarks with jobs in a window, plus every bench built in the app. |
| `record_bench_merge` | `bench:write` | Save or replace an issue decision, including an explicit `all_failed`. See [Merge decisions](#merge-decisions). |
| `get_bench_report` | `bench:read` | One benchmark's paired report, as `nimbus bench report --json` gives it: the hidden-test pass rate from Nimbus's own grades (made by `grade_bench`), merge-ready and success rates from each job's review and CI, and whether each task's arms (teams) ran the same base commit and issue text (a task that pins its `base` is held to it: a job that ran another commit is in `ran.off_base_jobs`). A graded benchmark ranks only once every decided job of a graded task has a grade under its one current validation; `grading.ungraded_jobs` and `grading.stale_jobs` name the jobs it waits on. |
| `get_bench_production` | `bench:read` | A benchmark's difficulty-tier routes beside production outcomes. |
| `list_bench_fixtures` | `bench:read` | The grading fixtures you keep in Nimbus: id, label, counts and size. Never a file's name or content, and no tool reads one back. |
| `upload_bench_fixture` | `bench:write` | Keep one task's hidden tests, reference and faults in Nimbus ([Stored fixtures](agent-jobs.md#stored-fixtures)), at most 3.5 MB. Returns the id a task names as `stored_fixture`, counts and each file's SHA-256, never content. The assistant that uploads sees the hidden tests: do not use one that takes part in the benchmark. |
| `list_benches` / `get_bench` | `bench:read` | Benches built in the app; one in full (teams, tasks with their grading fixtures, progress). A graded task carries `validation`: `validated` only when an `ok` record matches its current fixture exactly. |
| `get_agent_job` | `bench:read` | One finished Updraft job as Nimbus stored it, by Updraft's `stack` and `jobId`: model, tier and how its route was chosen, cost, duration, outcome, review, CI, merge, tags. |
| `list_agent_jobs` | `bench:read` | Finished Updraft jobs, newest first; pages with `next_cursor`. |
| `compare_agent_jobs` | `bench:read` | Production jobs in a window compared by model (or effort, agent, adapter). Compare the windows before and after a routing change to measure it. |
| `get_benchmark_catalog` | `bench:read` | What Updraft can run: its teams (what can run), its `pools` (every pool, each agent with `enabled`) and repositories and, for `repository` (or its only one), the workflows with the logins allowed to dispatch them and the open issues labeled `updraft:team-run`. |
| `preflight_bench` | `bench:read` | What a dispatch now would send and may cost, its blockers and warnings, and each graded task's validation. Dispatches nothing. A team with no pool or no enabled agent is a blocker on any bench. On a [gated](#grading-evidence) bench its blockers are the cells `dispatch_bench` refuses. |
| `create_bench` / `add_bench_team` / `add_bench_tasks` | `bench:write` | Build a bench: a workflow and the actor it is dispatched as (optionally a default `grading` and `single_agent_teams`), Updraft teams (pools; each is an arm) and tasks (issues, optionally a pinned `base` and a [grading fixture](#grading-evidence)). A team Updraft has no pool for, or with no enabled agent, is refused. Dispatch nothing. |
| `dispatch_bench` | `bench:write` | Send the cells not yet dispatched as ordinary Updraft jobs tagged with the benchmark, task, team and trial. Spends on Updraft. Refuses, per cell with reasons, the cells of a team Updraft would not run and those a gated bench's preflight blocks. See [Dispatching](#dispatching). |
| `replace_bench_fixture` | `bench:write` | Grade a task by a corrected, validated fixture when its hidden tests were at fault, with a `reason`. Its grades stop counting until `grade_bench` grades the same heads again. See [Replacing faulty hidden tests](#replacing-faulty-hidden-tests). |
| `retry_bench_cell` | `bench:write` | Supersede the finished job of one cell, or of up to 100 (`cells`), with a `reason`, so that the next `dispatch_bench` sends exactly those cells again. For jobs the infrastructure failed. Starts nothing. See [Retrying a cell](#retrying-a-cell). |
| `launch_bench_suite` | `bench:write` | A new benchmark of a stored suite version's tasks (fixtures and the version's grading with them) on the given teams. Dispatches nothing. |
| `validate_bench` | `bench:write` | Validate a bench's hidden tests (or one task's) on this stack: isolation, base, reference, repeats and faults, in the task's pinned image with no network, on a machine started for it. Answers at once; call again to follow it. See [Validating on the stack](#validating-on-the-stack). |
| `sync_bench` | `bench:write` | Ask Updraft about each dispatched job with no result on this stack, and store the finished ones. For cells that stay pending though Updraft shows their jobs finished. Starts nothing. See [A dispatched job that stays pending](agent-jobs.md#a-dispatched-job-that-stays-pending). |
| `confirm_bench_source` | `bench:write` | Record which Updraft stack a bench was dispatched to, as the user names it, when Updraft no longer has its jobs to say so. Lets its jobs on record be graded; takes no result, and is never replaced. |
| `grade_bench` | `bench:write` | Grade a bench's finished jobs (or one task's) by their hidden tests on this stack, on a MicroVM per job. Answers at once; call again to follow it and to record the grades that are ready. Replaces a grade only when it is stale and `regrade_reason` says why. See [Grading finished jobs on the stack](agent-jobs.md#grading-finished-jobs-on-the-stack). |
| `list_bench_suites` / `get_bench_suite` | `suites:read` | Stored benchmark suites; one suite's revisions, or one version whole. |
| `compare_benchmarks` | `suites:read` | Whether benchmarks can be compared, decided from what their jobs ran: each task on the same base commit and issue text everywhere, and one reviewer. |
| `compare_bench_arms` | `bench:read` | Every arm and model family over a canonical set, or over `benchmark_ids`, as one result: submitted mean, reliability-adjusted mean, full passes, cell states with reasons, cost coverage, duration, merge wins, slices by tier, repo and issue type, and paired differences with bootstrap intervals. See [Several benchmarks as one](#several-benchmarks-as-one). |
| `list_bench_groupings` | `bench:read` | What `compare_bench_arms` groups by: canonical sets, arms, tagged tasks and reclassified cells, with where each came from. |
| `save_bench_set` | `bench:write` | Name the benchmarks that are one result, which supersedes which, and those left out (a pilot) with why. Replaces the whole set. |
| `save_bench_arms` | `bench:write` | Say which teams are one arm, its model family and its paired tier. |
| `tag_bench_tasks` | `bench:write` | Set or correct tasks' repo, tier and issue type. A `backfill` never replaces a manual correction. |
| `reclassify_bench_cell` | `bench:write` | Correct what `compare_bench_arms` counts a cell as, with a reason kept on record. Changes no job, grade, dispatch or merge decision. See [Reclassifying a cell](#reclassifying-a-cell). |
| `list_suite_runs` | `suites:read` | The benchmarks launched from a suite version. |
| `save_bench_suite` | `suites:write` | A new suite version from a stored bench, an earlier version (next revision or clone) or an exported document. Its hash covers each task's grading fixture and the version's `grading`: changing any fixture field is a new version. Never changes a version; spends nothing. |

### Alongside Updraft's server

Nimbus measures Updraft and never configures it. An assistant connected to both changes
agents, teams, workflows and label routing with Updraft's own tools, and measures here: a job
Updraft ran is `get_agent_job` with the same `stack` and `jobId`, and a routing change is
`compare_agent_jobs` over the window before it beside the window after it (or a
benchmark, for curated tasks). The server's instructions tell the model the same.

Results come back as `structuredContent` plus the same JSON as text. A route's refusal
(`4xx`) reaches the model as an `isError` result with the route's own message, so it can
correct itself; anything unexpected is logged with the correlation id and the model sees
only "Internal error".

## Dispatching

The safety rules are the `/benches` routes' own, so the app, the API and an assistant
follow the same ones:

1. `preflight_bench` returns what would be sent, the cost estimate from past jobs, any
   blockers and any warnings. The tool's description tells the assistant to show you the
   cost, blockers and warnings and wait for your confirmation. On a bench that is not
   [gated](#grading-evidence) it informs and gates only the teams Updraft would not run.
2. `dispatch_bench` sends one Updraft team run per task and trial, with the teams still
   to send. Each team gets an ordinary job (normal review, revisions and CI) tagged with
   the benchmark, task, team and trial. Updraft starts one job per cell however often it
   is sent. A task that pins its `base` names that commit in every request, its first
   included; for any other task every request after the first names the commit its
   first one started from. Either way all its jobs start from one base. On any
   bench, the cells of a team with no pool or no enabled agent are not sent (Updraft would
   refuse the whole request) unless their task and trial may have started, which keep their own
   config and are Updraft's to decide, nor on a gated bench any cell its preflight blocks: they come back in `blocked`, each
   with its reasons, `done` stays false, and there is no override; the other cells go.
3. Cells go out in budgeted batches inside one tool call, which stops well inside the
   deployed request limit. If cells remain, the answer says to call `dispatch_bench`
   again with the same `benchmark_id` and `pass_id` set to the returned `pass`: that
   is safe to repeat and never sends a cell twice. Pass an `idempotency_key` and a retried
   call continues the same pass.
4. Updraft runs a limited number of jobs at once and does not queue the rest: they start
   only when sent again. The tool stops as soon as Updraft has no room and answers with
   `capacity` (why, and how many jobs wait). Call it again with the same `pass_id` after a
   few minutes, until `done`. For a long benchmark, `nimbus bench suite dispatch <id>` on a
   machine that stays on does this by itself.
5. A pass tries each other cell once. To retry cells Updraft refused, once the cause is fixed,
   start a new pass: leave out `pass_id`, and leave out `idempotency_key` or use a new
   one. Reusing the old key names the finished pass again, which sends nothing.

### Retrying a cell

A job can finish without saying anything of its agent: the provider's plan was used up, say, so
it stopped after seconds, at no cost and with no submission. `retry_bench_cell` (`POST
/benches/{id}/retry`) sets such a job aside, in the same bench:

1. Name the cell (`task_id`, `team`, `trial`) or up to 100 of them (`cells`), and the `reason`.
   Each is answered for alone: `superseded`, `already_requested` or `refused` with a `code`.
2. The job is **superseded**, which is neither a failure nor `no_submission`. The report lists
   it under its cell (`retries`, `superseded_jobs`: the reason, when, by whom, and what the job
   was), and counts it in no rate, pair, tier or ranking. The cell is pending until its new job
   finishes.
3. The next `dispatch_bench` sends exactly those cells, with whatever else the bench has not
   sent. Updraft starts one job per run key and team, so a retry has a key of its own,
   `<benchmark>:<task>:<trial>:retry<n>`. It keeps the cell's tags, starts from the task's base
   commit and names the Updraft config version the trial first ran on, when Nimbus has it on
   record. Updraft therefore runs what the first job would have, not a config published since.

Only a finished job is retried, and only one that failed or left no submission. One that was
graded, or that succeeded with a submission, needs `force`, and the report warns of it. A cell is
retried at most three times (`NIMBUS_BENCH_MAX_CELL_RETRIES`), forced or not. Repeating a request
is safe: a cell whose retry is still to be sent or still running is left as it is. Once that job
has finished, the same request is a new retry unless it carries the same `idempotency_key`.

The Updraft key is the stack's configuration (Settings → Updraft), never a tool argument.

## Merge decisions

After grading, call `record_bench_merge` with `task_id`, `rationale` and either
`benchmark_id` or `benchmark_ids`. Include every benchmark that shares the decision.
Re-recording replaces the whole decision for that task in this tenant, including the
benchmark links. The tool makes no changes on GitHub.

* For a merge, give `pr_number`, `pr_url` or both, plus the winning `arm` or `team`.
  A historical merge with an unknown arm stays visible without crediting a win.
* When every submission failed, set `outcome` to `all_failed` and omit the winner.
* Include `closed_pr_numbers`, `merge_sha` and a timezone-qualified `decided_at` when
  available. The time defaults to the recording time.

Both `get_bench_report` and `compare_benchmarks` return `merges.issues` and
`merges.wins_by_arm`. A task shared across benchmarks counts once. A missing decision
means nobody has recorded a choice yet.

For multi-trial cells, read individual jobs in `trials`. Each trial includes
`tool_call_count`, `tool_error_count`, `review_cycles` (reviews), `loop_rounds`,
`files_changed`, `additions`, `deletions`, `ci_passed`, `acceptance_met`,
`queue_wait_seconds` and `run_seconds`. Missing measurements are null. Tool counts use only the credited step when
Updraft marks tools measured or the adapter is Claude or Codex. Legacy job totals
can include reviewer calls. Diff counts fall back to the last writer's change
against its base. Without explicit split timings, Updraft's `durationSeconds` gives
rounded runtime. Queue wait is estimated to the nearest second from the event's
creation and finish times minus runtime, when all three are available. Arm summaries total each
reported count independently, returning null when none were supplied. The existing
`tool_error_rate` uses only primary steps reporting both counts, so check its `jobs`
before interpreting its denominator. A current hidden-test grade
determines a decided trial's `outcome`. Excluded and pending trials keep their status.

## Several benchmarks as one

`compare_bench_arms` (`GET /bench-arm-comparison`) reads several finished benchmarks as one
result. The app draws it at `#/bench-arms`. It changes no bench, job, grade or merge decision.
Three groupings, all editable, decide what is compared:

* **Canonical sets** (`save_bench_set`): the benchmarks that count, those left out with a
  reason, and `supersedes`, which says whose cells count when two benchmarks ran the same
  task. Without it the benchmark created last counts, and `warnings` says so. The cells that
  gave way are counted in `duplicates`. A set is not a [suite](#tools), which is one
  repository's tasks before they run.
* **Arms** (`save_bench_arms`): which teams are one arm, its family and the tier it was paired
  in. Mistral Nano, Flash and Flash-max are paired with Claude Haiku, Sonnet and Opus on easy,
  medium and hard; Kiro+Ergo ran in all three. A team named after its model is recognized and
  marked `inferred`.
* **Task tags** (`tag_bench_tasks`): `repo`, `tier` and `issue_type` (`ui`, `algorithm`,
  `backend` or `integration`). A field nobody set is inferred from the benchmark and
  marked `inferred`: the repo from its repository, the tier from the task's difficulty or the
  tier its arms were paired in, and the issue type from the task's own tags. Tags that name
  exactly one type set it (`api` gives `backend`); tags that name none, or several, leave the
  issue `untagged`. Check the `inferred` types before reading slices ahead of a backfill.
  `clear` leaves a field untagged and is itself a correction: nothing is inferred in its
  place, and a backfill does not fill it.

To load a classification made elsewhere, send it once as a backfill. Corrections made in the
app or with `source: "manual"` survive any later one:

```json
{"source": "backfill", "tasks": [{"task_id": "acme-12", "tier": "easy", "issue_type": "ui"}]}
```

**Scores.** A cell's score is the share of its task's hidden tests that passed.
`submitted_mean` averages graded submissions only. `reliability_adjusted` also counts every
cell with no submission as 0, whatever the cause; `attributable_adjusted` does so only for
those the arm itself failed. Pending and ungraded cells are in neither, and `left_out` counts
them.

**A graded submission counts, whatever its job's outcome.** Updraft reports one outcome for a
whole job, its review included. A job whose agent finished and published, and whose review was
then deferred or never started, ends `deferred` or `not-started`: the words of a job that never
ran. When the head it left has a hidden-test grade that counts, the cell is `submitted`, and
`attribution.by_grade` lists it. A cell with no such grade keeps the state its job reports. The
benchmark's own report (`get_bench_report`) still leaves these trials out as `excluded`, because
it also judges reviews and merge readiness; their grade is in `grade_passed`.

**States.** Each cell is `submitted`, `failed`, `not_run`, `not_attributable` (the
infrastructure stopped it), `unresolved` or `pending`, and `reasons` says why. An arm has
`ranking_eligible: false` while any of its jobs did not report a model or an effort, or
remains ungraded: show its numbers, and do not rank it.

**Pairs.** A difference is taken issue by issue, between arms that ran the same base commit
and issue text; the rest are counted in `not_comparable_tasks`. The 95% interval resamples
issues, not trials, and is not adjusted for the number of pairs.

### Reclassifying a cell

`reclassify_bench_cell` (`POST /bench-groupings/cells`) says what cells were when their job's
outcome is wrong about the agent and the grade does not already settle it:

```json
{"cells": [{"benchmark_id": "release-12", "task_id": "acme-12", "team": "opus", "trial": 1}],
 "state": "not_attributable", "reason": "The agent was given the wrong branch."}
```

* `state` is `submitted`, `failed`, `not_run`, `not_attributable` or `unresolved`; `reported`
  withdraws an earlier change.
* `submitted` is refused for a cell with no grade that counts. A pending cell takes no state.
* Up to 50 cells a call. Either every cell named changes or none does.
* Who, when, why and every earlier change are kept, with no limit: `list_bench_groupings`
  returns them in each cell's `history`, and each comparison lists those in effect in `attribution.manual`.
* It holds for the job the cell had. After a retry it is listed in `attribution.not_applied`
  and counts for nothing.

## Grading evidence

Hidden tests are the objective grade of a benchmark. They are kept in Nimbus as a [stored
fixture](agent-jobs.md#stored-fixtures) and run on separate machines the stack starts, never in
the server: `validate_bench` qualifies them, `grade_bench` runs them on each finished job. Those
two are the only way evidence is made; no tool records a validation or a grade it is handed.
`upload_bench_fixture` takes a fixture's files in. A failed validation with `no_report` can expose fixture details in command output.
Treat these diagnostics as untrusted and keep them away from benchmark entrants.

**The fixture.** A bench or suite task may carry a grading fixture: `base` (the full
40-character commit every team starts from), `stored_fixture` (the id of the files),
`hidden_tests` (`command`, `report`, `expected_total`: [how it is
run](cli.md#hidden-tests-nimbus-bench-validate-and-nimbus-bench-grade)) and `grading` (an
`image` pinned by digest, optional `runtime` and `network`), which may instead be the bench's
or suite version's default. A partial fixture is refused naming what is missing. `base` alone
pins an ungraded task. A fixture changes on a stored bench only [when its tests were at
fault](#replacing-faulty-hidden-tests); for anything else add the task under a new id,
and a suite version's hash covers it.

**What a validation covers.** Everything a fixture names is one **validation identity**:
`{repository, stored_fixture, files, hidden_tests: {command, report, expected_total}, base,
sandbox}`. `files` maps each file's path (`hidden/...`, `reference.patch`, `faults/*.patch`) to
its SHA-256, compared with the files stored; the key leaves it out, as the id already fixes
them. The key is the SHA-256 of the rest. Change any field, or any file, and the task is
unvalidated again. In the evidence, `sha` is the first 40 characters of the id and `ref` is
`stored:<id>/hidden`.

An `ok` needs every gate passed: isolated, a hidden test failing *by assertion* on base in
every repeat, the reference running exactly `expected_total` test cases with none failed,
errored or skipped and the same cases each time, every fault caught, no error. Records are kept
per identity (`VALIDATION#{key}`): a newer one supersedes, and nothing is deleted. A task is
**validated** only when the current record of exactly its fixture is `ok`.

**Fixtures in a git repository** (`grading.remote`, `fixture_source`, `reference`, `faults`) are
no longer accepted. A task stored with one keeps its evidence, grades and report, and is
answered `fixture_retired` by the preflight, `grade_bench` and (unless it was validated then)
`validate_bench`: [what to do](agent-jobs.md#stored-fixtures).

### Replacing faulty hidden tests

When a task's hidden tests turn out to be wrong (they fail correct work), its finished jobs can
be graded by corrected ones, with nothing dispatched again:

1. `upload_bench_fixture` the corrected case.
2. Validate it on a separate bench: a task with the same `base`, image and `hidden_tests`, no
   teams, then `validate_bench`.
3. `replace_bench_fixture` (`POST /benches/{id}/fixture`) with `task_id`, `stored_fixture` and a
   `reason`. It is refused unless that exact definition has an `ok` validation.
4. `grade_bench` with the `task_id`, until every job is graded.

It is for every arm at once: grades under the old validation stop counting, whether they passed
or failed, and until step 4 ends those jobs are ungraded. The base and image cannot change. The
task's `fixture_history` keeps each replaced fixture with why, by whom and when, and each job's
grade history keeps its old grades. `get_bench_report` and `compare_bench_arms` list them in
`fixture_replacements` with a warning. A merge decision stays as recorded; one made before the
replacement is named in `merges.decided_on_replaced_tests`.

### Validating on the stack

`validate_bench` takes `benchmark_id`, optionally `task_id`, and `rerun` (false). For each
graded task it answers with a `state`:

| `state` | Meaning |
|---|---|
| `validated` | `ok` evidence of exactly this fixture is on record. Nothing runs. |
| `queued`, `running` | A machine is starting or at work. Call again in a minute or two. |
| `failed` | The last run failed: `result.failing_gate` and `result.error` say how. Calling again repeats the answer; `rerun: true` starts it over (never a task that is `validated`). |
| `not_started` | One call starts at most 20 runs; call again, without `rerun`, for the rest. A retry asked for with `rerun` is remembered. |

`result` holds each gate (`fetch`, `isolation`, `patches`, `base`,
`reference`, `repeats`, `faults`) as `pass`, `fail` or `not_run`, the counts of every run, each
fault's `semantics` (`base+fault` or `reference+fault`) and whether it was `caught`, and the
`identity`. For `no_report`, the run includes `output_tail`, the last 4,000 characters
of combined stdout and stderr. The fixture's files are a count
and one digest, and a fault patch is its position in name order and its SHA-256. `faults` is
`no_faults` when the fixture has none: an `ok`, with sensitivity not
checked. `failing_gate` is `runner` when the gates were never reached (`image_pull_failed`,
`grading_credential_unreadable`, `runner_stopped`, ...).

**Where it runs.** The server is a Lambda, with no container runtime, git or GitHub
credential. It starts one MicroVM of the stack's image (`BenchValidatorImage`) per fixture, passing
a validation key, a run id, the caller's tenant and the run's one-time token. That machine runs
the gates (`nimbus.cli.bench_grading.validate_task`, 3 repeats, 10 minutes a run) and the
hidden tests' command runs in the task's image with `--network none`, as an ordinary user, with
only the workspace mounted. There is no fallback to running on the host: with no sandbox or
no image the run fails. A fixture whose `grading` names another `network` or `podman` is refused
(`network_not_none`, `runtime_not_docker`). Setting it up, and how it differs from docker:
[agent-jobs.md](agent-jobs.md#validating-hidden-tests-on-the-stack).

**What it records.** An `ok` is checked again and recorded under the fixture's key, with
`validated_by` `nimbus validate_bench` and the caller as `recorded_by`. It is what
`preflight_bench` and `dispatch_bench` read. A failure records **no evidence**. It is kept only as the fixture's latest run
(`VALIDATION#{key}` / `RUN`), which is where `preflight_bench` gets the failing gate it names in
the `hidden_tests_not_validated` blocker.

**One run per fixture.** The run is claimed with a conditional write on the validation key, so
concurrent calls, and benches that share a fixture, start one. A machine that dies without
reporting is noticed on the next call (`runner_stopped`). No model is called, and its
role cannot call one.

### Grades and reading them

**There is one write path for grades**: `grade_bench`, through
`nimbus.agentjobs.evidence.record_grades`. A grade must be of a job of this benchmark, of that
job's own head, under its task's current `ok` validation, with counts that fit: `passed` is
every one of `expected_total` passed and none skipped, and the test cases are the ones the
validation recorded. The same grade of the same head and validation again returns the one on
record. Only a stale grade is replaced, with a `regrade_reason` stored beside it in the job's
history. An `error` is not a grade: it is kept as an attempt, and the job stays ungraded and
gradable.

**The report** ranks a graded benchmark on `hidden_test_pass_rate`, and only once every
decided job of a graded task has a grade under its one current validation:
`grading.ungraded_jobs` and `grading.stale_jobs` (graded under another validation, never
merged) name what it waits on. The report reads the same definitions grades are written
against: when the current validation of a stored task's fixture is no longer `ok` (say a
newer run of the same fixture went `flaky`), none of its grades count. The task is listed
in `grading.invalidated_tasks` and a grading issue withholds the ranking until it is
validated again. The grades themselves are kept. A pass recorded against other test
cases (a `tests_digest`) than the current `ok` validation's is stale. This happens when a
newer validation of the same fixture recorded other cases. The pass is listed in
`grading.stale_jobs` with `stale_because: tests_digest` and doesn't count until the job is
graded again.

**Dispatch is gated** on a bench that pins a base, carries a fixture or requires
`single_agent_teams`. `preflight_bench` then has blockers, and `dispatch_bench` refuses the
cells they name: a graded task with no `ok` validation of exactly its fixture; a pinned base
that is not a full SHA, or that Updraft answered `base_unavailable` for (Updraft's answer is
the only fetchability evidence the stack has); an issue without the `updraft:team-run`
label; a team that is not one enabled agent when the bench requires that (or, then, an
unreadable catalog, or a task and trial that may have started on a config not known to have had
the team as one agent: `team_unverified`, which needs a new benchmark). A bench with none of these holds back only teams Updraft would not run, and
`preflight_bench` says so in a warning, code `ungated`, so a forgotten fixture is never
mistaken for a gated bench. On a gated bench, tasks with no fixture are named in a
`tasks_without_hidden_tests` warning: the report ranks no team on them by hidden tests.

Every recording tool is a store write that answers well inside the request limit.

## Long work

On a deployed stack CloudFront waits at most 60 seconds for the server's answer, and
the tools that do work stop well inside that (a run after 25 seconds, a dispatch call
after about 27), so no tool holds a request for long work: evaluations return their id and are polled with
`get_evaluation`; dispatches resume by `pass`; `whats_running` and `get_bench_report`
follow a benchmark to the end.

## Configuration

| Setting | Default | |
|---|---|---|
| `NIMBUS_MCP_ALLOWED_ORIGINS` | `[]` | Browser origins allowed to call the endpoint, as a JSON list. Agents send no `Origin`, so the default refuses browsers only. |
| `NIMBUS_AUTH_USER_POOL_ID`, `NIMBUS_AUTH_CLIENT_ID`, `NIMBUS_AUTH_REQUIRED_GROUP` | | Sign-in, as for the rest of the API. With them set, the endpoint requires a key. |
| `NIMBUS_EVAL_TABLE` | | The deployed table: where keys live, and what bench, suite and cloud evaluation tools need. |
| `NIMBUS_UPDRAFT_URL` (+ the key under Settings) | deployed: `https://updraft.readysetcloud.io` | What the Updraft tools need. A deployed stack reaches the well-known Updraft unless its `UpdraftUrl` parameter names another; locally it is unset unless you set it. |

The server's role may read and write its keys in the table and ask the user pool about
a user (`cognito-idp:AdminGetUser`, `cognito-idp:AdminListGroupsForUser`).

## Checking a deployed stack

```bash
NIMBUS_MCP_URL=https://<your-stack>/api/v1/mcp NIMBUS_MCP_KEY=nimbusmcp_… \
  uv run --project server python scripts/mcp_smoke.py
```

connects with the official client, calls `whoami` and `whats_running`, lists the tools
and checks that none that spends is offered to a read-only key. Use a short-lived
`all:read` key (`nimbus keys create ... --scope all:read --days 1`) and revoke it after.
