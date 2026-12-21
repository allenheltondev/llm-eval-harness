/**
 * McpKeysSection, wired to the real mcpKeyStore with only `api.mcpKeys` stubbed: listing,
 * minting once with connection steps, sign-in-again, the per-user limit, revoking with
 * confirmation, and the local (sign-in off) explanation.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { ToastProvider } from '@readysetcloud/ui'
import type { McpKey, McpKeyList } from '../../../api'
import { NO_AUTH, SessionContext, type Session } from '../../../auth/session'

const listMock = vi.fn()
const createMock = vi.fn()
const revokeMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      mcpKeys: { list: listMock, create: createMock, revoke: revokeMock }
    }
  }
})

const { default: McpKeysSection } = await import('../McpKeysSection')
const { ApiError } = await import('../../../api')
const { useMcpKeyStore } = await import('../../../stores')

const KEY = 'nimbusmcp_0123456789abcdef.' + 'A'.repeat(43)
const MCP_URL = 'http://localhost:8000/api/v1/mcp'

function key(id: string, overrides: Partial<McpKey> = {}): McpKey {
  return {
    id,
    label: `key ${id}`,
    scopes: ['runs:read', 'evals:read', 'bench:read', 'suites:read', 'history:read'],
    owner_email: 'ada@example.com',
    mine: true,
    created_at: '2026-12-01T00:00:00+00:00',
    expires_at: '2027-03-01T00:00:00+00:00',
    last_used_at: null,
    expired: false,
    ...overrides
  }
}

function list(overrides: Partial<McpKeyList> = {}): McpKeyList {
  return {
    keys: [],
    server_url: 'http://testserver/api/v1/mcp',
    areas: ['runs', 'evals', 'bench', 'suites', 'history'],
    max_live_keys: 5,
    default_days: 90,
    max_days: 366,
    mint_allowed_until: '2026-12-20T10:15:00+00:00',
    ...overrides
  }
}

const signOut = vi.fn(async () => undefined)
const SIGNED_IN: Session = { required: true, signedIn: true, user: {}, signOut }

function renderSection(session: Session = SIGNED_IN) {
  return render(
    <ToastProvider>
      <SessionContext.Provider value={session}>
        <McpKeysSection />
      </SessionContext.Provider>
    </ToastProvider>
  )
}

const writeText = vi.fn()

beforeEach(() => {
  for (const mock of [listMock, createMock, revokeMock, signOut, writeText]) mock.mockReset()
  useMcpKeyStore.getState().clear()
  Object.defineProperty(navigator, 'clipboard', {
    value: { writeText },
    configurable: true
  })
})

afterEach(() => {
  Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true })
})

describe('McpKeysSection', () => {
  it('locally, explains keys are for a deployed stack and never asks the server', () => {
    renderSection(NO_AUTH)
    const local = screen.getByTestId('mcp-keys-local')
    expect(local).toHaveTextContent('AI assistant keys are for a deployed stack')
    expect(local).toHaveTextContent(`claude mcp add --transport http nimbus ${MCP_URL}`)
    expect(listMock).not.toHaveBeenCalled()
  })

  it('shows where to connect before any key exists, in every state', async () => {
    // Locally, signed in with no keys yet, and when keys cannot be read.
    const { unmount } = renderSection(NO_AUTH)
    expect(screen.getByLabelText('MCP server address')).toHaveTextContent(MCP_URL)
    unmount()

    listMock.mockResolvedValueOnce(list())
    const empty = renderSection()
    expect(await screen.findByTestId('mcp-keys-empty')).toBeInTheDocument()
    const address = screen.getByTestId('mcp-server-address')
    expect(within(address).getByLabelText('MCP server address')).toHaveTextContent(MCP_URL)
    expect(address).toHaveTextContent('Authorization: Bearer <key>')
    empty.unmount()

    listMock.mockRejectedValueOnce(new ApiError('down', { code: 'unavailable', status: 503 }))
    renderSection()
    expect(await screen.findByTestId('mcp-keys-error')).toBeInTheDocument()
    expect(screen.getByLabelText('MCP server address')).toHaveTextContent(MCP_URL)
  })

  it('copies the server address, and says when it cannot', async () => {
    writeText.mockResolvedValueOnce(undefined).mockRejectedValueOnce(new Error('denied'))
    renderSection(NO_AUTH)
    const address = screen.getByTestId('mcp-server-address')
    fireEvent.click(within(address).getByRole('button', { name: 'Copy' }))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(MCP_URL))
    expect(await screen.findByText('Server address copied')).toBeInTheDocument()

    fireEvent.click(within(address).getByRole('button', { name: 'Copy' }))
    expect(await screen.findByText(/Could not copy: select the address/)).toBeInTheDocument()
    Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true })
    fireEvent.click(within(address).getByRole('button', { name: 'Copy' }))
    expect(
      await screen.findByText(/Copy is not available here: select the address/)
    ).toBeInTheDocument()
  })

  it('says why when the server has no keys', async () => {
    listMock.mockRejectedValue(
      new ApiError('This server has no table.', { code: 'keys_unavailable', status: 400 })
    )
    renderSection()
    expect(await screen.findByTestId('mcp-keys-local')).toHaveTextContent(
      'This server has no table.'
    )
  })

  it('shows loading, then the empty state and the form', async () => {
    let resolve: (value: McpKeyList) => void = () => undefined
    listMock.mockReturnValue(new Promise<McpKeyList>(r => (resolve = r)))
    renderSection()
    expect(screen.getByTestId('mcp-keys-loading')).toBeInTheDocument()
    await act(async () => resolve(list()))
    expect(screen.getByTestId('mcp-keys-empty')).toBeInTheDocument()
    expect(screen.getByTestId('mcp-key-form')).toBeInTheDocument()
  })

  it('shows a load error with a way to try again', async () => {
    listMock.mockRejectedValueOnce(new ApiError('down', { code: 'unavailable', status: 503 }))
    renderSection()
    expect(await screen.findByTestId('mcp-keys-error')).toHaveTextContent('down')
    listMock.mockResolvedValue(list())
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByTestId('mcp-keys-empty')).toBeInTheDocument()
  })

  it('lists keys: whose, what, when, and never the key', async () => {
    listMock.mockResolvedValue(
      list({
        keys: [
          key('a'),
          key('b', {
            mine: false,
            owner_email: 'bo@example.com',
            scopes: ['bench:write'],
            expired: true,
            last_used_at: '2026-12-10T00:00:00+00:00'
          }),
          key('c', { mine: false, owner_email: null, expires_at: 'not a date' })
        ]
      })
    )
    renderSection()
    const a = await screen.findByTestId('mcp-key-a')
    expect(a).toHaveTextContent('Yours · Read everything')
    expect(a).toHaveTextContent('Last used never')
    const b = screen.getByTestId('mcp-key-b')
    expect(b).toHaveTextContent('bo@example.com · Read and change bench')
    expect(b).toHaveTextContent('Expired')
    expect(within(b).getByRole('button', { name: 'Revoke key b' })).toHaveTextContent('Remove')
    const c = screen.getByTestId('mcp-key-c')
    expect(c).toHaveTextContent('Another user')
    expect(c).toHaveTextContent('Expires not a date')
  })

  it('mints a key for everything readable, shows it once, copies it, and says how to connect', async () => {
    listMock.mockResolvedValue(list())
    createMock.mockResolvedValue({ key: KEY, info: key('n', { label: 'laptop claude' }) })
    writeText.mockResolvedValue(undefined)
    renderSection()
    fireEvent.change(await screen.findByLabelText('Name'), {
      target: { value: ' laptop claude ' }
    })
    fireEvent.change(screen.getByLabelText('Expires after'), { target: { value: '30' } })
    fireEvent.click(screen.getByRole('button', { name: 'Create key' }))
    await waitFor(() =>
      expect(createMock).toHaveBeenCalledWith({
        label: 'laptop claude',
        scopes: ['all:read'],
        days: 30
      })
    )
    const minted = await screen.findByTestId('mcp-key-minted')
    expect(within(minted).getByLabelText('New MCP key')).toHaveTextContent(KEY)
    expect(within(minted).getByRole('heading', { name: 'Copy your new key now' })).toHaveFocus()
    fireEvent.click(within(minted).getByRole('button', { name: 'Copy key' }))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(KEY))
    expect(await screen.findByText('Key copied')).toBeInTheDocument()

    const setup = within(minted).getByTestId('mcp-key-setup')
    expect(setup).toHaveTextContent(
      `claude mcp add --transport http --scope user nimbus ${MCP_URL} --header 'Authorization: Bearer \${NIMBUS_MCP_KEY}'`
    )
    fireEvent.click(within(setup).getByRole('button', { name: 'Windows' }))
    expect(setup).toHaveTextContent("[Environment]::SetEnvironmentVariable('NIMBUS_MCP_KEY'")
    fireEvent.click(within(setup).getByRole('button', { name: 'macOS or Linux' }))
    expect(setup).toHaveTextContent("export NIMBUS_MCP_KEY='nimbusmcp_…'")
    expect(setup).not.toHaveTextContent(KEY)

    fireEvent.click(within(minted).getByRole('button', { name: 'Done' }))
    expect(screen.queryByTestId('mcp-key-minted')).not.toBeInTheDocument()
    expect(document.body.textContent).not.toContain(KEY)
  })

  it('says when the copy fails or is not available', async () => {
    listMock.mockResolvedValue(list())
    createMock.mockResolvedValue({ key: KEY, info: key('n') })
    writeText.mockRejectedValue(new Error('denied'))
    renderSection()
    fireEvent.change(await screen.findByLabelText('Name'), { target: { value: 'x' } })
    fireEvent.click(screen.getByRole('button', { name: 'Create key' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Copy key' }))
    expect(await screen.findByText(/Could not copy/)).toBeInTheDocument()
    Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true })
    fireEvent.click(screen.getByRole('button', { name: 'Copy key' }))
    expect(await screen.findByText(/Copy is not available here/)).toBeInTheDocument()
  })

  it('chooses access per area', async () => {
    listMock.mockResolvedValue(list())
    createMock.mockResolvedValue({ key: KEY, info: key('n') })
    renderSection()
    fireEvent.change(await screen.findByLabelText('Name'), { target: { value: 'ci' } })
    fireEvent.change(screen.getByLabelText('Access'), { target: { value: 'custom' } })
    const areas = screen.getByTestId('mcp-key-areas')
    fireEvent.click(screen.getByRole('button', { name: 'Create key' }))
    expect(await screen.findByText(/at least one area/)).toBeInTheDocument()
    expect(createMock).not.toHaveBeenCalled()
    fireEvent.change(within(areas).getByLabelText('Runs'), { target: { value: 'read' } })
    fireEvent.change(within(areas).getByLabelText(/Benchmarks/), { target: { value: 'write' } })
    fireEvent.click(screen.getByRole('button', { name: 'Create key' }))
    await waitFor(() =>
      expect(createMock).toHaveBeenCalledWith({
        label: 'ci',
        scopes: ['runs:read', 'bench:write'],
        days: 90
      })
    )
  })

  it('checks the name before sending', async () => {
    listMock.mockResolvedValue(list())
    renderSection()
    fireEvent.change(await screen.findByLabelText('Name'), { target: { value: 'rm -rf $(x)' } })
    fireEvent.click(screen.getByRole('button', { name: 'Create key' }))
    expect(await screen.findByText(/letters, digits/)).toBeInTheDocument()
    expect(createMock).not.toHaveBeenCalled()
  })

  it('says why a key could not be made', async () => {
    listMock.mockResolvedValue(list())
    createMock.mockRejectedValue(
      new ApiError('You already hold 5 live MCP keys', { code: 'key_limit', status: 409 })
    )
    renderSection()
    fireEvent.change(await screen.findByLabelText('Name'), { target: { value: 'x' } })
    fireEvent.click(screen.getByRole('button', { name: 'Create key' }))
    expect(await screen.findByTestId('mcp-key-create-error')).toHaveTextContent(
      'You already hold 5 live MCP keys'
    )
  })

  it('offers to sign in again when the sign-in is too old, up front or on create', async () => {
    listMock.mockResolvedValue(list({ mint_allowed_until: null }))
    const { unmount } = renderSection()
    const reauth = await screen.findByTestId('mcp-key-reauth')
    expect(screen.queryByTestId('mcp-key-form')).not.toBeInTheDocument()
    fireEvent.click(within(reauth).getByRole('button', { name: 'Sign in again' }))
    expect(signOut).toHaveBeenCalledTimes(1)
    unmount()

    useMcpKeyStore.getState().clear()
    listMock.mockResolvedValue(list())
    createMock.mockRejectedValue(
      new ApiError('sign in again', { code: 'reauth_required', status: 403 })
    )
    renderSection()
    fireEvent.change(await screen.findByLabelText('Name'), { target: { value: 'x' } })
    fireEvent.click(screen.getByRole('button', { name: 'Create key' }))
    expect(await screen.findByTestId('mcp-key-reauth')).toBeInTheDocument()
  })

  it('at the limit, says to revoke one first', async () => {
    listMock.mockResolvedValue(
      list({
        max_live_keys: 2,
        keys: [key('a'), key('b'), key('c', { expired: true }), key('d', { mine: false })]
      })
    )
    renderSection()
    expect(await screen.findByTestId('mcp-key-limit')).toHaveTextContent('You hold 2 live keys')
  })

  it('revokes with confirmation, and can be cancelled', async () => {
    listMock.mockResolvedValue(
      list({ keys: [key('a'), key('b', { mine: false, owner_email: 'bo@example.com' })] })
    )
    revokeMock.mockResolvedValue(undefined)
    renderSection()
    const b = await screen.findByTestId('mcp-key-b')
    fireEvent.click(within(b).getByRole('button', { name: 'Revoke key b' }))
    expect(b).toHaveTextContent('It is bo@example.com’s.')
    fireEvent.click(within(b).getByRole('button', { name: 'Cancel' }))
    expect(revokeMock).not.toHaveBeenCalled()

    const a = screen.getByTestId('mcp-key-a')
    fireEvent.click(within(a).getByRole('button', { name: 'Revoke key a' }))
    expect(a).not.toHaveTextContent('’s.')
    listMock.mockResolvedValue(list({ keys: [] }))
    fireEvent.click(within(a).getByRole('button', { name: 'Confirm' }))
    await waitFor(() => expect(revokeMock).toHaveBeenCalledWith('a'))
    expect(await screen.findByText('Revoked key a')).toBeInTheDocument()
    expect(await screen.findByTestId('mcp-keys-empty')).toBeInTheDocument()
  })

  it('says why a key could not be revoked', async () => {
    listMock.mockResolvedValue(list({ keys: [key('a', { owner_email: null, mine: false })] }))
    revokeMock.mockRejectedValue(new ApiError('pool down', { code: 'unavailable', status: 503 }))
    renderSection()
    const a = await screen.findByTestId('mcp-key-a')
    fireEvent.click(within(a).getByRole('button', { name: 'Revoke key a' }))
    expect(a).toHaveTextContent('It is someone else’s.')
    fireEvent.click(within(a).getByRole('button', { name: 'Confirm' }))
    expect(await screen.findByTestId('mcp-key-revoke-error')).toHaveTextContent('pool down')
    expect(within(a).getByRole('button', { name: 'Revoke key a' })).toBeInTheDocument()
  })

  it('forgets a minted key when the page is left', async () => {
    listMock.mockResolvedValue(list())
    useMcpKeyStore.setState({ minted: { key: KEY, info: key('n') } })
    const { unmount } = renderSection()
    expect(await screen.findByTestId('mcp-key-minted')).toBeInTheDocument()
    unmount()
    expect(useMcpKeyStore.getState().minted).toBeNull()
  })

  it('never shows a key whose mint answered after the page was left', async () => {
    listMock.mockResolvedValue(list())
    let answer!: (value: unknown) => void
    createMock.mockReturnValue(new Promise(resolve => (answer = resolve)))
    const { unmount } = renderSection()
    fireEvent.change(await screen.findByLabelText('Name'), { target: { value: 'laptop' } })
    fireEvent.click(screen.getByRole('button', { name: 'Create key' }))
    await waitFor(() => expect(createMock).toHaveBeenCalled())
    unmount()

    await act(async () => answer({ key: KEY, info: key('n') }))
    expect(useMcpKeyStore.getState().minted).toBeNull()

    renderSection()
    expect(await screen.findByLabelText('Name')).toBeInTheDocument()
    expect(screen.queryByTestId('mcp-key-minted')).not.toBeInTheDocument()
    expect(document.body.textContent).not.toContain(KEY)
  })
})
