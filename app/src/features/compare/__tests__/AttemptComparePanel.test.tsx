/**
 * The attempt-comparison panel (#122): fetches the comparison for two attempt
 * refs and renders it, with loading, error and refusal states.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import type { AttemptComparison } from '../../../api'

const compareMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: { ...actual.api, trajectories: { compare: compareMock } }
  }
})

const { ApiError } = await import('../../../api')
const { default: AttemptComparePanel } = await import('../AttemptComparePanel')

const LEFT = { source: 'native_run', id: 'run-1' } as const
const RIGHT = { source: 'native_run', id: 'run-2' } as const

function comparison(): AttemptComparison {
  return {
    attempts: [
      {
        source: 'native_run',
        evidence_level: 'detailed',
        identity: {
          attempt_id: 'run-1',
          task_id: 'case-1',
          benchmark_id: null,
          arm: 'model-a',
          trial: null,
          repository: null,
          issue: null,
          kind: null
        },
        starting_revision: null,
        task_fingerprint: null,
        task_fingerprint_kind: null,
        outcome: { status: 'completed', outcome_class: 'success' },
        credited_step: null,
        steps: [],
        usage: null,
        missing_fields: []
      },
      {
        source: 'native_run',
        evidence_level: 'detailed',
        identity: {
          attempt_id: 'run-2',
          task_id: 'case-1',
          benchmark_id: null,
          arm: 'model-b',
          trial: null,
          repository: null,
          issue: null,
          kind: null
        },
        starting_revision: null,
        task_fingerprint: null,
        task_fingerprint_kind: null,
        outcome: { status: 'completed', outcome_class: 'success' },
        credited_step: null,
        steps: [],
        usage: null,
        missing_fields: []
      }
    ],
    flags: [],
    paired_conclusion: { level: 'detailed', allowed: true, reasons: [] }
  }
}

beforeEach(() => {
  compareMock.mockReset()
})

describe('AttemptComparePanel', () => {
  it('loads the comparison for the two refs and renders it', async () => {
    compareMock.mockResolvedValue(comparison())
    render(<AttemptComparePanel left={LEFT} right={RIGHT} />)

    expect(screen.getByTestId('attempt-compare-loading')).toBeInTheDocument()
    expect(await screen.findByTestId('attempt-compare-view')).toBeInTheDocument()
    expect(compareMock).toHaveBeenCalledWith({ left: LEFT, right: RIGHT })
    expect(screen.getByTestId('paired-conclusion-level')).toHaveTextContent(
      'Detailed comparison allowed'
    )
  })

  it('shows the server refusal message when a side is restricted', async () => {
    compareMock.mockRejectedValue(
      new ApiError('The left attempt is not available to you', {
        code: 'trajectory_restricted',
        status: 403
      })
    )
    render(<AttemptComparePanel left={LEFT} right={RIGHT} />)

    expect(await screen.findByTestId('attempt-compare-error')).toHaveTextContent(
      'The left attempt is not available to you'
    )
    expect(screen.queryByTestId('attempt-compare-view')).not.toBeInTheDocument()
  })

  it('shows a generic message for a non-Error failure', async () => {
    compareMock.mockRejectedValue('nope')
    render(<AttemptComparePanel left={LEFT} right={RIGHT} />)

    expect(await screen.findByTestId('attempt-compare-error')).toHaveTextContent(
      'The comparison could not be loaded'
    )
  })

  it('refetches when a ref changes, and closes through the view', async () => {
    compareMock.mockResolvedValue(comparison())
    const onClose = vi.fn()
    const { rerender } = render(
      <AttemptComparePanel left={LEFT} right={RIGHT} onClose={onClose} />
    )
    expect(await screen.findByTestId('attempt-compare-view')).toBeInTheDocument()
    expect(compareMock).toHaveBeenCalledTimes(1)

    rerender(
      <AttemptComparePanel
        left={LEFT}
        right={{ source: 'native_run', id: 'run-3' }}
        onClose={onClose}
      />
    )
    expect(await screen.findByTestId('attempt-compare-view')).toBeInTheDocument()
    expect(compareMock).toHaveBeenCalledTimes(2)
    expect(compareMock).toHaveBeenLastCalledWith({
      left: LEFT,
      right: { source: 'native_run', id: 'run-3' }
    })

    fireEvent.click(screen.getByTestId('attempt-compare-close-btn'))
    expect(onClose).toHaveBeenCalledTimes(1)
  })
})
