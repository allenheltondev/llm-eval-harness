/**
 * Suite versions (#96): immutable, content-hashed snapshots of benchmark cases, and the
 * runs launched from them.
 *
 * `load` lists each suite's latest version; `open` reads one version whole, with the runs
 * launched from its cases (runs with the same grading identity compare). `save` makes a
 * new version -- a snapshot of a bench, a clone or next revision of a version, or an
 * imported document -- and opens it; the server answers `created: false` when the content
 * was already the latest revision, which `notice` says. `launch` starts a run of the open
 * version and resolves to its run id.
 */

import { create } from 'zustand'
import { api } from '../api'
import type { SuiteLaunch, SuiteRun, SuiteSave, SuiteSummary, SuiteVersion } from '../api'
import { toStoreError, type StoreError } from './errors'

export interface SuiteStateData {
  suites: SuiteSummary[]
  loaded: boolean
  loading: boolean
  loadError: StoreError | null
  /** The version open, whole. */
  version: SuiteVersion | null
  /** The runs launched from the open version's cases. */
  runs: SuiteRun[]
  /** A save or launch in flight. */
  saving: boolean
  /** Why the last open, save or launch failed. */
  error: StoreError | null
  /** What the last save did, for the reader. */
  notice: string | null
  /** Warnings from the last launch (an issue retitled since its case was captured). */
  warnings: string[]
}

export interface SuiteActions {
  load(): Promise<void>
  open(suiteId: string, revision: number | 'latest'): Promise<void>
  /** Save a new version and open it; `false` when it was refused (`error`). */
  save(body: SuiteSave): Promise<boolean>
  /** Launch a run of the open version; its run id, or `null` when refused (`error`). */
  launch(body: SuiteLaunch): Promise<string | null>
  close(): void
}

export type SuiteStore = SuiteStateData & SuiteActions

export const INITIAL_SUITE_STATE: SuiteStateData = {
  suites: [],
  loaded: false,
  loading: false,
  loadError: null,
  version: null,
  runs: [],
  saving: false,
  error: null,
  notice: null,
  warnings: []
}

export const useSuiteStore = create<SuiteStore>()((set, get) => {
  async function read(suiteId: string, revision: number | 'latest'): Promise<void> {
    const version = await api.suites.get(suiteId, revision)
    const runs = await api.suites.runs(version.suite_id, version.revision)
    set({ version, runs: runs.items })
  }

  return {
    ...INITIAL_SUITE_STATE,

    async load() {
      set({ loading: true, loadError: null })
      try {
        const listed = await api.suites.list()
        set({ suites: listed.items, loaded: true, loading: false })
      } catch (error) {
        set({ loaded: true, loading: false, loadError: toStoreError(error) })
      }
    },

    async open(suiteId, revision) {
      set({ error: null, notice: null, warnings: [] })
      try {
        await read(suiteId, revision)
      } catch (error) {
        set({ error: toStoreError(error) })
      }
    },

    async save(body) {
      set({ saving: true, error: null, notice: null })
      try {
        const version = await api.suites.save(body)
        const ref = `${version.suite_id}@${version.revision}`
        set({
          saving: false,
          notice: version.created
            ? `Saved ${ref}.`
            : `${ref} already holds exactly these cases; nothing new was saved.`
        })
        await read(version.suite_id, version.revision)
        void get().load()
        return true
      } catch (error) {
        set({ saving: false, error: toStoreError(error) })
        return false
      }
    },

    async launch(body) {
      const version = get().version
      if (!version) return null
      set({ saving: true, error: null, warnings: [] })
      try {
        const run = await api.suites.launch(version.suite_id, version.revision, body)
        set({ saving: false, warnings: run.warnings })
        return run.run_id
      } catch (error) {
        set({ saving: false, error: toStoreError(error) })
        return null
      }
    },

    close() {
      set({ version: null, runs: [], error: null, notice: null, warnings: [] })
    }
  }
})
