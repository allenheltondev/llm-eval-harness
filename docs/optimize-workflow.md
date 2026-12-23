# Optimizer workflow verification

The optimize workflow picks a smaller "smoke" suite from a larger one: which
cases to keep so the suite still catches the regressions that matter, within a
budget. Issue #121 verifies that whole workflow end to end against one
**deterministic fixture** — redundant cases, a flaky case, a protected
(pinned) tag and a regression unique to the holdout — with **no live
providers**. The same fixture drives the pure Python core, the HTTP API, the
web UI and the Playwright spec, so every surface asserts the same disclosed
constants.

This page is the UI walkthrough, the CLI/API equivalents and the exact test
commands. It is part of the suite-optimization epic (#113), after the
comparison shape (#116), budgeted selection (#117), chronological backtest
(#118), savings curve (#119) and export/recheck (#120).

## The fixture

Built in process by `server/nimbus/evals/optimize_workflow_fixture.py`
(`build_optimizer_fixture()`); pure, deterministic, JSON-able, no I/O.

- **Cases** (in order): `alpha` (`core`), `beta` (`core`), `flaky` (no tags),
  `protected` (`critical`), `holdout-unique` (no tags). Each costs `1.0` USD
  and runs `10` s.
- **Comparisons** (in order): `train-1` (`2026-12-01`, candidate fails `alpha`
  and `beta`), `train-2` (`2026-12-02`, fails `flaky`), `train-3` (`2026-12-03`,
  no failures), `hold-1` (`2026-12-10`, fails `holdout-unique`). In each, the
  reference maps every case to `passed`. Only `train-1` carries `repeats`
  (`flaky`: reference `["passed","passed"]`, candidate `["passed","failed"]`).
- **`split_at`** = `2026-12-05T00:00:00+00:00`. Comparisons with `ts <
  split_at` are training; `ts >= split_at` are held-out.
- **`constraints`** = `{"max_cases": 3, "pinned_ids": ["protected"],
  "required_tags": ["critical"]}`.

A case *catches* a comparison when its reference is `passed` and its candidate
is `failed`. A *regression comparison* is one caught by at least one case;
counts count comparisons, not case failures. Selection starts from the
de-duplicated pins and greedily adds the unselected case with the highest gain
in **training** regressions no selected case catches (ties by smallest case
id), stopping when the best gain is `0` — the budget is never padded, and
held-out data never influences the selection.

### Disclosed expected totals

| Field | Value |
|---|---|
| `selected_ids` | `["alpha", "flaky", "protected"]` |
| `training_regressions` | `2` (`train-1`, `train-2`) |
| `heldout_regressions` | `1` (`hold-1`) |
| `heldout_detected` | `0` |
| `heldout_missed` | `1` |
| `full_suite_cases` | `5` |

All seven checks are `True`: `totals_match_expected`, `redundant_pair_present`
(`train-1` is caught by both `alpha` and `beta`), `flaky_present`,
`protected_tag_present`, `holdout_unique_present`, `constraints_feasible`,
`no_live_providers`.

### Disclosed curve

| max_cases | selected_ids | feasible | training detected | held-out detected | held-out missed |
|---:|---|---|---|---:|---:|
| 0 | `["protected"]` | no | 0 / 2 | 0 | 1 |
| 1 | `["protected"]` | yes | 0 / 2 | 0 | 1 |
| 2 | `["alpha", "protected"]` | yes | 1 / 2 | 0 | 1 |
| 3 | `["alpha", "flaky", "protected"]` | yes | 2 / 2 | 0 | 1 |
| 4 | `["alpha", "flaky", "protected"]` | yes | 2 / 2 | 0 | 1 |
| 5 | `["alpha", "flaky", "protected"]` | yes | 2 / 2 | 0 | 1 |

Budgets 4 and 5 select the same three cases as budget 3: `beta` and
`holdout-unique` add no new training detection, so the selection is not padded.

### Missed cases, infeasible and missing-data examples

- **Missed**: training `[]`, held-out `["hold-1"]`, and the unselected case
  that catches a missed regression is `["holdout-unique"]`.
- **Infeasible example**: `{"max_cases": 0, "pinned_ids": ["protected"],
  "required_tags": ["critical"], "feasible": false, "reason":
  "pins_exceed_max_cases"}` — one pin cannot fit a budget of zero.
- **Missing-data example**: `{"case_id": "alpha", "cost_usd": null, "reason":
  "unknown_cost"}` — an unknown cost is `None`, never `0` and never treated as
  free.

## UI walkthrough

The panel is **Optimize → "Optimizer workflow verification"** on the **Evals**
tab (`OptimizeWorkflowPanel`). It loads on a button click, so merely opening
the page never calls the endpoint.

1. Open the app (`http://localhost:3000`) and go to the **Evals** tab.
2. Click **Run workflow verification**
   (`data-testid="optimize-workflow-load"`). A loading line appears, then the
   result.
3. **Selection and totals** — confirm the selected cases read `alpha, flaky,
   protected`, training regressions `2`, held-out regressions `1`, held-out
   detected/missed `0 / 1`, full suite cases `5`.
4. **Checks** — all seven read *Pass*.
5. **Constraints** — budget `3`, pinned `protected`, required tags `critical`,
   split at `2026-12-05T00:00:00+00:00`; the **infeasible example**
   (`pins_exceed_max_cases`) and the **missing-data** note (`unknown_cost` for
   `alpha`) are shown.
6. **Savings curve** — an accessible table (caption + column headers) with one
   row per budget `0`–`5`; check the selections and the `2 / 2` training
   detection at budget `3`.
7. **Missed cases** — missed held-out regression `hold-1`, caught by the
   unselected `holdout-unique`.
8. **Download export** (`optimize-workflow-download`) — saves
   `optimize-workflow-export.json` (kind `nimbus-optimizer-workflow-export`,
   version `1`).
9. **Reopen an export** — the box is prefilled with the current export. Click
   **Reopen export** (`optimize-workflow-reopen-btn`): a fresh export reports
   *Not stale*. Edit the JSON (e.g. add a `ghost` case or drop `protected`) and
   reopen to see *Stale* with the reason codes (`missing_cases`,
   `lost_required_tags`, `selection_changed`) and the refreshed selection.

Keyboard: every control is a native button, link or form field, so the whole
walkthrough is reachable by <kbd>Tab</kbd> / <kbd>Enter</kbd>. Loading, empty
("No verification run yet"), error and responsive (single-column on small
screens, scrollable curve table) states are all rendered.

## CLI / API equivalents

There is no separate CLI subcommand; the same core is reachable in three ways.

**Python (the pure core):**

```bash
cd server
uv run python -c "
from nimbus.evals.optimize_workflow_fixture import (
    build_optimizer_fixture, verify_optimizer_workflow,
    export_optimizer_selection, reopen_optimizer_export)
import json
print(json.dumps(verify_optimizer_workflow()['totals'], indent=2))
print(json.dumps(reopen_optimizer_export(export_optimizer_selection()), indent=2))
"
```

**HTTP API** (what the UI calls; both deterministic, localhost only):

```bash
# Full verification: totals, checks, curve, missed, export, examples.
curl -s http://localhost:8000/api/v1/evaluations/optimize-workflow

# Reopen a downloaded export (body = the export JSON).
curl -s -X POST http://localhost:8000/api/v1/evaluations/optimize-workflow/reopen \
  -H 'Content-Type: application/json' \
  --data @optimize-workflow-export.json
# A malformed export answers 400 with code "malformed_optimize_export".
```

## Exact test commands

```bash
# Pure-core + route tests (server).
cd server && uv run pytest tests/test_optimize_workflow_fixture.py -q

# Lint and format (server).
cd server && uv run ruff check . && uv run ruff format --check \
  nimbus/evals/optimize_workflow_fixture.py tests/test_optimize_workflow_fixture.py

# Unit tests for the panel and the whole app (app).
cd app && npx vitest run src/features/evals/__tests__/OptimizeWorkflowPanel.test.tsx
cd app && npm test

# Type check and lint (app).
cd app && npm run typecheck && npm run lint

# Browser walkthrough (Playwright; boots the fake-model server + app itself).
cd app && npx playwright test e2e/optimize-workflow.spec.ts
```

The Playwright spec (`app/e2e/optimize-workflow.spec.ts`) exercises selection,
constraints (including the infeasible example), the curve, missed-case
inspection, download, reopen and refresh against the local stack only, and
asserts the disclosed totals and case ids above. Spec files live under
`app/e2e/`; Playwright's `testMatch` covers both the long-standing `*.pw.ts`
and the `*.spec.ts` names, and `vitest.config.ts` excludes `e2e/**` so the two
runners never sweep each other's files.
