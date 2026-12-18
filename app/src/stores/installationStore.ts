/**
 * The Settings tab's installation settings (#105): today, how this stack reaches Updraft,
 * and its write-only API key.
 *
 * The key is write-only on the server, as an MCP server's header values are: nothing here
 * holds it after the request that set it. The server answers with the key's prefix and
 * when it was set, and that is all the app ever shows.
 */

import { create } from 'zustand'
import { api } from '../api'
import type { UpdraftSettings } from '../api'
import { isAborted, toStoreError, type StoreError } from './errors'

export interface InstallationStateData {
  updraft: UpdraftSettings | null
  loading: boolean
  error: StoreError | null
  /** True while a key is being set. */
  saving: boolean
  saveError: StoreError | null
}

export interface InstallationActions {
  /** `GET /settings/updraft`. */
  loadUpdraft(): Promise<void>
  /** `PUT /settings/updraft/api-key`. Resolves `true` when the key was set. */
  setUpdraftKey(apiKey: string): Promise<boolean>
  clearSaveError(): void
  clear(): void
}

export type InstallationStore = InstallationStateData & InstallationActions

export const INITIAL_INSTALLATION_STATE: InstallationStateData = {
  updraft: null,
  loading: false,
  error: null,
  saving: false,
  saveError: null
}

export const useInstallationStore = create<InstallationStore>()(set => ({
  ...INITIAL_INSTALLATION_STATE,

  loadUpdraft: async () => {
    set({ loading: true, error: null })
    try {
      set({ updraft: await api.settings.updraft(), loading: false })
    } catch (error) {
      set({ loading: false, error: isAborted(error) ? null : toStoreError(error) })
    }
  },

  setUpdraftKey: async apiKey => {
    set({ saving: true, saveError: null })
    try {
      set({ updraft: await api.settings.setUpdraftKey(apiKey), saving: false })
      return true
    } catch (error) {
      set({ saving: false, saveError: toStoreError(error) })
      return false
    }
  },

  clearSaveError: () => set({ saveError: null }),

  clear: () => set({ ...INITIAL_INSTALLATION_STATE })
}))
