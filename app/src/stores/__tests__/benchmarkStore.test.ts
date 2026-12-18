/** benchmarkStore: the run list, opening a run, stale responses, the baseline. */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { BenchmarkReport, BenchmarkRunList } from '../../api'

const listMock = vi.fn()
const getMock = vi.fn()

vi.mock('../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../api')>()
  return { ...actual, api: { ...actual.api, benchmarks: { list: listMock, get: getMock } } }
})

const { ApiError } = await import('../../api')
const { useBenchmarkStore, selectBaseline, INITIAL_BENCHMARK_STATE } =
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
