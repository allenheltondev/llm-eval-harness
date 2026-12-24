/**
 * TrajectoryMetricsTable: renders compare_metrics rows with delta,
 * unavailable, partial-coverage, credited-step and zero-baseline labelling
 * (#124).
 */

import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import type { TrajectoryMetricRow } from '../../api'
import TrajectoryMetricsTable from '../TrajectoryMetricsTable'

function row(overrides: Partial<TrajectoryMetricRow> = {}): TrajectoryMetricRow {
  return {
    metric: 'input_tokens',
    unit: 'tokens',
    left: 100,
    right: 150,
    delta: 50,
    delta_percent: 50,
    source: { left: 'usage', right: 'telemetry' },
    coverage: { left: 'full', right: 'full' },
    explanation: 'Whole-job usage only.',
    ...overrides
  }
}

describe('TrajectoryMetricsTable', () => {
  it('renders each row with its values, unit, delta and percent', () => {
    render(<TrajectoryMetricsTable rows={[row()]} />)
    const tr = screen.getByTestId('trajectory-metric-row-input_tokens')
    expect(tr).toHaveTextContent('input_tokens')
    expect(tr).toHaveTextContent('tokens')
    expect(screen.getByTestId('metric-input_tokens-left')).toHaveTextContent('100')
    expect(screen.getByTestId('metric-input_tokens-right')).toHaveTextContent('150')
    expect(screen.getByTestId('metric-input_tokens-delta')).toHaveTextContent('+50')
    expect(screen.getByTestId('metric-input_tokens-delta-percent')).toHaveTextContent('+50%')
  })

  it('labels unavailable values as unavailable, never as 0', () => {
    render(
      <TrajectoryMetricsTable
        rows={[
          row({
            metric: 'tool_calls',
            left: null,
            right: null,
            delta: null,
            delta_percent: null,
            coverage: { left: 'unavailable', right: 'unavailable' }
          })
        ]}
      />
    )
    const left = screen.getByTestId('metric-tool_calls-left')
    expect(left).toHaveTextContent('unavailable')
    expect(left).toHaveTextContent('(unavailable)')
    expect(left).not.toHaveTextContent('0')
    expect(screen.getByTestId('metric-tool_calls-delta')).toHaveTextContent('—')
  })

  it('keeps a real zero as 0 and labels a zero baseline percent', () => {
    render(
      <TrajectoryMetricsTable
        rows={[row({ left: 0, right: 10, delta: 10, delta_percent: null })]}
      />
    )
    expect(screen.getByTestId('metric-input_tokens-left')).toHaveTextContent('0')
    expect(screen.getByTestId('metric-input_tokens-delta')).toHaveTextContent('+10')
    expect(screen.getByTestId('metric-input_tokens-delta-percent')).toHaveTextContent(
      'n/a (zero baseline)'
    )
  })

  it('labels partial coverage next to the value', () => {
    render(
      <TrajectoryMetricsTable
        rows={[
          row({
            metric: 'distinct_files_read',
            left: 1,
            right: 2,
            coverage: { left: 'partial', right: 'full' }
          })
        ]}
      />
    )
    expect(screen.getByTestId('metric-distinct_files_read-left')).toHaveTextContent('(partial)')
    expect(screen.getByTestId('metric-distinct_files_read-right')).not.toHaveTextContent(
      '(partial)'
    )
  })

  it('labels credited-step rows as credited step', () => {
    render(
      <TrajectoryMetricsTable
        rows={[
          row({ metric: 'credited_step_input_tokens', left: 300, right: null, delta: null }),
          row({ metric: 'input_tokens' })
        ]}
      />
    )
    const credited = screen.getByTestId('trajectory-metric-row-credited_step_input_tokens')
    expect(credited).toHaveTextContent('credited step')
    const wholeJob = screen.getByTestId('trajectory-metric-row-input_tokens')
    expect(wholeJob).not.toHaveTextContent('credited step')
  })

  it('renders categorical rows without a delta', () => {
    render(
      <TrajectoryMetricsTable
        rows={[
          row({
            metric: 'outcome',
            unit: null,
            left: 'success',
            right: 'failed',
            delta: null,
            delta_percent: null
          })
        ]}
      />
    )
    expect(screen.getByTestId('metric-outcome-left')).toHaveTextContent('success')
    expect(screen.getByTestId('metric-outcome-right')).toHaveTextContent('failed')
    expect(screen.getByTestId('metric-outcome-delta')).toHaveTextContent('—')
  })

  it('shows negative deltas with their sign', () => {
    render(
      <TrajectoryMetricsTable
        rows={[row({ left: 150, right: 100, delta: -50, delta_percent: -33.333 })]}
      />
    )
    expect(screen.getByTestId('metric-input_tokens-delta')).toHaveTextContent('-50')
    expect(screen.getByTestId('metric-input_tokens-delta-percent')).toHaveTextContent('-33.33%')
  })

  it('renders the notes when given', () => {
    render(
      <TrajectoryMetricsTable rows={[row()]} notes={['Unavailable values are null, never 0.']} />
    )
    expect(screen.getByTestId('trajectory-metrics-notes')).toHaveTextContent(
      'Unavailable values are null, never 0.'
    )
  })
})
