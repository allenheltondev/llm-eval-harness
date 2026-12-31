import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import type { OptimizeBacktest } from '../../../api/types'
import BacktestPanel from '../BacktestPanel'

const base: OptimizeBacktest = {
  split_at: '2024-02-01T00:00:00+00:00',
  training: { count: 1, comparison_ids: ['t'], from: '2024-01-01', to: '2024-01-02' },
  heldout: { count: 2, comparison_ids: ['h1', 'h2'], from: '2024-03-01', to: '2024-03-02' },
  feasible: true,
  selection: { selected_ids: ['a'] },
  reasons: [],
  exclusions: [
    { evaluation_id: 'e', reason: 'no_paired_outcomes', link: '#/evals/e' },
    { evaluation_id: null, reason: 'restricted', link: null }
  ],
  heldout_results: {
    regressions_total: 2,
    detected: 1,
    missed: 1,
    detection_rate: 0.5,
    detected_comparison_ids: ['h1'],
    missed_comparison_ids: ['h2'],
    missed_links: [{ evaluation_id: 'h2', link: '#/evals/h2' }]
  },
  label: 'historical estimate',
  is_estimate: true
}

describe('BacktestPanel', () => {
  it('shows dates, estimate label, misses and exclusion links', () => {
    render(<BacktestPanel backtest={base} onSplitChange={() => {}} />)
    expect(screen.getByText(/historical estimate/i)).toBeTruthy()
    expect(screen.getByTestId('backtest-training').textContent).toContain('2024-01-01')
    expect(screen.getByTestId('backtest-heldout').textContent).toContain('2024-03-02')
    expect(screen.getByText('h2').getAttribute('href')).toBe('#/evals/h2')
    expect(screen.getByText('e').getAttribute('href')).toBe('#/evals/e')
    expect(screen.getByText(/Restricted/)).toBeTruthy()
  })

  it('handles a zero denominator', () => {
    const b = { ...base, heldout_results: { ...base.heldout_results, detection_rate: null } }
    render(<BacktestPanel backtest={b} onSplitChange={() => {}} />)
    expect(screen.getByTestId('backtest-rate').textContent).toContain('not available')
  })

  it('reports split changes', () => {
    const onChange = vi.fn()
    render(<BacktestPanel backtest={base} onSplitChange={onChange} />)
    fireEvent.change(screen.getByLabelText('Split at'), { target: { value: '2024-02-10T00:00' } })
    expect(onChange).toHaveBeenCalled()
  })
})
