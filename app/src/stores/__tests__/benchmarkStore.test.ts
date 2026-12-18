/** benchmarkStore: the run list, opening a run, stale responses, the baseline. */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { BenchmarkReport, BenchmarkRunList, StoredBench } from '../../api'

const listMock = vi.fn()
const getMock = vi.fn()
const benches = {
  catalog: vi.fn(),
  get: vi.fn(),
  create: vi.fn(),
  addArm: vi.fn(),
  addCase: vi.fn(),
  dispatch: vi.fn(),
  preflight: vi.fn(),
  validateCase: vi.fn(),
  refreshValidation: vi.fn()
}

vi.mock('../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    api: { ...actual.api, benchmarks: { list: listMock, get: getMock }, benches }
  }
})

const { ApiError } = await import('../../api')
const { preflight } = await import('../../features/benchmarks/__tests__/fixtures')
const { useBenchmarkStore, selectBaseline, INITIAL_BENCHMARK_STATE, MAX_DISPATCH_ROUNDS } =
  await import('../benchmarkStore')

function report(runId: string, arms = ['baseline', 'flash']): BenchmarkReport {
  return {
    run_id: runId,
    primary_metric: 'hidden_test_pass_rate',
    arms,
    trials: 1,
    cases: [],
    summary: {},
    pairs: [],
    pending: 0,
    complete: true,
    warnings: []
  }
}

function listing(...ids: string[]): BenchmarkRunList {
  return {
    items: ids.map(run_id => ({
      run_id,
      arms: ['a'],
      case_count: 1,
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
  for (const mock of Object.values(benches)) mock.mockReset()
  // A run not built in the app has no stored bench.
  benches.get.mockRejectedValue(new ApiError('no bench', { code: 'not_found', status: 404 }))
  useBenchmarkStore.getState().clear()
})

describe('runs', () => {
  it('loads the run list and whether it was cut short', async () => {
    listMock.mockResolvedValueOnce({ ...listing('r1', 'r2'), truncated: true })

    const loading = useBenchmarkStore.getState().loadRuns()
    expect(useBenchmarkStore.getState().runsLoading).toBe(true)
    await loading

    const state = useBenchmarkStore.getState()
    expect(state.runs.map(run => run.run_id)).toEqual(['r1', 'r2'])
    expect(state.truncated).toBe(true)
    expect(state.runsLoaded).toBe(true)
    expect(state.runsLoading).toBe(false)
    expect(state.runsError).toBeNull()
  })

  it('records a failed listing as an error, and clears it on the next try', async () => {
    listMock.mockRejectedValueOnce(
      new ApiError('no table', { code: 'agent_jobs_unavailable', status: 503 })
    )
    await useBenchmarkStore.getState().loadRuns()
    expect(useBenchmarkStore.getState().runsError).toEqual({
      code: 'agent_jobs_unavailable',
      message: 'no table'
    })
    expect(useBenchmarkStore.getState().runsLoaded).toBe(true)
    expect(useBenchmarkStore.getState().runsLoading).toBe(false)

    listMock.mockResolvedValueOnce(listing('r1'))
    await useBenchmarkStore.getState().loadRuns()
    expect(useBenchmarkStore.getState().runsError).toBeNull()
  })
})

describe('opening a run', () => {
  it('fetches the report of the run opened', async () => {
    getMock.mockResolvedValueOnce(report('r1'))

    const opening = useBenchmarkStore.getState().openRun('r1')
    expect(useBenchmarkStore.getState()).toMatchObject({ runId: 'r1', reportLoading: true })
    await opening

    expect(getMock).toHaveBeenCalledWith('r1', { signal: expect.any(AbortSignal) })
    expect(useBenchmarkStore.getState()).toMatchObject({
      runId: 'r1',
      reportLoading: false,
      reportError: null
    })
    expect(useBenchmarkStore.getState().report?.run_id).toBe('r1')
  })

  it('does not refetch the run already open', async () => {
    getMock.mockResolvedValueOnce(report('r1'))
    await useBenchmarkStore.getState().openRun('r1')
    await useBenchmarkStore.getState().openRun('r1')
    expect(getMock).toHaveBeenCalledTimes(1)
  })

  it('keeps the last run asked for when an earlier report arrives late', async () => {
    const slow = deferred<BenchmarkReport>()
    getMock.mockReturnValueOnce(slow.promise).mockResolvedValueOnce(report('r2'))

    const first = useBenchmarkStore.getState().openRun('r1')
    const firstSignal: AbortSignal = getMock.mock.calls[0][1].signal
    await useBenchmarkStore.getState().openRun('r2')
    expect(firstSignal.aborted).toBe(true)
    slow.resolve(report('r1'))
    await first

    expect(useBenchmarkStore.getState().runId).toBe('r2')
    expect(useBenchmarkStore.getState().report?.run_id).toBe('r2')
    expect(useBenchmarkStore.getState().reportLoading).toBe(false)
  })

  it('ignores a late failure of a report no longer wanted', async () => {
    const slow = deferred<BenchmarkReport>()
    getMock.mockReturnValueOnce(slow.promise).mockResolvedValueOnce(report('r2'))

    const first = useBenchmarkStore.getState().openRun('r1')
    await useBenchmarkStore.getState().openRun('r2')
    slow.reject(new ApiError('boom', { code: 'internal_error', status: 500 }))
    await first

    expect(useBenchmarkStore.getState().reportError).toBeNull()
    expect(useBenchmarkStore.getState().report?.run_id).toBe('r2')
  })

  it('drops the previous run’s report at once when another opens', async () => {
    getMock.mockResolvedValueOnce(report('r1'))
    await useBenchmarkStore.getState().openRun('r1')
    const pending = deferred<BenchmarkReport>()
    getMock.mockReturnValueOnce(pending.promise)

    const opening = useBenchmarkStore.getState().openRun('r2')
    expect(useBenchmarkStore.getState().report).toBeNull()
    pending.resolve(report('r2'))
    await opening
  })

  it('records a failed report as an error', async () => {
    getMock.mockRejectedValueOnce(
      new ApiError('no such run', { code: 'benchmark_run_not_found', status: 404 })
    )

    await useBenchmarkStore.getState().openRun('nope')

    expect(useBenchmarkStore.getState()).toMatchObject({
      runId: 'nope',
      report: null,
      reportLoading: false,
      reportError: { code: 'benchmark_run_not_found', message: 'no such run' }
    })
  })

  it('treats an abort as no error', async () => {
    getMock.mockRejectedValueOnce(new DOMException('gone', 'AbortError'))
    await useBenchmarkStore.getState().openRun('r1')
    expect(useBenchmarkStore.getState().reportError).toBeNull()
  })

  it('closes the run with null, cancelling its report', async () => {
    const pending = deferred<BenchmarkReport>()
    getMock.mockReturnValueOnce(pending.promise)
    const opening = useBenchmarkStore.getState().openRun('r1')
    const signal: AbortSignal = getMock.mock.calls[0][1].signal

    await useBenchmarkStore.getState().openRun(null)
    pending.resolve(report('r1'))
    await opening

    expect(signal.aborted).toBe(true)
    expect(useBenchmarkStore.getState()).toMatchObject({
      runId: null,
      report: null,
      reportLoading: false
    })
  })

  it('refresh refetches the open run, and does nothing with none open', async () => {
    await useBenchmarkStore.getState().refresh()
    expect(getMock).not.toHaveBeenCalled()

    getMock.mockResolvedValueOnce(report('r1')).mockResolvedValueOnce(report('r1', ['x']))
    await useBenchmarkStore.getState().openRun('r1')
    await useBenchmarkStore.getState().refresh()

    expect(getMock).toHaveBeenCalledTimes(2)
    expect(useBenchmarkStore.getState().report?.arms).toEqual(['x'])
  })
})

describe('baseline', () => {
  it('is the report’s first arm until the reader picks one it has', async () => {
    expect(selectBaseline(useBenchmarkStore.getState())).toBeNull()
    getMock.mockResolvedValueOnce(report('r1', ['baseline', 'flash']))
    await useBenchmarkStore.getState().openRun('r1')
    expect(selectBaseline(useBenchmarkStore.getState())).toBe('baseline')

    useBenchmarkStore.getState().setBaseline('flash')
    expect(selectBaseline(useBenchmarkStore.getState())).toBe('flash')

    useBenchmarkStore.getState().setBaseline('gone')
    expect(selectBaseline(useBenchmarkStore.getState())).toBe('baseline')
  })
})

it('clear resets everything', async () => {
  listMock.mockResolvedValueOnce(listing('r1'))
  await useBenchmarkStore.getState().loadRuns()
  useBenchmarkStore.getState().setBaseline('x')
  useBenchmarkStore.getState().clear()
  const { runs, runsLoaded, baseline, runId } = useBenchmarkStore.getState()
  expect({ runs, runsLoaded, baseline, runId }).toEqual({
    runs: INITIAL_BENCHMARK_STATE.runs,
    runsLoaded: false,
    baseline: null,
    runId: null
  })
})

/* -------------------------------------------------------------------------- */
/* Building a bench                                                           */
/* -------------------------------------------------------------------------- */

function stored(overrides: Partial<StoredBench> = {}): StoredBench {
  return {
    run_id: 'pilot',
    repository: 'acme/sandbox',
    workflow: 'build',
    actor: 'allen',
    config_version: 7,
    trials: 1,
    judge: null,
    arms: {},
    cases: [],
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
  await useBenchmarkStore.getState().openRun('pilot')
}

describe('a stored bench', () => {
  it('is fetched with the run, and is null for a run not built in the app', async () => {
    await openStored(stored({ arms: { a: 'flash' } }))
    expect(useBenchmarkStore.getState().bench?.arms).toEqual({ a: 'flash' })

    getMock.mockResolvedValueOnce(report('other'))
    benches.get.mockRejectedValueOnce(new ApiError('nope', { code: 'not_found', status: 404 }))
    await useBenchmarkStore.getState().openRun('other')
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
    benches.create.mockResolvedValueOnce(stored({ run_id: 'new-one' }))
    listMock.mockResolvedValueOnce(listing('new-one'))
    expect(await useBenchmarkStore.getState().createBench({ workflow: 'build' })).toBe('new-one')
    expect(benches.create).toHaveBeenCalledWith({ workflow: 'build' })
    expect(useBenchmarkStore.getState().runs.map(r => r.run_id)).toEqual(['new-one'])

    benches.create.mockRejectedValueOnce(new ApiError('taken', { code: 'conflict', status: 409 }))
    expect(await useBenchmarkStore.getState().createBench({ workflow: 'build' })).toBeNull()
    expect(useBenchmarkStore.getState().editError).toEqual({ code: 'conflict', message: 'taken' })
    expect(useBenchmarkStore.getState().saving).toBe(false)
    useBenchmarkStore.getState().clearEditError()
    expect(useBenchmarkStore.getState().editError).toBeNull()
  })

  it('appends an arm and a case to the open bench, and refreshes the report and runs', async () => {
    await openStored()
    getMock.mockClear()
    listMock.mockClear()
    benches.addArm.mockResolvedValueOnce(stored({ arms: { a: 'flash' }, version: 1 }))
    expect(await useBenchmarkStore.getState().addArm('a', 'flash')).toBe(true)
    expect(benches.addArm).toHaveBeenCalledWith('pilot', { name: 'a', agent: 'flash' })
    expect(useBenchmarkStore.getState().bench?.version).toBe(1)
    await vi.waitFor(() => expect(getMock).toHaveBeenCalled())
    expect(listMock).toHaveBeenCalled()

    const spec = { id: 'c', issue: 17, tags: ['ui'] }
    benches.addCase.mockResolvedValueOnce(stored({ version: 2 }))
    expect(await useBenchmarkStore.getState().addCase(spec)).toBe(true)
    expect(benches.addCase).toHaveBeenCalledWith('pilot', spec)

    benches.addArm.mockRejectedValueOnce(new ApiError('agent changed', { code: 'conflict' }))
    expect(await useBenchmarkStore.getState().addArm('a', 'sonnet')).toBe(false)
    expect(useBenchmarkStore.getState().editError?.message).toBe('agent changed')
    expect(useBenchmarkStore.getState().bench?.version).toBe(2)
  })

  it('does nothing to append or dispatch with no run open', async () => {
    expect(await useBenchmarkStore.getState().addArm('a', 'b')).toBe(false)
    expect(await useBenchmarkStore.getState().addCase({ id: 'c', issue: 1 })).toBe(false)
    expect(await useBenchmarkStore.getState().dispatch()).toBe(false)
    expect(benches.addArm).not.toHaveBeenCalled()
    expect(benches.dispatch).not.toHaveBeenCalled()
  })

  it('dispatches batch after batch until nothing remains, keeping every refusal', async () => {
    await openStored()
    const refusal = (caseId: string) => ({
      case_id: caseId,
      arm: 'a',
      trial: null,
      status: 409,
      disposition: 'issue_needs_benchmark_label'
    })
    benches.dispatch
      .mockResolvedValueOnce({
        run_id: 'pilot',
        sent: [],
        refused: [refusal('c1')],
        remaining: 40,
        total: 81
      })
      .mockResolvedValueOnce({
        run_id: 'pilot',
        sent: [],
        refused: [refusal('c2')],
        remaining: 0,
        total: 81
      })
    benches.get.mockResolvedValue(stored({ progress: { dispatched: 79, refused: 2, unsent: 0 } }))

    expect(await useBenchmarkStore.getState().dispatch()).toBe(true)

    expect(benches.dispatch).toHaveBeenCalledTimes(2)
    // Both calls are one pass, so the server tries each cell once.
    const [[run, pass], [, again]] = benches.dispatch.mock.calls
    expect(run).toBe('pilot')
    expect(pass).toMatch(/^run-[a-z0-9]+-[a-z0-9]+$/)
    expect(again).toBe(pass)
    const state = useBenchmarkStore.getState()
    expect(state.refused.map(r => r.case_id)).toEqual(['c1', 'c2'])
    expect(state.saving).toBe(false)
    expect(state.bench?.progress.dispatched).toBe(79)
  })

  it('stops at the round limit, or on a call that tried nothing', async () => {
    await openStored()
    const cell = { case_id: 'c', arm: 'a', trial: null, status: 202, disposition: 'launched' }
    benches.dispatch.mockResolvedValue({
      run_id: 'pilot',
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
      run_id: 'pilot',
      sent: [],
      refused: [],
      remaining: 3,
      total: 3
    })
    expect(await useBenchmarkStore.getState().dispatch()).toBe(false)
    expect(benches.dispatch).toHaveBeenCalledTimes(1)
    expect(useBenchmarkStore.getState().unfinished).toBe(3)

    // A run that finishes clears it.
    benches.dispatch.mockReset()
    benches.dispatch.mockResolvedValue({
      run_id: 'pilot',
      sent: [cell],
      refused: [],
      remaining: 0,
      total: 3
    })
    expect(await useBenchmarkStore.getState().dispatch()).toBe(true)
    expect(useBenchmarkStore.getState().unfinished).toBe(0)
  })

  it('keeps what was refused when a batch fails', async () => {
    await openStored()
    benches.dispatch.mockReset()
    benches.dispatch
      .mockResolvedValueOnce({
        run_id: 'pilot',
        sent: [],
        refused: [
          { case_id: 'c1', arm: 'a', trial: null, status: 403, disposition: 'actor_not_allowed' }
        ],
        remaining: 5,
        total: 6
      })
      .mockRejectedValueOnce(new ApiError('down', { code: 'updraft_error', status: 502 }))
    expect(await useBenchmarkStore.getState().dispatch()).toBe(false)
    expect(useBenchmarkStore.getState().refused).toHaveLength(1)
    expect(useBenchmarkStore.getState().editError?.code).toBe('updraft_error')
  })
  it('keeps an append for run A out of run B when the reader moved on', async () => {
    await openStored()
    let answer: (bench: unknown) => void = () => {}
    benches.addArm.mockReturnValueOnce(new Promise(resolve => (answer = resolve)))
    const pending = useBenchmarkStore.getState().addArm('a', 'flash')
    benches.get.mockResolvedValueOnce(stored({ run_id: 'other' }))
    getMock.mockResolvedValue(report('other'))
    await useBenchmarkStore.getState().openRun('other')
    answer(stored({ arms: { a: 'flash' }, version: 1 }))
    expect(await pending).toBe(true)
    const state = useBenchmarkStore.getState()
    expect(state.runId).toBe('other')
    expect(state.bench?.run_id).toBe('other')
    expect(state.bench?.arms).toEqual({})
    expect(state.saving).toBe(false)

    // Nor does its error show on run B.
    benches.addArm.mockRejectedValueOnce(new ApiError('agent changed', { code: 'conflict' }))
    useBenchmarkStore.setState({ runId: 'pilot' })
    const failing = useBenchmarkStore.getState().addArm('a', 'sonnet')
    useBenchmarkStore.setState({ runId: 'other' })
    expect(await failing).toBe(false)
    expect(useBenchmarkStore.getState().editError).toBeNull()
  })

  it('reads the preflight of the open bench, and closes it', async () => {
    expect(await useBenchmarkStore.getState().checkPreflight()).toBe(false)
    expect(benches.preflight).not.toHaveBeenCalled()
    await openStored()
    benches.preflight.mockResolvedValueOnce(preflight({ acknowledge: 'k' }))
    expect(await useBenchmarkStore.getState().checkPreflight()).toBe(true)
    expect(benches.preflight).toHaveBeenCalledWith('pilot')
    expect(useBenchmarkStore.getState().preflight?.acknowledge).toBe('k')
    expect(useBenchmarkStore.getState().preflightLoading).toBe(false)
    useBenchmarkStore.getState().dismissPreflight()
    expect(useBenchmarkStore.getState().preflight).toBeNull()

    benches.preflight.mockRejectedValueOnce(new ApiError('down', { code: 'updraft_error' }))
    expect(await useBenchmarkStore.getState().checkPreflight()).toBe(false)
    expect(useBenchmarkStore.getState().editError?.code).toBe('updraft_error')
  })

  it('keeps a preflight for its own run', async () => {
    await openStored()
    let answer: (result: unknown) => void = () => {}
    benches.preflight.mockReturnValueOnce(new Promise(resolve => (answer = resolve)))
    const pending = useBenchmarkStore.getState().checkPreflight()
    useBenchmarkStore.setState({ runId: 'other' })
    answer(preflight())
    expect(await pending).toBe(true)
    expect(useBenchmarkStore.getState().preflight).toBeNull()

    useBenchmarkStore.setState({ runId: 'pilot' })
    benches.preflight.mockReturnValueOnce(new Promise((_, reject) => (answer = reject)))
    const failing = useBenchmarkStore.getState().checkPreflight()
    useBenchmarkStore.setState({ runId: 'other' })
    answer(new ApiError('down', { code: 'updraft_error' }))
    expect(await failing).toBe(false)
    expect(useBenchmarkStore.getState().editError).toBeNull()
  })

  it('names the confirmed warnings and closes the preflight once sent', async () => {
    await openStored()
    useBenchmarkStore.setState({ preflight: preflight({ acknowledge: 'k' }) })
    benches.dispatch.mockResolvedValue({
      run_id: 'pilot',
      sent: [],
      refused: [],
      remaining: 0,
      total: 1
    })
    const clearance = { plan: 'p', acknowledge: 'k' }
    expect(await useBenchmarkStore.getState().dispatch(clearance)).toBe(true)
    expect(benches.dispatch).toHaveBeenCalledWith('pilot', expect.any(String), clearance)
    expect(useBenchmarkStore.getState().preflight).toBeNull()
  })

  it('shows the preflight as it is now when the server refuses the confirmation', async () => {
    await openStored()
    useBenchmarkStore.setState({ preflight: preflight({ acknowledge: 'old' }) })
    benches.dispatch.mockRejectedValueOnce(
      new ApiError('review again', { code: 'preflight_unacknowledged', status: 409 })
    )
    benches.preflight.mockResolvedValueOnce(preflight({ acknowledge: 'new' }))
    expect(await useBenchmarkStore.getState().dispatch({ plan: 'p', acknowledge: 'old' })).toBe(
      false
    )
    const state = useBenchmarkStore.getState()
    expect(state.preflight?.acknowledge).toBe('new')
    expect(state.editError?.code).toBe('preflight_unacknowledged')

    // Any other failure closes it.
    benches.dispatch.mockRejectedValueOnce(new ApiError('down', { code: 'updraft_error' }))
    expect(await useBenchmarkStore.getState().dispatch({ plan: 'p', acknowledge: 'new' })).toBe(
      false
    )
    expect(useBenchmarkStore.getState().preflight).toBeNull()
  })

  it('keeps a dispatch’s refusals for its own run', async () => {
    await openStored()
    let answer: (result: unknown) => void = () => {}
    benches.dispatch.mockReturnValueOnce(new Promise(resolve => (answer = resolve)))
    const pending = useBenchmarkStore.getState().dispatch()
    useBenchmarkStore.setState({ runId: 'other' })
    answer({
      run_id: 'pilot',
      sent: [],
      refused: [{ case_id: 'c', arm: 'a', trial: null, status: 409, disposition: 'x' }],
      remaining: 0,
      total: 1
    })
    expect(await pending).toBe(true)
    expect(useBenchmarkStore.getState().refused).toEqual([])
    expect(useBenchmarkStore.getState().saving).toBe(false)
  })
  it('validates a case of the open bench, and keeps the bench it returns', async () => {
    await openStored()
    benches.validateCase.mockResolvedValueOnce(stored({ version: 4 }))
    expect(await useBenchmarkStore.getState().validateCase('c', 'main', 'fix')).toBe(true)
    expect(benches.validateCase).toHaveBeenCalledWith('pilot', 'c', {
      base: 'main',
      reference: 'fix'
    })
    expect(useBenchmarkStore.getState().bench?.version).toBe(4)

    benches.validateCase.mockRejectedValueOnce(
      new ApiError('no such commit', { code: 'updraft_refused', status: 409 })
    )
    expect(await useBenchmarkStore.getState().validateCase('c', 'main', 'gone')).toBe(false)
    expect(useBenchmarkStore.getState().editError?.message).toBe('no such commit')
  })

  it('reads only pending validations again, quietly, and not into another run', async () => {
    const validation = {
      id: 'val_AAAAAAAAAAAAAAAA',
      state: 'pending' as const,
      base: 'main',
      reference: 'fix',
      checked_at: 't'
    }
    const hidden = null
    await openStored(
      stored({
        cases: [
          { id: 'a', issue: 1, hidden_tests: hidden, tags: [], validation },
          {
            id: 'b',
            issue: 2,
            hidden_tests: hidden,
            tags: [],
            validation: { ...validation, state: 'finished' }
          },
          { id: 'c', issue: 3, hidden_tests: hidden, tags: [] }
        ]
      })
    )
    benches.refreshValidation.mockResolvedValueOnce(stored({ version: 9 }))
    await useBenchmarkStore.getState().refreshValidations()
    expect(benches.refreshValidation.mock.calls).toEqual([['pilot', 'a']])
    expect(useBenchmarkStore.getState().bench?.version).toBe(9)

    // A failure changes nothing and shows nothing.
    useBenchmarkStore.setState({
      bench: stored({ cases: [{ id: 'a', issue: 1, hidden_tests: hidden, tags: [], validation }] })
    })
    benches.refreshValidation.mockRejectedValueOnce(new ApiError('down', { code: 'updraft_error' }))
    await useBenchmarkStore.getState().refreshValidations()
    expect(useBenchmarkStore.getState().editError).toBeNull()

    // An answer for a run the reader left is dropped.
    let answer: (bench: unknown) => void = () => {}
    benches.refreshValidation.mockReturnValueOnce(new Promise(resolve => (answer = resolve)))
    const pending = useBenchmarkStore.getState().refreshValidations()
    useBenchmarkStore.setState({ runId: 'other' })
    answer(stored({ version: 99 }))
    await pending
    expect(useBenchmarkStore.getState().bench?.version).not.toBe(99)

    useBenchmarkStore.setState({ runId: null })
    benches.refreshValidation.mockClear()
    await useBenchmarkStore.getState().refreshValidations()
    expect(benches.refreshValidation).not.toHaveBeenCalled()
  })
  it('keeps a newer bench over a poll that answers late, and polls one at a time', async () => {
    const validation = {
      id: 'val_AAAAAAAAAAAAAAAA',
      state: 'pending' as const,
      base: 'main',
      reference: 'fix',
      checked_at: 't'
    }
    await openStored(
      stored({
        version: 3,
        cases: [{ id: 'a', issue: 1, hidden_tests: null, tags: [], validation }]
      })
    )
    let answer: (bench: unknown) => void = () => {}
    benches.refreshValidation.mockReturnValueOnce(new Promise(resolve => (answer = resolve)))
    const first = useBenchmarkStore.getState().refreshValidations()
    // A second tick while the first is out asks nothing.
    await useBenchmarkStore.getState().refreshValidations()
    expect(benches.refreshValidation).toHaveBeenCalledTimes(1)
    // An append lands meanwhile, then the poll answers with the older bench.
    benches.addArm.mockResolvedValueOnce(stored({ version: 5, arms: { b: 'deep' } }))
    await useBenchmarkStore.getState().addArm('b', 'deep')
    answer(stored({ version: 4 }))
    await first
    expect(useBenchmarkStore.getState().bench).toMatchObject({ version: 5, arms: { b: 'deep' } })
    // Once it is done, the next tick polls again.
    useBenchmarkStore.setState({
      bench: stored({
        version: 5,
        cases: [{ id: 'a', issue: 1, hidden_tests: null, tags: [], validation }]
      })
    })
    benches.refreshValidation.mockResolvedValueOnce(stored({ version: 6 }))
    await useBenchmarkStore.getState().refreshValidations()
    expect(useBenchmarkStore.getState().bench?.version).toBe(6)
  })
})
