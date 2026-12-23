/**
 * Optimize backtest: split comparison history chronologically, recompute the
 * selection from the training side alone, and score the held-out side against
 * it (#118). Presentational — the parent owns the split value and supplies the
 * result of `backtest_selection`; every score shown is labelled a historical
 * estimate.
 */

import { Alert, Card, CardBody, CardHeader, EmptyState } from '@readysetcloud/ui'
import { evaluationHref } from '../../routing'

export interface BacktestSide {
  count: number
  comparison_ids: string[]
  from: string | null
  to: string | null
}

export interface BacktestReason {
  code: string
  message?: string
}

export interface BacktestExclusion {
  evaluation_id: string | null
  reason: string
  link?: string
}

export interface BacktestHeldoutComparison {
  evaluation_id: string
  link: string
  ts: string
  regression_case_ids: string[]
  detected_case_ids: string[]
  missed_case_ids: string[]
  detected: boolean
}

export interface BacktestHeldoutResults {
  regressions_total: number
  detected: number
  missed: number
  detection_rate: number | null
  detected_comparison_ids: string[]
  missed_comparison_ids: string[]
  missed_links: { evaluation_id: string; link: string }[]
  comparisons: BacktestHeldoutComparison[]
}

export interface BacktestResult {
  split_at: string
  training: BacktestSide
  heldout: BacktestSide
  feasible: boolean
  selection: {
    feasible: boolean
    selected_ids: string[]
    selected: { id: string; reason: string }[]
    omitted: { id: string; reason: string }[]
    reasons: BacktestReason[]
  }
  reasons: BacktestReason[]
  constraints: Record<string, unknown>
  exclusions: BacktestExclusion[]
  heldout_results: BacktestHeldoutResults
  selected_ids: string[]
  label: string
  is_estimate: boolean
}

export interface OptimizeBacktestPanelProps {
  /** The `backtest_selection` result to display; null before the first run. */
  result: BacktestResult | null
  /** Chronological split control value (`datetime-local` format). */
  splitAt: string
  onSplitAtChange: (value: string) => void
  loading?: boolean
  error?: string | null
}

const inputClass = 'rounded border border-border bg-background px-2 py-1 text-sm'
const linkClass = 'text-primary-700 underline'

function SideSummary({
  title,
  side,
  testId
}: {
  title: string
  side: BacktestSide
  testId: string
}) {
  return (
    <div data-testid={testId} className="text-sm">
      <span className="font-medium">{title}</span>:{' '}
      {side.count === 0 ? (
        <span className="text-muted-foreground">no comparisons</span>
      ) : (
        <span>
          {side.count} comparison{side.count === 1 ? '' : 's'} · {side.from} to {side.to}
        </span>
      )}
    </div>
  )
}

export function OptimizeBacktestPanel({
  result,
  splitAt,
  onSplitAtChange,
  loading = false,
  error = null
}: OptimizeBacktestPanelProps) {
  const heldout = result?.heldout_results ?? null

  return (
    <Card role="region" aria-labelledby="optimize-backtest-heading">
      <CardHeader>
        <h2 id="optimize-backtest-heading" className="card-title">
          Backtest a selection
        </h2>
      </CardHeader>
      <CardBody className="space-y-4">
        <p className="text-sm text-muted-foreground">
          Split comparison history chronologically: comparisons before the split train the
          selection, comparisons at or after it stay held out. Ranking, overlap and estimate inputs
          are recomputed from training data alone.
        </p>
        <div className="flex flex-wrap items-end gap-3">
          <label className="flex flex-col gap-1 text-sm">
            <span className="font-medium">Split at</span>
            <input
              type="datetime-local"
              className={inputClass}
              data-testid="backtest-split-at"
              value={splitAt}
              onChange={event => onSplitAtChange(event.target.value)}
            />
          </label>
          {loading && (
            <span
              className="text-sm text-muted-foreground"
              data-testid="backtest-loading"
            >
              Loading…
            </span>
          )}
        </div>

        <p className="text-xs text-muted-foreground" data-testid="backtest-estimate-label">
          {result ? result.label : 'historical estimate'} · held-out scores are estimates, not a
          guarantee of future detections.
        </p>

        {error && (
          <Alert variant="error" data-testid="backtest-error">
            {error}
          </Alert>
        )}

        {!result ? (
          <EmptyState
            title="No backtest yet"
            description="Choose a split date and run the backtest to score a selection against held-out history."
          />
        ) : (
          <div className="space-y-4" data-testid="backtest-result">
            <SideSummary title="Training" side={result.training} testId="backtest-training" />
            <SideSummary title="Held-out" side={result.heldout} testId="backtest-heldout" />

            {!result.feasible && (
              <div data-testid="backtest-reasons" className="text-sm">
                {result.reasons.length === 0 ? (
                  <p className="text-muted-foreground">No feasible selection.</p>
                ) : (
                  <ul className="space-y-1">
                    {result.reasons.map((reason, index) => (
                      <li key={`${reason.code}-${index}`}>
                        <span className="font-mono text-xs">{reason.code}</span>{' '}
                        {reason.message ?? ''}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            )}

            <div data-testid="backtest-selection" className="text-sm">
              <span className="font-medium">Selected cases</span>:{' '}
              {result.selection.selected_ids.length === 0 ? (
                <span className="text-muted-foreground">none</span>
              ) : (
                result.selection.selected_ids.join(', ')
              )}
              {result.selection.omitted.length > 0 && (
                <span className="text-muted-foreground">
                  {' '}
                  · omitted:{' '}
                  {result.selection.omitted
                    .map(entry => `${entry.id} (${entry.reason})`)
                    .join(', ')}
                </span>
              )}
            </div>

            {heldout && (
              <div className="space-y-2" data-testid="backtest-heldout-results">
                <p className="text-sm">
                  Held-out regressions: {heldout.regressions_total} · detected {heldout.detected} ·
                  missed {heldout.missed}
                </p>
                <p className="text-sm" data-testid="backtest-detection-rate">
                  {heldout.detection_rate === null
                    ? 'No held-out regressions - detection rate is undefined (zero denominator).'
                    : `Detection rate: ${heldout.detection_rate}`}
                </p>

                {heldout.detected_comparison_ids.length > 0 && (
                  <div className="text-sm">
                    <h3 className="font-medium">Detected</h3>
                    <ul className="mt-1 space-y-1">
                      {heldout.detected_comparison_ids.map(id => (
                        <li key={id} data-testid={`backtest-detected-${id}`}>
                          <a className={linkClass} href={evaluationHref(id)}>
                            {id}
                          </a>
                        </li>
                      ))}
                    </ul>
                  </div>
                )}

                {heldout.missed_links.length > 0 && (
                  <div className="text-sm">
                    <h3 className="font-medium">Missed</h3>
                    <ul className="mt-1 space-y-1">
                      {heldout.missed_links.map(entry => (
                        <li
                          key={entry.evaluation_id}
                          data-testid={`backtest-missed-${entry.evaluation_id}`}
                        >
                          <a className={linkClass} href={entry.link}>
                            {entry.evaluation_id}
                          </a>
                        </li>
                      ))}
                    </ul>
                  </div>
                )}

                {heldout.comparisons.length > 0 && (
                  <div className="overflow-x-auto">
                    <table className="w-full text-sm" data-testid="backtest-comparisons">
                      <thead>
                        <tr className="text-left">
                          <th className="py-1 pr-3">Evaluation</th>
                          <th className="py-1 pr-3">When</th>
                          <th className="py-1 pr-3">Regression cases</th>
                          <th className="py-1 pr-3">Detected cases</th>
                          <th className="py-1">Missed cases</th>
                        </tr>
                      </thead>
                      <tbody>
                        {heldout.comparisons.map(row => (
                          <tr
                            key={row.evaluation_id}
                            data-testid={`backtest-row-${row.evaluation_id}`}
                          >
                            <td className="py-1 pr-3">
                              <a className={`font-mono text-xs ${linkClass}`} href={row.link}>
                                {row.evaluation_id}
                              </a>
                            </td>
                            <td className="py-1 pr-3 font-mono text-xs">{row.ts}</td>
                            <td className="py-1 pr-3">{row.regression_case_ids.join(', ')}</td>
                            <td className="py-1 pr-3">
                              {row.detected_case_ids.join(', ') || '—'}
                            </td>
                            <td className="py-1">{row.missed_case_ids.join(', ') || '—'}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            )}

            {result.exclusions.length > 0 && (
              <div data-testid="backtest-exclusions" className="text-sm">
                <h3 className="font-medium">Excluded</h3>
                <ul className="mt-1 space-y-1 text-muted-foreground">
                  {result.exclusions.map((exclusion, index) => (
                    <li key={`${exclusion.evaluation_id ?? 'restricted'}-${index}`}>
                      {exclusion.link ? (
                        <a className={`font-mono text-xs ${linkClass}`} href={exclusion.link}>
                          {exclusion.evaluation_id}
                        </a>
                      ) : (
                        <span className="font-mono text-xs">
                          {exclusion.evaluation_id ?? 'restricted comparison'}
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
