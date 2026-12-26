# Trajectory comparison

**Compare attempts** puts two attempts at the same task side by side: what each
did, where they first diverged, how each recovered from errors, and what it
cost. The API and engines behind it are described in
[agent-jobs.md](agent-jobs.md#comparing-two-attempts).

## Supported evidence

| Evidence | Where it comes from | What it supports |
| --- | --- | --- |
| Detailed | A **native run**'s recorded tool calls (name, path, duration, whether it failed) | Aligned timelines, call and error counts, files read and changed, recovery. Calls carry no timestamps, so time to first edit is unavailable. |
| Step summary | An **Updraft job**'s steps and usage | Outcomes, tokens, cost and elapsed time where the job reported them. No action sequence or tool counts are inferred from it. |
| User-supplied | A trace file you attach to either side | Everything its events record. It is labelled user-supplied on screen and in exports, is not verified, and is never stored. |

Raw tool arguments, outputs and error text are not shown in the timelines or
written to exports.

## Unknown is not zero

A metric reads `unavailable` when nothing recorded it, and `0` only when it was
measured as zero. The coverage column says which (`unavailable`, `partial` or
`full`), and no delta is shown unless both sides have a number. A summary-only
job's `recovered_errors` is `unavailable`; a trace with no errors makes it `0`.

## Native runs (History)

1. Open **History** and tick two runs.
2. In **Compare attempts**, press **Compare**. Each side shows its task,
   revision, outcome and evidence level, and any reason no paired conclusion is
   supported.
3. Continue with [the shared steps](#inspecting-a-comparison).

## Updraft jobs (Benchmarks)

This needs a deployed stack: a local server has no agent-job table.

1. Open **Benchmarks** and the benchmark.
2. In **Compare attempts**, give each side its case id, arm and trial. Or set
   **Source** to **Updraft job** and give its id (`stack#jobId`), or to **Native
   run** to set a run beside a job.
3. Press **Compare**. Jobs record steps only, so the lanes show a step-level
   view and the action metrics read `unavailable` until you attach traces.

## Inspecting a comparison

- **Divergence:** **Jump to first divergence** moves to the first row the two
  sides do not share.
- **Recovery:** **Jump to next failure** and **Jump to next retry** step through
  failed events and the later attempts at the same action. `recovered_errors`
  counts failures that a later attempt of the same action got past.
- **Filter:** choose an action type, a file (exact path) or errors only, then
  **Apply filter**. The counts show filtered beside full totals. Metrics always
  cover the whole attempt. **Reset filter** restores every event.
- **Swap sides:** selections and attached traces swap together.
- **Export:** **Export JSON** or **Export HTML** downloads what is shown, with
  the current filter, redacted. The HTML opens offline.
- **Share links** are not available in the web app yet.
- **Access:** an attempt you may not see is refused without details of it.
- **Keyboard:** every control and timeline row is reachable with Tab; Enter or
  Space activates it, and a jump moves focus to its row. On a narrow screen the
  two sides stack.

## Attaching a trace

Under **Attach trace (left)** or **(right)** choose a `.json` file of at most
1 MiB and 5,000 events. The validated events are previewed. A refused file says
why and leaves the earlier attachment in place. **Remove trace** drops it, as
does starting a new comparison.

## Making a sample trace

```json
{
  "format": "nimbus.trajectory-trace",
  "version": 1,
  "attempt": {},
  "events": [
    {"id": "e1", "type": "read", "path": "src/calc.py", "status": "success"},
    {"id": "e2", "type": "test", "target": "tests/test_calc.py", "status": "failed"},
    {"id": "e3", "type": "edit", "path": "src/calc.py", "status": "success"},
    {"id": "e4", "type": "test", "target": "tests/test_calc.py", "status": "success"}
  ]
}
```

Each event needs a `type` (or `action`). `id`, `target`, `path`, `status`,
`timestamp` (ISO-8601), `duration_ms` and `summary` are optional; other fields
are dropped. The `attempt` block is optional. Whatever it names (`job_id`,
`stack`, `case_id`, `trial`, `revision`) must match the attempt the file is
attached to, where that attempt records it. `job_id` is the attempt id shown on
screen: a run id, or `stack#jobId` for a job.

**Download example trace** gives a fuller example. Its `attempt` values are
placeholders, so edit or remove that block before attaching it.

To print the two synthetic traces the checks below use:

```bash
cd server
uv run python -c "import json; from nimbus.agentjobs.trajectory_verification import synthetic_scenario; s = synthetic_scenario(); print(json.dumps([s['left_trace'], s['right_trace']], indent=2))"
```

They name the synthetic scenario's own attempts and contain a fake secret on
purpose, to show that it is dropped.

## Reproducing the verification

No model, AWS account or network service is used.

```bash
make install

# The engines over a synthetic scenario with known counts
cd server
uv run pytest tests/test_trajectory_*.py
uv run python -c "from nimbus.agentjobs.trajectory_verification import verify_trajectory_workflow as v; print(v())"

# The browser journeys (starts the seeded server and the app on :8000 and :3000)
cd ../app
npx playwright install chromium   # once, if no Chromium is installed
npx playwright test e2e/trajectory-comparison.pw.ts
```

The journeys run against `server/tests/e2e_server.py`: the ordinary app with two
synthetic native runs and an in-memory job table. To try the workflows by hand,
run it from `server/` with `NIMBUS_FAKE_MODEL=1 NIMBUS_DB_PATH=/tmp/nimbus-e2e.db
uv run python -m tests.e2e_server`, run `npm run dev` in `app/`, and open the
benchmark `trajectory-bench` or the two `synthetic.*` runs in History.
