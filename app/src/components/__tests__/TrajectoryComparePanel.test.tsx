/**
 * TrajectoryComparePanel: pick two attempts, see identity/outcome/evidence
 * per side, and the flags that block a paired conclusion (#122).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { TrajectoryAttempt, TrajectoryComparison } from '../../api'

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

  it('renders the metrics table when the server sends one', async () => {
    compareMock.mockResolvedValue(
      comparison({
        metrics: {
          rows: [
            {
              metric: 'tool_calls',
              unit: 'calls',
              left: null,
              right: 4,
              delta: null,
              delta_percent: null,
              source: { left: 'unavailable', right: 'steps' },
              coverage: { left: 'unavailable', right: 'full' },
              explanation: 'Tool calls is unavailable on the left side.'
            }
          ],
          action_mapping: {},
          usage_aliases: {},
          path_normalization: [],
          notes: []
        }
      })
    )
    render(<TrajectoryComparePanel />)
    fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
    await waitFor(() => expect(screen.getByTestId('trajectory-metrics')).toBeInTheDocument())
    expect(screen.getByTestId('metric-tool_calls')).toHaveTextContent('Unavailable')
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

describe('TrajectoryComparePanel trace attachment', () => {
  const file = (body: string) => new File([body], 't.json', { type: 'application/json' })
  const good = JSON.stringify({
    format: 'nimbus.trajectory-trace',
    version: 1,
    events: [{ type: 'edit_file', path: 'a.py', summary: 'did it', output: 'RAW' }]
  })

  it('previews, replaces and removes a trace with a user-supplied label', async () => {
    render(<TrajectoryComparePanel />)
    fireEvent.change(screen.getByTestId('trace-left-file'), { target: { files: [file(good)] } })
    const preview = await screen.findByTestId('trace-left-preview')
    expect(preview).toHaveTextContent('User-supplied evidence')
    expect(preview).toHaveTextContent('edit_file')
    expect(preview).not.toHaveTextContent('RAW')
    fireEvent.change(screen.getByTestId('trace-left-file'), { target: { files: [file('{')] } })
    await screen.findByTestId('trace-left-error')
    expect(screen.getByTestId('trace-left-preview')).toBeInTheDocument()
    fireEvent.click(screen.getByTestId('trace-left-remove'))
    expect(screen.queryByTestId('trace-left-preview')).toBeNull()
    expect(screen.getByTestId('trace-example-btn')).toBeInTheDocument()
  })
})
