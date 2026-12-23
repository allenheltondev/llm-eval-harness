/**
 * The Benchmarks tab's compare-attempts card (#122): pick two trials by case,
 * arm and trial, and compare the evidence their jobs recorded.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import type { AttemptComparison, BenchmarkReport } from '../../../api'

const compareMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: { ...actual.api, trajectories: { compare: compareMock } }
  }
})

const { default: CompareAttemptsCard } = await import('../CompareAttemptsCard')
const { report, ran } = await import('./fixtures')

function comparison(): AttemptComparison {
  return {
    attempts: [
      {
        source: 'updraft_job',
        evidence_level: 'step_summary',
        identity: {
          attempt_id: 'stack#job-1',
          task_id: 't-1',
          benchmark_id: 'pilot',
          arm: 'a',
          trial: 1,
          repository: 'acme/app',
          issue: 12,
          kind: 'implement'
        },
        starting_revision: 'a'.repeat(40),
        task_fingerprint: 'b'.repeat(16),
        task_fingerprint_kind: 'issue',
        outcome: { status: 'finished', outcome: 'succeeded', outcome_class: 'success' },
        credited_step: null,
        steps: [],
        usage: null,
        missing_fields: []
      },
      {
        source: 'updraft_job',
        evidence_level: 'step_summary',
        identity: {
          attempt_id: 'stack#job-2',
          task_id: 't-1',
          benchmark_id: 'pilot',
          arm: 'b',
          trial: 1,
          repository: 'acme/app',
          issue: 12,
          kind: 'implement'
        },
        starting_revision: 'a'.repeat(40),
        task_fingerprint: 'b'.repeat(16),
        task_fingerprint_kind: 'issue',
        outcome: { status: 'finished', outcome: 'failed', outcome_class: 'failure' },
        credited_step: null,
        steps: [],
        usage: null,
        missing_fields: []
      }
    ],
    flags: [],
    paired_conclusion: { level: 'outcome_only', allowed: true, reasons: ['Not both detailed.'] }
  }
}

function reportWithTrials(): BenchmarkReport {
  return report({
    arms: ['a', 'b'],
    tasks: [
      {
        task_id: 't-1',
        ran: ran(),
        results: {
          a: { outcome: 'success', id: 'stack#job-1', trial: 1 },
          b: { outcome: 'failure', id: 'stack#job-2', trial: 1 }
        }
      }
    ]
  })
}

beforeEach(() => {
  compareMock.mockReset()
})

describe('CompareAttemptsCard', () => {
  it('says when fewer than two trials carry a job ref', () => {
    render(<CompareAttemptsCard report={report()} />)
    expect(screen.getByTestId('compare-attempts-empty')).toHaveTextContent(
      'At least two finished trials with a job ref are needed'
    )
    expect(screen.queryByTestId('compare-attempts-btn')).not.toBeInTheDocument()
  })

  it('compares the two picked trials and closes the panel', async () => {
    compareMock.mockResolvedValue(comparison())
    render(<CompareAttemptsCard report={reportWithTrials()} />)

    const button = screen.getByTestId('compare-attempts-btn')
    expect(button).toBeDisabled()

    fireEvent.change(screen.getByTestId('compare-attempts-left'), {
      target: { value: 'stack#job-1' }
    })
    expect(button).toBeDisabled()
    fireEvent.change(screen.getByTestId('compare-attempts-right'), {
      target: { value: 'stack#job-2' }
    })
    expect(button).toBeEnabled()

    fireEvent.click(button)
    expect(compareMock).toHaveBeenCalledWith({
      left: { source: 'updraft_job', id: 'stack#job-1' },
      right: { source: 'updraft_job', id: 'stack#job-2' }
    })
    expect(await screen.findByTestId('attempt-compare-view')).toBeInTheDocument()
    expect(screen.getByTestId('paired-conclusion-level')).toHaveTextContent(
      'Outcome-level comparison only'
    )

    fireEvent.click(screen.getByTestId('attempt-compare-close-btn'))
    expect(screen.queryByTestId('attempt-compare-view')).not.toBeInTheDocument()
  })

  it('keeps the button disabled when both sides pick the same trial', () => {
    render(<CompareAttemptsCard report={reportWithTrials()} />)
    fireEvent.change(screen.getByTestId('compare-attempts-left'), {
      target: { value: 'stack#job-1' }
    })
    fireEvent.change(screen.getByTestId('compare-attempts-right'), {
      target: { value: 'stack#job-1' }
    })
    expect(screen.getByTestId('compare-attempts-btn')).toBeDisabled()
  })
})
