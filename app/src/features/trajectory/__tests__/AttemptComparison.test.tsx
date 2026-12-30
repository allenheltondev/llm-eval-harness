/**
 * The comparison History and Benchmarks share, against a mocked API: that it asks for the
 * two attempts it is given, says what may be concluded before anything else, shows each side's
 * identity, start, outcome and evidence, and exports exactly what it was answered with.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { AttemptComparisonDocument, AttemptRef } from '../../../api'
import { call, comparison, jobAttempt, jobStep, MIXED, nativeAttempt, refused } from './fixtures'

const compareMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return { ...actual, api: { ...actual.api, trajectories: { compare: compareMock } } }
})

const { ApiError } = await import('../../../api')
const { default: AttemptComparison } = await import('../AttemptComparison')

const run = (id: string): AttemptRef => ({ source: 'native_run', id })
const job = (id: string): AttemptRef => ({ source: 'updraft_job', id })

const runs = () => comparison([nativeAttempt('run-a'), nativeAttempt('run-b')])
const jobs = () => comparison([jobAttempt('s#a'), jobAttempt('s#b')], { level: 'outcome_only' })

async function show(document: AttemptComparisonDocument) {
  compareMock.mockResolvedValueOnce(document)
  render(<AttemptComparison left={run('run-a')} right={run('run-b')} />)
  return screen.findByTestId('attempt-comparison')
}

/** A row of the facts table: its left and right cells' text. */
function fact(label: string): string[] {
  const row = screen.getByRole('rowheader', { name: label }).closest('tr')!
  return within(row)
    .getAllByRole('cell')
    .map(cell => cell.textContent ?? '')
}

beforeEach(() => {
  compareMock.mockReset()
})

describe('AttemptComparison', () => {
  it('asks for the two attempts it is given, each by its own source', async () => {
    compareMock.mockResolvedValueOnce(jobs())
    render(<AttemptComparison left={job('s#a')} right={run('run-b')} />)
    expect(screen.getByRole('status')).toHaveTextContent('Comparing the attempts…')
    await screen.findByTestId('attempt-comparison')
    expect(compareMock).toHaveBeenCalledTimes(1)
    expect(compareMock.mock.calls[0].slice(0, 2)).toEqual([job('s#a'), run('run-b')])
  })

  it('shows who two runs were, how they came out and how much is recorded', async () => {
    await show(runs())
    expect(fact('Case')).toEqual(['refund-1', 'refund-1'])
    expect(fact('Arm')).toEqual(['model-a', 'model-a'])
    // A run has no trial and no commit: said, not left out.
    expect(fact('Trial')).toEqual(['Not recorded', 'Not recorded'])
    expect(fact('Starting revision')).toEqual(['Not recorded', 'Not recorded'])
    expect(fact('Outcome')[0]).toContain('Completed')
    expect(fact('Evidence')[0]).toContain('Detailed')
    // What neither could have is not a row of nothing.
    for (const label of ['Benchmark', 'Issue', 'Kind of job', 'Credited to']) {
      expect(screen.queryByRole('rowheader', { name: label })).not.toBeInTheDocument()
    }
    expect(screen.getByRole('link', { name: 'run-a' })).toHaveAttribute('href', '#/runs/run-a')
  })

  it('shows what a job was of, where it started and who did its work', async () => {
    const right = jobAttempt('s#b', {
      identity: { ...jobAttempt('s#b').identity, trial: 2 },
      starting_revision: null
    })
    await show(comparison([jobAttempt('s#a'), right], { level: 'outcome_only' }))
    expect(fact('Trial')).toEqual(['1', '2'])
    expect(fact('Benchmark')).toEqual(['pilot', 'pilot'])
    expect(fact('Issue')[0]).toBe('acme/app#12')
    expect(fact('Kind of job')[0]).toBe('implement')
    expect(fact('Starting revision')).toEqual(['aaaaaaaaaaaa', 'Not recorded'])
    expect(screen.getByTitle('a'.repeat(40))).toBeInTheDocument()
    expect(fact('Outcome')[0]).toContain('runner: succeeded · software factory: succeeded')
    expect(fact('Credited to')[0]).toBe('Step 1, implement: builder · model-x · high effort')
    expect(screen.queryByRole('link', { name: 's#a' })).not.toBeInTheDocument()
  })

  it('leads with why nothing follows from two attempts that are not a pair', async () => {
    const shown = await show(refused([jobAttempt('s#a'), jobAttempt('s#b')]))
    const conclusion = screen.getByTestId('attempt-conclusion')
    expect(shown.firstElementChild).toBe(conclusion)
    expect(conclusion).toHaveAttribute('data-level', 'none')
    expect(conclusion).toHaveTextContent('These attempts are not a pair')
    expect(
      within(conclusion)
        .getAllByRole('listitem')
        .map(item => item.textContent)
    ).toEqual(['The attempts started from different commits.'])
    expect(conclusion).not.toHaveTextContent('One pair is one observation')
  })

  it('holds mixed evidence to the outcomes and says why', async () => {
    const totals = nativeAttempt('run-b', { evidence_level: 'aggregate', steps: [] })
    await show(comparison([nativeAttempt('run-a'), totals], { level: 'outcome_only' }, [MIXED]))
    const conclusion = screen.getByTestId('attempt-conclusion')
    expect(conclusion).toHaveTextContent('Only the outcomes can be compared')
    expect(conclusion).toHaveTextContent('One pair is one observation')
    expect(screen.getByTestId('attempt-note-mixed_evidence_levels')).toHaveTextContent(
      MIXED.message
    )
    expect(fact('Evidence')[1]).toContain('Totals only')
    expect(screen.getAllByTestId('attempt-evidence')[1]).toHaveTextContent(
      'No tool call was recorded.'
    )
  })

  it('lists a run’s calls in order, with what each was given and answered', async () => {
    const left = nativeAttempt('run-a', {
      steps: [
        call(),
        call({
          source_id: 'tool-2',
          name: null,
          input: null,
          output: { ok: false },
          duration_ms: null,
          error: { type: 'Timeout' },
          missing_fields: ['name', 'input', 'duration_ms']
        })
      ]
    })
    await show(comparison([left, nativeAttempt('run-b')]))
    const [evidence, other] = screen.getAllByTestId('attempt-evidence')
    expect(evidence).toHaveAccessibleName('Left attempt: evidence')
    expect(evidence).toHaveTextContent('Used: cost $0.0200 · 1,200 tokens in · 50 tokens out')
    expect(within(evidence).getByText('2 recorded calls, in order')).toBeInTheDocument()
    expect(within(other).getByText('1 recorded call, in order')).toBeInTheDocument()
    const [first, second] = within(evidence).getAllByTestId('attempt-step')
    expect(first).toHaveTextContent('1. lookup_order')
    expect(first).toHaveTextContent('"api_key": "[redacted]"')
    expect(first).toHaveTextContent('shipped')
    expect(first).toHaveTextContent('tool-1')
    expect(within(first).queryByText('error')).not.toBeInTheDocument()
    expect(second).toHaveTextContent('2. Unnamed tool')
    expect(within(second).getByText('error')).toBeInTheDocument()
    expect(second).toHaveTextContent('"type": "Timeout"')
    expect(within(second).queryByText('Input')).not.toBeInTheDocument()
    expect(second).toHaveTextContent('Not recorded: name, input, duration')
    expect(evidence).toHaveTextContent('Not recorded: trial, starting revision')
  })

  it('lists a job’s steps in order and marks the one it is credited to', async () => {
    const quiet = jobStep({
      source_id: null,
      kind: null,
      agent: null,
      adapter: null,
      model: null,
      effort: null,
      usage: null,
      outcome: null,
      verification_passed: null,
      publication: null,
      credited: false,
      missing_fields: ['kind', 'model']
    })
    const left = jobAttempt('s#a')
    left.steps.push(quiet, jobStep({ verification_passed: false, credited: false }))
    await show(comparison([left, jobAttempt('s#b')], { level: 'outcome_only' }))
    const [evidence] = screen.getAllByTestId('attempt-evidence')
    const [implement, review, unnamed, failed] = within(evidence).getAllByTestId('attempt-step')
    expect(implement).toHaveTextContent('1. implement')
    expect(within(implement).getByText('credited')).toBeInTheDocument()
    expect(implement).toHaveTextContent('builder · model-x · high effort')
    expect(implement).toHaveTextContent('ran in claude · verification passed · publication: opened')
    expect(implement).not.toHaveTextContent('Not recorded')
    expect(review).toHaveTextContent('verdict: ready-to-merge')
    expect(within(review).queryByText('credited')).not.toBeInTheDocument()
    expect(unnamed).toHaveTextContent('3. Unnamed step')
    expect(unnamed).toHaveTextContent('model not recorded')
    expect(failed).toHaveTextContent('verification failed')
  })

  it('says when a job reported no step at all', async () => {
    const bare = jobAttempt('s#a', { steps: [], usage: null, evidence_level: 'identity_only' })
    await show(refused([bare, jobAttempt('s#b')]))
    const [evidence] = screen.getAllByTestId('attempt-evidence')
    expect(evidence).toHaveTextContent('No step was reported.')
    expect(evidence).not.toHaveTextContent('Used:')
  })

  it('exports the very document it was answered with', async () => {
    const saved: Blob[] = []
    window.URL.createObjectURL = vi.fn((blob: Blob) => {
      saved.push(blob)
      return 'blob:export'
    }) as unknown as typeof URL.createObjectURL
    window.URL.revokeObjectURL = vi.fn() as unknown as typeof URL.revokeObjectURL
    let name = ''
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (
      this: HTMLAnchorElement
    ) {
      name = this.download
    })
    const document = refused([nativeAttempt('run-a'), jobAttempt('s#b')])
    await show(document)

    fireEvent.click(screen.getByTestId('attempt-comparison-export'))

    expect(name).toBe('attempt-comparison.json')
    expect(saved[0].type).toBe('application/json')
    const text = await new Promise<string>(resolve => {
      const reader = new FileReader()
      reader.onload = () => resolve(String(reader.result))
      reader.readAsText(saved[0])
    })
    expect(JSON.parse(text)).toEqual(document)
    click.mockRestore()
  })

  it('compares again when either attempt changes, and not when neither does', async () => {
    compareMock.mockResolvedValue(runs())
    const { rerender } = render(<AttemptComparison left={run('run-a')} right={run('run-b')} />)
    await screen.findByTestId('attempt-comparison')
    rerender(<AttemptComparison left={run('run-a')} right={run('run-b')} />)
    expect(compareMock).toHaveBeenCalledTimes(1)
    rerender(<AttemptComparison left={run('run-a')} right={run('run-c')} />)
    // The last two's answer is not these two's: it goes at once.
    expect(screen.queryByTestId('attempt-comparison')).not.toBeInTheDocument()
    await screen.findByTestId('attempt-comparison')
    expect(compareMock.mock.calls[1].slice(0, 2)).toEqual([run('run-a'), run('run-c')])
  })

  it('never shows a slow answer for attempts no longer picked', async () => {
    let answerFirst: (document: AttemptComparisonDocument) => void = () => undefined
    compareMock
      .mockReturnValueOnce(new Promise(resolve => (answerFirst = resolve)))
      .mockResolvedValueOnce(jobs())
    const { rerender } = render(<AttemptComparison left={run('run-a')} right={run('run-b')} />)
    rerender(<AttemptComparison left={job('s#a')} right={job('s#b')} />)
    await screen.findByTestId('attempt-comparison')
    expect(compareMock.mock.calls[0][2].signal.aborted).toBe(true)
    answerFirst(runs())
    await Promise.resolve()
    expect(fact('Case')).toEqual(['checkout', 'checkout'])
  })

  it('says a run is not the reader’s to compare, and offers no retry that cannot help', async () => {
    compareMock.mockRejectedValueOnce(
      new ApiError('The left attempt is not available to you', {
        code: 'trajectory_restricted',
        status: 403
      })
    )
    render(<AttemptComparison left={run('run-a')} right={run('run-b')} />)
    const error = await screen.findByTestId('attempt-comparison-error')
    expect(error).toHaveTextContent('You cannot compare these attempts')
    expect(error).toHaveTextContent('The left attempt is not available to you')
    expect(screen.queryByRole('button', { name: 'Try again' })).not.toBeInTheDocument()
  })

  it.each([
    ['not_found', 'One of these attempts is gone'],
    ['network_error', 'Could not compare these attempts']
  ])('explains a %s and asks again on request', async (code, heading) => {
    compareMock
      .mockRejectedValueOnce(new ApiError('Something went wrong', { code }))
      .mockResolvedValueOnce(runs())
    render(<AttemptComparison left={run('run-a')} right={run('run-b')} />)
    const error = await screen.findByTestId('attempt-comparison-error')
    expect(error).toHaveTextContent(heading)
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByTestId('attempt-comparison')).toBeInTheDocument()
    await waitFor(() => expect(compareMock).toHaveBeenCalledTimes(2))
  })
})
