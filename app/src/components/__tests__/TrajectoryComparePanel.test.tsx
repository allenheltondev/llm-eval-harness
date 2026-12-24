/**
 * TrajectoryComparePanel: pick two attempts, see identity/outcome/evidence
 * per side, and the flags that block a paired conclusion (#122); attach,
 * preview, replace and remove a user-supplied coding trace per side (#123).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { TrajectoryAttempt, TrajectoryComparison, TrajectoryTraceValidation } from '../../api'

const compareMock = vi.fn()
const validateTraceMock = vi.fn()
const exampleTraceMock = vi.fn()

vi.mock('../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      benchmarks: {
        ...actual.api.benchmarks,
        trajectoryCompare: compareMock,
        trajectoryTraceValidate: validateTraceMock,
        trajectoryTraceExample: exampleTraceMock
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
  validateTraceMock.mockReset()
  exampleTraceMock.mockReset()
})

function validation(overrides: Partial<TrajectoryTraceValidation> = {}): TrajectoryTraceValidation {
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
          id: 'ev-1',
          type: 'tool_call',
          target: 'read_file',
          path: 'src/app.py',
          status: 'ok',
          duration_ms: 12,
          summary: 'Read src/app.py.'
        }
      ]
    },
    evidence_label: 'user-supplied',
    event_count: 1,
    ...overrides
  }
}

function traceFile(text: string): File {
  return { text: () => Promise.resolve(text) } as unknown as File
}

async function renderCompared() {
  compareMock.mockResolvedValue(comparison())
  render(<TrajectoryComparePanel />)
  fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
  await waitFor(() => expect(screen.getByTestId('trajectory-result')).toBeInTheDocument())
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

  it('attaches a trace to a side, checked against that attempt, and previews it', async () => {
    validateTraceMock.mockResolvedValue(validation())
    await renderCompared()
    fireEvent.change(screen.getByTestId('trajectory-trace-input-left'), {
      target: { files: [traceFile('{"format": "nimbus.trajectory-trace"}')] }
    })
    await waitFor(() =>
      expect(screen.getByTestId('trajectory-trace-preview-left')).toBeInTheDocument()
    )
    // The file text goes to the server as data, with the left attempt's identifiers.
    expect(validateTraceMock).toHaveBeenCalledWith({
      trace: '{"format": "nimbus.trajectory-trace"}',
      attempt: {
        job_id: 'job-1',
        stack: 'prod',
        case_id: 'case-115',
        trial: 2,
        revision: 'a'.repeat(40)
      }
    })
    const preview = screen.getByTestId('trajectory-trace-preview-left')
    expect(preview).toHaveTextContent('1 validated events')
    expect(preview).toHaveTextContent('user-supplied')
    expect(preview).toHaveTextContent('read_file')
    expect(preview).toHaveTextContent('src/app.py')
    expect(screen.getByTestId('trajectory-trace-label-left')).toHaveTextContent('user-supplied')
    // The other side is untouched.
    expect(screen.queryByTestId('trajectory-trace-preview-right')).not.toBeInTheDocument()
  })

  it('shows the refusal when a trace is invalid and attaches nothing', async () => {
    validateTraceMock.mockResolvedValue(
      validation({
        ok: false,
        trace: null,
        errors: [{ code: 'identity_mismatch', message: "The trace's job_id does not match." }]
      })
    )
    await renderCompared()
    fireEvent.change(screen.getByTestId('trajectory-trace-input-right'), {
      target: { files: [traceFile('{}')] }
    })
    await waitFor(() =>
      expect(screen.getByTestId('trajectory-trace-error-right')).toHaveTextContent(
        'does not match'
      )
    )
    expect(screen.queryByTestId('trajectory-trace-preview-right')).not.toBeInTheDocument()
  })

  it('replaces and removes an attachment', async () => {
    validateTraceMock.mockResolvedValue(validation())
    await renderCompared()
    fireEvent.change(screen.getByTestId('trajectory-trace-input-left'), {
      target: { files: [traceFile('{}')] }
    })
    await waitFor(() =>
      expect(screen.getByTestId('trajectory-trace-preview-left')).toBeInTheDocument()
    )
    // Replace: the picker offers it once an attachment exists.
    expect(screen.getByText('Replace trace')).toBeInTheDocument()
    validateTraceMock.mockResolvedValue(
      validation({
        trace: {
          format: 'nimbus.trajectory-trace',
          version: 1,
          attempt: {},
          events: [{ id: 'ev-9', action: 'run_tests', status: 'ok' }]
        },
        event_count: 1
      })
    )
    fireEvent.change(screen.getByTestId('trajectory-trace-input-left'), {
      target: { files: [traceFile('{"events": []}')] }
    })
    await waitFor(() =>
      expect(screen.getByTestId('trajectory-trace-preview-left')).toHaveTextContent('run_tests')
    )
    // Remove: the preview and the attachment clear.
    fireEvent.click(screen.getByTestId('trajectory-trace-remove-left'))
    await waitFor(() =>
      expect(screen.queryByTestId('trajectory-trace-preview-left')).not.toBeInTheDocument()
    )
    expect(
      within(screen.getByTestId('trajectory-trace-left')).getByText('Attach trace')
    ).toBeInTheDocument()
  })

  it('shows the warnings the validation returned with the attachment', async () => {
    validateTraceMock.mockResolvedValue(
      validation({
        warnings: [
          {
            code: 'unverifiable_identifier',
            message: 'The attempt records no stack to check the trace against.'
          }
        ]
      })
    )
    await renderCompared()
    fireEvent.change(screen.getByTestId('trajectory-trace-input-left'), {
      target: { files: [traceFile('{}')] }
    })
    await waitFor(() =>
      expect(screen.getByTestId('trajectory-trace-preview-left')).toHaveTextContent(
        'records no stack'
      )
    )
  })

  it('downloads the example trace', async () => {
    exampleTraceMock.mockResolvedValue({
      format: 'nimbus.trajectory-trace',
      version: 1,
      attempt: {},
      events: [{ id: 'ev-1', type: 'tool_call' }]
    })
    await renderCompared()
    fireEvent.click(screen.getAllByTestId('trajectory-trace-example')[0])
    await waitFor(() => expect(exampleTraceMock).toHaveBeenCalled())
  })

  it('clears attachments when a new comparison runs', async () => {
    validateTraceMock.mockResolvedValue(validation())
    await renderCompared()
    fireEvent.change(screen.getByTestId('trajectory-trace-input-left'), {
      target: { files: [traceFile('{}')] }
    })
    await waitFor(() =>
      expect(screen.getByTestId('trajectory-trace-preview-left')).toBeInTheDocument()
    )
    fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
    await waitFor(() =>
      expect(screen.queryByTestId('trajectory-trace-preview-left')).not.toBeInTheDocument()
    )
  })
})
