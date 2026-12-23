/**
 * BacktestPanel: chronological split control and held-out results for a
 * suite selection (#118). Shows training and held-out dates, detections,
 * misses and exclusions with links to the affected evaluations. Everything
 * shown is a historical estimate.
 */

import { Alert, Card, CardBody, CardHeader } from '@readysetcloud/ui'
import type { OptimizeBacktest } from '../../api/types'

export interface BacktestPanelProps {
  backtest: OptimizeBacktest
  /** Called with the new split timestamp (ISO) when the control changes. */
  onSplitChange: (splitAt: string) => void
}

const dates = (side: OptimizeBacktest['training']) =>
  side.from && side.to ? `${side.from} to ${side.to}` : 'none'

export default function BacktestPanel({ backtest, onSplitChange }: BacktestPanelProps) {
  const r = backtest.heldout_results
  return (
    <Card>
      <CardHeader>Backtest (historical estimate)</CardHeader>
      <CardBody>
        <label className="text-sm">
          Split at (earlier is training, this time and later is held out)
          <input
            type="datetime-local"
            aria-label="Split at"
            className="ml-2 rounded border border-border bg-background px-2 py-1 text-sm"
            defaultValue={backtest.split_at.slice(0, 16)}
            onChange={e => e.target.value && onSplitChange(new Date(e.target.value).toISOString())}
          />
        </label>
        <p data-testid="backtest-training">
          Training: {backtest.training.count} comparisons, {dates(backtest.training)}
        </p>
        <p data-testid="backtest-heldout">
          Held out: {backtest.heldout.count} comparisons, {dates(backtest.heldout)}
        </p>
        {!backtest.feasible &&
          backtest.reasons.map(reason => (
            <Alert key={reason.code} variant="info">
              {reason.message}
            </Alert>
          ))}
        {backtest.feasible && (
          <>
            <p data-testid="backtest-rate">
              Estimated detection rate:{' '}
              {r.detection_rate === null
                ? 'not available (no held-out regressions)'
                : `${Math.round(r.detection_rate * 100)}% (${r.detected} of ${r.regressions_total})`}
            </p>
            <h4>Detected</h4>
            <ul>
              {r.detected_comparison_ids.map(id => (
                <li key={id}>
                  <a href={`#/evals/${id}`}>{id}</a>
                </li>
              ))}
            </ul>
            <h4>Missed</h4>
            <ul>
              {r.missed_links.map(m => (
                <li key={m.evaluation_id}>
                  <a href={m.link}>{m.evaluation_id}</a>
                </li>
              ))}
            </ul>
          </>
        )}
        <h4>Exclusions</h4>
        <ul>
          {backtest.exclusions.map((x, i) => (
            <li key={`${x.evaluation_id ?? 'restricted'}-${i}`}>
              {x.link && x.evaluation_id ? <a href={x.link}>{x.evaluation_id}</a> : 'Restricted'}{' '}
              ({x.reason})
            </li>
          ))}
        </ul>
      </CardBody>
    </Card>
  )
}
