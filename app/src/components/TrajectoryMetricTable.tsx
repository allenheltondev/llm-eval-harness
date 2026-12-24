import type { TrajectoryMetricRow, TrajectoryMetrics } from '../api'

/**
 * Side-by-side metric table (#124). A missing value reads "unavailable", never
 * 0; partial coverage and credited-step-only rows are labelled; every row
 * carries its source and an explanation.
 */

const LABELS: Record<string, string> = {
  outcome: 'Outcome',
  input_tokens: 'Input tokens',
  output_tokens: 'Output tokens',
  total_tokens: 'Total tokens',
  cost_usd: 'Cost',
  elapsed_seconds: 'Elapsed time',
  tool_calls: 'Tool calls (attempts)',
  successful_tool_calls: 'Successful tool calls',
  tool_errors: 'Tool errors',
  distinct_files_read: 'Distinct files read',
  distinct_files_changed: 'Distinct files changed',
  repeated_reads: 'Repeated reads',
  failed_commands: 'Failed commands',
  test_invocations: 'Test invocations',
  recovered_errors: 'Recovered errors',
  time_to_first_edit_seconds: 'Time to first edit',
  credited_step_input_tokens: 'Input tokens (credited step only)',
  credited_step_cost_usd: 'Cost (credited step only)'
}

function value(row: TrajectoryMetricRow, side: 'left' | 'right') {
  const v = row[side]
  if (v === null || v === undefined) return 'unavailable'
  return typeof v === 'number' ? `${v} ${row.unit}` : v
}

function delta(row: TrajectoryMetricRow) {
  if (row.delta === null) return row.metric === 'outcome' ? '—' : 'n/a'
  const sign = row.delta > 0 ? '+' : ''
  const percent = row.delta_percent === null ? 'no percent (zero baseline)' : `${sign}${row.delta_percent}%`
  return `${sign}${row.delta} ${row.unit} (${percent})`
}

export default function TrajectoryMetricTable({ metrics }: { metrics: TrajectoryMetrics }) {
  return (
    <section aria-label="Metric comparison" data-testid="trajectory-metrics">
      <table className="w-full text-sm">
        <caption className="text-left font-medium">Effort, cost and recovery (delta = second − first)</caption>
        <thead>
          <tr>
            <th scope="col">Metric</th>
            <th scope="col">First</th>
            <th scope="col">Second</th>
            <th scope="col">Delta</th>
            <th scope="col">Source and explanation</th>
          </tr>
        </thead>
        <tbody>
          {metrics.rows.map(row => (
            <tr key={row.metric} data-testid={`metric-${row.metric}`}>
              <th scope="row" className="text-left">{LABELS[row.metric] ?? row.metric}</th>
              <td>
                {value(row, 'left')}
                {row.coverage.left === 'partial' && <span> (partial coverage)</span>}
              </td>
              <td>
                {value(row, 'right')}
                {row.coverage.right === 'partial' && <span> (partial coverage)</span>}
              </td>
              <td>{delta(row)}</td>
              <td className="text-xs text-muted-foreground">
                <div>
                  Source: {row.source.left} / {row.source.right}
                </div>
                <div>{row.explanation}</div>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {metrics.notes.length > 0 && (
        <ul className="text-xs text-muted-foreground">
          {metrics.notes.map(note => (
            <li key={note}>{note}</li>
          ))}
        </ul>
      )}
    </section>
  )
}
