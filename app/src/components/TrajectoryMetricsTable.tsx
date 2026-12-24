/**
 * The side-by-side metric table of a trajectory comparison (#124): one row
 * per metric with both values, the delta (right minus left), units, where
 * each side's value came from, and how complete each side's evidence is.
 *
 * Labelling rules, mirroring the server:
 * - an unavailable value renders as "n/a" with its coverage, never as 0;
 * - a zero baseline shows the delta but no percentage;
 * - credited-step rows are labelled as such, since they measure the one
 *   credited step rather than the whole job.
 */

import type { TrajectoryMetricRow, TrajectoryMetrics } from '../api'

function formatValue(row: TrajectoryMetricRow, value: number | string | null): string {
  if (value === null || value === undefined) return 'n/a'
  if (typeof value === 'number') {
    // Costs and seconds carry fractions; counts and tokens are integers.
    return Number.isInteger(value) ? String(value) : value.toFixed(4).replace(/0+$/, '').replace(/\.$/, '')
  }
  return value
}

function formatDelta(row: TrajectoryMetricRow): string {
  if (row.delta === null || row.delta === undefined) return 'n/a'
  const sign = row.delta > 0 ? '+' : ''
  const formatted = Number.isInteger(row.delta) ? String(row.delta) : row.delta.toFixed(4)
  return `${sign}${formatted} ${row.unit}`
}

function formatPercent(row: TrajectoryMetricRow): string {
  if (row.delta_percent === null || row.delta_percent === undefined) {
    // A zero baseline keeps its delta but has no meaningful percentage.
    return row.left === 0 && row.delta !== null ? 'n/a (zero baseline)' : 'n/a'
  }
  const sign = row.delta_percent > 0 ? '+' : ''
  return `${sign}${row.delta_percent.toFixed(1)}%`
}

function coverageLabel(row: TrajectoryMetricRow, side: 'left' | 'right'): string {
  const coverage = row.coverage[side]
  if (coverage === 'full') return ''
  return coverage
}

function Row({ row }: { row: TrajectoryMetricRow }) {
  const credited = row.metric.startsWith('credited_step_')
  const leftCoverage = coverageLabel(row, 'left')
  const rightCoverage = coverageLabel(row, 'right')
  return (
    <tr data-testid={`metric-row-${row.metric}`}>
      <th scope="row" className="text-left font-medium">
        {row.metric}
        {credited && (
          <span className="ml-2 rounded bg-muted px-1 text-xs text-muted-foreground">
            credited step
          </span>
        )}
      </th>
      <td className="text-muted-foreground">{row.unit}</td>
      <td>
        {formatValue(row, row.left)}
        {leftCoverage && <span className="ml-1 text-xs text-muted-foreground">({leftCoverage})</span>}
      </td>
      <td>
        {formatValue(row, row.right)}
        {rightCoverage && (
          <span className="ml-1 text-xs text-muted-foreground">({rightCoverage})</span>
        )}
      </td>
      <td>{formatDelta(row)}</td>
      <td>{formatPercent(row)}</td>
      <td className="max-w-md text-xs text-muted-foreground">{row.explanation}</td>
    </tr>
  )
}

export default function TrajectoryMetricsTable({ metrics }: { metrics: TrajectoryMetrics }) {
  return (
    <section aria-label="Metric comparison" data-testid="trajectory-metrics" className="space-y-2">
      <h3 className="text-sm font-medium">Metrics</h3>
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead>
            <tr className="text-left text-muted-foreground">
              <th>Metric</th>
              <th>Unit</th>
              <th>Left</th>
              <th>Right</th>
              <th>Delta</th>
              <th>%</th>
              <th>Explanation</th>
            </tr>
          </thead>
          <tbody>
            {metrics.rows.map(row => (
              <Row key={row.metric} row={row} />
            ))}
          </tbody>
        </table>
      </div>
      {metrics.notes.length > 0 && (
        <ul className="space-y-1 text-xs text-muted-foreground">
          {metrics.notes.map(note => (
            <li key={note}>{note}</li>
          ))}
        </ul>
      )}
    </section>
  )
}
