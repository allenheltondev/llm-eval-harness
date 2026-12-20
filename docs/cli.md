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

A paired benchmark runs every case of a file on every arm (an Updraft agent) — once, or
`trials` times — so the arms are compared on exactly the same work. `nimbus bench` does it end to end: dispatch each case x arm
to Updraft, wait for the jobs, print the paired report
([`GET /agent-jobs/benchmarks/{run_id}`](agent-jobs.md)).

```bash
nimbus bench init                          # write a commented starter bench.yaml
nimbus bench run --suite bench.yaml        # dispatch, wait, report (the run id is printed first)
nimbus bench run --suite bench.yaml --no-wait            # dispatch, print the run id, return
nimbus bench run --suite bench.yaml --run-id <run-id>    # resume: safe to repeat
nimbus bench run --suite bench.yaml --preflight          # what would run and cost; dispatch nothing
nimbus bench run --suite bench.yaml --yes                # dispatch despite the preflight's warnings
nimbus bench validate --suite bench.yaml [--case ID]     # check the hidden tests locally first
nimbus bench report <run-id> [--json]      # the paired report, any time later
nimbus bench runs                          # recent benchmark runs
nimbus bench production <run-id>           # its tier routes beside production outcomes
```

The file:

```yaml
updraft:
  url: https://updraft.example.com   # Updraft's URL; the key comes from NIMBUS_UPDRAFT_API_KEY
repository: owner/benchmark-repo
workflow: implement            # a published workflow id in the benchmark installation
actor: allenheltondev          # the GitHub login the jobs run as (Updraft's config must allow it)
config_version: 12             # optional; pins the tenant config version
arms:
  flash:    { agent: vibe-m5-flash }
  baseline: { agent: claude-opus }
cases:
  - id: add-retry-backoff
    issue: 14
    tags: [domain-payments, long-context]   # optional; the report prints a table per tag
    hidden_tests: { ref: refs/updraft/hidden/add-retry-backoff, paths: [tests/hidden/], command: "npm test -- tests/hidden" }
  - id: fix-pagination
    issue: 15
timeout_minutes: 180           # optional; how long `run` waits (default 180)
trials: 3                      # optional; run every case x arm this many times (1-10, default 1)
judge: { agent: gpt-judge }    # optional; one agent that reviews every arm's final head
```

The whole file is checked before anything is dispatched: unknown keys, missing fields, duplicate
case ids, and ids outside Updraft's pattern (`^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$`) are all
reported at once, exit 2. `hidden_tests` is optional and passed to Updraft as `hiddenTests`:
tests the agent never sees, run against its final head. It is checked by Updraft's own rules, so
no case is dispatched from a file Updraft would refuse part of: `ref` is a full ref outside
`refs/heads`, `refs/tags` and `refs/pull`; `paths` holds 1–50 relative paths (no `.`, `..`,
`.git`, leading `-` or wildcards, 256 characters each); `command` is one line of at most 1000
characters; `sha`, if given, is a full 40-character lowercase commit SHA.

For ranked comparisons, set `expectedTotal` in each `hidden_tests` mapping to
the known suite size (integer 1–10,000,000). Unpinned suites remain descriptive.
Changing or removing the count requires a new run ID and invalidates cached validation.
The pinned command must use a trusted launcher from the hidden ref that sends
its summary to file descriptor 3 (`>&3`) and closes it for submission code
(`3>&-`). Normal stdout and stderr are diagnostic only on the runner.

`trials: N` dispatches every case x arm N times, each as its own job (`benchmark.trial` 1…N in
the request; with `trials: 1` no trial is sent, so the request and the job ids are what they
always were). One run holds at most 16 arms, 500 cases and 8,000 jobs in all, so
cases × arms × trials past that is refused with the rest, before anything is dispatched. The
report then counts trials in each arm's rates and compares arms by each case's majority outcome
and by the mean per-case difference in pass rate (see [Trials](agent-jobs.md#trials)). The
number of trials is recorded with the run, and a resume that changes it is refused, exit 2.

`judge: { agent }` names one Updraft agent that reviews every arm's final head once, graded as
written: no revision follows. It is sent with every dispatch (`judge: {agent}`), and it is
what gives a benchmark job acceptance criteria at all. The agent must be enabled in Updraft's
config with an explicit model, and must not be any arm's agent (refused here, as Updraft would
refuse that arm). Pick a judge from a model family no arm is in: the report warns when it
isn't, when arms were judged by different models, and when some decided jobs carry no judge
review; with a judge, the arm table says who judged each arm and how many of its jobs
(see [The judge](agent-jobs.md#the-judge)). The judge is recorded with the run, and a resume
that changes, adds or drops it is refused, exit 2 (Updraft would answer `409` for each arm
already dispatched). A judge's verdict never changes an arm's outcome, and a job whose judge's
run failed loses only its acceptance: its hidden tests, cost and usage still count, and its
outcome is the arm's own verification. Run those again under a new run id to have them judged. If the run named a judge and no decided job
carries a review, `run` and `report` add a warning of their own: Updraft's dispatch may not
support `judge` yet.

A case's `tags` (up to 16, each in the id pattern) group cases in the report: domain, size,
whatever you want a rate for. They are recorded with the run on this machine and never sent to
Updraft. They don't change how a case is graded, so a resume may change them; the latest file
wins.

Updraft runs a case's hidden tests at one commit, and that commit is part of each arm's identity,
so every arm of a case must get the same one. Without `sha`, `run` resolves each `ref` once with
`git ls-remote https://github.com/<repository> <ref>` (your own git credentials: the benchmark
repository is usually private) before dispatching anything; a ref that resolves to nothing is
an error, exit 2, and nothing is dispatched. The SHA used for each case is recorded with the run
(below), and a `--run-id` resume reuses it rather than resolving again, so a ref that moved in
between does not split a case across commits. A resume whose file names a different `sha` or
`ref` for a case than the run recorded is refused, exit 2.

Every arm and trial of a case starts from one commit too, the case's **base**
(software-factory-cli #239). A case may name `base` (a branch, tag, full ref or commit SHA, on
any case); without it, the default branch. `run` resolves each base to its commit once with `git
ls-remote` before dispatching anything, and sends it with every arm and trial as `baseSha`. A
full SHA is used as written. The commit is recorded with the run, and a `--run-id` resume
reuses it, so a branch that moved in between cannot move the experiment. A resume whose file
names a different commit is refused, exit 2. A base that resolves to nothing is an error, exit
2, and nothing is dispatched.

Each job reports the commit it actually started from (`quality.startingSha`, with Updraft's verdict in `benchmarkBase.status`). The report
checks it against the case's base: a job that started elsewhere, or did not say, is excluded
(`base_mismatch`, `base_unverified`), and the run gets no quality ranking or tier
recommendation. A run from before bases were pinned is descriptive only. `report` adds a
`start:` line for each case that is not clean (see [The starting
commit](agent-jobs.md#the-starting-commit)). A validation counts only at the pinned base.

### The preflight

After the file is checked and its hidden tests and bases are pinned, and before anything is
dispatched or recorded, `run` prints its preflight on stderr (the same checks as the app's,
see [The preflight](agent-jobs.md#the-preflight)): the jobs to send, validation coverage, the
config version, each arm's agent availability, estimated cost with its interval and how many
stored jobs it rests on, and job time; then any blockers and warnings.

- Agent, judge and hidden-ref availability come from Updraft's catalog, read with the same
  key (or signature) as the dispatch at `{updraft.url}/api/benchmark/catalog`. If it cannot be
  read, that is a `catalog_unavailable` warning and those checks are skipped; if Updraft
  rejects the key (`401`) or it lacks `benchmark:read` (`403`), `run` stops there, exit 1,
  before anything is dispatched.
- Cost history comes from the signed-in stack (`GET /benchmark-cost-history`, or this
  machine's API with `--local`). Without stored jobs every arm's cost is unknown, a warning;
  a missing cost is never counted as zero.
- Validation is this machine's `bench validate` record. Every outcome but `error` is also kept
  by the exact base and hidden commit it ran on, so tests that already passed at a case's
  pinned base (`passes_on_base`) are an incompatible base: a blocker, as in the app.
- A `--run-id` resume counts as already dispatched only the cells the run's record says
  Updraft took. A cell it refused, could not be reached for, or never attempted (an
  interrupted run) is still to send, and in the estimate.

A blocker stops the run, exit 2, even with `--yes`. Warnings need a `y` at the terminal, or
`--yes`; without either (a script, CI) nothing is dispatched, exit 2. `--preflight` prints the
preflight and returns (exit 0, or 1 with a blocker; `--json` prints it on stdout) and
dispatches and records nothing.

### `nimbus bench validate`

A hidden test that passes before the fix, or fails on a correct solution, grades noise.
`nimbus bench validate --suite bench.yaml [--case ID] [--timeout-seconds N] [--json]` checks
that on this machine, with your own git credentials, before any paid run; nothing is dispatched.
A case with `hidden_tests` may name two more keys. `reference` is read only by `validate`; `base`
is also where `run` starts every arm (above):

```yaml
cases:
  - id: add-retry-backoff
    issue: 14
    base: main                                            # optional; default: the default branch
    reference: refs/updraft/reference/add-retry-backoff   # optional; a known-good solution
    hidden_tests: { ref: refs/updraft/hidden/add-retry-backoff, paths: [tests/hidden/], command: "npm test -- tests/hidden" }
```

`base` is what the agent starts from and `reference` holds a solution known to be correct; each
is a branch, tag, full ref or commit SHA. For every case with `hidden_tests` (or only `--case
ID`, repeatable), in a scratch repository that is removed afterwards, `validate` fetches `base`,
`reference` and the hidden ref from `https://github.com/<repository>`, checks out `base`, checks
out exactly the hidden `paths` from the hidden commit over it — as Updraft's runner does with a
job's final head — and runs `command` (`sh -c`, in the checkout, with your environment): it must
**fail**. Then the same on `reference`: it must **pass**. With `sha` in the file the hidden ref
must be at that commit; without it the ref's current commit is used.

With `expectedTotal`, local validation reads only the grader's descriptor 3.
A passing reference must exit zero and report exactly that many passed tests.
An empty, skipped or short passing report, or a nonzero exit with an all-passing
summary, is a grader error on either checkout. A nonzero build failure with
no summary still counts as a failure. Revalidate pinned cases cached before
report checking was introduced.

| status | meaning |
| --- | --- |
| `ok` | fails on `base`, passes on `reference` |
| `passes_on_base` | the hidden tests pass before the fix: they would pass anything |
| `fails_on_reference` | the hidden tests fail on the known-good solution |
| `no_reference` | fails on `base`, but the case names no `reference`: only half checked |
| `error` | a git step failed, the hidden ref is not at its pinned `sha`, or the command timed out or could not start (exit 125, 126, 127) |

Each run of a command has `--timeout-seconds` (default 600). A line per case goes to stderr, with
the tail of the command's output for a case that is not `ok`; stdout is a table, or with `--json`
one document: `{"type": "benchmark_validation", "suite", "repository", "ok", "cases": [{"case_id",
"status", "ok", "ref", "sha", "base", "base_sha", "reference", "reference_sha", "base_run",
"reference_run", "error"}]}`, where each run is `{"outcome": "passed" | "failed" | "error",
"exit_code", "timed_out", "duration_ms"}` or `null` when it did not happen. Exit 0 only if every
checked case is `ok`, otherwise 1 (2 for a bad file or an unknown `--case`).

An `ok` case is recorded in `$XDG_DATA_HOME/nimbus/benchmarks/.validated.json`, beside the run
records, for exactly what was checked: the repository, the hidden `ref`, commit, `paths` and
`command`, and the case's `base` and `reference` with the commits they named. `bench run` prints
one warning line naming the cases whose hidden tests have no such record at the SHA it pinned, and
dispatches anyway. A record counts only while `base` and `reference` still name those commits:
`run` looks each one up once (`git ls-remote`; a full SHA needs no lookup), and a ref that has
moved — the default branch taking the fix, say — or cannot be looked up leaves the case unvalidated.

`run` sends each `POST` to `{updraft.url}/api/benchmark/jobs` with this installation's Updraft
API key as `x-api-key` (software-factory-cli #241). The key needs the scopes `benchmark:read`
and `benchmark:dispatch`. It is read from `NIMBUS_UPDRAFT_API_KEY`, else from the file's
`updraft.api_key` (keep it out of a file you commit). The environment's key is sent only
when the file's `updraft.url` is the Updraft named by `NIMBUS_UPDRAFT_URL` (same scheme, host,
port and base path) -- a suite file can name any host, and a reusable key never goes to one
it was not configured for; there it wins over the file's key. Otherwise only the file's own
key is used, and `run` says the environment's was not sent. It is never printed. `updraft.url` is Updraft's base URL (`https://updraft.<domain>`); a file written
before API keys, naming the full `.../api/benchmark/jobs` route, still works. A cell refused
for the key is reported as such: `401 updraft_key_rejected` (missing, unknown or revoked key)
or `403 updraft_scope_missing` (the key lacks `benchmark:dispatch`).

With no key, `run` stops: `not connected to Updraft: no API key`. The key is the only way in
(#109): AWS credentials are not used, and `updraft.region` -- the old SigV4 fallback's -- is
now an unknown key.

Dispatch runs a few cells at a time and retries a throttled or failed request. Updraft makes it
idempotent — a repeat answers `duplicate` — so `--run-id` resumes a run without starting
anything twice. A cell Updraft refuses (`409 benchmark_identity_conflict`, `403`, any other
`4xx`) is reported and the rest go on; the command then exits 1.

Waiting polls the report on the signed-in stack (or with `--local`, this machine's API, in
process), naming every dispatched arm and case so unfinished ones show as pending, with a
progress line of done/pending per arm. When nothing dispatched is pending the report prints:
the table on stderr — success rate, hidden-test pass rate where hidden tests ran, acceptance,
rounds, cost per success, median time — and each pair of arms with McNemar's test (and, with
trials, the ties and the mean pass-rate difference with its interval), then the
report's warnings; stdout is the report as JSON (`--json`: one `"type": "benchmark_report"`
document). On timeout it exits 1, lists what is still pending, and prints the command that
resumes. `--stack` filters on Updraft's stack. Per-arm cost per success is shown only when every decided
job was costed (otherwise how many were, e.g. `- (1/10 costed)`); each pair also shows both arms'
cost per success over the cases both costed.

Under the arm table the report prints, where the stack's report has them:

- what ran each arm (model, model family, adapter, effort) and what its own step used: tool
  errors over tool calls, mean input/output/cached tokens, mean cost per job, p50 and p90 time;
- the same, rolled up by model family;
- success and hidden-test rate by input size (`<50k`, `50-200k`, `>200k` input tokens), for the
  sizes an arm has jobs in;
- success and hidden-test rate per tag and arm. This table is worked out here, from the
  report's case results and the run's recorded tags, and added to the JSON as `tags`:
  `{<tag>: {cases, arms: {<arm>: {success_rate, hidden_test_pass_rate}}}}`, each rate in the
  report's own `{rate, interval, successes, trials}` shape. A run read without its record has
  no tags;
- success, hidden-test rate and cost per success by **difficulty tier** and arm, then the arm
  each tier would route to. Updraft records on every job the tier its router gives the issue
  (`routine`, `standard`, `complex`, `high-risk`; label, classifier or triage), a benchmark
  job's too, so a case's tier is its jobs'. A case is put in a tier with a `tier:<name>` label
  on its issue, or left to the factory's classifier. A tier gets a routing `recommendation`
  only on the evidence a quality ranking needs: its jobs pass the report's grading checks
  (hidden tests on every job, pinned suites, case fingerprints, one judge, nothing excluded),
  nothing is pending and the run has no duplicate or unlabelled jobs; otherwise it is
  `descriptive_only`, with the `issues` that stopped it. Then the route is the tier's best
  arm, unless a cheaper arm is *noninferior*: over at least 20 paired cases, a conservative
  one-sided upper bound on how far its per-case pass rate is below the best's (exact binomial
  over the cases the best did better on with one trial a case, Hoeffding's with more;
  Bonferroni-adjusted over every ordered pair of arms, since the best is picked from the same
  data) is within 5 points. Even with no case worse, two arms at one trial a case need 72
  cases in the tier; repeated trials need far more. Arms are priced by their own step's
  cost, and only when every decided job of every candidate reported it. In the JSON as
  `tiers` (`{<tier>: {cases, arms, recommendation}}`), and each case carries its `tier`.

Before dispatching, `run` records the run's arms, cases, tags, trials, judge, stack, start time and hidden-test SHAs in
`$XDG_DATA_HOME/nimbus/benchmarks/<run-id>.json` (default `~/.local/share/nimbus/...`), beside
the history. `bench report` and a resumed `run` read it, so the report holds every arm and case
dispatched, pending until it finishes, and its window starts at the first dispatch. A run with no
record on this machine is still reported, from what has finished alone: it is marked
`"observation_only": true`, never `complete`, with a warning on stderr. `--since` sets its window.

### `nimbus bench calibrate` and `nimbus bench blind`

A benchmark's judge decides which patches are merge-ready and scores them on the rubric. Until
those calls are shown to agree with people reviewing the same patches, every quality ranking
and routing recommendation built on them is advisory (see [Calibrating the
judge](agent-jobs.md#calibrating-the-judge)). Measure it with a calibration dataset: 30–50
representative patches, including hidden-test passes with poor engineering, failures and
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
failed, has none, however the job's own readiness went: a failed run, failing hidden tests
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

`nimbus bench production RUN_ID [--since ISO] [--until ISO] [--stack S] [--repository OWNER/NAME]
[--kind implement|revision|review] [--json]` sets the run's difficulty-tier routes beside
production outcomes in the window (default: the last 30 days), from the signed-in stack or
`--local`. The table goes to stderr and the JSON to stdout. Each tier × model row shows
both populations' sample sizes, success rates with intervals, cost, median time and flags
(`sparse`, `config_drift`, `selection_bias`, ...). Each proposal shows its status and rollback
criteria. It is read-only: a proposal is for a person to approve and apply in Updraft's config.
See [Benchmark vs production](agent-jobs.md#benchmark-vs-production) for what each field means.

### `nimbus bench suite`

Immutable suite versions on the stack, and runs launched from them (see [Suite versions and
repeatable experiments](agent-jobs.md#suite-versions-and-repeatable-experiments)). Each
command goes to the signed-in stack, or this machine's API with `--local`. `REF` is
`SUITE_ID` (the latest revision) or `SUITE_ID@REVISION`.

```sh
nimbus bench suite snapshot pilot --suite-id core --difficulty retry=hard   # core@1
nimbus bench suite list
nimbus bench suite show core@1
nimbus bench suite clone core@1 --to core --tags docs=docs,api --drop flaky  # core@2
nimbus bench suite clone core --to core-copy                                 # same hash
nimbus bench suite export core@1 --out core-1.json
nimbus bench suite import core-1.json --suite-id core-import
nimbus bench suite launch core@2 --workflow build --judge judge \
  --arm flash=flash --arm baseline=sonnet --trials 3 --run-id release-12
nimbus bench suite dispatch release-12        # resume: send what was not dispatched
nimbus bench suite compare release-11 release-12
```

- `snapshot` saves a stored bench's pinned cases as a new version.
- `clone` copies a version under another id, or, with `--to` the same id, makes the suite's
  next revision.
- Saving cases identical to the latest revision changes nothing and says so.
- `import` refuses an export edited after it was made. Remove its `hash` to import the edit
  as a new revision.
- `launch` creates the run with its experiment manifest frozen, then dispatches every cell
  once. `launch` and `dispatch` first show the run's preflight, as `bench run` does (see
  [The preflight](#the-preflight)): a blocker stops them with exit 2, and warnings need a `y`
  at the terminal or `--yes`. Each batch then names the plan the preflight checked, and the
  warnings it confirmed. `--no-dispatch` leaves dispatching to a later `dispatch`. It exits 1 when Updraft
  refused a cell or some were left; run `dispatch` again to retry them.
- `launch` and `dispatch` refuse a run whose issues changed since their cases were captured.
  `--accept-issue-drift` runs it anyway, recorded as not comparable.
- `launch` and `dispatch` warn when they can't verify a case's task text (the catalog
  doesn't show the issue body, or doesn't list the issue). The run then stays descriptive
  only.
- `compare` exits 0 only when every run was launched from a suite version with the same suite
  hash and grading identity, and says why not otherwise.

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
