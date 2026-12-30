/**
 * TrajectoryComparePanel: pick two attempts, see identity/outcome/evidence
 * per side, and the flags that block a paired conclusion (#122).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { TrajectoryAlignment, TrajectoryAttempt, TrajectoryComparison } from '../../api'

const compareMock = vi.fn()

vi.mock('../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      benchmarks: { ...actual.api.benchmarks, trajectoryCompare: compareMock }
    }
  }
})

const TrajectoryComparePanel = (await import('../TrajectoryComparePanel')).default

function attempt(overrides: Partial<TrajectoryAttempt> = {}): TrajectoryAttempt {
  return {
    source: 'updraft_job',
    evidence_level: 'step_summary',
    identity: {
      attempt_id: 'prod#job-1',
      task_id: 'case-115',
      benchmark_id: 'bench-1',
      arm: 'kiro-ergo',
      trial: 2,
      repository: 'owner/repo',
      issue: 115,
      kind: 'implement'
    },
    starting_revision: 'a'.repeat(40),
    task_fingerprint: '0123456789abcdef',
    outcome: {
      status: 'finished',
      outcome_class: 'success',
      verification_passed: true,
      error: null
    },
    credited_step: {
      index: 1,
      source_id: 'step-impl',
      kind: 'implement',
      agent: 'coder',
      model: 'ergo',
      effort: 'high'
    },
    steps: [
      {
        index: 0,
        kind: 'review',
        source_id: 'step-review',
        model: 'review-model',
        credited: false,
        missing_fields: ['effort']
      },
      {
        index: 1,
        kind: 'implement',
        source_id: 'step-impl',
        model: 'ergo',
        credited: true,
        missing_fields: []
      }
    ],
    usage: { cost_usd: 0.52 },
    missing_fields: [],
    ...overrides
  }
}

function comparison(overrides: Partial<TrajectoryComparison> = {}): TrajectoryComparison {
  return {
    attempts: [
      attempt(),
      attempt({
        identity: { ...attempt().identity, attempt_id: 'prod#job-2', arm: 'claude', trial: 1 }
      })
    ],
    flags: [],
    paired_conclusion: { level: 'outcome_only', allowed: true, reasons: [] },
    ...overrides
  }
}

/** Two step summaries, the second with a revision the first did not need. */
const ALIGNMENT: TrajectoryAlignment = {
  rows: [
    {
      left: { kind: 'implement' },
      right: { kind: 'implement' },
      match: 'matched',
      key: ['implement', null],
      ambiguous: false,
      failed: [],
      retried: [],
      explanation: 'The same kind of step, once on each side.'
    },
    {
      left: null,
      right: { kind: 'revision' },
      match: 'right_only',
      key: ['revision', null],
      ambiguous: false,
      failed: [],
      retried: [],
      explanation: 'Only on the right: the left has no such step.'
    }
  ],
  first_divergence_index: 1,
  jumps: { first_divergence: 1, failures: [], retries: [] },
  lanes: { left: { total: 1, matched: 1 }, right: { total: 2, matched: 1 } },
  summary_only: true,
  comparable: true,
  bounded: { truncated: false, limit: 500, left_total: 1, right_total: 2 },
  explanation: 'Step-level view.'
}

beforeEach(() => {
  compareMock.mockReset()
})

describe('TrajectoryComparePanel', () => {
  it('compares benchmark attempts by case, arm and trial', async () => {
    compareMock.mockResolvedValue(comparison())
    render(
      <TrajectoryComparePanel
        initialLeft={{
          source: 'benchmark',
          benchmarkId: 'bench-1',
          caseId: 'case-115',
          arm: 'kiro-ergo',
          trial: '2'
        }}
        initialRight={{
          source: 'benchmark',
          benchmarkId: 'bench-1',
          caseId: 'case-115',
          arm: 'claude',
          trial: '1'
        }}
      />
    )
    fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
    await waitFor(() => expect(screen.getByTestId('trajectory-result')).toBeInTheDocument())
    expect(compareMock).toHaveBeenCalledWith({
      left_source: 'benchmark',
      left_benchmark_id: 'bench-1',
      left_case_id: 'case-115',
      left_arm: 'kiro-ergo',
      left_trial: 2,
      right_source: 'benchmark',
      right_benchmark_id: 'bench-1',
      right_case_id: 'case-115',
      right_arm: 'claude',
      right_trial: 1
    })
    expect(screen.getByTestId('trajectory-conclusion')).toHaveTextContent('outcome only')
    expect(screen.getAllByText(/credited/)).not.toHaveLength(0)
    expect(screen.getByText(/kiro-ergo · trial 2/)).toBeInTheDocument()
  })

  it('shows flags and refuses a paired conclusion for mismatched inputs', async () => {
    compareMock.mockResolvedValue(
      comparison({
        flags: [
          {
            code: 'different_task',
            severity: 'mismatch',
            message: 'The attempts are not of the same task.'
          }
        ],
        paired_conclusion: { level: 'none', allowed: false, reasons: ['different task'] }
      })
    )
    render(
      <TrajectoryComparePanel
        initialLeft={{ source: 'run', id: 'run-1' }}
        initialRight={{ source: 'run', id: 'run-2' }}
      />
    )
    fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
    await waitFor(() =>
      expect(screen.getByTestId('trajectory-conclusion')).toHaveTextContent('No paired conclusion')
    )
    expect(screen.getByText(/not of the same task/)).toBeInTheDocument()
  })

  it('shows the two timelines aligned, each lane named by its arm and trial', async () => {
    compareMock.mockResolvedValue(comparison({ alignment: ALIGNMENT }))
    render(<TrajectoryComparePanel />)
    fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
    const timeline = within(await screen.findByTestId('trajectory-timeline'))
    expect(timeline.getByRole('heading', { name: /^Left: kiro-ergo · trial 2 / })).toBeVisible()
    expect(timeline.getByRole('heading', { name: /^Right: claude · trial 1 / })).toBeVisible()
    expect(timeline.getByRole('button', { name: /^Right 2 revision right only/ })).toBeVisible()
  })

  it('names a lane by its attempt when no arm was recorded, and starts each pair afresh', async () => {
    const pair = (ids: Array<string | null>) =>
      comparison({
        alignment: ALIGNMENT,
        attempts: ids.map(attempt_id =>
          attempt({ identity: { ...attempt().identity, attempt_id, arm: null, trial: null } })
        ) as TrajectoryComparison['attempts']
      })
    compareMock.mockResolvedValueOnce(pair(['prod#job-1', null]))
    render(<TrajectoryComparePanel />)
    fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
    expect(await screen.findByRole('heading', { name: /^Left: prod#job-1 / })).toBeVisible()
    expect(screen.getByRole('heading', { name: /^Right: unknown attempt / })).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: /^Right 2 revision/ }))
    expect(screen.getByTestId('timeline-detail')).toBeVisible()

    compareMock.mockResolvedValueOnce(pair(['prod#job-3', 'prod#job-4']))
    fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
    expect(await screen.findByRole('heading', { name: /^Left: prod#job-3 / })).toBeVisible()
    expect(screen.queryByTestId('timeline-detail')).not.toBeInTheDocument()
  })

  it('leaves the timeline out when the server sends none', async () => {
    compareMock.mockResolvedValue(comparison())
    render(<TrajectoryComparePanel />)
    fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
    expect(await screen.findByTestId('trajectory-result')).toBeInTheDocument()
    expect(screen.queryByTestId('trajectory-timeline')).not.toBeInTheDocument()
  })

  it('shows an error state when the comparison cannot be loaded', async () => {
    compareMock.mockRejectedValue(new Error('agent jobs unavailable'))
    render(<TrajectoryComparePanel />)
    fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
    await waitFor(() =>
      expect(screen.getByTestId('trajectory-error')).toHaveTextContent('agent jobs unavailable')
    )
  })
})
