/**
 * TrajectoryMetricsTable: deltas, unavailable values, partial coverage and
 * credited-step labelling (#124).
 */

import { describe, expect, it } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import type { TrajectoryMetricRow, TrajectoryMetrics } from '../../api'
import TrajectoryMetricsTable, { formatDelta } from '../TrajectoryMetricsTable'

function row(overrides: Partial<TrajectoryMetricRow>): TrajectoryMetricRow {
  return {
    metric: 'input_tokens',
    unit: 'tokens',
    left: 100,
    right: 150,
    delta: 50,
    delta_percent: 50,
    source: { left: 'usage', right: 'usage' },
    coverage: { left: 'full', right: 'full' },
    explanation: 'Right has 50 more input tokens than left (+50.0%).',
    ...overrides
  }
}

function metrics(rows: TrajectoryMetricRow[]): TrajectoryMetrics {
  return {
    rows,
    action_mapping: {},
    usage_aliases: {},
    path_normalization: [],
    notes: ['Unavailable values are null, never 0; a delta needs both sides.']
  }
}

describe('TrajectoryMetricsTable', () => {
  it('shows values, delta, percent and source', () => {
    render(<TrajectoryMetricsTable metrics={metrics([row({})])} />)
    const cells = within(screen.getByTestId('metric-input_tokens'))
    expect(cells.getByText('100')).toBeInTheDocument()
    expect(cells.getByText('+50 (+50.0%)')).toBeInTheDocument()
    expect(cells.getByText('usage / usage')).toBeInTheDocument()
  })

  it('labels unavailable values instead of showing 0', () => {
    render(
      <TrajectoryMetricsTable
        metrics={metrics([
          row({
            metric: 'cost_usd',
            unit: 'USD',
            left: 0.5,
            right: null,
            delta: null,
            delta_percent: null,
            coverage: { left: 'full', right: 'unavailable' }
          })
        ])}
      />
    )
    const cells = within(screen.getByTestId('metric-cost_usd'))
    expect(cells.getAllByText('Unavailable').length).toBeGreaterThanOrEqual(2)
    expect(cells.getByText('$0.5')).toBeInTheDocument()
  })

  it('labels partial coverage, a zero baseline and credited-step rows', () => {
    render(
      <TrajectoryMetricsTable
        metrics={metrics([
          row({
            metric: 'distinct_files_read',
            unit: 'files',
            left: 0,
            right: 3,
            delta: 3,
            delta_percent: null,
            coverage: { left: 'full', right: 'partial' }
          }),
          row({ metric: 'credited_step_input_tokens' })
        ])}
      />
    )
    const files = within(screen.getByTestId('metric-distinct_files_read'))
    expect(files.getByText('partial coverage')).toBeInTheDocument()
    expect(files.getByText('+3 (no percent: zero baseline)')).toBeInTheDocument()
    expect(screen.getByText('(credited step, not whole job)')).toBeInTheDocument()
  })

  it('formats negative dollar deltas', () => {
    expect(formatDelta(row({ unit: 'USD', delta: -0.25, delta_percent: -50 }))).toBe(
      '-$0.25 (-50.0%)'
    )
  })
})
