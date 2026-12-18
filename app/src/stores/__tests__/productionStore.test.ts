/** productionStore: loading a run's comparison with production, stale responses, errors. */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { ProductionComparison } from '../../api'

const productionMock = vi.fn()

vi.mock('../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    api: { ...actual.api, benchmarks: { ...actual.api.benchmarks, production: productionMock } }
  }
})

const { ApiError } = await import('../../api')
const { useProductionStore, INITIAL_PRODUCTION_STATE } = await import('../productionStore')

function comparison(runId: string): ProductionComparison {
  return { run_id: runId, rows: [], proposals: [], warnings: [] } as unknown as ProductionComparison
}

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
  productionMock.mockReset()
  useProductionStore.getState().clear()
})

describe('productionStore', () => {
  it('loads a run and keeps its comparison', async () => {
    productionMock.mockResolvedValueOnce(comparison('pilot'))
    await useProductionStore.getState().load('pilot')
    const state = useProductionStore.getState()
    expect(productionMock).toHaveBeenCalledWith('pilot', { signal: expect.any(AbortSignal) })
    expect(state.comparison?.run_id).toBe('pilot')
    expect(state.loading).toBe(false)
    expect(state.error).toBeNull()
  })

  it('records an error', async () => {
    productionMock.mockRejectedValueOnce(
      new ApiError('no table', { code: 'agent_jobs_unavailable', status: 400 })
    )
    await useProductionStore.getState().load('pilot')
    expect(useProductionStore.getState().error).toEqual({
      code: 'agent_jobs_unavailable',
      message: 'no table'
    })
    expect(useProductionStore.getState().loading).toBe(false)
  })

  it('keeps only the run asked for last, and drops the old run at once', async () => {
    productionMock.mockResolvedValueOnce(comparison('a'))
    await useProductionStore.getState().load('a')
    const slow = deferred<ProductionComparison>()
    const fast = deferred<ProductionComparison>()
    productionMock.mockReturnValueOnce(slow.promise).mockReturnValueOnce(fast.promise)
    const first = useProductionStore.getState().load('b')
    expect(useProductionStore.getState().comparison).toBeNull()
    const second = useProductionStore.getState().load('c')
    fast.resolve(comparison('c'))
    await second
    slow.reject(new ApiError('late', { code: 'x', status: 500 }))
    await first
    expect(useProductionStore.getState().comparison?.run_id).toBe('c')
    expect(useProductionStore.getState().error).toBeNull()
  })

  it('ignores a late answer for a run it was cleared from', async () => {
    const slow = deferred<ProductionComparison>()
    productionMock.mockReturnValueOnce(slow.promise)
    const loading = useProductionStore.getState().load('a')
    useProductionStore.getState().clear()
    slow.resolve(comparison('a'))
    await loading
    expect(useProductionStore.getState()).toMatchObject(INITIAL_PRODUCTION_STATE)
  })

  it('treats an abort as no error', async () => {
    productionMock.mockRejectedValueOnce(new DOMException('gone', 'AbortError'))
    await useProductionStore.getState().load('a')
    expect(useProductionStore.getState().error).toBeNull()
  })

  it('reloading the same run keeps its comparison while it loads', async () => {
    productionMock.mockResolvedValueOnce(comparison('a'))
    await useProductionStore.getState().load('a')
    const again = deferred<ProductionComparison>()
    productionMock.mockReturnValueOnce(again.promise)
    const loading = useProductionStore.getState().load('a')
    expect(useProductionStore.getState().comparison?.run_id).toBe('a')
    again.resolve(comparison('a'))
    await loading
  })
})
