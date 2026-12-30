/**
 * OptimizePanel: preview compatible history, show exclusions with reasons,
 * and pair two arms (#115).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { OptimizeHistoryPreview } from '../../../api'

const optimizeMock = vi.fn()
const backtestMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      evaluations: {
        ...actual.api.evaluations,
        optimizeHistory: optimizeMock,
        optimizeBacktest: backtestMock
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

beforeEach(() => {
  optimizeMock.mockReset()
  backtestMock.mockReset()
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

  it('offers a backtest of the previewed history once two different arms are picked', async () => {
    const window = { since: '2026-10-01T00:00:00+00:00', until: null }
    optimizeMock.mockResolvedValue(preview({ window }))
    backtestMock.mockReturnValue(new Promise(() => {}))
    render(<OptimizePanel suiteNames={['support', 'billing']} />)
    fireEvent.click(screen.getByTestId('optimize-preview-btn'))
    await waitFor(() => expect(screen.getByTestId('optimize-backtest')).toBeInTheDocument())

    // The form above can move on; the backtest is of the history on screen.
    fireEvent.change(screen.getByTestId('optimize-suite'), { target: { value: 'billing' } })
    fireEvent.change(screen.getByLabelText('Case limit'), { target: { value: '3' } })
    fireEvent.click(screen.getByTestId('optimize-backtest-run'))
    expect(backtestMock).toHaveBeenCalledWith(
      expect.objectContaining({
        suite_name: 'support',
        reference_arm: 'candidate',
        candidate_arm: 'reference',
        since: window.since,
        max_cases: 3
      })
    )
    expect(screen.getByTestId('optimize-backtest-run')).toBeDisabled()

    fireEvent.change(screen.getByTestId('optimize-candidate'), { target: { value: 'candidate' } })
    expect(screen.queryByTestId('optimize-backtest')).not.toBeInTheDocument()
    fireEvent.change(screen.getByTestId('optimize-reference'), { target: { value: 'reference' } })
    // Another pair of arms is another backtest: nothing of the last one is left.
    expect(screen.getByTestId('optimize-backtest-run')).toBeEnabled()
    expect(screen.getByLabelText('Case limit')).toHaveValue(null)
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
