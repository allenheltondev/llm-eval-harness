/**
 * TrajectoryMetricsTable: the side-by-side metric table (#124) — values,
 * deltas, units, and the unavailable / zero-baseline / credited-step
 * labelling that keeps the table honest.
 */

import { describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import type { TrajectoryMetricRow, TrajectoryMetrics } from '../../api'

import TrajectoryMetricsTable from '../TrajectoryMetricsTable'

function row(overrides: Partial<TrajectoryMetricRow> = {}): TrajectoryMetricRow {
  return {
    metric: 'input_tokens',
    unit: 'tokens',
    left: 100,
    right: 150,
    delta: 50,
    delta_percent: 50,
    source: { left: 'usage', right: 'usage' },
    coverage: { left: 'full', right: 'full' },
    explanation: 'delta is right minus left',
    ...overrides
  }
}

function metrics(rows: TrajectoryMetricRow[]): TrajectoryMetrics {
  return {
    rows,
    action_mapping: { read: ['read_file'], edit: [], command: [], test: [] },
    usage_aliases: { prompt_tokens: 'input_tokens' },
    path_normalization: { rules: [], examples: {} },
    notes: ['whole-job usage only fills whole-job rows']
  }
}

describe('TrajectoryMetricsTable', () => {
  it('renders each metric with its values, delta and percent', () => {
    render(<TrajectoryMetricsTable metrics={metrics([row()])} />)
    const tr = screen.getByTestId('metric-row-input_tokens')
    expect(tr).toHaveTextContent('input_tokens')
    expect(tr).toHaveTextContent('100')
    expect(tr).toHaveTextContent('150')
    expect(tr).toHaveTextContent('+50 tokens')
    expect(tr).toHaveTextContent('+50.0%')
  })

  it('renders unavailable values as n/a, never as 0', () => {
    render(
      <TrajectoryMetricsTable
        metrics={metrics([
          row({
            metric: 'tool_calls',
            unit: 'calls',
            left: null,
            right: null,
            delta: null,
            delta_percent: null,
            coverage: { left: 'unavailable', right: 'unavailable' },
            explanation: 'left unavailable: no detailed actions'
          })
        ])}
      />
    )
    const tr = screen.getByTestId('metric-row-tool_calls')
    expect(tr).toHaveTextContent('n/a')
    expect(tr).toHaveTextContent('(unavailable)')
    expect(tr).not.toHaveTextContent('>0<')
  })

  it('labels partial coverage on the side that has it', () => {
    render(
      <TrajectoryMetricsTable
        metrics={metrics([
          row({
            metric: 'distinct_files_read',
            unit: 'files',
            left: 2,
            right: 3,
            delta: 1,
            delta_percent: 50,
            coverage: { left: 'partial', right: 'full' }
          })
        ])}
      />
    )
    const tr = screen.getByTestId('metric-row-distinct_files_read')
    expect(tr).toHaveTextContent('(partial)')
  })

  it('shows the delta but no percentage on a zero baseline', () => {
    render(
      <TrajectoryMetricsTable
        metrics={metrics([
          row({
            metric: 'cost_usd',
            unit: 'usd',
            left: 0,
            right: 0.5,
            delta: 0.5,
            delta_percent: null,
            explanation: 'left baseline is zero, so delta_percent is undefined (zero baseline)'
          })
        ])}
      />
    )
    const tr = screen.getByTestId('metric-row-cost_usd')
    expect(tr).toHaveTextContent('+0.5')
    expect(tr).toHaveTextContent('zero baseline')
  })

  it('labels credited-step rows as measuring the credited step', () => {
    render(
      <TrajectoryMetricsTable
        metrics={metrics([
          row({
            metric: 'credited_step_cost_usd',
            unit: 'usd',
            left: 0.5,
            right: 0.25,
            delta: -0.25,
            delta_percent: -50,
            source: { left: 'credited_step', right: 'credited_step' }
          })
        ])}
      />
    )
    const tr = screen.getByTestId('metric-row-credited_step_cost_usd')
    expect(tr).toHaveTextContent('credited step')
  })

  it('renders the notes below the table', () => {
    render(<TrajectoryMetricsTable metrics={metrics([row()])} />)
    expect(screen.getByText(/whole-job usage only fills whole-job rows/)).toBeInTheDocument()
  })
})
