/**
 * OptimizePanel: preview compatible history, show exclusions with reasons,
 * and pair two arms (#115), then offer a budgeted selection from it (#117).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { OptimizeHistoryPreview } from '../../../api'

const optimizeMock = vi.fn()
const selectMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      evaluations: {
        ...actual.api.evaluations,
        optimizeHistory: optimizeMock,
        optimizeSelection: selectMock
      }
    }
  }
})

const OptimizePanel = (await import('../OptimizePanel')).default

function preview(overrides: Partial<OptimizeHistoryPreview> = {}): OptimizeHistoryPreview {
  return {
    source: {
      suite_name: 'support',
      definition_fingerprint: 'abc',
      case_ids: ['hours', 'refund'],
      pass_threshold: 0.7,
      rubric_fingerprint: 'def',
      canonical_evaluation_id: 'eval-cand'
    },
    window: { since: null, until: null },
    compatible: [
      {
        evaluation_id: 'eval-ref',
        ts: '2026-11-01T00:00:00Z',
        arm: 'reference',
        status: 'completed',
        repeats: 2,
        cases: [],
        counts: { passed: 1, failed: 1, error: 0, missing: 0 }
      },
      {
        evaluation_id: 'eval-cand',
        ts: '2026-12-01T00:00:00Z',
        arm: 'candidate',
        status: 'completed',
        repeats: 2,
        cases: [],
        counts: { passed: 2, failed: 0, error: 0, missing: 0 }
      }
    ],
    exclusions: [
      {
        evaluation_id: 'eval-old',
        reason: 'incompatible_case_definition',
        message: 'Case definitions differ from the source suite on: refund.'
      },
      {
        evaluation_id: null,
        reason: 'restricted',
        message: 'Recorded by another user; its history is not shown.'
      }
    ],
    arms: [
      { arm: 'candidate', evaluations: ['eval-cand'], count: 1 },
      { arm: 'reference', evaluations: ['eval-ref'], count: 1 }
    ],
    truncated: false,
    ...overrides
  }
}

const PAIRED: OptimizeHistoryPreview['paired'] = {
  reference_arm: 'candidate',
  candidate_arm: 'reference',
  reference_evaluations: ['eval-cand'],
  candidate_evaluations: ['eval-ref'],
  cases: [],
  paired_cases: 2
}

beforeEach(() => {
  optimizeMock.mockReset()
  selectMock.mockReset()
})

describe('OptimizePanel', () => {
  it('previews compatible history and explains exclusions', async () => {
    optimizeMock.mockResolvedValue(preview())
    render(<OptimizePanel suiteNames={['support']} />)
    fireEvent.click(screen.getByTestId('optimize-preview-btn'))
    await waitFor(() => expect(screen.getByTestId('optimize-preview')).toBeInTheDocument())
    expect(optimizeMock).toHaveBeenCalledWith({ suite_name: 'support' })
    expect(screen.getByText(/2 compatible evaluations/)).toBeInTheDocument()
    expect(screen.getByText(/Case definitions differ/)).toBeInTheDocument()
    expect(screen.getByText(/another user/)).toBeInTheDocument()
  })

  it('pairs the selected arms', async () => {
    optimizeMock.mockResolvedValueOnce(preview()).mockResolvedValueOnce(
      preview({
        paired: {
          reference_arm: 'candidate',
          candidate_arm: 'reference',
          reference_evaluations: ['eval-cand'],
          candidate_evaluations: ['eval-ref'],
          cases: [],
          paired_cases: 2
        }
      })
    )
    render(<OptimizePanel suiteNames={['support']} />)
    fireEvent.click(screen.getByTestId('optimize-preview-btn'))
    await waitFor(() => expect(screen.getByTestId('optimize-paired-btn')).toBeInTheDocument())
    fireEvent.click(screen.getByTestId('optimize-paired-btn'))
    await waitFor(() =>
      expect(screen.getByTestId('optimize-paired-summary')).toHaveTextContent('2 of 0 cases')
    )
    expect(optimizeMock).toHaveBeenLastCalledWith({
      suite_name: 'support',
      reference_arm: 'candidate',
      candidate_arm: 'reference'
    })
  })

  it('selects a smaller suite from exactly the paired history it shows', async () => {
    const source = {
      ...preview().source!,
      cases: [
        { id: 'hours', tags: ['ui'], critical: false },
        { id: 'refund', tags: [], critical: true }
      ]
    }
    optimizeMock
      .mockResolvedValueOnce(preview({ source }))
      .mockResolvedValueOnce(preview({ source, paired: PAIRED }))
    selectMock.mockReturnValue(new Promise(() => {}))
    render(<OptimizePanel suiteNames={['support']} execution="cloud" />)
    fireEvent.change(screen.getByTestId('optimize-since'), { target: { value: '2026-11-01' } })
    fireEvent.click(screen.getByTestId('optimize-preview-btn'))
    await waitFor(() => expect(screen.getByTestId('optimize-paired-btn')).toBeInTheDocument())
    // Regressions are between two arms, so there is nothing to select from before a pair.
    expect(screen.queryByTestId('optimize-selection')).not.toBeInTheDocument()

    fireEvent.click(screen.getByTestId('optimize-paired-btn'))
    await waitFor(() => expect(screen.getByTestId('optimize-selection')).toBeInTheDocument())
    // The window moves on after the pair was read: the selection keeps to what is on screen.
    fireEvent.change(screen.getByTestId('optimize-since'), { target: { value: '2026-12-01' } })
    fireEvent.click(screen.getByRole('checkbox', { name: 'ui' }))
    fireEvent.click(screen.getByTestId('optimize-select-btn'))

    expect(selectMock).toHaveBeenCalledWith(
      expect.objectContaining({
        ...optimizeMock.mock.lastCall![0],
        since: new Date('2026-11-01').toISOString(),
        reference_arm: 'candidate',
        candidate_arm: 'reference',
        execution: 'cloud',
        required_tags: ['ui']
      })
    )
  })

  it('still offers cases to pin from a server that does not label them', async () => {
    optimizeMock.mockResolvedValueOnce(preview()).mockResolvedValueOnce(preview({ paired: PAIRED }))
    render(<OptimizePanel suiteNames={['support']} />)
    fireEvent.click(screen.getByTestId('optimize-preview-btn'))
    await waitFor(() => expect(screen.getByTestId('optimize-paired-btn')).toBeInTheDocument())
    fireEvent.click(screen.getByTestId('optimize-paired-btn'))
    await waitFor(() => expect(screen.getByTestId('optimize-pins')).toBeInTheDocument())

    expect(screen.getAllByRole('checkbox').map(box => box.parentElement?.textContent)).toEqual([
      'hours',
      'refund'
    ])
  })

  it('shows an empty state with no suites and an error state on failure', async () => {
    const { rerender } = render(<OptimizePanel suiteNames={[]} />)
    expect(screen.getByText(/No suites in this history/)).toBeInTheDocument()
    optimizeMock.mockRejectedValue(new Error('boom'))
    rerender(<OptimizePanel suiteNames={['support']} />)
    fireEvent.click(screen.getByTestId('optimize-preview-btn'))
    await waitFor(() => expect(screen.getByTestId('optimize-error')).toHaveTextContent('boom'))
  })
})
