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
(`dispatch_bench`) **or that writes grading evidence** (`validate_bench`, `grade_bench`, `record_bench_validation`,
`record_bench_grades`), and a test holds both there. So `all:read` plus `evals:write` is an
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
| `get_bench_report` | `bench:read` | One benchmark's paired report, as `nimbus bench report --json` gives it: the hidden-test pass rate from Nimbus's own grades (recorded by `nimbus bench grade` or `record_bench_grades`; no MCP tool runs one), merge-ready and success rates from each job's review and CI, and whether each task's arms (teams) ran the same base commit and issue text (a task that pins its `base` is held to it: a job that ran another commit is in `ran.off_base_jobs`). A graded benchmark ranks only once every decided job of a graded task has a grade under its one current validation; `grading.ungraded_jobs` and `grading.stale_jobs` name the jobs it waits on. |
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
| `launch_bench_suite` | `bench:write` | A new benchmark of a stored suite version's tasks (fixtures and the version's grading with them) on the given teams. Dispatches nothing. |
| `validate_bench` | `bench:write` | Validate a bench's hidden tests (or one task's) on this stack: the gates of `nimbus bench validate`, in the task's pinned image with no network, on a machine started for it. Answers at once; call again to follow it. See [Validating on the stack](#validating-on-the-stack). |
| `grade_bench` | `bench:write` | Grade a bench's finished jobs (or one task's) by their hidden tests on this stack, on a MicroVM per job. Answers at once; call again to follow it and to record the grades that are ready. Replaces a grade only when it is stale and `regrade_reason` says why. See [Grading finished jobs on the stack](agent-jobs.md#grading-finished-jobs-on-the-stack). |
| `record_bench_validation` | `bench:write` | Record the evidence `nimbus bench validate` produced for one graded task of a bench or suite version, held to the task's frozen fixture. Runs nothing. See [Grading evidence](#grading-evidence). |
| `record_bench_grades` | `bench:write` | Record jobs' hidden-test grades `nimbus bench grade` produced, each held to its job and its task's current validated fixture; idempotent, regrades need a justification. Runs nothing. |
| `list_bench_suites` / `get_bench_suite` | `suites:read` | Stored benchmark suites; one suite's revisions, or one version whole. |
| `compare_benchmarks` | `suites:read` | Whether benchmarks can be compared, decided from what their jobs ran: each task on the same base commit and issue text everywhere, and one reviewer. |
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

The Updraft key is the stack's configuration (Settings → Updraft), never a tool argument.

## Grading evidence

Hidden tests are the objective grade of a benchmark, and the server never runs them. They
live in a private **grading remote** (a git repository Updraft's GitHub App cannot reach,
under refs like `refs/nimbus/hidden/<task>-v1`), and `nimbus bench validate` and
`nimbus bench grade` run them wherever the CLI runs, with that machine's git credentials and
in the fixture's container image ([cli.md](cli.md#hidden-tests-nimbus-bench-validate-and-nimbus-bench-grade)).
The server cannot fetch the grading remote and must not execute entrant code, so the
`record_*` tools **record and enforce the evidence**; they never produce it. The one part the
stack can do itself is validate a fixture and grade finished jobs, each on a separate machine
([Validating on the stack](#validating-on-the-stack), `grade_bench`). No tool accepts test
content, a reference patch or a grading-remote credential: refs, SHAs, counts and digests
only.

**The fixture.** A bench or suite task may carry a grading fixture: `base` (the full
40-character commit every team starts from), `hidden_tests` (`ref`, `sha`, `paths`,
`command`, `report`, `expected_total`, checked by the CLI's own rules), `reference` and
`faults` (refs in the grading remote), and `grading` (`remote`, an `image` pinned by digest,
optional `runtime` and `network`), which may instead be the bench's or suite version's
default. A task with any grading field must have `base`, `hidden_tests` and `reference` and
a grading from somewhere; a partial fixture is refused naming what is missing. `base`
alone pins an ungraded task. Instead of a ref for each part, a task may name one freeze commit:
`fixture_source` (`repo`, `commit`, `case_path`), with `hidden_tests` then only `command`,
`report` and `expected_total`, and no `reference` or `faults`
([which to use](cli.md#two-fixture-sources-refs-or-a-freeze-commit)). It still needs a
`grading` for the image; `repo`, not `grading.remote`, is where its files come from. The
stack stores the three names and reads nothing there. Or it names a **stored fixture**,
`stored_fixture`: the id of the same files kept in Nimbus ([Stored
fixtures](agent-jobs.md#stored-fixtures)), with `hidden_tests` again only `command`, `report`
and `expected_total`, and a `grading` that needs only an `image`. A fixture never changes on a stored bench (add the task under
a new id), and a suite version's hash covers it.

Everything a fixture names is one **validation identity**, the same key
`nimbus bench validate` keys its records by: a validation made by the CLI and one recorded
over MCP are one record. Change any field and the task is unvalidated again.

The identity of a `fixture_source` task is `{repository, fixture_source: {repo, commit,
case_path}, files, hidden_tests: {command, report, expected_total}, base, sandbox}`. `files`
maps each input's path in the case directory (`hidden/...`, `reference.patch`,
`faults/*.patch`) to its SHA-256. Only the grader can read them, so the stack checks that
`files` is well formed, that an `ok` hashes the reference and at least one hidden file, and
that the faults run are exactly the ones hashed. It cannot compare the hashes themselves, and
the key leaves `files` out: `commit` already fixes their content. In such evidence `sha` is
the freeze commit, `ref` is `<commit>:<case_path>/hidden`, `reference` is `reference.patch`
and each fault is named `faults/<name>.patch`. File names and hashes reach the stack; file
contents never do.

A `stored_fixture` task's identity has `stored_fixture` (the id) in place of `fixture_source`.
Its evidence names the first 40 characters of the id where a commit goes, and
`stored:<id>/hidden` as the `ref`. Its hashes are compared with the stored files.

**Recording a validation** (`record_bench_validation`): pass the task's entry of
`nimbus bench validate --json` (it includes `identity`, what the key covers) with
`validated_at` and `validated_by`. The stack checks that the evidence's identity equals the
task's frozen fixture field by field and that it holds together: its key is the digest of
its identity, and an `ok` needs every gate passed (isolated, a hidden test failing *by
assertion* on base in every repeat, the reference running exactly `expected_total` test
cases with none failed, errored or skipped and the same cases each time, every fault
caught, no error). A mismatch is refused naming the field; nothing is coerced. Records are
kept per identity (`VALIDATION#{key}`): the same evidence again changes nothing, a newer one
supersedes (one that went `flaky` unvalidates the task), an `error` is kept in the history
only (a `patch_failed` is a result like any other), and nothing is deleted. A task is **validated** only when the current record of
exactly its fixture is `ok`. The history record and the current one are two writes; if a
call stores the first and fails before the second, sending the same evidence again
finishes making it current (unless a newer record already is), rather than answering
`unchanged` with an outdated current record. Newer means a later `validated_at`. Of two
records with the same time, the one with the greater `digest` counts as newer. That rule
is fixed, so replaying either record never changes which one is current.

### Validating on the stack

`validate_bench` takes `benchmark_id`, optionally `task_id`, and `rerun` (false). For each
graded task it answers with a `state`:

| `state` | Meaning |
|---|---|
| `validated` | `ok` evidence of exactly this fixture is on record, whoever produced it. Nothing runs. |
| `queued`, `running` | A machine is starting or at work. Call again in a minute or two. |
| `failed` | The last run failed: `result.failing_gate` and `result.error` say how. Calling again repeats the answer; `rerun: true` starts it over (never a task that is `validated`). |
| `not_started` | One call starts at most 20 runs; call again, without `rerun`, for the rest. A retry asked for with `rerun` is remembered. |

`result` holds each gate (`fetch`, `isolation`, `patches` for a freeze commit, `base`,
`reference`, `repeats`, `faults`) as `pass`, `fail` or `not_run`, the counts of every run, each
fault's `semantics` (`base+fault` or `reference+fault`) and whether it was `caught`, and the
`identity`. It holds counts, hashes and error names only: a freeze commit's files are a count
and one digest, and a fault patch is its position in name order and its SHA-256. `faults` is
`no_faults` when the fixture has none: an `ok`, as it is for the CLI, with sensitivity not
checked. `failing_gate` is `runner` when the gates were never reached (`image_pull_failed`,
`grading_credential_missing`, `runner_stopped`, ...).

**Where it runs.** The server is a Lambda, with no container runtime, git or grading
credential. It starts one build of the stack's CodeBuild project per fixture
(`BenchValidatorProject`), or one MicroVM of its image (`BenchValidatorImage`), passing a
validation key, a run id and the caller's tenant, and to a MicroVM the run's one-time token.
That machine runs the CLI's own
gate function (`nimbus.cli.bench_grading.validate_task`, 3 repeats, 10 minutes a run) and the
hidden tests' command runs in the task's image with `--network none`, as an ordinary user, with
only the workspace mounted. There is no fallback to running on the host: with no docker or no
image the run fails. A fixture whose `grading` names another `network` or `podman` is refused
(`network_not_none`, `runtime_not_docker`); validate that one with the CLI. Setting it up, and how a MicroVM differs:
[agent-jobs.md](agent-jobs.md#validating-hidden-tests-on-the-stack).

**What it records.** An `ok` goes through the function behind `record_bench_validation`, under
the same key, with `validated_by` `nimbus validate_bench` and the caller as `recorded_by`. The
CLI's local record (`.validated.json`) is what `nimbus bench run` reads for a suite file; the
stack's evidence is what `preflight_bench` and `dispatch_bench` read, and is authoritative for
a stored bench. A failure records **no evidence**. It is kept only as the fixture's latest run
(`VALIDATION#{key}` / `RUN`), which is where `preflight_bench` gets the failing gate it names in
the `hidden_tests_not_validated` blocker.

**One run per fixture.** The run is claimed with a conditional write on the validation key, so
concurrent calls, and benches that share a fixture, start one. A machine that dies without
reporting is noticed on the next call (`runner_stopped`). A run still going when the stack moved
between CodeBuild and MicroVMs cannot be asked about: it is given up after an hour, or at once
with `rerun: true` (`runner_host_changed`). No model is called, and its
role cannot call one.

### Recording grades and reading them

**Recording grades** (`record_bench_grades`): `nimbus bench grade`'s record per job (`job`
as `{stack}#{jobId}`, optionally its `cell`, and `hidden_tests` with `status`, counts,
`sha`, `head_sha`, `validation`, `tests_digest`, `graded_at`, `graded_by`), up to 200 a
call. Each must be of a job of this benchmark, of that job's own head, under its task's
current validated fixture, with counts that fit (`passed` is every one of `expected_total`
passed and none skipped, and its `tests_digest` is the one the validation recorded: the
same number of other test cases is not a pass); otherwise the batch is refused whole,
naming job and field. Grades
land on the same item `nimbus bench grade` writes.

**There is one write path for grades.** `record_bench_grades`, `POST /benches/{id}/grades`
and the CLI's `PUT /agent-jobs/benchmarks/{id}/grades` all call the same function
(`nimbus.agentjobs.evidence.record_grades`) and hold every grade to the same rules; no route
replaces a grade on record. A task of a stored bench is held to its frozen fixture and its
`ok` validation on record here. A task of a benchmark `nimbus bench run` made from a suite
file has no fixture on the stack: it is held to the definition the CLI recorded for it
(`PUT .../grading`: validation, hidden sha, `expected_total`, `tests_digest`), and its validation evidence
stays on the machine that ran `bench validate`. A task with neither takes no grade. The
same grade of the same head and validation again returns the one on record; a different one is refused unless `regrade` is
true with a `justification`, stored with the grade it supersedes in the job's history. An
`error` is not a grade: it is kept as an attempt, and the job stays ungraded and gradable.

**The report** ranks a graded benchmark on `hidden_test_pass_rate`, and only once every
decided job of a graded task has a grade under its one current validation, as for the CLI:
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
