/**
 * TrajectoryComparePanel: pick two attempts, see identity/outcome/evidence
 * per side, and the flags that block a paired conclusion (#122).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { TraceValidation, TrajectoryAttempt, TrajectoryComparison } from '../../api'

const compareMock = vi.fn()
const exampleMock = vi.fn()
const validateMock = vi.fn()

vi.mock('../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      benchmarks: {
        ...actual.api.benchmarks,
        trajectoryCompare: compareMock,
        traceExample: exampleMock,
        validateTrace: validateMock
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
  exampleMock.mockReset()
  validateMock.mockReset()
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

function validation(overrides: Partial<TraceValidation> = {}): TraceValidation {
  return {
    ok: true,
    errors: [],
    warnings: [],
    trace: {
      format: 'nimbus.trajectory-trace',
      version: 1,
      attempt: { job_id: 'job-1' },
      events: [
        {
          id: 'e1',
          type: 'file_edit',
          path: 'src/a.py',
          status: 'ok',
          duration_ms: 0,
          summary: '<img src=x onerror=alert(1)>'
        }
      ]
    },
    evidence_label: 'user-supplied',
    event_count: 1,
    ...overrides
  }
}

const refusal = () =>
  validation({
    ok: false,
    trace: null,
    event_count: 0,
    errors: [
      { code: 'identity_mismatch', message: 'Not this attempt', path: 'attempt.job_id' },
      { code: 'unsupported_format', message: 'Wrong format' }
    ]
  })

async function compared() {
  compareMock.mockResolvedValue(comparison())
  const view = render(<TrajectoryComparePanel />)
  fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
  await screen.findByTestId('trajectory-result')
  return view
}

const side = (label: 'first' | 'second') =>
  within(screen.getByRole('region', { name: `Coding trace, ${label} attempt` }))

function choose(label: 'first' | 'second', content: BlobPart = '{}', name = 'trace.json') {
  const input = side(label).getByLabelText(/trace for the/)
  fireEvent.change(input, { target: { files: [new File([content], name)] } })
}

describe('TrajectoryComparePanel coding traces', () => {
  it('attaches, labels, previews and removes a trace on one side', async () => {
    validateMock.mockResolvedValue(validation())
    const { container } = await compared()

    choose('first', '{"a":1}')
    await side('first').findByText('User-supplied evidence')

    expect(validateMock).toHaveBeenCalledWith('{"a":1}', comparison().attempts[0])
    expect(side('first').getByText('1 event')).toBeInTheDocument()
    expect(side('first').getByText('src/a.py')).toBeInTheDocument()
    expect(side('first').getByText(/ok · 0 ms · id e1/)).toBeInTheDocument()
    // Shown as text, never as markup.
    expect(side('first').getByText('<img src=x onerror=alert(1)>')).toBeInTheDocument()
    expect(container.querySelector('img')).toBeNull()
    expect(side('second').queryByText('User-supplied evidence')).not.toBeInTheDocument()

    fireEvent.click(side('first').getByRole('button', { name: 'Remove trace' }))
    expect(side('first').queryByText('User-supplied evidence')).not.toBeInTheDocument()
  })

  it('replaces a trace, and keeps it when the replacement is refused', async () => {
    validateMock
      .mockResolvedValueOnce(validation())
      .mockResolvedValueOnce(refusal())
      .mockResolvedValueOnce(
        validation({
          warnings: [{ code: 'unverifiable_identifier', message: 'No stack to check' }],
          trace: {
            format: 'nimbus.trajectory-trace',
            version: 1,
            attempt: {},
            events: Array.from({ length: 101 }, (_, index) => ({ action: `step-${index}` }))
          }
        })
      )
    await compared()
    choose('second')
    await side('second').findByText('src/a.py')

    choose('second', '{}', 'wrong.json')
    await side('second').findByText(/wrong.json was not attached. The earlier trace/)
    expect(side('second').getByText('Not this attempt (attempt.job_id)')).toBeInTheDocument()
    expect(side('second').getByText('Wrong format')).toBeInTheDocument()
    expect(side('second').getByText('src/a.py')).toBeInTheDocument()

    choose('second')
    await side('second').findByText('101 events')
    expect(side('second').queryByText('src/a.py')).not.toBeInTheDocument()
    expect(side('second').getByText('No stack to check')).toBeInTheDocument()
    expect(side('second').getByText(/names no identifiers/)).toBeInTheDocument()
    expect(side('second').queryByText('step-100')).not.toBeInTheDocument()
    fireEvent.click(side('second').getByRole('button', { name: 'Show all 101 events' }))
    expect(side('second').getByText('step-100')).toBeInTheDocument()
  })

  it('refuses oversized and non-UTF-8 files without sending them', async () => {
    await compared()
    choose('first', 'x'.repeat(1048577))
    await side('first').findByText(/larger than 1048576 bytes/)
    choose('first', new Uint8Array([0xff, 0xfe]))
    await side('first').findByText('The trace is not valid UTF-8 JSON')
    expect(validateMock).not.toHaveBeenCalled()
  })

  it('reports a check that could not be made', async () => {
    validateMock.mockRejectedValue(new Error('server unreachable'))
    await compared()
    choose('first')
    await side('first').findByText('server unreachable')
    expect(side('first').queryByText('User-supplied evidence')).not.toBeInTheDocument()
  })

  it('drops traces when the comparison is run again, even one still being checked', async () => {
    let finish: (value: TraceValidation) => void = () => {}
    validateMock
      .mockResolvedValueOnce(validation())
      .mockReturnValueOnce(new Promise<TraceValidation>(resolve => (finish = resolve)))
    await compared()
    choose('first')
    await side('first').findByText('User-supplied evidence')
    choose('second')
    await side('second').findByRole('status')

    fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
    await waitFor(() =>
      expect(side('first').queryByText('User-supplied evidence')).not.toBeInTheDocument()
    )
    await act(async () => finish(validation()))
    expect(screen.queryByText('User-supplied evidence')).not.toBeInTheDocument()
  })

  it('downloads the example trace, and says when it cannot', async () => {
    exampleMock.mockResolvedValueOnce({ version: 1 }).mockRejectedValueOnce(new Error('offline'))
    const create = vi.fn(() => 'blob:example')
    const revoke = vi.fn()
    Object.assign(URL, { createObjectURL: create, revokeObjectURL: revoke })
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    render(<TrajectoryComparePanel />)
    const button = screen.getByRole('button', { name: 'Download an example trace' })

    fireEvent.click(button)
    await waitFor(() => expect(revoke).toHaveBeenCalledWith('blob:example'))
    expect(click).toHaveBeenCalledTimes(1)

    fireEvent.click(button)
    await screen.findByText('offline')
    click.mockRestore()
  })
})
