/**
 * Two attempts side by side, against a mocked `api.attempts.compare`: what is shown for each,
 * what is not claimed, and the states around the answer. How each value reads is
 * attemptView's to test.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { AttemptComparison, AttemptRef } from '../../api'
import { call, comparison, mixed, native, step, updraft } from './attemptFixture'

const compareMock = vi.fn()

vi.mock('../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../api')>()
  return { ...actual, api: { ...actual.api, attempts: { compare: compareMock } } }
})

const { ApiError } = await import('../../api')
const { default: AttemptComparisonView } = await import('../AttemptComparisonView')

const RUN_1: AttemptRef = { source: 'native_run', id: 'run-1' }
const RUN_2: AttemptRef = { source: 'native_run', id: 'run-2' }
const JOB: AttemptRef = { source: 'updraft_job', id: 'updraft-prod#job-1' }

beforeEach(() => compareMock.mockReset())

async function show(answer: AttemptComparison) {
  compareMock.mockResolvedValueOnce(answer)
  render(<AttemptComparisonView left={RUN_1} right={RUN_2} />)
  return await screen.findByTestId('attempt-verdict')
}

/** A table's rows as text: each cell of each row, heading first. */
function cells(testId: string): string[][] {
  return within(screen.getByTestId(testId))
    .getAllByRole('row')
    .slice(1)
    .map(row => [...row.children].map(cell => cell.textContent ?? ''))
}

describe('asking', () => {
  it('asks for both attempts by where they were recorded, and says it is working', async () => {
    compareMock.mockResolvedValueOnce(mixed())
    render(<AttemptComparisonView left={RUN_1} right={JOB} />)

    expect(screen.getByTestId('attempt-comparison-loading')).toHaveTextContent('Comparing')
    expect(screen.queryByTestId('attempt-export')).not.toBeInTheDocument()
    expect(compareMock).toHaveBeenCalledWith(RUN_1, JOB, { signal: expect.anything() })
    expect(await screen.findByRole('region', { name: 'Attempts side by side' })).toBeInTheDocument()
    await screen.findByTestId('attempt-verdict')
    expect(compareMock).toHaveBeenCalledTimes(1)
  })

  it('drops the answer for a pair no longer asked for', async () => {
    let answerFirst: (value: AttemptComparison) => void = () => undefined
    compareMock
      .mockReturnValueOnce(new Promise(resolve => (answerFirst = resolve)))
      .mockResolvedValueOnce(comparison())
    const { rerender } = render(<AttemptComparisonView left={RUN_1} right={JOB} />)
    rerender(<AttemptComparisonView left={RUN_1} right={RUN_2} />)
    await screen.findByText('These attempts compare in detail')

    answerFirst(mixed())
    await Promise.resolve()

    expect(compareMock.mock.calls[0][2].signal.aborted).toBe(true)
    expect(screen.getByText('These attempts compare in detail')).toBeInTheDocument()
  })

  it('offers to try again when the attempts could not be read', async () => {
    compareMock
      .mockRejectedValueOnce(new ApiError('Run not found', { code: 'not_found', status: 404 }))
      .mockResolvedValueOnce(comparison())
    render(<AttemptComparisonView left={RUN_1} right={RUN_2} />)

    expect(await screen.findByRole('alert')).toHaveTextContent('Run not found')
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))

    expect(await screen.findByTestId('attempt-verdict')).toBeInTheDocument()
  })

  it('explains an attempt that is not the reader’s to compare, and offers no retry', async () => {
    compareMock.mockRejectedValueOnce(
      new ApiError('The right attempt is not available to you', {
        code: 'trajectory_restricted',
        status: 403
      })
    )
    render(<AttemptComparisonView left={RUN_1} right={RUN_2} />)

    expect(await screen.findByTestId('attempt-restricted')).toHaveTextContent(
      'The right attempt is not available to you. A run can be compared only by the person who made it.'
    )
    expect(screen.queryByRole('button', { name: 'Try again' })).not.toBeInTheDocument()
  })
})

describe('what is concluded', () => {
  it('sets figures against each other only for a pair that compares in detail', async () => {
    const verdict = await show(comparison())
    expect(verdict).toHaveTextContent('The left attempt succeeded and the right one failed.')
    expect(screen.queryByTestId('attempt-flags')).not.toBeInTheDocument()
    expect(screen.getByRole('columnheader', { name: 'Right against left' })).toBeInTheDocument()
    expect(cells('attempt-usage')[0]).toEqual(['Cost', '$0.0100', '$0.0120', '+$0.0020'])
  })

  it('shows mixed evidence as recorded, flagged, and draws nothing from it', async () => {
    const verdict = await show(mixed())
    expect(verdict).toHaveAttribute('role', 'alert')
    expect(verdict).toHaveTextContent('No conclusion can be drawn from this pair')
    const flags = within(screen.getByTestId('attempt-flags')).getAllByRole('listitem')
    expect(flags.map(flag => flag.textContent)).toEqual([
      'Problem The attempts did not run the same task: their task ids differ.',
      'Caution The attempts recorded different levels of evidence.'
    ])
    // Both sides' figures are there to read, with no column that compares them.
    expect(cells('attempt-usage')[0]).toEqual(['Cost', '$0.0100', '$1.50'])
    expect(screen.queryByText('Right against left')).not.toBeInTheDocument()
    expect(screen.getByTestId('attempt-comparison')).not.toHaveTextContent(
      /winner|cheaper|faster|better/i
    )
  })

  it('keeps to the outcomes where that is all the pair supports', async () => {
    const verdict = await show(
      comparison({
        attempts: [updraft(), updraft()],
        paired_conclusion: { level: 'outcome_only', allowed: true, reasons: [] }
      })
    )
    expect(verdict).toHaveTextContent('Only how these attempts ended compares')
    expect(verdict).toHaveTextContent('Both succeeded.')
    expect(screen.queryByText('Right against left')).not.toBeInTheDocument()
  })
})

describe('what each side was', () => {
  it('names each attempt, how it ended, how much it recorded and what it started from', async () => {
    await show(mixed())
    const rows = Object.fromEntries(
      cells('attempt-identity').map(([label, ...sides]) => [label, sides])
    )
    expect(rows).toMatchObject({
      Attempt: ['Run run-1', 'Software factory job updraft-prod#job-1'],
      Outcome: ['Succeeded ', 'Succeeded verification passed'],
      Task: ['refund-1', 'auth-fix'],
      Arm: ['model-a', 'flash'],
      Trial: ['Not recorded', '1'],
      'Starting revision': ['Not recorded', 'aaaaaaa']
    })
    expect(rows.Evidence[0]).toContain('Every tool call')
    expect(rows.Evidence[1]).toContain('Step summaries')
    expect(screen.getByTitle('a'.repeat(40))).toHaveTextContent('aaaaaaa')
    expect(screen.getByRole('link', { name: 'run-1' })).toHaveAttribute('href', '#/runs/run-1')
  })

  it('does not present an outcome that is not known, or not the agent’s, as either', async () => {
    const { outcome } = updraft()
    await show(
      comparison({
        attempts: [
          updraft({
            outcome: { ...outcome, outcome: 'throttled', outcome_class: 'not_attributable' }
          }),
          native({
            outcome: {
              status: null,
              outcome: null,
              verification_passed: null,
              outcome_class: 'unresolved'
            }
          })
        ],
        paired_conclusion: { level: 'none', allowed: false, reasons: ['outcome_unresolved'] }
      })
    )
    expect(cells('attempt-identity')[1]).toEqual([
      'Outcome',
      "Not the agent's recorded as throttled, verification passed",
      'Not known '
    ])
  })
})

describe('what each recorded along the way', () => {
  const steps = (side: 'left' | 'right') => {
    const section = screen.getByTestId(`attempt-steps-${side}`)
    return { section, items: within(section).queryAllByTestId('attempt-step') }
  }

  it('lists a run’s calls in order, ids that repeat included, with what came of each', async () => {
    const calls = [
      call({ source_id: 'call-9' }),
      call({
        source_id: 'call-9',
        name: 'issue_refund',
        output: { ok: false },
        error: { message: 'no such order' }
      }),
      call({
        source_id: null,
        name: null,
        input: null,
        output: null,
        duration_ms: null,
        missing_fields: ['source_id', 'name', 'input', 'output', 'duration_ms']
      })
    ]
    await show(comparison({ attempts: [native({ steps: calls }), native({ steps: [call()] })] }))

    const { section, items } = steps('left')
    expect(section).toHaveTextContent('Left: 3 tool calls recorded')
    expect(items[0]).toHaveTextContent('1. read_file120 mscall-9')
    expect(items[1]).toHaveTextContent('2. issue_refunderror')
    expect(within(items[1]).getByText(/no such order/)).toBeVisible()
    expect(within(items[1]).getByText(/"ok": false/)).toBeInTheDocument()
    expect(items[2]).toHaveTextContent('3. Unnamed')
    expect(items[2]).toHaveTextContent('Not recorded: id, name, input, output, time')
    expect(steps('right').section).toHaveTextContent('Right: 1 tool call recorded')
  })

  it('lists a job’s steps as summaries, marking the one it is credited to', async () => {
    const anonymous = step({
      kind: 'revision',
      agent: null,
      model: null,
      effort: null,
      usage: null,
      outcome: null,
      verification_passed: false,
      publication: null,
      credited: false,
      missing_fields: ['agent', 'model', 'effort', 'usage', 'outcome', 'publication', 'cost_usd']
    })
    await show(comparison({ attempts: [updraft(), updraft({ steps: [anonymous] })] }))

    const { section, items } = steps('left')
    expect(section).toHaveTextContent('Left: 2 steps recorded')
    expect(items[0]).toHaveTextContent('1. implementcreditedrun_impl')
    expect(items[0]).toHaveTextContent('builder · model-a · high effort')
    expect(items[0]).toHaveTextContent('succeeded · verification passed · published')
    expect(items[0]).toHaveTextContent('$1.20 · 1,000 in · 200 out · 3m 5s')
    expect(items[1]).not.toHaveTextContent('credited')
    expect(items[1]).toHaveTextContent('review: ready-to-merge')

    const [only] = steps('right').items
    expect(only).toHaveTextContent('verification failed')
    expect(only).toHaveTextContent(
      'Not recorded: agent, model, effort, usage, outcome, publication'
    )
  })

  it('says so when there are none, without saying why it cannot know', async () => {
    await show(comparison({ attempts: [native({ steps: [] }), updraft({ steps: [] })] }))
    expect(steps('left').section).toHaveTextContent(
      'The run made no tool calls, or none were recorded.'
    )
    expect(steps('right').section).toHaveTextContent('The job did not report its steps.')
  })
})

it('exports the server’s answer, unchanged', async () => {
  const createObjectURL = vi.fn<(blob: Blob) => string>(() => 'blob:mock')
  window.URL.createObjectURL = createObjectURL as unknown as typeof URL.createObjectURL
  window.URL.revokeObjectURL = vi.fn()
  let filename = ''
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (
    this: HTMLAnchorElement
  ) {
    filename = this.download
  })
  const answer = mixed()
  await show(answer)

  fireEvent.click(screen.getByTestId('attempt-export'))

  expect(click).toHaveBeenCalledTimes(1)
  expect(filename).toBe('attempt-comparison.json')
  const blob = createObjectURL.mock.calls[0][0]
  expect(blob.type).toBe('application/json')
  const text = await new Promise<string>(resolve => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result))
    reader.readAsText(blob)
  })
  expect(JSON.parse(text)).toEqual(answer)
  await waitFor(() => expect(document.querySelector('a[download]')).toBeNull())
  click.mockRestore()
})
