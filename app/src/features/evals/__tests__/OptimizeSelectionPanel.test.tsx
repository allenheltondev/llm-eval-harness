/**
 * OptimizeSelectionPanel: combined limits, pinned cases and required tags in;
 * selected and omitted cases with reasons and totals out (#117). Unknown cost
 * and runtime read "unknown", never $0.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { OptimizeSelectionCandidate, OptimizeSelectionResult } from '../../../api'

const selectionMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      evaluations: { ...actual.api.evaluations, optimizeSelection: selectionMock }
    }
  }
})

const OptimizeSelectionPanel = (await import('../OptimizeSelectionPanel')).default

const candidates: OptimizeSelectionCandidate[] = [
  { id: 'case-a', tags: ['smoke'], cost_usd: 1.5, runtime_s: 10, detections: ['cmp-1'] },
  {
    id: 'case-b',
    tags: ['smoke', 'billing'],
    cost_usd: 2.5,
    runtime_s: 5,
    detections: ['cmp-1', 'cmp-2']
  },
  { id: 'case-c', tags: ['billing'], cost_usd: null, runtime_s: null, detections: ['cmp-3'] }
]

function result(overrides: Partial<OptimizeSelectionResult> = {}): OptimizeSelectionResult {
  return {
    feasible: true,
    selected_ids: ['case-a', 'case-b'],
    selected: [
      { id: 'case-a', reason: 'pinned', tags: ['smoke'], cost_usd: 1.5, runtime_s: 10 },
      {
        id: 'case-b',
        reason: 'distinct_detections',
        tags: ['smoke', 'billing'],
        cost_usd: 2.5,
        runtime_s: 5,
        new_detections: ['cmp-2']
      }
    ],
    omitted: [{ id: 'case-c', reason: 'unknown_cost' }],
    reasons: [],
    constraints: {
      max_cases: 2,
      max_cost_usd: 5,
      max_runtime_s: 30,
      pinned_ids: ['case-a'],
      required_tags: ['smoke', 'billing']
    },
    totals: {
      cases: 2,
      cost_usd: 4,
      runtime_s: 15,
      unknown_cost_count: 0,
      unknown_runtime_count: 0,
      detections: 2,
      detection_ids: ['cmp-1', 'cmp-2']
    },
    covered_tags: ['billing', 'smoke'],
    heuristic: 'Pinned cases first, then greedy distinct detections; ties by cost, runtime, id.',
    ...overrides
  }
}

beforeEach(() => {
  selectionMock.mockReset()
})

describe('OptimizeSelectionPanel', () => {
  it('sends the limits, pins and required tags, and previews selected and omitted cases', async () => {
    selectionMock.mockResolvedValue(result())
    render(<OptimizeSelectionPanel candidates={candidates} />)
    fireEvent.change(screen.getByTestId('selection-max-cases'), { target: { value: '2' } })
    fireEvent.change(screen.getByTestId('selection-max-cost'), { target: { value: '5' } })
    fireEvent.change(screen.getByTestId('selection-max-runtime'), { target: { value: '30' } })
    fireEvent.change(screen.getByTestId('selection-pinned'), { target: { value: 'case-a' } })
    fireEvent.change(screen.getByTestId('selection-required-tags'), {
      target: { value: 'smoke, billing' }
    })
    fireEvent.click(screen.getByTestId('selection-preview-btn'))
    await waitFor(() => expect(screen.getByTestId('selection-result')).toBeInTheDocument())
    expect(selectionMock).toHaveBeenCalledWith({
      candidates,
      max_cases: 2,
      max_cost_usd: 5,
      max_runtime_s: 30,
      pinned_ids: ['case-a'],
      required_tags: ['smoke', 'billing']
    })
    const totals = screen.getByTestId('selection-totals')
    expect(totals).toHaveTextContent('2 of 3 cases')
    expect(totals).toHaveTextContent('spend $4.00')
    expect(totals).toHaveTextContent('serial runtime 15 s')
    expect(totals).toHaveTextContent('2 distinct detections')
    expect(screen.getByTestId('selection-row-case-a')).toHaveTextContent('pinned')
    expect(screen.getByTestId('selection-row-case-b')).toHaveTextContent('distinct_detections')
    expect(screen.getByTestId('selection-omitted-case-c')).toHaveTextContent('unknown_cost')
    expect(screen.getByTestId('selection-covered-tags')).toHaveTextContent(
      'Covered tags: billing, smoke'
    )
    expect(screen.getByTestId('selection-heuristic')).toHaveTextContent('Pinned cases first')
  })

  it('shows the refusal reasons when the constraints cannot be honored', async () => {
    selectionMock.mockResolvedValue(
      result({
        feasible: false,
        selected_ids: [],
        selected: [],
        omitted: [],
        reasons: [
          {
            code: 'unknown_pin',
            id: 'case-z',
            message: "Pinned case 'case-z' is not among the candidates."
          }
        ],
        constraints: {
          max_cases: null,
          max_cost_usd: null,
          max_runtime_s: null,
          pinned_ids: ['case-z'],
          required_tags: []
        },
        totals: {
          cases: 0,
          cost_usd: 0,
          runtime_s: 0,
          unknown_cost_count: 0,
          unknown_runtime_count: 0,
          detections: 0,
          detection_ids: []
        },
        covered_tags: []
      })
    )
    render(<OptimizeSelectionPanel candidates={candidates} />)
    fireEvent.change(screen.getByTestId('selection-pinned'), { target: { value: 'case-z' } })
    fireEvent.click(screen.getByTestId('selection-preview-btn'))
    await waitFor(() => expect(screen.getByTestId('selection-infeasible')).toBeInTheDocument())
    const infeasible = screen.getByTestId('selection-infeasible')
    expect(infeasible).toHaveTextContent('nothing was selected')
    expect(infeasible).toHaveTextContent('unknown_pin')
    expect(infeasible).toHaveTextContent("Pinned case 'case-z' is not among the candidates.")
    expect(screen.queryByTestId('selection-result')).not.toBeInTheDocument()
  })

  it('treats a zero budget as a feasible empty selection with every case omitted', async () => {
    selectionMock.mockResolvedValue(
      result({
        selected_ids: [],
        selected: [],
        omitted: [
          { id: 'case-a', reason: 'over_budget', limit: 'max_cost_usd' },
          { id: 'case-b', reason: 'over_budget', limit: 'max_cost_usd' },
          { id: 'case-c', reason: 'unknown_cost' }
        ],
        constraints: {
          max_cases: null,
          max_cost_usd: 0,
          max_runtime_s: null,
          pinned_ids: [],
          required_tags: []
        },
        totals: {
          cases: 0,
          cost_usd: 0,
          runtime_s: 0,
          unknown_cost_count: 0,
          unknown_runtime_count: 0,
          detections: 0,
          detection_ids: []
        },
        covered_tags: []
      })
    )
    render(<OptimizeSelectionPanel candidates={candidates} />)
    fireEvent.change(screen.getByTestId('selection-max-cost'), { target: { value: '0' } })
    fireEvent.click(screen.getByTestId('selection-preview-btn'))
    await waitFor(() => expect(screen.getByTestId('selection-result')).toBeInTheDocument())
    expect(selectionMock).toHaveBeenCalledWith({ candidates, max_cost_usd: 0 })
    expect(screen.getByTestId('selection-totals')).toHaveTextContent('0 of 3 cases')
    expect(screen.getByTestId('selection-empty')).toHaveTextContent('No case fits')
    expect(screen.getByTestId('selection-omitted-case-a')).toHaveTextContent(
      'over_budget (max_cost_usd)'
    )
    expect(screen.queryByTestId('selection-infeasible')).not.toBeInTheDocument()
  })

  it('reports unknown cost and runtime as unknown, never free', async () => {
    selectionMock.mockResolvedValue(
      result({
        selected_ids: ['case-c'],
        selected: [
          {
            id: 'case-c',
            reason: 'distinct_detections',
            tags: ['billing'],
            cost_usd: null,
            runtime_s: null
          }
        ],
        omitted: [],
        constraints: {
          max_cases: null,
          max_cost_usd: null,
          max_runtime_s: null,
          pinned_ids: [],
          required_tags: []
        },
        totals: {
          cases: 1,
          cost_usd: null,
          runtime_s: null,
          unknown_cost_count: 1,
          unknown_runtime_count: 1,
          detections: 1,
          detection_ids: ['cmp-3']
        },
        covered_tags: ['billing']
      })
    )
    render(<OptimizeSelectionPanel candidates={candidates} />)
    fireEvent.click(screen.getByTestId('selection-preview-btn'))
    await waitFor(() => expect(screen.getByTestId('selection-totals')).toBeInTheDocument())
    const totals = screen.getByTestId('selection-totals')
    expect(totals).toHaveTextContent('spend unknown (1 unknown)')
    expect(totals).toHaveTextContent('serial runtime unknown (1 unknown)')
    const row = screen.getByTestId('selection-row-case-c')
    expect(row).toHaveTextContent('unknown')
    expect(row).not.toHaveTextContent('$0')
  })

  it('lists ignored malformed candidates and reads empty tags as a dash', async () => {
    selectionMock.mockResolvedValue(
      result({
        selected_ids: ['case-a'],
        selected: [{ id: 'case-a', reason: 'pinned', tags: [], cost_usd: 1.5, runtime_s: 10 }],
        omitted: [],
        constraints: {
          max_cases: null,
          max_cost_usd: null,
          max_runtime_s: null,
          pinned_ids: ['case-a'],
          required_tags: ['smoke']
        },
        totals: {
          cases: 1,
          cost_usd: 1.5,
          runtime_s: 10,
          unknown_cost_count: 0,
          unknown_runtime_count: 0,
          detections: 1,
          detection_ids: ['cmp-1']
        },
        covered_tags: [],
        ignored: [{ index: 0, reason: 'malformed_candidate' }]
      })
    )
    render(<OptimizeSelectionPanel candidates={candidates} />)
    fireEvent.click(screen.getByTestId('selection-preview-btn'))
    await waitFor(() => expect(screen.getByTestId('selection-ignored')).toBeInTheDocument())
    expect(screen.getByTestId('selection-ignored')).toHaveTextContent(
      'Ignored malformed candidates: #0 (malformed_candidate)'
    )
    expect(screen.getByTestId('selection-row-case-a')).toHaveTextContent('—')
    expect(screen.getByTestId('selection-covered-tags')).toHaveTextContent('Covered tags: none')
  })

  it('shows an empty state without candidates and an error state on failure', async () => {
    const { rerender } = render(<OptimizeSelectionPanel candidates={[]} />)
    expect(screen.getByText(/No candidate cases/)).toBeInTheDocument()
    selectionMock.mockRejectedValue(new Error('boom'))
    rerender(<OptimizeSelectionPanel candidates={candidates} />)
    fireEvent.click(screen.getByTestId('selection-preview-btn'))
    await waitFor(() => expect(screen.getByTestId('selection-error')).toHaveTextContent('boom'))
  })
})
