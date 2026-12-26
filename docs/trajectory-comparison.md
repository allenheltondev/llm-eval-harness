# Trajectory comparison

Put two attempts at the same task side by side, see what each one's evidence supports, and
find where they diverged. It reads stored runs and jobs and changes none of them.

There are two workflows, because the two kinds of attempt record different things.

## Supported evidence

| Evidence | Where it comes from | What it supports |
|---|---|---|
| **Native, detailed** | A native run's tool transcript: one entry per recorded call. | Aligned actions, divergence, failures and retries, action metrics. |
| **Updraft, step summary** | An Updraft job's steps and telemetry. No transcript. | Outcomes, usage and the credited step. Action metrics are unknown, and no action sequence or divergence is inferred. |
| **User-supplied attachment** | A trace file you attach to either side. | Everything a detailed transcript does, labelled `user-supplied`, for this comparison only. |

A native run that recorded no tool calls has only aggregate or identity evidence.

## Workflow 1: two native transcripts

1. In **History**, tick two runs. **Compare attempts** opens with both filled in.
2. Press **Compare**. Each side shows its evidence level, outcome and recorded calls, and
   mismatched or unverifiable inputs are flagged.
3. In **Timeline lanes**, press **Jump to first divergence**. Calls are matched by tool name
   and file (or command).
4. To inspect recovery, press **Next failure** and **Next retry**, and read `recovered_errors`
   in **Metrics**.
5. In **Filter, share and export**:
   - Filter by action type (comma separated), exact file path or errors only, then **Apply
     filter**. The counts show filtered against total events; metrics always cover all of
     them. **Reset filter** clears it.
   - **Swap sides** compares again the other way round, keeping traces and filters.
   - **Export JSON** and **Export HTML** download what you see, filters included. Raw tool
     input and output are dropped, values that look like secrets are redacted, and the HTML
     loads nothing from the network. Redaction is pattern-based: read an export before you
     share it.
   - **Copy link** gives a link to the two stored attempts. Whoever opens it presses
     **Compare**, and their access is checked then. Attached traces are never in the link.

## Workflow 2: summary-only Updraft jobs

1. Open **Compare attempts** (two runs ticked in History, or a benchmark's page). Set each
   side's **Source** to **Updraft job** (`{stack}#{jobId}`) or **Benchmark case / arm /
   trial**. This needs a server with the agent-job table (see [Agent jobs](agent-jobs.md)).
2. Press **Compare**. Each side says `step summary`. The lanes list steps, **Jump to first
   divergence** is off, and tool calls, errors, files and recovery read `unavailable`.
3. To see actions, attach a detailed trace to one or both sides. Its metrics and lanes then
   come from the trace; a side without one stays `unavailable`.

Filtering, swapping, exporting and linking work as above.

### Unknown is not zero

`0` means the evidence covers the thing and there was none. `unavailable` means nothing
recorded it. A summary-only job's `tool_errors` is `unavailable`; attach a trace with no
failed events and it becomes `0`. No delta is shown when either side is unavailable.
`(partial)` marks a value that only some events could support, such as a file count when
some reads named no file.

## Sample traces

A trace is JSON, at most 1 MiB and 5,000 events:

```json
{
  "format": "nimbus.trajectory-trace",
  "version": 1,
  "attempt": { "job_id": "prod#job-1" },
  "events": [
    { "id": "e1", "type": "read", "path": "src/example.py", "status": "success" },
    { "id": "e2", "type": "test", "target": "tests/test_example.py", "status": "failed" },
    { "id": "e3", "type": "edit", "path": "src/example.py", "status": "success" },
    { "id": "e4", "type": "test", "target": "tests/test_example.py", "status": "success" }
  ]
}
```

- Each event needs `type` (or `action`). `id`, `target`, `path`, `status`, `timestamp`
  (ISO-8601), `duration_ms` and `summary` are optional. Anything else is dropped.
- `attempt` is optional. `job_id` is the attempt id the panel shows: the run id of a native
  run, `{stack}#{jobId}` for a job. `case_id`, `trial` and `revision` are checked against the
  attempt too. A value that disagrees refuses the file; one the attempt cannot confirm is
  accepted with a warning.
- A refused file leaves the previous attachment in place.

**Download example trace** in the panel gives a template. Its `attempt` block holds
placeholders, so set it to your attempt or delete it before attaching. To write the two
synthetic traces the tests use (run from `server/`):

```sh
uv run python -c "
import json
from nimbus.agentjobs.trajectory_verification import synthetic_scenario
scenario = synthetic_scenario()
for side in ('left', 'right'):
    trace = scenario[side + '_trace']
    del trace['attempt']  # names the synthetic attempts, not yours
    with open('/tmp/' + side + '-trace.json', 'w') as out:
        json.dump(trace, out, indent=2)
"
```

These carry a fake secret in their raw fields, to show that it never reaches the lanes or an
export.

## Verify it

None of these needs a model provider, AWS credentials or an Updraft installation.

```sh
# The engines, check by check (exit 1 if any fails)
cd server && uv run python -m nimbus.agentjobs.trajectory_verification

# Server tests
cd server && uv run pytest tests/test_trajectory_*.py

# UI component tests
cd app && npx vitest run Trajectory HistoryPage

# Browser journeys (once: npx playwright install chromium)
cd app && npx playwright test trajectory-comparison
```

The journeys start the fake-model server and app themselves, and need ports 8000 and 3000
free. Native runs with transcripts are written to the run's throwaway database, so their
comparison is the server's own. That stack has no agent-job table and no signed-in users, so
the journeys stand in for two responses of the compare route: the pair of Updraft jobs and
the `403` refusal. The server tests cover the real reads and the real refusal.
