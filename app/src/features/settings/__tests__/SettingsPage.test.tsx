/**
 * SettingsPage, wired to the real `installationStore` with only the API stubbed: the
 * Updraft connection as the server reports it, and setting / rotating the write-only key.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { ToastProvider } from '@readysetcloud/ui'
import type { UpdraftSettings } from '../../../api'

const getMock = vi.fn()
const setKeyMock = vi.fn()

vi.mock('../../../api', async importOriginal => {
  const actual = await importOriginal<typeof import('../../../api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      settings: { updraft: getMock, setUpdraftKey: setKeyMock }
    }
  }
})

const { default: SettingsPage, keyProblem } = await import('../SettingsPage')
const { ApiError } = await import('../../../api')
const { useInstallationStore } = await import('../../../stores')

const KEY = 'upd_live_0123456789abcdef'

function settings(overrides: Partial<UpdraftSettings> = {}): UpdraftSettings {
  return {
    url: 'https://updraft.example.com',
    auth: 'none',
    sigv4_fallback: false,
    api_key: { configured: false, valid: null, prefix: null, set_at: null, source: null },
    can_set_key: true,
    scopes: ['benchmark:dispatch', 'benchmark:read', 'benchmark:validate'],
    ...overrides
  }
}

const WITH_KEY = settings({
  auth: 'api_key',
  api_key: {
    configured: true,
    valid: true,
    prefix: 'upd_live',
    set_at: '2026-12-18T09:30:00+00:00',
    source: 'secret'
  }
})

function renderPage() {
  return render(
    <ToastProvider>
      <SettingsPage />
    </ToastProvider>
  )
}

beforeEach(() => {
  getMock.mockReset()
  setKeyMock.mockReset()
  useInstallationStore.getState().clear()
})

describe('keyProblem', () => {
  it('accepts one token and says what is wrong otherwise', () => {
    expect(keyProblem(` ${KEY} `)).toBeNull()
    expect(keyProblem('  ')).toMatch(/Paste the API key/)
    expect(keyProblem('a b')).toMatch(/no spaces/)
    expect(keyProblem('x'.repeat(513))).toMatch(/too long/)
    expect(keyProblem('upd_live_x')).toMatch(/too short/)
    expect(keyProblem('kéy_0123456789abcdef')).toMatch(/only letters, digits/)
    expect(keyProblem('kéy_0123456789abcdef')).not.toContain('kéy')
  })
})

describe('SettingsPage', () => {
  it('shows loading, then a stack with a URL and no key yet', async () => {
    getMock.mockResolvedValue(settings())
    renderPage()
    expect(screen.getByTestId('settings-loading')).toBeInTheDocument()
    expect(await screen.findByTestId('updraft-url')).toHaveTextContent(
      'https://updraft.example.com'
    )
    expect(screen.getByTestId('updraft-auth')).toHaveTextContent('Not connected')
    expect(screen.getByTestId('updraft-key')).toHaveTextContent('not set')
    expect(screen.getByTestId('updraft-key-needed')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Save key' })).toBeInTheDocument()
    expect(screen.getByText(/benchmark:read/)).toBeInTheDocument()
  })

  it('sets a key, write-only: only its prefix and time come back', async () => {
    getMock.mockResolvedValue(settings())
    setKeyMock.mockResolvedValue(WITH_KEY)
    renderPage()
    const input = await screen.findByLabelText('API key')
    expect(input).toHaveAttribute('type', 'password')
    fireEvent.change(input, { target: { value: ` ${KEY} ` } })
    fireEvent.click(screen.getByRole('button', { name: 'Save key' }))
    await waitFor(() => expect(setKeyMock).toHaveBeenCalledWith(KEY))
    expect(await screen.findByText('Updraft API key saved')).toBeInTheDocument()
    expect(screen.getByTestId('updraft-auth')).toHaveTextContent('API key')
    expect(screen.getByTestId('updraft-key')).toHaveTextContent('upd_live…')
    expect(screen.getByTestId('updraft-key')).toHaveTextContent('set ')
    // The field is emptied: nothing keeps the key once it is sent.
    expect(screen.getByLabelText('New API key')).toHaveValue('')
    expect(document.body.textContent).not.toContain(KEY)
  })

  it('rotates a key and says so', async () => {
    getMock.mockResolvedValue(WITH_KEY)
    setKeyMock.mockResolvedValue(WITH_KEY)
    renderPage()
    fireEvent.change(await screen.findByLabelText('New API key'), { target: { value: KEY } })
    fireEvent.click(screen.getByRole('button', { name: 'Rotate key' }))
    expect(await screen.findByText('Updraft API key rotated')).toBeInTheDocument()
  })

  it('checks the key before sending it', async () => {
    getMock.mockResolvedValue(settings())
    renderPage()
    fireEvent.click(await screen.findByRole('button', { name: 'Save key' }))
    expect(await screen.findByText(/Paste the API key/)).toBeInTheDocument()
    expect(setKeyMock).not.toHaveBeenCalled()
  })

  it('says why a key could not be saved', async () => {
    getMock.mockResolvedValue(settings())
    setKeyMock.mockRejectedValue(
      new ApiError('Saving failed upstream', { code: 'upstream_error', status: 502 })
    )
    renderPage()
    fireEvent.change(await screen.findByLabelText('API key'), { target: { value: KEY } })
    fireEvent.click(screen.getByRole('button', { name: 'Save key' }))
    expect(await screen.findByTestId('updraft-key-save-error')).toHaveTextContent(
      'Saving failed upstream'
    )
  })

  it('notes the deprecated SigV4 fallback', async () => {
    getMock.mockResolvedValue(settings({ auth: 'sigv4', sigv4_fallback: true }))
    renderPage()
    expect(await screen.findByTestId('updraft-sigv4-note')).toHaveTextContent('next release')
    expect(screen.getByTestId('updraft-auth')).toHaveTextContent('SigV4 (deprecated)')
    expect(screen.queryByTestId('updraft-key-needed')).not.toBeInTheDocument()
  })

  it('cannot set a key that comes from the environment', async () => {
    getMock.mockResolvedValue(
      settings({
        auth: 'api_key',
        can_set_key: false,
        api_key: {
          configured: true,
          valid: true,
          prefix: 'upd_live',
          set_at: null,
          source: 'environment'
        }
      })
    )
    renderPage()
    expect(await screen.findByTestId('updraft-key-readonly')).toHaveTextContent('change it there')
    expect(screen.getByTestId('updraft-key')).toHaveTextContent('(from NIMBUS_UPDRAFT_API_KEY)')
    expect(screen.queryByTestId('updraft-key-form')).not.toBeInTheDocument()
  })

  it('says when a server has nowhere to keep a key', async () => {
    getMock.mockResolvedValue(settings({ url: null, can_set_key: false }))
    renderPage()
    expect(await screen.findByTestId('updraft-key-readonly')).toHaveTextContent('no secret')
    expect(screen.getByTestId('updraft-url')).toHaveTextContent('UPDRAFT_URL')
  })

  it('shows an unparseable time as given', async () => {
    getMock.mockResolvedValue(settings({ api_key: { ...WITH_KEY.api_key, set_at: 'sometime' } }))
    renderPage()
    expect(await screen.findByTestId('updraft-key')).toHaveTextContent('set sometime')
  })

  it('says a stored value that is not a key is never sent, and shows none of it', async () => {
    getMock.mockResolvedValue(
      settings({
        auth: 'api_key',
        api_key: { configured: true, valid: false, prefix: null, set_at: null, source: 'secret' }
      })
    )
    renderPage()
    expect(await screen.findByTestId('updraft-key-invalid')).toHaveTextContent('set it again')
    expect(screen.getByRole('button', { name: 'Rotate key' })).toBeInTheDocument()
  })

  it('says when the settings cannot be read', async () => {
    getMock.mockRejectedValue(new ApiError('boom', { code: 'internal_error', status: 500 }))
    renderPage()
    expect(await screen.findByTestId('settings-error')).toHaveTextContent('boom')
  })
})

describe('installationStore', () => {
  it('drops an aborted load quietly', async () => {
    const { StreamAbortedError } = await import('../../../api')
    getMock.mockRejectedValue(new StreamAbortedError())
    await useInstallationStore.getState().loadUpdraft()
    expect(useInstallationStore.getState()).toMatchObject({ loading: false, error: null })
  })

  it('reports whether a key was set', async () => {
    setKeyMock.mockResolvedValue(WITH_KEY)
    expect(await useInstallationStore.getState().setUpdraftKey(KEY)).toBe(true)
    expect(useInstallationStore.getState().updraft).toEqual(WITH_KEY)
    setKeyMock.mockRejectedValue(new ApiError('no', { code: 'conflict', status: 409 }))
    expect(await useInstallationStore.getState().setUpdraftKey(KEY)).toBe(false)
    expect(useInstallationStore.getState().saveError?.code).toBe('conflict')
    useInstallationStore.getState().clearSaveError()
    expect(useInstallationStore.getState().saveError).toBeNull()
  })
})
