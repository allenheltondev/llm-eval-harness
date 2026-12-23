# Optimizer workflow (#121)

Part of #113; depends on #119 (curve) and #120 (export/reopen). Verifies the
full optimizer workflow — selection, constraints, curve, missed-case
inspection, download, reopen and refresh — against a deterministic fixture in
the browser (Playwright), the CLI, and the pure Python core. No live providers.

## The fixture

`server/nimbus/evals/optimize_workflow_fixture.py` is pure, deterministic and
JSON-able: no I/O, no network, no provider calls. `build_optimizer_fixture()`
returns fresh objects on every call.

| id | tags | cost_usd | runtime_s |
| --- | --- | ---: | ---: |
| `alpha` | `["core"]` | 1.0 | 10 |
| `beta` | `["core"]` | 1.0 | 10 |
| `flaky` | `[]` | 1.0 | 10 |
| `protected` | `["critical"]` | 1.0 | 10 |
| `holdout-unique` | `[]` | 1.0 | 10 |

- `split_at` = `"2026-12-05T00:00:00+00:00"` (compared lexicographically).
- `constraints` = `{"max_cases": 3, "pinned_ids": ["protected"], "required_tags": ["critical"]}`.
- Comparisons `train-1` (2026-12-01, candidate fails `alpha`+`beta`, carries the
  `flaky` repeats entry), `train-2` (2026-12-02, fails `flaky`), `train-3`
  (2026-12-03, no failures), `hold-1` (2026-12-10, fails `holdout-unique`).

The fixture has a redundant pair (`alpha`/`beta` both catch `train-1`), a flaky
case (`flaky`'s repeats disagree), a protected tag (`protected` is pinned and
carries `critical`), and a holdout-only regression (`holdout-unique` catches
`hold-1` and no training comparison).

## Disclosed expected totals

Recomputed from the fixture data by the definitions in the issue (never copied
from `expected`):

| field | value |
| --- | --- |
| `selected_ids` | `["alpha", "flaky", "protected"]` |
| `training_regressions` | 2 (`train-1`, `train-2`) |
| `heldout_regressions` | 1 (`hold-1`) |
| `heldout_detected` | 0 |
| `heldout_missed` | 1 |
| `full_suite_cases` | 5 |

Selection at `max_cases = 3` with pins `["protected"]`: pins first, then greedy
by marginal training-regression gain, ties by smallest case id; a best gain of
0 stops without padding. Held-out data never influences selection.

### Curve (one point per budget 0..5)

| max_cases | selected_ids | feasible | training | held-out detected | held-out missed |
| ---: | --- | --- | --- | ---: | ---: |
| 0 | `["protected"]` | no | 0/2 | 0 | 1 |
| 1 | `["protected"]` | yes | 0/2 | 0 | 1 |
| 2 | `["alpha", "protected"]` | yes | 1/2 | 0 | 1 |
| 3 | `["alpha", "flaky", "protected"]` | yes | 2/2 | 0 | 1 |
| 4 | `["alpha", "flaky", "protected"]` | yes | 2/2 | 0 | 1 |
| 5 | `["alpha", "flaky", "protected"]` | yes | 2/2 | 0 | 1 |

At budget 0 the pins exceed the budget, so the point is infeasible. Budgets 4
and 5 add nothing: every remaining case has zero marginal gain, so the
selection is not padded.

### Missed cases (at `max_cases = 3`)

```json
{
  "training_regression_ids": [],
  "heldout_regression_ids": ["hold-1"],
  "missed_case_ids": ["holdout-unique"]
}
```

### Infeasible and missing-data examples

```json
{ "max_cases": 0, "pinned_ids": ["protected"], "required_tags": ["critical"],
  "feasible": false, "reason": "pins_exceed_max_cases" }

{ "case_id": "alpha", "cost_usd": null, "reason": "unknown_cost" }
```

Unknown cost is `null`, never 0 and never treated as free.

## UI walkthrough

The **Evals** tab carries an **Optimize workflow (deterministic fixture)**
panel (`OptimizeWorkflowPanel.tsx`), fed by `GET /api/v1/evaluations/optimize-workflow`:

1. **Fixture checks** — seven PASS/FAIL rows (`totals_match_expected`,
   `redundant_pair_present`, `flaky_present`, `protected_tag_present`,
   `holdout_unique_present`, `constraints_feasible`, `no_live_providers`).
2. **Totals** — selected ids, training/held-out regression counts, held-out
   detected/missed, full-suite case count.
3. **Constraints** — `max_cases`, pinned ids, required tags; plus the
   infeasible example (pins exceed `max_cases`) and the missing-data example
   (unknown cost).
4. **Detection curve** — an accessible table (caption + scoped column headers)
   with one row per budget; a number input picks the budget and a summary line
   restates that point.
5. **Missed cases** — missed training/held-out regression ids and the
   unselected cases that catch them.
6. **Export / reopen / refresh** — *Download selection export* holds the export
   payload; *Reopen export* compares it against the current verification and
   reports stale/current with reason codes and the refreshed selection.

Loading, error and empty states are handled (`optimize-workflow-loading`,
`optimize-workflow-error`, `EmptyState`).

## CLI / core equivalents

The same numbers are available without the browser, straight from the pure
core:

```sh
cd server
uv run python -c "
import json
from nimbus.evals.optimize_workflow_fixture import (
    build_optimizer_fixture, verify_optimizer_workflow,
    export_optimizer_selection, reopen_optimizer_export,
)
print(json.dumps(verify_optimizer_workflow(), indent=2))
print(json.dumps(export_optimizer_selection(), indent=2))
print(json.dumps(reopen_optimizer_export(export_optimizer_selection()), indent=2))
"
```

Or through the API (server running, e.g. `make dev-server`):

```sh
curl -s http://localhost:8000/api/v1/evaluations/optimize-workflow | python -m json.tool
```

## Exact test commands

```sh
# Server: unit tests for the pure core (26 tests)
cd server && uv run pytest tests/test_optimize_workflow_fixture.py -v

# Server: lint
cd server && uv run ruff check nimbus/evals/optimize_workflow_fixture.py \
  nimbus/routers/runs.py tests/test_optimize_workflow_fixture.py

# Server: full suite (no AWS credentials needed)
cd server && uv run pytest

# App: typecheck + lint + unit tests
cd app && npm run typecheck && npm run lint && npm test

# App: E2E (boots server + app itself; fake model, no AWS)
cd app && npx playwright test e2e/optimize-workflow.pw.ts
# or the whole suite:
cd app && npx playwright test
```

## Files

| path | role |
| --- | --- |
| `server/nimbus/evals/optimize_workflow_fixture.py` | pure core: fixture, verify, export, reopen |
| `server/nimbus/routers/runs.py` | `GET /evaluations/optimize-workflow` route |
| `server/tests/test_optimize_workflow_fixture.py` | reference tests (disclosed constants) |
| `app/src/api/types.ts` | `OptimizeWorkflow*` types |
| `app/src/api/client.ts` | `api.evaluations.optimizeWorkflow()` |
| `app/src/features/evals/OptimizeWorkflowPanel.tsx` | the UI panel |
| `app/src/features/evals/EvalsPage.tsx` | wires the panel into the Evals tab |
| `app/e2e/optimize-workflow.pw.ts` | Playwright spec (`.pw.ts` per repo convention) |
| `docs/optimize-workflow.md` | this document |

## Note on the spec filename

The issue text asks for `app/e2e/optimize-workflow.spec.ts`. This repo names
Playwright specs `*.pw.ts` on purpose (`app/playwright.config.ts` sets
`testMatch: '**/*.pw.ts'`): Vitest's default `**/*.{test,spec}.*` glob would
otherwise sweep a `.spec.ts` file into `npm test` and fail it (no DOM, no
Playwright runtime). The spec therefore lives at
`app/e2e/optimize-workflow.pw.ts` and runs under `npx playwright test`.
