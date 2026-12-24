/**
 * Side-by-side metric table for two attempts (#124): value, delta, unit,
 * source and explanation per row. Unavailable values read "Unavailable"
 * (never 0), partial coverage is labelled, and credited-step rows are marked
 * so they are not mistaken for whole-job totals.
 */

export type MetricCoverage = 'full' | 'partial' | 'unavailable'

export interface TrajectoryMetricRow {
  metric: string
  unit: string
  left: number | string | null
  right: number | string | null
  delta: number | null
  delta_percent: number | null
  source: { left: string | null; right: string | null }
  coverage: { left: MetricCoverage; right: MetricCoverage }
  explanation: string
}

function cell(value: number | string | null, coverage: MetricCoverage) {
  if (value === null || coverage === 'unavailable') return 'Unavailable'
  return coverage === 'partial' ? `${value} (partial)` : String(value)
}

function deltaText(row: TrajectoryMetricRow) {
  if (row.delta === null) return row.metric === 'outcome' ? '' : 'n/a'
  const sign = row.delta > 0 ? '+' : ''
  const percent = row.delta_percent === null ? 'no % (zero baseline)' : `${sign}${row.delta_percent}%`
  return `${sign}${row.delta} (${percent})`
}

export default function TrajectoryMetricTable({ rows }: { rows: TrajectoryMetricRow[] }) {
  return (
    <table className="w-full text-sm" aria-label="Metric comparison">
      <thead>
        <tr>
          <th scope="col">Metric</th>
          <th scope="col">Left</th>
          <th scope="col">Right</th>
          <th scope="col">Delta</th>
          <th scope="col">Source</th>
          <th scope="col">Explanation</th>
        </tr>
      </thead>
      <tbody>
        {rows.map(row => (
          <tr key={row.metric}>
            <th scope="row">
              {row.metric}
              <span className="text-muted"> ({row.unit})</span>
              {row.metric.startsWith('credited_step_') && (
                <span className="ml-1 text-xs">credited step only</span>
              )}
            </th>
            <td>{cell(row.left, row.coverage.left)}</td>
            <td>{cell(row.right, row.coverage.right)}</td>
            <td>{deltaText(row)}</td>
            <td>
              {row.source.left ?? '-'} / {row.source.right ?? '-'}
            </td>
            <td>{row.explanation}</td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}
