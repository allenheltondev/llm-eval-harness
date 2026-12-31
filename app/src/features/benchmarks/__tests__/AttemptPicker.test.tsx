/** Comparing two attempts from a benchmark's task: picked by task, arm and trial (#122). */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'
import type { BenchmarkCellResult, BenchmarkReport, BenchmarkTrialResult } from '../../../api'
import { comparison } from '../../../components/__tests__/attemptFixture'
import { ran, report } from './fixtures'

const listMock = vi.fn()
const getMock = vi.fn()
const compareMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      attempts: { compare: compareMock },
      benchmarks: { list: listMock, get: getMock },
      benches: { ...actual.api.benches, get: vi.fn().mockRejectedValue(new Error('no bench')) }
    }
  }
})

const { default: BenchmarksPage } = await import('../BenchmarksPage')
const { firstPair, pickedJob, trialsOf } = await import('../benchmarkView')
const { useBenchmarkStore } = await import('../../../stores')

/** A cell of trials with these outcomes; one that is pending has no job. */
function trials(name: string, ...outcomes: BenchmarkTrialResult['outcome'][]): BenchmarkCellResult {
  return {
    outcome: outcomes[0],
    trials: outcomes.map((outcome, index) => ({
      outcome,
      trial: index + 1,
      id: outcome === 'pending' ? null : `prod#${name}-${index + 1}`
    }))
  }
}

/** Two arms over three tasks: one finished, one half done, one with a single finished attempt. */
function repeated(): BenchmarkReport {
  const task = (task_id: string, results: Record<string, BenchmarkCellResult>) => ({
    task_id,
    tier: null,
    ran: ran(),
    results
  })
  return report({
    arms: ['baseline', 'flash'],
    trials: 2,
    tasks: [
      task('t-1', {
        baseline: trials('b1', 'success', 'failure'),
        flash: trials('f1', 'excluded', 'success')
      }),
      task('t-2', {
        baseline: trials('b2', 'success', 'success'),
        flash: trials('f2', 'pending', 'pending')
      }),
      task('t-3', {
        baseline: trials('b3', 'success', 'pending'),
        flash: trials('f3', 'pending', 'pending')
      })
    ]
  })
}

beforeEach(() => {
  listMock.mockReset().mockResolvedValue({
    items: [
      {
        benchmark_id: 'pilot',
        arms: ['baseline', 'flash'],
        task_count: 3,
        trials: 2,
        jobs: 7,
        first_finished_at: null,
        last_finished_at: null
      }
    ],
    window: { since: 's', until: 'u' },
    truncated: false
  })
  getMock.mockReset().mockResolvedValue(repeated())
  compareMock.mockReset().mockResolvedValue(comparison())
  useBenchmarkStore.getState().clear()
})

const job = (id: string) => ({ source: 'updraft_job', id: `prod#${id}` })
const lastPair = () => compareMock.mock.calls.at(-1)?.slice(0, 2)

async function open(taskId: string) {
  render(<BenchmarksPage benchmarkId="pilot" onSelectBenchmark={vi.fn()} />)
  fireEvent.click(await screen.findByRole('button', { name: `Compare attempts at ${taskId}` }))
  return within(await screen.findByRole('region', { name: 'Compare two attempts' }))
}

/** One side's fields: its task, arm and trial. */
function side(name: 'Left' | 'Right') {
  const fields = within(screen.getByRole('group', { name: `${name} attempt` }))
  const pick = (label: string, value: string) =>
    fireEvent.change(fields.getByLabelText(label), { target: { value } })
  return { fields, pick }
}

describe('which attempts a task opens on', () => {
  it('starts with one attempt by each of two arms', () => {
    expect(firstPair(repeated(), 't-1')).toEqual([
      { taskId: 't-1', arm: 'baseline', trial: 1 },
      { taskId: 't-1', arm: 'flash', trial: 1 }
    ])
  })

  it('repeats one arm’s trials when no other arm has finished', () => {
    expect(firstPair(repeated(), 't-2')).toEqual([
      { taskId: 't-2', arm: 'baseline', trial: 1 },
      { taskId: 't-2', arm: 'baseline', trial: 2 }
    ])
  })

  it('has none until two have finished, or for a task the report does not have', () => {
    expect(firstPair(repeated(), 't-3')).toBeNull()
    expect(firstPair(repeated(), 'gone')).toBeNull()
    expect(trialsOf(repeated(), 'gone', 'flash')).toEqual([])
    expect(trialsOf(repeated(), 't-1', 'gone')).toEqual([])
  })

  it('reads a report from before trials as one trial per cell', () => {
    const old = report({
      tasks: [
        {
          task_id: 't-1',
          ran: ran(),
          results: {
            baseline: { outcome: 'success', id: 'prod#b' },
            flash: { outcome: 'failure', id: 'prod#f' }
          }
        }
      ]
    })
    const [left, right] = firstPair(old, 't-1')!
    expect([pickedJob(old, left), pickedJob(old, right)]).toEqual(['prod#b', 'prod#f'])
    expect(pickedJob(old, { ...left, trial: 2 })).toBeNull()
  })
})

describe('comparing from a task', () => {
  it('offers to compare only a task with two attempts to compare', async () => {
    await open('t-1')
    expect(screen.getByTestId('compare-attempts-t-2')).toBeInTheDocument()
    expect(screen.queryByTestId('compare-attempts-t-3')).not.toBeInTheDocument()
  })

  it('opens on the task’s first pair, moves there, and closes again', async () => {
    const picker = await open('t-1')

    expect(screen.getByRole('heading', { name: 'Compare two attempts' })).toHaveFocus()
    expect(await picker.findByTestId('attempt-verdict')).toBeInTheDocument()
    expect(lastPair()).toEqual([job('b1-1'), job('f1-1')])
    // Each trial says how it went, so a reader can pick the one they mean.
    const options = side('Right').fields.getByLabelText('Trial').querySelectorAll('option')
    expect([...options].map(option => option.textContent)).toEqual([
      '1 · excluded',
      '2 · succeeded'
    ])

    fireEvent.click(screen.getByTestId('attempt-picker-close'))
    expect(screen.queryByTestId('attempt-picker')).not.toBeInTheDocument()
  })

  it('compares whichever task, arm and trial each side is set to', async () => {
    await open('t-1')

    side('Right').pick('Arm', 'baseline')
    side('Right').pick('Trial', '2')
    expect(lastPair()).toEqual([job('b1-1'), job('b1-2')])

    // Another task is allowed: that they do not match is the comparison's to say.
    side('Left').pick('Task', 't-2')
    expect(lastPair()).toEqual([job('b2-1'), job('b1-2')])
    expect(await screen.findByTestId('attempt-verdict')).toBeInTheDocument()
  })

  it('says which side has not finished instead of comparing it', async () => {
    await open('t-2')
    const asked = compareMock.mock.calls.length

    side('Right').pick('Arm', 'flash')
    expect(screen.getByTestId('attempt-unfinished')).toHaveTextContent('The right attempt has no')
    side('Left').pick('Arm', 'flash')
    expect(screen.getByTestId('attempt-unfinished')).toHaveTextContent('The left attempt has no')

    expect(screen.queryByTestId('attempt-comparison')).not.toBeInTheDocument()
    expect(compareMock).toHaveBeenCalledTimes(asked)
  })

  it('starts over when another task is opened', async () => {
    await open('t-1')
    side('Left').pick('Arm', 'flash')
    fireEvent.click(screen.getByTestId('compare-attempts-t-2'))
    expect(side('Left').fields.getByLabelText('Task')).toHaveValue('t-2')
    expect(side('Left').fields.getByLabelText('Arm')).toHaveValue('baseline')
    expect(lastPair()).toEqual([job('b2-1'), job('b2-2')])
    expect(await screen.findByTestId('attempt-verdict')).toBeInTheDocument()
  })
})
