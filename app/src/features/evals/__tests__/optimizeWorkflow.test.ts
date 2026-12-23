import { describe, expect, it } from 'vitest'
import { buildExport, buildFixture, curve, missed, reopen, select, totals } from '../optimizeWorkflow'

describe('optimizeWorkflow', () => {
  it('computes the disclosed totals', () => {
    expect(totals(buildFixture())).toEqual({
      selected_ids: ['alpha', 'flaky', 'protected'],
      training_regressions: 2,
      heldout_regressions: 1,
      heldout_detected: 0,
      heldout_missed: 1,
      full_suite_cases: 5
    })
  })

  it('computes the curve and missed cases', () => {
    const fx = buildFixture()
    const c = curve(fx)
    expect(c.map(p => p.feasible)).toEqual([false, true, true, true, true, true])
    expect(c.map(p => p.training_detected)).toEqual([0, 0, 1, 2, 2, 2])
    expect(missed(fx, select(fx, 3))).toEqual({
      training_regression_ids: [],
      heldout_regression_ids: ['hold-1'],
      missed_case_ids: ['holdout-unique']
    })
  })

  it('round-trips and detects stale exports', () => {
    const fx = buildFixture()
    const exp = buildExport(fx)
    expect(reopen(exp, fx).stale).toBe(false)
    fx.cases = fx.cases.filter(c => c.id !== 'protected')
    expect(reopen(exp, fx).reasons).toEqual(['missing_cases', 'lost_required_tags'])
    fx.constraints.max_cases = 2
    expect(reopen(exp, fx).reasons).toContain('selection_changed')
    expect(() => reopen({ kind: 'x' }, fx)).toThrow()
    expect(() => reopen(null, fx)).toThrow()
  })
})
