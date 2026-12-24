/**
 * OptimizeCurvePanel: chart, table and case lists from one response, pin
 * changes, infeasible points, stale responses and exploratory labelling (#119).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type {
  OptimizeCurve,
  OptimizeCurvePoint,
  OptimizeCurveRequest,
  OptimizeHistoryPreview
} from '../../../api'

const curveMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      evaluations: { ...actual.api.evaluations, optimizeCurve: curveMock }
    }
  }
})

const OptimizeCurvePanel = (await import('../OptimizeCurvePanel')).default

const entry = (evaluation_id: string, ts: string) => ({
  evaluation_id,
  ts,
  arm: 'candidate',
  status: 'completed',
  repeats: 1,
  cases: [],
  counts: { passed: 2, failed: 0, error: 0, missing: 0 }
})

const preview: OptimizeHistoryPreview = {
  source: {
    suite_name: 'support',
    definition_fingerprint: 'abc',
    case_ids: ['hours', 'refund'],
    pass_threshold: 0.7,
    rubric_fingerprint: 'def',
    canonical_evaluation_id: 'c2'
  },
  window: { since: null, until: null },
  compatible: [entry('c1', '2026-01-01T00:00:00Z'), entry('c2', '2026-02-01T00:00:00Z')],
  exclusions: [],
  arms: [],
  truncated: false,
  paired: {
    reference_arm: 'reference',
    candidate_arm: 'candidate',
    reference_evaluations: ['r1'],
    candidate_evaluations: ['c1', 'c2'],
    cases: [],
    paired_cases: 2
  }
}

function point(label: string, overrides: Partial<OptimizeCurvePoint>): OptimizeCurvePoint {
  return {
    label,
    budget: {},
    is_full_suite: label === 'full_suite',
    feasible: true,
    reasons: [],
    selected_ids: [],
    case_count: 0,
    cost_usd: 0,
    runtime_s: 0,
    detection: { detected: 0, total: 2, rate: 0 },
    missed_regression_ids: [],
    missed_case_ids: [],
    missed: [],
    ...overrides
  }
}

function response(request: OptimizeCurveRequest): OptimizeCurve {
  const points = [
    point('≤ 1 case', {
      selected_ids: ['hours'],
      case_count: 1,
      cost_usd: 0.5,
      runtime_s: null,
      detection: { detected: 1, total: 2, rate: 0.5 },
      missed_regression_ids: ['c2'],
      missed_case_ids: ['refund'],
      missed: [{ comparison_id: 'c2', case_ids: ['refund'], link: 'evaluations/c2' }]
    }),
    point('≤ 0 cases', {
      feasible: false,
      cost_usd: null,
      runtime_s: null,
      reasons: [{ code: 'pins_exceed_budget' }],
      detection: { detected: 0, total: 2, rate: null }
    }),
    point('full_suite', {
      selected_ids: ['hours', 'refund'],
      case_count: 2,
      cost_usd: 2,
      runtime_s: 8,
      detection: { detected: 2, total: 2, rate: 1 }
    })
  ]
  return {
    split_at: request.split_at,
    training: { count: 1, comparison_ids: ['c1'], from: null, to: null },
    heldout: { count: 1, comparison_ids: ['c2'], from: null, to: null },
    points,
    table: points.map(p => ({
      label: p.label,
      feasible: p.feasible,
      case_count: p.case_count,
      cost_usd: p.cost_usd,
      runtime_s: p.runtime_s,
      ...p.detection,
      selected_ids: p.selected_ids,
      missed_regression_ids: p.missed_regression_ids,
      missed_case_ids: p.missed_case_ids,
      reasons: p.reasons.map(r => r.code)
    })),
    request_id: request.request_id,
    constraints: {
      budgets: request.budgets,
      pinned_ids: request.pinned_ids,
      required_tags: request.required_tags
    },
    tuned_on_heldout: request.tuned_on_heldout,
    validation_label: request.tuned_on_heldout
      ? 'Exploratory tuning on held-out results'
      : 'Historical estimate',
    is_independent_validation: false,
    exclusions: [],
    cases: [
      { id: 'hours', tags: ['api'], cost_usd: 0.5, runtime_s: null },
      { id: 'refund', tags: [], cost_usd: 1.5, runtime_s: 8 }
    ],
    truncated: false
  }
}

const compute = async () => {
  fireEvent.click(screen.getByTestId('curve-compute-btn'))
  await screen.findByTestId('curve-results')
}

beforeEach(() => {
  sessionStorage.clear()
  curveMock.mockReset()
  curveMock.mockImplementation(async (body: OptimizeCurveRequest) => response(body))
})

describe('OptimizeCurvePanel', () => {
  it('sends the split and budgets, and keeps chart, table and cases consistent', async () => {
    render(<OptimizeCurvePanel preview={preview} />)
    await compute()
    expect(curveMock).toHaveBeenCalledWith(
      expect.objectContaining({
        split_at: '2026-02-01T00:00:00Z',
        budgets: [{ label: '≤ 1 case', max_cases: 1 }],
        tuned_on_heldout: false
      })
    )
    expect(screen.getByTestId('curve-label')).toHaveTextContent('Historical estimate')
    const row = screen.getByTestId('curve-row-≤ 1 case')
    expect(row).toHaveTextContent('$0.5000')
    expect(row).toHaveTextContent('1 of 2')
    expect(screen.getByTestId('curve-mark-≤ 1 case')).toHaveAccessibleName(
      '≤ 1 case: $0.5000, 50% detected'
    )
    expect(screen.getByTestId('curve-selected')).toHaveTextContent('hours')
    expect(screen.getByTestId('curve-missed')).toHaveTextContent('refund')
    expect(screen.getByRole('link', { name: 'c2' })).toHaveAttribute('href', '#/evals/c2')

    fireEvent.keyDown(screen.getByTestId('curve-mark-full_suite'), { key: 'Enter' })
    expect(screen.getByTestId('curve-selected')).toHaveTextContent('refund')
    expect(within(screen.getByTestId('curve-row-full_suite')).getByRole('button')).toHaveAttribute(
      'aria-pressed',
      'true'
    )
  })

  it('keeps infeasible and unknown points in the table but off the chart', async () => {
    render(<OptimizeCurvePanel preview={preview} />)
    await compute()
    expect(screen.queryByTestId('curve-mark-≤ 0 cases')).not.toBeInTheDocument()
    expect(screen.getByTestId('curve-row-≤ 0 cases')).toHaveTextContent('Infeasible')
    fireEvent.click(screen.getByRole('button', { name: '≤ 0 cases' }))
    expect(screen.getByTestId('curve-detail')).toHaveTextContent('exceed this budget')

    fireEvent.change(screen.getByTestId('curve-axis'), { target: { value: 'runtime_s' } })
    expect(screen.queryByTestId('curve-mark-≤ 1 case')).not.toBeInTheDocument()
    expect(screen.getByTestId('curve-unplotted')).toHaveTextContent('≤ 1 case')
  })

  it('recomputes with a new pin, keeping constraints, and labels it exploratory', async () => {
    render(<OptimizeCurvePanel preview={preview} />)
    await compute()
    fireEvent.click(screen.getByRole('checkbox', { name: 'api' }))
    fireEvent.click(
      within(screen.getByTestId('curve-missed')).getByRole('button', { name: 'Pin refund' })
    )
    expect(screen.getByTestId('curve-outdated')).toBeInTheDocument()
    await compute()
    await waitFor(() =>
      expect(screen.getByTestId('curve-label')).toHaveTextContent('Exploratory tuning')
    )
    expect(curveMock).toHaveBeenLastCalledWith(
      expect.objectContaining({
        pinned_ids: ['refund'],
        required_tags: ['api'],
        budgets: [{ label: '≤ 1 case', max_cases: 1 }],
        split_at: '2026-02-01T00:00:00Z',
        tuned_on_heldout: true
      })
    )
    expect(screen.queryByTestId('curve-outdated')).not.toBeInTheDocument()
  })

  it('stays exploratory after the panel is reopened', async () => {
    const first = render(<OptimizeCurvePanel preview={preview} />)
    await compute()
    first.unmount()
    render(<OptimizeCurvePanel preview={preview} />)
    fireEvent.change(screen.getByTestId('curve-budgets'), { target: { value: '2' } })
    await compute()
    expect(curveMock).toHaveBeenLastCalledWith(expect.objectContaining({ tuned_on_heldout: true }))
  })

  it('drops a response that arrives after a newer request', async () => {
    const pending: Array<() => void> = []
    curveMock.mockImplementation(
      (body: OptimizeCurveRequest) =>
        new Promise(resolve => pending.push(() => resolve(response(body))))
    )
    render(<OptimizeCurvePanel preview={preview} />)
    fireEvent.click(screen.getByTestId('curve-compute-btn'))
    fireEvent.click(screen.getByRole('checkbox', { name: 'refund' }))
    fireEvent.click(screen.getByTestId('curve-compute-btn'))
    await act(async () => pending[1]())
    await act(async () => pending[0]())
    // Had the older, pin-less response won, the results would read as outdated.
    expect(screen.getByTestId('curve-results')).toBeInTheDocument()
    expect(screen.queryByTestId('curve-outdated')).not.toBeInTheDocument()
  })

  it('refuses unreadable budgets and reports a failed request', async () => {
    curveMock.mockRejectedValue(new Error('boom'))
    render(<OptimizeCurvePanel preview={preview} />)
    fireEvent.change(screen.getByTestId('curve-budgets'), { target: { value: '1.5' } })
    expect(screen.getByTestId('curve-compute-btn')).toBeDisabled()
    fireEvent.change(screen.getByTestId('curve-budgets'), { target: { value: '1' } })
    fireEvent.click(screen.getByTestId('curve-compute-btn'))
    await waitFor(() => expect(screen.getByTestId('curve-error')).toHaveTextContent('boom'))
  })

  it('explains when there is nothing to hold out', () => {
    render(
      <OptimizeCurvePanel preview={{ ...preview, compatible: preview.compatible.slice(0, 1) }} />
    )
    expect(screen.getByText(/at least two candidate evaluations/)).toBeInTheDocument()
  })
})
