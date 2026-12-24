/**
 * Side-by-side metric table for a trajectory comparison (#124): outcome,
 * tokens, cost, elapsed time, tool calls, files, tests and recovery, each
 * with its delta, source, coverage and explanation. Presentational: the rows
 * come from the server's `compare_metrics` output; this component only
 * renders them, labelling unavailable values, partial coverage, credited-step
 * rows and zero baselines explicitly.
 */

import type { TrajectoryMetricRow } from '../api'

export interface TrajectoryMetricsTableProps {
  rows: TrajectoryMetricRow[]
  notes?: string[]
}

/** Credited-step rows report the credited step's own usage, never whole-job. */
function isCreditedStepRow(metric: string): boolean {
  return metric.startsWith('credited_step_')
}

function formatNumber(value: number): string {
  if (Number.isInteger(value)) return String(value)
  return String(Number(value.toFixed(2)))
}

function formatValue(value: number | string | null): string {
  if (value === null) return 'unavailable'
  if (typeof value === 'number') return formatNumber(value)
  return value
}

function formatDelta(row: TrajectoryMetricRow): string {
  if (row.delta === null) return '—'
  const sign = row.delta > 0 ? '+' : ''
  return `${sign}${formatNumber(row.delta)}`
}

function formatDeltaPercent(row: TrajectoryMetricRow): string {
  if (row.delta_percent === null) {
    // A zero left baseline makes the percentage undefined; say so rather
    // than showing a blank or a misleading 0%.
    if (typeof row.left === 'number' && row.left === 0 && typeof row.right === 'number') {
      return 'n/a (zero baseline)'
    }
    return '—'
  }
  const sign = row.delta_percent > 0 ? '+' : ''
  return `${sign}${formatNumber(row.delta_percent)}%`
}

function coverageLabel(row: TrajectoryMetricRow, side: 'left' | 'right'): string {
  const coverage = row.coverage[side]
  if (coverage === 'full') return ''
  return coverage // 'partial' | 'unavailable'
}

export default function TrajectoryMetricsTable({ rows, notes = [] }: TrajectoryMetricsTableProps) {
  return (
    <div className="space-y-2" data-testid="trajectory-metrics-table">
      <table className="w-full text-sm">
        <thead>
          <tr className="text-left text-muted-foreground">
            <th className="py-1 pr-2 font-medium">Metric</th>
            <th className="py-1 pr-2 font-medium">Unit</th>
            <th className="py-1 pr-2 font-medium">Left</th>
            <th className="py-1 pr-2 font-medium">Right</th>
            <th className="py-1 pr-2 font-medium">Delta</th>
            <th className="py-1 pr-2 font-medium">Delta %</th>
            <th className="py-1 pr-2 font-medium">Coverage</th>
            <th className="py-1 font-medium">Explanation</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(row => (
            <tr
              key={row.metric}
              data-testid={`trajectory-metric-row-${row.metric}`}
              className="border-t border-border align-top"
            >
              <td className="py-1 pr-2">
                <span className="font-mono text-xs">{row.metric}</span>
                {isCreditedStepRow(row.metric) && (
                  <span className="ml-1 rounded bg-muted px-1 text-xs" data-testid="credited-label">
                    credited step
                  </span>
                )}
              </td>
              <td className="py-1 pr-2 text-muted-foreground">{row.unit ?? '—'}</td>
              <td className="py-1 pr-2" data-testid={`metric-${row.metric}-left`}>
                {formatValue(row.left)}
                {coverageLabel(row, 'left') && (
                  <span className="ml-1 text-xs text-muted-foreground">
                    ({coverageLabel(row, 'left')})
                  </span>
                )}
              </td>
              <td className="py-1 pr-2" data-testid={`metric-${row.metric}-right`}>
                {formatValue(row.right)}
                {coverageLabel(row, 'right') && (
                  <span className="ml-1 text-xs text-muted-foreground">
                    ({coverageLabel(row, 'right')})
                  </span>
                )}
              </td>
              <td className="py-1 pr-2" data-testid={`metric-${row.metric}-delta`}>
                {formatDelta(row)}
              </td>
              <td className="py-1 pr-2" data-testid={`metric-${row.metric}-delta-percent`}>
                {formatDeltaPercent(row)}
              </td>
              <td className="py-1 pr-2 text-xs text-muted-foreground">
                {row.source.left ?? '—'} / {row.source.right ?? '—'}
              </td>
              <td className="py-1 text-xs text-muted-foreground">{row.explanation}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {notes.length > 0 && (
        <ul
          className="space-y-1 text-xs text-muted-foreground"
          data-testid="trajectory-metrics-notes"
        >
          {notes.map(note => (
            <li key={note}>{note}</li>
          ))}
        </ul>
      )}
    </div>
  )
}
