import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { acceptCurveResponse, OptimizeCurvePanel, type CurveResponse } from '../OptimizeCurvePanel';

const pt = (label: string, over = {}) => ({
  label, feasible: true, reasons: [], selected_ids: ['a'], case_count: 1, cost_usd: 1, runtime_s: 10,
  detection: { detected: 1, total: 2, rate: 0.5 }, missed_regression_ids: ['h2'], missed_case_ids: ['b'], ...over,
});
const curve: CurveResponse = {
  request_id: 2, is_independent_validation: false,
  validation_label: 'exploratory tuning on held-out results; not independent validation',
  points: [pt('small'), pt('tiny', { feasible: false, reasons: [{ code: 'pins_exceed_budget' }], cost_usd: null }),
    pt('full_suite', { case_count: 3, cost_usd: 7, selected_ids: ['a', 'b'], missed_regression_ids: [], missed_case_ids: [] })],
};

describe('OptimizeCurvePanel', () => {
  it('shows label, table with infeasible point, and selected point misses', () => {
    render(<OptimizeCurvePanel curve={curve} />);
    expect(screen.getByText(/not independent validation/)).toBeTruthy();
    expect(screen.getByText(/no: pins_exceed_budget/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'small' }));
    expect(screen.getByText(/Missed regressions: h2/)).toBeTruthy();
  });
  it('reports pin changes', () => {
    const onPins = vi.fn();
    render(<OptimizeCurvePanel curve={curve} onPinsChange={onPins} />);
    fireEvent.click(screen.getByLabelText('Pin a'));
    expect(onPins.mock.calls[0][0]).toEqual(['a']);
  });
  it('ignores stale responses', () => {
    expect(acceptCurveResponse({ request_id: 1 }, 2)).toBe(false);
    render(<OptimizeCurvePanel curve={curve} latestRequestId={3} />);
    expect(screen.getByRole('status').textContent).toMatch(/stale/);
  });
});
