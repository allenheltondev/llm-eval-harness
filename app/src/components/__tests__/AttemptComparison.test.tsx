/**
 * AttemptComparison against a mocked API: it says what the server decided about the pair,
 * shows each side by its own source's rules, and claims nothing of its own.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { AttemptRef, TrajectoryComparison } from '../../api'
import { agentStep, comparison, nativeRun, refused, toolCall, updraftJob } from './attemptFixtures'

const compareMock = vi.fn()

vi.mock('../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../api')>()
  return { ...actual, api: { ...actual.api, trajectories: { compare: compareMock } } }
})

const { ApiError } = await import('../../api')
const AttemptComparison = (await import('../AttemptComparison')).default

const run = (id: string): AttemptRef => ({ source: 'native_run', id })
const job = (id: string): AttemptRef => ({ source: 'updraft_job', id })

const twoRuns = (overrides: Partial<TrajectoryComparison> = {}) =>
  comparison([nativeRun('a'), nativeRun('b', { identity: { arm: 'model-b' } })], {
    paired_conclusion: { level: 'detailed', allowed: true, reasons: [] },
    ...overrides
  })

/** A row of the facts table: its label, then each side. */
function fact(label: string): (string | null)[] {
  const header = within(screen.getByTestId('attempt-facts')).getByRole('rowheader', { name: label })
  return within(header.closest('tr')!)
    .getAllByRole('cell')
    .map(cell => cell.textContent)
}

beforeEach(() => {
  compareMock.mockReset()
})

describe('AttemptComparison', () => {
  it('asks for the pair it is given, and says so while it waits', async () => {
    compareMock.mockResolvedValueOnce(twoRuns())
    render(<AttemptComparison left={run('a')} right={run('b')} />)

    expect(screen.getByRole('status')).toHaveTextContent('Comparing the two attempts…')
    expect(compareMock).toHaveBeenCalledWith(run('a'), run('b'), {
      signal: expect.any(AbortSignal)
    })
    expect(await screen.findByTestId('attempt-verdict')).toHaveAttribute('data-level', 'detailed')
    expect(screen.queryByText('Comparing the two attempts…')).not.toBeInTheDocument()
  })

  it('shows task, trial, starting revision, outcome and evidence for each side', async () => {
    const failed = updraftJob('b', {
      identity: { arm: 'nano', trial: 2 },
      outcome: {
        status: 'finished',
        outcome: 'failed',
        verification_passed: false,
        outcome_class: 'failure'
      }
    })
    compareMock.mockResolvedValueOnce(comparison([updraftJob('a'), failed]))
    render(<AttemptComparison left={job('a')} right={job('b')} />)

    expect(await screen.findByTestId('attempt-verdict')).toHaveTextContent(
      'Only the outcomes compare'
    )
    expect(fact('Task')).toEqual(['t-1', 't-1'])
    expect(fact('Arm')).toEqual(['flash', 'nano'])
    expect(fact('Trial')).toEqual(['1', '2'])
    expect(fact('Starting revision')).toEqual(['b'.repeat(40), 'b'.repeat(40)])
    expect(fact('Evidence')).toEqual(['A summary of each step', 'A summary of each step'])
    expect(fact('Outcome')).toEqual([
      'Succeeded finished · succeeded · checks passed',
      'Failed finished · failed · checks failed'
    ])
  })

  it('refuses a pair in the server’s words, naming each mismatch and doubt', async () => {
    compareMock.mockResolvedValueOnce(
      refused(
        [updraftJob('a'), updraftJob('b')],
        [
          { code: 'different_task', severity: 'error', message: 'Their issues differ.' },
          { code: 'outcome_unresolved', severity: 'warning', message: 'Nobody knows how b went.' },
          { code: 'something_new', severity: 'notice', message: 'A flag from a newer server.' }
        ]
      )
    )
    render(<AttemptComparison left={job('a')} right={job('b')} />)

    const verdict = await screen.findByTestId('attempt-verdict')
    expect(verdict).toHaveAttribute('data-level', 'none')
    expect(verdict).toHaveTextContent('Nothing can be concluded from this pair')
    const flags = within(verdict).getAllByRole('listitem')
    expect(flags.map(flag => flag.textContent)).toEqual([
      'MismatchTheir issues differ.',
      'CautionNobody knows how b went.',
      'CautionA flag from a newer server.'
    ])
    // Refused or not, what each side recorded is still there to read.
    expect(fact('Task')).toEqual(['t-1', 't-1'])
  })

  it('keeps an uneven pair to its outcomes and calls neither side ahead', async () => {
    const totals = updraftJob('b', {
      identity: { arm: 'nano' },
      evidence_level: 'aggregate',
      steps: [],
      credited_step: null,
      usage: { cost_usd: 0.1, duration_ms: 60_000 }
    })
    compareMock.mockResolvedValueOnce(
      comparison([updraftJob('a'), totals], {
        flags: [
          { code: 'mixed_evidence_levels', severity: 'warning', message: 'Not like for like.' }
        ]
      })
    )
    render(<AttemptComparison left={job('a')} right={job('b')} />)

    expect(await screen.findByTestId('attempt-flags')).toHaveTextContent('Not like for like.')
    expect(screen.getByTestId('attempt-verdict')).toHaveTextContent('Only the outcomes compare')
    expect(fact('Evidence')).toEqual(['A summary of each step', 'Totals only'])
    expect(screen.getByTestId('trajectory-right')).toHaveTextContent('No steps were recorded.')
    expect(screen.getByTestId('attempt-comparison').textContent).not.toMatch(
      /winner|better|cheaper|faster|slower/i
    )
  })
})

describe('trajectories', () => {
  it('lists a run’s calls in stored order, with their ids, contents and gaps', async () => {
    const calls = [
      toolCall({ source_id: 'tu-9', name: 'search' }),
      toolCall({
        source_id: null,
        name: null,
        input: null,
        output: null,
        duration_ms: null,
        error: { message: 'timed out' },
        missing_fields: ['source_id', 'name', 'input', 'output', 'duration_ms']
      }),
      toolCall({ source_id: 'tu-1', name: 'reply', output: 'sent' })
    ]
    compareMock.mockResolvedValueOnce(
      comparison([nativeRun('a', { steps: calls }), nativeRun('b', { steps: [] })])
    )
    render(<AttemptComparison left={run('a')} right={run('b')} />)

    const left = await screen.findByTestId('trajectory-left')
    expect(left).toHaveTextContent('Left trajectory: 3 tool calls, in order')
    const steps = within(left).getAllByTestId('attempt-step')
    expect(steps.map(step => step.getAttribute('data-source-id'))).toEqual(['tu-9', null, 'tu-1'])
    expect(steps[0]).toHaveTextContent('#1 search')
    expect(steps[0]).toHaveTextContent('120 ms')
    expect(steps[0]).toHaveTextContent('"api_key": "[redacted]"')
    expect(steps[0]).not.toHaveTextContent('error')
    expect(steps[1]).toHaveTextContent('#2 unnamed tool')
    expect(steps[1]).toHaveTextContent('error')
    expect(steps[1]).toHaveTextContent('"message": "timed out"')
    expect(steps[1]).toHaveTextContent('Not recorded: id, name, input, output, time')
    expect(within(steps[1]).queryByText('Input')).not.toBeInTheDocument()
    expect(steps[2]).toHaveTextContent('sent')
    expect(screen.getByTestId('trajectory-right')).toHaveTextContent('No tool calls were recorded.')
  })

  it('summarizes a job’s steps and marks the one its outcome is credited to', async () => {
    const lone = updraftJob('b', {
      steps: [agentStep({ kind: null, source_id: null, credited: false })],
      credited_step: null
    })
    compareMock.mockResolvedValueOnce(comparison([updraftJob('a'), lone]))
    render(<AttemptComparison left={job('a')} right={job('b')} />)

    const [implement, review] = within(await screen.findByTestId('trajectory-left')).getAllByTestId(
      'attempt-step'
    )
    expect(implement).toHaveTextContent('#1 implement')
    expect(implement).toHaveTextContent('credited')
    expect(implement).toHaveTextContent('builder · model-a @ high')
    expect(implement).toHaveTextContent('1,000 in / 200 out · $1.10')
    expect(implement).toHaveTextContent('ur-1')
    expect(review).not.toHaveTextContent('credited')
    expect(review).toHaveTextContent('succeeded · commented · verdict: changes-requested')
    expect(review).toHaveTextContent('Not recorded: effort, usage, checks')

    const right = screen.getByTestId('trajectory-right')
    expect(right).toHaveTextContent('Right trajectory: 1 step, in order')
    expect(right).toHaveTextContent('#1 step')
    expect(fact('Credited step')[1]).toBe('Not recorded')
  })

  it('shows why a run failed', async () => {
    const failed = nativeRun('b', {
      outcome: {
        status: 'error',
        outcome: null,
        verification_passed: null,
        outcome_class: 'failure',
        error: { code: 'model_throttled' }
      }
    })
    compareMock.mockResolvedValueOnce(comparison([nativeRun('a'), failed]))
    render(<AttemptComparison left={run('a')} right={run('b')} />)
    await screen.findByTestId('attempt-facts')
    expect(fact('Outcome')[1]).toContain('model_throttled')
  })
})

describe('asking again', () => {
  it('names the side the reader may not see, shows nothing of it, and can retry', async () => {
    compareMock.mockRejectedValueOnce(
      new ApiError('The left attempt is not available to you', {
        code: 'trajectory_restricted',
        status: 403
      })
    )
    render(<AttemptComparison left={run('a')} right={run('b')} />)

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The left attempt is not available to you'
    )
    expect(screen.queryByTestId('attempt-facts')).not.toBeInTheDocument()

    compareMock.mockResolvedValueOnce(twoRuns())
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByTestId('attempt-facts')).toBeInTheDocument()
    expect(compareMock).toHaveBeenCalledTimes(2)
  })

  it('reports a failure that is not an Error', async () => {
    compareMock.mockRejectedValueOnce('offline')
    render(<AttemptComparison left={run('a')} right={run('b')} />)
    expect(await screen.findByRole('alert')).toHaveTextContent('offline')
  })

  it('drops the answer, or the failure, of a pair no longer picked', async () => {
    let answer!: (value: TrajectoryComparison) => void
    let fail!: (reason: unknown) => void
    compareMock
      .mockReturnValueOnce(new Promise(resolve => (answer = resolve)))
      .mockReturnValueOnce(new Promise((_, reject) => (fail = reject)))
      .mockResolvedValueOnce(twoRuns())
    const { rerender } = render(<AttemptComparison left={run('a')} right={run('b')} />)
    const first: AbortSignal = compareMock.mock.calls[0][2].signal
    rerender(<AttemptComparison left={run('a')} right={run('c')} />)
    rerender(<AttemptComparison left={run('d')} right={run('c')} />)

    expect(first.aborted).toBe(true)
    answer(refused([nativeRun('stale'), nativeRun('stale')], []))
    fail(new Error('stale failure'))
    expect(await screen.findByTestId('attempt-verdict')).toHaveAttribute('data-level', 'detailed')
    await waitFor(() => expect(screen.queryByText('stale failure')).not.toBeInTheDocument())
  })

  it('does not ask again for the same pair', async () => {
    compareMock.mockResolvedValue(twoRuns())
    const { rerender } = render(<AttemptComparison left={run('a')} right={run('b')} />)
    await screen.findByTestId('attempt-verdict')
    rerender(<AttemptComparison left={run('a')} right={run('b')} />)
    expect(compareMock).toHaveBeenCalledTimes(1)
  })
})

it('exports the comparison exactly as the server answered it', async () => {
  const createObjectURL = vi.fn<(blob: Blob) => string>(() => 'blob:mock-url')
  const revokeObjectURL = vi.fn()
  window.URL.createObjectURL = createObjectURL as unknown as typeof URL.createObjectURL
  window.URL.revokeObjectURL = revokeObjectURL as unknown as typeof URL.revokeObjectURL
  let downloaded: string | null = null
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (
    this: HTMLAnchorElement
  ) {
    downloaded = this.download
  })
  const answer = twoRuns()
  compareMock.mockResolvedValueOnce(answer)
  render(<AttemptComparison left={run('a')} right={run('b')} />)

  fireEvent.click(await screen.findByTestId('attempt-export-btn'))

  expect(downloaded).toBe('attempt-comparison.json')
  const blob = createObjectURL.mock.calls[0][0]
  expect(blob.type).toBe('application/json')
  const text = await new Promise<string>(resolve => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result))
    reader.readAsText(blob)
  })
  expect(JSON.parse(text)).toEqual(answer)
  expect(revokeObjectURL).toHaveBeenCalledWith('blob:mock-url')
  click.mockRestore()
})
