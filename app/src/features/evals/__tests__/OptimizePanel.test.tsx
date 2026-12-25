/**
 * OptimizePanel: preview compatible history, show exclusions with reasons,
 * and pair two arms (#115).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { OptimizeHistoryPreview, OptimizeReliability } from '../../../api'

const optimizeMock = vi.fn()
const reliabilityMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      evaluations: {
        ...actual.api.evaluations,
        optimizeHistory: optimizeMock,
        optimizeReliability: reliabilityMock
      }
    }
  }
})

function reliability(overrides: Partial<OptimizeReliability> = {}): OptimizeReliability {
  return {
    cases: [
      {
        id: 'refund',
        tags: [],
        category: null,
        critical: false,
        evidence: {
          comparisons: 1,
          paired: 1,
          reference: 1,
          candidate: 1,
          errors: 0,
          missing: 0,
          low_evidence: true
        },
        pass_rate: {
          reference: { passed: 1, denominator: 1, rate: 1 },
          candidate: { passed: 0, denominator: 1, rate: 0 }
        },
        arm_difference: -1,
        repeat_disagreement: { disagreements: 0, observations: 0, rate: null },
        cost: { total: null, mean: null, denominator: 0, missing: 1 },
        duration: { total: null, mean: null, denominator: 0, missing: 1 },
        regressions: {
          caught: 1,
          unique: 1,
          comparison_ids: ['eval-ref vs eval-cand'],
          unique_comparison_ids: ['eval-ref vs eval-cand']
        },
        failure_patterns: []
      }
    ],
    overlap: [],
    exclusions: [],
    sort: { by: 'id', descending: false },
    totals: { cases: 1, comparisons: 1, excluded: 0, regressions: 1 },
    source: null,
    reference_arm: 'reference',
    candidate_arm: 'candidate',
    truncated: false,
    ...overrides
  }
}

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
  reliabilityMock.mockReset()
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

  it('shows the case reliability table once arms are paired, and re-sorts on request', async () => {
    optimizeMock.mockResolvedValueOnce(preview()).mockResolvedValueOnce(
      preview({
        paired: {
          reference_arm: 'reference',
          candidate_arm: 'candidate',
          reference_evaluations: ['eval-ref'],
          candidate_evaluations: ['eval-cand'],
          cases: [],
          paired_cases: 1
        }
      })
    )
    reliabilityMock
      .mockResolvedValueOnce(reliability())
      .mockResolvedValueOnce(reliability({ sort: { by: 'candidate_pass_rate', descending: true } }))
    render(<OptimizePanel suiteNames={['support']} />)
    fireEvent.click(screen.getByTestId('optimize-preview-btn'))
    await waitFor(() => expect(screen.getByTestId('optimize-paired-btn')).toBeInTheDocument())
    fireEvent.click(screen.getByTestId('optimize-paired-btn'))
    await waitFor(() => expect(screen.getByTestId('reliability-table')).toBeInTheDocument())
    // The preview lists the candidate arm first, so it is the default reference.
    expect(reliabilityMock).toHaveBeenLastCalledWith({
      suite_name: 'support',
      reference_arm: 'candidate',
      candidate_arm: 'reference',
      sort_by: 'id',
      descending: false
    })
    fireEvent.click(screen.getByTestId('reliability-sort-candidate_pass_rate'))
    await waitFor(() => expect(reliabilityMock).toHaveBeenCalledTimes(2))
    expect(reliabilityMock).toHaveBeenLastCalledWith(
      expect.objectContaining({ sort_by: 'candidate_pass_rate', descending: true })
    )
    expect(screen.getByTestId('optimize-paired-summary')).toBeInTheDocument()
  })

  it('keeps the paired summary when the reliability request fails', async () => {
    optimizeMock.mockResolvedValueOnce(preview()).mockResolvedValueOnce(
      preview({
        paired: {
          reference_arm: 'reference',
          candidate_arm: 'candidate',
          reference_evaluations: ['eval-ref'],
          candidate_evaluations: ['eval-cand'],
          cases: [],
          paired_cases: 1
        }
      })
    )
    reliabilityMock.mockRejectedValueOnce(new Error('reliability boom'))
    render(<OptimizePanel suiteNames={['support']} />)
    fireEvent.click(screen.getByTestId('optimize-preview-btn'))
    await waitFor(() => expect(screen.getByTestId('optimize-paired-btn')).toBeInTheDocument())
    fireEvent.click(screen.getByTestId('optimize-paired-btn'))
    await waitFor(() =>
      expect(screen.getByTestId('optimize-reliability-error')).toHaveTextContent('reliability boom')
    )
    expect(screen.getByTestId('optimize-paired-summary')).toBeInTheDocument()
    expect(screen.queryByTestId('reliability')).not.toBeInTheDocument()
    expect(screen.queryByTestId('optimize-error')).not.toBeInTheDocument()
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
