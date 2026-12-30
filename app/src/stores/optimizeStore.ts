/**
 * Optimize, in the Evals tab: a suite's compatible history, and two of its arms paired.
 *
 * A store rather than the panel's own state because reading a preview means leaving it:
 * every evaluation in it is a link, and coming back should find the question still asked
 * and its answer still there.
 *
 * What is showing always answers what was asked. A new question drops the old answer at
 * once, and choosing arms drops the pairs of the arms before, so a slow or failed request
 * never leaves one suite's history, or one arm's outcomes, under another's name.
 */

import { create } from 'zustand'
import { api } from '../api'
import type { EvaluatedSuite, HistoryPreview, HistoryPreviewParams } from '../api'
import { isAborted, toStoreError, type StoreError } from './errors'

/** What a preview is asked about. */
export interface OptimizeQuestion {
  suite: string
  /** The window's ends on the reader's own clock (`YYYY-MM-DDTHH:mm`); blank is open. */
  from: string
  to: string
  /** The cloud lane's evaluations, rather than this server's history. */
  cloud: boolean
}

/** The arms to pair, by name; blank is not chosen yet. */
export interface OptimizeArms {
  reference: string
  candidate: string
}

export const NO_ARMS: OptimizeArms = { reference: '', candidate: '' }

export interface OptimizeStateData {
  /** The suites there is history for in one lane: the cloud's, or this server's. */
  suites: EvaluatedSuite[]
  suitesCloud: boolean
  suitesTruncated: boolean
  suitesLoading: boolean
  suitesLoaded: boolean
  suitesError: StoreError | null

  question: OptimizeQuestion | null
  preview: HistoryPreview | null
  arms: OptimizeArms
  /** Chosen arms the latest answer has nothing for, and so no longer chosen. */
  droppedArms: string[]
  loading: boolean
  error: StoreError | null
}

export interface OptimizeActions {
  /** `GET /evaluations/suites` for a lane. */
  loadSuites(cloud: boolean): Promise<void>
  /**
   * Preview a suite's history. The chosen arms carry over to another window of the same
   * history: narrowing it is how an arm gets down to the one evaluation a pair takes.
   */
  ask(question: OptimizeQuestion): Promise<void>
  /** Choose the arms; with both, ask again to have their outcomes paired. */
  chooseArms(arms: OptimizeArms): Promise<void>
  clear(): void
}

export type OptimizeStore = OptimizeStateData & OptimizeActions

export const INITIAL_OPTIMIZE_STATE: OptimizeStateData = {
  suites: [],
  suitesCloud: false,
  suitesTruncated: false,
  suitesLoading: false,
  suitesLoaded: false,
  suitesError: null,
  question: null,
  preview: null,
  arms: NO_ARMS,
  droppedArms: [],
  loading: false,
  error: null
}

/** The question as the API takes it: instants, with the last minute included whole. */
export function toPreviewParams(question: OptimizeQuestion): HistoryPreviewParams {
  const params: HistoryPreviewParams = { suite: question.suite }
  if (question.from) params.since = new Date(question.from).toISOString()
  if (question.to) {
    const end = new Date(question.to)
    end.setSeconds(59, 999)
    params.until = end.toISOString()
  }
  if (question.cloud) params.execution = 'cloud'
  return params
}

/** The preview, with its arms paired when both are chosen and it has them. */
async function fetchPreview(
  question: OptimizeQuestion,
  arms: OptimizeArms,
  signal: AbortSignal
): Promise<HistoryPreview> {
  const params = toPreviewParams(question)
  if (arms.reference && arms.candidate) {
    try {
      return await api.evaluations.optimize(
        { ...params, reference_arm: arms.reference, candidate_arm: arms.candidate },
        { signal }
      )
    } catch (error) {
      // This window has nothing for one of them: the rest of the question still stands.
      if (toStoreError(error).code !== 'optimize_unknown_arm') throw error
    }
  }
  return api.evaluations.optimize(params, { signal })
}

let previewRequest: AbortController | null = null
let suitesRequest: AbortController | null = null

export const useOptimizeStore = create<OptimizeStore>()((set, get) => {
  async function answer(question: OptimizeQuestion, arms: OptimizeArms): Promise<void> {
    previewRequest?.abort()
    const controller = new AbortController()
    previewRequest = controller
    set({ question, arms, droppedArms: [], loading: true, error: null })
    try {
      const preview = await fetchPreview(question, arms, controller.signal)
      if (previewRequest !== controller) return
      const names = new Set(preview.arms.map(entry => entry.arm))
      const kept = (name: string) => (names.has(name) ? name : '')
      set({
        preview,
        loading: false,
        arms: { reference: kept(arms.reference), candidate: kept(arms.candidate) },
        droppedArms: [arms.reference, arms.candidate].filter(name => name && !names.has(name))
      })
    } catch (error) {
      if (previewRequest !== controller || isAborted(error)) return
      set({ loading: false, error: toStoreError(error) })
    }
  }

  return {
    ...INITIAL_OPTIMIZE_STATE,

    async loadSuites(cloud) {
      suitesRequest?.abort()
      const controller = new AbortController()
      suitesRequest = controller
      set({
        suitesLoading: true,
        suitesError: null,
        suitesCloud: cloud,
        // The other lane's suites are the wrong ones to pick from.
        ...(cloud === get().suitesCloud
          ? {}
          : { suites: [], suitesTruncated: false, suitesLoaded: false })
      })
      try {
        const list = await api.evaluations.suites(cloud ? { execution: 'cloud' } : {}, {
          signal: controller.signal
        })
        if (suitesRequest !== controller) return
        set({
          suites: list.items,
          suitesTruncated: list.truncated,
          suitesLoading: false,
          suitesLoaded: true
        })
      } catch (error) {
        if (suitesRequest !== controller || isAborted(error)) return
        set({ suitesLoading: false, suitesError: toStoreError(error) })
      }
    },

    async ask(question) {
      const { question: before, arms } = get()
      const sameHistory = before?.suite === question.suite && before.cloud === question.cloud
      set({ preview: null })
      await answer(question, sameHistory ? arms : NO_ARMS)
    },

    async chooseArms(arms) {
      const { question, preview } = get()
      if (!question || !preview) return
      set({ preview: { ...preview, paired: undefined } })
      if (arms.reference && arms.candidate) return answer(question, arms)
      // One arm pairs nothing, so a pair still on its way is not wanted either.
      previewRequest?.abort()
      previewRequest = null
      set({ arms, droppedArms: [], loading: false, error: null })
    },

    clear() {
      previewRequest?.abort()
      suitesRequest?.abort()
      previewRequest = null
      suitesRequest = null
      set({ ...INITIAL_OPTIMIZE_STATE })
    }
  }
})
