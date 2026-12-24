import { describe, expect, it } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import TrajectoryMetricTable from '../TrajectoryMetricTable'
import type { TrajectoryMetricRow, TrajectoryMetrics } from '../../api'

function row(over: Partial<TrajectoryMetricRow>): TrajectoryMetricRow {
  return {
    metric: 'input_tokens',
    unit: 'tokens',
    left: 100,
    right: 150,
    delta: 50,
    delta_percent: 50,
    source: { left: 'usage.input_tokens', right: 'usage.input_tokens' },
    coverage: { left: 'full', right: 'full' },
    explanation: 'Right is higher by 50 tokens.',
    ...over
  }
}

function metrics(rows: TrajectoryMetricRow[]): TrajectoryMetrics {
  return {
    rows,
    action_mapping: {},
    usage_aliases: {},
    path_normalization: { rules: [], examples: {} },
    notes: ['Whole-job rows use whole-job usage only.']
  }
}

describe('TrajectoryMetricTable', () => {
  it('shows deltas, unavailable values, zero baselines, partial and credited labels', () => {
    render(
      <TrajectoryMetricTable
        metrics={metrics([
          row({}),
          row({ metric: 'cost_usd', unit: 'usd', left: 1, right: null, delta: null, delta_percent: null }),
          row({ metric: 'tool_errors', unit: 'errors', left: 0, right: 2, delta: 2, delta_percent: null }),
          row({ metric: 'distinct_files_read', unit: 'files', coverage: { left: 'partial', right: 'full' } }),
          row({ metric: 'credited_step_input_tokens' })
        ])}
      />
    )
    expect(within(screen.getByTestId('metric-input_tokens')).getByText('+50 tokens (+50%)')).toBeTruthy()
    expect(within(screen.getByTestId('metric-cost_usd')).getByText('unavailable')).toBeTruthy()
    expect(within(screen.getByTestId('metric-tool_errors')).getByText(/zero baseline/)).toBeTruthy()
    expect(within(screen.getByTestId('metric-distinct_files_read')).getByText(/partial coverage/)).toBeTruthy()
    expect(screen.getByText('Input tokens (credited step only)')).toBeTruthy()
  })
})
