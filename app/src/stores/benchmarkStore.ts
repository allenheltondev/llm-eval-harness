/**
 * The Benchmarks tab: Updraft benchmarks and the report of the one open.
 *
 * `loadBenchmarks` lists the benchmarks with jobs finished in the server's default
 * window (30 days); `openBenchmark` fetches one benchmark's paired report, cancelling a
 * report still loading for another so a slow response never overwrites the one the
 * reader asked for last. `baseline` is the arm every "versus" chart compares against:
 * the reader's pick while that arm is in the report, else the report's first arm.
 *
 * A benchmark built in the app also has a stored *bench* (`GET /benches/{id}`): its Updraft
 * teams (the report's arms), tasks and dispatch progress. `createBench`, `addTeam`, `addTask`
 * and `dispatch` build and run one from Updraft's catalog (`loadCatalog`); each refreshes the
 * bench and the report, so what was appended shows as pending at once. `checkPreflight` reads
 * what a dispatch would send and its estimated cost (writing nothing); it informs, it does not
 * gate.
 * `compare` asks whether two or more benchmarks compare (same tasks, base and issue text,
 * one reviewer).
 */

import { create } from 'zustand'
import { api } from '../api'
import type {
  BenchBlockedCell,
  BenchCellResult,
  BenchCreate,
  BenchmarkCatalog,
  BenchmarkComparison,
  BenchmarkReport,
  BenchmarkSummary,
  BenchPreflight,
  BenchTaskCreate,
  StoredBench
} from '../api'
import { isAborted, toStoreError, type StoreError } from './errors'

export interface BenchmarkStateData {
  benchmarks: BenchmarkSummary[]
  benchmarksLoaded: boolean
  benchmarksLoading: boolean
  benchmarksError: StoreError | null
  /** The server read more jobs than one listing holds: older benchmarks may be missing. */
  truncated: boolean
  /** The benchmark open, whether or not its report has arrived. */
  benchmarkId: string | null
  report: BenchmarkReport | null
  reportLoading: boolean
  reportError: StoreError | null
  /** The arm the reader picked to compare against (see `selectBaseline`). */
  baseline: string | null
  /** What Updraft can benchmark; `null` until loaded. */
  catalog: BenchmarkCatalog | null
  catalogLoading: boolean
  /** Why the catalog could not be read (`updraft_unavailable`: this stack cannot build). */
  catalogError: StoreError | null
  /** The open benchmark's stored bench, or `null` for one not built in the app. */
  bench: StoredBench | null
  /** A create, append or dispatch in flight. */
  saving: boolean
  /** Why the last create, append or dispatch failed. */
  editError: StoreError | null
  /** What the last dispatch could not send, and why. */
  refused: BenchCellResult[]
  /** What the last dispatch did not send, and why (a team with no enabled agent, ...). */
  blocked: BenchBlockedCell[]
  /**
   * Jobs the last dispatch stopped before trying (it hit the round limit, or the server
   * had no time left for any); 0 when it tried them all. Pressing Run again continues.
   */
  unfinished: number
  /** The open bench's preflight, shown before a dispatch; `null` when closed. */
  preflight: BenchPreflight | null
  preflightLoading: boolean
  /** Whether the benchmarks last named compare; `null` until asked. */
  comparison: BenchmarkComparison | null
  comparing: boolean
  comparisonError: StoreError | null
}

export interface BenchmarkActions {
  /** Fetch the benchmark list. */
  loadBenchmarks(): Promise<void>
  /** Open `benchmarkId` and fetch its report; `null` closes it. */
  openBenchmark(benchmarkId: string | null): Promise<void>
  /** Refetch the open benchmark's report (one still in progress fills in). */
  refresh(): Promise<void>
  setBaseline(arm: string): void
  /** Read what Updraft can run: for `repository`, or for its only one when left out. */
  loadCatalog(repository?: string): Promise<void>
  /** Create a bench; resolves to its benchmark id, or `null` when it was refused (`editError`). */
  createBench(spec: BenchCreate): Promise<string | null>
  /** Add an Updraft team (pool): each is an arm of the report. Refused when Updraft would not run it. */
  addTeam(name: string): Promise<boolean>
  addTask(spec: BenchTaskCreate): Promise<boolean>
  /**
   * Send every cell not yet dispatched, a batch at a time. Resolves `true` only when every
   * cell was tried; `false` on an error or when it stopped early (`unfinished`).
   */
  dispatch(): Promise<boolean>
  /** Read the open bench's preflight (it dispatches nothing); `false` when it could not be read. */
  checkPreflight(): Promise<boolean>
  /** Close the preflight without dispatching. */
  dismissPreflight(): void
  /** Ask whether these benchmarks compare. */
  compare(benchmarkIds: string[]): Promise<void>
  clearEditError(): void
  clear(): void
}

export type BenchmarkStore = BenchmarkStateData & BenchmarkActions

export const INITIAL_BENCHMARK_STATE: BenchmarkStateData = {
  benchmarks: [],
  benchmarksLoaded: false,
  benchmarksLoading: false,
  benchmarksError: null,
  truncated: false,
  benchmarkId: null,
  report: null,
  reportLoading: false,
  reportError: null,
  baseline: null,
  catalog: null,
  catalogLoading: false,
  catalogError: null,
  bench: null,
  saving: false,
  editError: null,
  refused: [],
  blocked: [],
  unfinished: 0,
  preflight: null,
  preflightLoading: false,
  comparison: null,
  comparing: false,
  comparisonError: null
}

/** Batches one `dispatch` sends at most before it stops (40 cells a batch). */
export const MAX_DISPATCH_ROUNDS = 250

/** One press of Run: the server tries each cell at most once under it. */
function newPass(): string {
  return `run-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`
}

let reportRequest: AbortController | null = null

export const useBenchmarkStore = create<BenchmarkStore>()((set, get) => {
  /** The open benchmark's stored bench; one not built in the app has none. */
  async function fetchBench(benchmarkId: string): Promise<void> {
    try {
      const bench = await api.benches.get(benchmarkId)
      if (get().benchmarkId === benchmarkId) set({ bench })
    } catch {
      // Not a bench (404), or a server too old or without a table: nothing to build on.
      // The report says the rest, so a failure here is not a second error to show.
      if (get().benchmarkId === benchmarkId) set({ bench: null })
    }
  }

  /**
   * Run `change` on benchmark `benchmarkId`, keep the bench it returns, and refresh the report
   * and the benchmark list. If the reader has moved to another benchmark meanwhile, the answer
   * is not that one's: only the list is refreshed.
   */
  async function edit(benchmarkId: string, change: () => Promise<StoredBench>): Promise<boolean> {
    set({ saving: true, editError: null })
    try {
      const bench = await change()
      const current = get().benchmarkId === benchmarkId
      set(current ? { bench, saving: false } : { saving: false })
      // The benchmark list counts arms and tasks; the report shows what was added as pending.
      if (current) void get().refresh()
      void get().loadBenchmarks()
      return true
    } catch (error) {
      set(
        get().benchmarkId === benchmarkId
          ? { saving: false, editError: toStoreError(error) }
          : { saving: false }
      )
      return false
    }
  }

  async function fetchReport(benchmarkId: string): Promise<void> {
    reportRequest?.abort()
    const controller = new AbortController()
    reportRequest = controller
    set({ reportLoading: true, reportError: null })
    try {
      const report = await api.benchmarks.get(benchmarkId, { signal: controller.signal })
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

    async loadBenchmarks() {
      set({ benchmarksLoading: true, benchmarksError: null })
      try {
        const listed = await api.benchmarks.list()
        set({
          benchmarks: listed.items,
          truncated: listed.truncated,
          benchmarksLoaded: true,
          benchmarksLoading: false
        })
      } catch (error) {
        set({
          benchmarksLoading: false,
          benchmarksLoaded: true,
          benchmarksError: toStoreError(error)
        })
      }
    },

    async openBenchmark(benchmarkId) {
      if (benchmarkId === get().benchmarkId && (get().report || get().reportLoading)) return
      if (benchmarkId === null) {
        reportRequest?.abort()
        reportRequest = null
        set({ benchmarkId: null, report: null, reportLoading: false, reportError: null })
        return
      }
      // A different benchmark's report would be wrong for a moment: drop it now.
      set({
        benchmarkId,
        report: null,
        bench: null,
        refused: [],
        blocked: [],
        unfinished: 0,
        editError: null,
        preflight: null
      })
      await Promise.all([fetchReport(benchmarkId), fetchBench(benchmarkId)])
    },

    async refresh() {
      const benchmarkId = get().benchmarkId
      if (benchmarkId) await fetchReport(benchmarkId)
    },

    setBaseline(arm) {
      set({ baseline: arm })
    },

    async loadCatalog(repository) {
      set({ catalogLoading: true, catalogError: null })
      try {
        set({ catalog: await api.benches.catalog(repository), catalogLoading: false })
      } catch (error) {
        set({ catalogLoading: false, catalogError: toStoreError(error) })
      }
    },

    async createBench(spec) {
      set({ saving: true, editError: null })
      try {
        const bench = await api.benches.create(spec)
        set({ saving: false })
        await get().loadBenchmarks()
        return bench.benchmark_id
      } catch (error) {
        set({ saving: false, editError: toStoreError(error) })
        return null
      }
    },

    async addTeam(name) {
      const benchmarkId = get().benchmarkId
      if (!benchmarkId) return false
      return edit(benchmarkId, () => api.benches.addTeam(benchmarkId, { name }))
    },

    async addTask(spec) {
      const benchmarkId = get().benchmarkId
      if (!benchmarkId) return false
      return edit(benchmarkId, () => api.benches.addTask(benchmarkId, spec))
    },

    async checkPreflight() {
      const benchmarkId = get().benchmarkId
      if (!benchmarkId) return false
      set({ preflightLoading: true, editError: null })
      try {
        const preflight = await api.benches.preflight(benchmarkId)
        if (get().benchmarkId === benchmarkId) set({ preflight, preflightLoading: false })
        return true
      } catch (error) {
        if (get().benchmarkId === benchmarkId) {
          set({ preflightLoading: false, preflight: null, editError: toStoreError(error) })
        }
        return false
      }
    },

    dismissPreflight() {
      set({ preflight: null })
    },

    async dispatch() {
      const benchmarkId = get().benchmarkId
      if (!benchmarkId) return false
      set({ saving: true, editError: null, refused: [], blocked: [], unfinished: 0 })
      const pass = newPass()
      const refused: BenchCellResult[] = []
      let blocked: BenchBlockedCell[] = []
      // Results for this benchmark only: the reader may move to another while it sends.
      const settle = (state: Partial<BenchmarkStateData>) =>
        set(get().benchmarkId === benchmarkId ? { saving: false, ...state } : { saving: false })
      try {
        let left = 0
        let held = 0
        for (let round = 0; round < MAX_DISPATCH_ROUNDS; round += 1) {
          const result = await api.benches.dispatch(benchmarkId, pass)
          refused.push(...result.refused)
          // The same cells on every call: the last answer says which still are.
          blocked = result.blocked ?? []
          left = result.remaining
          held = result.held ?? 0
          // Done, or a call that tried nothing (the server ran out of time before a cell).
          if (left === 0 || result.sent.length + result.refused.length === 0) break
        }
        // Held cells wait for the next Run, like the ones this pass had no time for.
        settle({ refused, blocked, unfinished: left + held, preflight: null })
        return left + held + blocked.length === 0
      } catch (error) {
        settle({ refused, blocked, editError: toStoreError(error), preflight: null })
        return false
      } finally {
        if (get().benchmarkId === benchmarkId) {
          await Promise.all([fetchBench(benchmarkId), get().refresh(), get().loadBenchmarks()])
        }
      }
    },

    async compare(benchmarkIds) {
      set({ comparing: true, comparisonError: null })
      try {
        set({ comparison: await api.benchmarks.compare(benchmarkIds), comparing: false })
      } catch (error) {
        set({ comparison: null, comparing: false, comparisonError: toStoreError(error) })
      }
    },

    clearEditError() {
      set({ editError: null })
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
