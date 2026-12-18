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
const benches = {
  catalog: vi.fn(),
  get: vi.fn(),
  create: vi.fn(),
  addArm: vi.fn(),
  addCase: vi.fn(),
  dispatch: vi.fn()
}

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: { ...actual.api, benchmarks: { list: listMock, get: getMock }, benches }
  }
})

const { ApiError } = await import('../../../api')
const pageModule = await import('../BenchmarksPage')
const BenchmarksPage = pageModule.default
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
  for (const mock of Object.values(benches)) mock.mockReset()
  benches.get.mockRejectedValue(new ApiError('not a bench', { code: 'not_found', status: 404 }))
  benches.catalog.mockReturnValue(new Promise(() => {}))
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
    // Never applied until the judge is calibrated (#95).
    expect(screen.getByTestId('tier-advisory')).toHaveTextContent('nimbus bench calibrate')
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

describe('building in the app', () => {
  it('opens the new-benchmark form, and goes to the bench it creates', async () => {
    listMock.mockResolvedValue(listing('pilot'))
    getMock.mockResolvedValue(report())
    benches.catalog.mockResolvedValue({
      repository: 'acme/sandbox',
      private: true,
      configVersion: 3,
      workflows: [{ id: 'build', builders: [], judges: [], actors: ['allen'] }],
      issues: [],
      issuesTruncated: false,
      hiddenRefs: [],
      hiddenRefsTruncated: false
    })
    benches.create.mockResolvedValueOnce({ run_id: 'okra' })
    const onSelectRun = vi.fn()
    render(<BenchmarksPage runId={null} onSelectRun={onSelectRun} />)

    fireEvent.click(await screen.findByTestId('new-bench-open'))
    expect(await screen.findByTestId('new-bench')).toBeInTheDocument()
    expect(screen.getByTestId('new-bench-open')).toBeDisabled()
    fireEvent.click(await screen.findByRole('button', { name: 'Create' }))

    await waitFor(() => expect(onSelectRun).toHaveBeenCalledWith('okra'))
    expect(screen.queryByTestId('new-bench')).not.toBeInTheDocument()
  })

  it('offers a new benchmark when there are no runs at all, and closes it on Cancel', async () => {
    listMock.mockResolvedValueOnce(listing())
    benches.catalog.mockResolvedValue({
      repository: 'acme/sandbox',
      private: true,
      configVersion: 3,
      workflows: [{ id: 'build', builders: [], judges: [], actors: ['allen'] }],
      issues: [],
      issuesTruncated: false,
      hiddenRefs: [],
      hiddenRefsTruncated: false
    })
    render(<BenchmarksPage runId={null} onSelectRun={vi.fn()} />)
    fireEvent.click(await screen.findByTestId('new-bench-open'))
    expect(await screen.findByTestId('new-bench')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByTestId('new-bench')).not.toBeInTheDocument()
  })

  it('offers a new benchmark beside an open run', async () => {
    listMock.mockResolvedValue(listing('pilot'))
    getMock.mockResolvedValue(report())
    render(<BenchmarksPage runId="pilot" onSelectRun={vi.fn()} />)
    await screen.findByTestId('card-cases')
    fireEvent.click(screen.getByTestId('new-bench-open'))
    expect(await screen.findByTestId('new-bench')).toBeInTheDocument()
  })

  it('shows the builder for a stored bench, and no error while it has nothing to report', async () => {
    listMock.mockResolvedValueOnce(listing('okra'))
    getMock.mockRejectedValue(new ApiError('nothing yet', { code: 'not_found', status: 404 }))
    benches.get.mockReset().mockResolvedValue({
      run_id: 'okra',
      repository: 'acme/sandbox',
      workflow: 'build',
      actor: 'allen',
      config_version: 3,
      trials: 1,
      judge: null,
      arms: {},
      cases: [],
      created_at: 'c',
      updated_at: 'u',
      version: 0,
      progress: { dispatched: 0, refused: 0, unsent: 0 }
    })
    render(<BenchmarksPage runId="okra" onSelectRun={vi.fn()} />)

    expect(await screen.findByTestId('bench-editor')).toBeInTheDocument()
    expect(screen.queryByText('nothing yet')).not.toBeInTheDocument()
  })

  it('says nothing has finished instead of drawing empty charts, and still lists the cases', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    const base = report()
    const summary = Object.fromEntries(
      Object.entries(base.summary).map(([name, arm]) => [name, { ...arm, decided: 0 }])
    )
    getMock.mockResolvedValueOnce({ ...base, summary })
    render(<BenchmarksPage runId={null} onSelectRun={vi.fn()} />)

    expect(await screen.findByTestId('benchmark-nothing-finished')).toBeInTheDocument()
    expect(screen.queryByTestId('card-quality')).not.toBeInTheDocument()
    expect(screen.getByTestId('card-cases')).toBeInTheDocument()
  })

  it('draws each tag’s rates when the report has them', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    const rate = { rate: 0.5, interval: [0.1, 0.9] as [number, number], successes: 1, trials: 2 }
    getMock.mockResolvedValueOnce(
      report({
        tags: {
          payments: {
            cases: 2,
            arms: { baseline: { success_rate: rate, hidden_test_pass_rate: rate } }
          }
        }
      })
    )
    render(<BenchmarksPage runId={null} onSelectRun={vi.fn()} />)
    const card = await screen.findByTestId('card-tags')
    expect(card).toHaveTextContent('payments (2)')
    expect(card).toHaveTextContent('50%')
  })

  it('counts arms and cases in the run picker', () => {
    expect(pageModule.count(1, 'case')).toBe('1 case')
    expect(pageModule.count(3, 'arm')).toBe('3 arms')
    expect(pageModule.count(0, 'case')).toBe('0 cases')
  })
})

it('says nothing of calibration where no recommendation is advisory (an older server)', async () => {
  listMock.mockResolvedValueOnce(listing('pilot'))
  const base = report()
  const tiers = Object.fromEntries(
    Object.entries(base.tiers ?? {}).map(([tier, entry]) => [
      tier,
      {
        ...entry,
        recommendation: entry.recommendation && { ...entry.recommendation, advisory: undefined }
      }
    ])
  )
  getMock.mockResolvedValueOnce({ ...base, tiers })
  render(<BenchmarksPage runId={null} onSelectRun={vi.fn()} />)
  await screen.findByTestId('tier-recommendations')
  expect(screen.queryByTestId('tier-advisory')).not.toBeInTheDocument()
})

describe('the starting commit (#94)', () => {
  it('shows each case base beside it, and why a trial was excluded', async () => {
    const a = 'a'.repeat(40)
    listMock.mockResolvedValueOnce(listing('pilot'))
    const base = report()
    getMock.mockResolvedValueOnce({
      ...base,
      cases: [
        {
          ...base.cases[0],
          base: { planned: a, observed: [a, 'b'.repeat(40)], status: 'mismatch' as const },
          results: {
            ...base.cases[0].results,
            flash: { outcome: 'excluded', excluded_reason: 'base_mismatch', base_check: 'mismatch' }
          }
        },
        { ...base.cases[1], base: { planned: null, observed: [], status: 'unpinned' as const } }
      ]
    })
    render(<BenchmarksPage runId={null} onSelectRun={vi.fn()} />)
    expect(await screen.findByTestId('case-base-c-2')).toHaveTextContent('base mismatch')
    expect(screen.getByTestId('case-base-c-1')).toHaveTextContent('unpinned')
    expect(
      screen.getByText('excluded: started from another commit than its case')
    ).toBeInTheDocument()
  })

  it('shows nothing beside a case from a server that predates bases', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    getMock.mockResolvedValueOnce(report())
    render(<BenchmarksPage runId={null} onSelectRun={vi.fn()} />)
    await screen.findByTestId('card-cases')
    expect(screen.queryByTestId('case-base-c-2')).not.toBeInTheDocument()
  })
})
