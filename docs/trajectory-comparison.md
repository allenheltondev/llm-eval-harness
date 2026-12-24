# Trajectory comparison

Compare two attempts at the same task: what each did, where they diverged, and
how they recovered from errors. The comparison reads only what the attempts
recorded and says so when something is missing.

## Supported evidence

| Attempt | Evidence level | What it holds |
| --- | --- | --- |
| Native run | `detailed` | One entry per tool call (`tool_transcript`), in the order the calls finished. |
| Updraft job | `step_summary` | One entry per job step (implement, review, verify), with the credited step marked. No tool calls. |
| User-supplied trace | `user-supplied` | A JSON file you attach to either side for one comparison. Labelled as user-supplied everywhere. |

An Updraft job does not record individual actions. Without an attached trace,
the action metrics for that side are unknown and the lanes show step summaries
only. Nothing infers an action sequence from counts. The attached trace never
changes the stored job.

## Unknown versus zero

A metric is **zero** when the evidence covers it and nothing happened, such as
a trace with no recovered errors (coverage `full`). It is **unknown** when the
side has no evidence for it, such as the recovered errors of a summary-only
Updraft job (coverage `unavailable`). Unknown shows as "unavailable", no delta
is computed, and it is never added into a total. A percent delta against a zero
baseline is shown as undefined.

## Workflow 1: native run against a native run or detailed trace

1. Open **History**, tick two runs under **Compare**, then press **Compare**.
2. Check the flags and the paired conclusion. Both sides `detailed` supports a
   detailed conclusion once task and outcome are verified.
3. Use **Timeline lanes** to jump to the first divergence, failures and retries.
4. Read **Metrics** for tool calls, errors, recovered errors and time to first edit.
5. Use **Filter, share and export** to filter by action type, file or errors,
   swap sides, copy a link, or export JSON or HTML.

## Workflow 2: summary-only Updraft job

1. Open **Benchmarks**, choose a benchmark, and compare two case/arm/trial
   selections, or pick a job by `stack#jobId`.
2. The Updraft side reads `step summary`. The flag "Evidence differs" explains
   that outcomes compare but step-by-step behaviour does not.
3. To compare actions, attach a trace under **Attach trace (left/right)**. The
   file is validated, raw fields are dropped, and the attachment is labelled
   user-supplied. **Remove** or **Replace** it at any time.
4. Links share only stored attempts. An attachment stays local, so whoever
   opens the link must attach it again.

## Sample trace creation

Download the example from **Download example trace**, or build one in Python:

```python
from nimbus.agentjobs.trajectory_trace import example_trace
import json
print(json.dumps(example_trace(), indent=2))
```

A trace is JSON: `format` `nimbus.trajectory-trace`, `version` 1, an optional
`attempt` (`job_id`, `stack`, `case_id`, `trial`, `revision`) that must match
the selected attempt, and a non-empty `events` list. Each event needs a `type`
(or `action`) and may have `id`, `target`, `path`, `status`, `timestamp`
(ISO-8601), `duration_ms` (0 or more) and `summary`. Other fields, including raw
`input`, `output` and `raw`, are dropped. Limits: 1 MiB and 5,000 events.
Malformed JSON, a wrong format or version, duplicate ids and an identity
mismatch are refused with a coded error and leave the earlier attachment alone.

`synthetic_scenario()` in `nimbus.agentjobs.trajectory_verification` builds a
larger pair with known counts and a sentinel secret, for tests.

## Verifying without live services

Nothing below needs AWS, Updraft or a model.

```sh
# Engines end to end on synthetic data (prints each check, exits 1 on failure)
cd server && uv run python -m nimbus.agentjobs.trajectory_verification

# Unit tests for the workflow and its engines
cd server && uv run pytest tests/test_trajectory_verification.py \
  tests/test_trajectory_trace.py tests/test_trajectory_alignment.py \
  tests/test_trajectory_metrics.py tests/test_trajectory_export.py

# Browser journeys (the API is mocked in the spec)
cd app && npx playwright test e2e/trajectory-comparison.pw.ts
```

The scenario has 5 left events, 4 right events, 3 Updraft steps, the first
divergence at row 1 and one recovered error on the left. The checks are
`known_counts`, `attach_trace`, `invalid_attachment`, `divergence`, `recovery`,
`unknown_vs_zero`, `filter`, `swap`, `export_redacted` and `access_denied`. The
sentinel secret sits only in raw fields and must not appear in any output.
Changing an expected count makes `ok` false.

The Playwright spec uses a mocked API and the app dev server, but
`app/playwright.config.ts` also starts the Nimbus server, so the full command
needs the server to import cleanly.
