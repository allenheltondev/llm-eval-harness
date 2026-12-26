/**
 * TrajectoryComparePanel: pick two attempts, see identity/outcome/evidence
 * per side, and the flags that block a paired conclusion (#122).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { TrajectoryAnalysis, TrajectoryAttempt, TrajectoryComparison } from '../../api'

const compareMock = vi.fn()
const analyzeMock = vi.fn()

vi.mock('../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      benchmarks: {
        ...actual.api.benchmarks,
        trajectoryCompare: compareMock,
        trajectoryAnalyze: analyzeMock
      }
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

function analysis(overrides: Partial<TrajectoryAnalysis> = {}): TrajectoryAnalysis {
  const event = { id: 'e1', type: 'read', path: 'a.py', status: 'success' }
  return {
    attachments: { left: null, right: null },
    lanes: {
      rows: [
        { left: event, right: event, match: 'matched', ambiguous: false, explanation: 'Same.' },
        { left: event, right: null, match: 'left_only', ambiguous: false, explanation: 'Extra.' }
      ],
      jumps: { first_divergence: 1, failures: [], retries: [] },
      explanation: 'Actions aligned.'
    },
    counts: { left: { filtered: 2, total: 2 }, right: { filtered: 1, total: 1 } },
    action_types: ['read'],
    metrics: [
      { metric: 'tool_errors', unit: 'errors', left: 0, right: null, delta: null, explanation: '' }
    ],
    exports: { json: '{}', html: '<html></html>' },
    ...overrides
  }
}

const attached = (ok: boolean) => ({
  ok,
  errors: ok ? [] : [{ code: 'malformed_json', message: 'trace is not valid JSON' }],
  warnings: [],
  evidence_label: 'user-supplied',
  events: ok ? [{ id: 'e1', type: 'read' }] : []
})

async function compareRuns() {
  compareMock.mockResolvedValue(comparison())
  render(
    <TrajectoryComparePanel
      initialLeft={{ source: 'run', id: 'run-1' }}
      initialRight={{ source: 'run', id: 'run-2' }}
    />
  )
  fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
  await waitFor(() => expect(screen.getByTestId('trajectory-counts')).toBeInTheDocument())
}

function choose(side: 'left' | 'right', name: string) {
  // jsdom's File has no `text()`; browsers' do.
  const file = Object.assign(new File(['{}'], name), { text: async () => '{}' })
  fireEvent.change(screen.getByTestId(`trajectory-${side}-trace`), { target: { files: [file] } })
}

beforeEach(() => {
  compareMock.mockReset()
  analyzeMock.mockReset()
  analyzeMock.mockResolvedValue(analysis())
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

  it('shows an error state when the comparison cannot be loaded', async () => {
    compareMock.mockRejectedValue(new Error('agent jobs unavailable'))
    render(<TrajectoryComparePanel />)
    fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
    await waitFor(() =>
      expect(screen.getByTestId('trajectory-error')).toHaveTextContent('agent jobs unavailable')
    )
  })
})

describe('TrajectoryComparePanel evidence (#127)', () => {
  it('shows unknown apart from zero, and jumps focus to the divergence', async () => {
    await compareRuns()
    const cells = screen.getByTestId('trajectory-metric-tool_errors').querySelectorAll('td')
    expect(cells[1]).toHaveTextContent('0')
    expect(cells[2]).toHaveTextContent('unavailable')
    fireEvent.click(screen.getByRole('button', { name: 'Jump to first divergence' }))
    expect(screen.getByRole('button', { name: 'Event detail row 2: left_only' })).toHaveFocus()
    expect(screen.getByTestId('trajectory-event-detail')).toHaveTextContent('Extra.')
  })

  it('keeps the earlier trace when a replacement is refused', async () => {
    await compareRuns()
    analyzeMock.mockResolvedValue(analysis({ attachments: { left: attached(true), right: null } }))
    choose('left', 'good.json')
    await waitFor(() => expect(screen.getByText(/good\.json: 1 validated/)).toBeInTheDocument())

    analyzeMock.mockResolvedValue(analysis({ attachments: { left: attached(false), right: null } }))
    choose('left', 'broken.json')
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('malformed_json'))
    expect(screen.getByText(/good\.json: 1 validated/)).toBeInTheDocument()
  })

  it('sends both traces when the second is chosen before the first is answered', async () => {
    await compareRuns()
    analyzeMock.mockResolvedValue(
      analysis({ attachments: { left: attached(true), right: attached(true) } })
    )
    choose('left', 'left.json')
    choose('right', 'right.json')
    await waitFor(() =>
      expect(analyzeMock).toHaveBeenLastCalledWith(
        expect.objectContaining({ left_trace: '{}', right_trace: '{}' })
      )
    )
  })

  it('swaps the selections and their traces together', async () => {
    await compareRuns()
    analyzeMock.mockResolvedValue(analysis({ attachments: { left: attached(true), right: null } }))
    choose('left', 'mine.json')
    await waitFor(() => expect(screen.getByText(/mine\.json/)).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: 'Swap sides' }))
    await waitFor(() =>
      expect(analyzeMock).toHaveBeenLastCalledWith(
        expect.objectContaining({
          left_id: 'run-2',
          right_id: 'run-1',
          left_trace: undefined,
          right_trace: '{}'
        })
      )
    )
  })
})
