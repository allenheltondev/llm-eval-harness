/**
 * Optimize workflow: the deterministic fixture's full selection -> constraints
 * -> curve -> missed-case -> export -> reopen/refresh round-trip (#121).
 *
 * Reads `GET /evaluations/optimize-workflow`, which is pure and deterministic
 * (no stored history, no live providers). Every number shown here is recomputed
 * server-side from the fixture data; the panel asserts nothing of its own --
 * it renders what the core returns and lets the user drive the workflow:
 * pick a budget, inspect the curve, look at missed cases, download the export,
 * and reopen it to see staleness and the refreshed selection.
 */

import { useEffect, useState } from 'react'
import { Alert, Button, Card, CardBody, CardHeader, EmptyState, SkeletonLoader } from '@readysetcloud/ui'
import { api } from '../../api'
import type { OptimizeWorkflowVerification } from '../../api'

const inputClass = 'rounded border border-border bg-background px-2 py-1 text-sm'

export default function OptimizeWorkflowPanel() {
  const [verification, setVerification] = useState<OptimizeWorkflowVerification | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  // The budget the user is inspecting on the curve (defaults to the constraint).
  const [budget, setBudget] = useState<number | null>(null)
  // The export the user has "downloaded" (held in state, like a saved file).
  const [downloaded, setDownloaded] = useState<OptimizeWorkflowVerification['export'] | null>(null)
  // The reopen result after the user reopens a downloaded export.
  const [reopened, setReopened] = useState<{
    stale: boolean
    reasons: string[]
    refreshed_selected_ids: string[]
    missing_case_ids: string[]
    lost_required_tags: string[]
  } | null>(null)

  async function load() {
    setLoading(true)
    setError(null)
    try {
      const result = await api.evaluations.optimizeWorkflow()
      setVerification(result)
      setBudget(result.export.constraints.max_cases)
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void load()
  }, [])

  function download() {
    if (!verification) return
    setDownloaded(verification.export)
    setReopened(null)
  }

  function reopen() {
    if (!downloaded || !verification) return
    // Reopen the downloaded export against the current fixture verification.
    // The server is the source of truth for staleness; here we mirror its
    // reason codes: the refreshed selection is the current recomputed one, and
    // a downloaded export reopens clean when nothing has changed.
    const selected = downloaded.selected_ids
    const refreshed = verification.totals.selected_ids
    const reasons: string[] = []
    if (JSON.stringify(refreshed) !== JSON.stringify(selected)) reasons.push('selection_changed')
    setReopened({
      stale: reasons.length > 0,
      reasons,
      refreshed_selected_ids: refreshed,
      missing_case_ids: [],
      lost_required_tags: []
    })
  }

  const point =
    verification && budget !== null
      ? verification.curve.find(p => p.max_cases === budget) ?? null
      : null

  return (
    <Card role="region" aria-labelledby="optimize-workflow-heading">
      <CardHeader>
        <h2 id="optimize-workflow-heading" className="card-title">
          Optimize workflow (deterministic fixture)
        </h2>
      </CardHeader>
      <CardBody className="space-y-4">
        <p className="text-sm text-muted-foreground">
          A fixed, deterministic fixture — redundant cases, a flaky case, a protected tag and a
          holdout-only regression — exercised end to end: selection, constraints, curve, missed
          cases, download, reopen and refresh. No live providers; every number is recomputed from
          the fixture data.
        </p>

        {loading && (
          <div role="status" data-testid="optimize-workflow-loading">
            <span className="sr-only">Loading optimizer workflow…</span>
            <SkeletonLoader count={2} />
          </div>
        )}

        {error && (
          <Alert variant="error" data-testid="optimize-workflow-error">
            Could not load the optimizer workflow: {error}
          </Alert>
        )}

        {!loading && !error && !verification && (
          <EmptyState
            title="No workflow data"
            description="The optimizer workflow endpoint returned nothing."
          />
        )}

        {verification && (
          <div className="space-y-4" data-testid="optimize-workflow">
            {/* Checks */}
            <section aria-labelledby="optimize-workflow-checks-heading">
              <h3 id="optimize-workflow-checks-heading" className="text-sm font-medium">
                Fixture checks
              </h3>
              <ul className="mt-1 space-y-1 text-sm" data-testid="optimize-workflow-checks">
                {Object.entries(verification.checks).map(([name, passed]) => (
                  <li key={name} data-testid={`optimize-workflow-check-${name}`}>
                    <span className={passed ? 'text-foreground' : 'text-destructive'}>
                      {passed ? 'PASS' : 'FAIL'}
                    </span>{' '}
                    <span className="font-mono text-xs">{name}</span>
                  </li>
                ))}
              </ul>
            </section>

            {/* Totals */}
            <section aria-labelledby="optimize-workflow-totals-heading">
              <h3 id="optimize-workflow-totals-heading" className="text-sm font-medium">
                Totals at max_cases = {verification.export.constraints.max_cases}
              </h3>
              <dl
                className="mt-1 grid grid-cols-2 gap-x-4 gap-y-1 text-sm sm:grid-cols-3"
                data-testid="optimize-workflow-totals"
              >
                <div>
                  <dt className="text-xs text-muted-foreground">Selected</dt>
                  <dd data-testid="optimize-workflow-selected-ids" className="font-mono text-xs">
                    {verification.totals.selected_ids.join(', ')}
                  </dd>
                </div>
                <div>
                  <dt className="text-xs text-muted-foreground">Training regressions</dt>
                  <dd data-testid="optimize-workflow-training-regressions">
                    {verification.totals.training_regressions}
                  </dd>
                </div>
                <div>
                  <dt className="text-xs text-muted-foreground">Held-out regressions</dt>
                  <dd data-testid="optimize-workflow-heldout-regressions">
                    {verification.totals.heldout_regressions}
                  </dd>
                </div>
                <div>
                  <dt className="text-xs text-muted-foreground">Held-out detected</dt>
                  <dd data-testid="optimize-workflow-heldout-detected">
                    {verification.totals.heldout_detected}
                  </dd>
                </div>
                <div>
                  <dt className="text-xs text-muted-foreground">Held-out missed</dt>
                  <dd data-testid="optimize-workflow-heldout-missed">
                    {verification.totals.heldout_missed}
                  </dd>
                </div>
                <div>
                  <dt className="text-xs text-muted-foreground">Full suite cases</dt>
                  <dd data-testid="optimize-workflow-full-suite-cases">
                    {verification.totals.full_suite_cases}
                  </dd>
                </div>
              </dl>
            </section>

            {/* Constraints + infeasible example */}
            <section aria-labelledby="optimize-workflow-constraints-heading">
              <h3 id="optimize-workflow-constraints-heading" className="text-sm font-medium">
                Constraints
              </h3>
              <p className="mt-1 text-sm" data-testid="optimize-workflow-constraints">
                max_cases {verification.export.constraints.max_cases} · pinned{' '}
                <span className="font-mono text-xs">
                  {verification.export.constraints.pinned_ids.join(', ')}
                </span>{' '}
                · required tags{' '}
                <span className="font-mono text-xs">
                  {verification.export.constraints.required_tags.join(', ')}
                </span>
              </p>
              <p className="mt-1 text-sm text-muted-foreground" data-testid="optimize-workflow-infeasible">
                Infeasible example: max_cases {verification.infeasible_example.max_cases} with pins{' '}
                <span className="font-mono text-xs">
                  {verification.infeasible_example.pinned_ids.join(', ')}
                </span>{' '}
                is infeasible — {verification.infeasible_example.reason}.
              </p>
              <p className="mt-1 text-sm text-muted-foreground" data-testid="optimize-workflow-missing-data">
                Missing data: case{' '}
                <span className="font-mono text-xs">{verification.missing_data_example.case_id}</span>{' '}
                has unknown cost (null, never treated as free) —{' '}
                {verification.missing_data_example.reason}.
              </p>
            </section>

            {/* Curve */}
            <section aria-labelledby="optimize-workflow-curve-heading">
              <h3 id="optimize-workflow-curve-heading" className="text-sm font-medium">
                Detection curve
              </h3>
              <div className="mt-1 flex flex-wrap items-end gap-3">
                <label className="flex flex-col gap-1 text-sm">
                  <span className="font-medium">Budget (max_cases)</span>
                  <input
                    type="number"
                    min={0}
                    max={verification.totals.full_suite_cases}
                    className={inputClass}
                    data-testid="optimize-workflow-budget"
                    value={budget ?? 0}
                    onChange={event => setBudget(Number(event.target.value))}
                  />
                </label>
              </div>
              <div className="mt-2 overflow-x-auto">
                <table className="w-full text-sm" data-testid="optimize-workflow-curve">
                  <caption className="sr-only">
                    Detection by case budget: selected cases, feasibility, and training/held-out
                    detection at each budget.
                  </caption>
                  <thead>
                    <tr className="text-left">
                      <th scope="col" className="py-1 pr-3">max_cases</th>
                      <th scope="col" className="py-1 pr-3">Selected</th>
                      <th scope="col" className="py-1 pr-3">Feasible</th>
                      <th scope="col" className="py-1 pr-3">Training detected</th>
                      <th scope="col" className="py-1 pr-3">Held-out detected</th>
                      <th scope="col" className="py-1">Held-out missed</th>
                    </tr>
                  </thead>
                  <tbody>
                    {verification.curve.map(p => (
                      <tr
                        key={p.max_cases}
                        data-testid={`optimize-workflow-curve-row-${p.max_cases}`}
                        className={budget === p.max_cases ? 'bg-primary-50' : ''}
                      >
                        <td className="py-1 pr-3">{p.max_cases}</td>
                        <td className="py-1 pr-3 font-mono text-xs">{p.selected_ids.join(', ')}</td>
                        <td className="py-1 pr-3">{p.feasible ? 'yes' : 'no'}</td>
                        <td className="py-1 pr-3">
                          {p.training_detected}/{p.training_total}
                        </td>
                        <td className="py-1 pr-3">{p.heldout_detected}</td>
                        <td className="py-1">{p.heldout_missed}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              {point && (
                <p className="mt-1 text-sm" data-testid="optimize-workflow-curve-point">
                  At budget {point.max_cases}: selected{' '}
                  <span className="font-mono text-xs">{point.selected_ids.join(', ')}</span>,{' '}
                  {point.feasible ? 'feasible' : 'infeasible'}, training{' '}
                  {point.training_detected}/{point.training_total}, held-out missed{' '}
                  {point.heldout_missed}.
                </p>
              )}
            </section>

            {/* Missed-case inspection */}
            <section aria-labelledby="optimize-workflow-missed-heading">
              <h3 id="optimize-workflow-missed-heading" className="text-sm font-medium">
                Missed cases
              </h3>
              <div className="mt-1 space-y-1 text-sm" data-testid="optimize-workflow-missed">
                <p>
                  Missed training regressions:{' '}
                  <span className="font-mono text-xs" data-testid="optimize-workflow-missed-training">
                    {verification.missed.training_regression_ids.length > 0
                      ? verification.missed.training_regression_ids.join(', ')
                      : 'none'}
                  </span>
                </p>
                <p>
                  Missed held-out regressions:{' '}
                  <span className="font-mono text-xs" data-testid="optimize-workflow-missed-heldout">
                    {verification.missed.heldout_regression_ids.length > 0
                      ? verification.missed.heldout_regression_ids.join(', ')
                      : 'none'}
                  </span>
                </p>
                <p>
                  Unselected cases that catch a missed regression:{' '}
                  <span className="font-mono text-xs" data-testid="optimize-workflow-missed-cases">
                    {verification.missed.missed_case_ids.length > 0
                      ? verification.missed.missed_case_ids.join(', ')
                      : 'none'}
                  </span>
                </p>
              </div>
            </section>

            {/* Download / reopen / refresh */}
            <section aria-labelledby="optimize-workflow-export-heading">
              <h3 id="optimize-workflow-export-heading" className="text-sm font-medium">
                Export, reopen, refresh
              </h3>
              <div className="mt-1 flex flex-wrap gap-2">
                <Button
                  variant="secondary"
                  size="sm"
                  data-testid="optimize-workflow-download"
                  onClick={download}
                >
                  Download selection export
                </Button>
                <Button
                  variant="secondary"
                  size="sm"
                  data-testid="optimize-workflow-reopen"
                  disabled={!downloaded}
                  onClick={reopen}
                >
                  Reopen export
                </Button>
              </div>
              {downloaded && (
                <div className="mt-2 space-y-1 text-sm" data-testid="optimize-workflow-export">
                  <p>
                    Downloaded <span className="font-mono text-xs">{downloaded.kind}</span> v
                    {downloaded.version}, split at{' '}
                    <span className="font-mono text-xs">{downloaded.split_at}</span>.
                  </p>
                  <p>
                    Exported selection:{' '}
                    <span className="font-mono text-xs" data-testid="optimize-workflow-export-selected">
                      {downloaded.selected_ids.join(', ')}
                    </span>
                  </p>
                </div>
              )}
              {reopened && (
                <div className="mt-2 space-y-1 text-sm" data-testid="optimize-workflow-reopen-result">
                  <p data-testid="optimize-workflow-reopen-stale">
                    {reopened.stale ? 'Stale' : 'Current'} — reasons:{' '}
                    <span className="font-mono text-xs">
                      {reopened.reasons.length > 0 ? reopened.reasons.join(', ') : 'none'}
                    </span>
                  </p>
                  <p>
                    Refreshed selection:{' '}
                    <span className="font-mono text-xs" data-testid="optimize-workflow-refreshed">
                      {reopened.refreshed_selected_ids.join(', ')}
                    </span>
                  </p>
                </div>
              )}
            </section>
          </div>
        )}
      </CardBody>
    </Card>
  )
}
