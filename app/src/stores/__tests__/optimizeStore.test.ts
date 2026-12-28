/**
 * optimizeStore: the answer kept is always the answer to the question asked last -- changed
 * questions, other arms, other lanes and late responses included.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { CompatibleHistory } from '../../api'
import { compatible, history, paired } from '../../features/evals/__tests__/optimizeFixtures'

const optimizeMock = vi.fn()
const suitesMock = vi.fn()

vi.mock('../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      evaluations: {
        ...actual.api.evaluations,
        optimize: optimizeMock,
        optimizeSuites: suitesMock
      }
    }
  }
})

const { ApiError } = await import('../../api')
const { INITIAL_OPTIMIZE_STATE, isInverted, useOptimizeStore, windowOf } =
  await import('../optimizeStore')

const store = () => useOptimizeStore.getState()

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (error: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

/** What each request asked for, in order. */
const asked = () => optimizeMock.mock.calls.map(([params]) => params)

const ANY_TIME = { from: '', to: '', fromTime: '', toTime: '' }

beforeEach(() => {
  optimizeMock.mockReset()
  suitesMock.mockReset()
  suitesMock.mockResolvedValue({ items: [{ name: 'support', evaluations: 3 }], truncated: false })
  store().ask({ ...ANY_TIME, suite: '' }) // drops whatever the last test left in flight
  useOptimizeStore.setState(INITIAL_OPTIMIZE_STATE)
})

describe('the window', () => {
  it('is the days picked, whole, where the reader is', () => {
    expect(windowOf({ ...ANY_TIME, from: '2026-08-01', to: '2026-08-02' })).toEqual({
      since: new Date(2026, 7, 1).toISOString(),
      until: new Date(2026, 7, 2, 23, 59, 59, 999).toISOString()
    })
  })

  it('starts and ends at a time when one is given, the last minute included', () => {
    const window = { from: '2026-08-01', fromTime: '14:05', to: '2026-08-01', toTime: '14:06' }
    expect(windowOf(window)).toEqual({
      since: new Date(2026, 7, 1, 14, 5).toISOString(),
      until: new Date(2026, 7, 1, 14, 6, 59, 999).toISOString()
    })
  })

  it('is open at an end with no day, whatever its time says', () => {
    expect(windowOf({ ...ANY_TIME, fromTime: '14:05', toTime: '15:00' })).toEqual({})
    expect(Object.keys(windowOf({ ...ANY_TIME, from: '2026-08-01' }))).toEqual(['since'])
    expect(Object.keys(windowOf({ ...ANY_TIME, to: '2026-08-01' }))).toEqual(['until'])
  })

  it('is inverted only when it ends before it starts', () => {
    const day = { from: '2026-08-02', to: '2026-08-02' }
    expect(isInverted({ ...ANY_TIME, ...day })).toBe(false)
    expect(isInverted({ ...day, fromTime: '14:05', toTime: '14:05' })).toBe(false)
    expect(isInverted({ ...day, fromTime: '14:05', toTime: '14:04' })).toBe(true)
    expect(isInverted({ ...ANY_TIME, from: '2026-08-02', to: '2026-08-01' })).toBe(true)
    expect(isInverted({ ...ANY_TIME, from: '2026-08-02' })).toBe(false)
    expect(isInverted({ ...ANY_TIME, to: '2026-08-02' })).toBe(false)
  })
})

describe('the suites to choose from', () => {
  it('are listed for this server, and say when some may be missing', async () => {
    suitesMock.mockResolvedValue({ items: [{ name: 'a', evaluations: 1 }], truncated: true })

    expect(store().suites).toBeNull()
    await store().loadSuites()

    expect(suitesMock).toHaveBeenCalledWith({}, { signal: expect.any(AbortSignal) })
    expect(store()).toMatchObject({
      suites: [{ name: 'a', evaluations: 1 }],
      suitesTruncated: true
    })
  })

  it('keep the reason they could not be listed until they can', async () => {
    suitesMock.mockRejectedValueOnce(new ApiError('no table', { code: 'x', status: 400 }))
    await store().loadSuites()
    expect(store()).toMatchObject({
      suites: null,
      suitesError: { code: 'x', message: 'no table' }
    })

    await store().loadSuites()
    expect(store().suitesError).toBeNull()
  })

  it('are the other lane’s once the lane is changed, and the chosen one goes', async () => {
    store().ask({ suite: 'support' })
    suitesMock.mockResolvedValue({ items: [{ name: 'cloudy', evaluations: 1 }], truncated: false })

    store().ask({ cloud: true })
    expect(store()).toMatchObject({ cloud: true, suite: '', suites: null })
    await vi.waitFor(() => expect(store().suites).toHaveLength(1))

    expect(suitesMock).toHaveBeenLastCalledWith(
      { execution: 'cloud' },
      { signal: expect.any(AbortSignal) }
    )
    suitesMock.mockClear()
    store().ask({ cloud: true, suite: 'cloudy' })
    expect(suitesMock).not.toHaveBeenCalled()
  })

  it('ignore a list, or a failure, that a newer request overtook', async () => {
    const slow = deferred<never>()
    const slower = deferred<unknown>()
    suitesMock.mockReturnValueOnce(slow.promise).mockReturnValueOnce(slower.promise)
    const first = store().loadSuites()
    const second = store().loadSuites()
    await store().loadSuites()

    slow.reject(new ApiError('late', { code: 'x', status: 500 }))
    slower.resolve({ items: [], truncated: true })
    await Promise.all([first, second])

    expect(store()).toMatchObject({ suitesError: null, suitesTruncated: false })
    expect(store().suites).toHaveLength(1)
  })
})

describe('a preview', () => {
  it('answers the question as it stands', async () => {
    optimizeMock.mockResolvedValue(history())
    store().ask({ suite: 'support', from: '2026-08-01', cloud: true })

    const previewing = store().preview()
    expect(store()).toMatchObject({ loading: true, history: null })
    await previewing

    expect(asked()).toEqual([
      { suite: 'support', since: new Date(2026, 7, 1).toISOString(), execution: 'cloud' }
    ])
    expect(store()).toMatchObject({ loading: false, error: null })
    expect(store().history?.compatible).toHaveLength(2)
  })

  it('keeps why it failed, and a new question clears it', async () => {
    optimizeMock.mockRejectedValue(new ApiError('boom', { code: 'internal_error', status: 500 }))
    store().ask({ suite: 'support' })

    await store().preview()
    expect(store()).toMatchObject({
      history: null,
      loading: false,
      error: { code: 'internal_error', message: 'boom' }
    })

    store().ask({ from: '2026-08-01' })
    expect(store().error).toBeNull()
  })

  it('reports a date that cannot be sent instead of ignoring it', async () => {
    store().ask({ suite: 'support', from: 'not-a-day' })

    await store().preview()

    expect(optimizeMock).not.toHaveBeenCalled()
    expect(store().error).not.toBeNull()
  })

  it('is dropped as soon as the question changes, and a late answer to it is ignored', async () => {
    optimizeMock.mockResolvedValueOnce(history())
    store().ask({ suite: 'support' })
    await store().preview()

    store().ask({ to: '2026-08-31' })
    expect(store().history).toBeNull()

    const late = deferred<CompatibleHistory>()
    optimizeMock.mockReturnValueOnce(late.promise)
    const previewing = store().preview()
    store().ask({ suite: 'billing' })
    expect(store().loading).toBe(false)
    late.resolve(history())
    await previewing

    expect(store()).toMatchObject({ suite: 'billing', history: null, loading: false })
    expect(optimizeMock.mock.calls[1][1].signal.aborted).toBe(true)
  })

  it('that fails after the question changed is not the new question’s failure', async () => {
    const late = deferred<CompatibleHistory>()
    optimizeMock.mockReturnValueOnce(late.promise)
    store().ask({ suite: 'support' })
    const previewing = store().preview()

    store().ask({ suite: 'billing' })
    late.reject(new ApiError('late', { code: 'x', status: 500 }))
    await previewing

    expect(store().error).toBeNull()
  })
})

describe('two arms', () => {
  async function previewed(answer = history()) {
    optimizeMock.mockResolvedValueOnce(answer)
    store().ask({ suite: 'support' })
    await store().preview()
  }

  it('are compared once both are chosen', async () => {
    await previewed()
    optimizeMock.mockResolvedValueOnce(history({ paired: paired() }))

    await store().chooseArms({ referenceArm: 'primary' })
    expect(optimizeMock).toHaveBeenCalledTimes(1)

    const choosing = store().chooseArms({ candidateArm: 'fallback' })
    // The preview stays while the pair loads.
    expect(store()).toMatchObject({ loading: true })
    expect(store().history).not.toBeNull()
    await choosing

    expect(asked()[1]).toEqual({
      suite: 'support',
      reference_arm: 'primary',
      candidate_arm: 'fallback'
    })
    expect(store().history?.paired?.paired_cases).toBe(1)
    expect(store().loading).toBe(false)
  })

  it('lose their outcomes at once when either changes', async () => {
    await previewed()
    optimizeMock.mockResolvedValueOnce(history({ paired: paired() }))
    await store().chooseArms({ referenceArm: 'primary', candidateArm: 'fallback' })

    const slow = deferred<CompatibleHistory>()
    optimizeMock.mockReturnValueOnce(slow.promise)
    const choosing = store().chooseArms({ candidateArm: 'third' })
    expect(store().history?.paired).toBeUndefined()

    // Clearing one while its pair loads is no longer waiting for anything.
    await store().chooseArms({ candidateArm: '' })
    expect(store().loading).toBe(false)
    slow.resolve(history({ paired: paired() }))
    await choosing
    expect(store().history?.paired).toBeUndefined()
  })

  it('keep the preview when they cannot be compared', async () => {
    await previewed()
    optimizeMock.mockRejectedValueOnce(
      new ApiError('gone', { code: 'optimize_unknown_arm', status: 400 })
    )

    await store().chooseArms({ referenceArm: 'primary', candidateArm: 'fallback' })

    expect(store().error?.code).toBe('optimize_unknown_arm')
    expect(store().history?.compatible).toHaveLength(2)
  })

  it('are compared again when only the dates change', async () => {
    await previewed()
    optimizeMock.mockResolvedValue(history({ paired: paired() }))
    await store().chooseArms({ referenceArm: 'primary', candidateArm: 'fallback' })

    store().ask({ from: '2026-08-01' })
    expect(store()).toMatchObject({ referenceArm: 'primary', candidateArm: 'fallback' })
    await store().preview()

    const since = new Date(2026, 7, 1).toISOString()
    expect(asked().slice(2)).toEqual([
      { suite: 'support', since },
      { suite: 'support', since, reference_arm: 'primary', candidate_arm: 'fallback' }
    ])
    expect(store().history?.paired).toBeDefined()
  })

  it('are left alone by a preview that another question overtook', async () => {
    await previewed()
    optimizeMock.mockResolvedValueOnce(history({ paired: paired() }))
    await store().chooseArms({ referenceArm: 'primary', candidateArm: 'fallback' })
    const late = deferred<CompatibleHistory>()
    optimizeMock.mockClear()
    optimizeMock.mockReturnValueOnce(late.promise)

    store().ask({ from: '2026-08-01' })
    const previewing = store().preview()
    store().ask({ from: '2026-08-02' })
    late.resolve(history())
    await previewing

    expect(store()).toMatchObject({ referenceArm: 'primary', candidateArm: 'fallback' })
    expect(optimizeMock).toHaveBeenCalledTimes(1)
  })

  it('drop the one that has nothing left in the new dates', async () => {
    await previewed()
    optimizeMock.mockResolvedValueOnce(history({ paired: paired() }))
    await store().chooseArms({ referenceArm: 'primary', candidateArm: 'fallback' })
    optimizeMock.mockClear()

    await previewedAgainWithOnly('primary')

    expect(store()).toMatchObject({ referenceArm: 'primary', candidateArm: '', error: null })
    expect(optimizeMock).toHaveBeenCalledTimes(1)

    async function previewedAgainWithOnly(arm: string) {
      optimizeMock.mockResolvedValueOnce(history({ compatible: [compatible('e', arm)] }))
      store().ask({ from: '2026-08-01' })
      await store().preview()
    }
  })

  it('belong to their suite', async () => {
    await previewed()
    await store().chooseArms({ referenceArm: 'primary' })

    store().ask({ suite: 'billing' })

    expect(store()).toMatchObject({ referenceArm: '', candidateArm: '' })
  })
})
