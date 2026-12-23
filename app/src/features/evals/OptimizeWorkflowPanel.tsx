/**
 * Optimizer workflow (#121): selection, constraints, curve, missed-case
 * inspection, download, reopen and refresh over a deterministic built-in
 * fixture. Everything runs locally; no provider or network calls.
 */

import { useMemo, useState } from 'react'
import { Alert, Button, Card, CardBody, CardHeader, EmptyState } from '@readysetcloud/ui'
import {
  buildExport,
  buildFixture,
  curve,
  isFeasible,
  missed,
  reopen,
  select,
  totals
} from './optimizeWorkflow'
import type { WfFixture } from './optimizeWorkflow'

const inputClass = 'rounded border border-border bg-background px-2 py-1 text-sm'

export default function OptimizeWorkflowPanel() {
  const [loaded, setLoaded] = useState(false)
  const [fixture, setFixture] = useState<WfFixture>(() => buildFixture())
  const [downloaded, setDownloaded] = useState<string | null>(null)
  const [reopenResult, setReopenResult] = useState<ReturnType<typeof reopen> | null>(null)
  const [error, setError] = useState<string | null>(null)

  const sel = useMemo(() => select(fixture, fixture.constraints.max_cases), [fixture])
  const feasible = isFeasible(fixture, fixture.constraints.max_cases, sel)
  const t = useMemo(() => totals(fixture), [fixture])
  const points = useMemo(() => curve(fixture), [fixture])
  const miss = useMemo(() => missed(fixture, sel), [fixture, sel])
  const pins = fixture.constraints.pinned_ids
  const unknownCost = fixture.cases.some(c => c.cost_usd === null)

  function setBudget(value: number) {
    setFixture(f => ({ ...f, constraints: { ...f.constraints, max_cases: value } }))
  }

  function download() {
    const text = JSON.stringify(buildExport(fixture), null, 2)
    const url = URL.createObjectURL(new Blob([text], { type: 'application/json' }))
    const a = document.createElement('a')
    a.href = url
    a.download = 'optimizer-selection.json'
    a.click()
    URL.revokeObjectURL(url)
    setDownloaded(text)
  }

  async function onReopen(file: File | undefined) {
    setError(null)
    setReopenResult(null)
    if (!file) return
    try {
      setReopenResult(reopen(JSON.parse(await file.text()), fixture))
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught))
    }
  }

  return (
    <Card role="region" aria-labelledby="optimize-workflow-heading">
      <CardHeader>
        <h2 id="optimize-workflow-heading" className="card-title">
          Optimizer workflow
        </h2>
      </CardHeader>
      <CardBody className="space-y-4">
        <p className="text-sm text-muted-foreground">
          Walk the full optimizer flow on a built-in deterministic fixture. Selection uses training
          history only; held-out results are reported, never tuned on.
        </p>
        {!loaded ? (
          <EmptyState
            title="No optimizer data loaded"
            description="Load the deterministic fixture to explore selection, constraints and the curve."
            action={
              <Button onClick={() => setLoaded(true)} data-testid="wf-load">
                Load workflow fixture
              </Button>
            }
          />
        ) : (
          <div className="space-y-4" data-testid="wf-body">
            <div className="flex flex-wrap items-end gap-3">
              <label className="flex flex-col gap-1 text-sm">
                <span className="font-medium">Max cases</span>
                <input
                  type="number"
                  min={0}
                  max={fixture.cases.length}
                  className={inputClass}
                  value={fixture.constraints.max_cases}
                  onChange={e => setBudget(Math.max(0, Number(e.target.value) || 0))}
                  data-testid="wf-max-cases"
                />
              </label>
              <p className="text-sm">
                Pinned: <span data-testid="wf-pinned">{pins.join(', ') || 'none'}</span>
              </p>
              <p className="text-sm">
                Required tags:{' '}
                <span data-testid="wf-required-tags">
                  {fixture.constraints.required_tags.join(', ') || 'none'}
                </span>
              </p>
            </div>

            {feasible ? (
              <p className="text-sm" data-testid="wf-feasible">
                Constraints are satisfiable.
              </p>
            ) : (
              <Alert variant="error" data-testid="wf-infeasible">
                Infeasible: {pins.length} pinned case{pins.length === 1 ? '' : 's'} (
                {pins.join(', ')}) exceed the budget of {fixture.constraints.max_cases}, or a
                required tag is not covered.
              </Alert>
            )}

            <section aria-labelledby="wf-selection-heading">
              <h3 id="wf-selection-heading" className="font-medium">
                Selected cases
              </h3>
              <p data-testid="wf-selected">{sel.join(', ')}</p>
              <ul className="text-sm" data-testid="wf-totals">
                <li>
                  Training regressions:{' '}
                  <span data-testid="wf-training-regressions">{t.training_regressions}</span>
                </li>
                <li>
                  Held-out regressions:{' '}
                  <span data-testid="wf-heldout-regressions">{t.heldout_regressions}</span>
                </li>
                <li>
                  Held-out detected:{' '}
                  <span data-testid="wf-heldout-detected">{t.heldout_detected}</span>
                </li>
                <li>
                  Held-out missed: <span data-testid="wf-heldout-missed">{t.heldout_missed}</span>
                </li>
                <li>
                  Full suite cases: <span data-testid="wf-full-suite">{t.full_suite_cases}</span>
                </li>
              </ul>
              <p className="text-sm text-muted-foreground" data-testid="wf-cost-note">
                {unknownCost
                  ? 'Cost is unknown for some cases; unknown is not free.'
                  : 'Per-case cost known for every case.'}
              </p>
            </section>

            <section aria-labelledby="wf-curve-heading">
              <h3 id="wf-curve-heading" className="font-medium">
                Detection curve
              </h3>
              <div className="overflow-x-auto">
                <table className="w-full text-left text-sm" data-testid="wf-curve-table">
                  <caption className="sr-only">
                    Detection by budget: training and held-out regressions caught
                  </caption>
                  <thead>
                    <tr>
                      <th scope="col">Max cases</th>
                      <th scope="col">Selected</th>
                      <th scope="col">Feasible</th>
                      <th scope="col">Training</th>
                      <th scope="col">Held-out detected</th>
                      <th scope="col">Held-out missed</th>
                    </tr>
                  </thead>
                  <tbody>
                    {points.map(p => (
                      <tr key={p.max_cases} data-testid={`wf-curve-row-${p.max_cases}`}>
                        <th scope="row">{p.max_cases}</th>
                        <td>{p.selected_ids.join(', ')}</td>
                        <td>{p.feasible ? 'yes' : 'no'}</td>
                        <td>
                          {p.training_detected}/{p.training_total}
                        </td>
                        <td>{p.heldout_detected}</td>
                        <td>{p.heldout_missed}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>

            <section aria-labelledby="wf-missed-heading">
              <h3 id="wf-missed-heading" className="font-medium">
                Missed cases
              </h3>
              {miss.missed_case_ids.length === 0 ? (
                <p data-testid="wf-missed-empty">No regressions are missed.</p>
              ) : (
                <ul data-testid="wf-missed-cases">
                  {miss.missed_case_ids.map(id => (
                    <li key={id}>{id}</li>
                  ))}
                </ul>
              )}
              <p className="text-sm" data-testid="wf-missed-heldout">
                Missed held-out regressions: {miss.heldout_regression_ids.join(', ') || 'none'}
              </p>
            </section>

            <div className="flex flex-wrap items-center gap-3">
              <Button onClick={download} data-testid="wf-download">
                Download selection
              </Button>
              <label className="flex flex-col gap-1 text-sm">
                <span className="font-medium">Reopen export</span>
                <input
                  type="file"
                  accept="application/json,.json"
                  onChange={e => void onReopen(e.target.files?.[0])}
                  data-testid="wf-reopen"
                />
              </label>
              <Button
                variant="secondary"
                onClick={() => setFixture(buildFixture())}
                data-testid="wf-reset"
              >
                Reset
              </Button>
              <Button
                variant="secondary"
                onClick={() =>
                  setFixture(f => ({ ...f, cases: f.cases.filter(c => c.id !== 'protected') }))
                }
                data-testid="wf-drop-protected"
              >
                Remove protected case
              </Button>
            </div>
            {downloaded && <span className="sr-only" data-testid="wf-downloaded" />}

            {error && (
              <Alert variant="error" data-testid="wf-error">
                {error}
              </Alert>
            )}
            {reopenResult && (
              <div aria-live="polite" data-testid="wf-reopen-result">
                <p data-testid="wf-reopen-status">
                  {reopenResult.stale ? 'Stale' : 'Up to date'}
                </p>
                <p data-testid="wf-reopen-reasons">{reopenResult.reasons.join(', ') || 'none'}</p>
                <p data-testid="wf-reopen-selected">{reopenResult.selected_ids.join(', ')}</p>
                <p data-testid="wf-reopen-refreshed">
                  {reopenResult.refreshed_selected_ids.join(', ')}
                </p>
              </div>
            )}
          </div>
        )}
      </CardBody>
    </Card>
  )
}
