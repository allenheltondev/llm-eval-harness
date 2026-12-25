/** optimizeStore: what each choice asks the API, stale answers, and arms the window left behind. */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { EvaluatedSuiteList, OptimizePreview } from '../../api'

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
const { INITIAL_OPTIMIZE_STATE, useOptimizeStore, windowBound } = await import('../optimizeStore')

const state = () => useOptimizeStore.getState()

function suites(...names: string[]): EvaluatedSuiteList {
  return {
    items: names.map(name => ({ name, evaluations: 1, first_ts: '', last_ts: '' })),
    truncated: false
  }
}

/** A preview recognisable by its suite; nothing here reads the rest. */
function preview(name: string): OptimizePreview {
  return { source: { suite_name: name }, arms: [], compatible: [] } as unknown as OptimizePreview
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

const unknownArm = () =>
  new ApiError("No compatible evaluation of 'gone'", { code: 'optimize_unknown_arm', status: 400 })

beforeEach(async () => {
  suitesMock.mockReset().mockResolvedValue(suites('support', 'billing'))
  optimizeMock.mockReset().mockResolvedValue(preview('support'))
  // A request left over from the test before is cancelled, not only forgotten.
  await state().choose({ suite: null })
  useOptimizeStore.setState({ ...INITIAL_OPTIMIZE_STATE })
})

describe('windowBound', () => {
  it('takes a time as this browser means it', () => {
    expect(windowBound('2026-08-01T09:30', 'since')).toBe(new Date(2026, 7, 1, 9, 30).toISOString())
  })

  it('runs a window to the end of the minute it names', () => {
    expect(windowBound('2026-08-01T09:30', 'until')).toBe(
      new Date(2026, 7, 1, 9, 30, 59, 999).toISOString()
    )
  })

  it('leaves an end open when it is empty or not a time', () => {
    expect(windowBound('', 'since')).toBeUndefined()
    expect(windowBound('', 'until')).toBeUndefined()
    expect(windowBound('soon', 'since')).toBeUndefined()
  })
})

describe('optimizeStore: opening', () => {
  it('loads the suites, and no preview until one is chosen', async () => {
    const opening = state().open()
    expect(state().suitesLoading).toBe(true)
    await opening

    expect(suitesMock).toHaveBeenCalledWith(
      { execution: undefined },
      { signal: expect.any(AbortSignal) }
    )
    expect(state()).toMatchObject({ suitesLoading: false, suitesLoaded: true, suitesError: null })
    expect(state().suites.map(({ name }) => name)).toEqual(['support', 'billing'])
    expect(optimizeMock).not.toHaveBeenCalled()
  })

  it('says when the suites could not be loaded, and forgets it on the next try', async () => {
    suitesMock.mockRejectedValueOnce(new ApiError('no lane', { code: 'cloud_lane_unavailable' }))
    await state().open('cloud')
    expect(state().suitesError).toEqual({ code: 'cloud_lane_unavailable', message: 'no lane' })
    expect(state()).toMatchObject({ suitesLoading: false, suitesLoaded: false })

    await state().open('cloud')
    expect(state().suitesError).toBeNull()
  })

  it('opened again, keeps the choices and refreshes what they show', async () => {
    await state().open()
    await state().choose({ suite: 'support', since: '2026-08-01T00:00' })
    optimizeMock.mockClear()

    const again = state().open()
    expect(state().preview).not.toBeNull()
    await again

    expect(state()).toMatchObject({ suite: 'support', since: '2026-08-01T00:00' })
    expect(optimizeMock).toHaveBeenCalledTimes(1)
  })

  it('starts the choices over for another history, except the window', async () => {
    await state().open()
    await state().choose({ suite: 'support', until: '2026-08-02T00:00', referenceArm: 'primary' })
    optimizeMock.mockClear()

    await state().open('cloud')

    expect(state()).toMatchObject({
      execution: 'cloud',
      suite: null,
      referenceArm: null,
      preview: null,
      until: '2026-08-02T00:00'
    })
    expect(suitesMock).toHaveBeenLastCalledWith({ execution: 'cloud' }, expect.anything())
    expect(optimizeMock).not.toHaveBeenCalled()
  })

  it('keeps the suites of the history asked for last', async () => {
    const slow = deferred<EvaluatedSuiteList>()
    suitesMock.mockReturnValueOnce(slow.promise)
    const local = state().open()
    const cloud = state().open('cloud')
    slow.reject(new ApiError('late'))
    await Promise.all([local, cloud])
    expect(state().suitesError).toBeNull()

    const slower = deferred<EvaluatedSuiteList>()
    suitesMock.mockReturnValueOnce(slower.promise).mockResolvedValueOnce(suites('new'))
    const first = state().open()
    const second = state().open('cloud')
    slower.resolve(suites('stale'))
    await Promise.all([first, second])
    expect(state().suites.map(({ name }) => name)).toEqual(['new'])
  })
})

describe('optimizeStore: choosing', () => {
  it('asks about the suite in the window, as instants', async () => {
    await state().choose({
      suite: 'support',
      since: '2026-08-01T09:30',
      until: '2026-08-02T09:30'
    })

    expect(optimizeMock).toHaveBeenCalledWith(
      {
        suite: 'support',
        since: windowBound('2026-08-01T09:30', 'since'),
        until: windowBound('2026-08-02T09:30', 'until'),
        execution: undefined
      },
      { signal: expect.any(AbortSignal) }
    )
    expect(state()).toMatchObject({ loading: false, error: null, preview: preview('support') })
  })

  it('reads the history it was opened on', async () => {
    await state().open('cloud')
    await state().choose({ suite: 'support' })

    expect(optimizeMock.mock.lastCall?.[0]).toMatchObject({ execution: 'cloud' })
  })

  it('asks for a pairing only once both arms are chosen', async () => {
    await state().choose({ suite: 'support' })
    await state().choose({ referenceArm: 'primary' })
    expect(optimizeMock.mock.lastCall?.[0]).not.toHaveProperty('reference_arm')
    await state().choose({ referenceArm: null, candidateArm: 'fallback' })
    expect(optimizeMock.mock.lastCall?.[0]).not.toHaveProperty('candidate_arm')

    await state().choose({ referenceArm: 'primary' })
    expect(optimizeMock).toHaveBeenLastCalledWith(
      expect.objectContaining({ reference_arm: 'primary', candidate_arm: 'fallback' }),
      { signal: expect.any(AbortSignal) }
    )
  })

  it('keeps the arms when the suite chosen is the one already open', async () => {
    await state().choose({ suite: 'support', referenceArm: 'primary', candidateArm: 'fallback' })

    await state().choose({ suite: 'support' })

    expect(state()).toMatchObject({ referenceArm: 'primary', candidateArm: 'fallback' })
  })

  it('drops the arms and the preview with the suite they belong to', async () => {
    await state().choose({ suite: 'support', referenceArm: 'primary', candidateArm: 'fallback' })
    const slow = deferred<OptimizePreview>()
    optimizeMock.mockReturnValueOnce(slow.promise)

    const choosing = state().choose({ suite: 'billing' })

    expect(state()).toMatchObject({
      suite: 'billing',
      referenceArm: null,
      candidateArm: null,
      preview: null,
      loading: true
    })
    slow.resolve(preview('billing'))
    await choosing
    expect(state().preview).toEqual(preview('billing'))
  })

  it('keeps the arms, and the preview on show, while the window moves', async () => {
    await state().choose({ suite: 'support', referenceArm: 'primary', candidateArm: 'fallback' })
    const slow = deferred<OptimizePreview>()
    optimizeMock.mockReturnValueOnce(slow.promise)

    const moving = state().choose({ since: '2026-08-01T00:00' })

    expect(state()).toMatchObject({ referenceArm: 'primary', loading: true })
    expect(state().preview).toEqual(preview('support'))
    slow.resolve(preview('moved'))
    await moving
    expect(state().preview).toEqual(preview('moved'))
  })

  it('has nothing to show once no suite is chosen', async () => {
    await state().choose({ suite: 'support' })
    optimizeMock.mockClear()

    await state().choose({ suite: null })

    expect(state()).toMatchObject({ preview: null, loading: false, error: null })
    expect(optimizeMock).not.toHaveBeenCalled()
  })

  it('stops waiting for a preview when the suite is taken away', async () => {
    const slow = deferred<OptimizePreview>()
    optimizeMock.mockReturnValueOnce(slow.promise)
    const asked = state().choose({ suite: 'support' })
    expect(state().loading).toBe(true)

    await state().choose({ suite: null })
    expect(state()).toMatchObject({ loading: false, preview: null })
    slow.resolve(preview('support'))
    await asked

    expect(state().preview).toBeNull()
  })

  it('reads the preview without a pairing when the window has nothing of an arm', async () => {
    optimizeMock.mockImplementation((params: { reference_arm?: string }) =>
      params.reference_arm ? Promise.reject(unknownArm()) : Promise.resolve(preview('unpaired'))
    )

    await state().choose({ suite: 'support', referenceArm: 'primary', candidateArm: 'gone' })

    expect(state()).toMatchObject({ error: null, loading: false, preview: preview('unpaired') })
    // Still chosen: the next window may have it again.
    expect(state()).toMatchObject({ referenceArm: 'primary', candidateArm: 'gone' })
    expect(optimizeMock.mock.calls.map(([, options]) => options)).toEqual([
      { signal: expect.any(AbortSignal) },
      { signal: expect.any(AbortSignal) }
    ])
  })

  it('drops the preview for a request that failed: it answers another question', async () => {
    await state().choose({ suite: 'support', referenceArm: 'primary', candidateArm: 'fallback' })
    optimizeMock.mockRejectedValueOnce(
      new ApiError('The window ends before it starts', { code: 'optimize_window_inverted' })
    )

    await state().choose({ until: '2020-01-01T00:00' })

    expect(state()).toMatchObject({
      preview: null,
      loading: false,
      error: { code: 'optimize_window_inverted', message: 'The window ends before it starts' }
    })
    await state().reload()
    expect(state()).toMatchObject({ error: null, preview: preview('support') })
  })

  it('keeps only the answer to the question asked last', async () => {
    const [first, second] = [deferred<OptimizePreview>(), deferred<OptimizePreview>()]
    optimizeMock.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)

    const asked = state().choose({ suite: 'support' })
    const signal = optimizeMock.mock.calls[0][1].signal as AbortSignal
    const askedAgain = state().choose({ since: '2026-08-01T00:00' })
    expect(signal.aborted).toBe(true)
    second.resolve(preview('second'))
    await askedAgain
    first.resolve(preview('first'))
    await asked

    expect(state().preview).toEqual(preview('second'))
    expect(state().loading).toBe(false)
  })

  it('does not report the failure of a question no longer asked', async () => {
    const first = deferred<OptimizePreview>()
    optimizeMock.mockReturnValueOnce(first.promise)

    const asked = state().choose({ suite: 'support' })
    await state().choose({ since: '2026-08-01T00:00' })
    first.reject(new ApiError('late', { code: 'internal_error', status: 500 }))
    await asked

    expect(state()).toMatchObject({ error: null, preview: preview('support') })
  })

  it('takes a cancelled request for neither an answer nor an error', async () => {
    optimizeMock.mockRejectedValueOnce(new DOMException('gone', 'AbortError'))
    suitesMock.mockRejectedValueOnce(new DOMException('gone', 'AbortError'))

    await state().open()
    await state().choose({ suite: 'support' })

    expect(state()).toMatchObject({ error: null, suitesError: null, preview: null })
  })
})
