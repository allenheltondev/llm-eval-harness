/**
 * The Settings tab's AI assistant keys (#131): personal keys an assistant presents to this
 * stack's MCP server, listed, minted and revoked through `api.mcpKeys`.
 *
 * A minted key is held here only until the page dismisses it: the server shows it once and
 * keeps its hash, so `minted` is the only copy there will ever be in the app. Nothing
 * persists it. Dismissing (the page does on leaving Settings, and so on sign-out) and
 * `clear` also void any mint still in flight: its answer, arriving later, is dropped
 * rather than putting the key back for the page to show on return.
 */

import { create } from 'zustand'
import { api } from '../api'
import type { McpKeyCreate, McpKeyList, MintedMcpKey } from '../api'
import { isAborted, toStoreError, type StoreError } from './errors'

export interface McpKeyStateData {
  list: McpKeyList | null
  loading: boolean
  error: StoreError | null
  /** The server has no keys: sign-in is off (`make dev`), or it has no table or pool. */
  unavailable: string | null
  /** True while a key is being minted. */
  creating: boolean
  createError: StoreError | null
  /** The session signed in too long ago to mint: the page offers to sign in again. */
  reauthRequired: boolean
  /** The key just minted, shown once until dismissed. */
  minted: MintedMcpKey | null
  /** Key ids with a revoke in flight. */
  revoking: Record<string, boolean>
  revokeError: StoreError | null
}

export interface McpKeyActions {
  /** `GET /mcp-keys`. */
  load(): Promise<void>
  /** `POST /mcp-keys`. Resolves `true` when a key was minted and is held in `minted`;
   *  `false` on failure, or when the page dismissed it before the answer came. */
  create(body: McpKeyCreate): Promise<boolean>
  /** `DELETE /mcp-keys/{id}`, then reload. */
  revoke(keyId: string): Promise<boolean>
  /** Forget the minted key: it is never shown again. */
  dismissMinted(): void
  clear(): void
}

export type McpKeyStore = McpKeyStateData & McpKeyActions

export const INITIAL_MCP_KEY_STATE: McpKeyStateData = {
  list: null,
  loading: false,
  error: null,
  unavailable: null,
  creating: false,
  createError: null,
  reauthRequired: false,
  minted: null,
  revoking: {},
  revokeError: null
}

const UNAVAILABLE = 'keys_unavailable'
const REAUTH = 'reauth_required'

/** Bumped by every dismissal and `clear`: a mint answered under an older value is void. */
let mintGeneration = 0

export const useMcpKeyStore = create<McpKeyStore>()((set, get) => ({
  ...INITIAL_MCP_KEY_STATE,

  load: async () => {
    set({ loading: true, error: null })
    try {
      const list = await api.mcpKeys.list()
      set({
        list,
        loading: false,
        unavailable: null,
        reauthRequired: list.mint_allowed_until === null
      })
    } catch (error) {
      if (isAborted(error)) {
        set({ loading: false })
        return
      }
      const failure = toStoreError(error)
      if (failure.code === UNAVAILABLE) {
        set({ loading: false, unavailable: failure.message, list: null })
      } else {
        set({ loading: false, error: failure })
      }
    }
  },

  create: async body => {
    const generation = mintGeneration
    set({ creating: true, createError: null })
    try {
      const minted = await api.mcpKeys.create(body)
      if (generation !== mintGeneration) {
        // Dismissed while in flight: the key exists (and is listed, so it can be revoked)
        // but is never shown, as if the page had shown and dismissed it.
        set({ creating: false })
        return false
      }
      set({ creating: false, minted })
      await get().load()
      return true
    } catch (error) {
      if (generation !== mintGeneration) {
        set({ creating: false })
        return false
      }
      const failure = toStoreError(error)
      if (failure.code === REAUTH) {
        set({ creating: false, reauthRequired: true })
      } else {
        set({ creating: false, createError: failure })
      }
      return false
    }
  },

  revoke: async keyId => {
    set(state => ({ revoking: { ...state.revoking, [keyId]: true }, revokeError: null }))
    const done = () =>
      set(state => {
        const revoking = { ...state.revoking }
        delete revoking[keyId]
        return { revoking }
      })
    try {
      await api.mcpKeys.revoke(keyId)
      done()
      await get().load()
      return true
    } catch (error) {
      done()
      set({ revokeError: toStoreError(error) })
      return false
    }
  },

  dismissMinted: () => {
    mintGeneration += 1
    set({ minted: null })
  },

  clear: () => {
    mintGeneration += 1
    set({ ...INITIAL_MCP_KEY_STATE })
  }
}))
