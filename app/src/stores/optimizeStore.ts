/**
 * Optimize: which of a suite's past evaluations can be compared, and how two arms did (#115).
 *
 * The question (a suite, the dates, the lane) and its answer are kept together so that the
 * answer on screen always belongs to the question above it: changing the question drops the
 * answer, and choosing another arm drops the last pair's outcomes, before anything new is
 * fetched. A response to a question since changed is ignored. The arms chosen outlast a
 * change of dates, because narrowing the dates is how each arm is brought to one evaluation.
 *
 * It is a store, not view state, because the view's links lead away from it: opening an
 * evaluation and coming back finds the preview as it was.
 */

import { create } from 'zustand'
import { api } from '../api'
import type { CompatibleHistory, OptimizeParams, OptimizeSuite } from '../api'
import { toStoreError, type StoreError } from './errors'

/** The dates to include, both ends in, as the reader's clock has them. */
export interface OptimizeWindow {
  /** The first and last day (`YYYY-MM-DD`); `''` leaves that end open. */
  from: string
  to: string
  /**
   * When on that day (`HH:MM`), or `''` for all of it. Two runs of a suite are often minutes
   * apart, and only a time can tell them apart.
   */
  fromTime: string
  toTime: string
}

export interface OptimizeQuestion extends OptimizeWindow {
  /** The source suite's name; `''` until one is chosen. */
  suite: string
  /** Read the cloud lane's evaluations instead of this server's history. */
  cloud: boolean
}

export interface OptimizeStateData extends OptimizeQuestion {
  /* --- what can be chosen --------------------------------------------------- */
  /** `null` until they have been listed, which is not the same as there being none. */
  suites: OptimizeSuite[] | null
  /** Only the newest evaluations were read, so an older suite may not be listed. */
  suitesTruncated: boolean
  suitesError: StoreError | null

  /* --- the answer ------------------------------------------------------------ */
  history: CompatibleHistory | null
  /** The arms chosen from `history.arms`; `''` until chosen. */
  referenceArm: string
  candidateArm: string
  loading: boolean
  error: StoreError | null
}

export interface OptimizeActions {
  /** List the suites the lane has history of. */
  loadSuites(): Promise<void>
  /** Change the question. Another lane has other suites, so those are listed again. */
  ask(change: Partial<OptimizeQuestion>): void
  /**
   * Answer the question: what can be compared, and what was left out. Arms already chosen
   * that are still there are compared again.
   */
  preview(): Promise<void>
  /** Choose an arm (`''` to clear it). With both chosen, fetch their outcomes. */
  chooseArms(change: { referenceArm?: string; candidateArm?: string }): Promise<void>
}

export type OptimizeStore = OptimizeStateData & OptimizeActions

const NO_ANSWER = { history: null, loading: false, error: null }
const NO_ARMS = { referenceArm: '', candidateArm: '' }

export const INITIAL_OPTIMIZE_STATE: OptimizeStateData = {
  suite: '',
  from: '',
  to: '',
  fromTime: '',
  toTime: '',
  cloud: false,
  suites: null,
  suitesTruncated: false,
  suitesError: null,
  ...NO_ANSWER,
  ...NO_ARMS
}

/** Each end of the window as local time, the last minute included; `''` when it is open. */
function endsOf({ from, fromTime, to, toTime }: OptimizeWindow): { start: string; end: string } {
  return {
    start: from && `${from}T${fromTime || '00:00'}:00.000`,
    end: to && `${to}T${toTime || '23:59'}:59.999`
  }
}

/** Whether the window ends before it starts, so nothing could be in it. */
export function isInverted(window: OptimizeWindow): boolean {
  const { start, end } = endsOf(window)
  return end !== '' && start > end
}

/** The window as moments: the server knows neither the reader's days nor their time zone. */
export function windowOf(window: OptimizeWindow): Pick<OptimizeParams, 'since' | 'until'> {
  const { start, end } = endsOf(window)
  return {
    ...(start ? { since: new Date(start).toISOString() } : {}),
    ...(end ? { until: new Date(end).toISOString() } : {})
  }
}

function laneOf(cloud: boolean): Pick<OptimizeParams, 'execution'> {
  return cloud ? { execution: 'cloud' } : {}
}

/** The request each half of the state is waiting for; an older one's response is dropped. */
let suitesRequest: AbortController | null = null
let historyRequest: AbortController | null = null

export const useOptimizeStore = create<OptimizeStore>()((set, get) => {
  function dropRequest() {
    historyRequest?.abort()
    historyRequest = null
  }

  /** Ask the server; whether its response was used, not failed or overtaken. */
  async function read(
    arms: Pick<OptimizeParams, 'reference_arm' | 'candidate_arm'> = {}
  ): Promise<boolean> {
    dropRequest()
    const controller = new AbortController()
    historyRequest = controller
    set({ loading: true, error: null })
    const question = get()
    try {
      const history = await api.evaluations.optimize(
        { suite: question.suite, ...windowOf(question), ...arms, ...laneOf(question.cloud) },
        { signal: controller.signal }
      )
      if (historyRequest !== controller) return false
      set({ history, loading: false })
      return true
    } catch (error) {
      if (historyRequest === controller) set({ loading: false, error: toStoreError(error) })
      return false
    }
  }

  return {
    ...INITIAL_OPTIMIZE_STATE,

    async loadSuites() {
      suitesRequest?.abort()
      const controller = new AbortController()
      suitesRequest = controller
      set({ suitesError: null })
      try {
        const listed = await api.evaluations.optimizeSuites(laneOf(get().cloud), {
          signal: controller.signal
        })
        if (suitesRequest !== controller) return
        set({ suites: listed.items, suitesTruncated: listed.truncated })
      } catch (error) {
        if (suitesRequest === controller) set({ suitesError: toStoreError(error) })
      }
    },

    ask(change) {
      dropRequest()
      const before = get()
      const otherLane = change.cloud !== undefined && change.cloud !== before.cloud
      set({ ...(otherLane ? { suites: null, suite: '' } : {}), ...change, ...NO_ANSWER })
      if (get().suite !== before.suite) set(NO_ARMS)
      if (otherLane) void get().loadSuites()
    },

    async preview() {
      set(NO_ANSWER)
      if (!(await read())) return
      const { history, referenceArm, candidateArm, chooseArms } = get()
      const there = (arm: string) => (history?.arms.some(entry => entry.arm === arm) ? arm : '')
      await chooseArms({ referenceArm: there(referenceArm), candidateArm: there(candidateArm) })
    },

    async chooseArms(change) {
      dropRequest()
      const { history } = get()
      set({
        ...change,
        // The outcomes shown are the last pair's.
        history: history && { ...history, paired: undefined },
        loading: false,
        error: null
      })
      const { referenceArm, candidateArm } = get()
      if (referenceArm && candidateArm) {
        await read({ reference_arm: referenceArm, candidate_arm: candidateArm })
      }
    }
  }
})
