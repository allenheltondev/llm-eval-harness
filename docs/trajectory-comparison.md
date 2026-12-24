# Trajectory comparison

Compare two attempts at the same task: where they diverged, how each recovered
from errors, and what each cost. The engines live in
`server/nimbus/agentjobs/trajectory*.py` (#122-#126); this page covers how to use
them in the UI and how to verify them without any live service (#127).

## Supported evidence

| Attempt | Evidence level | What it records | Step-by-step comparison |
| --- | --- | --- | --- |
| Native run (History) | `detailed` | One entry per tool call, in order. | Yes |
| Updraft job | `step_summary` | Job steps with aggregate usage, one step credited with the outcome. No tool calls. | Step level only |
| Updraft job plus an attached trace | `step_summary` plus user-supplied events | Events from a file you attach in the browser. | Yes, labelled user-supplied |

Nothing is inferred. A field the source did not record is `null` and listed as
missing. Two attempts with different evidence levels can be compared on outcome
only, and the panel says so ("Evidence differs ...").

## Unknown versus zero

A metric is **unknown** when the evidence cannot support it, and **zero** when
the evidence shows none happened. They are never merged.

- A summary-only Updraft job has no tool calls, so `recovered_errors`,
  `tool_errors` and the other action metrics are unavailable (shown as
  "unavailable", with no delta).
- The same job with an attached trace that contains no errors reports a real `0`.
- A percent delta against a zero baseline is undefined, not infinite.
- Credited-step usage never fills a whole-job total.

## Workflow 1: native run against a native run or Updraft job

1. Open **History** and tick two runs ("Compare run ..."). The **Compare attempts**
   panel opens with both ids filled in. For Updraft jobs, choose source "Updraft
   job" and enter `stack#jobId`.
2. Press **Compare**. Each side shows its task, arm, starting revision, outcome,
   evidence level and steps. Flags name what the pair cannot support (different
   task, unknown starting revision, mixed evidence, unresolved outcome).
3. Read **Paired conclusion**: `detailed`, `outcome only`, or none.

## Workflow 2: benchmark case, arm and trial (summary-only Updraft jobs)

1. Open **Benchmarks**, pick a benchmark. The panel opens with the benchmark id.
2. Set the case id, arm and trial for each side and press **Compare**.
3. Updraft jobs show their steps and the credited step. Action-level metrics are
   unavailable until you attach a trace.

## Attach a trace, find the divergence, inspect recovery

1. Under **Attach trace (left)** or **(right)** choose a `.json` file. It stays in
   the browser, is validated, and is labelled **user-supplied**. **Replace** and
   **Remove** change or undo it; the stored job is never modified.
2. Use **Jump to first divergence** in the timeline lanes. Matched rows share a
   normalized type and target; unmatched rows stay visible on their own side.
3. Recovery is a failed action followed by a later success of the same type and
   target. It appears as `recovered_errors` in the metrics table.
4. **Filter** by action type, file or errors only; **Reset filter** restores the
   full view. Filtered counts are shown next to the totals.
5. **Swap sides** exchanges the lanes, deltas and supporting events.
6. **Copy link** carries only stored attempt ids. If an attachment was present the
   panel says it must be reattached. **Export JSON** and **Export HTML** are
   redacted: raw `input`, `output`, `args` and `raw` fields are dropped, secret
   keys and `token=`, `password=`, `Bearer ...` values are replaced, text is
   HTML-escaped, and the HTML loads no remote resource.

If a side is not yours (another owner, another tenant, or a smoke-test stack) the
server refuses the whole comparison without naming that attempt.

Invalid attachments are refused with a coded error and leave the current
attachment unchanged: not JSON, wrong `format` or `version`, no events, an event
without a type, a negative `duration_ms`, a bad timestamp, duplicate event ids,
an oversized file, or identifiers that do not match the selected attempt.

> Current UI limit: the filter, swap, export and lane controls render and are
> keyboard operable, but the panel does not yet feed them the aligned rows or
> metric rows. The engines behind them are verified end to end by
> `verify_trajectory_workflow` below.

## Sample trace creation

A trace is a JSON object:

```json
{
  "format": "nimbus.trajectory-trace",
  "version": 1,
  "attempt": { "job_id": "example-job", "case_id": "example-case" },
  "events": [
    { "id": "e1", "type": "read", "path": "src/example.py", "status": "success",
      "timestamp": "2026-01-01T00:00:00Z", "duration_ms": 12 },
    { "id": "e2", "type": "edit", "path": "src/example.py", "status": "failed" },
    { "id": "e3", "type": "edit", "path": "src/example.py", "status": "success" }
  ]
}
```

Get a valid starting point from the **Download example trace** link, or:

```sh
cd server
uv run python -c "import json; from nimbus.agentjobs.trajectory_trace import example_trace; print(json.dumps(example_trace(), indent=2))" > example-trace.json
```

Only `id`, `type`/`action`, `target`, `path`, `status`, `timestamp`, `duration_ms`
and `summary` are kept. Anything else (tool input, raw output) is discarded on
validation. Use synthetic content only; never put real secrets in a sample.

The scenario used by the tests is built by `synthetic_scenario()` in
`server/nimbus/agentjobs/trajectory_verification.py`. It has a native attempt
(5 events), an Updraft attempt (3 steps, summary only), a second trace (4 events),
the first divergence at row 1 and 2 recovered errors on the left. A sentinel
secret appears only in raw trace fields, and every output must omit it.

## Verify without live services

No AWS, Updraft, model or network access is needed.

```sh
# Server engines and the end-to-end check
cd server
uv run pytest tests/test_trajectory_verification.py tests/test_trajectory_alignment.py \
  tests/test_trajectory_export.py tests/test_trajectory_metrics.py tests/test_trajectory_trace.py

# Programmatic report (checks, counts, ok)
uv run python -c "import json; from nimbus.agentjobs.trajectory_verification import verify_trajectory_workflow as v; print(json.dumps(v(), indent=2))"

# Browser journeys (synthetic fixtures served with page.route)
cd ../app
npx playwright test e2e/trajectory-comparison.pw.ts
```

`verify_trajectory_workflow()` reports `ok`, one entry per check (`known_counts`,
`attach_trace`, `invalid_attachment`, `divergence`, `recovery`, `unknown_vs_zero`,
`filter`, `swap`, `export_redacted`, `access_denied`) and the actual counts. It is
`ok` only if every check passes, so changing an expected count fails it.
