import { describe, expect, it } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { OptimizeCurvePanel, type CurveResponse } from '../OptimizeCurvePanel'

const curve: CurveResponse = {
  request_id: 2,
  validation_label: 'Exploratory tuning on held-out results; not independent validation.',
  points: [
    { label: 'one', feasible: true, reasons: [], selected_ids: ['a'], case_count: 1, cost_usd: 1, runtime_s: 10,
      detection: { detected: 1, total: 2, rate: 0.5 }, missed_regression_ids: ['h2'], missed_case_ids: ['c'] },
    { label: 'tight', feasible: false, reasons: [{ code: 'pins_exceed_budget' }], selected_ids: [], case_count: 0,
      cost_usd: null, runtime_s: null, detection: { detected: 0, total: 2, rate: null },
      missed_regression_ids: [], missed_case_ids: [] }
  ]
}

describe('OptimizeCurvePanel', () => {
  it('shows label, table with infeasible rows, and missed cases for a selected point', () => {
    render(<OptimizeCurvePanel curve={curve} latestRequestId={2} />)
    expect(screen.getByRole('note').textContent).toMatch(/not independent validation/)
    expect(screen.getByText(/infeasible: pins_exceed_budget/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'one' }))
    expect(screen.getByText(/Missed regressions: h2/)).toBeTruthy()
    expect(screen.getByText(/Cases that would catch them: c/)).toBeTruthy()
  })

  it('ignores stale responses', () => {
    render(<OptimizeCurvePanel curve={curve} latestRequestId={3} />)
    expect(screen.getByRole('status').textContent).toMatch(/stale/)
    expect(screen.queryByRole('table')).toBeNull()
  })
})
