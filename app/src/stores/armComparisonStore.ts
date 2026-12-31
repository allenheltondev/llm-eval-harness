/**
 * Every arm across a canonical set's benchmarks, and the groupings behind it.
 *
 * `loadGroupings` lists the sets; `open` compares one. `tag` corrects a task and reads the
 * comparison again, since a task's tier, repo and type decide which slice it counts in.
 * Of two sets opened one after the other, only the last one's answer is shown.
 */

import { create } from 'zustand'
import { api } from '../api'
import type { ArmComparison, BenchGroupings, BenchSetSave, TaskTagChange } from '../api'
import { toStoreError, type StoreError } from './errors'

export interface ArmComparisonStateData {
  groupings: BenchGroupings | null
  /** Why the groupings could not be read. */
  groupingsError: StoreError | null
  setId: string | null
  comparison: ArmComparison | null
  loading: boolean
  error: StoreError | null
  /** A save in flight. */
  saving: boolean
  saveError: StoreError | null
}

export interface ArmComparisonActions {
  loadGroupings(): Promise<void>
  open(setId: string): Promise<void>
  tag(change: TaskTagChange): Promise<void>
  /** Save a new set; `false` when it was refused (`saveError`). */
  createSet(body: BenchSetSave): Promise<boolean>
}

export type ArmComparisonStore = ArmComparisonStateData & ArmComparisonActions

export const INITIAL_ARM_COMPARISON_STATE: ArmComparisonStateData = {
  groupings: null,
  groupingsError: null,
  setId: null,
  comparison: null,
  loading: false,
  error: null,
  saving: false,
  saveError: null
}

export const useArmComparisonStore = create<ArmComparisonStore>()((set, get) => ({
  ...INITIAL_ARM_COMPARISON_STATE,

  async loadGroupings() {
    try {
      set({ groupings: await api.benchGroupings.get(), groupingsError: null })
    } catch (error) {
      set({ groupingsError: toStoreError(error) })
    }
  },

  async open(setId) {
    const same = get().setId === setId
    set({ setId, loading: true, error: null, ...(same ? {} : { comparison: null }) })
    try {
      const comparison = await api.benchGroupings.compare(setId)
      if (get().setId === setId) set({ comparison, loading: false })
    } catch (error) {
      if (get().setId === setId) set({ loading: false, error: toStoreError(error) })
    }
  },

  async tag(change) {
    set({ saving: true, saveError: null })
    try {
      await api.benchGroupings.tag([change])
      const { setId } = get()
      if (setId) await get().open(setId)
      set({ saving: false })
    } catch (error) {
      set({ saving: false, saveError: toStoreError(error) })
    }
  },

  async createSet(body) {
    set({ saving: true, saveError: null })
    try {
      await api.benchGroupings.saveSet(body)
      await get().loadGroupings()
      set({ saving: false })
      return true
    } catch (error) {
      set({ saving: false, saveError: toStoreError(error) })
      return false
    }
  }
}))
