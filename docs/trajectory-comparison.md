# Trajectory comparison

Compare two attempts at the same task: what each did, where they diverged, how they
recovered, and what the evidence can and cannot support. The rules behind the numbers
are in [agent-jobs.md](agent-jobs.md#comparing-two-attempts).

## The two UI workflows

The **Compare attempts** panel is in two places. Each side can be a native run, an Updraft
job (`stack#jobId`) or a benchmark attempt (benchmark, case, arm and trial), so either
workflow can compare any mix.

### Native runs, from History

1. Tick two runs in **History**. The panel opens with both ids filled in.
2. Choose **Compare**. Runs that recorded tool calls are *detailed* evidence: the timelines
   are aligned call by call, so you can **Jump to first divergence**, step through failures
   and retries, and open any row for its detail.
3. To compare a run with a job, change one side's **Source** to **Updraft job**.

### Updraft jobs, from Benchmarks

1. Open a benchmark in **Benchmarks**. The panel opens with its id on both sides.
2. Name a case, arm and trial for each side and choose **Compare**.
3. A job is *summary-only* until you attach a trace: its steps are shown, no action
   sequence is inferred from counts, and no divergence is claimed.
4. Attach a trace to either side or both (below). The timelines and metrics are redone
   from the trace's events.

### In both

- **Filter** by action type (comma-separated), exact file path or errors only, then
  **Apply filter**. Counts show filtered of total. A row stays while either side matches,
  and the other side reads "filtered out". Metrics always cover the whole timeline.
- **Swap sides** exchanges the selections and their attached traces, and compares again.
- **Export JSON** or **Export HTML** downloads the filtered events, all metric rows and the
  flags. Raw arguments and outputs are dropped, secret-looking values are redacted, and the
  HTML is standalone. Redaction matches patterns (keys, bearer tokens, `password=` and the
  like), so read an export before sharing it.
- Share links are not available in the app: it cannot yet open one.
- Keyboard: every control and timeline row is reachable with Tab and works with Enter or
  Space. On narrow screens the sides and lanes stack and the metric table scrolls sideways.

## Supported evidence

| Evidence | Where from | What it supports |
|---|---|---|
| `detailed` | a native run's recorded tool calls | alignment, divergence, recovery, action metrics |
| `step_summary` | an Updraft job's steps | outcome, usage and the steps themselves |
| `aggregate`, `identity_only` | usage totals, or nothing but the identity | outcome and whatever totals exist |
| user-supplied trace | a file you attach to either side | the same as `detailed`, labelled user-supplied |

A trace is held for the current comparison only: it is sent to your Nimbus server to be
checked, never stored, and never changes the run or job. Comparing a different pair drops it.
Attaching a trace does not change the pair's flags or paired conclusion, which describe the
stored attempts.

**Unknown is not zero.** `0` means the evidence covers the action and it did not happen.
`unavailable` means nothing recorded can say, and no delta is claimed against it. A summary-only
job has `unavailable` tool errors, not zero. `(partial)` marks a value computed from events
that did not all name a file.

**Access** is checked on both sides for the comparison, the analysis and the export. Another
user's run, another tenant's job and smoke-test jobs are refused without their details.

## Creating a sample trace

The app's **Download example trace** link gives a small valid file that attaches to any
attempt. For a pair of traces with a known divergence and recovery, from `server/`:

```bash
uv run python -m nimbus.agentjobs.trajectory_verification --write /tmp/traces
```

To write your own:

```json
{
  "format": "nimbus.trajectory-trace",
  "version": 1,
  "attempt": { "job_id": "example#synthetic-job" },
  "events": [
    { "id": "e1", "type": "read", "path": "src/calc.py", "status": "success" },
    { "id": "e2", "type": "test", "path": "tests/test_calc.py", "status": "failed" }
  ]
}
```

- `events` needs at least one event, each with a `type` (or `action`). Also kept: `id`,
  `target`, `path`, `status`, `timestamp` (ISO 8601), `duration_ms` and `summary`. Anything
  else is dropped.
- `attempt` is optional. Each of `job_id` (the attempt id the panel shows: a run id, or
  `stack#jobId`), `case_id`, `trial` and `revision` that you give must match the selected
  attempt, or the trace is refused.
- Limits: 1 MiB and 5,000 events. Timelines show the first 500 events of each side.

## Verifying it without live services

No model, AWS account or deployed stack is needed. The data is synthetic.

```bash
make install

# Every engine, on synthetic attempts with known counts; exits non-zero on failure.
cd server && uv run python -m nimbus.agentjobs.trajectory_verification

# The same checks, the server routes and the engines' own tests.
uv run pytest tests/test_trajectory_*.py

# The panel's unit tests.
cd ../app && npx vitest run src/components/__tests__/TrajectoryComparePanel

# The browser journeys. Playwright starts the server and app itself (ports 8000 and 3000).
npx playwright install chromium   # once
npx playwright test trajectory-comparison
```

The journeys run against `server/tests/e2e_app.py`: the real app with a fake model, an
in-memory agent-job table and the synthetic attempts.
