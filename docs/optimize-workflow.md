# Optimizer workflow verification

Deterministic, offline verification of the suite-optimizer workflow (#121,
part of #113). No live providers are called.

## Fixture

`server/nimbus/evals/optimize_workflow_fixture.py` builds five cases (`alpha`,
`beta` redundant; `flaky`; `protected` tagged `critical` and pinned;
`holdout-unique`) and four comparisons (`train-1..3`, `hold-1`, split at
`2026-12-05T00:00:00+00:00`). With `max_cases = 3` the selection is
`alpha, flaky, protected`: 2 training regressions, 1 held-out regression,
0 detected, 1 missed (`holdout-unique`), 5 cases in the full suite.

## UI walkthrough

1. Open the app, go to **Evals**, find **Optimizer workflow**.
2. **Load workflow fixture**. The empty state is replaced by the workflow.
3. Selection and totals show `alpha, flaky, protected` and the totals above.
4. Change **Max cases**. At `0` the infeasible alert appears (the pinned case
   exceeds the budget); the selection is still the pins.
5. The curve table lists budgets 0 to 5 with selected ids, feasibility,
   training detection and held-out detection.
6. **Missed cases** lists `holdout-unique` and the missed held-out comparison
   `hold-1`.
7. **Download selection** saves `optimizer-selection.json`.
8. **Reopen export** loads a file. Unchanged data reports "Up to date". After
   **Remove protected case**, reopening reports "Stale" with
   `missing_cases, lost_required_tags`. Invalid files show an error.

Unknown cost is shown as unknown, never as zero.

## CLI equivalents

```sh
cd server
uv run python - <<'PY'
import json
from nimbus.evals.optimize_workflow_fixture import (
    verify_optimizer_workflow, export_optimizer_selection, reopen_optimizer_export)
print(json.dumps(verify_optimizer_workflow(), indent=2))
exp = export_optimizer_selection()
print(json.dumps(reopen_optimizer_export(exp), indent=2))
PY
```

## Test commands

```sh
cd server && uv run pytest tests/test_optimize_workflow_fixture.py
cd app && npx vitest run src/features/evals/__tests__/optimizeWorkflow.test.ts
cd app && npx playwright test e2e/optimize-workflow.spec.ts
```
