/**
 * TraceAttachment: attach, preview, replace and remove a user-supplied trace on
 * one side of a comparison (#123).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { TraceValidation, TrajectoryAttempt, TrajectoryComparison } from '../../api'

const validateMock = vi.fn()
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
        validateTrace: validateMock,
        traceExample: exampleMock,
        trajectoryCompare: compareMock
      }
    }
  }
})

const TraceAttachment = (await import('../TraceAttachment')).default
const TrajectoryComparePanel = (await import('../TrajectoryComparePanel')).default

const attempt: TrajectoryAttempt = {
  source: 'updraft_job',
  evidence_level: 'step_summary',
  identity: {
    attempt_id: 'prod#job-1',
    task_id: 'case-1',
    benchmark_id: 'bench-1',
    arm: 'kiro',
    trial: 2,
    repository: null,
    issue: null,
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

function accepted(
  events: NonNullable<TraceValidation['trace']>['events'],
  overrides: Partial<TraceValidation> = {},
  declared: Record<string, string> = { case_id: 'case-1' }
): TraceValidation {
  return {
    ok: true,
    errors: [],
    warnings: [],
    trace: { format: 'nimbus.trajectory-trace', version: 1, attempt: declared, events },
    evidence_label: 'user-supplied',
    event_count: events.length,
    ...overrides
  }
}

const refused: TraceValidation = {
  ok: false,
  errors: [
    { code: 'identity_mismatch', message: 'Wrong case.', path: 'attempt.case_id' },
    { code: 'malformed_json', message: 'Not JSON.' }
  ],
  warnings: [],
  trace: null,
  evidence_label: 'user-supplied',
  event_count: 0
}

function file(name = 'trace.json', content = '{}') {
  return new File([content], name, { type: 'application/json' })
}

function pick(chosen: File, side = 'left') {
  fireEvent.change(screen.getByTestId(`trace-${side}-file`), { target: { files: [chosen] } })
}

beforeEach(() => {
  validateMock.mockReset()
  exampleMock.mockReset()
  compareMock.mockReset()
})

describe('TraceAttachment', () => {
  it('previews the validated events as user-supplied evidence', async () => {
    validateMock.mockResolvedValue(
      accepted(
        [
          {
            id: 'e1',
            type: 'edit',
            action: 'write',
            path: 'src/cart.py',
            target: 'cart',
            status: 'ok',
            duration_ms: 0,
            timestamp: '2026-01-01T00:00:00Z',
            summary: '<img src=x onerror=alert(1)>'
          },
          { action: 'run' }
        ],
        {
          warnings: [{ code: 'unverifiable_identifier', message: 'No stack to check.' }]
        }
      )
    )
    const { container } = render(<TraceAttachment side="left" attempt={attempt} />)
    const chosen = file()
    pick(chosen)
    const preview = await screen.findByTestId('trace-left-preview')
    expect(validateMock).toHaveBeenCalledWith(chosen, {
      attempt_id: 'prod#job-1',
      case_id: 'case-1',
      trial: 2,
      revision: 'a'.repeat(40)
    })
    expect(preview).toHaveTextContent('User-supplied')
    expect(preview).toHaveTextContent('2 events')
    expect(preview).toHaveTextContent('src/cart.py · cart · ok · 0 ms')
    expect(preview).toHaveTextContent('No stack to check.')
    // Shown as text, never as markup.
    expect(preview).toHaveTextContent('<img src=x onerror=alert(1)>')
    expect(container.querySelector('img')).toBeNull()
    expect(screen.queryByText(/nothing ties it/)).not.toBeInTheDocument()
  })

  it('replaces and removes, keeping the old trace when a replacement is refused', async () => {
    validateMock
      .mockResolvedValueOnce(accepted([{ type: 'first' }]))
      .mockResolvedValueOnce(refused)
      .mockResolvedValueOnce(accepted([{ type: 'second' }], {}, {}))
    render(<TraceAttachment side="left" attempt={attempt} />)

    pick(file('one.json'))
    await screen.findByText('first')
    expect(screen.getByText(/Replace trace file/)).toBeInTheDocument()

    pick(file('bad.json'))
    const errors = await screen.findByTestId('trace-left-errors')
    expect(errors).toHaveTextContent('Wrong case. (attempt.case_id)')
    expect(errors).toHaveTextContent('previous trace is still attached')
    expect(screen.getByText('first')).toBeInTheDocument()

    pick(file('two.json'))
    await screen.findByText('second')
    expect(screen.queryByText('first')).not.toBeInTheDocument()
    expect(screen.queryByTestId('trace-left-errors')).not.toBeInTheDocument()
    expect(screen.getByText(/nothing ties it/)).toBeInTheDocument()

    fireEvent.click(screen.getByTestId('trace-left-remove'))
    expect(screen.queryByTestId('trace-left-preview')).not.toBeInTheDocument()
    expect(screen.getByText(/Attach trace file/)).toBeInTheDocument()
  })

  it('refuses an oversized file without sending it', async () => {
    render(<TraceAttachment side="right" attempt={attempt} />)
    pick(file('big.json', ' '.repeat(1048577)), 'right')
    expect(await screen.findByTestId('trace-right-errors')).toHaveTextContent('larger than')
    expect(validateMock).not.toHaveBeenCalled()
  })

  it('reports a failed check, and drops an answer that arrives after a newer pick', async () => {
    let answer: (value: TraceValidation) => void = () => {}
    validateMock
      .mockReturnValueOnce(new Promise<TraceValidation>(resolve => (answer = resolve)))
      .mockRejectedValueOnce(new Error('server unavailable'))
    render(<TraceAttachment side="left" attempt={attempt} />)
    pick(file('slow.json'))
    expect(screen.getByRole('status')).toHaveTextContent('Checking')
    pick(file('fails.json'))
    expect(await screen.findByText('server unavailable')).toBeInTheDocument()
    answer(accepted([{ type: 'stale' }]))
    await waitFor(() => expect(screen.queryByRole('status')).not.toBeInTheDocument())
    expect(screen.queryByText('stale')).not.toBeInTheDocument()
  })

  it('shows a long trace in part until asked for all of it', async () => {
    validateMock.mockResolvedValue(
      accepted(Array.from({ length: 60 }, (_, index) => ({ type: `step-${index}` })))
    )
    render(<TraceAttachment side="left" attempt={attempt} />)
    pick(file())
    await screen.findByText('step-0')
    expect(screen.queryByText('step-59')).not.toBeInTheDocument()
    fireEvent.click(screen.getByText('Show all 60 events'))
    expect(screen.getByText('step-59')).toBeInTheDocument()
  })
})

describe('TrajectoryComparePanel traces', () => {
  const comparison: TrajectoryComparison = {
    attempts: [attempt, attempt],
    flags: [],
    paired_conclusion: { level: 'outcome_only', allowed: true, reasons: [] }
  }

  it('offers each side an attachment that lasts as long as the comparison', async () => {
    compareMock.mockResolvedValue(comparison)
    validateMock.mockResolvedValue(accepted([{ type: 'mine' }]))
    render(<TrajectoryComparePanel />)
    expect(screen.queryByTestId('trace-left-file')).not.toBeInTheDocument()

    fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
    await screen.findByTestId('trajectory-result')
    expect(screen.getByTestId('trace-right-file')).toBeInTheDocument()
    pick(file(), 'right')
    await screen.findByTestId('trace-right-preview')
    expect(screen.queryByTestId('trace-left-preview')).not.toBeInTheDocument()

    fireEvent.click(screen.getByTestId('trajectory-compare-btn'))
    await waitFor(() =>
      expect(screen.queryByTestId('trace-right-preview')).not.toBeInTheDocument()
    )
  })

  it('downloads the example trace, and says why when it cannot', async () => {
    const createObjectURL = vi.fn(() => 'blob:example')
    const revokeObjectURL = vi.fn()
    Object.assign(URL, { createObjectURL, revokeObjectURL })
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    exampleMock.mockResolvedValueOnce({ format: 'nimbus.trajectory-trace' })
    exampleMock.mockRejectedValueOnce(new Error('offline'))
    render(<TrajectoryComparePanel />)

    fireEvent.click(screen.getByTestId('trace-example-btn'))
    await waitFor(() => expect(revokeObjectURL).toHaveBeenCalledWith('blob:example'))
    expect(click).toHaveBeenCalledOnce()

    fireEvent.click(screen.getByTestId('trace-example-btn'))
    expect(await screen.findByText('offline')).toBeInTheDocument()
    click.mockRestore()
  })
})
