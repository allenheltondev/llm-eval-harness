/**
 * Optimize workflow: verify the full suite-optimization workflow against the
 * deterministic fixture (#121), then download the selection export and reopen
 * it to check drift and refresh.
 *
 * Reads `GET /evaluations/optimize-workflow` (totals, checks, curve, missed
 * cases, the export, and the infeasible/missing-data examples) and posts to
 * `POST /evaluations/optimize-workflow/reopen`. Both are pure and
 * deterministic — the fixture is built in process on the server, so nothing
 * here touches stored history or a live provider. The expected totals and case
 * ids asserted in the browser walkthrough are the disclosed constants; see
 * `docs/optimize-workflow.md`.
 *
 * Loading is button-driven (like `OptimizePanel`), so merely rendering the
 * Evals page never calls the endpoint.
 */

import { useState } from 'react'
import { Alert, Button, Card, CardBody, CardHeader, EmptyState } from '@readysetcloud/ui'
import { api } from '../../api'
import type { OptimizeWorkflowReopen, OptimizeWorkflowVerification } from '../../api'

const inputClass = 'rounded border border-border bg-background px-2 py-1 text-sm'

const CHECK_LABELS: Array<[keyof OptimizeWorkflowVerification['checks'], string]> = [
  ['totals_match_expected', 'Recomputed totals match the expected constants'],
  ['redundant_pair_present', 'A redundant pair: one training comparison caught by two cases'],
  ['flaky_present', 'A flaky case: repeats disagree within one comparison'],
  ['protected_tag_present', 'A protected case carries the critical tag and is pinned'],
  ['holdout_unique_present', 'A regression unique to the holdout'],
  ['constraints_feasible', 'The constraints are feasible at the configured budget'],
  ['no_live_providers', 'No live providers: the fixture names no URL or credential']
]

export default function OptimizeWorkflowPanel() {
  const [verification, setVerification] = useState<OptimizeWorkflowVerification | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const [reopenText, setReopenText] = useState('')
  const [reopenResult, setReopenResult] = useState<OptimizeWorkflowReopen | null>(null)
  const [reopenError, setReopenError] = useState<string | null>(null)
  const [reopening, setReopening] = useState(false)

  async function load() {
    setLoading(true)
    setError(null)
    try {
      const result = await api.evaluations.optimizeWorkflow()
      setVerification(result)
      // Prefill the reopen box with the current export so a round-trip is one click.
      setReopenText(JSON.stringify(result.export, null, 2))
      setReopenResult(null)
      setReopenError(null)
    } catch (caught) {
      setVerification(null)
      setError(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setLoading(false)
    }
  }

  function download() {
    if (!verification) return
    const blob = new Blob([JSON.stringify(verification.export, null, 2)], {
      type: 'application/json'
    })
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = 'optimize-workflow-export.json'
    document.body.appendChild(anchor)
    anchor.click()
    anchor.remove()
    URL.revokeObjectURL(url)
  }

  async function reopen() {
    setReopening(true)
    setReopenError(null)
    setReopenResult(null)
    try {
      const parsed: unknown = JSON.parse(reopenText)
      const result = await api.evaluations.optimizeWorkflowReopen(
        parsed as OptimizeWorkflowVerification['export']
      )
      setReopenResult(result)
    } catch (caught) {
      setReopenError(caught instanceof Error ? caught.message : String(caught))
    } finally {
      setReopening(false)
    }
  }

  const totals = verification?.totals
  const missed = verification?.missed

  return (
    <Card role="region" aria-labelledby="optimize-workflow-heading">
      <CardHeader>
        <h2 id="optimize-workflow-heading" className="card-title">
          Optimizer workflow verification
        </h2>
      </CardHeader>
      <CardBody className="space-y-4">
        <p className="text-sm text-muted-foreground">
          Run the whole optimize workflow end to end against a deterministic fixture — redundant
          cases, a flaky case, a protected tag and a holdout-only regression — with no live
          providers. Verify the selection, constraints and curve, inspect missed cases, download
          the export and reopen it to refresh.
        </p>

        <div className="flex flex-wrap items-center gap-3">
          <Button
            variant="secondary"
            size="sm"
            loading={loading}
            loadingLabel="Verifying…"
            data-testid="optimize-workflow-load"
            onClick={() => void load()}
          >
            Run workflow verification
          </Button>
          {verification && (
            <Button
              variant="secondary"
              size="sm"
              data-testid="optimize-workflow-download"
              onClick={download}
            >
              Download export
            </Button>
          )}
        </div>

        {loading && (
          <p className="text-sm text-muted-foreground" data-testid="optimize-workflow-loading">
            Verifying the workflow against the fixture…
          </p>
        )}

        {error && (
          <Alert variant="error" data-testid="optimize-workflow-error">
            {error}
          </Alert>
        )}

        {!verification && !loading && !error && (
          <EmptyState
            title="No verification run yet"
            description="Run the workflow verification to see totals, the curve and the export."
          />
        )}

        {verification && totals && (
          <div className="space-y-4" data-testid="optimize-workflow-result">
            <section aria-labelledby="optimize-workflow-totals-heading">
              <h3 id="optimize-workflow-totals-heading" className="text-sm font-medium">
                Selection and totals
              </h3>
              <dl className="mt-1 grid grid-cols-1 gap-2 text-sm sm:grid-cols-2">
                <div>
                  <dt className="font-medium">Selected cases</dt>
                  <dd className="font-mono text-xs" data-testid="optimize-workflow-selected-ids">
                    {totals.selected_ids.join(', ')}
                  </dd>
                </div>
                <div>
                  <dt className="font-medium">Training regressions</dt>
                  <dd data-testid="optimize-workflow-training-regressions">
                    {totals.training_regressions}
                  </dd>
                </div>
                <div>
                  <dt className="font-medium">Held-out regressions</dt>
                  <dd data-testid="optimize-workflow-heldout-regressions">
                    {totals.heldout_regressions}
                  </dd>
                </div>
                <div>
                  <dt className="font-medium">Held-out detected / missed</dt>
                  <dd data-testid="optimize-workflow-heldout-detected">
                    {totals.heldout_detected} / {totals.heldout_missed}
                  </dd>
                </div>
                <div>
                  <dt className="font-medium">Full suite cases</dt>
                  <dd data-testid="optimize-workflow-full-suite-cases">
                    {totals.full_suite_cases}
                  </dd>
                </div>
              </dl>
            </section>

            <section aria-labelledby="optimize-workflow-checks-heading">
              <h3 id="optimize-workflow-checks-heading" className="text-sm font-medium">
                Checks
              </h3>
              <ul className="mt-1 space-y-1 text-sm" data-testid="optimize-workflow-checks">
                {CHECK_LABELS.map(([key, label]) => (
                  <li key={key} data-testid={`optimize-workflow-check-${key}`}>
                    <span
                      className={
                        verification.checks[key]
                          ? 'font-medium text-foreground'
                          : 'font-medium text-destructive'
                      }
                    >
                      {verification.checks[key] ? 'Pass' : 'Fail'}
                    </span>{' '}
                    — {label}
                  </li>
                ))}
              </ul>
            </section>

            <section aria-labelledby="optimize-workflow-constraints-heading">
              <h3 id="optimize-workflow-constraints-heading" className="text-sm font-medium">
                Constraints
              </h3>
              <p className="mt-1 text-sm" data-testid="optimize-workflow-constraints">
                Budget {verification.export.constraints.max_cases} cases · pinned{' '}
                {verification.export.constraints.pinned_ids.join(', ') || 'none'} · required tags{' '}
                {verification.export.constraints.required_tags.join(', ') || 'none'} · split at{' '}
                <span className="font-mono text-xs">{verification.export.split_at}</span>
              </p>
              <p className="text-sm" data-testid="optimize-workflow-infeasible">
                Infeasible example: budget {verification.infeasible_example.max_cases} with pins{' '}
                {verification.infeasible_example.pinned_ids.join(', ')} is{' '}
                {verification.infeasible_example.feasible ? 'feasible' : 'infeasible'} (
                {verification.infeasible_example.reason}).
              </p>
              <p className="text-sm" data-testid="optimize-workflow-missing-data">
                Missing data: case {verification.missing_data_example.case_id} has unknown cost (
                {verification.missing_data_example.reason}
                ) — unknown is never treated as free.
              </p>
            </section>

            <section aria-labelledby="optimize-workflow-curve-heading">
              <h3 id="optimize-workflow-curve-heading" className="text-sm font-medium">
                Savings curve
              </h3>
              <div className="mt-1 overflow-x-auto">
                <table className="w-full text-sm" data-testid="optimize-workflow-curve">
                  <caption className="text-left text-xs text-muted-foreground">
                    Selection, feasibility and detection at each case budget. Held-out data never
                    influences the selection.
                  </caption>
                  <thead>
                    <tr className="text-left">
                      <th scope="col" className="py-1 pr-3">
                        Budget
                      </th>
                      <th scope="col" className="py-1 pr-3">
                        Selected cases
                      </th>
                      <th scope="col" className="py-1 pr-3">
                        Feasible
                      </th>
                      <th scope="col" className="py-1 pr-3">
                        Training detected
                      </th>
                      <th scope="col" className="py-1 pr-3">
                        Held-out detected
                      </th>
                      <th scope="col" className="py-1">
                        Held-out missed
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {verification.curve.map(point => (
                      <tr
                        key={point.max_cases}
                        data-testid={`optimize-workflow-curve-row-${point.max_cases}`}
                      >
                        <td className="py-1 pr-3">{point.max_cases}</td>
                        <td className="py-1 pr-3 font-mono text-xs">
                          {point.selected_ids.join(', ')}
                        </td>
                        <td className="py-1 pr-3">{point.feasible ? 'yes' : 'no'}</td>
                        <td className="py-1 pr-3">
                          {point.training_detected} / {point.training_total}
                        </td>
                        <td className="py-1 pr-3">{point.heldout_detected}</td>
                        <td className="py-1">{point.heldout_missed}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>

            {missed && (
              <section aria-labelledby="optimize-workflow-missed-heading">
                <h3 id="optimize-workflow-missed-heading" className="text-sm font-medium">
                  Missed cases
                </h3>
                <div className="mt-1 space-y-1 text-sm" data-testid="optimize-workflow-missed">
                  <p data-testid="optimize-workflow-missed-training">
                    Missed training regressions:{' '}
                    {missed.training_regression_ids.join(', ') || 'none'}
                  </p>
                  <p data-testid="optimize-workflow-missed-heldout">
                    Missed held-out regressions:{' '}
                    {missed.heldout_regression_ids.join(', ') || 'none'}
                  </p>
                  <p data-testid="optimize-workflow-missed-cases">
                    Unselected cases that catch a missed regression:{' '}
                    {missed.missed_case_ids.join(', ') || 'none'}
                  </p>
                </div>
              </section>
            )}

            <section aria-labelledby="optimize-workflow-reopen-heading">
              <h3 id="optimize-workflow-reopen-heading" className="text-sm font-medium">
                Reopen an export
              </h3>
              <p className="mt-1 text-sm text-muted-foreground">
                Paste a downloaded export to reopen it against the fixture. The result reports
                drift — missing cases, lost required tags, a changed selection — and the refreshed
                selection to move to.
              </p>
              <label className="mt-2 flex flex-col gap-1 text-sm">
                <span className="font-medium">Export JSON</span>
                <textarea
                  className={`${inputClass} min-h-32 font-mono text-xs`}
                  data-testid="optimize-workflow-reopen-input"
                  value={reopenText}
                  onChange={event => setReopenText(event.target.value)}
                />
              </label>
              <div className="mt-2 flex flex-wrap items-center gap-3">
                <Button
                  variant="secondary"
                  size="sm"
                  loading={reopening}
                  loadingLabel="Reopening…"
                  data-testid="optimize-workflow-reopen-btn"
                  onClick={() => void reopen()}
                >
                  Reopen export
                </Button>
              </div>
              {reopenError && (
                <Alert variant="error" data-testid="optimize-workflow-reopen-error">
                  {reopenError}
                </Alert>
              )}
              {reopenResult && (
                <div
                  className="space-y-1 text-sm"
                  data-testid="optimize-workflow-reopen-result"
                  data-stale={reopenResult.stale}
                >
                  <p data-testid="optimize-workflow-reopen-stale">
                    {reopenResult.stale
                      ? `Stale: ${reopenResult.reasons.join(', ')}`
                      : 'Not stale: the export matches the fixture.'}
                  </p>
                  <p data-testid="optimize-workflow-reopen-refreshed">
                    Refreshed selection: {reopenResult.refreshed_selected_ids.join(', ')}
                  </p>
                  {reopenResult.missing_case_ids.length > 0 && (
                    <p>Missing cases: {reopenResult.missing_case_ids.join(', ')}</p>
                  )}
                  {reopenResult.lost_required_tags.length > 0 && (
                    <p>Lost required tags: {reopenResult.lost_required_tags.join(', ')}</p>
                  )}
                </div>
              )}
            </section>
          </div>
        )}
      </CardBody>
    </Card>
  )
}
