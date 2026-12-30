/**
 * OptimizePanel: preview compatible history, show exclusions with reasons,
 * and pair two arms (#115).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { OptimizeHistoryPreview } from '../../../api'

const optimizeMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      evaluations: { ...actual.api.evaluations, optimizeHistory: optimizeMock }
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

  it('offers a backtest of the previewed history for two different arms (#118)', async () => {
    optimizeMock.mockResolvedValue(preview())
    render(<OptimizePanel suiteNames={['support']} />)
    expect(screen.queryByTestId('optimize-backtest')).not.toBeInTheDocument()
    fireEvent.click(screen.getByTestId('optimize-preview-btn'))
    const backtest = await screen.findByTestId('optimize-backtest')
    // The server lists the arms by name, so these are the ones it picked to start with.
    expect(backtest).toHaveTextContent(
      'Each reference evaluation is compared with the nearest candidate one'
    )
    fireEvent.change(screen.getByTestId('backtest-max_cases'), { target: { value: '2' } })

    // Swapped, it is another question, so it starts afresh.
    fireEvent.change(screen.getByTestId('optimize-reference'), { target: { value: 'reference' } })
    expect(screen.queryByTestId('optimize-backtest')).not.toBeInTheDocument()
    fireEvent.change(screen.getByTestId('optimize-candidate'), { target: { value: 'candidate' } })
    expect(screen.getByTestId('optimize-backtest')).toHaveTextContent(
      'Each candidate evaluation is compared with the nearest reference one'
    )
    expect(screen.getByTestId('backtest-max_cases')).toHaveValue(null)
  })

  it('has nothing to backtest with a single arm', async () => {
    optimizeMock.mockResolvedValue(
      preview({ arms: [{ arm: 'reference', evaluations: ['eval-ref'], count: 1 }] })
    )
    render(<OptimizePanel suiteNames={['support']} />)
    fireEvent.click(screen.getByTestId('optimize-preview-btn'))
    await waitFor(() => expect(screen.getByTestId('optimize-preview')).toBeInTheDocument())
    expect(screen.queryByTestId('optimize-backtest')).not.toBeInTheDocument()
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
