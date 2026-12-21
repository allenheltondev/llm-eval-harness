/**
 * A benchmark's tier routes beside production outcomes (#98).
 *
 * Read-only, and loaded only when the reader asks: the comparison reads every job in
 * the production window. `load` cancels a comparison still loading  for another benchmark, so
 * a slow response never overwrites the one asked for last. Nothing here changes a
 * routing config: proposals are shown for a person to approve elsewhere.
 */

import { create } from 'zustand'
import { api } from '../api'
import type { ProductionComparison } from '../api'
import { isAborted, toStoreError, type StoreError } from './errors'

export interface ProductionStateData {
  /** The benchmark the comparison is for, whether or not it has arrived. */
  benchmarkId: string | null
  comparison: ProductionComparison | null
  loading: boolean
  error: StoreError | null
}

export interface ProductionActions {
  /** Fetch `benchmarkId`'s comparison with production. */
  load(benchmarkId: string): Promise<void>
  clear(): void
}

export type ProductionStore = ProductionStateData & ProductionActions

export const INITIAL_PRODUCTION_STATE: ProductionStateData = {
  benchmarkId: null,
  comparison: null,
  loading: false,
  error: null
}

let request: AbortController | null = null

export const useProductionStore = create<ProductionStore>()((set, get) => ({
  ...INITIAL_PRODUCTION_STATE,

  async load(benchmarkId) {
    request?.abort()
    const controller = new AbortController()
    request = controller
    // Another benchmark's comparison would be wrong for a moment: drop it now.
    if (get().benchmarkId !== benchmarkId) set({ comparison: null })
    set({ benchmarkId, loading: true, error: null })
    try {
      const comparison = await api.benchmarks.production(benchmarkId, { signal: controller.signal })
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
