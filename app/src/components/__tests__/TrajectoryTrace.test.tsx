/**
 * TrajectoryTrace: attach a user's trace to a compared attempt, preview it,
 * replace or remove it (#123).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { TrajectoryAttempt, TrajectoryTraceCheck, TrajectoryTraceEvent } from '../../api'

const checkMock = vi.fn()
const exampleMock = vi.fn()
const compareMock = vi.fn()

vi.mock('../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      benchmarks: {
        ...actual.api.benchmarks,
        trajectoryCompare: compareMock,
        checkTrajectoryTrace: checkMock,
        exampleTrajectoryTrace: exampleMock
      }
    }
  }
})

const TrajectoryTrace = (await import('../TrajectoryTrace')).default
const { ExampleTraceDownload, MAX_TRACE_BYTES } = await import('../TrajectoryTrace')
const TrajectoryComparePanel = (await import('../TrajectoryComparePanel')).default

function attempt(id = 'prod#job-1'): TrajectoryAttempt {
  return {
    source: 'updraft_job',
    evidence_level: 'step_summary',
    identity: {
      attempt_id: id,
      task_id: 'case-1',
      benchmark_id: 'bench-1',
      arm: 'claude',
      trial: 2,
      repository: 'owner/repo',
      issue: 1,
      kind: 'implement'
    },
    starting_revision: 'a'.repeat(40),
    task_fingerprint: null,
    outcome: { status: 'finished', outcome_class: 'success', verification_passed: true, error: null },
    credited_step: null,
    steps: [],
    usage: null,
    missing_fields: []
  }
}

function accepted(events: TrajectoryTraceEvent[], warning?: string): TrajectoryTraceCheck {
  const warnings = warning
    ? [{ code: 'unverifiable_identifier', message: warning, path: 'attempt.stack' }]
    : []
  return {
    ok: true,
    errors: [],
    warnings,
    attachment: {
      evidence_label: 'user-supplied',
      source: 'browser_attachment',
      side: 'left',
      trace: { format: 'nimbus.trajectory-trace', version: 1, attempt: {}, events },
      event_count: events.length,
      warnings
    }
  }
}

const refused: TrajectoryTraceCheck = {
  ok: false,
  errors: [
    {
      code: 'identity_mismatch',
      message: "The trace's trial does not match the selected attempt",
      path: 'attempt.trial'
    }
  ],
  warnings: [],
  attachment: null
}

function pick(name = 'trace.json', contents = '{}', side = 'left') {
  const file = new File([contents], name, { type: 'application/json' })
  fireEvent.change(screen.getByTestId(`trajectory-${side}-trace-file`), {
    target: { files: [file] }
  })
  return file
}

const preview = () => screen.queryByTestId('trajectory-left-trace-preview')

beforeEach(() => {
  checkMock.mockReset()
  exampleMock.mockReset()
  compareMock.mockReset()
})

describe('TrajectoryTrace', () => {
  it('attaches a file for this attempt and previews it as labelled text', async () => {
    checkMock.mockResolvedValue(
      accepted(
        [
          {
            id: '1',
            type: 'file_edit',
            path: 'src/a.py',
            status: 'ok',
            timestamp: '2026-01-01T00:00:00Z',
            duration_ms: 0,
            summary: '<img src=x onerror=alert(1)>'
          },
          { action: 'run_tests', target: 'tests' }
        ],
        'The attempt records no stack'
      )
    )
    const { container } = render(<TrajectoryTrace side="left" attempt={attempt()} />)
    const file = pick()
    await waitFor(() => expect(preview()).toBeInTheDocument())

    expect(checkMock).toHaveBeenCalledWith(file, {
      side: 'left',
      attempt_id: 'prod#job-1',
      task_id: 'case-1',
      trial: 2,
      starting_revision: 'a'.repeat(40)
    })
    expect(preview()).toHaveTextContent('User-supplied evidence')
    expect(preview()).toHaveTextContent('trace.json · 2 events')
    expect(preview()).toHaveTextContent('0 ms')
    expect(preview()).toHaveTextContent('run_tests')
    expect(preview()).toHaveTextContent('<img src=x onerror=alert(1)>')
    expect(container.querySelector('img')).toBeNull()
    expect(screen.getByText('The attempt records no stack')).toBeInTheDocument()
    expect(screen.getByText(/Replace trace/)).toBeInTheDocument()
  })

  it('keeps the attached trace when a replacement is refused, then replaces and removes', async () => {
    checkMock
      .mockResolvedValueOnce(accepted([{ type: 'first' }]))
      .mockResolvedValueOnce(refused)
      .mockResolvedValueOnce(accepted([{ type: 'second' }]))
    render(<TrajectoryTrace side="left" attempt={attempt()} />)

    pick('one.json')
    await waitFor(() => expect(preview()).toHaveTextContent('first'))

    pick('bad.json')
    const error = await screen.findByTestId('trajectory-left-trace-error')
    expect(error).toHaveTextContent('does not match the selected attempt (attempt.trial)')
    expect(error).toHaveTextContent('previously attached trace is unchanged')
    expect(preview()).toHaveTextContent('one.json')

    pick('two.json')
    await waitFor(() => expect(preview()).toHaveTextContent('second'))
    expect(preview()).not.toHaveTextContent('first')
    expect(screen.queryByTestId('trajectory-left-trace-error')).not.toBeInTheDocument()

    fireEvent.click(screen.getByTestId('trajectory-left-trace-remove'))
    expect(preview()).not.toBeInTheDocument()
    expect(screen.getByText(/Attach trace/)).toBeInTheDocument()
  })

  it('refuses an oversized file without uploading it', () => {
    render(<TrajectoryTrace side="left" attempt={attempt()} />)
    pick('big.json', 'x'.repeat(MAX_TRACE_BYTES + 1))
    expect(screen.getByTestId('trajectory-left-trace-error')).toHaveTextContent('larger than')
    expect(checkMock).not.toHaveBeenCalled()
  })

  it('does nothing when no file is chosen', () => {
    render(<TrajectoryTrace side="left" attempt={attempt()} />)
    fireEvent.change(screen.getByTestId('trajectory-left-trace-file'), { target: { files: [] } })
    expect(checkMock).not.toHaveBeenCalled()
  })

  it('reports a failed check', async () => {
    checkMock.mockRejectedValue(new Error('server unreachable'))
    render(<TrajectoryTrace side="left" attempt={attempt()} />)
    pick()
    expect(await screen.findByTestId('trajectory-left-trace-error')).toHaveTextContent(
      'server unreachable'
    )
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
  })

  it('ignores answers to a pick that a later one overtook', async () => {
    let answerFirst: (value: TrajectoryTraceCheck) => void = () => {}
    let failSecond: (reason: Error) => void = () => {}
    checkMock
      .mockReturnValueOnce(new Promise(resolve => (answerFirst = resolve)))
      .mockReturnValueOnce(new Promise((_, reject) => (failSecond = reject)))
      .mockResolvedValueOnce(accepted([{ type: 'newest' }]))
    render(<TrajectoryTrace side="left" attempt={attempt()} />)
    pick('one.json')
    expect(screen.getByRole('status')).toHaveTextContent('Checking trace')
    pick('two.json')
    pick('three.json')
    await waitFor(() => expect(preview()).toHaveTextContent('newest'))
    answerFirst(accepted([{ type: 'stale' }]))
    failSecond(new Error('late failure'))
    await Promise.resolve()
    expect(preview()).not.toHaveTextContent('stale')
    expect(screen.queryByText('late failure')).not.toBeInTheDocument()
  })

  it('pages a long trace', async () => {
    checkMock.mockResolvedValue(
      accepted(Array.from({ length: 101 }, (_, index) => ({ type: `event-${index}` })))
    )
    render(<TrajectoryTrace side="left" attempt={attempt()} />)
    pick()
    await waitFor(() => expect(preview()).toBeInTheDocument())
    expect(screen.queryByText('event-100')).not.toBeInTheDocument()
    fireEvent.click(screen.getByTestId('trajectory-left-trace-more'))
    expect(screen.getByText('event-100')).toBeInTheDocument()
  })
})

describe('ExampleTraceDownload', () => {
  it('downloads the example the server serves', async () => {
    exampleMock.mockResolvedValue({ format: 'nimbus.trajectory-trace' })
    const createObjectURL = vi.fn(() => 'blob:example')
    window.URL.createObjectURL = createObjectURL as unknown as typeof URL.createObjectURL
    window.URL.revokeObjectURL = vi.fn()
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    render(<ExampleTraceDownload />)
    fireEvent.click(screen.getByTestId('trajectory-example-btn'))
    await waitFor(() => expect(click).toHaveBeenCalled())
    expect(createObjectURL).toHaveBeenCalledTimes(1)
    click.mockRestore()
  })

  it('says when the example cannot be fetched', async () => {
    exampleMock.mockRejectedValue('offline')
    render(<ExampleTraceDownload />)
    fireEvent.click(screen.getByTestId('trajectory-example-btn'))
    expect(await screen.findByTestId('trajectory-example-error')).toHaveTextContent('offline')
  })
})

describe('TrajectoryComparePanel traces', () => {
  it('offers both sides a trace and drops it on the next comparison', async () => {
    compareMock.mockResolvedValue({
      attempts: [attempt('prod#job-1'), attempt('prod#job-2')],
      flags: [],
      paired_conclusion: { level: 'outcome_only', allowed: true, reasons: [] }
    })
    checkMock.mockResolvedValue(accepted([{ type: 'mine' }]))
    render(<TrajectoryComparePanel />)
    fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
    await screen.findByTestId('trajectory-result')
    expect(screen.getByTestId('trajectory-right-trace-file')).toBeInTheDocument()

    pick()
    await waitFor(() => expect(preview()).toBeInTheDocument())
    expect(screen.queryByTestId('trajectory-right-trace-preview')).not.toBeInTheDocument()

    fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
    await waitFor(() => expect(preview()).not.toBeInTheDocument())
    expect(screen.getByTestId('trajectory-left-trace-file')).toBeInTheDocument()
  })
})
