# Optimizer workflow verification (#121)

`server/nimbus/evals/optimize_workflow_fixture.py` holds a deterministic fixture
(redundant cases `alpha`/`beta`, a flaky case, a protected `critical` case, and a
regression unique to the holdout) and pure functions that verify the whole
optimizer workflow. No live providers, no I/O.

Expected totals: selection `alpha, flaky, protected`; 2 training regressions;
1 held-out regression, 0 detected, 1 missed (`hold-1`, caught only by
`holdout-unique`); 5 cases in the full suite.

## UI walkthrough

Status: the browser surface and Playwright spec (`app/e2e/optimize-workflow.spec.ts`)
are **not yet implemented**; the existing Optimize panels in the evals tab are
stubs. The intended flow is: select a budget, set constraints (a budget of 0
with pin `protected` shows the infeasible state), read the curve table, inspect
missed case `holdout-unique`, download the export, reopen it and refresh.

## CLI equivalents

```sh
cd server
uv run python -c "import json; from nimbus.evals.optimize_workflow_fixture import *; print(json.dumps(verify_optimizer_workflow(), indent=2))"
uv run python -c "import json; from nimbus.evals.optimize_workflow_fixture import *; print(json.dumps(export_optimizer_selection()))" > export.json
uv run python -c "import json; from nimbus.evals.optimize_workflow_fixture import *; print(reopen_optimizer_export(json.load(open('export.json'))))"
```

## Tests

```sh
cd server && uv run pytest tests/test_optimize_workflow_fixture.py
```
