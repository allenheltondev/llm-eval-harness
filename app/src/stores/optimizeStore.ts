/**
 * Optimize, on the Evals tab: a suite and a window, the past evaluations in it that can be
 * read together, and two of their arms paired.
 *
 * The choices live here, not in the panel, so following a link out of it (to an evaluation it
 * lists) and coming back finds them as they were.
 *
 * `open` names the history to read, loads the suites in it and refreshes the preview; `choose`
 * changes any of the choices and loads the preview they ask for. A newer request cancels the
 * one before it, so a slow answer never replaces the one asked for last, and the preview on
 * show stays until its successor arrives.
 *
 * Moving the window can leave a chosen arm with nothing in it, which the API refuses
 * (`optimize_unknown_arm`). The arm stays chosen -- the next window may have it again -- and
 * the preview is read without pairing; the panel says which arm is missing.
 */

import { create } from 'zustand'
import { api } from '../api'
import type { EvaluatedSuite, OptimizeParams, OptimizePreview } from '../api'
import { isAborted, toStoreError, type StoreError } from './errors'

/** What the reader has chosen. */
export interface OptimizeChoices {
  suite: string | null
  /** The window's ends as `datetime-local` values, in this browser's time; `''` leaves one open. */
  since: string
  until: string
  referenceArm: string | null
  candidateArm: string | null
}

export interface OptimizeStateData extends OptimizeChoices {
  /** Which history is read, as in `EvaluationListParams`. */
  execution: 'cloud' | undefined

  suites: EvaluatedSuite[]
  suitesTruncated: boolean
  suitesLoading: boolean
  suitesLoaded: boolean
  suitesError: StoreError | null

  /** For the suite chosen; it may be a moment behind the other choices while `loading`. */
  preview: OptimizePreview | null
  loading: boolean
  error: StoreError | null
}

export interface OptimizeActions {
  /** Read a history (another one starts the choices over) and refresh the preview. */
  open(execution?: 'cloud'): Promise<void>
  /** Change some of the choices and load the preview they ask for. */
  choose(choices: Partial<OptimizeChoices>): Promise<void>
  /** Load the preview for the choices as they are. */
  reload(): Promise<void>
}

export type OptimizeStore = OptimizeStateData & OptimizeActions

export const INITIAL_OPTIMIZE_STATE: OptimizeStateData = {
  suite: null,
  since: '',
  until: '',
  referenceArm: null,
  candidateArm: null,
  execution: undefined,
  suites: [],
  suitesTruncated: false,
  suitesLoading: false,
  suitesLoaded: false,
  suitesError: null,
  preview: null,
  loading: false,
  error: null
}

/**
 * One end of the window, a `datetime-local` value, as the instant the API is asked about;
 * `undefined` when it is open. The field shows whole minutes, so a window until 12:30 includes
 * all of 12:30.
 */
export function windowBound(value: string, end: 'since' | 'until'): string | undefined {
  const at = new Date(value)
  if (Number.isNaN(at.getTime())) return undefined
  if (end === 'until') at.setSeconds(59, 999)
  return at.toISOString()
}

/** The current requests (not serializable → module scope); one replaced is aborted. */
let suitesRequest: AbortController | null = null
let previewRequest: AbortController | null = null

export const useOptimizeStore = create<OptimizeStore>()((set, get) => {
  async function loadSuites(): Promise<void> {
    suitesRequest?.abort()
    const request = new AbortController()
    suitesRequest = request
    set({ suitesLoading: true, suitesError: null })
    try {
      const { execution } = get()
      const found = await api.evaluations.suites({ execution }, { signal: request.signal })
      if (suitesRequest !== request) return
      set({
        suites: found.items,
        suitesTruncated: found.truncated,
        suitesLoading: false,
        suitesLoaded: true
      })
    } catch (error) {
      if (suitesRequest !== request || isAborted(error)) return
      set({ suitesLoading: false, suitesError: toStoreError(error) })
    }
  }

  /** The preview for `params`, paired on the arms when both have something in the window. */
  async function read(
    params: OptimizeParams,
    { referenceArm, candidateArm }: OptimizeChoices,
    signal: AbortSignal
  ): Promise<OptimizePreview> {
    if (referenceArm === null || candidateArm === null) {
      return api.evaluations.optimize(params, { signal })
    }
    try {
      return await api.evaluations.optimize(
        { ...params, reference_arm: referenceArm, candidate_arm: candidateArm },
        { signal }
      )
    } catch (error) {
      if (toStoreError(error).code !== 'optimize_unknown_arm') throw error
      return api.evaluations.optimize(params, { signal })
    }
  }

  return {
    ...INITIAL_OPTIMIZE_STATE,

    open: async execution => {
      if (get().execution !== execution) {
        // Another history has other suites and arms; the window still means what it did.
        const { since, until } = get()
        set({ ...INITIAL_OPTIMIZE_STATE, execution, since, until })
      }
      await Promise.all([loadSuites(), get().reload()])
    },

    choose: async choices => {
      const otherSuite = 'suite' in choices && choices.suite !== get().suite
      set({
        // The arms were the last suite's, and so is the preview.
        ...(otherSuite ? { referenceArm: null, candidateArm: null, preview: null } : {}),
        ...choices
      })
      await get().reload()
    },

    reload: async () => {
      previewRequest?.abort()
      const { suite, since, until, execution } = get()
      if (suite === null) {
        previewRequest = null
        set({ preview: null, loading: false, error: null })
        return
      }
      const request = new AbortController()
      previewRequest = request
      set({ loading: true, error: null })
      try {
        const params: OptimizeParams = {
          suite,
          since: windowBound(since, 'since'),
          until: windowBound(until, 'until'),
          execution
        }
        const preview = await read(params, get(), request.signal)
        if (previewRequest !== request) return
        set({ preview, loading: false })
      } catch (error) {
        if (previewRequest !== request || isAborted(error)) return
        // What is on show answers a question no longer being asked.
        set({ preview: null, loading: false, error: toStoreError(error) })
      }
    }
  }
})
