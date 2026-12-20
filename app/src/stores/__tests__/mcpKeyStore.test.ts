/** mcpKeyStore: listing, minting (once), reauth, unavailable stacks, revoking. */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { McpKey, McpKeyList } from '../../api'

const listMock = vi.fn()
const createMock = vi.fn()
const revokeMock = vi.fn()

vi.mock('../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      mcpKeys: { list: listMock, create: createMock, revoke: revokeMock }
    }
  }
})

const { ApiError, StreamAbortedError } = await import('../../api')
const { useMcpKeyStore, INITIAL_MCP_KEY_STATE } = await import('../mcpKeyStore')

function key(id: string): McpKey {
  return {
    id,
    label: `key ${id}`,
    scopes: ['runs:read'],
    owner_email: 'ada@example.com',
    mine: true,
    created_at: '2026-12-01T00:00:00+00:00',
    expires_at: '2027-03-01T00:00:00+00:00',
    last_used_at: null,
    expired: false
  }
}

function list(overrides: Partial<McpKeyList> = {}): McpKeyList {
  return {
    keys: [key('a')],
    server_url: 'http://testserver/api/v1/mcp',
    areas: ['runs', 'bench'],
    max_live_keys: 5,
    default_days: 90,
    max_days: 366,
    mint_allowed_until: '2026-12-20T10:15:00+00:00',
    ...overrides
  }
}

beforeEach(() => {
  for (const mock of [listMock, createMock, revokeMock]) mock.mockReset()
  useMcpKeyStore.getState().clear()
})

describe('load', () => {
  it('loads the list and whether this session may mint', async () => {
    listMock.mockResolvedValue(list())
    await useMcpKeyStore.getState().load()
    expect(useMcpKeyStore.getState()).toMatchObject({
      list: list(),
      loading: false,
      reauthRequired: false,
      unavailable: null
    })
    listMock.mockResolvedValue(list({ mint_allowed_until: null }))
    await useMcpKeyStore.getState().load()
    expect(useMcpKeyStore.getState().reauthRequired).toBe(true)
  })

  it('a stack without keys is unavailable, not an error', async () => {
    listMock.mockRejectedValue(
      new ApiError('MCP keys are for a deployed stack.', { code: 'keys_unavailable', status: 400 })
    )
    await useMcpKeyStore.getState().load()
    expect(useMcpKeyStore.getState()).toMatchObject({
      unavailable: 'MCP keys are for a deployed stack.',
      error: null,
      list: null
    })
  })

  it('keeps other failures as the error', async () => {
    listMock.mockRejectedValue(new ApiError('down', { code: 'unavailable', status: 503 }))
    await useMcpKeyStore.getState().load()
    expect(useMcpKeyStore.getState().error).toEqual({ code: 'unavailable', message: 'down' })
  })

  it('an abort is not an error', async () => {
    listMock.mockRejectedValue(new StreamAbortedError())
    await useMcpKeyStore.getState().load()
    expect(useMcpKeyStore.getState()).toMatchObject({ loading: false, error: null })
  })
})

describe('create', () => {
  it('holds the minted key and reloads the list', async () => {
    const minted = { key: 'nimbusmcp_secret', info: key('b') }
    createMock.mockResolvedValue(minted)
    listMock.mockResolvedValue(list({ keys: [key('b'), key('a')] }))
    const body = { label: 'laptop', scopes: ['all:read'], days: 30 }
    expect(await useMcpKeyStore.getState().create(body)).toBe(true)
    expect(createMock).toHaveBeenCalledWith(body)
    expect(useMcpKeyStore.getState()).toMatchObject({ minted, creating: false })
    expect(useMcpKeyStore.getState().list?.keys).toHaveLength(2)
    useMcpKeyStore.getState().dismissMinted()
    expect(useMcpKeyStore.getState().minted).toBeNull()
  })

  it('reauth_required asks for a new sign-in rather than showing an error', async () => {
    createMock.mockRejectedValue(
      new ApiError('sign in again', { code: 'reauth_required', status: 403 })
    )
    expect(await useMcpKeyStore.getState().create({ label: 'x', scopes: [], days: 1 })).toBe(false)
    expect(useMcpKeyStore.getState()).toMatchObject({ reauthRequired: true, createError: null })
  })

  it('drops a key answered after the page dismissed it, so it is never shown', async () => {
    let answer!: (value: unknown) => void
    createMock.mockReturnValue(new Promise(resolve => (answer = resolve)))
    const pending = useMcpKeyStore.getState().create({ label: 'x', scopes: [], days: 1 })
    expect(useMcpKeyStore.getState().creating).toBe(true)
    useMcpKeyStore.getState().dismissMinted()
    answer({ key: 'nimbusmcp_late', info: key('late') })
    expect(await pending).toBe(false)
    expect(useMcpKeyStore.getState()).toMatchObject({ minted: null, creating: false })
    expect(JSON.stringify(useMcpKeyStore.getState())).not.toContain('nimbusmcp_late')
    expect(listMock).not.toHaveBeenCalled()
  })

  it('drops a key answered after clear', async () => {
    let answer!: (value: unknown) => void
    createMock.mockReturnValue(new Promise(resolve => (answer = resolve)))
    const pending = useMcpKeyStore.getState().create({ label: 'x', scopes: [], days: 1 })
    useMcpKeyStore.getState().clear()
    answer({ key: 'nimbusmcp_late', info: key('late') })
    expect(await pending).toBe(false)
    expect(useMcpKeyStore.getState()).toEqual(expect.objectContaining(INITIAL_MCP_KEY_STATE))
  })

  it('drops a failure answered after the page dismissed the mint', async () => {
    let fail!: (reason: unknown) => void
    createMock.mockReturnValue(new Promise((_, reject) => (fail = reject)))
    const pending = useMcpKeyStore.getState().create({ label: 'x', scopes: [], days: 1 })
    useMcpKeyStore.getState().dismissMinted()
    fail(new ApiError('too many', { code: 'key_limit', status: 409 }))
    expect(await pending).toBe(false)
    expect(useMcpKeyStore.getState()).toMatchObject({ createError: null, creating: false })
  })

  it('keeps other failures as the create error', async () => {
    createMock.mockRejectedValue(new ApiError('too many', { code: 'key_limit', status: 409 }))
    expect(await useMcpKeyStore.getState().create({ label: 'x', scopes: [], days: 1 })).toBe(false)
    expect(useMcpKeyStore.getState().createError).toEqual({
      code: 'key_limit',
      message: 'too many'
    })
  })
})

describe('revoke', () => {
  it('revokes and reloads', async () => {
    revokeMock.mockResolvedValue(undefined)
    listMock.mockResolvedValue(list({ keys: [] }))
    const pending = useMcpKeyStore.getState().revoke('a')
    expect(useMcpKeyStore.getState().revoking).toEqual({ a: true })
    expect(await pending).toBe(true)
    expect(revokeMock).toHaveBeenCalledWith('a')
    expect(useMcpKeyStore.getState()).toMatchObject({ revoking: {}, list: { keys: [] } })
  })

  it('keeps the failure', async () => {
    revokeMock.mockRejectedValue(new ApiError('nope', { code: 'forbidden', status: 403 }))
    expect(await useMcpKeyStore.getState().revoke('a')).toBe(false)
    expect(useMcpKeyStore.getState()).toMatchObject({
      revoking: {},
      revokeError: { code: 'forbidden', message: 'nope' }
    })
  })
})

it('clear resets everything', async () => {
  listMock.mockResolvedValue(list())
  await useMcpKeyStore.getState().load()
  useMcpKeyStore.getState().clear()
  expect(useMcpKeyStore.getState()).toMatchObject(INITIAL_MCP_KEY_STATE)
})
