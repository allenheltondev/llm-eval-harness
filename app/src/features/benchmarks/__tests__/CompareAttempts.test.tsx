/**
 * Comparing two attempts at a benchmark task, from the Benchmarks page: which tasks offer it,
 * what it opens on, and that each pick -- task, arm, trial -- asks for that pair of jobs.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'
import type { BenchmarkCellResult, BenchmarkReport, BenchmarkTrialResult } from '../../../api'
import { comparison, updraftJob } from '../../../components/__tests__/attemptFixtures'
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
      benchmarks: { list: listMock, get: getMock },
      benches: { ...actual.api.benches, get: vi.fn().mockRejectedValue(new Error('no bench')) },
      trajectories: { compare: compareMock }
    }
  }
})

const { default: BenchmarksPage } = await import('../BenchmarksPage')
const { useBenchmarkStore } = await import('../../../stores')

/** A cell of finished trials, by job id; `null` for one still running. */
function trials(...ids: (string | null)[]): BenchmarkCellResult {
  const results: BenchmarkTrialResult[] = ids.map((id, index) => ({
    outcome: id ? 'success' : 'pending',
    id,
    trial: index + 1
  }))
  return { ...results[0], trials: results }
}

const REPORT: Partial<BenchmarkReport> = {
  arms: ['baseline', 'flash', 'nano'],
  trials: 2,
  tasks: [
    {
      task_id: 'tax',
      ran: ran(),
      results: {
        baseline: trials('s#tax-b1', 's#tax-b2'),
        flash: trials('s#tax-f1', null),
        nano: trials(null, null)
      }
    },
    {
      task_id: 'login',
      ran: ran(),
      results: { baseline: trials('s#login-b1', 's#login-b2'), flash: trials(null, null) }
    },
    { task_id: 'search', ran: ran(), results: { baseline: trials('s#search-b1', null) } }
  ]
}

async function openPage() {
  render(<BenchmarksPage benchmarkId="pilot" onSelectBenchmark={vi.fn()} />)
  await screen.findByTestId('card-tasks')
}

const panel = () => within(screen.getByTestId('compare-attempts'))
/** One side's picks: its group, then its arm and trial selects. */
const side = (name: 'Left attempt' | 'Right attempt') =>
  within(panel().getByRole('group', { name }))
const pick = (select: HTMLElement, value: string) => fireEvent.change(select, { target: { value } })
/** The pair last asked for, as job ids. */
const lastPair = () => {
  const [left, right] = compareMock.mock.calls[compareMock.mock.calls.length - 1]
  expect([left.source, right.source]).toEqual(['updraft_job', 'updraft_job'])
  return [left.id, right.id]
}

beforeEach(() => {
  listMock.mockReset().mockResolvedValue({
    items: [],
    window: { since: 's', until: 'u' },
    truncated: false
  })
  getMock.mockReset().mockResolvedValue(report(REPORT))
  // Never settles: only the test that reads the comparison answers it.
  compareMock.mockReset().mockReturnValue(new Promise(() => {}))
  useBenchmarkStore.getState().clear()
})

describe('comparing two attempts at a task', () => {
  it('is offered for each task with two finished attempts', async () => {
    await openPage()

    expect(screen.getByRole('button', { name: 'Compare attempts of tax' })).toBeEnabled()
    expect(screen.getByRole('button', { name: 'Compare attempts of login' })).toBeEnabled()
    const search = screen.getByRole('button', { name: 'Compare attempts of search' })
    expect(search).toBeDisabled()
    expect(search).toHaveAttribute('title', 'Needs two finished attempts')
    expect(screen.queryByTestId('compare-attempts')).not.toBeInTheDocument()
    expect(compareMock).not.toHaveBeenCalled()
  })

  it('opens on two arms’ first trials, takes focus, and shows what they recorded', async () => {
    compareMock.mockResolvedValueOnce(comparison([updraftJob('a'), updraftJob('b')]))
    await openPage()
    fireEvent.click(screen.getByTestId('compare-attempts-tax'))

    expect(panel().getByRole('heading', { name: 'Compare two attempts' })).toHaveFocus()
    expect(panel().getByLabelText('Task')).toHaveValue('tax')
    expect(side('Left attempt').getByLabelText('Arm')).toHaveValue('baseline')
    expect(side('Right attempt').getByLabelText('Arm')).toHaveValue('flash')
    expect(lastPair()).toEqual(['s#tax-b1', 's#tax-f1'])
    expect(await panel().findByTestId('attempt-verdict')).toHaveTextContent('Only the outcomes')
    expect(panel().getByTestId('attempt-facts')).toHaveTextContent('Starting revision')
  })

  it('opens on two trials of the only arm that has finished', async () => {
    await openPage()
    fireEvent.click(screen.getByTestId('compare-attempts-login'))
    expect(lastPair()).toEqual(['s#login-b1', 's#login-b2'])
    expect(side('Right attempt').getByLabelText('Trial')).toHaveDisplayValue('2 (success)')
  })

  it('compares the arm and trial picked on each side', async () => {
    await openPage()
    fireEvent.click(screen.getByTestId('compare-attempts-tax'))

    pick(side('Left attempt').getByLabelText('Trial'), 's#tax-b2')
    expect(lastPair()).toEqual(['s#tax-b2', 's#tax-f1'])

    // Picking the other side's arm picks its other trial, not the same attempt twice.
    pick(side('Right attempt').getByLabelText('Arm'), 'baseline')
    expect(lastPair()).toEqual(['s#tax-b2', 's#tax-b1'])

    // With no other trial finished, the same attempt it is: the server says what that shows.
    pick(side('Right attempt').getByLabelText('Arm'), 'flash')
    pick(side('Left attempt').getByLabelText('Arm'), 'flash')
    expect(lastPair()).toEqual(['s#tax-f1', 's#tax-f1'])
  })

  it('lists attempts still running without letting them be picked', async () => {
    await openPage()
    fireEvent.click(screen.getByTestId('compare-attempts-tax'))

    const right = side('Right attempt')
    expect(right.getByRole('option', { name: '2 (pending)' })).toBeDisabled()
    expect(right.getByRole('option', { name: '1 (success)' })).toBeEnabled()
    expect(right.getByRole('option', { name: 'nano' })).toBeDisabled()
  })

  it('moves to another task with its own opening pair, leaving focus on the task', async () => {
    await openPage()
    fireEvent.click(screen.getByTestId('compare-attempts-tax'))
    pick(side('Left attempt').getByLabelText('Trial'), 's#tax-b2')

    const tasks = panel().getByLabelText('Task')
    expect(
      within(tasks)
        .getAllByRole('option')
        .map(option => option.textContent)
    ).toEqual(['login', 'tax'])
    tasks.focus()
    pick(tasks, 'login')
    expect(lastPair()).toEqual(['s#login-b1', 's#login-b2'])
    expect(tasks).toHaveFocus()

    // Asking from another row moves the open panel there, and brings it back into view.
    fireEvent.click(screen.getByTestId('compare-attempts-tax'))
    expect(panel().getByLabelText('Task')).toHaveValue('tax')
    expect(panel().getByRole('heading', { name: 'Compare two attempts' })).toHaveFocus()
  })

  it('says so when a refresh leaves the task with fewer than two', async () => {
    await openPage()
    fireEvent.click(screen.getByTestId('compare-attempts-login'))
    getMock.mockResolvedValueOnce(report({ ...REPORT, tasks: [REPORT.tasks![0]] }))
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))

    expect(await panel().findByText(/fewer than two finished attempts/)).toBeInTheDocument()
  })

  it('closes', async () => {
    await openPage()
    fireEvent.click(screen.getByTestId('compare-attempts-tax'))
    fireEvent.click(panel().getByRole('button', { name: 'Close' }))
    expect(screen.queryByTestId('compare-attempts')).not.toBeInTheDocument()
  })
})
