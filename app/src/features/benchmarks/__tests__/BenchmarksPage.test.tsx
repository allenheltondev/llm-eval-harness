/**
 * BenchmarksPage against a mocked API: which benchmark opens, the states around a
 * report, and that every card renders the report it is given. What the numbers
 * mean is benchmarkView's to test; this checks the page shows them.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { BenchmarkList } from '../../../api'
import { ran, report } from './fixtures'

const listMock = vi.fn()
const getMock = vi.fn()
const compareAttemptsMock = vi.fn()
const benches = {
  catalog: vi.fn(),
  get: vi.fn(),
  create: vi.fn(),
  addTeam: vi.fn(),
  addTask: vi.fn(),
  dispatch: vi.fn()
}

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      benchmarks: { list: listMock, get: getMock, compareAttempts: compareAttemptsMock },
      benches
    }
  }
})

const { ApiError } = await import('../../../api')
const pageModule = await import('../BenchmarksPage')
const BenchmarksPage = pageModule.default
const { useBenchmarkStore } = await import('../../../stores')

function listing(...ids: string[]): BenchmarkList {
  return {
    items: ids.map(benchmark_id => ({
      benchmark_id,
      arms: ['baseline', 'flash', 'nano'],
      task_count: 2,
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
  compareAttemptsMock.mockReset()
  for (const mock of Object.values(benches)) mock.mockReset()
  benches.get.mockRejectedValue(new ApiError('not a bench', { code: 'not_found', status: 404 }))
  benches.catalog.mockReturnValue(new Promise(() => {}))
  useBenchmarkStore.getState().clear()
})

describe('BenchmarksPage', () => {
  it('opens the most recent benchmark when the address names none', async () => {
    listMock.mockResolvedValueOnce(listing('latest', 'older'))
    getMock.mockResolvedValueOnce(report({ benchmark_id: 'latest' }))

    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)

    await screen.findByTestId('card-quality')
    expect(getMock).toHaveBeenCalledWith('latest', expect.anything())
    expect(screen.getByTestId('benchmark-select')).toHaveValue('latest')
  })

  it('opens the benchmark in the address, even one the listing does not have', async () => {
    listMock.mockResolvedValueOnce(listing('latest'))
    getMock.mockResolvedValueOnce(report({ benchmark_id: 'from-link' }))

    render(<BenchmarksPage benchmarkId="from-link" onSelectBenchmark={vi.fn()} />)

    await screen.findByTestId('card-quality')
    expect(getMock).toHaveBeenCalledWith('from-link', expect.anything())
    expect(screen.getByTestId('benchmark-select')).toHaveValue('from-link')
  })

  it('picking a benchmark asks to navigate to it', async () => {
    listMock.mockResolvedValueOnce(listing('a', 'b'))
    getMock.mockResolvedValue(report())
    const onSelectBenchmark = vi.fn()

    render(<BenchmarksPage benchmarkId="a" onSelectBenchmark={onSelectBenchmark} />)
    await screen.findByTestId('card-quality')
    fireEvent.change(screen.getByTestId('benchmark-select'), { target: { value: 'b' } })

    expect(onSelectBenchmark).toHaveBeenCalledWith('b')
  })

  it('draws a card for each question the brief asks', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    getMock.mockResolvedValueOnce(report())

    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)

    for (const card of ['quality', 'versus', 'cost', 'time', 'tools', 'size', 'tiers', 'tasks']) {
      expect(await screen.findByTestId(`card-${card}`)).toBeInTheDocument()
    }
    expect(screen.getByRole('img', { name: 'Merge-ready rate per arm' })).toBeInTheDocument()
    expect(screen.getByTestId('benchmark-comparable')).toHaveTextContent('1')
    expect(screen.getByTestId('benchmark-warnings')).toHaveTextContent('different adapters')
    expect(screen.getByTestId('tier-recommendations')).toHaveTextContent(
      'complex: route to baseline (model-x) — best arm; too few tasks'
    )
    expect(screen.getByTestId('tier-recommendations')).toHaveTextContent(
      'routine: none: descriptive only'
    )
    // Never applied until the reviewer is calibrated (#95).
    expect(screen.getByTestId('tier-advisory')).toHaveTextContent('nimbus bench calibrate')
    // Every task/arm cell names its result for a screen reader.
    const tasks = screen.getByTestId('card-tasks')
    expect(within(tasks).getAllByText('passed', { selector: '.sr-only' })).toHaveLength(3)
  })

  it('swaps a chart for the same numbers as a table', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    getMock.mockResolvedValueOnce(report())
    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)

    const card = await screen.findByTestId('card-quality')
    fireEvent.click(within(card).getByRole('button', { name: 'Table' }))

    const table = within(card).getByRole('table')
    expect(within(table).getByRole('rowheader', { name: 'flash' })).toBeInTheDocument()
    expect(within(table).getByText('7/10')).toBeInTheDocument()
    // Acceptance and CI beside the headline.
    expect(within(table).getAllByText('70%').length).toBeGreaterThan(0)
    expect(within(table).getAllByText('100%').length).toBeGreaterThan(0)
  })

  it('compares against the arm the reader picks', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    getMock.mockResolvedValueOnce(report())
    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)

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
    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)

    const card = await screen.findByTestId('card-versus')
    expect(card).toHaveTextContent('Descriptive only')
    expect(card).not.toHaveTextContent('✱')
    fireEvent.click(within(card).getByRole('button', { name: 'Table' }))
    expect(within(card).getAllByText('descriptive only')).toHaveLength(2)
  })

  it('marks a called difference where the report allows ranking', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    getMock.mockResolvedValueOnce(report())
    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)

    const card = await screen.findByTestId('card-versus')
    expect(card).toHaveTextContent('−40 pts ✱')
    expect(card).toHaveTextContent('✱ distinguishable from the baseline')
  })

  it('shows how many jobs priced a step that was not fully priced', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    getMock.mockResolvedValueOnce(report())
    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)

    const card = await screen.findByTestId('card-cost')
    fireEvent.click(within(card).getByRole('button', { name: 'Table' }))
    expect(within(card).getByText('— (7 of 10 priced)')).toBeInTheDocument()
  })

  it('marks a task whose trials were not all graded', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    const base = report()
    const trial = (merge_ready: boolean | null) => ({ outcome: 'success', merge_ready })
    const tasks = [
      {
        task_id: 't-1',
        tier: 'routine',
        ran: ran(),
        results: {
          baseline: { outcome: 'success', trials: [trial(true), trial(null), trial(null)] }
        }
      }
    ]
    getMock.mockResolvedValueOnce({ ...base, arms: ['baseline'], tasks, trials: 3 })
    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)

    const card = await screen.findByTestId('card-tasks')
    expect(card).toHaveTextContent('* Not every trial of that cell was graded')
    expect(
      within(card).getByText('passed, 1/1 passed (1 of 3 trials graded)', { selector: '.sr-only' })
    ).toBeInTheDocument()
  })

  it('shows the grading issues that stop a ranking', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    getMock.mockResolvedValueOnce(
      report({ grading_issues: ['Reviewer varies within the benchmark.'] })
    )
    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)

    expect(await screen.findByTestId('benchmark-grading-issues')).toHaveTextContent(
      'Reviewer varies'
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
    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)

    await screen.findByTestId('card-quality')
    expect(screen.queryByTestId('card-tiers')).not.toBeInTheDocument()
    expect(screen.queryByTestId('card-size')).not.toBeInTheDocument()
    expect(screen.getByTestId('card-cost')).toHaveTextContent('No arm reported its cost.')
  })

  it('says a benchmark is still in progress', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    getMock.mockResolvedValueOnce(report({ complete: false, pending: 4 }))
    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)

    expect(await screen.findByTestId('benchmark-status')).toHaveTextContent('4 pending')
  })

  it('explains an empty listing', async () => {
    listMock.mockResolvedValueOnce(listing())
    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)

    expect(await screen.findByText('No benchmarks yet')).toBeInTheDocument()
    expect(getMock).not.toHaveBeenCalled()
  })

  it('offers a retry when the listing fails', async () => {
    listMock
      .mockRejectedValueOnce(new ApiError('table missing', { code: 'agent_jobs_unavailable' }))
      .mockResolvedValueOnce(listing())
    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)

    expect(await screen.findByText('table missing')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    await waitFor(() => expect(listMock).toHaveBeenCalledTimes(2))
  })

  it('offers a retry when a report fails', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    getMock
      .mockRejectedValueOnce(new ApiError('no such benchmark', { code: 'internal_error' }))
      .mockResolvedValueOnce(report())
    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)

    expect(await screen.findByText('no such benchmark')).toBeInTheDocument()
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
      workflows: [{ id: 'build', builders: [], actors: ['allen'] }],
      issues: [],
      issuesTruncated: false
    })
    benches.create.mockResolvedValueOnce({ benchmark_id: 'okra' })
    const onSelectBenchmark = vi.fn()
    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={onSelectBenchmark} />)

    fireEvent.click(await screen.findByTestId('new-bench-open'))
    expect(await screen.findByTestId('new-bench')).toBeInTheDocument()
    expect(screen.getByTestId('new-bench-open')).toBeDisabled()
    fireEvent.click(await screen.findByRole('button', { name: 'Create' }))

    await waitFor(() => expect(onSelectBenchmark).toHaveBeenCalledWith('okra'))
    expect(screen.queryByTestId('new-bench')).not.toBeInTheDocument()
  })

  it('offers a new benchmark when there are none at all, and closes it on Cancel', async () => {
    listMock.mockResolvedValueOnce(listing())
    benches.catalog.mockResolvedValue({
      repository: 'acme/sandbox',
      private: true,
      workflows: [{ id: 'build', builders: [], actors: ['allen'] }],
      issues: [],
      issuesTruncated: false
    })
    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)
    fireEvent.click(await screen.findByTestId('new-bench-open'))
    expect(await screen.findByTestId('new-bench')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByTestId('new-bench')).not.toBeInTheDocument()
  })

  it('offers a new benchmark beside an open one', async () => {
    listMock.mockResolvedValue(listing('pilot'))
    getMock.mockResolvedValue(report())
    render(<BenchmarksPage benchmarkId="pilot" onSelectBenchmark={vi.fn()} />)
    await screen.findByTestId('card-tasks')
    fireEvent.click(screen.getByTestId('new-bench-open'))
    expect(await screen.findByTestId('new-bench')).toBeInTheDocument()
  })

  it('shows the builder for a stored bench, and no error while it has nothing to report', async () => {
    listMock.mockResolvedValueOnce(listing('okra'))
    getMock.mockRejectedValue(new ApiError('nothing yet', { code: 'not_found', status: 404 }))
    benches.get.mockReset().mockResolvedValue({
      benchmark_id: 'okra',
      repository: 'acme/sandbox',
      workflow: 'build',
      trials: 1,
      actor: 'allen',
      teams: [],
      tasks: [],
      created_at: 'c',
      updated_at: 'u',
      version: 0,
      progress: { dispatched: 0, refused: 0, unsent: 0 }
    })
    render(<BenchmarksPage benchmarkId="okra" onSelectBenchmark={vi.fn()} />)

    expect(await screen.findByTestId('bench-editor')).toBeInTheDocument()
    expect(screen.queryByText('nothing yet')).not.toBeInTheDocument()
  })

  it('says nothing has finished instead of drawing empty charts, and still lists the tasks', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    const base = report()
    const summary = Object.fromEntries(
      Object.entries(base.summary).map(([name, arm]) => [name, { ...arm, decided: 0 }])
    )
    getMock.mockResolvedValueOnce({ ...base, summary })
    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)

    expect(await screen.findByTestId('benchmark-nothing-finished')).toBeInTheDocument()
    expect(screen.queryByTestId('card-quality')).not.toBeInTheDocument()
    expect(screen.getByTestId('card-tasks')).toBeInTheDocument()
  })

  it('draws each tag’s rates when the report has them', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    const rate = { rate: 0.5, interval: [0.1, 0.9] as [number, number], successes: 1, trials: 2 }
    getMock.mockResolvedValueOnce(
      report({
        tags: {
          payments: {
            tasks: 2,
            arms: { baseline: { success_rate: rate, merge_ready_rate: rate } }
          }
        }
      })
    )
    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)
    const card = await screen.findByTestId('card-tags')
    expect(card).toHaveTextContent('payments (2)')
    expect(card).toHaveTextContent('50%')
  })

  it('counts arms and tasks in the benchmark picker', () => {
    expect(pageModule.count(1, 'task')).toBe('1 task')
    expect(pageModule.count(3, 'arm')).toBe('3 arms')
    expect(pageModule.count(0, 'task')).toBe('0 tasks')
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
  render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)
  await screen.findByTestId('tier-recommendations')
  expect(screen.queryByTestId('tier-advisory')).not.toBeInTheDocument()
})

describe('what each task ran', () => {
  it('shows each task’s ran status beside it, and why a trial was excluded', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    const base = report()
    getMock.mockResolvedValueOnce({
      ...base,
      tasks: [
        {
          ...base.tasks[0],
          ran: ran({
            status: 'differs',
            base_sha: null,
            base_shas: ['a'.repeat(40), 'c'.repeat(40)]
          }),
          results: {
            ...base.tasks[0].results,
            flash: { outcome: 'excluded', excluded_reason: 'not_attributable' }
          }
        },
        base.tasks[1]
      ]
    })
    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)
    expect(await screen.findByTestId('task-ran-t-2')).toHaveTextContent('differs')
    expect(screen.getByTestId('task-ran-t-1')).toHaveTextContent('unreported')
    expect(screen.getByText('excluded: the failure was not the agent’s')).toBeInTheDocument()
  })

  it('names a comparable task by its starting commit', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    getMock.mockResolvedValueOnce(report())
    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)
    expect(await screen.findByTestId('task-ran-t-2')).toHaveTextContent('aaaaaaa')
  })
})

describe('comparing two attempts (#122)', () => {
  /** A report whose cells carry the job refs the compare picks are keyed by. */
  function reportWithJobRefs() {
    const base = report()
    return {
      ...base,
      arms: ['baseline', 'flash'],
      tasks: [
        {
          task_id: 't-1',
          tier: 'routine',
          ran: ran(),
          results: {
            baseline: { outcome: 'success', id: 'stack#job-a' },
            flash: {
              outcome: 'success',
              trials: [
                { outcome: 'success', id: 'stack#job-b', trial: 1 },
                { outcome: 'failure', id: 'stack#job-c', trial: 2 }
              ]
            }
          }
        }
      ]
    }
  }

  async function openTasksCard() {
    listMock.mockResolvedValueOnce(listing('pilot'))
    getMock.mockResolvedValueOnce(reportWithJobRefs())
    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)
    return screen.findByTestId('card-tasks')
  }

  it('offers a compare toggle that enters and leaves compare mode', async () => {
    const card = await openTasksCard()
    const toggle = within(card).getByTestId('tasks-compare-toggle')
    expect(toggle).toHaveTextContent('Compare attempts')
    expect(within(card).queryByTestId('tasks-compare-panel')).not.toBeInTheDocument()

    fireEvent.click(toggle)
    expect(within(card).getByTestId('tasks-compare-panel')).toBeInTheDocument()
    expect(toggle).toHaveTextContent('Exit compare')

    fireEvent.click(toggle)
    expect(within(card).queryByTestId('tasks-compare-panel')).not.toBeInTheDocument()
  })

  it('lists one pick per trial in compare mode', async () => {
    const card = await openTasksCard()
    fireEvent.click(within(card).getByTestId('tasks-compare-toggle'))

    // baseline has a single job; flash has two trials.
    expect(within(card).getByTestId('compare-pick-stack#job-a')).toBeInTheDocument()
    expect(within(card).getByTestId('compare-pick-stack#job-b')).toBeInTheDocument()
    expect(within(card).getByTestId('compare-pick-stack#job-c')).toBeInTheDocument()
  })

  it('offers no pick where a cell reports no job id', async () => {
    listMock.mockResolvedValueOnce(listing('pilot'))
    getMock.mockResolvedValueOnce(report())
    render(<BenchmarksPage benchmarkId={null} onSelectBenchmark={vi.fn()} />)
    const card = await screen.findByTestId('card-tasks')
    fireEvent.click(within(card).getByTestId('tasks-compare-toggle'))

    expect(within(card).getAllByText('no job id').length).toBeGreaterThan(0)
    expect(within(card).queryByTestId(/^compare-pick-/)).not.toBeInTheDocument()
  })

  it('compares the two picked attempts as updraft jobs and shows the result', async () => {
    const card = await openTasksCard()
    fireEvent.click(within(card).getByTestId('tasks-compare-toggle'))

    const run = within(card).getByTestId('tasks-compare-run')
    expect(run).toBeDisabled()

    fireEvent.click(within(card).getByTestId('compare-pick-stack#job-a'))
    fireEvent.click(within(card).getByTestId('compare-pick-stack#job-b'))
    expect(run).toBeEnabled()
    expect(within(card).getAllByTestId('compare-picked')).toHaveLength(2)

    compareAttemptsMock.mockResolvedValueOnce({
      attempts: [
        {
          source: 'updraft_job',
          evidence_level: 'step_summary',
          identity: {
            attempt_id: 'stack#job-a',
            task_id: 't-1',
            benchmark_id: 'pilot',
            arm: 'baseline',
            trial: null,
            repository: 'org/repo',
            issue: 122,
            kind: 'implement'
          },
          starting_revision: 'abc123',
          task_fingerprint: 'fp',
          task_fingerprint_kind: 'issue',
          outcome: { status: 'finished', outcome_class: 'success' },
          credited_step: null,
          steps: [],
          usage: null,
          missing_fields: []
        },
        {
          source: 'updraft_job',
          evidence_level: 'step_summary',
          identity: {
            attempt_id: 'stack#job-b',
            task_id: 't-1',
            benchmark_id: 'pilot',
            arm: 'flash',
            trial: 1,
            repository: 'org/repo',
            issue: 122,
            kind: 'implement'
          },
          starting_revision: 'abc123',
          task_fingerprint: 'fp',
          task_fingerprint_kind: 'issue',
          outcome: { status: 'finished', outcome_class: 'success' },
          credited_step: null,
          steps: [],
          usage: null,
          missing_fields: []
        }
      ],
      flags: [],
      paired_conclusion: { level: 'outcome_only', allowed: true, reasons: [] }
    })
    fireEvent.click(run)

    await within(card).findByTestId('tasks-comparison-result')
    expect(compareAttemptsMock).toHaveBeenCalledWith({
      left: { id: 'stack#job-a', source: 'updraft_job' },
      right: { id: 'stack#job-b', source: 'updraft_job' }
    })
    expect(within(card).getByTestId('attempt-compare-view')).toBeInTheDocument()
  })

  it('shows the error when the comparison request fails', async () => {
    const card = await openTasksCard()
    fireEvent.click(within(card).getByTestId('tasks-compare-toggle'))
    fireEvent.click(within(card).getByTestId('compare-pick-stack#job-a'))
    fireEvent.click(within(card).getByTestId('compare-pick-stack#job-b'))

    compareAttemptsMock.mockRejectedValueOnce(new Error('The left attempt is not available to you'))
    fireEvent.click(within(card).getByTestId('tasks-compare-run'))

    expect(await within(card).findByText('The left attempt is not available to you')).toBeInTheDocument()
    expect(within(card).queryByTestId('tasks-comparison-result')).not.toBeInTheDocument()
  })

  it('keeps at most two picks, dropping the oldest', async () => {
    const card = await openTasksCard()
    fireEvent.click(within(card).getByTestId('tasks-compare-toggle'))

    fireEvent.click(within(card).getByTestId('compare-pick-stack#job-a'))
    fireEvent.click(within(card).getByTestId('compare-pick-stack#job-b'))
    fireEvent.click(within(card).getByTestId('compare-pick-stack#job-c'))

    const picked = within(card).getAllByTestId('compare-picked')
    expect(picked).toHaveLength(2)
    expect(within(card).getByTestId('compare-pick-stack#job-a')).toHaveAttribute(
      'aria-pressed',
      'false'
    )
    expect(within(card).getByTestId('compare-pick-stack#job-b')).toHaveAttribute(
      'aria-pressed',
      'true'
    )
    expect(within(card).getByTestId('compare-pick-stack#job-c')).toHaveAttribute(
      'aria-pressed',
      'true'
    )
  })
})
