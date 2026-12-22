# The `nimbus` CLI

The command line is the primary way to drive the harness. Everything the HTTP
API can do to a run or an evaluation, the CLI does against the same engine and
the same history store, with no server process in the way. `nimbus serve`
starts the API for anyone who would rather use the web UI, which makes the UI
one front door rather than the front door.

```
nimbus <command> [options]

  run      execute one run
  eval     run a determinism experiment, grade stored runs, or run a test suite
  models   list available models across every provider
  tools    list the registered toolsets
  runs     list stored runs, newest first
  show     print one stored run or evaluation as JSON
  bench    run a paired Updraft benchmark: dispatch, wait, report
  login    sign in to a deployed Nimbus stack; commands then run there
  logout   sign out; commands run on this machine again
  whoami   where commands run: which stack, and as whom
  init     write a starter test suite to edit into your own
  doctor   check your setup: history, model providers, the signed-in stack
  serve    start the HTTP API the web UI talks to

  --version     the installed version
  -v, --verbose also show the log (provider and AWS diagnostics) on stderr
  --local       this machine, even when signed in to a stack
```

## Installing

`nimbus` is a Python 3.12 package; [uv](https://docs.astral.sh/uv/) installs it
as a tool on your `PATH`, usable from any directory:

```bash
uv tool install "git+https://github.com/allenheltondev/llm-eval-harness#subdirectory=server"
uv tool upgrade nimbus-evals                     # later, for the newest
```

Then `nimbus doctor` says what is set up and what to do about the rest:

```
nimbus 0.1.0 (Python 3.12.3)

ok  history    /home/ada/.local/share/nimbus/history.db
ok  bedrock    42 models in us-east-1
--  anthropic  not configured
               -> set ANTHROPIC_API_KEY
--  openai     not configured
               -> set OPENAI_API_KEY
--  mistral    not configured
               -> set MISTRAL_API_KEY
--  ollama     not configured
               -> set OLLAMA_HOST
--  stack      not signed in; commands run on this machine
               -> `nimbus login --url https://<your-stack>` to run on a deployed stack
```

`ok` works, `--` is optional and not set up, `!!` is set up and broken — and
only `!!` makes it exit `1` (as does having nothing at all that can run a
model). `--json` gives the same checks as a document.

Working in a checkout of this repository instead, `make install` (or `uv sync`
inside `server/`) installs it into `server/.venv`:

```bash
cd server && uv run nimbus ...           # no activation needed
source server/.venv/bin/activate         # then plain `nimbus ...`
cd server && uv run python -m nimbus.cli ...
```

## A first suite

```bash
nimbus init                              # writes suite.yaml: four cases for a support prompt
nimbus models                            # pick a model id
nimbus eval --suite suite.yaml -m <model-id>
```

`init [FILE]` writes a commented example ([the same one as
docs/examples](examples/support-suite.yaml)) to edit into your own; `-m` puts
a model id in it, and it never replaces an existing file without `--force`.
[docs/suites.md](suites.md) is the reference.

## The two streams

**stdout is the product. stderr is the commentary.** Every command obeys this,
and it is the reason the obvious pipeline does the obvious thing:

```bash
nimbus run -m anthropic.claude-sonnet-4-20250514-v1:0 \
  -p 'Summarise the attached incident report' > summary.txt
```

`summary.txt` holds the model's answer and nothing else — no run id, no token
counts, no tool calls — while those still scroll past on the terminal as the
run happens. Progress lines are prefixed with `| ` so they are easy to read
next to whatever else is sharing the terminal, and easy to drop.

`--json` moves machine-readable output onto stdout instead: NDJSON for the
streaming commands (`run`, `eval`), a single JSON document for the rest. It is
byte-for-byte the event stream the API serves, so anything wrapping the harness
— a script, a CI job, an MCP server — reads one format, not two.

`--json` is accepted on either side of the subcommand. People type both.

## Exit codes

| Code | Meaning |
|---|---|
| `0` | The run or evaluation finished (and met the bar, when a gate flag set one). |
| `1` | The harness failed — a provider error, an unknown toolset, a missing id. |
| `2` | The invocation was wrong. |
| `3` | The evaluation ran, but did not meet the bar a gate flag set. |
| `130` | Cancelled (Ctrl-C). |

Without a gate flag a **grade of F is exit `0`**, and so is a suite with failing
cases. The evaluation succeeded; it is telling you the answer is bad. Reserve
`1` for "the harness could not do its job", so `set -e` in a script means what
you want it to mean.

`3` exists for CI, where "the answers are bad" has to fail the job. It only
happens when you ask for it, with one of the gate flags on `eval`:

| Flag | Exit `3` when |
|---|---|
| `--fail-under SCORE` | The overall score (0–100, the `score` in the result) is below `SCORE`, or there is no score. Any kind of evaluation. |
| `--fail-on-case-failure` | Any suite case did not pass — `failed`, `error` or `judge_error`. Suites only. |
| `--gate` | The suite's pass rate is below the file's `min_pass_rate` (every case must pass when it sets none). Cases pass at the file's `pass_threshold`. Suites only. |

The flags combine; every bar that is missed is named on stderr (`| gate failed:
…`). The harness's own verdict comes first: an evaluation that errored is `1`
and a cancelled one `130`, whatever the gate says — there is no result to hold
to a bar. The gates work the same with `--remote` (the stack's result is
judged here); `--detach` returns before there is a result, so combining it with
a gate flag or `--junit` is a usage error.

`--junit PATH` (suites only) writes a JUnit XML report: one `<testcase>` per
suite case, a `<failure>` carrying the score and the judge's reasoning for a
case that scored too low, and an `<error>` for one that never ran or went
unjudged. It is written whether or not a gate is set, and even when the
evaluation errored (as a single errored testcase), so CI always has a report
to show.

### In GitHub Actions

```yaml
jobs:
  evals:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v5
      - run: uv tool install "git+https://github.com/allenheltondev/llm-eval-harness#subdirectory=server"
      - name: Run the suite
        env:
          AWS_REGION: us-east-1   # plus credentials for whichever provider the suite uses
        run: nimbus eval --suite evals/support.yaml --gate --fail-under 80 --junit evals-junit.xml
      - name: Report
        if: ${{ !cancelled() }}
        uses: mikepenz/action-junit-report@v5
        with:
          report_paths: evals-junit.xml
```

The job fails on exit `3` (or `1`); the report step still runs and annotates
each failing case. To run on a deployed stack instead, sign in first
(`nimbus login`) — the same flags apply.

## `run`

```bash
nimbus run -m <model-id> -p 'your prompt'
```

The prompt can also arrive on stdin, which makes the harness an ordinary member
of a pipeline:

```bash
cat prompt.txt | nimbus run -m <model-id>
nimbus run -m <model-id> -p -   < prompt.txt        # the same, said explicitly
```

Stdin is only read when it is *not* a terminal. Running `nimbus run -m x`
at an interactive prompt with no `-p` reports a usage error rather than
silently blocking on a read you cannot see.

What arrives on stdin reaches the model **verbatim** — indentation and trailing
newlines included, since they are meaningful in code, markdown and
delimiter-based templates. Input that is entirely whitespace is rejected as a
usage error rather than sent.

| Option | Meaning |
|---|---|
| `-m`, `--model` | Model id, as listed by `nimbus models`. Required. |
| `--provider` | Which SDK executes the run (default `bedrock`). Must match the model's `source`. |
| `-p`, `--prompt` | The user prompt; `-` or omitted reads stdin. |
| `-s`, `--system` / `--system-file` | The system prompt, inline or from a file. |
| `--toolset` | A toolset from `nimbus tools`. |
| `--mcp-server` | A saved MCP server's id from `nimbus mcp list` (repeatable, at most 5). |
| `--max-tool-iterations` | Cap on agent loop turns (default 10). |
| `--temperature`, `--top-p`, `--max-tokens` | Sampling knobs. |
| `--guardrail-id`, `--guardrail-version` | Apply a Bedrock guardrail (Bedrock only). |

Setup failures — an unknown toolset, a guardrail on a non-Bedrock provider —
fail before anything executes and before a run row is written, exactly as they
do over HTTP. Failures *during* a run are reported on the progress stream and
persisted on the run row.

## `eval`

Three shapes, same command. Without `--run` or `--suite` it is a determinism
experiment: execute the prompt `n` times and grade the batch.

```bash
nimbus eval -m <model-id> -p 'your prompt' -n 10
```

With `--run` (repeatable) it grades runs that already exist, executing nothing
new:

```bash
nimbus eval --run 3f2a… --run 9c81… --rubric 'Penalise any tool call.'
```

With `--suite` it runs a file of test cases and grades each answer against
that case's own expectations — see **[suites.md](suites.md)**. The summary on
stderr lists every case, then a table of the pass rate and mean score per
[category of work](suites.md#categories-of-work):

```bash
nimbus eval --suite cases.yaml                 # the file's model
nimbus eval --suite cases.yaml -m <other>      # same cases, another model
```

| Option | Meaning |
|---|---|
| `-n` | Repeats for a determinism experiment, clamped to 2–25 (default 10). |
| `--suite FILE` | Run a test suite from a YAML or JSON file. Run options given on the command line override the file's `run_config`; `-p`, `-n` and `--run` are errors with it. |
| `--run RUN_ID` | Grade this stored run instead of executing new ones; repeatable. |
| `--rubric` | Extra rubric text for the judge. |
| `--tag TAG` | Label the evaluation, to find it again by (`GET /evaluations?tag=TAG`, `list_evaluations` over MCP); repeatable. 1–100 of letters, digits, `.`, `_`, `:`, `/`, `@`, `-`, starting with a letter or digit. A suite file's own `tags` are added after these. See [Tags](suites.md#tags). |
| `--no-auto-tags` | Don't add the automatic `repo:` and `suite:` tags (below). |
| `--calibrate` | Suites only: also have the judge score each case's `expected` answer and an empty one, and flag cases where it can't tell them apart. See [Calibrating the judge](suites.md#calibrating-the-judge). |
| `--max-cost USD` | Stop starting new runs once the estimated spend would pass this many dollars; the evaluation still completes, graded on the runs it made, with `budget_exhausted: true`. Overrides a suite file's `max_cost_usd`. Costs are estimates — see [Cost and budgets](suites.md#cost-and-budgets). |
| `--arm MODEL` | With `--suite`: run the suite on this model and compare the models — see [Comparing models](#comparing-models). Repeatable; `PROVIDER=MODEL` picks the provider. |
| `--all-arms` | With `--suite`: run every arm the file declares (`arms:` or `matrix:`) and compare them — see [Fallback readiness](suites.md#fallback-readiness). Run options such as `--temperature` apply to every arm; `-m`, `--provider`, `--system` and `--system-file` are refused, since they would override what the arms vary. |
| `--baseline ARM` | With `--all-arms` or `--arm`: the arm the others are measured against. Turns on the fallback analysis. |
| `--require-ready` | With a baseline: exit `3` unless every other arm is `ready`. `inconclusive` counts as not ready. |
| `--remote` | Insist on the stack you signed in to with `login` (already the default once signed in); fails rather than running here when you are not — see [Running on a deployed stack](#running-on-a-deployed-stack). |
| `--detach` | On a stack: submit, print the evaluation's id and link, and return without following it. |
| `--fail-under SCORE` | Exit `3` when the overall score (0–100) is below `SCORE` — see [Exit codes](#exit-codes). |
| `--fail-on-case-failure` | Suites: exit `3` when any case does not pass. |
| `--gate` | Suites: exit `3` when the pass rate is below the file's `min_pass_rate` (default: every case). |
| `--junit PATH` | Suites: write a JUnit XML report, one testcase per case. |
| `--grader-model`, `--grader-provider`, `--grader-system` | The judge. Independent of the graded runs — an OpenAI judge grading Bedrock runs is a reasonable setup. A non-Bedrock `--grader-provider` **requires** `--grader-model`: the built-in default is a Bedrock model id, and no default is invented for the other providers. |

Plus every `run` option above, which describes the repeats.

**Automatic tags.** Unless `--no-auto-tags`, `eval` also tags the evaluation
with:

- `repo:<owner>/<name>`: from `GITHUB_REPOSITORY` when it is set (GitHub Actions
  sets it), else from `git remote get-url origin` in the suite file's directory
  (the working directory, without `--suite`). `https://github.com/…`,
  `ssh://git@github.com/…` and `git@github.com:…` remotes count, with `.git`
  dropped; anything else — another host, no `origin`, not a checkout, no `git` —
  adds no tag, and is never an error.
- `suite:<name>`: the suite's `name`, with anything a tag can't hold turned into
  `-` (`Order Triage` is `suite:Order-Triage`).

The tags show on the `evaluation …` progress line, in the `eval_start` event with
`--json`, and as `tags` in the result printed on stdout (and with `--detach`).

The API answers `202` and runs evaluations in the background, because a request
cannot wait fifteen minutes. A CLI invocation *is* the job: it runs in the
foreground, and Ctrl-C cancels the evaluation rather than just stopping your
view of it. The terminal state lands on stdout as JSON; the grade and the
judge's reasoning are summarised on stderr.

### Fallback readiness

To ask *"if the primary is unavailable, can this stand in?"*, declare the arms (a model **and** the
prompt it gets) in the suite file and run them all:

```bash
nimbus eval --suite fallback-suite.yaml --all-arms
nimbus eval --suite fallback-suite.yaml --all-arms --require-ready   # CI: exit 3 unless ready
nimbus compare <eval-id> <eval-id> --baseline <arm>                  # re-judge what already ran
```

Each arm is a stored evaluation tagged with its name, so `nimbus compare` and the web app can
re-run the analysis with a different baseline and no model calls. The output lists, per candidate,
its verdict and the reasons, the cases it broke and fixed, what it changes from the baseline, and
warnings about how far to trust it. stdout is the comparison as JSON; with `--json` it is the last
line (`"type": "comparison"`). The verdicts, the statistics behind them, and the file format are in
[Fallback readiness](suites.md#fallback-readiness).

`nimbus compare` takes two or more evaluation ids (`--baseline` by arm name or evaluation id,
`--require-ready`, `--local` for this machine) and works on the signed-in stack too.

`--save PLAN` (on `eval --all-arms` or `--arm … --baseline`, and on `compare`) writes a **fallback
plan**: the arms shown ready to stand in for the baseline, pinned to the suite, prompts and bar they
were judged on. `nimbus plan check PLAN [--suite FILE]` says, offline and free, whether that still
holds, and exits `3` when it does not, so CI can hold a deploy on it. `--max-age-days` (with
`--save`) sets how long a plan stays good (default 30). See
[Saving the result](suites.md#saving-the-result-the-fallback-plan).

### Comparing models

`--arm` runs one suite on several models and ranks them:

```bash
nimbus eval --suite suite.yaml --arm anthropic.claude-sonnet-4-5 --arm openai=gpt-4o
```

Each arm is an ordinary suite evaluation — its own history row (`nimbus show
<id>`), cost and `--max-cost` — run one after another on this machine. stdout is
the comparison as JSON (`arms`, `ranking`, `winner`, `cases`, `split_cases`);
stderr has the table, the winner, and the cases the models disagree on, which
are the ones worth reading. With `--json`, every arm's events stream first and
the comparison is the last line (`"type": "comparison"`).

The comparison also breaks every arm's pass rate down by the [category of
work](suites.md#categories-of-work) of each case, with the change from the
baseline in points (`categories` in the JSON):

```
▎ by category (pass rate; change from the baseline in points):
▎ CATEGORY     CASES  primary  terse
▎ ui           4      100%     75% (-25)
▎ algorithmic  6      100%     100% (+0)
```

Arms rank by pass rate, then mean judge score, then cost. Cost only orders
models that are equally good; equal quality is reported as a tie, not a win. Only
arms that completed are ranked, and an arm that failed is listed without
stopping the others (the exit code is then non-zero). A gap of one case on a
small suite with one repeat is noise: raise `repeats` before trusting it.

Each arm is a stored evaluation, so the web app shows the same comparison: tick two or more
finished suite evaluations in the Evals tab's list and choose **Compare models**, or open
`#/evals/compare/<id>,<id>`. It ranks the same way, calls level quality a tie, marks the cases
the models disagree on, and lists a model that did not complete without ranking it. The API is
`GET /api/v1/evaluations/compare?ids=<id>&ids=<id>` (2–12 evaluations; `400` when they are not
all suites, did not run the same suite, share an arm name, or ran the same model twice; `baseline=` turns on the
[fallback analysis](suites.md#fallback-readiness)).

`--arm` cannot be combined with `--model`, `--detach`, `--remote`, `--junit` or
the gate flags (it ranks models, it does not gate one), and it does not run on
a signed-in stack: add `--local`.

## `nimbus bench`

A paired benchmark runs every task of a file on every Updraft team (a pool; a one-agent team
is a fixed model) — once, or `trials` times — so the teams, the report's arms, are compared
on the same work. Each cell is an ordinary Updraft job (normal review, revisions and CI)
tagged with the benchmark, task, team and trial. `nimbus bench` does it end to end: dispatch, wait for the jobs, print the paired
report ([`GET /agent-jobs/benchmarks/{benchmark_id}`](agent-jobs.md#benchmarks)).

```bash
nimbus bench init                          # write a commented starter bench.yaml
nimbus bench validate --suite bench.yaml [--task ID]            # qualify the hidden tests; dispatches nothing
nimbus bench run --suite bench.yaml        # dispatch, wait, report (the id is printed first)
nimbus bench run --suite bench.yaml --no-wait                   # dispatch, print the id, return
nimbus bench run --suite bench.yaml --benchmark-id <id>         # resume: safe to repeat
nimbus bench run --suite bench.yaml --preflight                 # what would run and cost; dispatch nothing
nimbus bench run --suite bench.yaml --yes                       # dispatch despite the preflight's warnings
nimbus bench grade <benchmark-id> --suite bench.yaml            # run the hidden tests on each job's head
nimbus bench report <benchmark-id> [--json]  # the paired report, any time later
nimbus bench runs                          # recent benchmarks
nimbus bench production <benchmark-id>     # its tier routes beside production outcomes
```

The file:

```yaml
updraft:
  url: https://updraft.example.com   # Updraft's URL; the key comes from NIMBUS_UPDRAFT_API_KEY
repository: owner/benchmark-repo
workflow: implement            # a published benchmark workflow
actor: octocat                 # the login runs are dispatched as: one of the workflow's actors
teams: [flash, baseline]       # Updraft teams (pools) to compare
tasks:
  - id: add-retry-backoff
    issue: 14
    tags: [domain-payments, long-context]   # optional; the report prints a table per tag
  - id: fix-pagination
    issue: 15
timeout_minutes: 180           # optional; how long `run` waits (default 180)
trials: 3                      # optional; run every task x team this many times (1-20, default 1)
```

A task may pin its starting commit and carry hidden tests (see [Hidden tests](#hidden-tests-nimbus-bench-validate-and-nimbus-bench-grade)):

```yaml
grading:
  remote: git@github.com:owner/benchmark-grading.git   # private; not the benchmark repository
  image: node:22                 # the container the hidden tests run in
  runtime: docker                # optional: docker (default) or podman
  network: none                  # optional: the container's network (default none)
  timeout_seconds: 600           # optional: the command's time limit, per run
tasks:
  - id: ogf-507
    issue: 507
    base: 3f9c2e...              # the full commit SHA every team starts from
    reference: refs/nimbus/reference/ogf-507-v1   # a known-good solution, in the grading remote
    faults: [refs/nimbus/fault/ogf-507-race]       # optional: broken solutions the tests must fail
    hidden_tests:
      ref: refs/nimbus/hidden/ogf-507-v1           # in the grading remote
      sha: 8a41d0...                               # the commit the ref is frozen at
      paths: [tests/hidden/]                       # overlaid from that commit
      command: npx vitest run tests/hidden --reporter=junit --outputFile=hidden-report.xml
      report: hidden-report.xml                    # the JUnit XML report the command writes
      expected_total: 4                            # a pass needs exactly this many test cases
```

`report` and `expected_total` are required: a run is read from the report, never from what
the command printed or how it exited. A `command` that runs a script the checkout defines
(`npm test`, `npm run`, `pnpm`/`yarn run`, `make`) is refused unless the file defining it
(`package.json`, `Makefile`) is among `paths`, so that the hidden commit's own is the one run:
the manifest of the directory the command is in by then. `cd web && npm test`, `npm --prefix
web test` and `make -C web` need `web/package.json` or `web/Makefile`; the root one does not
count. A `command` that starts from a file of the checkout (`sh run-tests.sh`, `python
tools/check.py`, `./run-tests`) is refused the same way, resolved against that directory,
unless `paths` supplies that file. A `cd`, `--prefix` or `-C` that leaves the checkout or
uses a variable cannot be resolved, and is refused when such a file follows it. `report` may sit in a subdirectory; if any directory of its path
is a link in the checkout under test, the command is not run and the job is an `error`.

#### Two fixture sources: refs or a freeze commit

The task above names a ref for its hidden tests, its reference and each fault. A task may
instead name one **freeze commit** of the grading repository, and its own directory in it:

```yaml
  - id: ogf-507
    issue: 507
    base: 3f9c2e...              # as above, required
    fixture_source:
      repo: git@github.com:owner/benchmark-grading.git   # a git URL, no credentials in it
      commit: 5be1c7...          # the freeze commit's full SHA (never a branch name)
      case_path: cases/ogf-507   # the case's directory in that commit
    hidden_tests:                # no ref, sha or paths: the case directory supplies them
      command: npx vitest run tests/hidden --reporter=junit --outputFile=hidden-report.xml
      report: hidden-report.xml
      expected_total: 4
```

```
cases/ogf-507/
  hidden/tests/hidden/race.test.ts   # overlaid as tests/hidden/race.test.ts
  reference.patch                    # base -> known-good solution
  faults/no-jitter.patch             # each a broken solution (optional, at most 20)
```

- **Hidden tests**: every file under `hidden/`, at its path below it. The rule that a
  `command` starts only from hidden files is checked when the commit is read.
- **Reference**: `base` with `reference.patch` applied.
- **Faults**: each `faults/*.patch` may be incremental (a diff of the reference) or full (a
  diff of `base`). `validate` tries each patch on both trees and uses the one it applies to,
  recorded as the fault's `fault_semantics`: `base+fault` or `reference+fault`. One that
  applies to both (say, it touches only files the reference does not) is ambiguous and is
  refused, never guessed at: rewrite it so that it applies to one.
- Patches are applied by `git apply`: whole, with exact context. One that does not apply
  (`reference.patch` to `base`, or a fault to either tree), and an ambiguous fault, makes the task `patch_failed`,
  naming the patch.
- Any other file in the case directory is ignored, including one in `faults/` not named
  `*.patch`. The number of faults run is in `validate`'s output.
- `reference` and `faults` cannot be given with `fixture_source`. `repo` takes the place of
  `grading.remote` for the task, so a suite may mix both kinds.

| Use | When |
|---|---|
| `fixture_source` | Many cases frozen together: one push holds every hidden test, reference and fault, and one commit names them all. Fixtures that are written as patches. |
| `ref`, `sha`, `reference`, `faults` | A few tasks, or tasks revised one at a time: a new ref for one changes no other task. Fixtures that already are commits, or that a patch cannot express. |

Moving to another freeze commit unvalidates **every** task that names it, those whose files
did not change included. To revise one case, point only that task at the new commit.

`base` is sent to Updraft as `baseSha` with the task's first request; a task with
`hidden_tests` must name it, because its tests were validated on that commit. `reference`,
`faults`, `fixture_source` and `hidden_tests` never leave this machine's grading: Updraft and the stack are told
a task's id, issue and tags only.

The whole file is checked before anything is dispatched: unknown keys, missing fields,
duplicate task or team ids and ids outside `^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$` are all
reported at once, exit 2. One benchmark holds at most 16 teams, 500 tasks and 8,000 jobs.
`repository` is any repository of Updraft's published config. Each issue must carry the
`updraft:team-run` label, applied by `actor`.

Each task × trial is one `POST {updraft.url}/api/team-runs` with body `{repository,
issue, workflow, actor, teams, runKey, tags: {benchmarkId, taskId, trial}, baseSha?}`; the
answer says how each team went. `runKey` is `benchmarkId:taskId:trial`, and the tags are how
the report finds the benchmark's jobs (Updraft repeats them without reading them). Updraft
starts each team once per run key and answers
`duplicate` after, so `--benchmark-id` resumes safely; throttled teams are sent again ([below](#more-jobs-than-updraft-runs-at-once)). Every
request of a task after the first sends the `baseSha` Updraft answered for it (kept in the
local record, so a resume uses it too), so all its jobs start from one commit. A resume may
add teams and tasks and change tags; it may not change the repository, workflow, trials or a
task's issue (exit 2). A benchmark dispatched before team runs (through Updraft's retired
`/api/benchmark` routes) is not resumed either, exit 2: Updraft named those jobs and pinned
their commits under other keys, so it would start every one again. That holds even when its
record lists nothing as sent: an interrupted run sent requests before it noted them. Its
finished jobs stay in
`bench report`; run what is left under a new benchmark id. Whether the teams of a task ran the same base commit and issue text is
read afterwards from each job's `ran`.

The key is a team run key, created on the Team runs page of Updraft's console (scopes `team-runs:read` and
`team-runs:start`), sent as `x-api-key`. It is read from `NIMBUS_UPDRAFT_API_KEY` when the
file's `updraft.url` is the Updraft named by `NIMBUS_UPDRAFT_URL` (same scheme, host, port and
base path) — a suite file can name any host, and a reusable key never goes to one it was not
configured for — else from the file's `updraft.api_key` (keep it out of a file you commit). It
is never printed. With no key, `run` stops: `not connected to Updraft: no API key`. A cell
refused for the key is reported as `401 updraft_key_rejected` or `403 updraft_scope_missing`;
any other refusal (`invalid_team`, `actor_not_allowed`, `issue_needs_team_run_label`,
`base_unavailable`, ...) is reported for the request's teams, the rest go on, and the
command exits 1. For `invalid_team` only the team Updraft names is refused, with its reason; the
request's other teams are sent again without it.

### More jobs than Updraft runs at once

Updraft limits how many jobs run at a time (per installation, across Updraft, and per agent
where its config sets `maxConcurrent`) and does not queue the rest: it answers `429 throttled`
and keeps nothing, so a job starts only when it is sent again. `bench run`, `bench suite
launch` and `bench suite dispatch` do that. Every minute they send what is waiting until
Updraft is full again, so a benchmark can have many more jobs than there are slots:

```
| 9 job(s) started, 495 waiting: the installation is running as many jobs as it may
```

- **Leave the command running**, on a machine that stays awake. It has to be there to start
  each job. Interrupted, nothing is lost: resume with the same benchmark id.
- They give up when **no job has started for 240 minutes** (longer than one Updraft job may
  run), exit 1 and print the command that resumes. `--capacity-wait-minutes N` changes
  that; `0` does not wait. `bench run --no-wait` does not wait unless given the option.
- `bench run`'s `timeout_minutes` starts once every job has started.
- The daily job quota and the monthly compute quota throttle the same way, and the line says
  which it is. The daily one resets at 00:00 UTC: raise the quota first, or give
  `--capacity-wait-minutes 1500` to wait for the next day.
- A team whose own agents are full does not hold up the others.
- An Updraft outage while jobs wait is waited out the same way: nothing is refused for it.

### The preflight

Before anything is dispatched or recorded, `run` prints its preflight on stderr (the server's
own, see [Benchmarks](agent-jobs.md#benchmarks)): the jobs to send per team, each team's
estimated cost with its interval from the stack's stored jobs of that team
(`GET /benchmark-cost-history`), and job time; then any blockers and warnings. Updraft's
catalog (read with the same key) checks the repository, workflow, actor and teams, and that
each issue with jobs still to send carries the `updraft:team-run` label. The preflight also counts
the tasks whose hidden tests are ready. A blocker (a repository Updraft does not have, a workflow gone, an
actor no longer allowed, a team with no pool, a team with no enabled agent (these two only for a task and trial that cannot have started: the others keep their own config), an issue without the label, too many cells, hidden tests with no `ok` validation for exactly what
the file names) stops `run`, exit 2, and `--yes` does not override it; warnings (catalog unreadable, small sample, unknown cost) need a `y` at the terminal
or `--yes`. If Updraft rejects the key for the catalog, `run` stops, exit 1. `--preflight`
prints it and returns (exit 0, or 1 with a blocker). A resume counts as sent only the cells
its record says Updraft took.

### Waiting and the report

Waiting polls the report on the signed-in stack (or with `--local`, this machine's API),
naming every team, task and the trial count so unfinished cells show as pending. When nothing
dispatched is pending the report prints: the table on stderr — hidden-test pass, merge-ready, success,
acceptance and CI rates (from each job's review and CI checks), rounds, cost per success,
median time — then what ran and reviewed each arm, rates by model family, input size, tag and
difficulty tier with each tier's route, each pair of arms on `success` and `merge_ready` with
McNemar's test, a `ran:` line for each task whose arms did not run the same base commit and
issue text (left out of the pairs), and the warnings. stdout is the report as JSON (`--json`:
one `"type": "benchmark_report"` document). On timeout it exits 1, lists what is pending and
prints the command that resumes.

Before dispatching, `run` records the benchmark's teams, actor, tasks, issues, tags, trials,
stack and start time (and, as answers come, each task's base commit) in `$XDG_DATA_HOME/nimbus/benchmarks/<benchmark-id>.json`. `bench report`
and a resume read it, so the report holds every cell dispatched and its window starts at the
first dispatch. A benchmark with no record here and not stored on the stack is reported from
what has finished alone, marked `"observation_only": true` and never `complete`.

### Hidden tests: `nimbus bench validate` and `nimbus bench grade`

Hidden tests are the benchmark's objective grade, and they are Nimbus's: Updraft never
receives them ([Hidden tests](agent-jobs.md#hidden-tests)). They live in the suite's grading
remote, and both commands run on this machine with your own git credentials. For a bench built
on the stack, the `validate_bench` MCP tool runs the same `validate` gates there instead
([Validating on the stack](mcp-server.md#validating-on-the-stack)).

`nimbus bench validate --suite bench.yaml [--task ID] [--repeats N] [--timeout-seconds N]
[--json]` qualifies every task with `hidden_tests` (or only `--task`, repeatable). Nothing is
dispatched. In a scratch repository that is removed afterwards, for each task:

1. fetch `base` from `https://github.com/<repository>`, and the hidden ref, `reference` and
   `faults` from `grading.remote`; the hidden ref must be at its pinned `sha`. With a
   `fixture_source`, fetch its `commit` from its `repo` and hash each of the case's files;
2. check that none of them can be fetched from the benchmark repository, by name or by commit
   (with a `fixture_source`, that the freeze commit cannot), then apply the case's patches;
3. check out `base`, check out exactly the hidden `paths` over it, run `command`: its report
   must show a hidden test failing an assertion (`<failure>`), and that test must be one the
   reference then runs. A command that only exits non-zero and leaves no report (a broken
   install or build), or whose test cases errored before asserting (`<error>`: a collection
   or setup error, such as a module-level import of code `base` does not have yet), proves no
   hidden test ran, and is an `error`. Write the hidden tests so that they fail by assertion
   on `base`;
4. the same on `reference`: it must pass, its report holding exactly `expected_total` test
   cases, all passed;
5. repeat 3 and 4 `--repeats` times in all (default 3): the outcome, the counts and the test
   cases must not change;
6. the same on each fault: a test case the reference ran must fail an assertion.

The command runs in `grading.image` (`<runtime> run --rm --network <network>`, only the
checkout mounted, as your user); with no image it runs here, and `validate` says so.

| Status | Meaning |
|---|---|
| `ok` | isolated; a hidden test fails on `base`, all pass on `reference`, every time; a hidden test fails on every fault |
| `passes_on_base` | the hidden tests pass before the fix: they would pass anything |
| `fails_on_reference` | the hidden tests fail on the known-good solution |
| `no_reference` | fails on `base`, but the task names no `reference`: only half checked |
| `flaky` | the outcome, the counts or the test cases changed between repeats |
| `misses_fault` | the hidden tests pass a deliberately broken solution |
| `patch_failed` | a `fixture_source`'s `reference.patch` or a `faults/*.patch` does not apply, or a fault patch applies to both trees (ambiguous); the detail names it |
| `not_isolated` | no `grading.remote` or `fixture_source.repo`, or it is the benchmark repository itself |
| `exposed` | the hidden ref, the reference, a fault or the freeze commit can be fetched from the benchmark repository |
| `error` | a git step failed, the hidden ref is not at its pinned `sha`, the case directory is missing or has no `hidden/` files or `reference.patch`, the command could not run or timed out, its report could not be read, or a run on `base`, `reference` or a fault fell short without a hidden test failing (no report, another number of test cases, a non-zero exit with every case passed, test cases that errored instead of failing, a failure of a case the reference never ran) |

A run is read from the JUnit XML report the command writes at `report` (pytest
`--junitxml`, vitest `--reporter=junit`, jest-junit, go-junit-report, cargo-nextest). The
report is removed before the command starts, so one the checkout already held is never read.

| Run | When |
|---|---|
| `passed` | exit zero, and the report holds exactly `expected_total` test cases, all passed, none skipped, and (when grading) the same test cases the reference ran |
| `failed` | the report holds a test case that failed an assertion; or, with a `reason`, the run fell short another way: `tests_errored` (cases errored before asserting, none failed), `no_report`, `exit_nonzero`, `tests_missing` (another count, or a skipped case), `tests_differ` (other test cases than the validated ones) |
| `error` | the command timed out, could not start or was killed, its report is not readable JUnit XML, or the report's path leaves the checkout through a link (`unsafe_report_path`: the command is not run) |

The command's output and exit code alone never make a pass: the submitted code runs in the
same checkout and could print or exit as it likes.

It exits 0 only when every task checked is `ok`, and ends with `ready: N of M task(s)`.
`--json` prints one `"type": "benchmark_validation"` document with each task's commits, runs,
counts, isolation check and faults: the evidence record. Each task's entry also carries
`identity`, everything its key covers; with `validated_at` and `validated_by` added, that
entry is what `record_bench_validation` records for a bench or suite built on the stack
([Grading evidence](mcp-server.md#grading-evidence)). An `ok` task is also recorded in
`$XDG_DATA_HOME/nimbus/benchmarks/.validated.json`, with the digest of the test cases the
reference ran, keyed by everything it covered (the repository, the grading remote, the hidden
ref, commit, paths, command, report and expected count, the base, reference and faults, and
the image). For a `fixture_source` that is its `repo`, `commit` and `case_path` in place of
the remote, ref, commit, paths, reference and faults; `identity.files` also records the
SHA-256 of every hidden file and patch, which `grade` checks again. That key is the task's **validation**: its grading definition. Change any of them and the task is
unvalidated again; `bench run` then refuses it.

`nimbus bench grade BENCHMARK_ID --suite bench.yaml [--task ID] [--regrade --justification TEXT] [--host]
[--timeout-seconds N] [--since ISO] [--stack S] [--json]` grades the benchmark's finished
jobs. For each trial of each task with `hidden_tests`, it fetches the job's pull request head
from the benchmark repository and the hidden ref from the grading remote, overlays the hidden
`paths`, and runs `command`. Then it records the grades on the stack
(`PUT /agent-jobs/benchmarks/{id}/grades`), where `bench report` reads them. It first tells
the stack the validation each task is graded under (`PUT .../grading`, as `bench run` does
before dispatching): the report counts a grade only if it was made under that validation.

- A job already graded on the same head under the same validation is skipped; `--regrade`
  grades it again. The stack keeps a grade on record unless the new one is the same: a
  different one replaces it only with `--justification`, which `--regrade` requires (exit
  2 without) and which is stored with the superseding grade. A grade the stack refuses is
  named on stderr and in `--json`'s `refused`, and the command exits 1. Each grade carries
  who graded (`graded_by`, `nimbus-cli:<login>`); grades go up 200 a request. A job with a
  grader `error` is always tried again: the stack keeps the error as an attempt, not a
  grade. Change the hidden
  tests, their command, report, count or image, validate again, and every job of the task is
  graded again: until all are, the report withholds the ranking.
- A job that opened no pull request is recorded `not-run`, which counts as not passing. A
  job whose pull request has no recorded head commit is an `error`: its final commit is
  unknown, and the pull request's current head is not graded in its place.
- Entrant code runs only in `grading.image`. With no image, `grade` refuses unless you pass
  `--host`, which runs it on this machine unsandboxed.
- It refuses a task whose hidden tests are not validated, exit 2.
- Each job's result and the tail of its output are kept in
  `$XDG_DATA_HOME/nimbus/benchmarks/<benchmark-id>.grades.json`. The output never leaves this
  machine.
- It exits 1 when any job could not be graded (`error`): such a job has no grade, and the
  report withholds its ranking until every decided job has one.

### `nimbus bench calibrate` and `nimbus bench blind`

The reviewer (the judge) decides which patches are merge-ready and scores them on the rubric. Until
those calls are shown to agree with people reviewing the same patches, every quality ranking
and routing recommendation built on them is advisory (see [Calibrating the
judge](agent-jobs.md#calibrating-the-judge)). Measure it with a calibration dataset: 30–50
representative patches, including CI passes with poor engineering, failures and
borderline cases.

```yaml
version: cal-2026-12-v1                      # the dataset's own version, required
judge: { agent: judge, model: gpt-5-codex }  # required: the judge every call must come from
rubric_version: 1                            # required: only 1 (benchmark rubric v1) for now
patches:
  - id: p01                                  # a blind id: never the arm or the model
    split: calibration                       # or heldout: nothing is tuned on these
    revision: { repository: acme/sandbox, head_sha: 3f9c... }  # required: the commit reviewed
    job: updraft-prod#job_abc123             # the stored job its automated calls come from
    human:
      - { reviewer: r1, ready: false, rubric: { implementation: 2, tests: 3, security: 4, conventions: 3 }, evidence: "retry loop never backs off" }
      - { reviewer: r2, ready: false }
```

Instead of `job`, a patch may give its automated calls itself:
`automated: { ready: true, rubric: {...}, judge: { agent, model } }`.

Only a judge's completed review counts as its call. A job with no judge, or whose review
failed, has none, however the job's own readiness went: a failed run, failing CI
or failed verification aren't the judge's call. A call from another judge than the one named
is left out, and a call that doesn't show its judge counts but keeps the verdict advisory.
Each patch must be a different job and a different revision: two jobs that left the same head
are one patch. A stored job must have reviewed its patch's revision: the same repository, and
the same head where Updraft reports it. The judge's call is one review step's own record
(`steps[].review: {pullRequest, headSha, verdict, rubric?}`): the last review on the job's pull
request (`pr.number`) with a recorded verdict gives the verdict, the judge, the head and the
rubric together. A review that scored no rubric makes a call without one (`quality.rubric` is not
used): it counts toward ready/not-ready agreement, but not toward per-dimension bias, tuning or the
tuned rule's held-out score. A later review there without a verdict leaves the head unverified.
A job with no step `review` (older events, or a review that recorded no verdict) uses
`loop.verdict` and `quality.rubric` with its head unverified: `pr.headSha` is never taken as the
reviewed head, since it may be another push's and the verdict another pull request's. A job that
reviewed another revision is left out. One that doesn't report its reviewed head keeps
the verdict advisory.

`nimbus bench blind FILE [--out PACKET] [--seed N]` writes what reviewers see. It works before
any patch has a review. Each patch points at its immutable revision: the repository, the head
commit and a link to it. The pull request is given only as context, since it may have moved. For each patch,
that is its blind id, repository, issue and pull request, with blank fields to fill in. It never
includes the arm, agent, model, judge or any automated score. Patches are in a seeded random
order, not the dataset's.

`nimbus bench calibrate FILE [--json]` reads each named job from the signed-in stack (or
`--local`) and reports, on each split:
- agreement with people, with a Wilson interval;
- Cohen's kappa with a bootstrap 95% interval;
- false approvals (judge ready, people not) and false rejections, with rates and intervals;
- per rubric dimension, the judge's mean bias (0–4 scale) with an interval, and its mean
  absolute error.

People's call on a patch is their majority; a tie is left out and counted. When two reviewers
share patches, their own kappa is reported too.

It then tunes the rubric weights and readiness threshold on the **calibration split only** and
scores that rule on the held-out patches. Every candidate is scored on the same patches, those
whose rubric has all four dimensions, so no weighting wins by leaving hard patches out. How
many were left out is reported. The verdict is `credible` only on held-out evidence:
at least 30 patches, kappa's lower bound at least 0.6, and the false-approval rate's upper bound
at most 0.2. Otherwise it is `advisory`, with each reason. Every report names the dataset's
version, the judge and the rubric version. `dataset_hash` covers the file and `evidence_hash`
also covers every automated call measured, so a stored job that changes later gives another
hash.
`tests/fixtures/calibration/fixture-v1.yaml` is a synthetic regression fixture with every
number pinned in `tests/test_calibration.py`.

### `nimbus bench production`

`nimbus bench production BENCHMARK_ID [--since ISO] [--until ISO] [--stack S] [--repository OWNER/NAME]
[--kind implement|revision|review] [--json]` sets the benchmark's difficulty-tier routes beside
production outcomes in the window (default: the last 30 days), from the signed-in stack or
`--local`. The table goes to stderr and the JSON to stdout. Each tier × model row shows
both populations' sample sizes, success rates with intervals, cost, median time and flags
(`sparse`, `config_drift`, `selection_bias`, ...). Each proposal shows its status and rollback
criteria. It is read-only: a proposal is for a person to approve and apply in Updraft's config.
See [Benchmark vs production](agent-jobs.md#benchmark-vs-production) for what each field means.

### `nimbus bench suite`

Immutable suite versions (hashed sets of tasks) on the stack, and benchmarks launched from
them. Each command goes to the signed-in stack, or this machine's API with `--local`. `REF` is
`SUITE_ID` (the latest revision) or `SUITE_ID@REVISION`.

```sh
nimbus bench suite snapshot pilot --suite-id core --difficulty retry=hard   # core@1
nimbus bench suite list
nimbus bench suite show core@1
nimbus bench suite clone core@1 --to core --tags docs=docs,api --drop flaky  # core@2
nimbus bench suite export core@1 --out core-1.json
nimbus bench suite import core-1.json --suite-id core-import
nimbus bench suite launch core@2 --workflow build \
  --team flash --team baseline --trials 3 --benchmark-id release-12
nimbus bench suite dispatch release-12        # resume: send what was not dispatched
nimbus bench suite compare release-11 release-12
```

- `snapshot` saves a stored benchmark's tasks as a new version; `clone` copies a version, or
  with `--to` the same id makes its next revision. Identical content changes nothing.
- `launch` creates a benchmark of the version's tasks on the `--team`s (`--actor`: the login
  runs are dispatched as, default the workflow's only one), then shows its preflight as `bench run` does and dispatches every cell, [waiting for
  room](#more-jobs-than-updraft-runs-at-once) (`--no-dispatch` leaves it to `dispatch`). It exits 1 when Updraft refused a cell or some were left.
- `compare` reads `GET /agent-jobs/benchmark-comparison` and exits 0 only when the benchmarks
  are comparable: the same tasks, each run on the same base commit and issue text in every
  benchmark, under one reviewer. Otherwise it says why.

## Running on a deployed stack

Until you sign in, everything runs on this machine and is kept in its history.
Once you `nimbus login` to a deployed stack, **commands run there**: `run`,
`eval`, `runs`, `show`, `models` and `tools` all talk to the stack, so what you
run is stored in *its* history and shows up in its web UI next to what was
started there — labelled **CLI** — with the full per-case results, the
configuration it ran with, and links to every run. Every such command says so
on stderr (`| on https://… as ada@example.com`).

```bash
nimbus login --url https://d1234abcd.cloudfront.net        # once; prompts for email + password
nimbus eval --suite suite.yaml                             # runs on the stack, followed here
nimbus eval --detach -m <model-id> -p '...'                # submit and return
nimbus runs                                                # the stack's history
nimbus --local run -m <model-id> -p '...'                  # this machine, for one command
nimbus whoami                                              # ada@example.com @ https://…
nimbus logout                                              # back to this machine for good
```

What you see is the same as on this machine: a run's text streams to stdout,
an evaluation's progress goes to stderr and its terminal state to stdout as
JSON (plus a `url`), the exit codes are the same, and `--json` streams the same
NDJSON. The difference is where it runs and is kept. An evaluation's link to its
page in the web UI is printed when it starts and again when it finishes
(`https://…/#/evals/<id>`); the page opens straight to it.

- **Where it runs.** The CLI asks the server (`GET /health`) and uses the lane
  its own UI would: the cloud lane on a deployed stack, the server's own
  process on a laptop's `nimbus serve`. Model credentials are the
  server's, not yours — `nimbus models` lists what the *stack* can use; suites,
  `--run` and every run option work as they do locally, with the server's usual
  limits (a cloud request is capped at 200,000 bytes).
- **Ctrl-C cancels it on the server**, as it would locally — the run or
  evaluation is the server's, and stopping only your view would leave it
  running unwatched. Use `eval --detach` to submit and walk away; follow it in
  the UI.
- **A dropped connection is not a failed evaluation.** A long evaluation can
  outlive one HTTP request; the CLI reconnects and carries on from where it
  was (the server replays the event log to each new subscriber), and only
  gives up — pointing you at the link — after repeated failures to connect.
- **Grading runs from this machine.** `eval --run <id>` with ids the stack has
  never seen (runs made here, before you signed in or with `--local`) grades
  them here instead, and says so: `| Run '<id>' not found on https://…; grading
  on this machine instead`. It falls back only when the stack refuses the
  request up front, so nothing is ever graded twice.
- **`--local` and `--db` mean this machine.** `--db` names a local history
  file, so it implies `--local`. `eval --remote` is the opposite: it insists on
  the stack, and fails rather than running here when you are not signed in —
  or, with `--run`, when the stack does not have the runs.

### Signing in

`login` reads the stack's user pool from its `/health` and signs in with the
same email and password as the web UI (a Ready, Set, Cloud account; the
stack's owner grants it with `make grant-access`). The password is read without echo, or from
stdin with `--password-stdin` for scripts, and is never stored. An invited
user's first sign-in asks for a permanent password, which needs a terminal.
`--url` is remembered, so a later `login` only asks for the password.

The login is saved at `~/.config/nimbus/login.json` (or under
`$XDG_CONFIG_HOME`, or `$NIMBUS_CONFIG_DIR`), readable by you alone
(mode `0600`). It holds the ID token the API checks and the refresh token the
CLI uses to renew it, so it lasts until the refresh token does (30 days by
default) and a command never asks you to sign in mid-way. `logout`
revokes the refresh token and deletes the file. Plain `http://` URLs are
refused except for `localhost`, so the token never crosses a network
unencrypted. A server with sign-in switched off (a local `serve`) needs no
password: `login --url http://localhost:8000` just remembers it.

## `models`, `tools`

`models` aggregates every provider exactly as `GET /models` does, including its
degrade-to-empty behaviour: a provider that fails to list contributes nothing
and does not fail the command. Providers with no credentials are named on
stderr so an empty table explains itself.

The `PROVIDER` column is the value to pass back as `--provider`.

`tools` lists the registered toolsets and the tool names each exposes to the
model — the valid values for `--toolset`.

## `mcp`

Remote MCP servers (streamable HTTP) whose tools a run may call. Like `tools`,
it acts on the signed-in stack — through its API, so the stack encrypts the
headers — or on this machine with `--local`.

```bash
nimbus mcp add GitHub https://mcp.example.com/mcp --header Authorization   # prompts, no echo
nimbus mcp add Docs https://docs.example.com/mcp --header 'X-Api-Key: k'  # inline (lands in shell history)
nimbus mcp list                                  # ID, NAME, URL, HEADERS (names only)
nimbus mcp test <id>                             # connect and list its tools; exit 1 if it cannot
nimbus mcp update <id> --url https://... --header 'X-Api-Key: new' --remove-header Old
nimbus mcp remove <id>
nimbus run -m <model> -p '...' --mcp-server <id> # use it on a run (or eval, or a suite)
```

`add` prints the new id alone on stdout, so `id=$(nimbus mcp add ...)` works.
Header values are never printed; `update` keeps every header it is not told to
set or remove. Tools are named `mcp-<server slug>_<tool>`
(`mcp-github_search_issues`), so they never collide with built-in tools. On a deployed stack, only public `https` URLs are
accepted.

## `keys`

Personal keys an AI assistant presents to a deployed stack's MCP server (the
other direction from `mcp` above, which is servers a *run* connects to). A key
acts as one user of the stack, with the scopes it was given, until it expires
or is revoked. `keys` runs with your AWS credentials straight against the
stack's table and user pool, not through its API: no key, and no MCP tool, can
mint another.

```bash
nimbus keys create --stack llm-eval-harness --label 'laptop claude' \
  --user you@example.com --scope all:read --scope bench:write [--days 90]
nimbus keys list --stack llm-eval-harness       # ID, LABEL, USER, SCOPES, EXPIRES, LAST USED
nimbus keys revoke <id> --stack llm-eval-harness # its next request is refused
```

Scopes are `<area>:read` or `<area>:write` for `runs`, `evals`, `bench`,
`suites` and `history`; `all:read` and `all:write` name every area. A key lives
90 days unless `--days` says otherwise (1 to 366), and one user may hold at
most 5 live keys at once. `create` refuses a user who is disabled or not in the
stack's access group, the same check the server makes on every request.

`create` prints the key alone on stdout (with `--json`, inside the key's
record), once: it is stored nowhere but your MCP client, so `key=$(nimbus keys
create ...)` works and nothing else ever shows it. The stack is found from
`--table`, `--user-pool-id` and `--group`; else from `--stack NAME`'s outputs
(`TableName`, `UserPoolId`, `AccessGroupName`); else from `NIMBUS_EVAL_TABLE`,
`NIMBUS_AUTH_USER_POOL_ID` and `NIMBUS_AUTH_REQUIRED_GROUP`. The region is
`--region`, else the pool's, else `NIMBUS_AWS_REGION`.

The web app's **Settings → AI assistant keys** does the same on a deployed stack, as the
signed-in user, with no AWS credentials: it lists every key, mints one that acts as you
(only within 15 minutes of signing in; otherwise it offers to sign in again), revokes any,
and shows a new key once with the steps to connect Claude Code that keep it in
`NIMBUS_MCP_KEY`. It calls `GET`/`POST /api/v1/mcp-keys` and `DELETE /api/v1/mcp-keys/{id}`,
which take only a Cognito session, never an MCP key. Locally, with sign-in off, there are
no keys: the MCP server is open on localhost. What a key reaches, and how to connect a
client with one, is in [docs/mcp-server.md](mcp-server.md).

## `tenants`

A tenant is a team with its own benches, suites, grades, validation evidence and Updraft
API key on a deployed stack. Anyone not assigned to one is in the `default` tenant, which
holds everything stored before there were tenants. `tenants` runs with your AWS
credentials, as `keys` does: no route or MCP tool changes a tenant.

```bash
nimbus tenants create acme --name 'Acme' --stack llm-eval-harness
nimbus tenants assign acme --user you@example.com --stack llm-eval-harness
nimbus tenants connect acme --installation <id> --stack llm-eval-harness
nimbus tenants list --stack llm-eval-harness
```

- `create` also makes the empty secret `/nimbus/<stack>/tenant/<id>/updraft-api-key`. A
  user in the tenant then sets the key under **Settings**. Until then the tenant cannot
  dispatch: it never falls back to the stack's own key.
- `assign` moves a user, and every MCP key acting as them, from their next request.
  **Assign someone before you grant them access to the stack**: until then they are in
  `default` and see what it holds. `assign default` takes them out of their tenant.
- `connect` gives a tenant one Updraft installation: its jobs, those already stored
  included, and the use of its API keys. Its id is the number in its keys
  (`updraft_tr_<id>_...`). An installation is one tenant's at a time; one nobody claims is
  the default tenant's. **Connect it before setting the key**: a key of an installation the
  tenant does not own is refused, both when it is set and at every dispatch, because its
  jobs would be reported to someone else.

Not separated yet: evaluations and runs outside benches, saved MCP servers and the list of
MCP keys are the whole stack's. Tenants keep teams apart, not customers who must not trust
each other.

## `runs`, `show`

```bash
nimbus runs --limit 50 --model <model-id> --status error
nimbus show <run-id-or-evaluation-id>
```

`runs` pages newest-first; when more rows exist, the cursor to continue from is
printed on stderr. `show` takes either kind of id and looks in both, because
from the outside you have an id and you want to see it.

## `promote`

A run that showed a real problem is a good test. `promote` turns it into a suite case:

```bash
nimbus promote <run-id>                                  # print the case, to paste
nimbus promote <run-id> --suite suite.yaml --id late-refund
nimbus promote <run-id> --suite new.yaml --criteria "Must say 30 days"   # creates new.yaml
```

The case takes the run's prompt as its `input`. The run's *answer* is not assumed correct: it
becomes the case's `expected` reference only with `--expected`, so check it first. `--criteria`
adds what a good answer must satisfy. `--critical` marks the case one a fallback must never break. Works on the signed-in stack too, like `show`.

With `--suite` the case is appended to the file as text, so the file's comments and layout stay
exactly as they were, and the file is created (configured as the run was) when it does not exist.
The result is read back before anything is written; a case id already in the suite, `cases`
not being the last key, or `cases` written inline as `[ ... ]` are refused with the case printed
for you to place by hand, and the file is left untouched.

## `serve`

```bash
nimbus serve --port 8000 --reload
```

Starts the FastAPI app the SPA talks to. The UI is one way to use the harness,
so starting it is a subcommand rather than a separate thing to learn. The same app
serves the [MCP server](mcp-server.md) at `/api/v1/mcp`, open on localhost.

## Configuration

The CLI reads the same environment as the server (see the Configuration section
of the README) — `NIMBUS_`-prefixed variables, plus the standard
`ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `MISTRAL_API_KEY` / `OLLAMA_HOST` names.

The command was called `evalharness` before the rename to Nimbus. The old
`EVALHARNESS_*` variables are still read (after their `NIMBUS_*` names), the
old history file keeps being used until a new one exists, and a saved login
moves from `~/.config/evalharness` to `~/.config/nimbus` on first use. Only the
command name itself changed with nothing left behind: run `nimbus` where you
ran `evalharness`.

History is kept in `~/.local/share/nimbus/history.db` (`$XDG_DATA_HOME/nimbus/`
when that is set), one store for every directory you run `nimbus` from. A
`./data/nimbus.db` in the directory it starts in — a checkout's `server/` — is
used instead when it exists, so existing history stays where it was.

Library warnings (a provider that is not set up, an AWS credential lookup) stay
off the terminal; the commands explain those themselves. `-v` shows the full
log on stderr when you need the detail.

`--db` overrides `NIMBUS_DB_PATH` for one invocation, which is the quick
way to keep an experiment's history out of your main store:

```bash
nimbus --db /tmp/scratch.db run -m <model-id> -p 'throwaway'
```

It is exported into the environment rather than held privately, so
`nimbus --db … serve` starts a server reading that same store — uvicorn
imports the app by string, and with `--reload` in a child process, and the
app builds its own settings from the environment at startup.

`--db` also **pins the history backend to SQLite** for that invocation. Naming
a SQLite file while the environment says `NIMBUS_HISTORY_BACKEND=dynamodb`
would otherwise create the file and then write every run to DynamoDB anyway,
which is the opposite of the isolated scratch store `--db` exists to give you.

## Smoke-testing a deployment

`scripts/deploy_smoke.py` checks that a deployed stack actually serves requests —
`/health` answering with its real payload (so the Lambda Web Adapter booted and
FastAPI is up), auth switched on with the Cognito pool published, a protected
route returning the API's own 401 envelope, and CloudFront routing deep SPA
links to `index.html`.

```bash
python3 scripts/deploy_smoke.py --url https://your-distribution.cloudfront.net
```

Standard library only, no credentials, no model calls, no spend — every deploy
runs it. It does **not** cover anything needing a real token: whether
`Authorization` survives CloudFront, NDJSON streaming, or Cognito sign-in. The
header question is unanswerable this way on purpose, since a missing and an
invalid token deliberately return the same message.

Not to be confused with `make smoke` (`scripts/live_smoke.py`), which is gated
behind `RUN_LIVE_BEDROCK=1`, needs AWS credentials and makes real Bedrock calls.

## Why argparse

The CLI uses nothing but the standard library. A `click` or `typer` dependency
would ride into the Lambda artifact, which has a hard 250 MB unzipped ceiling
it is already pruning packages to stay under (see
`docs/serverless-deploy-infra.md`), in exchange for nothing this parser cannot
already do.
