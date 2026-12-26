/**
 * TrajectoryComparePanel: pick two attempts, see identity/outcome/evidence
 * per side, and the flags that block a paired conclusion (#122).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { TrajectoryAnalysis, TrajectoryAttempt, TrajectoryComparison } from '../../api'

const compareMock = vi.fn()
const analysisMock = vi.fn()
const exportMock = vi.fn()

vi.mock('../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      benchmarks: {
        ...actual.api.benchmarks,
        trajectoryCompare: compareMock,
        trajectoryAnalysis: analysisMock,
        trajectoryExport: exportMock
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

beforeEach(() => {
  compareMock.mockReset()
  exportMock.mockReset()
  analysisMock.mockReset()
  analysisMock.mockResolvedValue(analysis())
})

function analysis(overrides: Partial<TrajectoryAnalysis> = {}): TrajectoryAnalysis {
  const read = { id: 'e1', type: 'read', path: 'a.py', status: 'success', duration_ms: 5 }
  const test = {
    id: 'e2',
    type: 'test',
    path: 't.py',
    status: 'failed',
    error: '1 failed',
    summary: 'Ran the tests'
  }
  const row = {
    explanation: 'Why this row.',
    left_filtered_out: false,
    right_filtered_out: false
  }
  return {
    attachments: { left: null, right: null },
    evidence: { left: 'detailed', right: 'detailed' },
    timeline: {
      rows: [
        { ...row, left: read, right: read, match: 'matched' },
        { ...row, left: null, right: test, match: 'right_only' },
        { ...row, left: read, right: null, match: 'left_only', left_filtered_out: true }
      ],
      first_divergence_index: 1,
      jumps: { first_divergence: 1, failures: [1], retries: [2] },
      summary_only: false,
      bounded: { truncated: false, limit: 500, left_total: 2, right_total: 2 },
      explanation: 'Aligned by type and target.'
    },
    metrics: [
      {
        metric: 'distinct_files_read',
        unit: 'files',
        left: 0,
        right: null,
        delta: null,
        coverage: { left: 'partial', right: 'unavailable' },
        source: { left: 'trace', right: 'unavailable' },
        explanation: 'Unavailable on one side.'
      }
    ],
    counts: { left: { filtered: 1, total: 2 }, right: { filtered: 2, total: 2 } },
    ...overrides
  }
}

/** Renders two runs and waits for the analysis below the comparison. */
async function compared() {
  compareMock.mockResolvedValue(comparison())
  const view = render(
    <TrajectoryComparePanel
      initialLeft={{ source: 'run', id: 'run-1' }}
      initialRight={{ source: 'run', id: 'run-2' }}
    />
  )
  fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
  await screen.findByTestId('trajectory-evidence')
  return view
}

const lastRequest = () => analysisMock.mock.calls[analysisMock.mock.calls.length - 1][0]
const button = (name: string) => screen.getByRole('button', { name })

function choose(side: 'left' | 'right', file: File) {
  const input = screen.getByTestId(`trajectory-${side}-trace`).querySelector('input')!
  Object.defineProperty(input, 'files', { configurable: true, value: [file] })
  fireEvent.change(input)
}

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

describe('TrajectoryComparePanel evidence', () => {
  it('jumps between rows and shows their detail', async () => {
    await compared()
    expect(screen.getByTestId('trajectory-divergence')).toHaveTextContent('row 2')
    fireEvent.click(button('Jump to first divergence'))
    expect(screen.getByTestId('trajectory-row-1')).toHaveFocus()
    expect(screen.getByTestId('trajectory-detail')).toHaveTextContent(
      'Right: test · t.py · failed · Ran the tests · 1 failed'
    )
    fireEvent.click(button('Jump to next failure'))
    expect(screen.getByTestId('trajectory-row-1')).toHaveFocus()
    // The retry row's only event is filtered out, so it is not on screen.
    fireEvent.click(button('Jump to next retry'))
    expect(screen.getByRole('alert')).toHaveTextContent('Row 3 is hidden by the filter.')
    fireEvent.click(screen.getByTestId('trajectory-row-0'))
    expect(screen.getByTestId('trajectory-detail')).toHaveTextContent('read · a.py · success · 5 ms')
  })

  it('scrolls the lanes on their own when asked', async () => {
    await compared()
    fireEvent.click(screen.getByRole('checkbox', { name: 'Independent scrolling' }))
    expect(screen.getByRole('list', { name: 'left lane' }).children).toHaveLength(1)
    expect(screen.getByRole('list', { name: 'right lane' }).children).toHaveLength(2)
    fireEvent.click(screen.getByTestId('trajectory-row-1-right'))
    expect(screen.getByTestId('trajectory-detail')).toHaveTextContent('Why this row.')
  })

  it('says what it cannot tell from summaries, and when nothing is left to show', async () => {
    const base = analysis()
    analysisMock.mockResolvedValue(
      analysis({
        timeline: {
          ...base.timeline,
          rows: [],
          summary_only: true,
          first_divergence_index: null,
          jumps: { first_divergence: null, failures: [], retries: [] }
        }
      })
    )
    await compared()
    expect(screen.getByTestId('trajectory-divergence')).toHaveTextContent('cannot be determined')
    expect(button('Jump to first divergence')).toBeDisabled()
    expect(screen.getByText('No events to show.')).toBeInTheDocument()
  })

  it('shows unavailable apart from zero and marks partial coverage', async () => {
    await compared()
    const cells = screen.getByTestId('trajectory-metric-distinct_files_read').children
    expect(cells[1]).toHaveTextContent('0 (partial)')
    expect(cells[2]).toHaveTextContent('unavailable')
  })

  it('applies and resets filters, and swaps the sides', async () => {
    await compared()
    fireEvent.change(screen.getByLabelText('Filter by action type'), {
      target: { value: 'read, edit' }
    })
    fireEvent.change(screen.getByLabelText('Filter by file'), { target: { value: 'a.py' } })
    fireEvent.click(screen.getByRole('checkbox', { name: 'Errors only' }))
    fireEvent.click(button('Apply filter'))
    await waitFor(() =>
      expect(lastRequest()).toMatchObject({
        action_types: ['read', 'edit'],
        file: 'a.py',
        errors_only: true
      })
    )
    fireEvent.click(button('Reset filter'))
    await waitFor(() => expect(lastRequest()).not.toHaveProperty('file'))

    fireEvent.click(button('Swap sides'))
    await waitFor(() => expect(lastRequest().left).toEqual({ source: 'run', id: 'run-2' }))
    expect(screen.getByTestId('trajectory-left-id')).toHaveValue('run-2')
  })

  it('attaches a trace, moves it with its side, and removes it', async () => {
    await compared()
    analysisMock.mockResolvedValue(
      analysis({
        attachments: {
          left: {
            ok: true,
            errors: [],
            warnings: [{ code: 'unverifiable_identifier', message: 'No stack to check.' }],
            event_count: 3,
            evidence_label: 'user-supplied'
          },
          right: null
        }
      })
    )
    choose('left', new File(['{"a":1}'], 'trace.json'))
    await screen.findByText('Attached 3 events (user-supplied).')
    expect(screen.getByText('No stack to check.')).toBeInTheDocument()
    expect(lastRequest().left_trace).toBe('{"a":1}')

    // Comparing the same pair again keeps the attachment.
    fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
    await screen.findByText('trace.json')

    fireEvent.click(button('Swap sides'))
    await waitFor(() => expect(lastRequest().right_trace).toBe('{"a":1}'))
    expect(lastRequest()).not.toHaveProperty('left_trace')

    await screen.findByText('trace.json')
    fireEvent.click(button('Remove right trace'))
    await waitFor(() => expect(lastRequest()).not.toHaveProperty('right_trace'))
  })

  it('drops attachments when a different pair is compared', async () => {
    await compared()
    choose('left', new File(['{}'], 'trace.json'))
    await screen.findByText('trace.json')
    fireEvent.change(screen.getByTestId('trajectory-right-id'), { target: { value: 'run-3' } })
    fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
    await waitFor(() => expect(lastRequest().right.id).toBe('run-3'))
    expect(lastRequest()).not.toHaveProperty('left_trace')
  })

  it('lists why a trace was refused', async () => {
    analysisMock.mockResolvedValue(
      analysis({
        attachments: {
          left: null,
          right: {
            ok: false,
            errors: [{ code: 'malformed_json', message: 'trace is not valid JSON' }],
            warnings: [],
            event_count: 0,
            evidence_label: 'user-supplied'
          }
        }
      })
    )
    await compared()
    choose('right', new File(['{'], 'broken.json'))
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'malformed_json: trace is not valid JSON'
    )
  })

  it('refuses a file that is not JSON by name, or is too large, before sending it', async () => {
    await compared()
    choose('left', new File(['x'], 'notes.txt'))
    expect(screen.getByRole('alert')).toHaveTextContent('Choose a .json trace file.')
    choose('left', new File([' '.repeat(1_048_577)], 'big.json'))
    expect(screen.getByRole('alert')).toHaveTextContent('larger than 1 MiB')
    expect(analysisMock).toHaveBeenCalledTimes(1)
  })

  it('downloads the export the server made', async () => {
    const createObjectURL = vi.fn(() => 'blob:export')
    const revokeObjectURL = vi.fn()
    vi.stubGlobal('URL', Object.assign(URL, { createObjectURL, revokeObjectURL }))
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    exportMock.mockResolvedValue({ filename: 'c.json', media_type: 'application/json', content: '' })
    await compared()

    fireEvent.click(button('Export JSON'))
    await waitFor(() => expect(revokeObjectURL).toHaveBeenCalledWith('blob:export'))
    expect(click).toHaveBeenCalled()
    expect(exportMock.mock.calls[0][0]).toMatchObject({ format: 'json' })

    exportMock.mockRejectedValue(new Error('export refused'))
    fireEvent.click(button('Export HTML'))
    expect(await screen.findByTestId('trajectory-analysis-error')).toHaveTextContent(
      'export refused'
    )
    click.mockRestore()
    vi.unstubAllGlobals()
  })

  it('reports an analysis that fails', async () => {
    compareMock.mockResolvedValue(comparison())
    analysisMock.mockRejectedValue('analysis unavailable')
    render(<TrajectoryComparePanel />)
    fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
    expect(await screen.findByTestId('trajectory-analysis-error')).toHaveTextContent(
      'analysis unavailable'
    )
  })
})
