/** benchmarkStore: the benchmark list, opening one, stale responses, the baseline, building. */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { BenchmarkList, BenchmarkReport, StoredBench } from '../../api'

const listMock = vi.fn()
const getMock = vi.fn()
const benches = {
  catalog: vi.fn(),
  get: vi.fn(),
  create: vi.fn(),
  addTeam: vi.fn(),
  addTask: vi.fn(),
  dispatch: vi.fn(),
  preflight: vi.fn()
}
const compareMock = vi.fn()

vi.mock('../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      benchmarks: { list: listMock, get: getMock, compare: compareMock },
      benches
    }
  }
})

const { ApiError } = await import('../../api')
const { preflight } = await import('../../features/benchmarks/__tests__/fixtures')
const { useBenchmarkStore, selectBaseline, INITIAL_BENCHMARK_STATE, MAX_DISPATCH_ROUNDS } =
  await import('../benchmarkStore')

function report(benchmarkId: string, arms = ['baseline', 'flash']): BenchmarkReport {
  return {
    benchmark_id: benchmarkId,
    primary_metric: 'merge_ready_rate',
    arms,
    trials: 1,
    tasks: [],
    summary: {},
    pairs: [],
    pending: 0,
    complete: true,
    warnings: []
  }
}

function listing(...ids: string[]): BenchmarkList {
  return {
    items: ids.map(benchmark_id => ({
      benchmark_id,
      arms: ['a'],
      task_count: 1,
      trials: 1,
      jobs: 1,
      first_finished_at: null,
      last_finished_at: null
    })),
    window: { since: 's', until: 'u' },
    truncated: false
  }
}

/** A promise and the functions that settle it. */
function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (error: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

beforeEach(() => {
  listMock.mockReset()
  getMock.mockReset()
  compareMock.mockReset()
  for (const mock of Object.values(benches)) mock.mockReset()
  // A benchmark not built in the app has no stored bench.
  benches.get.mockRejectedValue(new ApiError('no bench', { code: 'not_found', status: 404 }))
  useBenchmarkStore.getState().clear()
})

describe('the benchmark list', () => {
  it('loads the benchmark list and whether it was cut short', async () => {
    listMock.mockResolvedValueOnce({ ...listing('r1', 'r2'), truncated: true })

    const loading = useBenchmarkStore.getState().loadBenchmarks()
    expect(useBenchmarkStore.getState().benchmarksLoading).toBe(true)
    await loading

    const state = useBenchmarkStore.getState()
    expect(state.benchmarks.map(b => b.benchmark_id)).toEqual(['r1', 'r2'])
    expect(state.truncated).toBe(true)
    expect(state.benchmarksLoaded).toBe(true)
    expect(state.benchmarksLoading).toBe(false)
    expect(state.benchmarksError).toBeNull()
  })

  it('records a failed listing as an error, and clears it on the next try', async () => {
    listMock.mockRejectedValueOnce(
      new ApiError('no table', { code: 'agent_jobs_unavailable', status: 503 })
    )
    await useBenchmarkStore.getState().loadBenchmarks()
    expect(useBenchmarkStore.getState().benchmarksError).toEqual({
      code: 'agent_jobs_unavailable',
      message: 'no table'
    })
    expect(useBenchmarkStore.getState().benchmarksLoaded).toBe(true)
    expect(useBenchmarkStore.getState().benchmarksLoading).toBe(false)

    listMock.mockResolvedValueOnce(listing('r1'))
    await useBenchmarkStore.getState().loadBenchmarks()
    expect(useBenchmarkStore.getState().benchmarksError).toBeNull()
  })
})

describe('opening a benchmark', () => {
  it('fetches the report of the benchmark opened', async () => {
    getMock.mockResolvedValueOnce(report('r1'))

    const opening = useBenchmarkStore.getState().openBenchmark('r1')
    expect(useBenchmarkStore.getState()).toMatchObject({ benchmarkId: 'r1', reportLoading: true })
    await opening

    expect(getMock).toHaveBeenCalledWith('r1', { signal: expect.any(AbortSignal) })
    expect(useBenchmarkStore.getState()).toMatchObject({
      benchmarkId: 'r1',
      reportLoading: false,
      reportError: null
    })
    expect(useBenchmarkStore.getState().report?.benchmark_id).toBe('r1')
  })

  it('does not refetch the benchmark already open', async () => {
    getMock.mockResolvedValueOnce(report('r1'))
    await useBenchmarkStore.getState().openBenchmark('r1')
    await useBenchmarkStore.getState().openBenchmark('r1')
    expect(getMock).toHaveBeenCalledTimes(1)
  })

  it('keeps the last benchmark asked for when an earlier report arrives late', async () => {
    const slow = deferred<BenchmarkReport>()
    getMock.mockReturnValueOnce(slow.promise).mockResolvedValueOnce(report('r2'))

    const first = useBenchmarkStore.getState().openBenchmark('r1')
    const firstSignal: AbortSignal = getMock.mock.calls[0][1].signal
    await useBenchmarkStore.getState().openBenchmark('r2')
    expect(firstSignal.aborted).toBe(true)
    slow.resolve(report('r1'))
    await first

    expect(useBenchmarkStore.getState().benchmarkId).toBe('r2')
    expect(useBenchmarkStore.getState().report?.benchmark_id).toBe('r2')
    expect(useBenchmarkStore.getState().reportLoading).toBe(false)
  })

  it('ignores a late failure of a report no longer wanted', async () => {
    const slow = deferred<BenchmarkReport>()
    getMock.mockReturnValueOnce(slow.promise).mockResolvedValueOnce(report('r2'))

    const first = useBenchmarkStore.getState().openBenchmark('r1')
    await useBenchmarkStore.getState().openBenchmark('r2')
    slow.reject(new ApiError('boom', { code: 'internal_error', status: 500 }))
    await first

    expect(useBenchmarkStore.getState().reportError).toBeNull()
    expect(useBenchmarkStore.getState().report?.benchmark_id).toBe('r2')
  })

  it('drops the previous benchmark’s report at once when another opens', async () => {
    getMock.mockResolvedValueOnce(report('r1'))
    await useBenchmarkStore.getState().openBenchmark('r1')
    const pending = deferred<BenchmarkReport>()
    getMock.mockReturnValueOnce(pending.promise)

    const opening = useBenchmarkStore.getState().openBenchmark('r2')
    expect(useBenchmarkStore.getState().report).toBeNull()
    pending.resolve(report('r2'))
    await opening
  })

  it('records a failed report as an error', async () => {
    getMock.mockRejectedValueOnce(
      new ApiError('no such benchmark', { code: 'not_found', status: 404 })
    )

    await useBenchmarkStore.getState().openBenchmark('nope')

    expect(useBenchmarkStore.getState()).toMatchObject({
      benchmarkId: 'nope',
      report: null,
      reportLoading: false,
      reportError: { code: 'not_found', message: 'no such benchmark' }
    })
  })

  it('treats an abort as no error', async () => {
    getMock.mockRejectedValueOnce(new DOMException('gone', 'AbortError'))
    await useBenchmarkStore.getState().openBenchmark('r1')
    expect(useBenchmarkStore.getState().reportError).toBeNull()
  })

  it('closes the benchmark with null, cancelling its report', async () => {
    const pending = deferred<BenchmarkReport>()
    getMock.mockReturnValueOnce(pending.promise)
    const opening = useBenchmarkStore.getState().openBenchmark('r1')
    const signal: AbortSignal = getMock.mock.calls[0][1].signal

    await useBenchmarkStore.getState().openBenchmark(null)
    pending.resolve(report('r1'))
    await opening

    expect(signal.aborted).toBe(true)
    expect(useBenchmarkStore.getState()).toMatchObject({
      benchmarkId: null,
      report: null,
      reportLoading: false
    })
  })

  it('refresh refetches the open benchmark, and does nothing with none open', async () => {
    await useBenchmarkStore.getState().refresh()
    expect(getMock).not.toHaveBeenCalled()

    getMock.mockResolvedValueOnce(report('r1')).mockResolvedValueOnce(report('r1', ['x']))
    await useBenchmarkStore.getState().openBenchmark('r1')
    await useBenchmarkStore.getState().refresh()

    expect(getMock).toHaveBeenCalledTimes(2)
    expect(useBenchmarkStore.getState().report?.arms).toEqual(['x'])
  })
})

describe('baseline', () => {
  it('is the report’s first arm until the reader picks one it has', async () => {
    expect(selectBaseline(useBenchmarkStore.getState())).toBeNull()
    getMock.mockResolvedValueOnce(report('r1', ['baseline', 'flash']))
    await useBenchmarkStore.getState().openBenchmark('r1')
    expect(selectBaseline(useBenchmarkStore.getState())).toBe('baseline')

    useBenchmarkStore.getState().setBaseline('flash')
    expect(selectBaseline(useBenchmarkStore.getState())).toBe('flash')

    useBenchmarkStore.getState().setBaseline('gone')
    expect(selectBaseline(useBenchmarkStore.getState())).toBe('baseline')
  })
})

it('clear resets everything', async () => {
  listMock.mockResolvedValueOnce(listing('r1'))
  await useBenchmarkStore.getState().loadBenchmarks()
  useBenchmarkStore.getState().setBaseline('x')
  useBenchmarkStore.getState().clear()
  const { benchmarks, benchmarksLoaded, baseline, benchmarkId } = useBenchmarkStore.getState()
  expect({ benchmarks, benchmarksLoaded, baseline, benchmarkId }).toEqual({
    benchmarks: INITIAL_BENCHMARK_STATE.benchmarks,
    benchmarksLoaded: false,
    baseline: null,
    benchmarkId: null
  })
})

/* -------------------------------------------------------------------------- */
/* Building a bench                                                           */
/* -------------------------------------------------------------------------- */

function stored(overrides: Partial<StoredBench> = {}): StoredBench {
  return {
    benchmark_id: 'pilot',
    repository: 'acme/sandbox',
    workflow: 'build',
    trials: 1,
    actor: 'allen',
    teams: [],
    tasks: [],
    created_at: 'c',
    updated_at: 'u',
    version: 0,
    progress: { dispatched: 0, refused: 0, unsent: 0 },
    ...overrides
  }
}

async function openStored(bench = stored()) {
  benches.get.mockReset().mockResolvedValue(bench)
  getMock.mockResolvedValue(report('pilot'))
  listMock.mockResolvedValue(listing('pilot'))
  await useBenchmarkStore.getState().openBenchmark('pilot')
}

describe('a stored bench', () => {
  it('is fetched with the benchmark, and is null for one not built in the app', async () => {
    await openStored(stored({ teams: ['flash'] }))
    expect(useBenchmarkStore.getState().bench?.teams).toEqual(['flash'])

    getMock.mockResolvedValueOnce(report('other'))
    benches.get.mockRejectedValueOnce(new ApiError('nope', { code: 'not_found', status: 404 }))
    await useBenchmarkStore.getState().openBenchmark('other')
    expect(useBenchmarkStore.getState().bench).toBeNull()
  })

  it('loads the catalog, or says why it cannot', async () => {
    benches.catalog.mockResolvedValueOnce({ repository: 'acme/sandbox' })
    await useBenchmarkStore.getState().loadCatalog()
    expect(useBenchmarkStore.getState().catalog).toEqual({ repository: 'acme/sandbox' })

    benches.catalog.mockRejectedValueOnce(
      new ApiError('not connected', { code: 'updraft_unavailable', status: 400 })
    )
    await useBenchmarkStore.getState().loadCatalog()
    expect(useBenchmarkStore.getState().catalogError?.code).toBe('updraft_unavailable')
    expect(useBenchmarkStore.getState().catalogLoading).toBe(false)
  })

  it('creates a bench and lists it, or keeps why it was refused', async () => {
    benches.create.mockResolvedValueOnce(stored({ benchmark_id: 'new-one' }))
    listMock.mockResolvedValueOnce(listing('new-one'))
    expect(await useBenchmarkStore.getState().createBench({ workflow: 'build' })).toBe('new-one')
    expect(benches.create).toHaveBeenCalledWith({ workflow: 'build' })
    expect(useBenchmarkStore.getState().benchmarks.map(b => b.benchmark_id)).toEqual(['new-one'])

    benches.create.mockRejectedValueOnce(new ApiError('taken', { code: 'conflict', status: 409 }))
    expect(await useBenchmarkStore.getState().createBench({ workflow: 'build' })).toBeNull()
    expect(useBenchmarkStore.getState().editError).toEqual({ code: 'conflict', message: 'taken' })
    expect(useBenchmarkStore.getState().saving).toBe(false)
    useBenchmarkStore.getState().clearEditError()
    expect(useBenchmarkStore.getState().editError).toBeNull()
  })

  it('appends a team and a task to the open bench, and refreshes the report and the list', async () => {
    await openStored()
    getMock.mockClear()
    listMock.mockClear()
    benches.addTeam.mockResolvedValueOnce(stored({ teams: ['flash'], version: 1 }))
    expect(await useBenchmarkStore.getState().addTeam('flash')).toBe(true)
    expect(benches.addTeam).toHaveBeenCalledWith('pilot', { name: 'flash' })
    expect(useBenchmarkStore.getState().bench?.version).toBe(1)
    await vi.waitFor(() => expect(getMock).toHaveBeenCalled())
    expect(listMock).toHaveBeenCalled()

    const spec = { id: 'c', issue: 17, tags: ['ui'] }
    benches.addTask.mockResolvedValueOnce(stored({ version: 2 }))
    expect(await useBenchmarkStore.getState().addTask(spec)).toBe(true)
    expect(benches.addTask).toHaveBeenCalledWith('pilot', spec)

    benches.addTeam.mockRejectedValueOnce(new ApiError('too many teams', { code: 'conflict' }))
    expect(await useBenchmarkStore.getState().addTeam('sonnet')).toBe(false)
    expect(useBenchmarkStore.getState().editError?.message).toBe('too many teams')
    expect(useBenchmarkStore.getState().bench?.version).toBe(2)
  })

  it('does nothing to append or dispatch with no benchmark open', async () => {
    expect(await useBenchmarkStore.getState().addTeam('b')).toBe(false)
    expect(await useBenchmarkStore.getState().addTask({ id: 'c', issue: 1 })).toBe(false)
    expect(await useBenchmarkStore.getState().dispatch()).toBe(false)
    expect(benches.addTeam).not.toHaveBeenCalled()
    expect(benches.dispatch).not.toHaveBeenCalled()
  })

  it('dispatches batch after batch until nothing remains, keeping every refusal', async () => {
    await openStored()
    const refusal = (caseId: string) => ({
      task_id: caseId,
      team: 'a',
      trial: null,
      status: 409,
      disposition: 'issue_needs_team_run_label'
    })
    benches.dispatch
      .mockResolvedValueOnce({
        benchmark_id: 'pilot',
        sent: [],
        refused: [refusal('c1')],
        remaining: 40,
        total: 81
      })
      .mockResolvedValueOnce({
        benchmark_id: 'pilot',
        sent: [],
        refused: [refusal('c2')],
        remaining: 0,
        total: 81
      })
    benches.get.mockResolvedValue(stored({ progress: { dispatched: 79, refused: 2, unsent: 0 } }))

    expect(await useBenchmarkStore.getState().dispatch()).toBe(true)

    expect(benches.dispatch).toHaveBeenCalledTimes(2)
    // Both calls are one pass, so the server tries each cell once.
    const [[id, pass], [, again]] = benches.dispatch.mock.calls
    expect(id).toBe('pilot')
    expect(pass).toMatch(/^run-[a-z0-9]+-[a-z0-9]+$/)
    expect(again).toBe(pass)
    const state = useBenchmarkStore.getState()
    expect(state.refused.map(r => r.task_id)).toEqual(['c1', 'c2'])
    expect(state.saving).toBe(false)
    expect(state.bench?.progress.dispatched).toBe(79)
  })

  it('stops at the round limit, or on a call that tried nothing', async () => {
    await openStored()
    const cell = { task_id: 'c', team: 'a', trial: null, status: 202, disposition: 'launched' }
    benches.dispatch.mockResolvedValue({
      benchmark_id: 'pilot',
      sent: [cell],
      refused: [],
      remaining: 1,
      total: 1
    })
    // A large bench sent slowly can outlast the limit: that is not success.
    expect(await useBenchmarkStore.getState().dispatch()).toBe(false)
    expect(benches.dispatch).toHaveBeenCalledTimes(MAX_DISPATCH_ROUNDS)
    expect(useBenchmarkStore.getState().unfinished).toBe(1)

    benches.dispatch.mockReset()
    benches.dispatch.mockResolvedValue({
      benchmark_id: 'pilot',
      sent: [],
      refused: [],
      remaining: 3,
      total: 3
    })
    expect(await useBenchmarkStore.getState().dispatch()).toBe(false)
    expect(benches.dispatch).toHaveBeenCalledTimes(1)
    expect(useBenchmarkStore.getState().unfinished).toBe(3)

    // A dispatch that finishes clears it.
    benches.dispatch.mockReset()
    benches.dispatch.mockResolvedValue({
      benchmark_id: 'pilot',
      sent: [cell],
      refused: [],
      remaining: 0,
      total: 3
    })
    expect(await useBenchmarkStore.getState().dispatch()).toBe(true)
    expect(useBenchmarkStore.getState().unfinished).toBe(0)
  })

  it('is not done while jobs were held back, and keeps the last answer’s', async () => {
    await openStored()
    const cell = {
      task_id: 'c1',
      team: 'off',
      trial: 1,
      reasons: [{ code: 'team_no_enabled_agent', message: 'off: no enabled agent' }]
    }
    const answer = { benchmark_id: 'pilot', refused: [], held: 0, total: 3, blocked: [cell] }
    const sent = { task_id: 'c1', team: 'a', trial: 1, status: 202, disposition: 'launched' }
    benches.dispatch.mockReset()
    benches.dispatch
      .mockResolvedValueOnce({ ...answer, sent: [sent], remaining: 1 })
      .mockResolvedValueOnce({ ...answer, sent: [sent], remaining: 0 })
    expect(await useBenchmarkStore.getState().dispatch()).toBe(false)
    expect(useBenchmarkStore.getState()).toMatchObject({ blocked: [cell], unfinished: 0 })
  })

  it('keeps what was refused when a batch fails', async () => {
    await openStored()
    benches.dispatch.mockReset()
    benches.dispatch
      .mockResolvedValueOnce({
        benchmark_id: 'pilot',
        sent: [],
        refused: [
          {
            task_id: 'c1',
            team: 'a',
            trial: null,
            status: 403,
            disposition: 'invalid_team'
          }
        ],
        remaining: 5,
        total: 6
      })
      .mockRejectedValueOnce(new ApiError('down', { code: 'updraft_error', status: 502 }))
    expect(await useBenchmarkStore.getState().dispatch()).toBe(false)
    expect(useBenchmarkStore.getState().refused).toHaveLength(1)
    expect(useBenchmarkStore.getState().editError?.code).toBe('updraft_error')
  })
  it('keeps an append for benchmark A out of benchmark B when the reader moved on', async () => {
    await openStored()
    let answer: (bench: unknown) => void = () => {}
    benches.addTeam.mockReturnValueOnce(new Promise(resolve => (answer = resolve)))
    const pending = useBenchmarkStore.getState().addTeam('flash')
    benches.get.mockResolvedValueOnce(stored({ benchmark_id: 'other' }))
    getMock.mockResolvedValue(report('other'))
    await useBenchmarkStore.getState().openBenchmark('other')
    answer(stored({ teams: ['flash'], version: 1 }))
    expect(await pending).toBe(true)
    const state = useBenchmarkStore.getState()
    expect(state.benchmarkId).toBe('other')
    expect(state.bench?.benchmark_id).toBe('other')
    expect(state.bench?.teams).toEqual([])
    expect(state.saving).toBe(false)

    // Nor does its error show on benchmark B.
    benches.addTeam.mockRejectedValueOnce(new ApiError('too many teams', { code: 'conflict' }))
    useBenchmarkStore.setState({ benchmarkId: 'pilot' })
    const failing = useBenchmarkStore.getState().addTeam('sonnet')
    useBenchmarkStore.setState({ benchmarkId: 'other' })
    expect(await failing).toBe(false)
    expect(useBenchmarkStore.getState().editError).toBeNull()
  })

  it('reads the preflight of the open bench, and closes it', async () => {
    expect(await useBenchmarkStore.getState().checkPreflight()).toBe(false)
    expect(benches.preflight).not.toHaveBeenCalled()
    await openStored()
    benches.preflight.mockResolvedValueOnce(preflight({ ready: false }))
    expect(await useBenchmarkStore.getState().checkPreflight()).toBe(true)
    expect(benches.preflight).toHaveBeenCalledWith('pilot')
    expect(useBenchmarkStore.getState().preflight?.ready).toBe(false)
    expect(useBenchmarkStore.getState().preflightLoading).toBe(false)
    useBenchmarkStore.getState().dismissPreflight()
    expect(useBenchmarkStore.getState().preflight).toBeNull()

    benches.preflight.mockRejectedValueOnce(new ApiError('down', { code: 'updraft_error' }))
    expect(await useBenchmarkStore.getState().checkPreflight()).toBe(false)
    expect(useBenchmarkStore.getState().editError?.code).toBe('updraft_error')
  })

  it('keeps a preflight for its own benchmark', async () => {
    await openStored()
    let answer: (result: unknown) => void = () => {}
    benches.preflight.mockReturnValueOnce(new Promise(resolve => (answer = resolve)))
    const pending = useBenchmarkStore.getState().checkPreflight()
    useBenchmarkStore.setState({ benchmarkId: 'other' })
    answer(preflight())
    expect(await pending).toBe(true)
    expect(useBenchmarkStore.getState().preflight).toBeNull()

    useBenchmarkStore.setState({ benchmarkId: 'pilot' })
    benches.preflight.mockReturnValueOnce(new Promise((_, reject) => (answer = reject)))
    const failing = useBenchmarkStore.getState().checkPreflight()
    useBenchmarkStore.setState({ benchmarkId: 'other' })
    answer(new ApiError('down', { code: 'updraft_error' }))
    expect(await failing).toBe(false)
    expect(useBenchmarkStore.getState().editError).toBeNull()
  })

  it('dispatches with only a pass and closes the preflight once sent', async () => {
    await openStored()
    useBenchmarkStore.setState({ preflight: preflight() })
    benches.dispatch.mockResolvedValue({
      benchmark_id: 'pilot',
      sent: [],
      refused: [],
      remaining: 0,
      total: 1
    })
    expect(await useBenchmarkStore.getState().dispatch()).toBe(true)
    expect(benches.dispatch).toHaveBeenCalledWith('pilot', expect.any(String))
    expect(useBenchmarkStore.getState().preflight).toBeNull()

    // A failure closes it too: the preflight does not gate a dispatch.
    useBenchmarkStore.setState({ preflight: preflight() })
    benches.dispatch.mockRejectedValueOnce(new ApiError('down', { code: 'updraft_error' }))
    expect(await useBenchmarkStore.getState().dispatch()).toBe(false)
    expect(useBenchmarkStore.getState().preflight).toBeNull()
    expect(useBenchmarkStore.getState().editError?.code).toBe('updraft_error')
  })

  it('keeps a dispatch’s refusals for its own benchmark', async () => {
    await openStored()
    let answer: (result: unknown) => void = () => {}
    benches.dispatch.mockReturnValueOnce(new Promise(resolve => (answer = resolve)))
    const pending = useBenchmarkStore.getState().dispatch()
    useBenchmarkStore.setState({ benchmarkId: 'other' })
    answer({
      benchmark_id: 'pilot',
      sent: [],
      refused: [{ task_id: 'c', team: 'a', trial: null, status: 409, disposition: 'x' }],
      remaining: 0,
      total: 1
    })
    expect(await pending).toBe(true)
    expect(useBenchmarkStore.getState().refused).toEqual([])
    expect(useBenchmarkStore.getState().saving).toBe(false)
  })
  it('asks whether benchmarks compare, and keeps why it could not', async () => {
    compareMock.mockResolvedValueOnce({ comparable: false, reasons: ['r'], benchmarks: [] })
    await useBenchmarkStore.getState().compare(['a', 'b'])
    expect(compareMock).toHaveBeenCalledWith(['a', 'b'])
    expect(useBenchmarkStore.getState()).toMatchObject({
      comparison: { comparable: false, reasons: ['r'] },
      comparing: false,
      comparisonError: null
    })

    compareMock.mockRejectedValueOnce(new ApiError('name two', { code: 'bad_request' }))
    await useBenchmarkStore.getState().compare(['a'])
    expect(useBenchmarkStore.getState().comparison).toBeNull()
    expect(useBenchmarkStore.getState().comparisonError?.code).toBe('bad_request')
  })
})
