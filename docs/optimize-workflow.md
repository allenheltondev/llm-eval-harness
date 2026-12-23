# Optimizer workflow fixture

`server/nimbus/evals/optimize_workflow_fixture.py` holds a deterministic,
provider-free fixture and pure helpers that verify the suite-optimizer workflow
(selection, constraints, curve, missed cases, export, reopen/refresh). Part of #113.

## The fixture

Five cases (`alpha`, `beta`, `flaky`, `protected` tagged `critical`,
`holdout-unique`) and four comparisons split at `2026-12-05T00:00:00+00:00`.
`train-1` fails `alpha` and `beta` (redundant) and carries a flaky repeat for
`flaky`; `train-2` fails `flaky`; `hold-1` fails only `holdout-unique`.
Constraints: `max_cases=3`, pinned `protected`, required tag `critical`.

Expected totals: selection `alpha, flaky, protected`; 2 training regressions,
1 held-out regression, 0 detected, 1 missed (`hold-1`, caught only by
`holdout-unique`); full suite 5 cases.

## UI walkthrough (Evals tab → Optimize)

1. Pick a suite and preview its history; the selection panel shows the chosen cases.
2. Set constraints (max cases, pinned ids, required tags). A budget below the
   number of pins is shown as infeasible (`pins_exceed_max_cases`).
3. Read the curve (chart plus accessible table) of training and held-out detection per budget.
4. Inspect missed cases: the held-out regression `hold-1` and `holdout-unique`.
5. Download the selection, reopen it later; stale exports list why
   (`missing_cases`, `lost_required_tags`, `selection_changed`) and the refreshed selection.
6. Cases with unknown cost show "unknown", never 0.

## CLI / Python equivalents

```sh
cd server
uv run python -c "import json; from nimbus.evals.optimize_workflow_fixture import *; print(json.dumps(verify_optimizer_workflow(), indent=2))"
uv run python -c "import json; from nimbus.evals.optimize_workflow_fixture import *; e=export_optimizer_selection(); print(json.dumps(reopen_optimizer_export(e), indent=2))"
```

Suite-level exports use the existing optimize export helpers (`cli_optimize_export`, `cli_optimize_recheck`).

## Test commands

```sh
cd server && uv run pytest tests/test_evals_optimize_workflow_fixture.py -q
cd app && npx vitest run src/features/evals/__tests__/OptimizePanel.test.tsx
```

A browser (Playwright) spec for this workflow is not yet included; see the PR notes.
