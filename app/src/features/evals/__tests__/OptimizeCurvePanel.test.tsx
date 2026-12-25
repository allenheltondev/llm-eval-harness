/**
 * OptimizeCurvePanel: chart, table and selected cases agree, pins recompute
 * with the other constraints, tuning is labelled and stale answers are dropped
 * (#119).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { OptimizeCurve, OptimizeCurvePoint, OptimizeCurveRequest } from '../../../api'
import type { TuningMemory } from '../OptimizeCurvePanel'

const curveMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: { ...actual.api, evaluations: { ...actual.api.evaluations, optimizeCurve: curveMock } }
  }
})

const OptimizeCurvePanel = (await import('../OptimizeCurvePanel')).default

function point(label: string, overrides: Partial<OptimizeCurvePoint> = {}): OptimizeCurvePoint {
  return {
    label,
    kind: 'budget',
    budget: {},
    feasible: true,
    reasons: [],
    selected_ids: ['a'],
    case_count: 1,
    cost_usd: 0.1,
    runtime_s: 1,
    detection: { detected: 1, total: 2, rate: 0.5 },
    missed_regression_ids: ['eval-missed'],
    missed_case_ids: ['b'],
    ...overrides
  }
}

function response(request: OptimizeCurveRequest, label = 'server label'): OptimizeCurve {
  const points = [
    point('max 1 cases'),
    point('tiny', {
      feasible: false,
      reasons: [{ code: 'unknown_pin', message: 'A pinned case is not in the suite.' }],
      selected_ids: [],
      case_count: 0,
      cost_usd: null,
      runtime_s: null,
      detection: { detected: 0, total: 0, rate: null },
      missed_regression_ids: [],
      missed_case_ids: []
    }),
    point('full_suite', {
      kind: 'full_suite',
      selected_ids: ['a', 'b'],
      case_count: 2,
      cost_usd: 0.3,
      runtime_s: null,
      detection: { detected: 2, total: 2, rate: 1 },
      missed_regression_ids: [],
      missed_case_ids: []
    })
  ]
  const side = { count: 1, comparison_ids: [], from: null, to: null }
  return {
    split_at: request.split_at,
    training: side,
    heldout: side,
    points,
    table: points,
    request_id: request.request_id,
    constraints: { budgets: request.budgets, pinned_ids: [], required_tags: [] },
    validation_label: label,
    is_independent_validation: false,
    exclusions: [{ evaluation_id: 'eval-x', reason: 'no_paired_outcomes' }],
    cases: [],
    truncated: false
  }
}

function renderPanel(tuning: TuningMemory = new Map()) {
  return render(
    <OptimizeCurvePanel
      suiteName="support"
      referenceArm="reference"
      candidateArm="candidate"
      since={null}
      until={null}
      caseIds={['a', 'b']}
      tuning={tuning}
    />
  )
}

function type(testId: string, value: string) {
  fireEvent.change(screen.getByTestId(testId), { target: { value } })
}

function compute() {
  fireEvent.click(screen.getByTestId('curve-compute'))
}

const sent = (call: number) => curveMock.mock.calls[call]![0] as OptimizeCurveRequest

beforeEach(() => {
  curveMock.mockReset()
  curveMock.mockImplementation(async (request: OptimizeCurveRequest) => response(request))
})

describe('OptimizeCurvePanel', () => {
  it('shows the same points in the chart, the table and the selected cases', async () => {
    renderPanel()
    type('curve-split', '2026-06-01')
    compute()
    await screen.findByTestId('curve-result')

    expect(sent(0)).toMatchObject({
      split_at: '2026-06-01T00:00:00.000Z',
      budgets: [{ max_cases: 1 }],
      tuned_on_heldout: false
    })
    expect(screen.getByRole('table', { name: 'Savings curve points' })).toBeInTheDocument()
    expect(screen.getByTestId('curve-row-max 1 cases')).toHaveTextContent(
      '$0.10001.0 s1 of 2 (50%)1'
    )
    expect(screen.getByTestId('curve-row-tiny')).toHaveTextContent('Infeasible: A pinned case')
    expect(screen.queryByTestId('curve-point-tiny')).not.toBeInTheDocument()
    expect(screen.getByTestId('curve-selected-cases')).toHaveTextContent('Cases run: a')
    expect(screen.getByRole('link', { name: 'eval-missed' })).toHaveAttribute(
      'href',
      '#/evals/eval-missed'
    )

    fireEvent.keyDown(screen.getByTestId('curve-point-full_suite'), { key: 'Enter' })
    expect(screen.getByTestId('curve-selected-cases')).toHaveTextContent('Cases run: a, b')
    expect(screen.getByRole('button', { name: 'full_suite' })).toHaveAttribute(
      'aria-pressed',
      'true'
    )
    fireEvent.keyDown(screen.getByTestId('curve-point-max 1 cases'), { key: 'Tab' })
    expect(screen.getByTestId('curve-selected-cases')).toHaveTextContent('Cases run: a, b')
    fireEvent.click(screen.getByTestId('curve-point-max 1 cases'))
    expect(screen.getByTestId('curve-selected-cases')).toHaveTextContent('Cases run: a')

    // The full suite's runtime is unknown, so it is named rather than drawn at zero.
    type('curve-metric', 'runtime_s')
    expect(screen.queryByTestId('curve-point-full_suite')).not.toBeInTheDocument()
    expect(screen.getByText(/Not plotted .*full_suite/)).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'tiny' }))
    expect(screen.getByTestId('curve-detail')).toHaveTextContent(
      'A pinned case is not in the suite'
    )
  })

  it('recomputes with a new pin, keeps constraints and labels it as tuning', async () => {
    const tuning: TuningMemory = new Map()
    renderPanel(tuning)
    type('curve-split', '2026-06-01')
    type('curve-limit', 'max_cost_usd')
    type('curve-values', '0.1, 0.2, 0.2')
    type('curve-tags', 'billing, ')
    compute()
    await screen.findByTestId('curve-result')

    fireEvent.click(screen.getByRole('button', { name: 'Pin b' }))
    expect(screen.getByTestId('curve-outdated')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Unpin b' })).toBeInTheDocument()
    compute()
    await waitFor(() => expect(screen.queryByTestId('curve-outdated')).not.toBeInTheDocument())

    expect(sent(1)).toMatchObject({
      split_at: sent(0).split_at,
      budgets: [{ max_cost_usd: 0.1 }, { max_cost_usd: 0.2 }],
      required_tags: ['billing'],
      pinned_ids: ['b'],
      tuned_on_heldout: true
    })
    // Undoing the pin does not undo having seen the held-out results.
    fireEvent.click(screen.getByRole('checkbox', { name: 'b' }))
    compute()
    await waitFor(() => expect(curveMock).toHaveBeenCalledTimes(3))
    expect(sent(2).tuned_on_heldout).toBe(true)
  })

  it('drops answers and failures that a newer request has replaced', async () => {
    const answers: Array<{ answer: () => void; fail: () => void }> = []
    curveMock.mockImplementation(
      (request: OptimizeCurveRequest) =>
        new Promise((resolve, reject) => {
          answers.push({
            answer: () => resolve(response(request, `answer ${request.request_id}`)),
            fail: () => reject(new Error('old failure'))
          })
        })
    )
    const tuning: TuningMemory = new Map()
    renderPanel(tuning)
    type('curve-split', '2026-06-01')
    compute()
    compute()
    compute()
    await act(async () => answers[2]!.answer())
    await act(async () => answers[0]!.answer())
    await act(async () => answers[1]!.fail())
    expect(screen.getByTestId('curve-label')).toHaveTextContent('answer 3')
    expect(screen.queryByTestId('curve-error')).not.toBeInTheDocument()
  })

  it('ignores an answer that arrives after the panel is gone', async () => {
    let answer = () => {}
    curveMock.mockImplementation(
      (request: OptimizeCurveRequest) =>
        new Promise(resolve => {
          answer = () => resolve(response(request))
        })
    )
    const tuning: TuningMemory = new Map()
    const { unmount } = renderPanel(tuning)
    type('curve-split', '2026-06-01')
    compute()
    unmount()
    await act(async () => answer())
    // Never shown, so it cannot make a later result count as tuning.
    expect(tuning.size).toBe(0)
  })

  it('reports bad budgets and failed requests', async () => {
    renderPanel()
    type('curve-split', '2026-06-01')
    for (const [limit, values, message] of [
      ['max_cases', '1.5', 'whole numbers'],
      ['max_cost_usd', '', 'at least one'],
      ['max_runtime_s', '-1', 'numbers, 0 or more'],
      ['max_cases', Array.from({ length: 21 }, (_, i) => i).join(','), 'at most 20']
    ] as const) {
      type('curve-limit', limit)
      type('curve-values', values)
      compute()
      expect(screen.getByTestId('curve-error')).toHaveTextContent(message)
    }
    expect(curveMock).not.toHaveBeenCalled()

    curveMock.mockRejectedValueOnce(new Error('boom'))
    type('curve-values', '1')
    compute()
    await waitFor(() => expect(screen.getByTestId('curve-error')).toHaveTextContent('boom'))
  })
})
