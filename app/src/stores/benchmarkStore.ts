/**
 * The Benchmarks tab: Updraft benchmark runs and the report of the one open.
 *
 * Read-only. `loadRuns` lists the runs with jobs finished in the server's
 * default window (30 days); `openRun` fetches one run's paired report,
 * cancelling a report still loading for another run so a slow response never
 * overwrites the one the reader asked for last. `baseline` is the arm every
 * "versus" chart compares against: the reader's pick while that arm is in the
 * report, else the report's first arm.
 *
 * A run built in the app also has a stored *bench* (`GET /benches/{run}`): its arms,
 * cases and dispatch progress. `createBench`, `addArm`, `addCase` and `dispatch`
 * build and run one from Updraft's catalog (`loadCatalog`); each refreshes the bench
 * and the report, so what was appended shows as pending at once. Before a dispatch,
 * `checkPreflight` reads what it would send, its blockers and warnings, and its estimated
 * cost (writing nothing); `dispatch` then names the warnings it confirms.
 */

import { create } from 'zustand'
import { api } from '../api'
import type {
  BenchCaseCreate,
  BenchCellResult,
  BenchClearance,
  BenchCreate,
  BenchmarkCatalog,
  BenchmarkReport,
  BenchmarkRunSummary,
  BenchPreflight,
  StoredBench
} from '../api'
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
  /** What Updraft can benchmark; `null` until loaded. */
  catalog: BenchmarkCatalog | null
  catalogLoading: boolean
  /** Why the catalog could not be read (`updraft_unavailable`: this stack cannot build). */
  catalogError: StoreError | null
  /** The open run's stored bench, or `null` for a run not built in the app. */
  bench: StoredBench | null
  /** A create, append or dispatch in flight. */
  saving: boolean
  /** Why the last create, append or dispatch failed. */
  editError: StoreError | null
  /** What the last dispatch could not send, and why. */
  refused: BenchCellResult[]
  /**
   * Jobs the last dispatch stopped before trying (it hit the round limit, or the server
   * had no time left for any); 0 when it tried them all. Pressing Run again continues.
   */
  unfinished: number
  /** The open bench's preflight, shown for confirming before a dispatch; `null` when closed. */
  preflight: BenchPreflight | null
  preflightLoading: boolean
}

export interface BenchmarkActions {
  /** Fetch the run list. */
  loadRuns(): Promise<void>
  /** Open `runId` and fetch its report; `null` closes the run. */
  openRun(runId: string | null): Promise<void>
  /** Refetch the open run's report (a run still in progress fills in). */
  refresh(): Promise<void>
  setBaseline(arm: string): void
  loadCatalog(): Promise<void>
  /** Create a bench; resolves to its run id, or `null` when it was refused (`editError`). */
  createBench(spec: BenchCreate): Promise<string | null>
  addArm(name: string, agent: string): Promise<boolean>
  addCase(spec: BenchCaseCreate): Promise<boolean>
  /** Run a case's hidden tests at `base` and `reference`, with no agent. */
  validateCase(caseId: string, base: string, reference: string): Promise<boolean>
  /**
   * Read the pending validations of the open bench again. Quiet: a failure leaves the bench as
   * it was and shows no error, as it runs on a timer.
   */
  refreshValidations(): Promise<void>
  /**
   * Send every cell not yet dispatched, a batch at a time. Resolves `true` only when every
   * cell was tried; `false` on an error or when it stopped early (`unfinished`).
   */
  dispatch(clearance?: BenchClearance | null): Promise<boolean>
  /** Read the open bench's preflight (it dispatches nothing); `false` when it could not be read. */
  checkPreflight(): Promise<boolean>
  /** Close the preflight without dispatching. */
  dismissPreflight(): void
  clearEditError(): void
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
  baseline: null,
  catalog: null,
  catalogLoading: false,
  catalogError: null,
  bench: null,
  saving: false,
  editError: null,
  refused: [],
  unfinished: 0,
  preflight: null,
  preflightLoading: false
}

/** Batches one `dispatch` sends at most before it stops (40 cells a batch). */
export const MAX_DISPATCH_ROUNDS = 250

/** One press of Run: the server tries each cell at most once under it. */
function newPass(): string {
  return `run-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`
}

let reportRequest: AbortController | null = null
/** A read of pending validations is out (`refreshValidations`). */
let polling = false

export const useBenchmarkStore = create<BenchmarkStore>()((set, get) => {
  /** The open run's stored bench; a run not built in the app has none. */
  async function fetchBench(runId: string): Promise<void> {
    try {
      const bench = await api.benches.get(runId)
      if (get().runId === runId) set({ bench })
    } catch {
      // Not a bench (404), or a server too old or without a table: nothing to build on.
      // The report says the rest, so a failure here is not a second error to show.
      if (get().runId === runId) set({ bench: null })
    }
  }

  /**
   * Run `change` on run `runId`, keep the bench it returns, and refresh the report and the
   * run list. If the reader has moved to another run meanwhile, the answer is not that
   * run's: only the run list is refreshed.
   */
  async function edit(runId: string, change: () => Promise<StoredBench>): Promise<boolean> {
    set({ saving: true, editError: null })
    try {
      const bench = await change()
      const current = get().runId === runId
      set(current ? { bench, saving: false } : { saving: false })
      // The run list counts arms and cases; the report shows what was added as pending.
      if (current) void get().refresh()
      void get().loadRuns()
      return true
    } catch (error) {
      set(
        get().runId === runId
          ? { saving: false, editError: toStoreError(error) }
          : { saving: false }
      )
      return false
    }
  }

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
      set({
        runId,
        report: null,
        bench: null,
        refused: [],
        unfinished: 0,
        editError: null,
        preflight: null
      })
      await Promise.all([fetchReport(runId), fetchBench(runId)])
    },

    async refresh() {
      const runId = get().runId
      if (runId) await fetchReport(runId)
    },

    setBaseline(arm) {
      set({ baseline: arm })
    },

    async loadCatalog() {
      set({ catalogLoading: true, catalogError: null })
      try {
        set({ catalog: await api.benches.catalog(), catalogLoading: false })
      } catch (error) {
        set({ catalogLoading: false, catalogError: toStoreError(error) })
      }
    },

    async createBench(spec) {
      set({ saving: true, editError: null })
      try {
        const bench = await api.benches.create(spec)
        set({ saving: false })
        await get().loadRuns()
        return bench.run_id
      } catch (error) {
        set({ saving: false, editError: toStoreError(error) })
        return null
      }
    },

    async addArm(name, agent) {
      const runId = get().runId
      if (!runId) return false
      return edit(runId, () => api.benches.addArm(runId, { name, agent }))
    },

    async addCase(spec) {
      const runId = get().runId
      if (!runId) return false
      return edit(runId, () => api.benches.addCase(runId, spec))
    },

    async validateCase(caseId, base, reference) {
      const runId = get().runId
      if (!runId) return false
      return edit(runId, () => api.benches.validateCase(runId, caseId, { base, reference }))
    },

    async refreshValidations() {
      // One read at a time: a timer tick while one is out does nothing.
      if (polling) return
      const runId = get().runId
      const pending = (get().bench?.cases ?? []).filter(c => c.validation?.state === 'pending')
      if (!runId) return
      polling = true
      try {
        for (const c of pending) {
          try {
            const bench = await api.benches.refreshValidation(runId, c.id)
            const current = get().bench
            if (get().runId !== runId) return
            // An append or validation answered while this was out is newer: keep it.
            if (current && bench.version < current.version) continue
            set({ bench })
          } catch {
            // Tried again on the next tick.
          }
        }
      } finally {
        polling = false
      }
    },

    async checkPreflight() {
      const runId = get().runId
      if (!runId) return false
      set({ preflightLoading: true, editError: null })
      try {
        const preflight = await api.benches.preflight(runId)
        if (get().runId === runId) set({ preflight, preflightLoading: false })
        return true
      } catch (error) {
        if (get().runId === runId) {
          set({ preflightLoading: false, preflight: null, editError: toStoreError(error) })
        }
        return false
      }
    },

    dismissPreflight() {
      set({ preflight: null })
    },

    async dispatch(clearance = null) {
      const runId = get().runId
      if (!runId) return false
      set({ saving: true, editError: null, refused: [], unfinished: 0 })
      let recheck = false
      const pass = newPass()
      const refused: BenchCellResult[] = []
      // Results for this run only: the reader may move to another run while it sends.
      const settle = (state: Partial<BenchmarkStateData>) =>
        set(get().runId === runId ? { saving: false, ...state } : { saving: false })
      try {
        let left = 0
        for (let round = 0; round < MAX_DISPATCH_ROUNDS; round += 1) {
          const result = await api.benches.dispatch(runId, pass, clearance)
          refused.push(...result.refused)
          left = result.remaining
          // Done, or a call that tried nothing (the server ran out of time before a cell).
          if (left === 0 || result.sent.length + result.refused.length === 0) break
        }
        settle({ refused, unfinished: left, preflight: null })
        return left === 0
      } catch (error) {
        const failed = toStoreError(error)
        // The preflight changed since it was confirmed: show it as it is now.
        recheck = failed.code.startsWith('preflight_')
        settle(
          recheck ? { refused, editError: failed } : { refused, editError: failed, preflight: null }
        )
        return false
      } finally {
        if (get().runId === runId) {
          await Promise.all([fetchBench(runId), get().refresh(), get().loadRuns()])
          if (recheck) {
            const editError = get().editError
            await get().checkPreflight()
            if (get().runId === runId) set({ editError })
          }
        }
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
