/**
 * BenchmarksPage against a mocked API: which run opens, the states around a
 * report, and that every card renders the report it is given. What the numbers
 * mean is benchmarkView's to test; this checks the page shows them.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { BenchmarkRunList } from '../../../api'
import { report } from './fixtures'

const listMock = vi.fn()
const getMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return { ...actual, api: { ...actual.api, benchmarks: { list: listMock, get: getMock } } }
})

const { ApiError } = await import('../../../api')
const BenchmarksPage = (await import('../BenchmarksPage')).default
const { useBenchmarkStore } = await import('../../../stores')

function listing(...ids: string[]): BenchmarkRunList {
  return {
    items: ids.map(run_id => ({
      run_id,
      arms: ['baseline', 'flash', 'nano'],
      case_count: 2,
      trials: 1,
      jobs: 6,
      first_finished_at: null,
      last_finished_at: null
    })),
    window: { since: 's', until: 'u' },
    truncated: false
  }
}

beforeEach(() => {
  listMock.mockReset()
  getMock.mockReset()
  useBenchmarkStore.getState().clear()
})

describe('BenchmarksPage', () => {
  it('opens the most recent run when the address names none', async () => {
    listMock.mockResolvedValueOnce(listing('latest', 'older'))
    getMock.mockResolvedValueOnce(report({ run_id: 'latest' }))

    render(<BenchmarksPage runId={null} onSelectRun={vi.fn()} />)

    await screen.findByTestId('card-quality')
    expect(getMock).toHaveBeenCalledWith('latest', expect.anything())
    expect(screen.getByTestId('benchmark-run')).toHaveValue('latest')
  })

  it('opens the run in the address, even one the listing does not have', async () => {
    listMock.mockResolvedValueOnce(listing('latest'))
    getMock.mockResolvedValueOnce(report({ run_id: 'from-link' }))

    render(<BenchmarksPage runId="from-link" onSelectRun={vi.fn()} />)

    await screen.findByTestId('card-quality')
    expect(getMock).toHaveBeenCalledWith('from-link', expect.anything())
    expect(screen.getByTestId('benchmark-run')).toHaveValue('from-link')
  })

  it('picking a run asks to navigate to it', async () => {
    listMock.mockResolvedValueOnce(listing('a', 'b'))
    getMock.mockResolvedValue(report())
    const onSelectRun = vi.fn()

    render(<BenchmarksPage runId="a" onSelectRun={onSelectRun} />)
    await screen.findByTestId('card-quality')
    fireEvent.change(screen.getByTestId('benchmark-run'), { target: { value: 'b' } })

    expect(onSelectRun).toHaveBeenCalledWith('b')
  })

  it('draws a card for each question the brief asks', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    getMock.mockResolvedValueOnce(report())

    render(<BenchmarksPage runId={null} onSelectRun={vi.fn()} />)

    for (const card of ['quality', 'versus', 'cost', 'time', 'tools', 'size', 'tiers', 'cases']) {
      expect(await screen.findByTestId(`card-${card}`)).toBeInTheDocument()
    }
    expect(screen.getByRole('img', { name: 'Hidden-test pass rate per arm' })).toBeInTheDocument()
    expect(screen.getByTestId('benchmark-warnings')).toHaveTextContent('different adapters')
    expect(screen.getByTestId('tier-recommendations')).toHaveTextContent(
      'complex: route to baseline (model-x) — best arm; too few cases'
    )
    expect(screen.getByTestId('tier-recommendations')).toHaveTextContent(
      'routine: none: descriptive only'
    )
    // Every case/arm cell names its result for a screen reader.
    const cases = screen.getByTestId('card-cases')
    expect(within(cases).getAllByText('passed', { selector: '.sr-only' })).toHaveLength(3)
  })

  it('swaps a chart for the same numbers as a table', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    getMock.mockResolvedValueOnce(report())
    render(<BenchmarksPage runId={null} onSelectRun={vi.fn()} />)

    const card = await screen.findByTestId('card-quality')
    fireEvent.click(within(card).getByRole('button', { name: 'Table' }))

    const table = within(card).getByRole('table')
    expect(within(table).getByRole('rowheader', { name: 'flash' })).toBeInTheDocument()
    expect(within(table).getByText('7/10')).toBeInTheDocument()
  })

  it('compares against the arm the reader picks', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    getMock.mockResolvedValueOnce(report())
    render(<BenchmarksPage runId={null} onSelectRun={vi.fn()} />)

    await screen.findByText('Against baseline')
    fireEvent.change(screen.getByTestId('benchmark-baseline'), { target: { value: 'nano' } })

    expect(screen.getByText('Against nano')).toBeInTheDocument()
  })

  it('calls no difference, and says so, when the report allows no ranking', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    const base = report()
    getMock.mockResolvedValueOnce({
      ...base,
      pairs: base.pairs.map(p => ({ ...p, distinguishable: true, ranking_eligible: false }))
    })
    render(<BenchmarksPage runId={null} onSelectRun={vi.fn()} />)

    const card = await screen.findByTestId('card-versus')
    expect(card).toHaveTextContent('Descriptive only')
    expect(card).not.toHaveTextContent('✱')
    fireEvent.click(within(card).getByRole('button', { name: 'Table' }))
    expect(within(card).getAllByText('descriptive only')).toHaveLength(2)
  })

  it('marks a called difference where the report allows ranking', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    getMock.mockResolvedValueOnce(report())
    render(<BenchmarksPage runId={null} onSelectRun={vi.fn()} />)

    const card = await screen.findByTestId('card-versus')
    expect(card).toHaveTextContent('−40 pts ✱')
    expect(card).toHaveTextContent('✱ distinguishable from the baseline')
  })

  it('shows how many jobs priced a step that was not fully priced', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    getMock.mockResolvedValueOnce(report())
    render(<BenchmarksPage runId={null} onSelectRun={vi.fn()} />)

    const card = await screen.findByTestId('card-cost')
    fireEvent.click(within(card).getByRole('button', { name: 'Table' }))
    expect(within(card).getByText('— (7 of 10 priced)')).toBeInTheDocument()
  })

  it('marks a case whose trials were not all graded', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    const base = report()
    const trial = (hidden_test_passed: boolean | null) => ({
      outcome: 'success',
      hidden_test_passed
    })
    const cases = [
      {
        case_id: 'c-1',
        tier: 'routine',
        results: {
          baseline: { outcome: 'success', trials: [trial(true), trial(null), trial(null)] }
        }
      }
    ]
    getMock.mockResolvedValueOnce({ ...base, arms: ['baseline'], cases, trials: 3 })
    render(<BenchmarksPage runId={null} onSelectRun={vi.fn()} />)

    const card = await screen.findByTestId('card-cases')
    expect(card).toHaveTextContent('* Not every trial of that cell was graded')
    expect(
      within(card).getByText('passed, 1/1 passed (1 of 3 trials graded)', { selector: '.sr-only' })
    ).toBeInTheDocument()
  })

  it('shows the grading issues that stop a ranking', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    getMock.mockResolvedValueOnce(
      report({ grading_issues: ['Judge configuration varies within the run.'] })
    )
    render(<BenchmarksPage runId={null} onSelectRun={vi.fn()} />)

    expect(await screen.findByTestId('benchmark-grading-issues')).toHaveTextContent(
      'Judge configuration varies'
    )
  })

  it('leaves out the cards a report has nothing for', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    const base = report({ tiers: undefined })
    const summary = Object.fromEntries(
      Object.entries(base.summary).map(([name, arm]) => [
        name,
        { ...arm, input_size: undefined, cost_per_success: null }
      ])
    )
    getMock.mockResolvedValueOnce({ ...base, summary })
    render(<BenchmarksPage runId={null} onSelectRun={vi.fn()} />)

    await screen.findByTestId('card-quality')
    expect(screen.queryByTestId('card-tiers')).not.toBeInTheDocument()
    expect(screen.queryByTestId('card-size')).not.toBeInTheDocument()
    expect(screen.getByTestId('card-cost')).toHaveTextContent('No arm reported its cost.')
  })

  it('says a run is still in progress', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    getMock.mockResolvedValueOnce(report({ complete: false, pending: 4 }))
    render(<BenchmarksPage runId={null} onSelectRun={vi.fn()} />)

    expect(await screen.findByTestId('benchmark-status')).toHaveTextContent('4 pending')
  })

  it('explains an empty listing', async () => {
    listMock.mockResolvedValueOnce(listing())
    render(<BenchmarksPage runId={null} onSelectRun={vi.fn()} />)

    expect(await screen.findByText('No benchmark runs yet')).toBeInTheDocument()
    expect(getMock).not.toHaveBeenCalled()
  })

  it('offers a retry when the listing fails', async () => {
    listMock
      .mockRejectedValueOnce(new ApiError('table missing', { code: 'agent_jobs_unavailable' }))
      .mockResolvedValueOnce(listing())
    render(<BenchmarksPage runId={null} onSelectRun={vi.fn()} />)

    expect(await screen.findByText('table missing')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    await waitFor(() => expect(listMock).toHaveBeenCalledTimes(2))
  })

  it('offers a retry when a report fails', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    getMock
      .mockRejectedValueOnce(new ApiError('no such run', { code: 'benchmark_run_not_found' }))
      .mockResolvedValueOnce(report())
    render(<BenchmarksPage runId={null} onSelectRun={vi.fn()} />)

    expect(await screen.findByText('no such run')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByTestId('card-quality')).toBeInTheDocument()
  })
})
