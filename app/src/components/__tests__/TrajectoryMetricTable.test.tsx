import { describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import TrajectoryMetricTable, { type TrajectoryMetricRow } from '../TrajectoryMetricTable'

const base: TrajectoryMetricRow = {
  metric: 'input_tokens',
  unit: 'tokens',
  left: 100,
  right: 150,
  delta: 50,
  delta_percent: 50,
  source: { left: 'usage', right: 'telemetry' },
  coverage: { left: 'full', right: 'full' },
  explanation: 'Right has 50 more tokens than left.'
}

describe('TrajectoryMetricTable', () => {
  it('shows delta, unavailable, zero baseline and credited labels', () => {
    render(
      <TrajectoryMetricTable
        rows={[
          base,
          { ...base, metric: 'cost_usd', left: null, right: 1, delta: null, delta_percent: null,
            coverage: { left: 'unavailable', right: 'full' } },
          { ...base, metric: 'tool_errors', left: 0, right: 2, delta: 2, delta_percent: null },
          { ...base, metric: 'credited_step_input_tokens' }
        ]}
      />
    )
    expect(screen.getByText('+50 (+50%)')).toBeTruthy()
    expect(screen.getByText('Unavailable')).toBeTruthy()
    expect(screen.getByText('+2 (no % (zero baseline))')).toBeTruthy()
    expect(screen.getByText('credited step only')).toBeTruthy()
  })
})
