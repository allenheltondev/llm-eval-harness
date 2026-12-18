/**
 * The Benchmarks tab: Updraft benchmark runs and the report of the one open.
 *
 * Read-only. `loadRuns` lists the runs with jobs finished in the server's
 * default window (30 days); `openRun` fetches one run's paired report,
 * cancelling a report still loading for another run so a slow response never
 * overwrites the one the reader asked for last. `baseline` is the arm every
 * "versus" chart compares against: the reader's pick while that arm is in the
 * report, else the report's first arm.
 */

import { create } from 'zustand'
import { api } from '../api'
import type { BenchmarkReport, BenchmarkRunSummary } from '../api'
import { isAborted, toStoreError, type StoreError } from './errors'

export interface BenchmarkStateData {
  runs: BenchmarkRunSummary[]
  runsLoaded: boolean
  runsLoading: boolean
  runsError: StoreError | null
  /** The server read more jobs than one listing holds: older runs may be missing. */
  truncated: boolean
  /** The run open, whether or not its report has arrived. */
  runId: string | null
  report: BenchmarkReport | null
  reportLoading: boolean
  reportError: StoreError | null
  /** The arm the reader picked to compare against (see `selectBaseline`). */
  baseline: string | null
}

export interface BenchmarkActions {
  /** Fetch the run list. */
  loadRuns(): Promise<void>
  /** Open `runId` and fetch its report; `null` closes the run. */
  openRun(runId: string | null): Promise<void>
  /** Refetch the open run's report (a run still in progress fills in). */
  refresh(): Promise<void>
  setBaseline(arm: string): void
  clear(): void
}

export type BenchmarkStore = BenchmarkStateData & BenchmarkActions

export const INITIAL_BENCHMARK_STATE: BenchmarkStateData = {
  runs: [],
  runsLoaded: false,
  runsLoading: false,
  runsError: null,
  truncated: false,
  runId: null,
  report: null,
  reportLoading: false,
  reportError: null,
  baseline: null
}

let reportRequest: AbortController | null = null

export const useBenchmarkStore = create<BenchmarkStore>()((set, get) => {
  async function fetchReport(runId: string): Promise<void> {
    reportRequest?.abort()
    const controller = new AbortController()
    reportRequest = controller
    set({ reportLoading: true, reportError: null })
    try {
      const report = await api.benchmarks.get(runId, { signal: controller.signal })
      if (reportRequest !== controller) return
      set({ report, reportLoading: false })
    } catch (error) {
      if (reportRequest !== controller || isAborted(error)) return
      set({ reportLoading: false, reportError: toStoreError(error) })
    } finally {
      if (reportRequest === controller) reportRequest = null
    }
  }

  return {
    ...INITIAL_BENCHMARK_STATE,

    async loadRuns() {
      set({ runsLoading: true, runsError: null })
      try {
        const listed = await api.benchmarks.list()
        set({
          runs: listed.items,
          truncated: listed.truncated,
          runsLoaded: true,
          runsLoading: false
        })
      } catch (error) {
        set({ runsLoading: false, runsLoaded: true, runsError: toStoreError(error) })
      }
    },

    async openRun(runId) {
      if (runId === get().runId && (get().report || get().reportLoading)) return
      if (runId === null) {
        reportRequest?.abort()
        reportRequest = null
        set({ runId: null, report: null, reportLoading: false, reportError: null })
        return
      }
      // A different run's report would be wrong for a moment: drop it now.
      set({ runId, report: null })
      await fetchReport(runId)
    },

    async refresh() {
      const runId = get().runId
      if (runId) await fetchReport(runId)
    },

    setBaseline(arm) {
      set({ baseline: arm })
    },

    clear() {
      reportRequest?.abort()
      reportRequest = null
      set({ ...INITIAL_BENCHMARK_STATE })
    }
  }
})

/** The arm to compare against: the reader's pick while the report has it, else its first arm. */
export function selectBaseline(state: BenchmarkStateData): string | null {
  const arms = state.report?.arms ?? []
  if (state.baseline && arms.includes(state.baseline)) return state.baseline
  return arms[0] ?? null
}
