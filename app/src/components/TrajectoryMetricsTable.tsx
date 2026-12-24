/**
 * Side-by-side effort, cost and recovery metrics for two attempts (#124).
 * Unavailable values read "Unavailable" (never 0), partial coverage is
 * labelled, and credited-step rows are marked so they are not mistaken for
 * whole-job totals.
 */

import type { TrajectoryCoverage, TrajectoryMetricRow, TrajectoryMetrics } from '../api'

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
  credited_step_input_tokens: 'Credited-step input tokens',
  credited_step_cost_usd: 'Credited-step cost'
}

const UNIT_SUFFIX: Record<string, string> = { seconds: ' s' }

export function formatMetricValue(value: number | string | null, unit: string): string {
  if (value === null || value === undefined) return 'Unavailable'
  if (typeof value === 'string') return value
  if (unit === 'USD') return `$${value}`
  return `${value}${UNIT_SUFFIX[unit] ?? ''}`
}

export function formatDelta(row: TrajectoryMetricRow): string {
  if (row.delta === null) return 'Unavailable'
  const sign = row.delta > 0 ? '+' : row.delta < 0 ? '-' : ''
  const amount = formatMetricValue(Math.abs(row.delta), row.unit)
  const percent =
    row.delta_percent === null
      ? ' (no percent: zero baseline)'
      : ` (${row.delta_percent > 0 ? '+' : ''}${row.delta_percent.toFixed(1)}%)`
  return `${sign}${amount}${percent}`
}

function CoverageLabel({ coverage }: { coverage: TrajectoryCoverage }) {
  if (coverage === 'full') return null
  return (
    <span className="ml-1 text-xs text-muted-foreground">
      {coverage === 'partial' ? 'partial coverage' : 'unavailable'}
    </span>
  )
}

export default function TrajectoryMetricsTable({ metrics }: { metrics: TrajectoryMetrics }) {
  return (
    <div className="space-y-2" data-testid="trajectory-metrics">
      <h3 className="text-sm font-medium">Effort, cost and recovery</h3>
      <div className="overflow-x-auto">
        <table className="w-full text-left text-sm">
          <caption className="sr-only">
            Metrics for the first and second attempt, with the change from first to second
          </caption>
          <thead>
            <tr>
              <th scope="col">Metric</th>
              <th scope="col">First</th>
              <th scope="col">Second</th>
              <th scope="col">Change</th>
              <th scope="col">Source</th>
              <th scope="col">Why</th>
            </tr>
          </thead>
          <tbody>
            {metrics.rows.map(row => {
              const credited = row.metric.startsWith('credited_step_')
              return (
                <tr key={row.metric} data-testid={`metric-${row.metric}`}>
                  <th scope="row">
                    {LABELS[row.metric] ?? row.metric}
                    {credited && (
                      <span className="ml-1 text-xs text-muted-foreground">
                        (credited step, not whole job)
                      </span>
                    )}
                  </th>
                  <td>
                    {formatMetricValue(row.left, row.unit)}
                    <CoverageLabel coverage={row.coverage.left} />
                  </td>
                  <td>
                    {formatMetricValue(row.right, row.unit)}
                    <CoverageLabel coverage={row.coverage.right} />
                  </td>
                  <td>{row.metric === 'outcome' ? '' : formatDelta(row)}</td>
                  <td className="text-xs">
                    {row.source.left} / {row.source.right}
                  </td>
                  <td className="text-xs">{row.explanation}</td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
      <ul className="list-disc pl-5 text-xs text-muted-foreground">
        {metrics.notes.map(note => (
          <li key={note}>{note}</li>
        ))}
      </ul>
    </div>
  )
}
