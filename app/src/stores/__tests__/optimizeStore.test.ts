/** optimizeStore: what is asked, what is kept showing, and which arms survive a new window. */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { EvaluatedSuiteList, HistoryPreview } from '../../api'
import type { OptimizeQuestion } from '../optimizeStore'

const suitesMock = vi.fn()
const optimizeMock = vi.fn()

vi.mock('../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      evaluations: { ...actual.api.evaluations, suites: suitesMock, optimize: optimizeMock }
    }
  }
})

const { ApiError } = await import('../../api')
const { useOptimizeStore, INITIAL_OPTIMIZE_STATE, NO_ARMS, toPreviewParams } =
  await import('../optimizeStore')

const QUESTION: OptimizeQuestion = { suite: 'support', from: '', to: '', cloud: false }
const BOTH = { reference: 'primary', candidate: 'fallback' }

/** An answer with these arms, one evaluation each; `paired` as the server sends it for two. */
function preview(arms: string[], paired = false): HistoryPreview {
  return {
    source: null,
    window: { since: null, until: null },
    compatible: [],
    exclusions: [],
    arms: arms.map(arm => ({ arm, evaluations: [`e-${arm}`], count: 1 })),
    truncated: false,
    ...(paired ? { paired: { reference_arm: arms[0], candidate_arm: arms[1] } } : {})
  } as HistoryPreview
}

function suites(...names: string[]): EvaluatedSuiteList {
  return {
    items: names.map(name => ({ name, evaluations: 1, last_ts: '2026-08-10T12:00:00Z' })),
    truncated: false
  }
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

const state = () => useOptimizeStore.getState()
const unknownArm = () => new ApiError('no such arm', { code: 'optimize_unknown_arm', status: 400 })

beforeEach(() => {
  suitesMock.mockReset()
  optimizeMock.mockReset()
  state().clear()
})

describe('toPreviewParams', () => {
  it("reads the window on the reader's own clock, and includes its last minute", () => {
    const window = { from: '2026-08-10T09:30', to: '2026-08-10T14:05' }
    expect(toPreviewParams({ ...QUESTION, ...window })).toEqual({
      suite: 'support',
      since: new Date(2026, 7, 10, 9, 30, 0, 0).toISOString(),
      until: new Date(2026, 7, 10, 14, 5, 59, 999).toISOString()
    })
  })

  it('leaves out what is not asked for', () => {
    expect(toPreviewParams(QUESTION)).toEqual({ suite: 'support' })
    expect(toPreviewParams({ ...QUESTION, cloud: true })).toEqual({
      suite: 'support',
      execution: 'cloud'
    })
  })
})

describe('optimizeStore: suites', () => {
  it("loads a lane's suites", async () => {
    suitesMock.mockResolvedValueOnce({ ...suites('support', 'billing'), truncated: true })
    await state().loadSuites(false)

    expect(suitesMock).toHaveBeenCalledWith({}, { signal: expect.any(AbortSignal) })
    expect(state().suites.map(suite => suite.name)).toEqual(['support', 'billing'])
    expect(state()).toMatchObject({
      suitesTruncated: true,
      suitesLoading: false,
      suitesLoaded: true
    })
  })

  it("drops one lane's suites as soon as the other is asked for, and keeps them on a refresh", async () => {
    suitesMock.mockResolvedValueOnce(suites('local-suite'))
    await state().loadSuites(false)

    const refresh = deferred<EvaluatedSuiteList>()
    suitesMock.mockReturnValueOnce(refresh.promise)
    const refreshing = state().loadSuites(false)
    expect(state().suites).toHaveLength(1)

    const cloud = deferred<EvaluatedSuiteList>()
    suitesMock.mockReturnValueOnce(cloud.promise)
    const switching = state().loadSuites(true)
    expect(suitesMock).toHaveBeenLastCalledWith({ execution: 'cloud' }, expect.anything())
    expect(state()).toMatchObject({ suites: [], suitesLoaded: false })

    // The refresh lands after the switch: it is the wrong lane's by now.
    refresh.resolve(suites('late'))
    await refreshing
    expect(state().suites).toEqual([])
    cloud.resolve(suites('cloud-suite'))
    await switching
    expect(state().suites.map(suite => suite.name)).toEqual(['cloud-suite'])
  })

  it('records a failure, but not one of a request it gave up on', async () => {
    suitesMock.mockRejectedValueOnce(new ApiError('no lane', { code: 'cloud_lane_unavailable' }))
    await state().loadSuites(true)
    expect(state().suitesError).toEqual({ code: 'cloud_lane_unavailable', message: 'no lane' })
    expect(state().suitesLoading).toBe(false)

    const slow = deferred<EvaluatedSuiteList>()
    suitesMock.mockReturnValueOnce(slow.promise).mockResolvedValueOnce(suites('support'))
    const first = state().loadSuites(false)
    await state().loadSuites(false)
    slow.reject(new Error('late'))
    await first
    expect(state().suitesError).toBeNull()
  })
})

describe('optimizeStore: asking', () => {
  it('keeps the answer with its question', async () => {
    optimizeMock.mockResolvedValueOnce(preview(['primary']))
    await state().ask(QUESTION)

    expect(optimizeMock).toHaveBeenCalledWith(
      { suite: 'support' },
      { signal: expect.any(AbortSignal) }
    )
    expect(state()).toMatchObject({ question: QUESTION, loading: false, error: null })
    expect(state().preview?.arms).toHaveLength(1)
  })

  it('drops the old answer at once, and does not bring it back when the new one fails', async () => {
    optimizeMock.mockResolvedValueOnce(preview(['primary']))
    await state().ask(QUESTION)

    const next = deferred<HistoryPreview>()
    optimizeMock.mockReturnValueOnce(next.promise)
    const asking = state().ask({ ...QUESTION, suite: 'billing' })
    expect(state()).toMatchObject({ preview: null, loading: true })
    expect(state().question?.suite).toBe('billing')

    next.reject(new ApiError('down', { code: 'internal_error', status: 500 }))
    await asking
    expect(state()).toMatchObject({
      preview: null,
      loading: false,
      error: { code: 'internal_error', message: 'down' }
    })
  })

  it('answers only the question asked last', async () => {
    const slow = deferred<HistoryPreview>()
    const failing = deferred<HistoryPreview>()
    optimizeMock
      .mockReturnValueOnce(slow.promise)
      .mockReturnValueOnce(failing.promise)
      .mockResolvedValueOnce(preview(['third']))
    const first = state().ask(QUESTION)
    const second = state().ask({ ...QUESTION, suite: 'second' })
    await state().ask({ ...QUESTION, suite: 'third' })

    expect(optimizeMock.mock.calls[0][1].signal.aborted).toBe(true)
    slow.resolve(preview(['first']))
    failing.reject(new Error('late'))
    await Promise.all([first, second])
    expect(state().preview?.arms[0].arm).toBe('third')
    expect(state().error).toBeNull()
  })

  it('treats its own abort as no error', async () => {
    optimizeMock.mockRejectedValueOnce(new DOMException('gone', 'AbortError'))
    await state().ask(QUESTION)
    expect(state().error).toBeNull()
  })

  it('forgets everything on clear, a late answer included', async () => {
    const late = deferred<HistoryPreview>()
    const lateSuites = deferred<EvaluatedSuiteList>()
    optimizeMock.mockReturnValueOnce(late.promise)
    suitesMock.mockReturnValueOnce(lateSuites.promise)
    const pending = [state().ask(QUESTION), state().loadSuites(false)]
    state().clear()
    late.resolve(preview(['primary']))
    lateSuites.resolve(suites('support'))
    await Promise.all(pending)
    expect(state()).toMatchObject(INITIAL_OPTIMIZE_STATE)
  })
})

describe('optimizeStore: arms', () => {
  async function asked(...arms: string[]) {
    optimizeMock.mockResolvedValueOnce(preview(arms))
    await state().ask(QUESTION)
    optimizeMock.mockClear()
  }

  it('asks for pairs once both arms are chosen, and not before', async () => {
    await asked('primary', 'fallback')

    await state().chooseArms({ reference: 'primary', candidate: '' })
    expect(optimizeMock).not.toHaveBeenCalled()
    expect(state().arms).toEqual({ reference: 'primary', candidate: '' })

    optimizeMock.mockResolvedValueOnce(preview(['primary', 'fallback'], true))
    await state().chooseArms(BOTH)
    expect(optimizeMock).toHaveBeenCalledWith(
      { suite: 'support', reference_arm: 'primary', candidate_arm: 'fallback' },
      expect.anything()
    )
    expect(state().preview?.paired).toBeDefined()
    expect(state().arms).toEqual(BOTH)
  })

  it('never leaves one pair showing under other arms', async () => {
    await asked('primary', 'fallback', 'third')
    optimizeMock.mockResolvedValueOnce(preview(['primary', 'fallback', 'third'], true))
    await state().chooseArms(BOTH)

    optimizeMock.mockRejectedValueOnce(new Error('offline'))
    const choosing = state().chooseArms({ reference: 'primary', candidate: 'third' })
    expect(state()).toMatchObject({ loading: true })
    expect(state().preview?.paired).toBeUndefined()
    await choosing
    expect(state().preview?.paired).toBeUndefined()
    // What is compatible does not depend on the arms, so that is still there.
    expect(state().preview?.arms).toHaveLength(3)
    expect(state().error?.message).toBe('offline')
  })

  it('gives up on a pair when an arm is taken back', async () => {
    await asked('primary', 'fallback')
    const pairing = deferred<HistoryPreview>()
    optimizeMock.mockReturnValueOnce(pairing.promise)
    const choosing = state().chooseArms(BOTH)

    await state().chooseArms({ reference: '', candidate: 'fallback' })
    expect(state().loading).toBe(false)
    pairing.resolve(preview(['primary', 'fallback'], true))
    await choosing
    expect(state().preview?.paired).toBeUndefined()
  })

  it('has nothing to choose from before there is an answer', async () => {
    await state().chooseArms(BOTH)
    expect(optimizeMock).not.toHaveBeenCalled()
    expect(state().arms).toEqual(NO_ARMS)
  })

  it('keeps the arms for another window of the same suite, and not for another suite or lane', async () => {
    await asked('primary', 'fallback')
    optimizeMock.mockResolvedValue(preview(['primary', 'fallback'], true))
    await state().chooseArms(BOTH)

    await state().ask({ ...QUESTION, from: '2026-08-10T09:30' })
    expect(optimizeMock.mock.lastCall?.[0]).toMatchObject({ reference_arm: 'primary' })
    expect(state().arms).toEqual(BOTH)

    await state().ask({ ...QUESTION, cloud: true })
    expect(optimizeMock.mock.lastCall?.[0]).toEqual({ suite: 'support', execution: 'cloud' })
    expect(state().arms).toEqual(NO_ARMS)

    await state().chooseArms(BOTH)
    await state().ask({ ...QUESTION, suite: 'billing', cloud: true })
    expect(state().arms).toEqual(NO_ARMS)
  })

  it('still answers when the new window has nothing for an arm, and says which', async () => {
    await asked('primary', 'fallback')
    optimizeMock.mockResolvedValueOnce(preview(['primary', 'fallback'], true))
    await state().chooseArms(BOTH)
    optimizeMock.mockClear()

    optimizeMock.mockRejectedValueOnce(unknownArm()).mockResolvedValueOnce(preview(['primary']))
    await state().ask({ ...QUESTION, from: '2026-08-10T09:30' })

    expect(optimizeMock).toHaveBeenCalledTimes(2)
    expect(optimizeMock.mock.calls[1][0]).not.toHaveProperty('reference_arm')
    expect(state()).toMatchObject({
      error: null,
      arms: { reference: 'primary', candidate: '' },
      droppedArms: ['fallback']
    })

    await state().chooseArms({ reference: 'primary', candidate: '' })
    expect(state().droppedArms).toEqual([])
  })
})
