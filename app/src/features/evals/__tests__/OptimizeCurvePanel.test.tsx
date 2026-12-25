/**
 * The savings curve: chart, table and selected cases agree, pins recompute
 * under the same constraints, and stale responses are refused (#119).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { SavingsCurve, SavingsCurveParams, SavingsPoint } from '../../../api'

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

function point(label: string, overrides: Partial<SavingsPoint> = {}): SavingsPoint {
  return {
    label,
    budget: {},
    feasible: true,
    reasons: [],
    selected_ids: ['a'],
    case_count: 1,
    cost_usd: 0.5,
    runtime_s: 2,
    detection: { detected: 1, total: 2, rate: 0.5 },
    missed_regression_ids: ['eval-9'],
    missed_case_ids: ['b'],
    missed: [{ comparison_id: 'eval-9', case_ids: ['b'], link: 'evaluations/eval-9' }],
    ...overrides
  }
}

function curve(body: SavingsCurveParams, first = '≤1 cases'): SavingsCurve {
  const points = [
    point(first),
    point('≤0 cases', {
      feasible: false,
      reasons: [
        { code: 'pins_exceed_budget', message: 'pinned cases exceed the budget', case_id: 'b' },
        { code: 'uncoverable_tag', message: 'no case carries the required tag', tag: 'x' }
      ],
      selected_ids: [],
      case_count: 0,
      cost_usd: null,
      runtime_s: null,
      detection: { detected: 0, total: 2, rate: null },
      missed_regression_ids: [],
      missed_case_ids: [],
      missed: []
    }),
    point('full_suite', {
      selected_ids: ['a', 'b'],
      case_count: 2,
      cost_usd: 1.5,
      runtime_s: null,
      detection: { detected: 2, total: 2, rate: 1 },
      missed_regression_ids: [],
      missed_case_ids: [],
      missed: []
    })
  ]
  const side = { count: 1, comparison_ids: ['x'], from: null, to: null }
  return {
    split_at: '2026-02-01T00:00:00+00:00',
    training: side,
    heldout: side,
    points,
    table: points.map(p => ({
      ...p,
      detected: p.detection.detected,
      total: p.detection.total,
      detection_rate: p.detection.rate
    })),
    request_id: body.request_id,
    constraints: {
      budgets: body.budgets,
      pinned_ids: body.pinned_ids,
      required_tags: body.required_tags
    },
    validation_label: body.tuned_on_heldout ? 'Exploratory tuning' : 'Historical estimate',
    is_independent_validation: false,
    exclusions: [
      { evaluation_id: null, reason: 'restricted' },
      { evaluation_id: 'eval-0', reason: 'no_reference_before' }
    ],
    truncated: true
  }
}

const props = {
  suiteName: 'support',
  caseIds: ['a', 'b'],
  referenceArm: 'ref',
  candidateArm: 'cand',
  since: '',
  until: ''
}

const input = (testId: string, value: string) =>
  fireEvent.change(screen.getByTestId(testId), { target: { value } })
const compute = () => fireEvent.click(screen.getByTestId('curve-compute'))
const lastBody = () => curveMock.mock.lastCall![0] as SavingsCurveParams

beforeEach(() => {
  curveMock.mockReset()
  curveMock.mockImplementation(async (body: SavingsCurveParams) => curve(body))
})

describe('OptimizeCurvePanel', () => {
  it('plots, tables and inspects the same points, then pins and recomputes', async () => {
    render(<OptimizeCurvePanel {...props} views={new Map()} />)
    expect(screen.getByTestId('curve-compute')).toBeDisabled()
    input('curve-split', '2026-02-01')
    input('curve-cost-budgets', '0.5')
    input('curve-runtime-budgets', '3')
    input('curve-tags', 'faq')
    compute()
    await screen.findByTestId('curve-result')
    expect(lastBody().budgets).toEqual([
      { max_cases: 1 },
      { max_cases: 2 },
      { max_cost_usd: 0.5 },
      { max_runtime_s: 3 }
    ])
    expect(lastBody().tuned_on_heldout).toBe(false)

    // The infeasible point is in the table, not on the chart.
    const chart = screen.getByTestId('curve-chart')
    expect(within(chart).getAllByRole('button')).toHaveLength(2)
    expect(screen.getByTestId('curve-row-≤0 cases')).toHaveTextContent('Infeasible: pinned cases')
    expect(screen.getByTestId('curve-row-≤1 cases')).toHaveTextContent('1/2 (50%)')

    const mark = within(chart).getByRole('button', { name: /≤1 cases: \$0.5000/ })
    fireEvent.keyDown(mark, { key: 'Tab' })
    expect(screen.queryByTestId('curve-detail')).not.toBeInTheDocument()
    fireEvent.keyDown(mark, { key: 'Enter' })
    const detail = screen.getByTestId('curve-detail')
    expect(detail).toHaveTextContent('Selected cases: a')
    expect(within(detail).getByRole('link', { name: 'eval-9' })).toHaveAttribute(
      'href',
      '#/evals/eval-9'
    )

    fireEvent.click(within(detail).getByRole('button', { name: /^Pin b/ }))
    expect(screen.getByTestId('curve-outdated')).toBeInTheDocument()
    compute()
    await waitFor(() =>
      expect(screen.getByTestId('curve-validation')).toHaveTextContent('Exploratory')
    )
    expect(lastBody()).toMatchObject({
      pinned_ids: ['b'],
      required_tags: ['faq'],
      split_at: '2026-02-01',
      tuned_on_heldout: true
    })
    expect(screen.getByTestId('curve-detail')).toHaveTextContent('≤1 cases')

    fireEvent.click(screen.getByRole('button', { name: 'Full suite' }))
    expect(screen.getByTestId('curve-detail')).toHaveTextContent('No held-out regressions missed')
    fireEvent.click(screen.getByRole('button', { name: '≤0 cases' }))
    expect(screen.getByTestId('curve-detail')).toHaveTextContent('(x)')

    input('curve-axis', 'runtime_s')
    fireEvent.click(within(chart).getByRole('button', { name: /≤1 cases: 2 s/ }))
    expect(within(chart).getAllByRole('button')).toHaveLength(1)
  })

  it('ignores a response a newer request superseded', async () => {
    const pending: Array<() => void> = []
    curveMock.mockImplementation(
      (body: SavingsCurveParams) =>
        new Promise(resolve => {
          pending.push(() => resolve(curve(body, `answer ${body.request_id}`)))
        })
    )
    render(<OptimizeCurvePanel {...props} views={new Map()} />)
    input('curve-split', '2026-02-01')
    compute()
    compute()
    pending[1]()
    await screen.findByTestId('curve-row-answer 2')
    pending[0]()
    await Promise.resolve()
    expect(screen.queryByTestId('curve-row-answer 1')).not.toBeInTheDocument()
    expect(screen.getByTestId('curve-row-answer 2')).toBeInTheDocument()
  })

  it('hides results for other arms and reports errors and bad budgets', async () => {
    const views = new Map()
    const { rerender } = render(
      <OptimizeCurvePanel
        {...props}
        since="2026-01-01"
        until="2026-03-01"
        execution="cloud"
        views={views}
      />
    )
    input('curve-split', '2026-02-01')
    compute()
    await screen.findByTestId('curve-result')
    expect(lastBody()).toMatchObject({ execution: 'cloud', since: '2026-01-01T00:00:00.000Z' })

    rerender(<OptimizeCurvePanel {...props} candidateArm="other" views={views} />)
    expect(screen.queryByTestId('curve-result')).not.toBeInTheDocument()

    curveMock.mockRejectedValueOnce(new Error('boom'))
    compute()
    expect(await screen.findByTestId('curve-error')).toHaveTextContent('boom')

    input('curve-case-budgets', '1.5')
    expect(screen.getByText(/case budgets must be whole/)).toBeInTheDocument()
    expect(screen.getByTestId('curve-compute')).toBeDisabled()
  })
})
