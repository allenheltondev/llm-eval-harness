/**
 * Comparing two attempts from the Benchmarks tab: opened on a case, each side picked by case,
 * arm and trial, and never on a trial other than the one shown. What the comparison itself
 * shows is AttemptComparison's to test.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { BenchmarkReport } from '../../../api'
import { comparison, jobAttempt } from '../../trajectory/__tests__/fixtures'
import { ran, report, trialsOf } from './fixtures'

const listMock = vi.fn()
const getMock = vi.fn()
const compareMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      benchmarks: { list: listMock, get: getMock },
      benches: { ...actual.api.benches, get: vi.fn().mockRejectedValue(new Error('no bench')) },
      trajectories: { compare: compareMock }
    }
  }
})

const { default: BenchmarksPage } = await import('../BenchmarksPage')
const { useBenchmarkStore } = await import('../../../stores')

/** `basket` ran three times on both arms; only one job of `checkout` has finished. */
function tried(overrides: Partial<BenchmarkReport> = {}): BenchmarkReport {
  return report({
    arms: ['flash', 'nano'],
    trials: 3,
    tasks: [
      {
        task_id: 'basket',
        ran: ran(),
        results: {
          flash: trialsOf('b-flash', ['success', 'failure', 'excluded']),
          nano: trialsOf('b-nano', ['success', 'success', null])
        }
      },
      {
        task_id: 'checkout',
        ran: ran(),
        results: {
          flash: trialsOf('c-flash', [null, 'success', null]),
          nano: trialsOf('c-nano', [null, null, null])
        }
      }
    ],
    ...overrides
  })
}

const job = (id: string) => ({ source: 'updraft_job', id })

/** The two attempts last asked about. */
const asked = () => compareMock.mock.calls.at(-1)?.slice(0, 2)

async function open(shown = tried()) {
  getMock.mockResolvedValue(shown)
  render(<BenchmarksPage benchmarkId="pilot" onSelectBenchmark={vi.fn()} />)
  fireEvent.click(await screen.findByRole('button', { name: 'Compare attempts at basket' }))
  await screen.findByTestId('attempt-comparison')
  return screen.getByTestId('compare-attempts')
}

/** Pick one side's case, arm or trial, and wait for the two attempts to be compared. */
async function pick(field: 'case' | 'arm' | 'trial', side: 'left' | 'right', value: string) {
  fireEvent.change(screen.getByTestId(`attempt-${field}-${side}`), { target: { value } })
  await screen.findByTestId('attempt-comparison')
}

beforeEach(() => {
  listMock.mockReset().mockResolvedValue({
    items: [],
    window: { since: 's', until: 'u' },
    truncated: false
  })
  getMock.mockReset()
  compareMock
    .mockReset()
    .mockResolvedValue(
      comparison([jobAttempt('s#a'), jobAttempt('s#b')], { level: 'outcome_only' })
    )
  useBenchmarkStore.getState().clear()
})

describe('comparing two attempts at a case', () => {
  it('is offered where two of a case’s jobs have finished', async () => {
    getMock.mockResolvedValue(tried())
    render(<BenchmarksPage benchmarkId="pilot" onSelectBenchmark={vi.fn()} />)
    expect(await screen.findByTestId('task-compare-basket')).toHaveTextContent('Compare')
    expect(screen.queryByTestId('task-compare-checkout')).not.toBeInTheDocument()
    expect(screen.queryByTestId('compare-attempts')).not.toBeInTheDocument()
  })

  it('opens on two arms of the case and takes the reader there', async () => {
    const panel = await open()
    expect(asked()).toEqual([job('s#b-flash-1'), job('s#b-nano-1')])
    expect(within(panel).getByTestId('attempt-comparison')).toBeInTheDocument()
    expect(within(panel).getByRole('heading', { name: 'Compare attempts' })).toHaveFocus()
    expect(within(panel).getByRole('group', { name: 'Left attempt' })).toBeInTheDocument()
    expect(within(panel).getByRole('group', { name: 'Right attempt' })).toBeInTheDocument()
  })

  it('compares two trials of one arm', async () => {
    await open()
    await pick('arm', 'right', 'flash')
    await pick('trial', 'right', '2')
    expect(asked()).toEqual([job('s#b-flash-1'), job('s#b-flash-2')])
    const trials = within(screen.getByTestId('attempt-trial-right')).getAllByRole('option')
    expect(trials.map(option => option.textContent)).toEqual([
      '1 · succeeded',
      '2 · failed',
      '3 · excluded'
    ])
  })

  it('keeps the trial when the arm changes, where that arm ran it', async () => {
    await open()
    await pick('trial', 'left', '2')
    await pick('arm', 'left', 'nano')
    expect(asked()).toEqual([job('s#b-nano-2'), job('s#b-nano-1')])
    expect(screen.getByTestId('attempt-trial-left')).toHaveValue('2')
    // nano has not finished trial 3: it is shown, and cannot be picked.
    expect(within(screen.getByTestId('attempt-trial-left')).getByText('3 · pending')).toBeDisabled()
  })

  it('goes to another case at an attempt that was made of it', async () => {
    await open()
    await pick('case', 'right', 'checkout')
    expect(asked()).toEqual([job('s#b-flash-1'), job('s#c-flash-2')])
    expect(screen.getByTestId('attempt-case-right')).toHaveValue('checkout')
    expect(screen.getByTestId('attempt-arm-right')).toHaveValue('flash')
    expect(screen.getByTestId('attempt-trial-right')).toHaveValue('2')
    // No job of nano's there has finished.
    expect(
      within(screen.getByTestId('attempt-arm-right')).getByRole('option', { name: 'nano' })
    ).toBeDisabled()
  })

  it('starts over when a case is asked for again, and closes', async () => {
    await open()
    await pick('trial', 'left', '2')
    fireEvent.click(screen.getByTestId('task-compare-basket'))
    expect(screen.getByTestId('attempt-trial-left')).toHaveValue('1')
    await screen.findByTestId('attempt-comparison')
    fireEvent.click(screen.getByTestId('compare-attempts-close'))
    expect(screen.queryByTestId('compare-attempts')).not.toBeInTheDocument()
  })

  it('follows a refreshed report, and never compares a trial it does not show', async () => {
    await open()
    // Trial 1 of nano was retried: its first job no longer stands, and the retry is running.
    const [basket, checkout] = tried().tasks
    const waiting = { ...basket.results, nano: trialsOf('b-nano', [null, 'success', null]) }
    getMock.mockResolvedValue(tried({ tasks: [{ ...basket, results: waiting }, checkout] }))
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
    expect(await screen.findByTestId('compare-attempts-unfinished')).toBeInTheDocument()
    expect(screen.queryByTestId('attempt-comparison')).not.toBeInTheDocument()
    expect(screen.getByTestId('attempt-trial-right')).toHaveValue('1')

    // The retry finished: the same pick is now its job.
    const retried = trialsOf('b-nano-retry', ['failure', 'success', null])
    getMock.mockResolvedValue(
      tried({ tasks: [{ ...basket, results: { ...basket.results, nano: retried } }, checkout] })
    )
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
    await waitFor(() => expect(asked()).toEqual([job('s#b-flash-1'), job('s#b-nano-retry-1')]))
    await screen.findByTestId('attempt-comparison')
  })

  it('does not carry over to another benchmark', async () => {
    getMock.mockResolvedValue(tried())
    const { rerender } = render(<BenchmarksPage benchmarkId="pilot" onSelectBenchmark={vi.fn()} />)
    fireEvent.click(await screen.findByTestId('task-compare-basket'))
    await screen.findByTestId('attempt-comparison')
    getMock.mockResolvedValue(tried({ benchmark_id: 'other' }))
    rerender(<BenchmarksPage benchmarkId="other" onSelectBenchmark={vi.fn()} />)
    await screen.findByTestId('task-compare-basket')
    expect(screen.queryByTestId('compare-attempts')).not.toBeInTheDocument()
  })
})
