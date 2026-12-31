# Trajectory comparison

Compare two attempts at the same task: what each did, where they diverged,
how they recovered from errors, and what each cost. Part of #114; verified
end to end by #127.

## Supported evidence

| Evidence | Source | What you can compare |
| --- | --- | --- |
| Native, `detailed` | A native run's recorded tool transcript | Every call, in order, with errors and durations |
| Updraft, `step_summary` | An Updraft job's steps | Step kinds, models, outcomes, the credited step. Action sequences are never inferred from counts |
| User-supplied attachment | A `nimbus.trajectory-trace` JSON file you attach in the browser | Detailed actions for one side, for the current comparison only |

Attachments are labelled `user-supplied`, validated against the selected
attempt's identifiers, reduced to allowlisted display fields (raw arguments,
outputs and secrets are dropped, never executed) and never stored. Local
attachments never enter a share link; the recipient has to reattach them.

Unknown is not zero. A metric the evidence cannot support (for example
`recovered_errors` for a summary-only Updraft job) is `unavailable`, has no
delta, and is shown as such. A trace with no recovered errors reports a real
`0` with `full` coverage.

## UI workflows

Open the comparison panel from **History** (tick two runs) or from a
benchmark in **Benchmarks**.

### Native transcript against an Updraft job

1. Tick two runs in History. The **Compare attempts** panel opens.
2. Change a side's source to **Updraft job** (or **Benchmark case / arm /
   trial**) and enter the job id (`stack#jobId`).
3. Select **Compare**. Flags state what the pairing cannot claim, such as
   mixed evidence levels. Each side lists its evidence level, steps and
   fields that were not recorded.

### Attach a detailed trace to a summary-only side

1. After comparing, use **Attach trace** on a side and choose a `.json`
   trace (or download the example).
2. An invalid file (wrong type, malformed JSON, mismatched attempt) is
   refused with a reason and the previous state is kept. **Remove** or
   **Replace** changes the attachment.
3. With traces on both sides, use the timeline lanes to jump to the first
   divergence, failures and retries, then filter by action type, file or
   errors only, **Swap sides**, and export JSON or standalone HTML. Exports
   are redacted and use no remote resources.

The panel currently renders the attach, filter, swap, export and lane
controls; the engines behind them are exercised by the verification below.

## Sample trace creation

`server/nimbus/agentjobs/trajectory_verification.py` builds a fully synthetic
scenario:

```python
from nimbus.agentjobs.trajectory_verification import synthetic_scenario
scenario = synthetic_scenario()
scenario["left_trace"]  # a valid nimbus.trajectory-trace payload
```

A trace is JSON: `format: "nimbus.trajectory-trace"`, `version: 1`, an
`attempt` with any of `job_id`, `stack`, `case_id`, `trial`, `revision`, and
a non-empty `events` list. Each event has a `type` (or `action`) and may have
`id`, `target`, `path`, `status`, `timestamp`, `duration_ms`, `summary`.

## Reproducible commands

No live services (no AWS, no Updraft) are needed.

```sh
# Engines: synthetic workflow with known counts and a sentinel secret
cd server
uv run python -c "from nimbus.agentjobs.trajectory_verification import verify_trajectory_workflow as v; import json; print(json.dumps(v(), indent=2))"
uv run pytest tests/test_trajectory_verification.py tests/test_trajectory_export.py \
  tests/test_trajectory_trace.py tests/test_trajectory_alignment.py \
  tests/test_trajectory_metrics.py tests/test_trajectory_compare.py

# Browser journeys (fake model server, mocked comparison endpoint)
cd app
npx playwright test e2e/trajectory-comparison.pw.ts
```

`verify_trajectory_workflow()` returns `{ok, checks, counts}`; `ok` is true
only if every check passes, so tampered expected counts fail it. The sentinel
secret never appears in its output.
