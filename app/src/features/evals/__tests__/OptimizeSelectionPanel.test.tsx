/**
 * OptimizeSelectionPanel: budget controls (case count, spend, serial
 * runtime), pinned cases and required tags, and a selected+omitted preview
 * with reasons and totals (#117).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { OptimizeSelectionResult } from '../../../api'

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

const candidates = [
  { id: 'hours', tags: ['billing'], cost_usd: 0.1, runtime_s: 2, detections: ['cmp-1'] },
  { id: 'refund', tags: ['billing'], cost_usd: 0.4, runtime_s: 1, detections: ['cmp-1'] },
  { id: 'login', tags: ['auth'], cost_usd: 0.2, runtime_s: 3, detections: ['cmp-2'] }
]

function result(overrides: Partial<OptimizeSelectionResult> = {}): OptimizeSelectionResult {
  return {
    feasible: true,
    selected_ids: ['hours', 'login'],
    selected: [
      {
        id: 'hours',
        reason: 'required_tag',
        tags: ['billing'],
        cost_usd: 0.1,
        runtime_s: 2,
        covers: ['billing']
      },
      {
        id: 'login',
        reason: 'distinct_detections',
        tags: ['auth'],
        cost_usd: 0.2,
        runtime_s: 3,
        new_detections: ['cmp-2']
      }
    ],
    omitted: [{ id: 'refund', reason: 'no_new_detections' }],
    reasons: [],
    constraints: {
      max_cases: null,
      max_cost_usd: 1,
      max_runtime_s: null,
      pinned_ids: [],
      required_tags: ['billing']
    },
    totals: {
      cases: 2,
      cost_usd: 0.30000000000000004,
      runtime_s: 5,
      unknown_cost_count: 0,
      unknown_runtime_count: 0,
      detections: 2,
      omitted: 1
    },
    covered_tags: ['billing'],
    heuristic: 'Greedy set cover over distinct regression detections.',
    ...overrides
  }
}

beforeEach(() => {
  selectionMock.mockReset()
})

describe('OptimizeSelectionPanel', () => {
  it('sends the controls and previews selected and omitted cases with totals', async () => {
    selectionMock.mockResolvedValue(result())
    render(<OptimizeSelectionPanel candidates={candidates} />)

    fireEvent.change(screen.getByTestId('selection-max-cost'), { target: { value: '1' } })
    fireEvent.change(screen.getByTestId('selection-required-tags'), {
      target: { value: 'billing' }
    })
    fireEvent.click(screen.getByTestId('selection-preview-btn'))

    await waitFor(() => expect(screen.getByTestId('selection-preview')).toBeInTheDocument())
    expect(selectionMock).toHaveBeenCalledWith({
      candidates,
      max_cost_usd: 1,
      required_tags: ['billing']
    })
    expect(screen.getByTestId('selection-totals')).toHaveTextContent('2 cases selected')
    expect(screen.getByTestId('selection-totals')).toHaveTextContent('estimated spend')
    expect(screen.getByTestId('selection-selected-hours')).toHaveTextContent('required tag coverage')
    expect(screen.getByTestId('selection-selected-login')).toHaveTextContent('distinct detections')
    expect(screen.getByTestId('selection-omitted-refund')).toHaveTextContent(
      'no new detections (already covered)'
    )
    expect(screen.getByTestId('selection-heuristic')).toHaveTextContent('Greedy set cover')
  })

  it('shows refusal reasons when no selection fits', async () => {
    selectionMock.mockResolvedValue(
      result({
        feasible: false,
        selected_ids: [],
        selected: [],
        omitted: [],
        reasons: [
          { code: 'unknown_pin', message: 'Pinned case(s) not among the candidates: ghost.' }
        ],
        totals: {
          cases: 0,
          cost_usd: 0,
          runtime_s: 0,
          unknown_cost_count: 0,
          unknown_runtime_count: 0,
          detections: 0,
          omitted: 0
        },
        covered_tags: []
      })
    )
    render(<OptimizeSelectionPanel candidates={candidates} />)
    fireEvent.change(screen.getByTestId('selection-pinned'), { target: { value: 'ghost' } })
    fireEvent.click(screen.getByTestId('selection-preview-btn'))

    await waitFor(() => expect(screen.getByTestId('selection-infeasible')).toBeInTheDocument())
    expect(screen.getByTestId('selection-reason-unknown_pin')).toHaveTextContent(
      'Pinned case(s) not among the candidates: ghost.'
    )
  })

  it('shows an empty state with no candidates and an error state on failure', async () => {
    const { rerender } = render(<OptimizeSelectionPanel candidates={[]} />)
    expect(screen.getByText(/No candidate cases/)).toBeInTheDocument()

    selectionMock.mockRejectedValue(new Error('boom'))
    rerender(<OptimizeSelectionPanel candidates={candidates} />)
    fireEvent.click(screen.getByTestId('selection-preview-btn'))
    await waitFor(() => expect(screen.getByTestId('selection-error')).toHaveTextContent('boom'))
  })
})
