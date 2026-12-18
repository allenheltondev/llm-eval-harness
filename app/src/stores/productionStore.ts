/**
 * A benchmark run's tier routes beside production outcomes (#98).
 *
 * Read-only, and loaded only when the reader asks: the comparison reads every job in
 * the production window. `load` cancels a comparison still loading for another run, so
 * a slow response never overwrites the one asked for last. Nothing here changes a
 * routing config: proposals are shown for a person to approve elsewhere.
 */

import { create } from 'zustand'
import { api } from '../api'
import type { ProductionComparison } from '../api'
import { isAborted, toStoreError, type StoreError } from './errors'

export interface ProductionStateData {
  /** The run the comparison is for, whether or not it has arrived. */
  runId: string | null
  comparison: ProductionComparison | null
  loading: boolean
  error: StoreError | null
}

export interface ProductionActions {
  /** Fetch `runId`'s comparison with production. */
  load(runId: string): Promise<void>
  clear(): void
}

export type ProductionStore = ProductionStateData & ProductionActions

export const INITIAL_PRODUCTION_STATE: ProductionStateData = {
  runId: null,
  comparison: null,
  loading: false,
  error: null
}

let request: AbortController | null = null

export const useProductionStore = create<ProductionStore>()((set, get) => ({
  ...INITIAL_PRODUCTION_STATE,

  async load(runId) {
    request?.abort()
    const controller = new AbortController()
    request = controller
    // Another run's comparison would be wrong for a moment: drop it now.
    if (get().runId !== runId) set({ comparison: null })
    set({ runId, loading: true, error: null })
    try {
      const comparison = await api.benchmarks.production(runId, { signal: controller.signal })
      if (request !== controller) return
      set({ comparison, loading: false })
    } catch (error) {
      if (request !== controller || isAborted(error)) return
      set({ loading: false, error: toStoreError(error) })
    } finally {
      if (request === controller) request = null
    }
  },

  clear() {
    request?.abort()
    request = null
    set({ ...INITIAL_PRODUCTION_STATE })
  }
}))
