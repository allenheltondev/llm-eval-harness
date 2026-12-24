# Trajectory comparison: verifying the workflow end to end

Part of #114, implemented by #122-#126 and verified here (#127). Two attempts —
a native Nimbus run and an Updraft job, or any two attempts the panel can name —
are normalized, aligned, measured, filtered, swapped and exported by pure
engine functions, so the whole workflow can be verified with **no live
services**: no server, no database, no model provider, no Updraft.

Three things make the verification reproducible:

- `server/nimbus/agentjobs/trajectory_verification.py` — the synthetic scenario
  and the check runner (below).
- `server/tests/test_trajectory_verification.py` — pytest coverage of the same.
- `app/e2e/trajectory-comparison.pw.ts` — Playwright journeys over the UI.

## The two UI workflows

**From History.** Tick the compare checkbox on two runs in the History tab; the
"Compare attempts" panel opens with both side pickers prefilled with those run
ids. Press Compare (mouse or keyboard: tab to the button, Enter) and the result
renders below.

**From the panel's side pickers.** Each side independently picks a source —
*Native run*, *Updraft job*, or *Benchmark case / arm / trial* — and an
identifier, so a native run can be compared against an Updraft job directly.
Below the pickers: the attempt cards, the metric comparison table, the timeline
lanes, the attach-trace sections and the filter/share/export controls.

## Supported evidence

| Evidence | Where it comes from | What it supports |
|---|---|---|
| `detailed` | a native run with a recorded tool transcript | action-level alignment, divergence, per-action metrics |
| `aggregate` | a native run with usage only (no transcript) | outcome and usage comparison only |
| `step_summary` | an Updraft job's steps (no transcript) | step-level view; action sequences are never inferred from counts |
| user-supplied | a JSON trace attached in the browser | labelled `user-supplied`; validating against the attempt's identifiers; never stored, never in share links |

Mixed evidence levels are flagged (`mixed_evidence_levels`) and no paired
conclusion is offered for step-by-step behaviour; outcomes can still be
compared. A missing starting revision is flagged
(`unverifiable_starting_revision`) for the same reason.

**Unknown is not zero.** Every metric row carries per-side coverage. A value the
evidence cannot support reads `null` with coverage `unavailable` — a
summary-only side has *unknown* tool calls, not zero. A real zero (coverage
`full`) is reported as `0`. The UI renders the former as "unavailable".

## Creating a sample trace

A user-supplied trace is a JSON file:

```json
{
  "format": "nimbus.trajectory-trace",
  "version": 1,
  "attempt": {"job_id": "example-job", "case_id": "example-case"},
  "events": [
    {"id": "e1", "type": "read", "path": "src/a.py", "status": "success",
     "timestamp": "2026-01-01T00:00:00Z", "duration_ms": 12,
     "summary": "Read the module"}
  ]
}
```

- `format` must be `"nimbus.trajectory-trace"`, `version` must be `1`.
- `attempt` carries the identifiers the selected attempt actually has
  (`job_id`, `stack`, `case_id`, `trial`, `revision`); mismatches are refused
  with `identity_mismatch`, so a trace cannot be attached to the wrong attempt.
- Events keep only the allowlisted display fields: `id`, `type`, `action`,
  `target`, `path`, `status`, `timestamp`, `duration_ms`, `summary`. Raw
  `output`/`arguments` and anything else are dropped, and secret-shaped strings
  inside allowlisted fields are redacted. Nothing is executed.
- Limits: 1 MiB, 5000 events. Invalid files are refused with a reason and leave
  the previous attachment unchanged.
- `nimbus.agentjobs.trajectory_trace.example_trace()` returns a downloadable,
  synthetic, valid example with no real identifiers.

## Sentinel and redaction

The verification plants a sentinel secret (`s3nt1nel-...`) in the raw trace
payloads, **only** in fields the engines must omit or redact: non-allowlisted
event fields (`output`, `arguments`) and a `token=...` string inside an
allowlisted `summary`. The sentinel matches no secret pattern itself, so its
absence from an engine output proves the *field* was dropped or the *value*
redacted — not that the value happened to look secret. `verify_trajectory_workflow`
scans its entire result for the sentinel as a final check, and the Playwright
journeys assert it is never rendered in the page.

## Reproducible commands (no live services)

```sh
# The check runner: builds the synthetic scenario, runs the #123-#126 engines,
# prints {ok, checks, counts} as JSON; exit 0 only when every check passes.
cd server && uv run python -m nimbus.agentjobs.trajectory_verification

# pytest coverage of the same module.
cd server && uv run pytest tests/test_trajectory_verification.py

# The Playwright journeys (boots the fake-model server and the app itself).
cd app && npx playwright test e2e/trajectory-comparison.pw.ts
```

If unrelated in-progress router work breaks `nimbus.main`'s import, the pytest
file also runs standalone with `uv run pytest --noconftest
tests/test_trajectory_verification.py`.

### The synthetic scenario and its known counts

`synthetic_scenario()` returns a fixed input: a native run with a detailed tool
transcript (`native_attempt`, evidence `detailed`), an Updraft job with three
steps and no transcript (`updraft_attempt`, evidence `step_summary`), one raw
trace payload per side (`left_trace` with 5 events including a failed test
retried to success, `right_trace` with 4 events), the raw records
(`native_run`, `updraft_job`) and the `expected` known counts:

| Count | Value | Meaning |
|---|---|---|
| `left_events` | 5 | events surviving validation on the left trace |
| `right_events` | 4 | events surviving validation on the right trace |
| `right_steps` | 3 | steps on the summary-only Updraft side |
| `first_divergence_index` | 3 | first aligned row where the timelines differ (the left-only retry) |
| `recovered_errors` | 1 | failed test retried to success on the left |

The counts are literals, not derived at runtime, so a changed engine — or a
tampered `expected` — fails verification instead of agreeing with itself.

### The checks

`verify_trajectory_workflow(scenario=None)` runs the engines over the scenario
and returns `{ok, checks, counts}`. `ok` is the all-checks conjunction. Check
ids:

`known_counts`, `attach_trace`, `invalid_attachment`, `divergence`, `recovery`,
`unknown_vs_zero`, `filter`, `swap`, `export_redacted`, `access_denied`, plus
`sentinel_absent` (the result-wide sentinel scan). Extra checks are allowed.
The `unknown_vs_zero` detail distinguishes a real zero (value `0`, coverage
`full`) from unknown (`null`, coverage `unavailable`).

### The Playwright journeys

`app/e2e/trajectory-comparison.pw.ts` (repo convention `*.pw.ts`) covers five
journeys, all synthetic:

1. **Two native runs from History** — real fake-model server; keyboard Enter on
   Compare; both sides render; different prompts flag "not of the same task".
2. **Native detailed vs summary-only Updraft** — the compare endpoint is
   stubbed (`page.route`) with the engine's own output for the synthetic
   scenario, because the E2E server has no agent-job store (no live Updraft);
   mixed evidence and missing starting revision are flagged; no paired
   conclusion.
3. **Attach a synthetic trace** — an invalid `.txt` file is refused; a valid
   trace is previewed, labelled user-supplied, removable; the sentinel is never
   rendered.
4. **Filter, swap, export, copy link** — the controls are operable; copy link
   says local attachments need reattachment.
5. **Timeline lanes** — divergence jump control, keyboard toggle (Space) for
   independent scrolling, "unavailable" (not zero) in the metrics table, and
   the narrow layout: below the md breakpoint the side pickers stack (asserted
   by bounding boxes at 480px).

Divergence and recovery *substance* (counts, jump targets, recovered errors) is
verified in the Python module, because the prepared UI renders the lanes
without aligned rows; the journeys assert the controls behave honestly (a
divergence jump with nothing to jump to is disabled, not misleading).
