/**
 * Backtest panel: pick the chronological split, then read how the selection
 * trained on the earlier comparisons would have scored on the held-out ones
 * (#118). Presentational: the caller owns the result (from
 * `evals/optimize_backtest.py::backtest_selection`) and the split value; every
 * number shown is a historical estimate, and the panel says so.
 */

import { Alert, Badge, Card, CardBody, CardHeader, EmptyState } from '@readysetcloud/ui'
import type { OptimizeBacktestResult } from '../../api'

export interface OptimizeBacktestPanelProps {
  /** The backtest result to show, or `null` before one has been produced. */
  result: OptimizeBacktestResult | null
  /** The split control's value (a date or datetime-local string). */
  splitAt: string
  /** Told when the chronological split control changes. */
  onSplitAtChange: (value: string) => void
  loading?: boolean
  error?: string | null
}

const inputClass = 'rounded border border-border bg-background px-2 py-1 text-sm'

function SideDates({ testId, label, side }: { testId: string; label: string; side: OptimizeBacktestResult['training'] }) {
  return (
    <p className="text-sm" data-testid={testId}>
      <span className="font-medium">{label}</span>:{' '}
      {side.count === 0
        ? 'no comparisons'
        : `${side.count} comparison${side.count === 1 ? '' : 's'}, ${side.from ?? '?'} → ${side.to ?? '?'}`}
    </p>
  )
}

export default function OptimizeBacktestPanel({
  result,
  splitAt,
  onSplitAtChange,
  loading = false,
  error = null
}: OptimizeBacktestPanelProps) {
  const heldout = result?.heldout_results
  const insufficient = result?.reasons.some(reason => reason.code === 'insufficient_history') ?? false

  return (
    <Card role="region" aria-labelledby="backtest-heading">
      <CardHeader>
        <h2 id="backtest-heading" className="card-title">
          Backtest a selection
        </h2>
      </CardHeader>
      <CardBody className="space-y-4">
        <p className="text-sm text-muted-foreground">
          Split history chronologically: comparisons before the split train the selection, those at
          or after it score it. Changing held-out outcomes cannot change the selection.
        </p>

        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Split at</span>
          <input
            type="date"
            className={inputClass}
            data-testid="backtest-split-at"
            value={splitAt}
            disabled={loading}
            onChange={event => onSplitAtChange(event.target.value)}
          />
        </label>

        {error && (
          <Alert variant="error" data-testid="backtest-error">
            {error}
          </Alert>
        )}

        {!result ? (
          <EmptyState
            title="No backtest yet"
            description="Choose a split date and run the backtest to see training and held-out dates."
          />
        ) : (
          <div className="space-y-4" data-testid="backtest-result">
            <p className="text-sm" data-testid="backtest-estimate">
              <Badge variant="neutral">{result.label}</Badge>{' '}
              <span className="text-muted-foreground">
                Held-out numbers are estimates, not measurements of a deployed suite.
              </span>
            </p>

            <SideDates testId="backtest-training" label="Training" side={result.training} />
            <SideDates testId="backtest-heldout" label="Held-out" side={result.heldout} />

            {insufficient && (
              <Alert variant="info" data-testid="backtest-insufficient">
                Not enough usable history on both sides of the split; no selection was produced.
              </Alert>
            )}

            <p className="text-sm" data-testid="backtest-selection">
              {result.feasible ? (
                <>
                  Selected cases:{' '}
                  {result.selection.selected_ids.length > 0
                    ? result.selection.selected_ids.join(', ')
                    : 'none'}
                </>
              ) : (
                <>No feasible selection.</>
              )}
            </p>

            {heldout && (
              <div className="space-y-2" data-testid="backtest-heldout-results">
                <p className="text-sm">
                  Held-out regressions: {heldout.regressions_total} · detected {heldout.detected} ·
                  missed {heldout.missed} · detection rate{' '}
                  {heldout.detection_rate === null
                    ? 'n/a (no held-out regressions)'
                    : `${Math.round(heldout.detection_rate * 100)}%`}
                </p>

                {heldout.detected_comparison_ids.length > 0 && (
                  <div>
                    <h3 className="text-sm font-medium">Detections</h3>
                    <ul className="mt-1 space-y-1 text-sm" data-testid="backtest-detected">
                      {heldout.detected_comparison_ids.map(id => (
                        <li key={id}>
                          <a className="font-mono text-xs underline" href={`#/evals/${id}`}>
                            {id}
                          </a>
                        </li>
                      ))}
                    </ul>
                  </div>
                )}

                {heldout.missed_links.length > 0 && (
                  <div>
                    <h3 className="text-sm font-medium">Misses</h3>
                    <ul className="mt-1 space-y-1 text-sm" data-testid="backtest-missed">
                      {heldout.missed_links.map(entry => (
                        <li key={entry.evaluation_id ?? 'unknown'}>
                          {entry.link && entry.evaluation_id ? (
                            <a className="font-mono text-xs underline" href={entry.link}>
                              {entry.evaluation_id}
                            </a>
                          ) : (
                            <span className="font-mono text-xs">{entry.evaluation_id}</span>
                          )}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
              </div>
            )}

            {result.exclusions.length > 0 && (
              <div>
                <h3 className="text-sm font-medium">Exclusions</h3>
                <ul
                  className="mt-1 space-y-1 text-sm text-muted-foreground"
                  data-testid="backtest-exclusions"
                >
                  {result.exclusions.map((exclusion, index) => (
                    <li key={`${exclusion.evaluation_id ?? 'restricted'}-${index}`}>
                      {exclusion.link && exclusion.evaluation_id ? (
                        <a className="font-mono text-xs underline" href={exclusion.link}>
                          {exclusion.evaluation_id}
                        </a>
                      ) : (
                        <span className="font-mono text-xs">
                          {exclusion.evaluation_id ?? 'restricted'}
                        </span>
                      )}{' '}
                      {exclusion.reason}
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        )}
      </CardBody>
    </Card>
  )
}
